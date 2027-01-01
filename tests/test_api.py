"""Fixture-based API tests for the opencode dashboard.

Builds a synthetic opencode.db in a temp dir (never touches the real one),
runs the server on an ephemeral port, and asserts aggregate values.
"""

import http.client
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from datetime import datetime, timedelta


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from opencode_deck import server  # noqa: E402


def _ts(dt):
    return int(dt.timestamp() * 1000)


def _now_local(*args):
    return datetime(*args, tzinfo=None)


def build_fixture(path):
    """3 real sessions + 1 today session; turns with tools, errors, compactions.

    The "today" turn is pinned to a moment that is always today AND strictly in
    the past (now - 5min, or now - 2s if we're in the first minute after
    midnight), so windowed queries clamped to `now` never exclude it regardless
    of when the suite runs.
    """
    today = datetime.now()
    d1 = today - timedelta(days=3)
    d2 = today - timedelta(days=2)

    # Robust "recent today" instant: today and strictly < now.
    _midnight = today.replace(hour=0, minute=0, second=0, microsecond=0)
    if (today - _midnight) > timedelta(minutes=1):
        t_today = today - timedelta(minutes=5)
    else:
        t_today = today - timedelta(seconds=2)

    def at(day, h, m=0):
        return _ts(day.replace(hour=h, minute=m, second=0, microsecond=0))

    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, project_id TEXT, workspace_id TEXT, parent_id TEXT, slug TEXT,
      directory TEXT, path TEXT, title TEXT, version TEXT, share_url TEXT,
      summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
      summary_diffs TEXT, metadata TEXT, cost REAL,
      tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      revert TEXT, permission TEXT, agent TEXT, model TEXT,
      time_created INTEGER, time_updated INTEGER, time_compacting INTEGER,
      time_archived INTEGER
    );
    CREATE TABLE message (
      id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT
    );
    CREATE TABLE part (
      id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER,
      time_updated INTEGER, data TEXT
    );
    """)
    conn.execute("PRAGMA journal_mode=WAL")

    model = json.dumps({"id": "test-27b", "providerID": "vader", "variant": "default"})
    sessions = [
        ("s1", None, "/tmp/deck-fixture/blog", "Fixture blog work", "build", model, 500000, 12000, 3000, 5000, 50, at(d1, 21, 0), at(d1, 21, 30)),
        ("s2", "s1", "/tmp/deck-fixture/blog", "Fixture subagent", "general", model, 10000, 500, 100, 0, 0, at(d1, 21, 10), at(d1, 21, 20)),
        ("s3", None, "/tmp/deck-fixture/projects", "Fixture project", "Assistant", model, 20000, 900, 200, 0, 0, at(d2, 9, 0), at(d2, 9, 45)),
        ("s4", None, "/tmp/deck-fixture", "Fixture today", "build", model, 1000, 50, 0, 0, 0, _ts(t_today), _ts(t_today + timedelta(minutes=5))),
    ]
    for sid, parent, d, title, agent, m, ti, to, tr, tc, tw, t0, t1 in sessions:
        conn.execute(
            "INSERT INTO session (id, parent_id, directory, title, agent, model, "
            "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
            "tokens_cache_write, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, parent, d, title, agent, m, 0.0, ti, to, tr, tc, tw, t0, t1),
        )

    # ---- messages (turns) ---------------------------------------------------
    # T1: s1, 21:00, 30s turn, 100 out tokens. Tools: bash 2s + bash 1s => pure 27s => ~3.7 tps
    t1 = at(d1, 21, 0)
    conn.execute("INSERT INTO message VALUES ('m1', 's1', ?, ?, ?)",
                 (t1, t1, json.dumps({
                     "role": "assistant", "agent": "build",
                     "modelID": "test-27b", "providerID": "vader",
                     "tokens": {"input": 12000, "output": 100, "reasoning": 50,
                                "cache": {"read": 8000, "write": 0}},
                     "cost": 0, "time": {"created": t1, "completed": t1 + 30000},
                 })))
    # T2: s1, 21:10, completed missing
    t2 = at(d1, 21, 10)
    conn.execute("INSERT INTO message VALUES ('m2', 's1', ?, ?, ?)",
                 (t2, t2, json.dumps({
                     "role": "assistant", "agent": "build",
                     "modelID": "test-27b", "providerID": "vader",
                     "tokens": {"input": 13000, "output": 20, "reasoning": 0,
                                "cache": {"read": 0, "write": 0}},
                     "time": {"created": t2},
                 })))
    # T3: s3, 9:00, 2s turn with 1.5s tool time => pure 0.5s => excluded from tps
    t3 = at(d2, 9, 0)
    conn.execute("INSERT INTO message VALUES ('m3', 's3', ?, ?, ?)",
                 (t3, t3, json.dumps({
                     "role": "assistant", "agent": "Assistant",
                     "modelID": "test-27b", "providerID": "vader",
                     "tokens": {"input": 70000, "output": 15, "reasoning": 0,
                                "cache": {"read": 100, "write": 0}},
                     "time": {"created": t3, "completed": t3 + 2000},
                 })))
    # T4: s3, 9:10, errored
    t4 = at(d2, 9, 10)
    conn.execute("INSERT INTO message VALUES ('m4', 's3', ?, ?, ?)",
                 (t4, t4, json.dumps({
                     "role": "assistant", "agent": "Assistant",
                     "modelID": "test-27b", "providerID": "vader",
                     "tokens": {"input": 1000, "output": 0, "reasoning": 0,
                                "cache": {"read": 0, "write": 0}},
                     "error": {"name": "APIError", "data": {
                         "message": "not found", "statusCode": 404,
                         "metadata": {"url": "http://192.0.2.42:4242/chat/completions"},  # TEST-NET-1 (RFC 5737)
                     }},
                     "time": {"created": t4, "completed": t4 + 500},
                 })))
    # T5: user message — must not count
    conn.execute("INSERT INTO message VALUES ('m5', 's1', ?, ?, ?)",
                 (t1, t1, json.dumps({"role": "user", "agent": "build", "time": {"created": t1}})))
    # T6: today's turn (s4) — needed for current streak (recent-today, always in the past)
    t6 = _ts(t_today)
    conn.execute("INSERT INTO message VALUES ('m7', 's4', ?, ?, ?)",
                 (t6, t6, json.dumps({
                     "role": "assistant", "agent": "build",
                     "modelID": "test-27b", "providerID": "vader",
                     "tokens": {"input": 400, "output": 50, "reasoning": 0,
                                "cache": {"read": 0, "write": 0}},
                     "time": {"created": t6, "completed": t6 + 800},  # pure 0.8s -> tps excluded
                 })))
    # T7: malformed JSON — must be skipped
    conn.execute("INSERT INTO message VALUES ('m6', 's1', ?, ?, ?)",
                 (t1, t1, "{not json"))

    # ---- parts ---------------------------------------------------------------
    def _part(pid, mid, sid, t0, t1, data):
        conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", (pid, mid, sid, t0, t1, json.dumps(data)))
    _part("p1", "m1", "s1", t1, t1 + 3000, {
        "type": "tool", "tool": "bash", "callID": "c1",
        "state": {"status": "completed", "time": {"start": t1 + 1000, "end": t1 + 3000}}})
    _part("p2", "m1", "s1", t1, t1 + 5000, {
        "type": "tool", "tool": "bash", "callID": "c2",
        "state": {"status": "completed", "time": {"start": t1 + 4000, "end": t1 + 5000}}})
    _part("p3", "m3", "s3", t3, t3 + 1700, {
        "type": "tool", "tool": "read", "callID": "c3",
        "state": {"status": "completed", "time": {"start": t3 + 200, "end": t3 + 1700}}})
    _part("p4", "m4", "s3", t4, t4, {
        "type": "tool", "tool": "webfetch", "callID": "c4",
        "state": {"status": "error", "time": {}}})
    _part("p5", "m2", "s1", t2, t2, {
        "type": "tool", "tool": "glob", "callID": "c5",
        "state": {"status": "pending", "time": {}}})
    _part("p6", "mX", "s1", t1, t1 + 60000, {
        "type": "tool", "tool": "bash", "callID": "c6",
        "state": {"status": "completed", "time": {"start": t1, "end": t1 + 60000}}})
    _part("p7", "m1", "s1", t1 + 60000, t1 + 60000, {"type": "compaction"})
    conn.commit()
    conn.close()
    return {"today": today, "d1": d1, "d2": d2, "s1": "s1", "t_today": t_today}


def build_tps_fixture(path, in_flight):
    """Focused fixture for issue #21 (decode tps + TTFT).

    One completed turn with explicit part timestamps:
      message created T0, completed T0+250 s, in=1000, out=500, reason=100
      parts: step-start at T0+150 s (created=updated),
             text created T0+150 s / updated T0+158 s,
             tool state.time T0+158 s -> T0+170 s,
             step-finish at T0+250 s
    => ttft = 150.0 s, gen span = 8.0 s, gen_tps = (500+100)/8 = 75.0,
       old tps = 500/(250 - 12) ~= 2.1
    Plus one in-flight turn (no time.completed):
      in_flight="waiting"     -> step-start part only (no text/reasoning)
      in_flight="generating"  -> step-start + a streaming text part
    All timestamps strictly in the past (same now-relative machinery as
    build_fixture), so windowed queries clamped to `now` include them.
    """
    now = datetime.now()
    T0 = _ts(now - timedelta(minutes=30))
    t_done = T0 + 250000
    t_in = _ts(now - timedelta(minutes=2))

    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, project_id TEXT, workspace_id TEXT, parent_id TEXT, slug TEXT,
      directory TEXT, path TEXT, title TEXT, version TEXT, share_url TEXT,
      summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
      summary_diffs TEXT, metadata TEXT, cost REAL,
      tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      revert TEXT, permission TEXT, agent TEXT, model TEXT,
      time_created INTEGER, time_updated INTEGER, time_compacting INTEGER,
      time_archived INTEGER
    );
    CREATE TABLE message (
      id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT
    );
    CREATE TABLE part (
      id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER,
      time_updated INTEGER, data TEXT
    );
    """)
    conn.execute("PRAGMA journal_mode=WAL")
    model = json.dumps({"id": "test-27b", "providerID": "vader", "variant": "default"})
    conn.execute(
        "INSERT INTO session (id, parent_id, directory, title, agent, model, "
        "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
        "tokens_cache_write, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sT", None, "/tmp/deck-tps", "TPS fixture", "build", model,
         0.0, 1000, 500, 100, 0, 0, T0, t_done),
    )
    # completed turn with explicit part timing
    conn.execute("INSERT INTO message VALUES ('mD', 'sT', ?, ?, ?)", (T0, t_done, json.dumps({
        "role": "assistant", "agent": "build",
        "modelID": "test-27b", "providerID": "vader",
        "tokens": {"input": 1000, "output": 500, "reasoning": 100,
                   "cache": {"read": 0, "write": 0}},
        "time": {"created": T0, "completed": t_done},
    })))

    def _part(pid, mid, t0, t1, data):
        conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", (pid, mid, "sT", t0, t1, json.dumps(data)))

    _part("p1", "mD", T0 + 150000, T0 + 150000, {"type": "step-start"})
    _part("p2", "mD", T0 + 150000, T0 + 158000, {"type": "text", "text": "done"})
    _part("p3", "mD", T0 + 158000, T0 + 170000, {
        "type": "tool", "tool": "bash", "callID": "c1",
        "state": {"status": "completed",
                  "time": {"start": T0 + 158000, "end": T0 + 170000}}})
    _part("p4", "mD", t_done, t_done, {"type": "step-finish"})

    # in-flight turn (no completed): phase depends on in_flight
    conn.execute("INSERT INTO message VALUES ('mI', 'sT', ?, ?, ?)", (t_in, t_in, json.dumps({
        "role": "assistant", "agent": "build",
        "modelID": "test-27b", "providerID": "vader",
        "tokens": {"input": 0, "output": 0, "reasoning": 0,
                   "cache": {"read": 0, "write": 0}},
        "time": {"created": t_in},
    })))
    _part("p5", "mI", t_in + 10000, t_in + 10000, {"type": "step-start"})
    if in_flight == "generating":
        _part("p6", "mI", t_in + 15000, t_in + 20000, {"type": "text", "text": "streaming"})
    # stale in-flight turn: created/active 2 days ago, never completed —
    # must NOT count toward recent_in_flight (issue #21: interrupted turns)
    t_stale = _ts(now - timedelta(days=2))
    conn.execute("INSERT INTO message VALUES ('mS', 'sT', ?, ?, ?)", (t_stale, t_stale, json.dumps({
        "role": "assistant", "agent": "build",
        "modelID": "test-27b", "providerID": "vader",
        "tokens": {"input": 0, "output": 0, "reasoning": 0,
                   "cache": {"read": 0, "write": 0}},
        "time": {"created": t_stale},
    })))
    _part("p7", "mS", t_stale + 10000, t_stale + 10000, {"type": "step-start"})
    conn.commit()
    conn.close()
    return {"T0": T0, "t_in": t_in}


