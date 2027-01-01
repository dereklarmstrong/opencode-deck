"""Round r1 — data reliability tests.

Batch 1: A2 scan atomicity, A8 TTFT guard, A11 schema-drift canary,
A14 zero-token interrupted turns.
Batch 2: A3 zombie-turn tool wall + longest turn, A4 task -> subagent_time,
A1-4 fastest-endpoint decode ranking, A1 metric identity, A1/A9 UI
metric-family labels (source-level guards on index.html).
Batch 4: A7 full in-flight list (newest first, stale excluded, phases,
staleness cue + UI source guards), A10 turn-level attribution from message
rows (all-time/windowed one source of truth, frozen keys untouched, UI
source guards), plus the remaining A21 edge cases.

Each test builds its own synthetic opencode.db (or raw scan dict) in a temp
dir; the real DB is never touched. Every test fails against the pre-fix code.
"""

import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from opencode_deck import server  # noqa: E402


def _now_ms():
    return int(time.time() * 1000)


def make_db(path, session_message_rows=None, with_session_message_table=False):
    """Create the three tables `scan()` reads. `session_message` (the newer
    opencode shadow table) is created only on request; rows are bare ids."""
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, parent_id TEXT, directory TEXT, title TEXT, agent TEXT, model TEXT,
      cost REAL, tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      time_created INTEGER, time_updated INTEGER
    );
    CREATE TABLE message (
      id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT
    );
    CREATE TABLE part (
      id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER,
      time_updated INTEGER, data TEXT
    );
    """)
    if with_session_message_table:
        conn.execute("CREATE TABLE session_message (id TEXT)")
        for i in range(session_message_rows or 0):
            conn.execute("INSERT INTO session_message VALUES (?)", (f"sm{i}",))
    conn.commit()
    return conn


def add_session(conn, sid, created, updated, directory="/tmp/deck-fixture/x",
                title="T", agent="build", model=None):
    model = model or json.dumps({"id": "test-27b", "providerID": "vader", "variant": ""})
    conn.execute(
        "INSERT INTO session (id, parent_id, directory, title, agent, model, "
        "cost, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?)",
        (sid, None, directory, title, agent, model, 0.0, created, updated),
    )


def add_turn(conn, mid, sid, created, out, completed=None, error=None, model=("test-27b", "vader")):
    payload = {
        "role": "assistant", "agent": "build",
        "modelID": model[0], "providerID": model[1],
        "tokens": {"input": 50, "output": out, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        "cost": 0,
        "time": {"created": created} if completed is None else {"created": created, "completed": completed},
    }
    if error:
        payload["error"] = error
    conn.execute("INSERT INTO message VALUES (?,?,?,?,?)", (mid, sid, created, created, json.dumps(payload)))


def add_text_part(conn, pid, mid, sid, created, updated):
    conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                 (pid, mid, sid, created, updated, json.dumps({"type": "text"})))


def add_tool_part(conn, pid, mid, sid, created, updated, tool, status="completed",
                  start=None, end=None):
    t = {}
    if start is not None:
        t["start"] = start
    if end is not None:
        t["end"] = end
    conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                 (pid, mid, sid, created, updated,
                  json.dumps({"type": "tool", "tool": tool, "callID": pid,
                              "state": {"status": status, "time": t}})))


def aggregate_db(db):
    raw = server.scan(db)
    return raw, server.aggregate(raw, None, None)


class _RecordingConn:
    """Delegates to a real connection, recording the first keyword of every
    statement so tests can assert transaction shape (A2)."""

    def __init__(self, real):
        self._real = real
        self.log = []

    def execute(self, sql, *args):
        self.log.append(sql.lstrip().split(None, 1)[0].upper())
        return self._real.execute(sql, *args)

    def close(self):
        self._real.close()

    @property
    def row_factory(self):
        return self._real.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._real.row_factory = value


class TestScanAtomicity(unittest.TestCase):
    """A2: the session/message/part reads must run inside one read
    transaction so a concurrent writer cannot interleave partial results."""

    def test_scan_reads_in_one_read_transaction(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            add_session(conn, "s1", now - 3600_000, now - 3590_000)
            add_turn(conn, "m1", "s1", now - 3600_000, 100, completed=now - 3590_000)
            conn.commit()
            conn.close()

            real_connect = server.sqlite3.connect
            holder = {}

            def fake_connect(path, *a, **k):
                holder["conn"] = _RecordingConn(real_connect(path, *a, **k))
                return holder["conn"]

            stub = types.SimpleNamespace(connect=fake_connect, Row=server.sqlite3.Row)
            with mock.patch.object(server, "sqlite3", stub):
                raw = server.scan(db)

        log = holder["conn"].log
        self.assertEqual(log[0], "BEGIN")
        self.assertEqual(log[-1], "COMMIT")
        self.assertTrue(all(s == "SELECT" for s in log[1:-1]), f"unexpected statements: {log}")
        self.assertGreaterEqual(log.count("SELECT"), 3, "session/message/part not all read")
        self.assertEqual(len(raw["turns"]), 1)
        self.assertEqual(len(raw["sessions"]), 1)

    def test_windowed_projects_survives_missing_session(self):
        """A turn whose session row is absent from the scan snapshot must
        degrade (skip its tokens) instead of 500ing the windowed request."""
        now = _now_ms()
        c = now - 3600_000
        s1 = {
            "parent": None, "dir": "/tmp/deck-fixture/x", "title": "T", "agent": "build",
            "model": {"id": "test-27b", "providerID": "vader"},
            "tokens": 0, "created": c, "updated": c + 1000,
        }

        def turn(mid, sid, out):
            return {
                "msg_id": mid, "session": sid, "created": c, "completed": c + 10_000,
                "agent": "build", "model": ("test-27b", "vader"),
                "in": 100, "out": out, "reason": 0, "cache_r": 0,
                "error": None, "err_status": None, "err_url": None,
                "ttft_ms": None, "gen_start_ms": None, "gen_end_ms": None,
                "gen_span_ms": None, "last_part_ms": None,
            }

        raw = {
            "db": "/tmp/x.db",
            "sessions": {"s1": s1},
            "turns": [turn("m1", "missing-sid", 10), turn("m2", "s1", 20)],
            "tool_parts": [],
            "compactions": [],
            "tool_time": {},
            "now_ms": c + 3_600_000,
            "scan_ms": 0,
            "scan_rows": {"sessions": 1, "turns": 2, "tool_parts": 0},
            "session_message_rows": None,
            "latest_turn": c,
            "latest_session": c + 1000,
        }
        # pre-fix: KeyError at the windowed projects loop
        payload = server.aggregate(raw, c - 60_000, c + 600_000)
        self.assertEqual([p["dir"] for p in payload["projects"]], ["/tmp/deck-fixture/x"])
        self.assertEqual(payload["projects"][0]["tokens"], 120)  # only m2 (in 100 + out 20)


class TestDeadShellTurns(unittest.TestCase):
    """A14: zero-output never-completed turns are out of n_turns and the
    error-rate denominators; turns with output tokens are kept."""

    def test_dead_shell_excluded_counts_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            add_session(conn, "s1", now - 7_200_000, now - 3_600_000)
            add_turn(conn, "m1", "s1", now - 7_200_000, 100, completed=now - 7_190_000)  # normal
            add_turn(conn, "m2", "s1", now - 7_000_000, 0, error={  # interrupted shell + error
                "name": "APIError", "data": {"statusCode": 429}})
            add_turn(conn, "m3", "s1", now - 6_800_000, 10)  # m3-style: out tokens, never completed
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        self.assertEqual(payload["n_turns"], 2)
        # m3-style turn kept: its 10 out tokens are counted
        self.assertEqual(payload["total_out"], 110)
        m = payload["models"][0]
        self.assertEqual(m["label"], "test-27b @ vader")
        self.assertEqual(m["turns"], 2)
        # the dead shell's error must not poison the error-rate denominator
        self.assertEqual(m["errors"], 0)
        self.assertEqual(m["error_rate"], 0.0)
        # denominator consistency: agents turns == n_turns
        self.assertEqual(sum(a["turns"] for a in payload["agents"]), payload["n_turns"])
        self.assertEqual(sum(m2["turns"] for m2 in payload["models"]), payload["n_turns"])


class TestTtftGuard(unittest.TestCase):
    """A8: a pathological wait (> 3600 s) never feeds recent_ttft_avg10, but
    the per-turn row still carries the raw value."""

    def test_20h_wait_excluded_from_avg(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 7_200_000
            add_session(conn, "s1", t0, now)
            # turn 1: healthy — 5 s wait, 60 s pure
            add_turn(conn, "m1", "s1", t0, 300, completed=t0 + 60_000)
            add_text_part(conn, "p1", "m1", "s1", t0 + 5_000, t0 + 55_000)
            # turn 2: 20 h (malformed/future) first-part timestamp -> ttft 72000 s
            t2 = t0 + 120_000
            add_turn(conn, "m2", "s1", t2, 300, completed=t2 + 60_000)
            add_text_part(conn, "p2", "m2", "s1", t2 + 72_000_000, t2 + 72_000_000 + 1_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        # pre-fix: mean(5.0, 72000.0) = 36002.5
        self.assertEqual(payload["recent_ttft_avg10"], 5.0)
        # per-turn row still shows the raw wait (with a UI marker)
        by_ts = {r["ts"]: r for r in payload["recent_tps"]}
        self.assertEqual(by_ts[t2 + 60_000]["ttft"], 72000.0)


class TestDataCanary(unittest.TestCase):
    """A11: flag when the newer session_message shadow table is alive but the
    scanned message source is stale; quiet when the source is healthy."""

    def _build(self, tmp, shadow_rows, turn_age_ms, session_age_ms, with_table):
        db = os.path.join(tmp, "opencode.db")
        conn = make_db(db, session_message_rows=shadow_rows, with_session_message_table=with_table)
        now = _now_ms()
        add_session(conn, "s1", now - turn_age_ms, now - session_age_ms)
        add_turn(conn, "m1", "s1", now - turn_age_ms, 10, completed=now - turn_age_ms + 60_000)
        conn.commit()
        conn.close()
        return aggregate_db(db)[1]

    def test_flags_stale_primary_with_live_shadow(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = self._build(tmp, shadow_rows=2, turn_age_ms=30 * 86_400_000,
                                  session_age_ms=1_000, with_table=True)
        cc = payload["data_canary"]
        self.assertFalse(cc["ok"])
        self.assertIn("primary_dead_shadow_alive", cc["flags"])
        self.assertIn("sessions_ahead_of_turns", cc["flags"])
        self.assertEqual(cc["session_message_rows"], 2)

    def test_quiet_when_shadow_table_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = self._build(tmp, shadow_rows=None, turn_age_ms=3_600_000,
                                  session_age_ms=3_600_000, with_table=False)
        cc = payload["data_canary"]
        self.assertTrue(cc["ok"])
        self.assertEqual(cc["flags"], [])
        self.assertIsNone(cc["session_message_rows"])

    def test_quiet_when_shadow_table_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = self._build(tmp, shadow_rows=0, turn_age_ms=30 * 86_400_000,
                                  session_age_ms=30 * 86_400_000, with_table=True)
        cc = payload["data_canary"]
        self.assertTrue(cc["ok"], f"empty shadow table must not flag: {cc}")
        self.assertEqual(cc["flags"], [])
        self.assertEqual(cc["session_message_rows"], 0)

    def test_quiet_when_both_sources_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = self._build(tmp, shadow_rows=3, turn_age_ms=3_600_000,
                                  session_age_ms=1_800_000, with_table=True)
        cc = payload["data_canary"]
        self.assertTrue(cc["ok"], f"dual-write must not flag: {cc}")
        self.assertEqual(cc["flags"], [])


class TestZombieTurnWall(unittest.TestCase):
    """A3: tool parts owned by a turn that generated no work never feed
    wall/latency (the 181 h zombie's batch-stamped end) while still counting
    as calls; orphan parts still count; and a zero-output batch-stamped turn
    cannot set the longest-turn record."""

    def test_zombie_parts_excluded_orphan_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 86_400_000
            add_session(conn, "s1", t0, now)
            # normal completed turn with a 60 s bash part
            add_turn(conn, "m1", "s1", t0, 100, completed=t0 + 60_000)
            add_tool_part(conn, "p1", "m1", "s1", t0, t0 + 60_000, "bash",
                          start=t0 + 1000, end=t0 + 61_000)
            # zombie: never-completed turn whose part end was batch-stamped
            # 3 days after its start
            add_turn(conn, "m2", "s1", t0 + 120_000, 0)
            add_tool_part(conn, "p2", "m2", "s1", t0 + 120_000, t0 + 3 * 86_400_000,
                          "bash", start=t0 + 130_000, end=t0 + 130_000 + 3 * 86_400_000)
            # orphan part (owning message absent from the scan) — still counts
            add_tool_part(conn, "p3", "mX", "s1", t0 + 200_000, t0 + 260_000, "bash",
                          start=t0 + 200_000, end=t0 + 260_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        bash = [t for t in payload["tools"] if t["tool"] == "bash"]
        self.assertEqual(len(bash), 1)
        # the zombie part still counts as a call (verdict: only wall/latency/
        # longest-turn/tps are excluded for not-completed turns), but its
        # batch-stamped 3-day span never reaches wall or p95
        self.assertEqual(bash[0]["calls"], 3)      # m1 part + zombie part + orphan
        self.assertEqual(bash[0]["wall_s"], 120.0)  # 60 + 60; the 3-day span is gone
        self.assertEqual(bash[0]["p95_s"], 60.0)
        self.assertEqual(payload["subagent_time"], {"total_s": 0.0, "share_of_wall": 0.0})

    def test_batch_stamped_zombie_not_longest_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 20 * 86_400_000
            add_session(conn, "s1", t0, now, title="Real work")
            # 2 h real turn
            add_turn(conn, "m1", "s1", t0, 1000, completed=t0 + 7_200_000)
            # the 181 h zombie: completion batch-stamped at session close,
            # zero output tokens, dangling task part
            zc = t0 + 8_000_000
            add_turn(conn, "m2", "s1", zc, 0, completed=zc + 181 * 3_600_000)
            add_tool_part(conn, "p1", "m2", "s1", zc, zc + 181 * 3_600_000, "task",
                          start=zc + 100_000, end=zc + 181 * 3_600_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        # pre-fix: "Longest turn: 181.0 h in Real work."
        self.assertEqual(
            [i for i in payload["insights"] if i.startswith("Longest turn:")],
            ["Longest turn: 2.0 h in Real work."],
        )
        # the zombie's dangling task part is NOT subagent time either: the
        # A3 stale rule (turn generated no work) applies to subagent_time as
        # well — a 181 h batch-stamped span is an artifact, not subagent work
        # (round r1 implementation refinement of verdict judgment call #3)
        self.assertNotIn("task", [t["tool"] for t in payload["tools"]])
        self.assertEqual(payload["subagent_time"],
                         {"total_s": 0.0, "share_of_wall": None})


    def test_zero_output_batch_stamped_turn_wall_excluded(self):
        # the real-DB zombie class: completion IS present (batch-stamped at
        # session close), out=0, a tool part whose end equals the stamp
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 86_400_000
            add_session(conn, "s1", t0, now)
            add_turn(conn, "m1", "s1", t0, 0, completed=t0 + 100_000)
            add_tool_part(conn, "p1", "m1", "s1", t0, t0 + 100_000, "bash",
                          start=t0 + 1000, end=t0 + 100_000)  # end = the stamp
            add_turn(conn, "m2", "s1", t0 + 200_000, 50, completed=t0 + 220_000)
            add_tool_part(conn, "p2", "m2", "s1", t0 + 200_000, t0 + 220_000, "bash",
                          start=t0 + 201_000, end=t0 + 206_000)  # real 5 s
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        bash = [t for t in payload["tools"] if t["tool"] == "bash"]
        self.assertEqual(bash[0]["calls"], 2)   # the stamped part still counts as a call
        self.assertEqual(bash[0]["wall_s"], 5.0)  # ...but its span never reaches wall
        self.assertEqual(bash[0]["p95_s"], 5.0)


class TestTaskSubagentReclass(unittest.TestCase):
    """A4: `task` parts are subagent spawns — out of tools[] and the
    wall-share insight, counted in subagent_time instead."""

    def test_task_out_of_tools_in_subagent_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 7_200_000
            add_session(conn, "s1", t0, now)
            add_turn(conn, "m1", "s1", t0, 100, completed=t0 + 300_000)
            add_tool_part(conn, "p1", "m1", "s1", t0, t0 + 300_000, "bash",
                          start=t0 + 1_000, end=t0 + 11_000)   # 10 s
            add_tool_part(conn, "p2", "m1", "s1", t0, t0 + 300_000, "task",
                          start=t0 + 20_000, end=t0 + 120_000)  # 100 s
            add_tool_part(conn, "p3", "m1", "s1", t0, t0 + 300_000, "task",
                          status="error", start=t0 + 130_000, end=t0 + 160_000)  # 30 s
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        self.assertNotIn("task", [t["tool"] for t in payload["tools"]])
        bash = [t for t in payload["tools"] if t["tool"] == "bash"]
        self.assertEqual(bash[0]["calls"], 1)
        self.assertEqual(bash[0]["wall_s"], 10.0)
        st = payload["subagent_time"]
        self.assertEqual(st["total_s"], 130.0)
        self.assertEqual(st["share_of_wall"], 0.929)  # 130 / (10 + 130)
        # the wall-share insight sees only the tool wall
        self.assertEqual(
            [i for i in payload["insights"] if "% of all tool wall-time" in i],
            ["bash ate 100% of all tool wall-time (0.0 h)."],
        )

    def test_zombie_task_part_excluded_from_subagent_time(self):
        # A3 x A4: a `task` part owned by a turn that generated no work
        # (zero output, completion batch-stamped at session close) must not
        # pollute subagent_time — same stale rule as the tool wall.
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 86_400_000
            add_session(conn, "s1", t0, now)
            # healthy turn: 100 s of subagent work
            add_turn(conn, "m1", "s1", t0, 100, completed=t0 + 300_000)
            add_tool_part(conn, "p1", "m1", "s1", t0, t0 + 300_000, "task",
                          start=t0 + 20_000, end=t0 + 120_000)  # 100 s
            # zombie turn: zero output, batch-stamped 3-day completion,
            # dangling 3-day task span (the 181 h artifact class)
            zc = t0 + 400_000
            add_turn(conn, "m2", "s1", zc, 0, completed=zc + 3 * 86_400_000)
            add_tool_part(conn, "p2", "m2", "s1", zc, zc + 3 * 86_400_000, "task",
                          start=zc + 10_000, end=zc + 10_000 + 3 * 86_400_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        # pre-fix: 100 + 259200 = 259300.0
        self.assertEqual(payload["subagent_time"]["total_s"], 100.0)
        self.assertNotIn("task", [t["tool"] for t in payload["tools"]])


class TestFastestEndpointDecode(unittest.TestCase):
    """A1-4: the fastest-endpoint insight ranks on DECODE tok/s with a
    per-endpoint effective fallback — one metric family per surface."""

    def _turn(self, conn, mid, sid, c, model, out, wall_ms, span_ms=None):
        add_turn(conn, mid, sid, c, out, completed=c + wall_ms, model=model)
        if span_ms is not None:  # one text part bounding the streaming span
            conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                         (mid + "-t", mid, sid, c + 1000, c + 1000 + span_ms,
                          json.dumps({"type": "text"})))

    def test_decode_ranking_beats_effective(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 7_200_000
            add_session(conn, "s1", t0, now)
            add_session(conn, "s2", t0, now)
            for i in range(5):
                # A: effective 50, decode 25 (slow streaming span)
                self._turn(conn, f"ma{i}", "s1", t0 + i * 600_000,
                           ("test-27b", "vader"), 500, 10_000, span_ms=20_000)
                # B: effective 30, decode 60 (fast streaming span)
                self._turn(conn, f"mb{i}", "s2", t0 + i * 600_000,
                           ("gpt-x", "openai"), 300, 10_000, span_ms=5_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        gen = {g["endpoint"]: g for g in payload["gen_tps_by_endpoint"]}
        self.assertEqual(gen["test-27b @ vader"],
                         {"endpoint": "test-27b @ vader", "tps_median": 25.0, "tps_samples": 5})
        self.assertEqual(gen["gpt-x @ openai"],
                         {"endpoint": "gpt-x @ openai", "tps_median": 60.0, "tps_samples": 5})
        # pre-fix (effective ranking): "test-27b @ vader — 50 tok/s median over 5 turns."
        self.assertEqual(
            [i for i in payload["insights"] if i.startswith("Fastest endpoint:")],
            ["Fastest endpoint: gpt-x @ openai — 60 decode tok/s median over 5 turns."],
        )

    def test_effective_fallback_when_no_streaming(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 7_200_000
            add_session(conn, "s1", t0, now)
            add_session(conn, "s2", t0, now)
            for i in range(5):
                # A: has streaming — decode 25 (effective 50)
                self._turn(conn, f"ma{i}", "s1", t0 + i * 600_000,
                           ("test-27b", "vader"), 500, 10_000, span_ms=20_000)
                # C: no text parts at all — effective 40 only
                self._turn(conn, f"mc{i}", "s2", t0 + i * 600_000,
                           ("gpt-x", "openai"), 400, 10_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        gen = {g["endpoint"]: g for g in payload["gen_tps_by_endpoint"]}
        # only the streaming endpoint appears in the decode table
        self.assertEqual(list(gen), ["test-27b @ vader"])
        # C falls back to the effective family and wins 40 > 25
        self.assertEqual(
            [i for i in payload["insights"] if i.startswith("Fastest endpoint:")],
            ["Fastest endpoint: gpt-x @ openai — 40 tok/s median over 5 turns."],
        )


class TestMetricIdentity(unittest.TestCase):
    """A1: the value labeled decode is decode ((out+reason)/streaming span),
    the value labeled effective is out/wall-minus-tools — two genuinely
    different quantities, consistent across every payload field."""

    def test_families_differ_and_are_consistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "opencode.db")
            conn = make_db(db)
            now = _now_ms()
            t0 = now - 7_200_000
            add_session(conn, "s1", t0, now)
            # 4 turns: 20 s wall, 10 s streaming span -> effective 25, decode 50
            for i in range(4):
                c = t0 + i * 600_000
                add_turn(conn, f"m{i}", "s1", c, 500, completed=c + 20_000)
                add_text_part(conn, f"p{i}", f"m{i}", "s1", c + 1000, c + 11_000)
            conn.commit()
            conn.close()
            _, payload = aggregate_db(db)

        for r in payload["recent_tps"]:
            # per-row identity: each family is its own quantity
            self.assertLess(abs(r["gen_tps"] - r["out"] / r["gen_dur"]), 0.06)
            self.assertLess(abs(r["tps"] - r["out"] / r["dur"]), 0.06)
            self.assertNotEqual(r["gen_tps"], r["tps"],
                                "decode and effective aliased to one value")
        self.assertEqual(payload["median_gen_tps"], 50.0)
        self.assertEqual(payload["median_tps"], 25.0)
        self.assertEqual(payload["recent_gen_tps_avg10"], 50.0)
        self.assertEqual(payload["recent_tps_avg10"], 25.0)
        self.assertEqual(payload["gen_tps_by_endpoint"],
                         [{"endpoint": "test-27b @ vader", "tps_median": 50.0, "tps_samples": 4}])


class TestUiMetricFamilies(unittest.TestCase):
    """A1 + A9 (UI): one metric family per surface, no unlabeled tok/s, no
    sums-to claim on the tokens KPI. The UI is a single static file, so
    these are source-level guards."""

    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "opencode_deck", "static", "index.html")) as f:
            cls.html = f.read()

    def test_hud_chart_is_decode_only(self):
        # the per-turn series must not backfill decode-missing turns with
        # wall-clock values (mixed families in one series)
        self.assertNotIn("x.gen_tps != null ? x.gen_tps : x.tps", self.html)
        self.assertIn('label: "decode tok/s"', self.html)
        # missing-streaming caption + one-line gloss
        self.assertIn("recent turns had no streaming data", self.html)
        self.assertIn("decode = model streaming span only", self.html)
        # reference line is the median of the plotted decode points
        self.assertIn('"median (decode, "', self.html)

    def test_no_unlabeled_tok_s(self):
        self.assertNotIn('label: "tok/s (n)"', self.html)
        self.assertIn("effective tok/s", self.html)
        # HUD big-number fallback + chip fallbacks are labeled effective
        self.assertIn('"tok/s effective"', self.html)
        self.assertIn('"avg effective (10)"', self.html)
        self.assertIn('"median effective"', self.html)

    def test_median_card_is_client_decode_median(self):
        # A1-5: the frozen median_turn_s is no longer presented as "the" median
        self.assertNotIn("d.median_turn_s", self.html)
        self.assertIn("median turn (decode, recent", self.html)

    def test_token_kpi_breakdown_not_sum(self):
        m = re.search(r"\[fmtK\(d\.total_tokens\)[^\]]*\]", self.html)
        self.assertIsNotNone(m, "tokens KPI line not found")
        line = m.group(0)
        for comp in ("total_in", "total_out", "total_reason", "total_cache_r"):
            self.assertIn(comp, line, f"component {comp} missing from the breakdown")
        self.assertNotIn("sum", line.lower(), "KPI subline must not claim a sum")


def _add_step_start_part(conn, pid, mid, sid, created, updated):
    conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                 (pid, mid, sid, created, updated, json.dumps({"type": "step-start"})))


def _add_message(conn, mid, sid, created, completed, agent, model, in_tok, out_tok,
                 reason=0, cache_r=0, error=None):
    """Full-control message-row insert (the add_turn helper hardcodes
    agent/tokens); used for attribution fixtures."""
    payload = {
        "role": "assistant", "agent": agent,
        "modelID": model[0], "providerID": model[1],
        "tokens": {"input": in_tok, "output": out_tok, "reasoning": reason,
                   "cache": {"read": cache_r, "write": 0}},
        "cost": 0,
        "time": {"created": created} if completed is None
        else {"created": created, "completed": completed},
    }
    if error:
        payload["error"] = error
    conn.execute("INSERT INTO message VALUES (?,?,?,?,?)",
                 (mid, sid, created, created, json.dumps(payload)))


class TestInFlightList(unittest.TestCase):
    """A7 (A21): recent_in_progress is the FULL active in-flight list —
    newest first, stale in-progress turns excluded, per-entry phase/anchor,
    and the scan timestamp is available as the staleness cue."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "inflight.db")
        self.conn = make_db(self.db)
        now = _now_ms()
        self.T = {
            # mid -> (created_ms, part spec: ("text"|"step", part_created, part_updated))
            "m0": (now - 60_000, ("text", now - 60_000, now - 30_000)),        # generating
            "m1": (now - 120_000, ("text", now - 120_000, now - 60_000)),      # generating, other model
            "m2": (now - 180_000, ("step", now - 180_000, now - 120_000)),     # waiting
            "m3": (now - 240_000, ("text", now - 240_000, now - 180_000)),     # generating
            "m4": (now - 300_000, ("step", now - 300_000, now - 240_000)),     # waiting
            "m5": (now - 540_000, ("text", now - 480_000, now - 240_000)),     # generating via part activity
            "m9": (now - 2 * 86_400_000, ("text", now - 2 * 86_400_000, now - 2 * 86_400_000)),  # stale
        }
        for mid, (created, (ptype, pc, pu)) in self.T.items():
            sid = f"s{mid[1]}"
            add_session(self.conn, sid, created, created)
            model = ("test-32b", "vader") if mid == "m1" else ("test-27b", "vader")
            add_turn(self.conn, mid, sid, created, 0, model=model)
            if ptype == "text":
                add_text_part(self.conn, f"p-{mid}", mid, sid, pc, pu)
            else:
                _add_step_start_part(self.conn, f"p-{mid}", mid, sid, pc, pu)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _all(self):
        _, d = aggregate_db(self.db)
        return d

    def test_all_six_served_newest_first(self):
        d = self._all()
        self.assertEqual(d["recent_in_flight"], 6)
        self.assertEqual(len(d["recent_in_progress"]), 6)
        # newest first by turn start
        started = [e["started"] for e in d["recent_in_progress"]]
        self.assertEqual(started, sorted(started, reverse=True))
        self.assertEqual(started[0], self.T["m0"][0])
        # exactly the six active turns — the 2-day-old stale one is out
        by_started = {e["started"]: e for e in d["recent_in_progress"]}
        for mid, (created, _spec) in self.T.items():
            if mid == "m9":
                self.assertNotIn(created, by_started)
            else:
                self.assertIn(created, by_started)

    def test_per_entry_fields_phases_and_anchors(self):
        d = self._all()
        by_started = {e["started"]: e for e in d["recent_in_progress"]}
        now = _now_ms()
        # generating: anchor = gen start (min text-part time_created)
        e0 = by_started[self.T["m0"][0]]
        self.assertEqual(e0["phase"], "generating")
        self.assertEqual(e0["phase_anchor_ms"], self.T["m0"][1][1])
        # m5: turn started 9 min ago but gen started 8 min ago — the anchor
        # must be the gen start, not the turn start
        e5 = by_started[self.T["m5"][0]]
        self.assertEqual(e5["phase"], "generating")
        self.assertEqual(e5["phase_anchor_ms"], self.T["m5"][1][1])
        # waiting: step-start only, anchor = turn start
        for mid in ("m2", "m4"):
            e = by_started[self.T[mid][0]]
            self.assertEqual(e["phase"], "waiting")
            self.assertEqual(e["phase_anchor_ms"], self.T[mid][0])
        # per-entry model/endpoint
        self.assertEqual(by_started[self.T["m1"][0]]["model"], "test-32b")
        self.assertEqual(by_started[self.T["m1"][0]]["end"], "test-32b @ vader")
        self.assertEqual(by_started[self.T["m0"][0]]["end"], "test-27b @ vader")
        # phase_elapsed_s tracks the anchor (server now, ~test now)
        for e in d["recent_in_progress"]:
            expected = max(0, (now - e["phase_anchor_ms"]) / 1000)
            self.assertAlmostEqual(e["phase_elapsed_s"], expected, delta=3)

    def test_scan_timestamp_available(self):
        # the "as of HH:MM" cue: top-level raw_scan_ts is the scan the list
        # was computed from (attached at the HTTP layer)
        from test_api import ServerClient
        client = ServerClient(self.db)
        try:
            status, body = client.get("/api/all")
            self.assertEqual(status, 200)
            d = json.loads(body)
            self.assertGreater(d["raw_scan_ts"], 0)
            self.assertAlmostEqual(d["raw_scan_ts"] * 1000, _now_ms(), delta=10_000)
            # the list and the scan ts come from the same response
            self.assertEqual(d["recent_in_flight"], len(d["recent_in_progress"]))
        finally:
            client.close()

    def test_ui_full_list_source_guard(self):
        # source-level guard: the active zone renders the list, the 5-min
        # window tooltip, and the scan-time cue
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "opencode_deck", "static", "index.html")) as f:
            html = f.read()
        self.assertIn("concurrent turns in the last 5 minutes", html)
        self.assertIn("as of ", html)
        self.assertIn("inflight", html)


