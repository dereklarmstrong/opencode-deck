"""OpenCode v2 storage-compat tests (fix/v2-compat).

The v1->v2 upgrade grows a second store in the SAME opencode.db —
`session_v2` / `session_message` / `session_part` — while the v1
`session` / `message` / `part` tables keep their rows up to the upgrade
moment and then freeze. scan() must:

  * detect the triple (sqlite_master probe) and merge both stores in ONE
    read transaction;
  * let the v1 store win every overlapping id (the v2 projection of v1
    sessions is a strict subset — verified on the live DB: 0/997 projected
    sessions had a fresher or token-richer session_v2 row);
  * parse v2 message shapes (no `role`; `type` column filters; `model` is
    a dict; errors are `{type, message}` not `{name, data.statusCode}`);
  * parse v2 tool parts (name in `name`, timings in data.time.{ran,
    completed}, aliases shell->bash / subagent->task, exit still in
    state.metadata.exit) incl. the inline `data.content` fallback for
    messages the projection never materialized parts for;
  * de-duplicate compaction markers (the migration re-stamps copies by a
    few ms — observed max 14 ms — so a per-session tolerance window, not
    exact-key equality);
  * keep the A11 canary meaningful: v1-mode semantics unchanged (the
    bare session_message fixture tests in test_data_reliability still
    pass), v2 mode must not false-flag `primary_dead_shadow_alive` while
    reading the live store, and should flag a live-but-unread store.

Each test builds its own synthetic DB in a temp dir; the real DB is never
touched.
"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from opencode_deck import server  # noqa: E402
from test_data_reliability import (  # noqa: E402
    _now_ms,
    add_session,
    add_turn,
    aggregate_db,
    make_db,
)


def add_v2_tables(conn):
    """Create the v2 store tables with the production column names
    (verified against opencode v2.5.1 on 2026-12-30)."""
    conn.executescript("""
    CREATE TABLE session_v2 (
      id TEXT, parent_id TEXT, directory TEXT, title TEXT, agent TEXT, model TEXT,
      cost REAL, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      time_created INTEGER, time_updated INTEGER
    );
    CREATE TABLE session_message (
      id TEXT, session_id TEXT, type TEXT, seq INTEGER,
      time_created INTEGER, time_updated INTEGER, data TEXT
    );
    CREATE TABLE session_part (
      message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, call_id TEXT,
      time_created INTEGER, time_updated INTEGER, data TEXT
    );
    """)


def add_v2_session(conn, sid, created, updated, tokens_out=0, tokens_in=0):
    model = json.dumps({"id": "test-27b", "providerID": "vader", "variant": ""})
    conn.execute(
        "INSERT INTO session_v2 (id, parent_id, directory, title, agent, model, "
        "cost, tokens_input, tokens_output, time_created, time_updated) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sid, None, "/tmp/deck-fixture/x", "V2T", "build", model, 0.0,
         tokens_in, tokens_out, created, updated),
    )


def add_v2_message(conn, mid, sid, mtype, created, updated=None, **payload):
    updated = updated if updated is not None else created
    data = json.dumps(payload)
    conn.execute(
        "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
        (mid, sid, mtype, 0, created, updated, data),
    )


def v2_assistant_payload(created, completed=None, out=10, error=None, content=None):
    p = {
        "agent": "build",
        "model": {"id": "test-27b", "providerID": "vader", "variant": ""},
        "tokens": {"input": 50, "output": out, "reasoning": 0,
                   "cache": {"read": 7, "write": 0}},
        "time": {"created": created} if completed is None
        else {"created": created, "completed": completed},
    }
    if error is not None:
        p["error"] = error
    if content is not None:
        p["content"] = content
    return p


def add_v2_tool_part(conn, mid, sid, ordinal, created, updated, name,
                     status="completed", ran=None, completed=None, exit=None):
    state = {"status": status}
    if exit is not None:
        state["metadata"] = {"exit": exit}
    tt = {}
    if ran is not None:
        tt["ran"] = ran
    if completed is not None:
        tt["completed"] = completed
    data = json.dumps({"type": "tool", "name": name, "state": state, "time": tt})
    conn.execute(
        "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
        (mid, sid, ordinal, "tool", f"call-{mid}-{ordinal}", created, updated, data),
    )


def add_v2_compaction(conn, mid, sid, created):
    conn.execute(
        "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
        (mid, sid, "compaction", 0, created, created,
         json.dumps({"agent": "build"})),
    )


class TestV2StoreDetection(unittest.TestCase):
    def test_triple_detected_and_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_session(conn, "s1", now - 60_000, now - 60_000)
            add_turn(conn, "m1", "s1", now - 60_000, 10, completed=now - 30_000)
            add_v2_session(conn, "s2", now - 10_000, now - 10_000, tokens_out=5)
            add_v2_message(conn, "m2", "s2", "assistant", now - 10_000,
                           **v2_assistant_payload(now - 10_000, now - 5_000, out=5))
            conn.commit()
            conn.close()
            raw, payload = aggregate_db(db)

        self.assertIsNotNone(raw["v2_scan"])
        self.assertEqual(raw["v2_scan"]["sessions"], 1)   # s2 only
        self.assertEqual(raw["v2_scan"]["turns_added"], 1)  # m2
        self.assertIn("s2", raw["sessions"])
        self.assertIn("s1", raw["sessions"])  # v1 store still read
        # the merged payload carries both sessions
        self.assertEqual(payload["n_sessions"], 2)

    def test_v1_wins_overlapping_rows(self):
        """The v2 projection of a v1 session is a strict subset: on any
        overlap the v1 row must win (tokens/timestamps/title), and a
        v1+v2 shared message id yields exactly one turn."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_session(conn, "s1", now - 60_000, now - 60_000, title="v1 title")
            # richer v1 row than the projection
            conn.execute(
                "UPDATE session SET tokens_output = 99, time_updated = ? WHERE id = 's1'",
                (now - 20_000,),
            )
            add_turn(conn, "m1", "s1", now - 60_000, 99, completed=now - 30_000)
            add_v2_session(conn, "s1", now - 60_000, now - 60_000, tokens_out=1)
            add_v2_message(conn, "m1", "s1", "assistant", now - 60_000,
                           **v2_assistant_payload(now - 60_000, now - 30_000, out=1))
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)

        self.assertEqual(raw["v2_scan"]["sessions"], 0)  # s1 overlap -> skipped
        self.assertEqual(raw["v2_scan"]["turns_added"], 0)  # m1 overlap -> skipped
        self.assertEqual(raw["sessions"]["s1"]["tokens"], 99)
        self.assertEqual(raw["sessions"]["s1"]["title"], "v1 title")
        self.assertEqual(len(raw["turns"]), 1)
        self.assertEqual(raw["turns"][0]["out"], 99)

    def test_partial_store_stays_v1_mode(self):
        """A bare session_message table (the canary fixtures' shadow) must
        NOT trigger v2 mode — the probe requires the full triple."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db, session_message_rows=3, with_session_message_table=True)
            now = _now_ms()
            add_session(conn, "s1", now - 60_000, now - 60_000)
            add_turn(conn, "m1", "s1", now - 60_000, 10, completed=now - 30_000)
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)
        self.assertIsNone(raw["v2_scan"])
        self.assertEqual(raw["session_message_rows"], 3)

    def test_probe_sig_covers_v2_triple(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db, session_message_rows=2, with_session_message_table=True)
            now = _now_ms()
            add_session(conn, "s1", now, now)
            conn.commit()
            conn.close()
            # bare shadow table -> v1-only signature (3 probes)
            self.assertEqual(len(server._probe_sig(db)), 3)
            # full triple -> v2 tables join the signature (6 probes)
            conn = sqlite3.connect(db)
            conn.execute("DROP TABLE session_message")  # bare shadow replaced by the real store
            add_v2_tables(conn)
            conn.commit()
            conn.close()
            self.assertEqual(len(server._probe_sig(db)), 6)


class TestV2MessageParsing(unittest.TestCase):
    def test_v2_shapes_parse(self):
        """No `role` in v2 data; `type` column filters; model dict;
        v2 error shape {type, message} -> error/err_status."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_v2_session(conn, "s2", now - 60_000, now - 60_000)
            add_v2_message(conn, "ma", "s2", "assistant", now - 60_000,
                           now - 30_000,
                           **v2_assistant_payload(
                               now - 60_000, now - 30_000, out=42,
                               error={"type": "aborted", "message": "Aborted"}))
            add_v2_message(conn, "mu", "s2", "user", now - 61_000)
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)

        self.assertEqual(len(raw["turns"]), 1)
        t = raw["turns"][0]
        self.assertEqual(t["msg_id"], "ma")
        self.assertEqual(t["out"], 42)
        self.assertEqual(t["cache_r"], 7)
        self.assertEqual(t["error"], "aborted")
        self.assertIsNone(t["err_status"])  # v2 error had no status
        self.assertEqual(t["model"][0], "test-27b")
        self.assertEqual(t["model"][1], "vader")
        self.assertEqual(raw["v2_scan"]["turns_seen"], 1)  # user row not seen

    def test_v2_error_status_and_model_variant(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_v2_session(conn, "s2", now, now)
            add_v2_message(
                conn, "m1", "s2", "assistant", now, now,
                agent="build",
                model={"id": "gpt-5", "providerID": "openai", "variant": "high"},
                tokens={"input": 1, "output": 2, "reasoning": 3,
                        "cache": {"read": 4, "write": 5}},
                time={"created": now, "completed": now + 1},
                error={"type": "APIError", "message": "boom", "status": 500},
            )
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)
        t = raw["turns"][0]
        self.assertEqual(t["err_status"], 500)
        self.assertEqual(t["model"], ("gpt-5", "openai"))