def build_empty(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, project_id TEXT, workspace_id TEXT, parent_id TEXT, slug TEXT,
      directory TEXT, path TEXT, title TEXT, version TEXT, share_url TEXT,
      summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
      summary_diffs TEXT, metadata TEXT, cost REAL,
      tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      revert TEXT, permission TEXT, agent TEXT, model TEXT,
      time_created INTEGER, time_updated INTEGER, time_compacting INTEGER,
      time_archived INTEGER
    );
    CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
    CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
    """)
    conn.commit()
    conn.close()


def build_cmd_error_fixture(path):
    """Focused fixture for the command-level (exit-code) error metric.

    opencode marks a shell "completed" even when the command exits non-zero,
    so the real failure rate lives in state.metadata.exit, NOT state.status.
    This fixture pins every edge of that contract in one session:
      q1 bash completed exit=1            -> cmd_error (non-zero)
      q2 bash completed exit=2            -> cmd_error (non-zero, second)
      q3 bash completed exit=null         -> has_exit, but not a cmd_error (null)
      q4 bash completed (no exit key)     -> not counted in cmd_with_exit
      q5 bash status="error" exit=1       -> opencode-level error, NOT cmd_error
      q6 read completed (no exit key)     -> read emits no exit code -> rate None
    => bash: calls=5, errors=1 (q5), cmd_with_exit=4 (q1,q2,q3,q5),
             cmd_errors=2 (q1,q2), cmd_error_rate=round(2/5,2)=0.4
       The two error buckets count DISJOINT parts (errors=q5, cmd_errors=q1+q2)
       and are numerically distinct here, proving they are independent.
       read: calls=1, cmd_errors=0, cmd_with_exit=0, cmd_error_rate=None
    """
    now = datetime.now()
    t0 = _ts(now - timedelta(days=3))

    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, project_id TEXT, workspace_id TEXT, parent_id TEXT, slug TEXT,
      directory TEXT, path TEXT, title TEXT, version TEXT, share_url TEXT,
      summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
      summary_diffs TEXT, metadata TEXT, cost REAL,
      tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      revert TEXT, permission TEXT, agent TEXT, model TEXT,
      time_created INTEGER, time_updated INTEGER, time_compacting INTEGER,
      time_archived INTEGER
    );
    CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
    CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
    """)
    conn.execute("PRAGMA journal_mode=WAL")
    model = json.dumps({"id": "test-27b", "providerID": "vader", "variant": "default"})
    conn.execute(
        "INSERT INTO session (id, parent_id, directory, title, agent, model, "
        "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
        "tokens_cache_write, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sC", None, "/tmp/deck-cmderr", "Cmd-err fixture", "build", model,
         0.0, 1000, 100, 0, 0, 0, t0, t0 + 10000),
    )
    conn.execute("INSERT INTO message VALUES ('mC', 'sC', ?, ?, ?)",
                 (t0, t0 + 10000, json.dumps({
                     "role": "assistant", "agent": "build",
                     "modelID": "test-27b", "providerID": "vader",
                     "tokens": {"input": 1000, "output": 100, "reasoning": 0,
                                "cache": {"read": 0, "write": 0}},
                     "time": {"created": t0, "completed": t0 + 10000},
                 })))

    def _part(pid, data):
        conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                     (pid, "mC", "sC", t0, t0 + 1000, json.dumps(data)))

    _part("q1", {"type": "tool", "tool": "bash", "callID": "c1",
                 "state": {"status": "completed",
                           "time": {"start": t0 + 100, "end": t0 + 400},
                           "metadata": {"exit": 1}}})
    _part("q2", {"type": "tool", "tool": "bash", "callID": "c2",
                 "state": {"status": "completed",
                           "time": {"start": t0 + 500, "end": t0 + 800},
                           "metadata": {"exit": 2}}})
    _part("q3", {"type": "tool", "tool": "bash", "callID": "c3",
                 "state": {"status": "completed",
                           "time": {"start": t0 + 900, "end": t0 + 1000},
                           "metadata": {"exit": None}}})
    _part("q4", {"type": "tool", "tool": "bash", "callID": "c4",
                 "state": {"status": "completed",
                           "time": {"start": t0 + 1000, "end": t0 + 1100}}})
    _part("q5", {"type": "tool", "tool": "bash", "callID": "c5",
                 "state": {"status": "error",
                           "time": {"start": t0 + 1100, "end": t0 + 1200},
                           "metadata": {"exit": 1}}})
    _part("q6", {"type": "tool", "tool": "read", "callID": "c6",
                 "state": {"status": "completed",
                           "time": {"start": t0 + 1200, "end": t0 + 1300}}})
    conn.commit()
    conn.close()