class TestAttribution(unittest.TestCase):
    """A10 (A21): turn-level attribution from message rows — one source of
    truth for all-time and windowed, additive (frozen agents/models keep
    their session-row semantics)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "attrib.db")
        self.conn = make_db(self.db)
        today = date.today()
        yesterday = today - timedelta(days=1)
        self.y0 = int(datetime.combine(yesterday, datetime.min.time()).timestamp() * 1000)
        self.t0 = int(datetime.combine(today, datetime.min.time()).timestamp() * 1000)
        # compaction session: NO session token counters (the dishonest-0 case)
        add_session(self.conn, "s_comp", self.y0 + 3_600_000, self.y0 + 7_200_000,
                    agent="compaction")
        # build session: session-row counters (the frozen view is
        # session-lifetime, so it overstates this turn's actual work)
        add_session(self.conn, "s_build", self.t0 + 1_800_000, self.t0 + 1_860_000,
                    agent="build")
        self.conn.execute(
            "UPDATE session SET tokens_input=999999, tokens_output=88888 "
            "WHERE id='s_build'",
        )
        # yesterday: compaction did real work — one completed turn + one
        # dead-shell failed request
        _add_message(self.conn, "m1", "s_comp", self.y0 + 3_600_000,
                     self.y0 + 3_700_000, "compaction", ("compactor-8b", "vader"),
                     in_tok=1000, out_tok=100, reason=10, cache_r=500)
        _add_message(self.conn, "m2", "s_comp", self.y0 + 7_200_000, None,
                     "compaction", ("compactor-8b", "vader"),
                     in_tok=200, out_tok=0,
                     error={"name": "APIError", "data": {"statusCode": 502}})
        # today: one build turn
        _add_message(self.conn, "m3", "s_build", self.t0 + 1_800_000,
                     self.t0 + 1_860_000, "build", ("test-27b", "vader"),
                     in_tok=50, out_tok=10)
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _attrib(self, d):
        by = {}
        for a in d["attribution"]["agents"]:
            by[a["agent"]] = a
        return by

    def test_message_row_tokens_not_zero(self):
        raw = server.scan(self.db)
        d = server.aggregate(raw, None, None)
        agents = self._attrib(d)
        # compaction: 1000+100+10+500 (m1) + 200 (m2 dead shell) — the frozen
        # session-row view says 0 tokens for this agent
        self.assertEqual(agents["compaction"]["tokens"], 1810)
        self.assertEqual(agents["compaction"]["turns"], 2)
        self.assertEqual(agents["compaction"]["errors"], 1)
        self.assertAlmostEqual(agents["compaction"]["error_rate"], 0.5, places=3)
        self.assertEqual(agents["compaction"]["sessions"], 1)
        # build: 50+10
        self.assertEqual(agents["build"]["tokens"], 60)
        self.assertEqual(agents["build"]["turns"], 1)
        self.assertEqual(agents["build"]["errors"], 0)
        # models: message-row split, sorted by tokens
        models = {m["label"]: m for m in d["attribution"]["models"]}
        self.assertEqual(models["compactor-8b @ vader"]["tokens"], 1810)
        self.assertEqual(models["compactor-8b @ vader"]["turns"], 2)
        self.assertEqual(models["test-27b @ vader"]["tokens"], 60)
        # frozen keys untouched: session-row semantics preserved
        frozen = {a["agent"]: a for a in d["agents"]}
        self.assertEqual(frozen["compaction"]["tokens"], 0)
        self.assertEqual(frozen["compaction"]["turns"], 1)  # dead shell excluded
        self.assertEqual(d["n_turns"], 2)  # m1 + m3

    def test_windowed_and_all_time_one_source_of_truth(self):
        raw = server.scan(self.db)
        alltime = server.aggregate(raw, None, None)
        yest = server.aggregate(raw, self.y0, self.y0 + 86_400_000)
        today = server.aggregate(raw, self.t0, self.t0 + 86_400_000)
        a_all = self._attrib(alltime)
        a_y = self._attrib(yest)
        a_t = self._attrib(today)
        # windowed views contain only their day's message rows
        self.assertEqual(a_y["compaction"]["tokens"], 1810)
        self.assertNotIn("build", a_y)
        self.assertEqual(a_t["build"]["tokens"], 60)
        self.assertNotIn("compaction", a_t)
        # consistency: per-agent tokens over the two windows == all-time
        for agent in a_all:
            y = a_y.get(agent, {}).get("tokens", 0)
            t = a_t.get(agent, {}).get("tokens", 0)
            self.assertEqual(a_all[agent]["tokens"], y + t, agent)
        # same for turns (incl. the dead shell in its window)
        self.assertEqual(a_all["compaction"]["turns"],
                         a_y["compaction"]["turns"] + a_t.get("compaction", {}).get("turns", 0))

    def test_ui_prefers_attribution(self):
        # source-level guard: the models table + models-by-tokens chart
        # prefer the new key, falling back to the frozen key
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "opencode_deck", "static", "index.html")) as f:
            html = f.read()
        self.assertGreaterEqual(html.count("attribution"), 3)


class TestZeroSessionSnapshot(unittest.TestCase):
    """Review r1 finding 1: a scan snapshot with non-empty turns but ZERO
    session rows must not ZeroDivisionError in the delegation-rate insight
    (all-time and windowed alike). Degradation: the denominator falls back
    to the distinct session ids present on the turns — the A2
    partially-missing-snapshot semantics."""

    def _raw(self, now):
        c = now - 3600_000

        def turn(mid, sid, out):
            return {
                "msg_id": mid, "session": sid, "created": c, "completed": c + 10_000,
                "agent": "build", "model": ("test-27b", "vader"),
                "in": 100, "out": out, "reason": 0, "cache_r": 0,
                "error": None, "err_status": None, "err_url": None,
                "ttft_ms": None, "gen_start_ms": None, "gen_end_ms": None,
                "gen_span_ms": None, "last_part_ms": None,
            }

        return {
            "db": "/tmp/x.db",
            "sessions": {},  # the scenario: zero session rows, turns present
            "turns": [turn("m1", "s1", 10), turn("m2", "s2", 20), turn("m3", "s1", 30)],
            "tool_parts": [],
            "compactions": [],
            "tool_time": {},
            "now_ms": now,
            "scan_ms": 0,
            "scan_rows": {"sessions": 0, "turns": 3, "tool_parts": 0},
            "session_message_rows": None,
            "latest_turn": c,
            "latest_session": None,
        }

    def test_all_time_no_zero_division(self):
        raw = self._raw(_now_ms())
        # pre-fix: ZeroDivisionError in the delegation-rate insight
        payload = server.aggregate(raw, None, None)
        self.assertEqual(payload["n_sessions"], 0)
        # denominator = the 2 distinct session ids present on the turns
        self.assertEqual(
            [i for i in payload["insights"] if i.startswith("Delegation rate")],
            ["Delegation rate 0% — 0 of 2 sessions are subagent spawns."],
        )

    def test_windowed_no_zero_division(self):
        raw = self._raw(_now_ms())
        c = raw["now_ms"] - 3600_000
        # pre-fix: ZeroDivisionError in the windowed path too
        payload = server.aggregate(raw, c - 60_000, c + 600_000)
        self.assertEqual(
            [i for i in payload["insights"] if i.startswith("Delegation rate")],
            ["Delegation rate 0% — 0 of 2 sessions are subagent spawns."],
        )

    def test_http_all_time_and_windowed_200(self):
        # full HTTP path: message rows without any session rows
        from test_api import ServerClient
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "nosessions.db")
            conn = make_db(db)
            now = _now_ms()
            c = now - 3600_000
            add_turn(conn, "m1", "s1", c, 10, completed=c + 10_000)
            add_turn(conn, "m2", "s2", c, 20, completed=c + 20_000)
            conn.commit()
            conn.close()
            client = ServerClient(db)
            try:
                for path in ("/api/all", "/api/all?days=7"):
                    status, body = client.get(path)
                    self.assertEqual(status, 200, path)
                    d = json.loads(body)
                    self.assertEqual(d["n_sessions"], 0)
                    self.assertGreater(d["n_turns"], 0)
                    self.assertTrue(
                        any(i.startswith("Delegation rate") for i in d["insights"]),
                        path,
                    )
            finally:
                client.close()


class TestP95NoteSplit(unittest.TestCase):
    """Review r1 finding 2: the p95 chart note must separate the two
    distinct truncations — non-zero-p95 tools dropped by the top-10 cap and
    p95 ≈ 0 tools a log axis cannot show — instead of conflating them into
    one count labeled '(p95 ≈ 0 s)'."""

    @classmethod
    def setUpClass(cls):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "opencode_deck", "static", "index.html"),
                  encoding="utf-8") as f:
            cls.html = f.read()

    def test_note_separates_top10_cap_from_zeroed(self):
        # pre-fix: one conflated count — latAll.length - lat.length lumped the
        # top-10-capped non-zero tools together with the p95 ≈ 0 ones and
        # labeled the whole thing "(p95 ≈ 0 s)".
        self.assertNotIn("latAll.length - lat.length", self.html)
        # the p95 ≈ 0 count is derived from the NON-ZERO list (what the chart
        # can show) ...
        self.assertIn("latAll.length - latNZ.length", self.html)
        # ... and the top-10 cap has its own distinct count and label.
        self.assertIn("latNZ.length - lat.length", self.html)
        self.assertIn("showing top 10 of", self.html)
        self.assertIn("omitted (p95 ≈ 0 s)", self.html)


if __name__ == "__main__":
    unittest.main()