class TestV2Parts(unittest.TestCase):
    def test_tool_part_shape_and_aliases(self):
        """session_part rows: name in `name` (aliased shell->bash,
        subagent->task), timings in data.time.{ran,completed}, exit in
        state.metadata.exit."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_v2_session(conn, "s2", now - 60_000, now - 60_000)
            add_v2_message(conn, "m1", "s2", "assistant", now - 60_000,
                           now - 10_000,
                           **v2_assistant_payload(now - 60_000, now - 10_000))
            add_v2_tool_part(conn, "m1", "s2", 0, now - 50_000, now - 40_000,
                             "shell", ran=now - 50_000, completed=now - 40_000,
                             exit=1)
            add_v2_tool_part(conn, "m1", "s2", 1, now - 35_000, now - 20_000,
                             "subagent", ran=now - 35_000, completed=now - 20_000)
            conn.commit()
            conn.close()
            raw, payload = aggregate_db(db)

        self.assertEqual(raw["v2_scan"]["parts"], 2)
        by_ordinal = {tp["tool"]: tp for tp in raw["tool_parts"]}
        bash = by_ordinal["bash"]
        self.assertEqual(bash["start"], now - 50_000)
        self.assertEqual(bash["end"], now - 40_000)
        self.assertEqual(bash["cmd_exit"], 1)
        self.assertTrue(bash["has_exit"])
        self.assertEqual(bash["status"], "completed")
        self.assertIn("task", by_ordinal)  # subagent aliased to v1 canonical
        # subagent wall time feeds the aggregate's subagent surface
        self.assertGreater(payload["subagent_time"]["total_s"], 0)

    def test_inline_content_parts_when_no_part_rows(self):
        """Messages the projection never materialized parts for keep them
        inline in data.content — those must be absorbed too."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_v2_session(conn, "s2", now - 60_000, now - 60_000)
            tool_item = {
                "type": "tool", "name": "shell",
                "state": {"status": "completed", "metadata": {"exit": 0}},
                "time": {"created": now - 50_000, "ran": now - 50_000,
                         "completed": now - 45_000},
            }
            text_item = {"type": "text", "text": "hi",
                         "time": {"created": now - 44_000, "completed": now - 40_000}}
            add_v2_message(conn, "m1", "s2", "assistant", now - 60_000,
                           now - 10_000,
                           **v2_assistant_payload(now - 60_000, now - 10_000,
                                                  content=[tool_item, text_item]))
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)

        self.assertEqual(raw["v2_scan"]["parts"], 0)       # no session_part rows
        self.assertEqual(raw["v2_scan"]["inline_parts"], 2)
        self.assertEqual(len(raw["tool_parts"]), 1)
        self.assertEqual(raw["tool_parts"][0]["tool"], "bash")  # aliased
        self.assertEqual(raw["tool_parts"][0]["cmd_exit"], 0)
        # inline text part drives the streaming timing fields
        t = raw["turns"][0]
        self.assertEqual(t["ttft_ms"], max(0, (now - 50_000) - (now - 60_000)))
        self.assertEqual(t["stream_ms"], 4_000)

    def test_inline_skipped_when_part_rows_exist(self):
        """A message with session_part rows must NOT double-count its
        inline content copies."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_v2_session(conn, "s2", now, now)
            item = {"type": "tool", "name": "read",
                    "state": {"status": "completed"},
                    "time": {"created": now, "completed": now + 1}}
            add_v2_message(conn, "m1", "s2", "assistant", now, now + 2,
                           **v2_assistant_payload(now, now + 2, content=[item]))
            add_v2_tool_part(conn, "m1", "s2", 0, now, now + 1, "read")
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)
        self.assertEqual(raw["v2_scan"]["parts"], 1)
        self.assertEqual(raw["v2_scan"]["inline_parts"], 0)
        self.assertEqual(len(raw["tool_parts"]), 1)


class TestV2Compactions(unittest.TestCase):
    def test_dedupe_tolerance_window(self):
        """The migration re-stamps copied compactions by a few ms; a
        per-session tolerance window must count them once, while a
        genuinely new marker counts."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_session(conn, "s1", now - 900_000, now - 900_000)
            add_v2_session(conn, "s1", now - 900_000, now - 900_000)
            # v1 compaction at T; projection copy at T-1ms (observed drift)
            conn.execute(
                "INSERT INTO part VALUES ('p1','mX','s1',?,?,'"
                + json.dumps({"type": "compaction"}) + "')",
                (now, now),
            )
            add_v2_compaction(conn, "vc1", "s1", now - 1)
            # a genuinely new one, minutes later
            add_v2_compaction(conn, "vc2", "s1", now - 600_000)
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)

        stamps = sorted(c[0] for c in raw["compactions"])
        self.assertEqual(stamps, [now - 600_000, now])  # copy collapsed, new kept
        self.assertEqual(raw["v2_scan"]["compactions"], 1)

    def test_v2_only_session_compaction_counted(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_v2_session(conn, "s2", now - 60_000, now - 60_000)
            add_v2_compaction(conn, "vc1", "s2", now - 60_000)
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)
        self.assertEqual(raw["compactions"], [(now - 60_000, "s2")])