def build_cmd_error_string_fixture(path):
    """Focused fixture for the string-exit guard (review nit, #25).

    A future opencode build might serialize state.metadata.exit as a
    string. The cmd_error guard must count only NUMERIC non-zero exits:
      q1 bash completed exit="0"  -> has_exit, but NOT a cmd_error (string)
      q2 bash completed exit="1"  -> cmd_error (numeric, non-zero)
    => bash: calls=2, errors=0, cmd_with_exit=2, cmd_errors=1,
             cmd_error_rate=round(1/2,2)=0.5
    """
    now = datetime.now()
    t0 = _ts(now - timedelta(days=3))

    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, project_id TEXT, workspace_id TEXT, parent_id TEXT, slug TEXT,
      directory TEXT, path TEXT, title TEXT, version TEXT, share_url TEXT,
      summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
      summary_diffs TEXT, metadata TEXT, cost REAL,
      tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      revert TEXT, permission TEXT, agent TEXT, model TEXT,
      time_created INTEGER, time_updated INTEGER, time_compacting INTEGER,
      time_archived INTEGER
    );
    CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
    CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
    """)
    conn.execute("PRAGMA journal_mode=WAL")
    model = json.dumps({"id": "test-27b", "providerID": "vader", "variant": "default"})
    conn.execute(
        "INSERT INTO session (id, parent_id, directory, title, agent, model, "
        "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
        "tokens_cache_write, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sC2", None, "/tmp/deck-cmderr-str", "Cmd-err string fixture", "build", model,
         0.0, 1000, 100, 0, 0, 0, t0, t0 + 10000),
    )
    conn.execute("INSERT INTO message VALUES ('mC2', 'sC2', ?, ?, ?)",
                 (t0, t0 + 10000, json.dumps({
                     "role": "assistant", "agent": "build",
                     "modelID": "test-27b", "providerID": "vader",
                     "tokens": {"input": 1000, "output": 100, "reasoning": 0,
                                "cache": {"read": 0, "write": 0}},
                     "time": {"created": t0, "completed": t0 + 10000},
                 })))

    def _part(pid, data):
        conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                     (pid, "mC2", "sC2", t0, t0 + 1000, json.dumps(data)))

    _part("q1", {"type": "tool", "tool": "bash", "callID": "c1",
                 "state": {"status": "completed",
                           "time": {"start": t0 + 100, "end": t0 + 400},
                           "metadata": {"exit": "0"}}})
    _part("q2", {"type": "tool", "tool": "bash", "callID": "c2",
                 "state": {"status": "completed",
                           "time": {"start": t0 + 500, "end": t0 + 800},
                           "metadata": {"exit": "1"}}})
    conn.commit()
    conn.close()


class ServerClient:
    def __init__(self, db_path):
        server._cache.update({"db_path": db_path, "key": None, "ts": 0.0, "data": None})
        # DashboardServer (not the stdlib class) skips the reverse-DNS
        # lookup that CPython's HTTPServer.server_bind does on the bind
        # address — instant even where reverse DNS is slow/broken (#16).
        srv = server.DashboardServer(("127.0.0.1", 0), server.Handler)
        self.port = srv.server_address[1]
        self.thread = threading.Thread(target=srv.serve_forever, daemon=True)
        self.thread.start()
        self.srv = srv

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        return r.status, body

    def post(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST", path)
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        return r.status, body


class TestDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "opencode.db")
        cls.fx = build_fixture(cls.db)
        cls.client = ServerClient(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.tmp.cleanup()

    def _all(self):
        status, body = self.client.get("/api/all")
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_index_html(self):
        status, body = self.client.get("/")
        self.assertEqual(status, 200)
        self.assertIn("opencode", body.lower())
        self.assertIn("performance hud", body)
        self.assertIn("c-hud", body)

    def test_chartjs(self):
        status, body = self.client.get("/chart.umd.min.js")
        self.assertEqual(status, 200)
        self.assertIn("Chart", body[:5000] or body)

    def test_kpis(self):
        d = self._all()
        self.assertEqual(d["n_sessions"], 4)
        self.assertEqual(d["n_subagents"], 1)
        self.assertEqual(d["n_turns"], 5)  # m6 malformed + m5 user excluded
        self.assertEqual(d["api_errors"], 1)
        # session tokens: s1 520050 (+5050 cache) + s2 10600 + s3 21100 + s4 1050
        self.assertEqual(d["total_tokens"], 552800)
        self.assertEqual(d["total_out"], 185)  # 100 + 20 + 15 + 0 + 50
        self.assertEqual(d["total_in"], 96400)  # 12000 + 13000 + 70000 + 1000 + 400

    def test_streaks(self):
        d = self._all()
        # days: d1 (3d ago), d2 (2d ago), today => longest >= 2
        self.assertGreaterEqual(d["streaks"]["longest"], 2)
        self.assertGreaterEqual(d["streaks"]["current"], 1)

    def test_hourly(self):
        d = self._all()
        t6 = self.fx["t_today"]
        self.assertEqual(d["hourly"][t6.weekday()][t6.hour], 1)  # T6 (s4)

    def test_daily(self):
        d = self._all()
        dates = [r["date"] for r in d["daily"]]
        self.assertEqual(dates, sorted(dates))
        tot = sum(r["turns"] for r in d["daily"])
        self.assertEqual(tot, d["n_turns"])

    def test_agents(self):
        d = self._all()
        by = {a["agent"]: a for a in d["agents"]}
        self.assertEqual(by["build"]["sessions"], 2)
        self.assertEqual(by["build"]["subagents"], 0)  # s2's parent is s1, but s2 agent=general
        self.assertEqual(by["general"]["sessions"], 1)
        self.assertEqual(by["general"]["subagents"], 1)
        self.assertEqual(by["Assistant"]["sessions"], 1)

    def test_models_and_tps(self):
        d = self._all()
        self.assertEqual(len(d["models"]), 1)
        m = d["models"][0]
        self.assertEqual(m["label"], "test-27b @ vader")
        self.assertEqual(m["turns"], 5)
        # only T1 qualifies for tps: pure = 30s - 3s = 27s, out=100 -> ~3.7
        self.assertEqual(m["tps_samples"], 1)
        self.assertAlmostEqual(m["tps_median"], 100 / 27, places=1)

    def test_recent_tps_hud(self):
        d = self._all()
        rt = d["recent_tps"]
        # only T1 qualifies (T2 in-progress but stale, T3/T6 under 1s pure,
        # T4 zero output)
        self.assertEqual(len(rt), 1)
        self.assertAlmostEqual(rt[0]["tps"], 100 / 27, places=1)
        self.assertEqual(rt[0]["out"], 100)
        self.assertEqual(rt[0]["model"], "test-27b")
        self.assertEqual(rt[0]["end"], "test-27b @ vader")
        self.assertGreaterEqual(rt[0]["dur"], 26.9)
        self.assertLessEqual(rt[0]["dur"], 27.1)
        self.assertAlmostEqual(d["recent_tps_avg10"], 100 / 27, places=1)
        self.assertAlmostEqual(d["median_tps"], 100 / 27, places=1)
        # T2 (m2, d1 = 3 days ago) is "in progress" but stale — no part
        # activity within INFLIGHT_ACTIVE_MS, so it no longer shows as
        # in-progress (issue #21: days-old interrupted turns must not read
        # "in progress: queued 3d"). A7: the list is empty, not None.
        # The live in-progress display (phase, anchor, elapsed) is covered
        # by TestDecodeTps.
        self.assertEqual(d["recent_in_progress"], [])

    def test_tools(self):
        d = self._all()
        by = {t["tool"]: t for t in d["tools"]}
        # p1 (2s) + p2 (1s) + p6 (60s, orphaned part whose turn is gone) = 3 calls
        self.assertEqual(by["bash"]["calls"], 3)
        self.assertEqual(by["bash"]["errors"], 0)
        self.assertAlmostEqual(by["bash"]["wall_s"], 63.0, places=1)
        self.assertEqual(by["webfetch"]["errors"], 1)
        self.assertIsNone(by["webfetch"]["p50_s"])
        self.assertEqual(by["glob"]["calls"], 1)

    def test_context(self):
        d = self._all()
        cx = d["context"]
        self.assertEqual(cx["compactions_total"], 1)
        # bloat: only m3 (70k) >= 64k of 5 turns => 20%
        self.assertEqual(cx["bloat_pct"], 20.0)
        # 6 bins [0-8k, 8-16k, 16-32k, 32-64k, 64-128k, 128k+]:
        # T4(1000)+T7(400)->0, T1(12000)+T2(13000)->1, T3(70000)->4
        self.assertEqual(cx["histogram"]["values"], [2, 2, 0, 0, 1, 0])

    def test_api_errors(self):
        d = self._all()
        self.assertEqual(len(d["api_errors_top"]), 1)
        self.assertEqual(d["api_errors_top"][0]["count"], 1)
        self.assertIn("APIError", d["api_errors_top"][0]["error"])
        self.assertIn("404", d["api_errors_top"][0]["error"])
        self.assertIn("192.0.2.42:4242", d["api_errors_top"][0]["error"])

    def test_top_sessions(self):
        d = self._all()
        top = {s["id"]: s for s in d["top_sessions"]}
        self.assertEqual(d["top_sessions"][0]["id"], "s1")
        self.assertEqual(top["s1"]["turns"], 2)
        self.assertEqual(top["s3"]["errors"], 1)

    def test_insights(self):
        d = self._all()
        self.assertTrue(len(d["insights"]) >= 3)
        joined = " | ".join(d["insights"])
        self.assertIn("Night-owl", joined)
        self.assertIn("Delegation", joined)
        self.assertTrue(any(k in joined for k in ("APIError", "Flakiest")))

    def test_health(self):
        status, body = self.client.get("/api/health")
        h = json.loads(body)
        self.assertTrue(h["ok"])
        self.assertEqual(h["rows"]["turns"], 5)

    def test_refresh(self):
        status, body = self.client.post("/api/refresh")
        r = json.loads(body)
        self.assertTrue(r["ok"])
        self.assertIn("scan_ms", r)

    def test_404(self):
        status, _ = self.client.get("/nope")
        self.assertEqual(status, 404)
        status, _ = self.client.post("/nope")
        self.assertEqual(status, 404)


class TestEmptyDb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "empty.db")
        build_empty(self.db)
        self.client = ServerClient(self.db)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_empty(self):
        status, body = self.client.get("/api/all")
        d = json.loads(body)
        self.assertEqual(d["n_sessions"], 0)
        self.assertEqual(d["n_turns"], 0)
        self.assertEqual(d["total_tokens"], 0)
        self.assertEqual(d["streaks"], {"current": 0, "longest": 0})
        self.assertIsNone(d["median_turn_s"])
        self.assertEqual(d["recent_tps"], [])
        self.assertIsNone(d["recent_tps_avg10"])
        self.assertIsNone(d["median_tps"])
        # A7: empty list (not None); A10: attribution is an empty view
        self.assertEqual(d["recent_in_progress"], [])
        self.assertEqual(d["attribution"], {"agents": [], "models": []})
        # issue #21 fields degrade to None / 0 on an empty DB
        self.assertIsNone(d["recent_gen_tps_avg10"])
        self.assertIsNone(d["median_gen_tps"])
        self.assertIsNone(d["recent_ttft_avg10"])
        self.assertEqual(d["recent_in_flight"], 0)
        self.assertEqual(len(d["insights"]), 1)
        self.assertEqual(d["tools"], [])
        self.assertEqual(d["models"], [])
        self.assertEqual(d["context"]["bloat_pct"], 0.0)


class TestDecodeTps(unittest.TestCase):
    """issue #21: per-turn decode tps + TTFT (queue-wait proxy).

    One completed turn with explicit part timestamps (ttft 150 s, gen span
    8 s, gen_tps 75.0, old tps ~2.1) plus one in-flight turn whose phase is
    under test ("waiting" vs "generating").
    """

    def _serve(self, in_flight):
        tmp = tempfile.TemporaryDirectory()
        db = os.path.join(tmp.name, "tps.db")
        built = build_tps_fixture(db, in_flight)
        client = ServerClient(db)
        return tmp, client, built

    def _check(self, d, in_flight, built):
        rt = d["recent_tps"]
        self.assertEqual(len(rt), 1)
        e = rt[0]
        # NEW fields — precise (±0.1)
        self.assertAlmostEqual(e["gen_tps"], (500 + 100) / 8.0, places=1)
        self.assertAlmostEqual(e["gen_dur"], 8.0, places=1)
        self.assertAlmostEqual(e["ttft"], 150.0, places=1)
        # OLD field unchanged (no regression): 500 / (250 - 12) ~= 2.1
        self.assertAlmostEqual(e["tps"], 500 / 238.0, places=1)
        self.assertAlmostEqual(e["dur"], 238.0, places=1)
        self.assertEqual(e["out"], 500)
        # top-level windowed stats
        self.assertAlmostEqual(d["recent_gen_tps_avg10"], 75.0, places=1)
        self.assertAlmostEqual(d["recent_ttft_avg10"], 150.0, places=1)
        self.assertAlmostEqual(d["median_gen_tps"], 75.0, places=1)
        # only the active (2-min-old) in-flight turn counts; the 2-day-old stale
        # turn is excluded even though it is also "in progress"
        self.assertEqual(d["recent_in_flight"], 1)
        # existing stats intact
        self.assertAlmostEqual(d["recent_tps_avg10"], 500 / 238.0, places=1)
        self.assertAlmostEqual(d["median_tps"], 500 / 238.0, places=1)
        # in-progress turn (A7: list, newest first — exactly one here)
        self.assertEqual(len(d["recent_in_progress"]), 1)
        ip = d["recent_in_progress"][0]
        self.assertEqual(ip["model"], "test-27b")
        self.assertEqual(ip["end"], "test-27b @ vader")
        self.assertGreater(ip["started"], 0)
        self.assertEqual(ip["phase"], in_flight)
        # live-elapsed anchor for the UI: turn start when waiting, the gen
        # start (t_in + 15 s streaming text part) when generating
        self.assertEqual(
            ip["phase_anchor_ms"],
            built["t_in"] + 15000 if in_flight == "generating" else built["t_in"],
        )
        self.assertIsInstance(ip["phase_elapsed_s"], int)
        self.assertGreaterEqual(ip["phase_elapsed_s"], 0)

    def test_waiting_phase(self):
        # step-start only, no text/reasoning -> queued
        tmp, client, built = self._serve("waiting")
        try:
            status, body = client.get("/api/all")
            self.assertEqual(status, 200)
            self._check(json.loads(body), "waiting", built)
        finally:
            client.close()
            tmp.cleanup()

    def test_generating_phase(self):
        # streaming text part -> generating; elapsed anchors to the gen start
        # (t_in + 15 s), not the turn start (t_in)
        tmp, client, built = self._serve("generating")
        try:
            status, body = client.get("/api/all")
            self.assertEqual(status, 200)
            d = json.loads(body)
            self._check(d, "generating", built)
            ip = d["recent_in_progress"][0]
            self.assertGreaterEqual(ip["phase_elapsed_s"], 100)
            self.assertLess(ip["phase_elapsed_s"], 120)
        finally:
            client.close()
            tmp.cleanup()

    def test_windowed(self):
        # the new fields respect the same day-granular windowing as the
        # legacy ones: the completed turn's local date includes it, the
        # previous day excludes everything (deterministic across midnight).
        tmp, client, built = self._serve("waiting")
        try:
            T0, t_in = built["T0"], built["t_in"]
            d0 = datetime.fromtimestamp(T0 / 1000).date()
            status, body = client.get(f"/api/all?from={d0.isoformat()}&to={d0.isoformat()}")
            self.assertEqual(status, 200)
            d = json.loads(body)
            self.assertEqual(len(d["recent_tps"]), 1)
            self.assertAlmostEqual(d["recent_tps"][0]["gen_tps"], 75.0, places=1)
            self.assertAlmostEqual(d["recent_gen_tps_avg10"], 75.0, places=1)
            # the in-flight turn (t_in = now - 2 min) is inside d0 only when
            # it fell on the same local date as T0 (now - 30 min)
            expected = 1 if datetime.fromtimestamp(t_in / 1000).date() == d0 else 0
            self.assertEqual(d["recent_in_flight"], expected)
            d_prev = (d0 - timedelta(days=1)).isoformat()
            status, body = client.get(f"/api/all?from={d_prev}&to={d_prev}")
            self.assertEqual(status, 200)
            d = json.loads(body)
            self.assertEqual(d["recent_tps"], [])
            self.assertIsNone(d["recent_gen_tps_avg10"])
            self.assertIsNone(d["median_gen_tps"])
            self.assertIsNone(d["recent_ttft_avg10"])
            self.assertEqual(d["recent_in_flight"], 0)
            # even when the 2-day-old stale in-flight turn lands in this
            # window (suite running 00:00-00:30 local), the activity gate
            # keeps recent_in_progress empty
            self.assertEqual(d["recent_in_progress"], [])
        finally:
            client.close()
            tmp.cleanup()

    def test_short_span_boundary(self):
        # a 0.5 s gen span fails the 1..3600 s gen_tps filter; gen_dur must
        # be None too — no "decode 0.5s" with no decode rate (review nit)
        tmp = tempfile.TemporaryDirectory()
        db = os.path.join(tmp.name, "short.db")
        build_short_span_fixture(db)
        client = ServerClient(db)
        try:
            status, body = client.get("/api/all")
            self.assertEqual(status, 200)
            d = json.loads(body)
            self.assertEqual(len(d["recent_tps"]), 1)
            e = d["recent_tps"][0]
            self.assertIsNone(e["gen_tps"])
            self.assertIsNone(e["gen_dur"])
            self.assertAlmostEqual(e["ttft"], 40.0, places=1)
            self.assertAlmostEqual(e["tps"], 10 / 50.0, places=1)
            self.assertIsNone(d["recent_gen_tps_avg10"])
            self.assertIsNone(d["median_gen_tps"])
            # ttft is independent of the gen_tps span filter — still reported
            self.assertAlmostEqual(d["recent_ttft_avg10"], 40.0, places=1)
            self.assertEqual(d["recent_in_flight"], 0)
        finally:
            client.close()
            tmp.cleanup()

    def test_concurrent_stale_does_not_hide_active(self):
        # a newer dead session (in-progress, no parts for 11 min) must not
        # hide an older actively-generating turn — filter first, then pick
        # the newest (issue #21 review, round 3)
        tmp = tempfile.TemporaryDirectory()
        db = os.path.join(tmp.name, "conc.db")
        built = build_concurrent_fixture(db)
        client = ServerClient(db)
        try:
            status, body = client.get("/api/all")
            self.assertEqual(status, 200)
            d = json.loads(body)
            self.assertEqual(d["recent_in_flight"], 1)
            self.assertEqual(len(d["recent_in_progress"]), 1)
            ip = d["recent_in_progress"][0]
            self.assertEqual(ip["started"], built["t_a"])
            self.assertEqual(ip["phase"], "generating")
        finally:
            client.close()
            tmp.cleanup()


def build_concurrent_fixture(path):
    """Two in-flight turns: an older ACTIVE one and a newer STALE one.

    A: created 15 min ago, text part updated 1 min ago (still streaming)
    B: created 11 min ago, no parts (zombie — dead concurrent session)
    => B is newer by creation but inactive; recent_in_progress must be A
       (filter-then-pick, not pick-then-gate) and recent_in_flight == 1.
    """
    now = datetime.now()
    t_a = _ts(now - timedelta(minutes=15))
    t_b = _ts(now - timedelta(minutes=11))
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, project_id TEXT, workspace_id TEXT, parent_id TEXT, slug TEXT,
      directory TEXT, path TEXT, title TEXT, version TEXT, share_url TEXT,
      summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
      summary_diffs TEXT, metadata TEXT, cost REAL,
      tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      revert TEXT, permission TEXT, agent TEXT, model TEXT,
      time_created INTEGER, time_updated INTEGER, time_compacting INTEGER,
      time_archived INTEGER
    );
    CREATE TABLE message (
      id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT
    );
    CREATE TABLE part (
      id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER,
      time_updated INTEGER, data TEXT
    );
    """)
    conn.execute("PRAGMA journal_mode=WAL")
    model = json.dumps({"id": "test-27b", "providerID": "vader", "variant": "default"})
    for sid in ("sA", "sB"):
        conn.execute(
            "INSERT INTO session (id, parent_id, directory, title, agent, model, "
            "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
            "tokens_cache_write, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sid, None, "/tmp/deck-conc", sid, "build", model,
             0.0, 0, 0, 0, 0, 0, t_a, t_a),
        )
    for mid, sid, t in (("mA", "sA", t_a), ("mB", "sB", t_b)):
        conn.execute("INSERT INTO message VALUES (?,?,?,?,?)", (mid, sid, t, t, json.dumps({
            "role": "assistant", "agent": "build",
            "modelID": "test-27b", "providerID": "vader",
            "tokens": {"input": 0, "output": 0, "reasoning": 0,
                       "cache": {"read": 0, "write": 0}},
            "time": {"created": t},
        })))
    # A is still streaming (part created 2 min ago, updated 1 min ago)
    p_start = _ts(now - timedelta(minutes=2))
    p_end = _ts(now - timedelta(minutes=1))
    conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                 ("pA", "mA", "sA", p_start, p_end,
                  json.dumps({"type": "text", "text": "streaming"})))
    conn.commit()
    conn.close()
    return {"t_a": t_a, "t_b": t_b}