class TestV2Canary(unittest.TestCase):
    def test_v2_mode_not_false_flagged(self):
        """The original bug shape: v1 tables frozen 30 days, v2 store
        alive and fresh. Pre-fix this flagged primary_dead_shadow_alive;
        post-fix the scan reads v2, turns are fresh, canary is ok."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            old = _now_ms() - 30 * 86_400_000
            now = _now_ms()
            add_session(conn, "s1", old, old)  # frozen v1 session
            add_v2_session(conn, "s2", now - 60_000, now - 60_000)
            add_v2_message(conn, "m2", "s2", "assistant", now - 60_000,
                           now - 30_000,
                           **v2_assistant_payload(now - 60_000, now - 30_000))
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        cc = payload["data_canary"]
        self.assertTrue(cc["ok"], f"v2 mode must not false-flag: {cc}")
        self.assertEqual(cc["flags"], [])
        self.assertGreater(cc["session_message_rows"], 0)

    def test_v2_store_unread_flag(self):
        """v2 mode + rows in session_message, but zero rows match the
        assistant read (type-column drift / store moved on again) ->
        alive-but-unread sentinel."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_session(conn, "s1", now - 60_000, now - 60_000)
            add_v2_session(conn, "s2", now - 60_000, now - 60_000)
            # rows exist, but none carry type='assistant'
            add_v2_message(conn, "mu", "s2", "user", now - 60_000)
            add_v2_message(conn, "mx", "s2", "user", now - 59_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        cc = payload["data_canary"]
        self.assertFalse(cc["ok"])
        self.assertIn("v2_store_unread", cc["flags"])

    def test_v1_mode_flag_unchanged(self):
        """Guard: the bare-shadow fixture (no triple) keeps the old flag —
        this is the regression fence for the v1 path."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db, session_message_rows=2, with_session_message_table=True)
            old = _now_ms() - 30 * 86_400_000
            add_session(conn, "s1", old, old)
            add_turn(conn, "m1", "s1", old, 10, completed=old + 60_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)
        cc = payload["data_canary"]
        self.assertIn("primary_dead_shadow_alive", cc["flags"])


class TestV2MalformedRows(unittest.TestCase):
    """Finding-1 family: malformed / NULL v2 rows must neither raise nor
    double-count. The HTTP handlers only catch sqlite3.Error, so any
    TypeError escaping scan() resets every request."""

    def _base(self, tmp):
        db = os.path.join(tmp, "opencode.db")
        conn = make_db(db)
        add_v2_tables(conn)
        return db, conn

    def test_v2_compaction_null_time_created_skipped(self):
        """A NULL-stamped v2 compaction in a session that already has a
        stamped marker: no TypeError, no double count (the row carries no
        comparable stamp, so it is skipped outright)."""
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._base(tmp)
            now = _now_ms()
            add_session(conn, "s1", now - 60_000, now - 60_000)
            add_v2_session(conn, "s1", now - 60_000, now - 60_000)
            conn.execute(
                "INSERT INTO part VALUES ('p1','mX','s1',?,?,'"
                + json.dumps({"type": "compaction"}) + "')",
                (now, now),
            )
            # NULL time_created on the v2 copy — the finding-1 crash path
            conn.execute(
                "INSERT INTO session_message VALUES ('vc1','s1','compaction',0,NULL,NULL,?)",
                (json.dumps({"agent": "build"}),),
            )
            conn.commit()
            conn.close()
            raw, payload = aggregate_db(db)  # must not raise

        self.assertEqual(raw["compactions"], [(now, "s1")])
        self.assertEqual(raw["v2_scan"]["compactions"], 0)
        # aggregate survives too (NULL stamps never reach daily/top surfaces
        # as crashes — top_compactions tolerates them by convention)
        self.assertIn("top_compactions", payload)

    def test_v1_compaction_null_stamp_does_not_poison_baseline(self):
        """The reverse direction: a v1 compaction row with NULL
        time_created enters `compactions` by the historical v1 convention;
        it must not poison the v2 dedupe baseline (abs(tc - None) would
        raise). The stamped v2 marker is then counted as genuinely new."""
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._base(tmp)
            now = _now_ms()
            add_session(conn, "s1", now - 60_000, now - 60_000)
            add_v2_session(conn, "s1", now - 60_000, now - 60_000)
            conn.execute(
                "INSERT INTO part VALUES ('p1','mX','s1',NULL,NULL,'"
                + json.dumps({"type": "compaction"}) + "')"
            )
            add_v2_compaction(conn, "vc1", "s1", now)
            conn.commit()
            conn.close()
            raw, payload = aggregate_db(db)  # must not raise

        self.assertEqual(raw["compactions"], [(None, "s1"), (now, "s1")])
        self.assertEqual(raw["v2_scan"]["compactions"], 1)
        self.assertIsNotNone(payload)  # aggregate tolerates the NULL stamp

    def test_malformed_v2_part_rows_skipped(self):
        """Bad JSON and valid-JSON-wrong-shape part rows are skipped; the
        message is NOT marked covered, so an inline fallback still works."""
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._base(tmp)
            now = _now_ms()
            add_v2_session(conn, "s2", now - 60_000, now - 60_000)
            item = {"type": "tool", "name": "shell",
                    "state": {"status": "completed"},
                    "time": {"created": now, "completed": now + 1}}
            add_v2_message(conn, "mX", "s2", "assistant", now - 60_000,
                           now - 10_000,
                           **v2_assistant_payload(now - 60_000, now - 10_000,
                                                  content=[item]))
            # bad JSON ...
            conn.execute("INSERT INTO session_part VALUES ('mX','s2',0,'tool','c0',?,?,'{oops')",
                         (now, now))
            # ... and valid JSON of the wrong shape
            conn.execute("INSERT INTO session_part VALUES ('mX','s2',1,'tool','c1',?,?,'null')",
                         (now, now))
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)  # must not raise

        self.assertEqual(raw["v2_scan"]["parts"], 0)
        # bad part rows did not mark mX covered -> inline copy absorbed
        self.assertEqual(raw["v2_scan"]["inline_parts"], 1)
        self.assertEqual(len(raw["tool_parts"]), 1)

    def test_nondict_time_state_degrade_to_empty(self):
        """`time`/`state` arriving as list/str degrades to {} instead of
        killing the scan (_dict_or guard at the v2 parse sites)."""
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._base(tmp)
            now = _now_ms()
            add_v2_session(conn, "s2", now, now)
            add_v2_message(conn, "m1", "s2", "assistant", now, now + 2,
                           **v2_assistant_payload(now, now + 2))
            conn.execute(
                "INSERT INTO session_part VALUES ('m1','s2',0,'tool','c0',?,?,?)",
                (now, now + 1,
                 json.dumps({"type": "tool", "name": "shell",
                             "state": "oops", "time": [1, 2]})),
            )
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)  # must not raise

        self.assertEqual(raw["v2_scan"]["parts"], 1)
        self.assertEqual(len(raw["tool_parts"]), 1)
        tp = raw["tool_parts"][0]
        self.assertEqual(tp["tool"], "bash")  # alias still applied
        self.assertIsNone(tp["start"])        # timings degraded to absent
        self.assertIsNone(tp["end"])

    def test_malformed_v2_message_row_skipped(self):
        """Bad JSON in an assistant message row: counted as seen (the type
        filter matched it) but not parsed; scan must not raise."""
        with tempfile.TemporaryDirectory() as tmp:
            db, conn = self._base(tmp)
            now = _now_ms()
            add_v2_session(conn, "s2", now, now)
            conn.execute("INSERT INTO session_message VALUES ('m1','s2','assistant',0,?,?,'{oops')",
                         (now, now))
            conn.execute("INSERT INTO session_message VALUES ('m2','s2','assistant',0,?,?,'null')",
                         (now, now))
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)  # must not raise

        self.assertEqual(raw["v2_scan"]["turns_seen"], 2)
        self.assertEqual(raw["v2_scan"]["turns_parsed"], 0)
        self.assertEqual(raw["turns"], [])


class TestV2DedupeBoundary(unittest.TestCase):
    def test_one_second_boundary(self):
        """<1s across stores = copied marker (deduped); 2s = genuinely new
        (counted). Pins the _COMPACTION_DEDUP_MS invariant from both sides
        with one session: stamp T, copy at T+999ms, new one at T+2000ms."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            add_session(conn, "s1", now - 600_000, now - 600_000)
            add_v2_session(conn, "s1", now - 600_000, now - 600_000)
            conn.execute(
                "INSERT INTO part VALUES ('p1','mX','s1',?,?,'"
                + json.dumps({"type": "compaction"}) + "')",
                (now, now),
            )
            add_v2_compaction(conn, "vc1", "s1", now + 999)   # copy: deduped
            add_v2_compaction(conn, "vc2", "s1", now + 2000)  # new: counted
            conn.commit()
            conn.close()
            raw, _ = aggregate_db(db)

        self.assertEqual(sorted(c[0] for c in raw["compactions"]), [now, now + 2000])
        self.assertEqual(raw["v2_scan"]["compactions"], 1)


class TestV2Windowed(unittest.TestCase):
    def test_window_filters_merged_store(self):
        """Windowing x merge: a v1 turn outside the window drops out, a v2
        session/turn/tool/compaction inside it survives, and the windowed
        payload reflects the merged store."""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            # v1 side: old session + turn, outside a [now-3h, now) window
            add_session(conn, "s1", now - 86_400_000, now - 86_400_000)
            add_turn(conn, "m1", "s1", now - 5 * 3_600_000, 10,
                     completed=now - 5 * 3_600_000 + 60_000)
            # v2 side: fresh session, in-window turn + tool part + compaction
            add_v2_session(conn, "s2", now - 7_200_000, now - 60_000, tokens_out=7)
            add_v2_message(conn, "m2", "s2", "assistant", now - 3_600_000,
                           now - 3_000_000,
                           **v2_assistant_payload(now - 3_600_000, now - 3_000_000,
                                                  out=7))
            add_v2_tool_part(conn, "m2", "s2", 0, now - 3_500_000, now - 3_400_000,
                             "shell", ran=now - 3_500_000, completed=now - 3_400_000)
            add_v2_compaction(conn, "vc1", "s2", now - 7_200_000)
            conn.commit()
            conn.close()

            raw = server.scan(db)
            start = now - 3 * 3_600_000   # m1 (5h old) out; m2 (1h old) in
            end = now + 60_000
            payload = server.aggregate(raw, start, end)

        self.assertEqual(payload["n_turns"], 1)        # only the v2 turn
        self.assertEqual(payload["n_sessions"], 1)     # only s2 (v2-only)
        tools = {t["tool"]: t for t in payload["tools"]}
        self.assertIn("bash", tools)                   # v2 part inherited window
        self.assertEqual(tools["bash"]["calls"], 1)
        self.assertEqual(sum(r["compactions"] for r in payload["daily"]), 1)


class TestV2CanaryFreshInstall(unittest.TestCase):
    def test_no_flag_when_store_has_no_sessions(self):
        """Fresh-install guard: the v2 triple exists and session_message
        carries rows, but zero merged sessions — bootstrap/orphan noise,
        nothing a user could have read yet. Must NOT flag v2_store_unread.
        (v1-mode canary fixtures are untouched by this guard.)"""
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            add_v2_tables(conn)
            now = _now_ms()
            # rows in the store ... but no sessions in either store
            add_v2_message(conn, "mu1", "ses_ghost", "user", now - 60_000)
            add_v2_message(conn, "mu2", "ses_ghost", "user", now - 59_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        cc = payload["data_canary"]
        self.assertTrue(cc["ok"], f"fresh install must not flag: {cc}")
        self.assertEqual(cc["flags"], [])
        self.assertGreater(cc["session_message_rows"], 0)


if __name__ == "__main__":
    unittest.main()