def build_short_span_fixture(path):
    """One completed turn whose text part spans only 0.5 s (issue #21).

    created T1, completed T1 + 50 s, out = 10, no reasoning; single text
    part created T1 + 40 s / updated T1 + 40.5 s.
    => ttft = 40.0 s, gen span 0.5 s (< 1 s filter) -> gen_tps None,
       gen_dur None, legacy tps = 10 / 50 = 0.2
    """
    now = datetime.now()
    T1 = _ts(now - timedelta(minutes=30))
    t_done = T1 + 50000
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE session (
      id TEXT, project_id TEXT, workspace_id TEXT, parent_id TEXT, slug TEXT,
      directory TEXT, path TEXT, title TEXT, version TEXT, share_url TEXT,
      summary_additions INTEGER, summary_deletions INTEGER, summary_files INTEGER,
      summary_diffs TEXT, metadata TEXT, cost REAL,
      tokens_input INTEGER, tokens_output INTEGER, tokens_reasoning INTEGER,
      tokens_cache_read INTEGER, tokens_cache_write INTEGER,
      revert TEXT, permission TEXT, agent TEXT, model TEXT,
      time_created INTEGER, time_updated INTEGER, time_compacting INTEGER,
      time_archived INTEGER
    );
    CREATE TABLE message (
      id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT
    );
    CREATE TABLE part (
      id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER,
      time_updated INTEGER, data TEXT
    );
    """)
    conn.execute("PRAGMA journal_mode=WAL")
    model = json.dumps({"id": "test-27b", "providerID": "vader", "variant": "default"})
    conn.execute(
        "INSERT INTO session (id, parent_id, directory, title, agent, model, "
        "cost, tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, "
        "tokens_cache_write, time_created, time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ("sB", None, "/tmp/deck-short", "short span", "build", model,
         0.0, 0, 10, 0, 0, 0, T1, t_done),
    )
    conn.execute("INSERT INTO message VALUES ('mB', 'sB', ?, ?, ?)", (T1, t_done, json.dumps({
        "role": "assistant", "agent": "build",
        "modelID": "test-27b", "providerID": "vader",
        "tokens": {"input": 0, "output": 10, "reasoning": 0,
                   "cache": {"read": 0, "write": 0}},
        "time": {"created": T1, "completed": t_done},
    })))
    conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                 ("p1", "mB", "sB", T1 + 40000, T1 + 40500,
                  json.dumps({"type": "text", "text": "ok"})))
    conn.commit()
    conn.close()
    return {"T1": T1, "t_done": t_done}


class TestCmdErrorMetric(unittest.TestCase):
    """Command-level (exit-code) error metric, independent of the
    opencode-level state.status error bucket (see build_cmd_error_fixture)."""

    def _all(self, build=build_cmd_error_fixture):
        tmp = tempfile.TemporaryDirectory()
        db = os.path.join(tmp.name, "cmderr.db")
        build(db)
        client = ServerClient(db)
        try:
            status, body = client.get("/api/all")
            self.assertEqual(status, 200)
            return json.loads(body)
        finally:
            client.close()
            tmp.cleanup()

    def test_bash_cmd_errors(self):
        d = self._all()
        by = {t["tool"]: t for t in d["tools"]}
        b = by["bash"]
        # 5 bash parts total (q1..q5)
        self.assertEqual(b["calls"], 5)
        # opencode-level error bucket: only q5 (status="error")
        self.assertEqual(b["errors"], 1)
        # command-level (exit-code) failures: q1 (exit=1) + q2 (exit=2).
        # q3 exit=null (has_exit, not a failure), q4 no exit key,
        # q5 status="error" (opencode-level bucket, not command-level).
        self.assertEqual(b["cmd_errors"], 2)
        # rate over total calls: round(2/5, 2) = 0.4
        self.assertEqual(b["cmd_error_rate"], 0.4)
        # the two metrics count disjoint parts and are numerically distinct
        # here (errors=q5, cmd_errors=q1+q2) -> independent, not double-counted
        self.assertNotEqual(b["cmd_errors"], b["errors"])

    def test_read_has_null_cmd_error_rate(self):
        d = self._all()
        by = {t["tool"]: t for t in d["tools"]}
        r = by["read"]
        # read emits no exit code -> cmd_error_rate is None, not a false 0.0
        self.assertEqual(r["calls"], 1)
        self.assertEqual(r["cmd_errors"], 0)
        self.assertIsNone(r["cmd_error_rate"])

    def test_string_exit_not_counted_as_error(self):
        d = self._all(build_cmd_error_string_fixture)
        by = {t["tool"]: t for t in d["tools"]}
        b = by["bash"]
        # string-serialized exits: "0" is NOT a failure, "1" IS — only
        # numeric non-zero values count as cmd_errors (isinstance guard)
        self.assertEqual(b["calls"], 2)
        self.assertEqual(b["errors"], 0)
        self.assertEqual(b["cmd_errors"], 1)
        # rate over total calls: round(1/2, 2) = 0.5
        self.assertEqual(b["cmd_error_rate"], 0.5)


class TestAggregateCache(unittest.TestCase):
    """/api/all serves repeat ranges from the aggregate LRU (cycle-2 perf).

    aggregate() is pure over the raw scan, so the handler's aggregate_cached
    memoizes per (start_ms, end_ms); a fresh raw scan (get_cache rescan)
    clears the LRU. We watch server.aggregate with a wrapping mock — a cache
    hit must not call it again.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "opencode.db")
        build_fixture(cls.db)
        cls.client = ServerClient(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.tmp.cleanup()

    def setUp(self):
        # module-level LRU is shared across tests: give every test a
        # deterministic empty baseline for aggregate-call-count assertions
        server._agg.clear()

    def test_repeat_range_served_from_cache(self):
        with mock.patch.object(server, "aggregate", wraps=server.aggregate) as m:
            _, b1 = self.client.get("/api/all?days=7")
            _, b2 = self.client.get("/api/all?days=7")
        self.assertEqual(b1, b2)
        self.assertEqual(m.call_count, 1, "second identical range should hit the LRU")

    def test_distinct_ranges_are_distinct_entries(self):
        with mock.patch.object(server, "aggregate", wraps=server.aggregate) as m:
            self.client.get("/api/all")          # (None, None)
            self.client.get("/api/all?days=7")   # (start7, end7)
            self.client.get("/api/all?days=30")  # (start30, end30)
        self.assertEqual(m.call_count, 3)

    def test_lru_eviction_bound(self):
        raw = server.get_cache()  # warms the raw cache; get_cache clears _agg on rescan
        old_max = server.AGG_CACHE_MAX
        try:
            server.AGG_CACHE_MAX = 2
            for i in range(4):
                server.aggregate_cached(raw, i, i + 1)
            self.assertLessEqual(len(server._agg), 2)
            # most recent two survive, oldest evicted
            self.assertIn((3, 4), server._agg)
            self.assertNotIn((0, 1), server._agg)
        finally:
            server.AGG_CACHE_MAX = old_max

    def test_rescan_invalidates_aggregate_cache(self):
        # Resize the debounce floor to 0 so the intra-test data change is seen
        # immediately (the production floor is RESCAN_MIN_S; exercised separately
        # in test_debounce_holds_scan_until_floor).
        with mock.patch.object(server, "RESCAN_MIN_S", 0):
            with mock.patch.object(server, "aggregate", wraps=server.aggregate) as m:
                _, b1 = self.client.get("/api/all?days=90")
            self.assertEqual(m.call_count, 1)
            n1 = json.loads(b1)["n_turns"]
            # add a turn: the content signature (message count) changes, so the
            # next get_cache must rescan — mtime is no longer consulted
            t = _ts((datetime.now() - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0))
            conn = sqlite3.connect(self.db)
            conn.execute(
                "INSERT INTO message VALUES (?, 's1', ?, ?, ?)",
                ("mCacheExtra", t, t, json.dumps({
                    "role": "assistant", "agent": "build",
                    "modelID": "test-27b", "providerID": "vader",
                    "tokens": {"input": 0, "output": 0, "reasoning": 0,
                               "cache": {"read": 0, "write": 0}},
                    "time": {"created": t, "completed": t + 500},
                })),
            )
            conn.commit()
            conn.close()
            with mock.patch.object(server, "aggregate", wraps=server.aggregate) as m2:
                _, b2 = self.client.get("/api/all?days=90")
        # rescan cleared the LRU: aggregate ran again, and the new turn shows up
        self.assertEqual(m2.call_count, 1)
        self.assertEqual(json.loads(b2)["n_turns"], n1 + 1)

    def test_mtime_churn_does_not_rescan(self):
        """Self-contained: prove the gate is content, not mtime.

        A cold client must scan once; then churning only the db/wal/shm mtimes
        (no data change) must NOT trigger a second scan. This is the core
        fix — opencode's live WAL churns mtime on every commit.

        Uses a throwaway DB + client; save/restore the module-global _cache
        so sibling tests in this class see the class fixture again.
        """
        saved_cache = dict(server._cache)
        tmp = tempfile.TemporaryDirectory()
        try:
            db = os.path.join(tmp.name, "opencode.db")
            build_fixture(db)
            client = ServerClient(db)
            with mock.patch.object(server, "scan", wraps=server.scan) as m:
                status, _ = client.get("/api/all?days=7")
                self.assertEqual(status, 200)
                first = m.call_count
                self.assertGreaterEqual(first, 1, "cold client should scan once")
                # churn mtime only (no content change)
                st = os.stat(db)
                os.utime(db, (st.st_atime + 5, st.st_mtime + 5))
                for sfx in ("-wal", "-shm"):
                    p = db + sfx
                    if os.path.exists(p):
                        s2 = os.stat(p)
                        os.utime(p, (s2.st_atime + 5, s2.st_mtime + 5))
                status2, _ = client.get("/api/all?days=7")
                self.assertEqual(status2, 200)
            self.assertEqual(m.call_count, first, "mtime churn must not trigger a rescan")
            client.close()
        finally:
            tmp.cleanup()
            server._cache.update(saved_cache)

    def test_debounce_holds_scan_until_floor(self):
        """A signature change within RESCAN_MIN_S holds the scan (bounded
        staleness); once the floor elapses, the same pending change rescans.
        """
        saved_cache = dict(server._cache)
        tmp = tempfile.TemporaryDirectory()
        try:
            db = os.path.join(tmp.name, "opencode.db")
            build_fixture(db)
            client = ServerClient(db)
            with mock.patch.object(server, "RESCAN_MIN_S", 3600):
                with mock.patch.object(server, "scan", wraps=server.scan) as m:
                    status, body = client.get("/api/all?days=7")
                    self.assertEqual(status, 200)
                    first = m.call_count
                    self.assertGreaterEqual(first, 1)
                    n1 = json.loads(body)["n_turns"]
                    t = _ts(datetime.now() - timedelta(seconds=5))  # recent past, in window
                    conn = sqlite3.connect(db)
                    conn.execute(
                        "INSERT INTO message VALUES (?, 's1', ?, ?, ?)",
                        ("mDeb", t, t, json.dumps({
                            "role": "assistant", "agent": "build",
                            "modelID": "test-27b", "providerID": "vader",
                            "tokens": {"input": 0, "output": 0, "reasoning": 0,
                                       "cache": {"read": 0, "write": 0}},
                            "time": {"created": t, "completed": t + 100},
                        })),
                    )
                    conn.commit()
                    conn.close()
                    status2, _ = client.get("/api/all?days=7")
                    self.assertEqual(status2, 200)
                self.assertEqual(m.call_count, first, "within the floor, hold the scan")
            # floor elapses (0): the still-pending change now rescans
            with mock.patch.object(server, "RESCAN_MIN_S", 0):
                with mock.patch.object(server, "scan", wraps=server.scan) as m2:
                    status3, body3 = client.get("/api/all?days=7")
                    self.assertEqual(status3, 200)
                self.assertEqual(m2.call_count, 1, "after the floor, the pending change rescans")
                self.assertEqual(json.loads(body3)["n_turns"], n1 + 1, "rescan picks up the debounced turn")
            client.close()
        finally:
            tmp.cleanup()
            server._cache.update(saved_cache)


class TestDbUnavailable(unittest.TestCase):
    """A missing DB must surface as 503 with a machine-readable error (not 500).

    ServerClient starts cold (key=None), so the first request rescans and hits
    the missing file deterministically. Deleting after a warm request would
    serve stale cached 200s until TTL — flaky.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "opencode.db")
        build_empty(self.db)
        for p in (self.db, self.db + "-wal", self.db + "-shm"):
            if os.path.exists(p):
                os.remove(p)
        self.client = ServerClient(self.db)

    def tearDown(self):
        self.client.close()
        self.tmp.cleanup()

    def test_503_missing_db(self):
        for meth, path in (("get", "/api/health"), ("get", "/api/all"), ("post", "/api/refresh")):
            status, body = getattr(self.client, meth)(path)
            self.assertEqual(status, 503, f"{path} -> {body}")
            self.assertIn("database unavailable", json.loads(body)["error"])


class TestLiveMode(unittest.TestCase):
    """/api/all stamps the raw-scan generation time (issue #13, live mode).

    raw_scan_ts is attached at the HTTP layer only, on a fresh shallow copy:
    the aggregate LRU stores payloads by reference and must never carry the
    key. Two unchanged GETs are byte-identical; a real change (insert +
    POST /api/refresh) advances the stamp.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "opencode.db")
        build_fixture(cls.db)
        cls.client = ServerClient(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.tmp.cleanup()

    def setUp(self):
        # the module-level aggregate LRU is shared across tests
        server._agg.clear()

    def _get_all(self):
        status, body = self.client.get("/api/all")
        self.assertEqual(status, 200, body)
        return body

    def test_all_includes_raw_scan_ts(self):
        d = json.loads(self._get_all())
        self.assertIn("raw_scan_ts", d)
        self.assertIsInstance(d["raw_scan_ts"], float)
        self.assertGreater(d["raw_scan_ts"], 0)

    def test_consecutive_gets_byte_identical(self):
        b1 = self._get_all()
        b2 = self._get_all()
        self.assertEqual(b1, b2, "unchanged DB -> identical bodies")

    def test_raw_scan_ts_advances_after_refresh(self):
        t1 = json.loads(self._get_all())["raw_scan_ts"]
        t = _ts((datetime.now() - timedelta(days=1)).replace(
            hour=12, minute=0, second=0, microsecond=0))
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO message VALUES (?, 's1', ?, ?, ?)",
            ("mLiveMode", t, t, json.dumps({
                "role": "assistant", "agent": "build",
                "modelID": "test-27b", "providerID": "vader",
                "tokens": {"input": 0, "output": 0, "reasoning": 0,
                           "cache": {"read": 0, "write": 0}},
                "time": {"created": t, "completed": t + 500},
            })),
        )
        conn.commit()
        conn.close()
        # POST /api/refresh is a no-op within 1 s of the last scan
        time.sleep(1.1)
        status, body = self.client.post("/api/refresh")
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)["ok"])
        t2 = json.loads(self._get_all())["raw_scan_ts"]
        self.assertGreater(t2, t1)

    def test_cached_aggregate_has_no_raw_scan_ts(self):
        self._get_all()
        cached = server._agg.get((None, None))
        self.assertIsNotNone(cached, "all-time aggregate should be in the LRU")
        self.assertNotIn("raw_scan_ts", cached,
                         "raw_scan_ts must not be stored in the cached aggregate")

    def test_response_is_fresh_shallow_copy(self):
        # The body must be a NEW dict, not the cached aggregate object itself:
        # if it were the same reference, anything that mutates the payload
        # (e.g. a future raw_scan_ts attached in place) would poison the LRU.
        self._get_all()
        cached = server._agg[(None, None)]
        captured = {}
        real = server.Handler._json

        def spy(self_, obj, code=200):
            captured.setdefault("payload", obj)
            return real(self_, obj, code)

        with mock.patch.object(server.Handler, "_json", spy):
            self._get_all()
        payload = captured["payload"]
        self.assertIsNot(payload, cached, "response must be a fresh copy")
        self.assertEqual(payload["n_sessions"], cached["n_sessions"])  # same content


class TestServerBind(unittest.TestCase):
    """Startup must not depend on reverse DNS of the bind address.

    CPython's HTTPServer.server_bind calls socket.getfqdn(host) on the bind
    address. On hosts where reverse DNS is slow/broken (observed: ~35s stall
    on macOS, issue #16) the first startup looks hung. DashboardServer
    bypasses that, so bind must never touch getfqdn.
    """

    def test_bind_does_not_reverse_lookup(self):
        import socket
        with mock.patch.object(socket, "getfqdn",
                               side_effect=AssertionError("getfqdn called on bind")):
            srv = server.DashboardServer(("127.0.0.1", 0), server.Handler)
            self.assertEqual(srv.server_name, "127.0.0.1")
            self.assertEqual(srv.server_port, srv.server_address[1])
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
