#!/usr/bin/env python3
"""OpenCode Dashboard — read-only analytics over opencode.db.

Stdlib only. Opens the DB read-only, scans session/message/part into
in-memory aggregates (content-signature-gated, TTL'd, with a per-range
aggregate LRU), and serves them as JSON plus a single-page dashboard.
"""

import argparse
import calendar
import json
import math
import os
import re
import socketserver
import sqlite3
import statistics
import sys
import threading
import time
from collections import Counter, OrderedDict, defaultdict
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.expanduser("~/.local/share/opencode/opencode.db")
TTL_S = 120
# Re-scan throttle: on a live DB the content signature flips with every
# opencode commit (about once per 1-2 s while a session is active) and a full
# scan costs ~2.4 s, so without a floor we'd be scanning per request. A usage
# dashboard tolerates a 15 s freshness cap; POST /api/refresh is the escape
# hatch for callers that need data right now.
RESCAN_MIN_S = 15
# A turn is counted as "in flight" only while it has been active (part
# activity) within this window; anything quieter is treated as interrupted
# (issue #21: stale in-progress turns must not inflate the HUD counter).
# 10 min >> the slowest healthy stream (part updates every few seconds even
# at ~1 tok/s) and >> observed queue waits (minutes under heavy load).
INFLIGHT_ACTIVE_MS = 600_000
# A11 canary: a turn source older than this counts as "stale" relative to a
# live session/shadow table (1 day >> any healthy gap between the newest turn
# and the newest session update).
CANARY_DEAD_MS = 86_400_000
# OpenCode v2 storage layout (verified empirically against opencode v2.5.1,
# 2026-12-30): the same opencode.db grows a second, event-sourced store —
# `session_v2` / `session_message` / `session_part` — while the v1
# `session` / `message` / `part` tables keep being written up to the upgrade
# moment and then freeze. v2 lazily "projects" v1 sessions into the new
# store; the projection is a strict subset (verified: 0/997 projected
# sessions had a fresher or token-richer session_v2 row than their legacy
# row), so the merge policy is:
#   * legacy store wins every overlapping row (ids are shared 1:1);
#   * v2 store contributes only ids the legacy store does not have
#     (new sessions, post-migration messages, materialized/inline parts);
#   * compactions are de-duplicated per session with a tolerance window —
#     the migration re-stamps copied compactions by a few ms (observed max
#     drift 14 ms), genuinely new ones are minutes+ apart.
# Parts also moved shape: v2 tool parts carry the tool name in `name`
# (v1: `tool`), timings in `data.time.{created,ran,completed}` (v1:
# `state.time.{start,end}`), and opencode renamed `bash`->`shell` /
# `task`->`subagent` (documented in the v1->v2 migration guide), so v2
# names are aliased back to the v1 canonical names for trend continuity.
V2_TABLES = ("session_v2", "session_message", "session_part")
_V2_TOOL_ALIASES = {"shell": "bash", "subagent": "task"}
_COMPACTION_DEDUP_MS = 1000
STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/chart.umd.min.js": "chart.umd.min.js",
}

_ctx_lock = threading.Lock()
_cache = {"db_path": None, "key": None, "ts": 0.0, "data": None}
# LRU of aggregated payloads, (start_ms, end_ms) -> data. Entries are only
# valid for the current raw scan: get_cache() clears this whenever a new scan
# lands, so the range alone is a safe key. Bounded so a churning set of
# custom ranges can't grow memory without limit.
AGG_CACHE_MAX = 64
_agg = OrderedDict()


def _local(ms):
    """ms epoch -> (date 'YYYY-MM-DD', hour, weekday 0=Mon). None-safe."""
    if not ms:
        return None, None, None
    t = time.localtime(ms / 1000)
    return time.strftime("%Y-%m-%d", t), t.tm_hour, t.tm_wday


def _dict_or(x):
    """Guard for traversing a value parsed out of a JSON blob: only dict
    shapes are traversable. A `time`/`state`/`metadata` value that arrives
    as a list/str/number degrades to {} instead of raising TypeError and
    killing the whole scan. Used at the v2 parse sites (the v1 paths keep
    their historical `or {}` behavior)."""
    return x if isinstance(x, dict) else {}


def _pick_model(msg_model_id, msg_provider, session_model):
    """Prefer per-message model, fall back to session-level model dict.

    Handles opencode's `providerID: "provider:model"` shorthand (model id
    unresolved -> the part after the colon is the model id) and normalizes
    every missing fragment to "unknown" (issue #12).
    """
    mid = (msg_model_id or "").strip()
    prov = (msg_provider or "").strip()
    if not mid and not prov and isinstance(session_model, dict):
        mid = (session_model.get("id") or "").strip()
        prov = (session_model.get("providerID") or "").strip()
    if not mid and prov and ":" in prov:
        prov, mid = prov.split(":", 1)
    return (mid or "unknown", prov or "unknown")


def _fmt_tokens(n):
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k"


def _pct(sorted_vals, p):
    """Nearest-rank percentile of an already-sorted non-empty list (issue #8)."""
    k = min(len(sorted_vals), max(1, math.ceil(p * len(sorted_vals))))
    return sorted_vals[k - 1]


def _parse_message(r, sessions, require_role=True, data=None):
    """Build a turn record from a message row, or None.

    `require_role=False` is the v2 path: `session_message` rows are already
    filtered by their `type` column and their data JSON carries no `role`.
    `data` lets the caller pass an already-parsed JSON dict (the v2 scan
    parses once and reuses the dict for inline part extraction).

    Model resolution handles both shapes: v1 messages carry `modelID` /
    `providerID` strings; v2 messages carry a `model` dict
    (`{id, providerID, variant}`). v1 rows never have a `model` key, so the
    dict lookup is a no-op there (golden-safe).

    Error shapes: v1 `{name, data: {statusCode, metadata: {url}}}`;
    v2 `{type, message, status?, response?}` — no nested data, so v2 errors
    map type->error and status->err_status, with no url.
    """
    try:
        d = data if data is not None else json.loads(r["data"])
    except (ValueError, TypeError):
        return None
    if require_role and d.get("role") != "assistant":
        return None
    mtime = d.get("time") or {}
    tokens = d.get("tokens") or {}
    cache = tokens.get("cache") or {}
    err = d.get("error") or {}
    if isinstance(err, dict) and err.get("name"):
        meta = err.get("data") or {}
        rec = {
            "error": err.get("name"),
            "err_status": meta.get("statusCode"),
            "err_url": (meta.get("metadata") or {}).get("url") if isinstance(meta.get("metadata"), dict) else None,
        }
    elif isinstance(err, dict) and err.get("type"):
        rec = {"error": err.get("type"), "err_status": err.get("status"), "err_url": None}
    else:
        rec = {"error": None, "err_status": None, "err_url": None}
    msg_model = d.get("model")
    if not isinstance(msg_model, dict):
        msg_model = {}
    sess = sessions.get(r["session_id"], {})
    return {
        "msg_id": r["id"],
        "session": r["session_id"],
        "created": mtime.get("created") or r["time_created"],
        "completed": mtime.get("completed"),
        "agent": d.get("agent") or "unknown",
        "model": _pick_model(
            d.get("modelID") or msg_model.get("id"),
            d.get("providerID") or msg_model.get("providerID"),
            sess.get("model"),
        ),
        "in": tokens.get("input") or 0,
        "out": tokens.get("output") or 0,
        "reason": tokens.get("reasoning") or 0,
        "cache_r": cache.get("read") or 0,
        **rec,
    }


def _session_entry(r):
    """Session row -> scan dict. Shared by the v1 `session` and v2
    `session_v2` reads (identical column names in both stores)."""
    try:
        mjson = json.loads(r["model"]) if r["model"] else {}
    except (ValueError, TypeError):
        mjson = {}
    if not isinstance(mjson, dict):
        mjson = {}
    return {
        "parent": r["parent_id"],
        "dir": r["directory"] or "unknown",
        "title": r["title"] or "(untitled)",
        "agent": r["agent"] or "unknown",
        "model": mjson,
        "tokens": sum(
            r[c] or 0
            for c in (
                "tokens_input", "tokens_output", "tokens_reasoning",
                "tokens_cache_read", "tokens_cache_write",
            )
        ),
        "created": r["time_created"],
        "updated": r["time_updated"],
    }


def _absorb_part(b, mid, sid, tc, tu, ptype, tool=None, status=None,
                 start=None, end=None, cmd_exit=None, has_exit=False):
    """Shared part bookkeeping for every part source (v1 `part` rows, v2
    `session_part` rows, v2 inline `content` items). `b` is the scan's
    bookkeeping dict: tool_parts / compactions lists + the five per-message
    timing maps. Field extraction happens at the call sites (the stores
    differ in shape); this function only records. Exact v1 semantics:
    tool/compaction bookkeeping by type, part_first/part_last over ALL
    part types, gen span + stream time over text/reasoning only."""
    if ptype == "tool":
        b["tool_parts"].append({
            "msg": mid,
            "tool": tool or "unknown",
            "status": status or "unknown",
            "start": start,
            "end": end,
            "cmd_exit": cmd_exit,
            "has_exit": has_exit,
        })
    elif ptype == "compaction":
        b["compactions"].append((tc, sid))
    if tc is not None:
        prev = b["part_first"].get(mid)
        if prev is None or tc < prev:
            b["part_first"][mid] = tc
    if tu is not None:
        prev = b["part_last"].get(mid)
        if prev is None or tu > prev:
            b["part_last"][mid] = tu
    if ptype in ("text", "reasoning"):
        if tc is not None:
            prev = b["part_gen_start"].get(mid)
            if prev is None or tc < prev:
                b["part_gen_start"][mid] = tc
        if tu is not None:
            prev = b["part_gen_end"].get(mid)
            if prev is None or tu > prev:
                b["part_gen_end"][mid] = tu
        # A5: per-message model streaming wall time = the sum of each
        # text/reasoning part's own (time_updated - time_created) span.
        # The gen span (gen_end - gen_start) is NOT used: it would count
        # tool time BETWEEN text blocks as model time.
        if tc is not None and tu is not None and tu >= tc:
            b["part_stream_ms"][mid] = b["part_stream_ms"].get(mid, 0) + (tu - tc)


def _is_dead_shell(t):
    """A14: an "interrupted shell" is a turn with zero output tokens AND no
    time.completed — an aborted/queued request that never produced a token.

    It is excluded from `n_turns` and from every per-agent / per-model turn
    count (which are the error-rate denominators). Turns WITH output tokens
    are kept even without time.completed (golden fixture m3: 10 out, never
    completed), and completed turns are always kept.

    Denominator consistency: `n_turns`, `agents[*].turns`, and `models[*].turns`
    all draw on this same filter, so `n_turns == sum(agents turns) ==
    sum(models turns)` and the error-rate denominators never disagree.
    """
    return t["out"] == 0 and t["completed"] is None


def _streaks(day_set, anchor_date=None):
    if not day_set:
        return {"current": 0, "longest": 0}
    days = sorted(day_set)
    cur = longest = 1
    for prev, nxt in zip(days, days[1:]):
        if (date.fromisoformat(nxt) - date.fromisoformat(prev)).days == 1:
            cur += 1
            longest = max(longest, cur)
        else:
            cur = 1
    # "Current" is measured from `anchor_date` (the window end, capped at today)
    # or, when all-time, from today.
    ref = anchor_date if anchor_date is not None else date.today()
    anchor = ref if ref.isoformat() in day_set else (
        ref - timedelta(days=1) if (ref - timedelta(days=1)).isoformat() in day_set else None
    )
    if anchor is not None:
        c, d = 0, anchor
        while d.isoformat() in day_set:
            c += 1
            d -= timedelta(days=1)
        return {"current": c, "longest": longest}
    return {"current": 0, "longest": longest}


def scan(db_path):
    t0 = time.time()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    # A2: read session/message/part inside ONE read transaction. A WAL reader
    # pins its snapshot at first read, so three separate autocommit reads can
    # straddle a concurrent opencode write and hand the raw cache a torn state
    # (e.g. a turn whose session row is not visible yet). One transaction
    # makes the whole raw snapshot all-or-nothing. (Same for the v2 store
    # reads below — one snapshot across both stores.)
    conn.isolation_level = None
    conn.execute("BEGIN")

    session_cols = (
        "id, parent_id, directory, title, agent, model, cost, "
        "tokens_input, tokens_output, tokens_reasoning, "
        "tokens_cache_read, tokens_cache_write, time_created, time_updated"
    )

    try:
        # ---- v1 store (session / message / part) -------------------------
        sessions = {}
        for r in conn.execute(f"SELECT {session_cols} FROM session"):
            sessions[r["id"]] = _session_entry(r)

        turns = []
        for r in conn.execute("SELECT id, session_id, time_created, data FROM message"):
            turn = _parse_message(r, sessions)
            if turn:
                turns.append(turn)

        turns_index = {t["msg_id"]: i for i, t in enumerate(turns)}

        tool_parts = []
        compactions = []
        # Per-message part timestamps for the decode-tps / TTFT HUD fields
        # (issue #21). Single pass: first part created across ALL part types
        # (step-start ≈ first-token arrival), plus the text/reasoning span that
        # bounds the actual token streaming.
        part_first = {}   # msg_id -> min time_created over all parts
        part_gen_start = {}  # msg_id -> min time_created over text/reasoning parts
        part_gen_end = {}    # msg_id -> max time_updated over text/reasoning parts
        part_stream_ms = {}  # msg_id -> sum of (updated - created) over text/reasoning parts (A5)
        part_last = {}       # msg_id -> max time_updated over all parts (last activity)
        books = {
            "tool_parts": tool_parts, "compactions": compactions,
            "part_first": part_first, "part_gen_start": part_gen_start,
            "part_gen_end": part_gen_end, "part_stream_ms": part_stream_ms,
            "part_last": part_last,
        }
        part_msg_ids = set()  # message ids carrying at least one v1 part
        for r in conn.execute(
            "SELECT id, message_id, session_id, time_created, time_updated, data FROM part"
        ):
            try:
                d = json.loads(r["data"])
            except (ValueError, TypeError):
                continue
            ptype = d.get("type")
            mid = r["message_id"]
            part_msg_ids.add(mid)
            if ptype == "tool":
                st = d.get("state") or {}
                tm = st.get("time") or {}
                # Command-level exit code (bash-like tools). opencode marks a
                # shell "completed" even when the command exits non-zero, so the
                # real failure rate lives in state.metadata.exit, NOT
                # state.status. `has_exit` distinguishes "no exit code emitted"
                # (most tools) from "exit code present but null" — the former
                # makes a tool's cmd_error_rate None, not 0.
                meta = st.get("metadata") if isinstance(st.get("metadata"), dict) else {}
                _absorb_part(
                    books, mid, r["session_id"], r["time_created"], r["time_updated"], ptype,
                    tool=d.get("tool"), status=st.get("status"),
                    start=tm.get("start"), end=tm.get("end"),
                    cmd_exit=meta.get("exit") if "exit" in meta else None,
                    has_exit="exit" in meta,
                )
            else:
                _absorb_part(
                    books, mid, r["session_id"], r["time_created"], r["time_updated"], ptype
                )

        # ---- v2 store (session_v2 / session_message / session_part) -------
        # Present since the v1->v2 upgrade; the upgrade lazily projects v1
        # sessions into it and writes all new activity there while the v1
        # tables freeze. Merge policy (see V2_TABLES comment): the v1 store
        # wins every overlapping id (the projection is a strict subset), the
        # v2 store contributes only what the v1 store lacks. Absent tables ->
        # pure v1 scan, byte-identical to the pre-v2 behavior.
        v2_scan = None
        table_names = {
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if set(V2_TABLES) <= table_names:
            v2_scan = {"sessions": 0, "turns_seen": 0, "turns_parsed": 0,
                       "turns_added": 0, "parts": 0, "inline_parts": 0,
                       "compactions": 0}

            for r in conn.execute(f"SELECT {session_cols} FROM session_v2"):
                if r["id"] in sessions:
                    continue  # v1 wins the overlap
                sessions[r["id"]] = _session_entry(r)
                v2_scan["sessions"] += 1

            v2_part_msg_ids = set()
            for r in conn.execute(
                "SELECT message_id, session_id, time_created, time_updated, data FROM session_part"
            ):
                try:
                    d = json.loads(r["data"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(d, dict):
                    continue  # valid JSON, wrong shape — skip (do NOT mark
                    # the message covered, so its inline fallback still works)
                mid = r["message_id"]
                v2_part_msg_ids.add(mid)
                if mid in part_msg_ids:
                    continue  # v1 parts win the overlap (measured disjoint today)
                ptype = d.get("type")
                if ptype == "tool":
                    st = _dict_or(d.get("state"))
                    # v2 tool shape: name in `name` (aliased back to the v1
                    # canonical name), timing in data.time.{created,ran,
                    # completed} (v1: state.time.{start,end}), exit code still
                    # in state.metadata.exit.
                    tt = _dict_or(d.get("time"))
                    meta = _dict_or(st.get("metadata"))
                    name = d.get("name") or d.get("tool")
                    _absorb_part(
                        books, mid, r["session_id"], r["time_created"], r["time_updated"], ptype,
                        tool=_V2_TOOL_ALIASES.get(name, name), status=st.get("status"),
                        start=tt.get("ran") or tt.get("created"), end=tt.get("completed"),
                        cmd_exit=meta.get("exit") if "exit" in meta else None,
                        has_exit="exit" in meta,
                    )
                else:
                    _absorb_part(
                        books, mid, r["session_id"], r["time_created"], r["time_updated"], ptype
                    )
                v2_scan["parts"] += 1

            # Messages: v2 adds only ids the v1 store lacks. A v2 message with
            # no parts in EITHER part source keeps its parts inline in
            # `data.content` (the projection materializes session_part lazily;
            # sessions the upgrade never touched keep parts inline) — those
            # inline items are absorbed as the part record below.
            covered = part_msg_ids | v2_part_msg_ids
            inline = []
            for r in conn.execute(
                "SELECT id, session_id, time_created, data FROM session_message"
                " WHERE type = 'assistant'"
            ):
                v2_scan["turns_seen"] += 1
                try:
                    d = json.loads(r["data"])
                except (ValueError, TypeError):
                    continue
                if not isinstance(d, dict):
                    continue  # valid JSON, wrong shape — not a parseable turn
                turn = _parse_message(r, sessions, require_role=False, data=d)
                if not turn:
                    continue
                v2_scan["turns_parsed"] += 1
                if turn["msg_id"] in turns_index:
                    continue  # v1 wins the overlap
                turns.append(turn)
                turns_index[turn["msg_id"]] = len(turns) - 1
                v2_scan["turns_added"] += 1
                if turn["msg_id"] not in covered:
                    inline.append((turn["msg_id"], turn["session"], d))

            for mid, sid, d in inline:
                for it in d.get("content") or []:
                    if not isinstance(it, dict):
                        continue
                    ptype = it.get("type")
                    tt = _dict_or(it.get("time"))
                    tc = tt.get("created")
                    tu = tt.get("completed")
                    if tu is None:
                        tu = tt.get("ran")
                    if ptype == "tool":
                        st = _dict_or(it.get("state"))
                        meta = _dict_or(st.get("metadata"))
                        name = it.get("name") or it.get("tool")
                        _absorb_part(
                            books, mid, sid, tc, tu, ptype,
                            tool=_V2_TOOL_ALIASES.get(name, name), status=st.get("status"),
                            start=tt.get("ran") or tt.get("created"), end=tt.get("completed"),
                            cmd_exit=meta.get("exit") if "exit" in meta else None,
                            has_exit="exit" in meta,
                        )
                    else:
                        _absorb_part(books, mid, sid, tc, tu, ptype)
                    v2_scan["inline_parts"] += 1

            # Compactions: the projection re-stamps copied compaction markers
            # by a few ms (observed max drift 14 ms), so exact-key dedupe
            # misses; per-session tolerance window instead. Tolerance
            # invariant: _COMPACTION_DEDUP_MS (1 s) sits far above the
            # observed copy drift (14 ms) and far below the smallest
            # genuine gap between same-session compaction markers — a
            # compaction is a full LLM pass, observed distinct gaps are
            # minutes+ — so copied markers collapse while genuinely new
            # ones survive. The baseline includes any compactions absorbed
            # from session_part above; NULL stamps carry no comparable time
            # and never enter it, and a NULL-stamped v2 row is skipped
            # outright: it could not be compared against a copied original,
            # so adding it risks a double count (every aggregate consumer
            # either filters NULL stamps or merely tolerates their absence).
            stamps_by_sid = {}
            for _t, _sid in compactions:
                if _t is not None:
                    stamps_by_sid.setdefault(_sid, []).append(_t)
            for r in conn.execute(
                "SELECT time_created, session_id FROM session_message"
                " WHERE type = 'compaction'"
            ):
                tc, sid = r["time_created"], r["session_id"]
                if tc is None:
                    continue  # malformed marker: nothing to dedupe on
                if any(abs(tc - s) <= _COMPACTION_DEDUP_MS
                       for s in stamps_by_sid.get(sid, ())):
                    continue  # copied marker — already counted
                compactions.append((tc, sid))
                stamps_by_sid.setdefault(sid, []).append(tc)
                v2_scan["compactions"] += 1

        # A11: schema-drift canary facts. `session_message` row count is
        # probed regardless of mode (the flag is computed in aggregate()).
        # None = table absent (pure v1 schema).
        session_message_rows = None
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'session_message'"
        ).fetchone() is not None:
            session_message_rows = conn.execute(
                "SELECT COUNT(*) FROM session_message"
            ).fetchone()[0]
        conn.execute("COMMIT")
    finally:
        # Close the read-only connection even if a read fails mid-transaction
        # (torn/corrupt snapshot): a failed scan must not leak the connection.
        conn.close()

    # Attach the streaming timing to every turn (incl. in-flight ones, which
    # are in `turns` too: assistant messages without time.completed).
    for t in turns:
        mid = t["msg_id"]
        fp = part_first.get(mid)
        gs = part_gen_start.get(mid)
        ge = part_gen_end.get(mid)
        t["ttft_ms"] = (
            max(0, fp - t["created"])
            if fp is not None and t["created"] is not None
            else None
        )  # first part (≈ first token) minus turn start; small negative jitter -> 0
        t["gen_start_ms"] = gs
        t["gen_end_ms"] = ge
        t["gen_span_ms"] = ge - gs if (gs is not None and ge is not None and ge >= gs) else None
        t["stream_ms"] = part_stream_ms.get(mid, 0)  # A5: model streaming wall time
        t["last_part_ms"] = part_last.get(mid)

    # tool wall-time per turn, keyed by msg id (index-independent, so a windowed
    # subset of turns can look up its own tool time without position bookkeeping)
    tool_time = {t["msg_id"]: 0.0 for t in turns}
    for tp in tool_parts:
        i = turns_index.get(tp["msg"])
        if i is None or not tp["start"] or not tp["end"] or tp["end"] < tp["start"]:
            continue
        tool_time[turns[i]["msg_id"]] += (tp["end"] - tp["start"]) / 1000.0

    # A11 canary facts: cheap maxes over the scan we just did (no extra query).
    latest_turn = max((t["created"] for t in turns if t["created"]), default=None)
    latest_session = max((s["updated"] for s in sessions.values() if s["updated"]), default=None)

    return {
        "db": os.path.abspath(db_path),
        "sessions": sessions,
        "turns": turns,
        "tool_parts": tool_parts,
        "compactions": compactions,
        "tool_time": tool_time,
        "now_ms": int(time.time() * 1000),
        "scan_ms": int((time.time() - t0) * 1000),
        "scan_rows": {"sessions": len(sessions), "turns": len(turns), "tool_parts": len(tool_parts)},
        "session_message_rows": session_message_rows,
        "latest_turn": latest_turn,
        "latest_session": latest_session,
        # None on pure v1 databases; per-store counters on v2 (canary + docs)
        "v2_scan": v2_scan,
    }


def aggregate(raw, start_ms=None, end_ms=None):
    """Aggregate raw scan intermediates into the dashboard payload.

    start_ms / end_ms define the turn-creation window [start, end) in epoch ms
    (server-local dates, produced by the caller). Both None = all-time, which
    must reproduce the pre-refactor payload byte-for-byte (modulo the
    inherently time-based generated_at / scan_ms).

    Window semantics: a turn is in-window iff its `created` is in [start, end);
    tool parts inherit membership from their owning turn (by part message id),
    compactions use their own timestamp; session-level surfaces collapse to the
    window's sessions. Session-lifetime token sums become in-window turn sums
    when windowed.
    """
    now_ms = raw["now_ms"]
    all_sessions = raw["sessions"]
    tool_time = raw["tool_time"]

    if start_ms is None:
        windowed = False
        win_end = now_ms
        wturns, wparts, wcomps = raw["turns"], raw["tool_parts"], raw["compactions"]
        wsessions = all_sessions
    else:
        windowed = True
        # A future end (custom range reaching tomorrow) can't swallow "now" —
        # but the from/to date bounds used below stay the user's actual dates.
        win_end = min(end_ms, now_ms)
        wturns = [t for t in raw["turns"] if t["created"] is not None and start_ms <= t["created"] < win_end]
        win_msg = {t["msg_id"] for t in wturns}
        wparts = [p for p in raw["tool_parts"] if p["msg"] in win_msg]
        wcomps = [c for c in raw["compactions"] if c[0] is not None and start_ms <= c[0] < win_end]
        wsess = {t["session"] for t in wturns}
        wsessions = {sid: s for sid, s in all_sessions.items() if sid in wsess}

    sessions = wsessions
    turns, tool_parts, compactions = wturns, wparts, wcomps
    # per-turn tool wall-time, parallel to `turns` (same index trick as before)
    tool_time_by_turn = [tool_time.get(t["msg_id"], 0.0) for t in turns]

    data = {"generated_at": int(time.time()), "db": raw["db"]}

    # ---- data canary (A11) ------------------------------------------------------
    # Schema-drift sentinel: flag when opencode's newer `session_message`
    # shadow table is non-empty but the `message` source this dashboard scans
    # is dead (no turns, or the newest turn is older than CANARY_DEAD_MS), or
    # when sessions keep advancing while turns have stalled. Values are raw
    # facts (None-safe) so the UI can explain the flag.
    sm_rows = raw.get("session_message_rows")
    latest_turn = raw.get("latest_turn")
    latest_session = raw.get("latest_session")
    # v2 mode: the full session_v2/session_message/session_part triple is
    # present and scan() reads it, so session_message is the PRIMARY store
    # now — "primary dead, shadow alive" no longer describes it (and an idle
    # v2 install would false-flag forever). The v1 semantics stay for
    # v1-only databases (and partial stores we can't read).
    v2_mode = raw.get("v2_scan") is not None
    turns_stale = latest_turn is None or (now_ms - latest_turn) > CANARY_DEAD_MS
    canary_flags = []
    if sm_rows and turns_stale and not v2_mode:
        canary_flags.append("primary_dead_shadow_alive")
    if (
        latest_session is not None
        and (now_ms - latest_session) <= CANARY_DEAD_MS
        and turns_stale
    ):
        canary_flags.append("sessions_ahead_of_turns")
    # v2-mode sentinel: the newer store has rows but the assistant read
    # matched NONE of them — the `type` column drifted or the store moved
    # on again. Alive-but-unread is the v2 flavor of the old flag.
    # Fresh-install guard: with zero merged sessions there is nothing a
    # user could have read yet (rows are bootstrap/orphan noise), so a
    # zero-assistant-match store is expected there, not drift. The
    # sessions-exist-but-no-assistant-yet window (user rows awaiting the
    # first reply) stays flagged by design: it is transient (clears on the
    # first response) and, per review, arguably informative.
    if (
        v2_mode
        and sm_rows
        and all_sessions
        and raw["v2_scan"]["turns_seen"] == 0
    ):
        canary_flags.append("v2_store_unread")
    data["data_canary"] = {
        "ok": not canary_flags,
        "flags": canary_flags,
        "session_message_rows": sm_rows,
        "latest_turn": latest_turn,
        "latest_session": latest_session,
    }

    # ---- KPIs ---------------------------------------------------------------
    day_set = set()
    for t in turns:
        dte, _, _ = _local(t["created"])
        if dte:
            day_set.add(dte)
    turn_durs = [
        (t["completed"] - t["created"]) / 1000.0
        for t in turns
        if t["completed"] and t["created"] and t["completed"] > t["created"]
    ]
    data["n_sessions"] = len(wsessions)
    data["n_subagents"] = sum(1 for s in wsessions.values() if s["parent"])
    # A14: interrupted shells (zero output tokens, never completed) don't
    # count as turns — see _is_dead_shell for the denominator rules.
    data["n_turns"] = sum(1 for t in turns if not _is_dead_shell(t))
    # Tokens KPI: all-time = session-lifetime totals (tracks the whole inbox);
    # windowed = in-window assistant-turn tokens (session totals would leak the
    # full lifetime of every windowed session).
    if windowed:
        data["total_tokens"] = sum(t["in"] + t["out"] + t["reason"] + t["cache_r"] for t in turns)
    else:
        data["total_tokens"] = sum(s["tokens"] for s in wsessions.values())
    data["total_in"] = sum(t["in"] for t in turns)
    data["total_out"] = sum(t["out"] for t in turns)
    data["total_reason"] = sum(t["reason"] for t in turns)
    data["total_cache_r"] = sum(t["cache_r"] for t in turns)
    data["api_errors"] = sum(1 for t in turns if t["error"])
    data["median_turn_s"] = round(statistics.median(turn_durs), 1) if turn_durs else None
    data["median_tps"] = None  # set after throughput pass
    # Streaks: all-time anchors to today; a window anchors to min(range end,
    # today) so a historical range shows the streak as it stood then.
    if windowed:
        dte_end, _, _ = _local(end_ms - 1)
        streak_anchor = min(date.fromisoformat(dte_end), date.today()) if dte_end else date.today()
    else:
        streak_anchor = None
    data["streaks"] = _streaks(day_set, streak_anchor)

    # ---- daily series -------------------------------------------------------
    daily = {}
    for t in turns:
        dte, _, _ = _local(t["created"])
        if not dte:
            continue
        row = daily.setdefault(
            dte, {"turns": 0, "sessions": 0, "in": 0, "out": 0, "reason": 0, "cache": 0, "compactions": 0}
        )
        for k, v in (("turns", 1), ("in", t["in"]), ("out", t["out"]), ("reason", t["reason"]), ("cache", t["cache_r"])):
            row[k] += v
    for c, _sid in compactions:
        dte, _, _ = _local(c)
        if dte:
            daily.setdefault(dte, {"turns": 0, "sessions": 0, "in": 0, "out": 0, "reason": 0, "cache": 0, "compactions": 0})["compactions"] += 1
    for s in sessions.values():
        dte, _, _ = _local(s["created"])
        if dte:
            daily.setdefault(dte, {"turns": 0, "sessions": 0, "in": 0, "out": 0, "reason": 0, "cache": 0, "compactions": 0})["sessions"] += 1
    if windowed:
        # date bounds stay the user's actual [from, to] even when `to` is ahead
        # of now (membership was already clamped above)
        dmin, _, _ = _local(start_ms)
        dmax, _, _ = _local(end_ms - 1)
        keys = [k for k in sorted(daily) if dmin and dmax and dmin <= k <= dmax]
    else:
        keys = sorted(daily)
    data["daily"] = [{"date": k, **daily[k]} for k in keys]

    # ---- heatmaps -----------------------------------------------------------
    hourly = [[0] * 24 for _ in range(7)]
    calendar = Counter()
    for t in turns:
        dte, h, w = _local(t["created"])
        if dte is None:
            continue
        hourly[w][h] += 1
        calendar[dte] += 1
    data["hourly"] = hourly
    data["calendar"] = dict(calendar)

    # ---- agents -------------------------------------------------------------
    agents = defaultdict(lambda: {"sessions": 0, "subagents": 0, "tokens": 0, "turns": 0, "errors": 0})
    for s in sessions.values():
        a = agents[s["agent"]]
        a["sessions"] += 1
        a["subagents"] += 1 if s["parent"] else 0
    if windowed:
        for t in turns:
            agents[t["agent"]]["tokens"] += t["in"] + t["out"] + t["reason"] + t["cache_r"]
    else:
        for s in sessions.values():
            agents[s["agent"]]["tokens"] += s["tokens"]
    for t in turns:
        if _is_dead_shell(t):
            continue
        a = agents[t["agent"]]
        a["turns"] += 1
        a["errors"] += 1 if t["error"] else 0
    data["agents"] = [
        {"agent": k, **v} for k, v in sorted(agents.items(), key=lambda kv: -kv[1]["sessions"])
    ]

    # ---- models + throughput ------------------------------------------------
    models = {}
    for s in sessions.values():
        key = _pick_model(None, None, s["model"])
        m = models.setdefault(key, {"label": None, "sessions": 0, "tokens": 0, "turns": 0, "errors": 0, "tps": [], "gen_tps": []})
        m["sessions"] += 1
        if m["label"] is None:
            m["label"] = f"{key[0] or '?'} @ {key[1] or '?'}"
    if windowed:
        for t in turns:
            m = models.setdefault(t["model"], {"label": f"{t['model'][0] or '?'} @ {t['model'][1] or '?'}", "sessions": 0, "tokens": 0, "turns": 0, "errors": 0, "tps": [], "gen_tps": []})
            m["tokens"] += t["in"] + t["out"] + t["reason"] + t["cache_r"]
    else:
        for s in sessions.values():
            models[_pick_model(None, None, s["model"])]["tokens"] += s["tokens"]
    for i, t in enumerate(turns):
        if _is_dead_shell(t):
            continue  # keep `i` aligned with tool_time_by_turn (parallel to turns)
        m = models.setdefault(t["model"], {"label": f"{t['model'][0] or '?'} @ {t['model'][1] or '?'}", "sessions": 0, "tokens": 0, "turns": 0, "errors": 0, "tps": [], "gen_tps": []})
        m["turns"] += 1
        m["errors"] += 1 if t["error"] else 0
        if t["completed"] and t["created"]:
            pure = (t["completed"] - t["created"]) / 1000.0 - tool_time_by_turn[i]
            if 1.0 <= pure <= 3600.0 and t["out"] > 0:
                m["tps"].append(t["out"] / pure)
    data["models"] = []
    for (mid, prov), m in models.items():
        if m["turns"] == 0 and m["tokens"] == 0:
            continue  # phantom rows: no turns and no tokens (issue #12)
        tps = sorted(m["tps"])
        data["models"].append({
            "model": mid,
            "provider": prov,
            "label": m["label"],
            "sessions": m["sessions"],
            "turns": m["turns"],
            "tokens": m["tokens"],
            "errors": m["errors"],
            "tps_median": round(statistics.median(tps), 1) if tps else None,
            "tps_samples": len(tps),
            "error_rate": round(m["errors"] / m["turns"], 3) if m["turns"] else 0.0,
        })
    data["models"].sort(key=lambda r: -r["tokens"])

    # ---- A10: turn-level attribution (additive) ------------------------------
    # The frozen `agents`/`models` draw ALL-TIME tokens from SESSION rows
    # (session-lifetime counters), so an agent whose sessions carry no token
    # counters (e.g. compaction — ~8.9M/30d of turn tokens in the real DB)
    # reads as 0 even though its message rows carry the real numbers.
    # `attribution` is the additive turn-level view: computed from message
    # rows only, over the same windowed `turns` list every other turn-level
    # surface uses — one source of truth, all-time and windowed alike.
    # Turn semantics differ from the frozen tables on purpose: every assistant
    # message row is a request (input tokens were consumed), so A14 dead shells
    # count here — their tokens and errors stay visible, and the attribution
    # turn sums intentionally exceed n_turns by the dead-shell count.
    attr_agents = {}
    attr_models = {}
    for t in turns:
        a = attr_agents.setdefault(t["agent"], {"tokens": 0, "turns": 0, "errors": 0, "sessions": 0})
        a["tokens"] += t["in"] + t["out"] + t["reason"] + t["cache_r"]
        a["turns"] += 1
        a["errors"] += 1 if t["error"] else 0
        key = t["model"]
        m = attr_models.setdefault(key, {
            "model": key[0], "provider": key[1],
            "label": f"{key[0] or '?'} @ {key[1] or '?'}",
            "tokens": 0, "turns": 0, "errors": 0, "sessions": 0,
        })
        m["tokens"] += t["in"] + t["out"] + t["reason"] + t["cache_r"]
        m["turns"] += 1
        m["errors"] += 1 if t["error"] else 0
    # distinct sessions with >=1 attributed turn (message-row derivable; the
    # frozen tables' session count is session-row based and not equivalent)
    sess_agents = {}
    sess_models = {}
    for t in turns:
        sess_agents.setdefault(t["agent"], set()).add(t["session"])
        sess_models.setdefault(t["model"], set()).add(t["session"])
    for k in attr_agents:
        attr_agents[k]["sessions"] = len(sess_agents.get(k, ()))
    for k in attr_models:
        attr_models[k]["sessions"] = len(sess_models.get(k, ()))
    data["attribution"] = {
        "agents": [
            {"agent": k, **v,
             "error_rate": round(v["errors"] / v["turns"], 3) if v["turns"] else 0.0}
            for k, v in sorted(attr_agents.items(), key=lambda kv: -kv[1]["tokens"])
        ],
        "models": [
            {**m, "error_rate": round(m["errors"] / m["turns"], 3) if m["turns"] else 0.0}
            for m in sorted(attr_models.values(), key=lambda m: -m["tokens"])
        ],
    }

    # ---- recent throughput (HUD) --------------------------------------------
    # Per-turn tok/s for every completed turn, using the same pure-time filter
    # as the model-level throughput above (tool wait excluded, 1..3600 s, out > 0).
    # gen_tps is the DECODE rate: (out + reasoning) over the span from the
    # first to the last text/reasoning part — queue wait and prefill are
    # outside it; tool time BETWEEN text blocks stays in the span (issue #21).
    recent = []
    tps_all = []  # unrounded values, for stats
    gen_tps_all = []  # unrounded decode tps, for the median
    for i, t in enumerate(turns):
        if not (t["completed"] and t["created"]):
            continue
        pure = (t["completed"] - t["created"]) / 1000.0 - tool_time_by_turn[i]
        if not (1.0 <= pure <= 3600.0 and t["out"] > 0):
            continue
        v = t["out"] / pure
        tps_all.append(v)
        gs = t["gen_span_ms"] / 1000.0 if t["gen_span_ms"] is not None else None
        gv = None
        if gs is not None and 1.0 <= gs <= 3600.0 and (t["out"] + t["reason"]) > 0:
            gv = (t["out"] + t["reason"]) / gs
        if gv is not None:
            gen_tps_all.append(gv)
            models[t["model"]]["gen_tps"].append(gv)
        tt = t["ttft_ms"] / 1000.0 if t["ttft_ms"] is not None else None
        recent.append({
            "ts": t["completed"],
            "model": t["model"][0] or "?",
            "end": f"{t['model'][0] or '?'} @ {t['model'][1] or '?'}",
            "tps": round(v, 1),
            "_v": v,  # unrounded value, dropped before serving
            "gen_tps": round(gv, 1) if gv is not None else None,
            "_gv": gv,  # unrounded decode tps, dropped before serving
            # gen_dur only alongside a valid gen_tps — a sub-1s span fails the
            # tps filter, and showing "decode 0.8s" with no rate would mislead
            "gen_dur": round(gs, 1) if gv is not None else None,
            "ttft": round(tt, 1) if tt is not None else None,
            "_tt": tt,  # unrounded ttft (s), dropped before serving
            "out": t["out"],
            "dur": round(pure, 1),
        })
    recent.sort(key=lambda r: r["ts"])
    # "avg last 10" is TIME-sorted by completion (issue #8), unlike the old
    # storage-order mean; computed on unrounded values so the mean stays exact.
    data["recent_tps_avg10"] = round(statistics.mean(r["_v"] for r in recent[-10:]), 1) if recent else None
    gen10 = [r["_gv"] for r in recent[-10:] if r["_gv"] is not None]
    data["recent_gen_tps_avg10"] = round(statistics.mean(gen10), 1) if gen10 else None
    # A8: pathological waits (over 1 h — same guard class as the tps
    # exclusions) never feed the recent average; a queued-then-resumed turn
    # must not drag the HUD "wait" figure into the hours.
    tt10 = [r["_tt"] for r in recent[-10:] if r["_tt"] is not None and r["_tt"] <= 3600.0]
    data["recent_ttft_avg10"] = round(statistics.mean(tt10), 1) if tt10 else None
    for r in recent:
        r.pop("_v")
        r.pop("_gv")
        r.pop("_tt")
    data["recent_tps"] = recent[-30:]
    data["median_tps"] = round(statistics.median(tps_all), 1) if tps_all else None
    data["median_gen_tps"] = round(statistics.median(gen_tps_all), 1) if gen_tps_all else None
    # A1-4: per-endpoint DECODE tok/s — the same quantity the HUD plots,
    # exposed so the "Fastest endpoint" insight ranks endpoints on decode
    # speed (effective tps would reward an endpoint that just stalls on
    # queue wait / prefill). Built after the recent pass (which populates
    # gen_tps); phantoms have no samples and drop out of the list.
    data["gen_tps_by_endpoint"] = [
        {
            "endpoint": m["label"],
            "tps_median": round(statistics.median(m["gen_tps"]), 1),
            "tps_samples": len(m["gen_tps"]),
        }
        for m in models.values() if m["gen_tps"]
    ]
    # In-flight turns = in-progress AND active (part activity within
    # INFLIGHT_ACTIVE_MS). A days-old interrupted turn must not show as
    # "in progress: queued 2d" (issue #21). Filter first, then pick the
    # newest — picking the newest in-progress and gating it afterwards would
    # hide an older actively-generating turn behind a newer dead session
    # (a long turn's created is older than a just-created zombie's).
    inflight = [
        t for t in turns
        if t["created"] and not t["completed"]
        and now_ms - max(t["created"], t["last_part_ms"] or 0) <= INFLIGHT_ACTIVE_MS
    ]
    # A7: serve the FULL active in-flight list (newest first), not just the
    # newest — concurrent sessions all deserve a line in the active zone.
    # Each entry carries its own phase/anchor so the UI computes a live
    # elapsed per turn (the LRU-cached snapshot would otherwise freeze for
    # up to ~2m15s). The "as of HH:MM" staleness cue is the top-level
    # raw_scan_ts attached at the HTTP layer — the scan this list was
    # computed from.
    inflight.sort(key=lambda t: t["created"], reverse=True)
    data["recent_in_flight"] = len(inflight)
    data["recent_in_progress"] = [
        {"model": t["model"][0] or "?",
         "end": f"{t['model'][0] or '?'} @ {t['model'][1] or '?'}",
         "started": t["created"],
         # "generating" = a text/reasoning part has started streaming; until
         # then the turn is queued (waiting for a token), so the elapsed time
         # anchors to the gen start, not the turn start.
         "phase": "generating" if t["gen_start_ms"] is not None else "waiting",
         "phase_anchor_ms": t["gen_start_ms"] if t["gen_start_ms"] is not None else t["created"],
         "phase_elapsed_s": max(0, round((now_ms - (
             t["gen_start_ms"] if t["gen_start_ms"] is not None else t["created"]
         )) / 1000))}
        for t in inflight
    ]

    # ---- tools ----------------------------------------------------------------
    # A3: parts owned by a turn that generated no work (no time.completed, or
    # zero output tokens — the batch-stamped zombie class) still count as
    # calls/errors, but never feed wall or latency — a part whose end got
    # batch-stamped at session close would otherwise inflate the p95 and the
    # wall-time by days. Orphan parts (owning turn not in this scan) are
    # unaffected: no orphan-part filtering (golden fixture part p9).
    # A4: `task` parts are subagent spawns, not tool calls — counted in
    # subagent_time instead of tools[].
    turn_by_msg = {t["msg_id"]: t for t in turns}
    tools = {}
    subagent_wall_s = 0.0
    for tp in tool_parts:
        own = turn_by_msg.get(tp["msg"])
        # A3: stale = the owning turn generated no work (never completed, or
        # zero-output batch-stamped zombie). Stale parts never feed wall or
        # latency — for `task` parts alike (round r1: the 181 h zombie's
        # dangling task part must not pollute subagent_time).
        stale = own is not None and (own["completed"] is None or own["out"] == 0)
        if tp["tool"] == "task":
            if not stale and tp["start"] and tp["end"] and tp["end"] >= tp["start"]:
                subagent_wall_s += (tp["end"] - tp["start"]) / 1000.0
            continue
        v = tools.setdefault(
            tp["tool"],
            {"calls": 0, "errors": 0, "cmd_errors": 0, "cmd_with_exit": 0,
             "lat": [], "wall": 0.0},
        )
        v["calls"] += 1
        v["errors"] += 1 if tp["status"] == "error" else 0
        # Command-level (exit-code) failures — a metric INDEPENDENT of the
        # opencode-level error bucket above: that one counts state.status
        # "error", this one counts completed/finished commands whose shell
        # exited non-zero. The two never share a part (a part is either
        # status "error" or completed/finished), so they can't double count.
        # Only parts that actually emitted an exit code qualify (has_exit);
        # cmd_with_exit feeds the null-rate condition (a tool that never emits
        # an exit code has cmd_error_rate None, not 0.0).
        if tp["has_exit"]:
            v["cmd_with_exit"] += 1
            # Only NUMERIC non-zero exits count as errors. A string-
            # serialized exit (a future opencode build might do this) counts
            # by its numeric value: "1" is a failure, "0" is not; any
            # non-numeric value never counts.
            x = tp["cmd_exit"]
            if isinstance(x, str):
                try:
                    x = float(x)
                except ValueError:
                    x = None
            if (tp["status"] in ("completed", "finished")
                    and isinstance(x, (int, float)) and x != 0):
                v["cmd_errors"] += 1
        # A3: stale parts contribute no wall or latency — (a) never-completed
        # turns (in-flight or abandoned) and (b) zero-output turns whose
        # completion was batch-stamped at session close (the 181 h zombies):
        # their part ends are close-time stamps, not real finish times.
        # Calls/errors still count; orphan parts (owning turn not in this scan)
        # are unaffected.
        if not stale and tp["start"] and tp["end"] and tp["end"] >= tp["start"]:
            v["lat"].append((tp["end"] - tp["start"]) / 1000.0)
            v["wall"] += (tp["end"] - tp["start"]) / 1000.0
    data["tools"] = []
    for name, v in tools.items():
        lat = sorted(v["lat"])
        data["tools"].append({
            "tool": name,
            "calls": v["calls"],
            "errors": v["errors"],
            "error_rate": round(v["errors"] / v["calls"], 3) if v["calls"] else 0.0,
            # command-level (exit-code) failures, independent of `errors`
            # above. cmd_error_rate is None when the tool never emits an exit
            # code (no part carries state.metadata.exit) — only shell-like
            # tools do, so read/grep/etc. show "—" rather than a false 0.0%.
            "cmd_errors": v["cmd_errors"],
            "cmd_error_rate": (
                round(v["cmd_errors"] / v["calls"], 2)
                if v["cmd_with_exit"] and v["calls"] else None
            ),
            "p50_s": round(_pct(lat, 0.50), 3) if lat else None,
            "p95_s": round(_pct(lat, 0.95), 3) if lat else None,
            "wall_s": round(v["wall"], 1),
        })
    data["tools"].sort(key=lambda r: -r["calls"])
    tools_wall_s = sum(t["wall_s"] for t in data["tools"])
    data["subagent_time"] = {
        "total_s": round(subagent_wall_s, 1),
        "share_of_wall": (
            round(subagent_wall_s / (tools_wall_s + subagent_wall_s), 3)
            if tools_wall_s + subagent_wall_s > 0 else None
        ),
    }

    # ---- time budget (A5) -----------------------------------------------------
    # Where completed-turn wall time went in the active period: model
    # streaming (text/reasoning part spans), in-process tool, subagent (task),
    # and wait/other (the remainder — queue wait, prefill, gaps between parts).
    # Window-aware: last 7 calendar days when all-time, [start, win_end) when
    # windowed. A turn counts iff it started AND completed in-period with a
    # positive span; its tool/task parts inherit membership from it and carry
    # the same A3 stale guard as tools[] wall (a zero-output owning turn's
    # parts are close-time stamps, not real durations). Orphan parts (owning
    # turn not in this period) are excluded here but still count in tools[].
    if windowed:
        b_start, b_end = start_ms, win_end
        # _local() is None-safe for out-of-range stamps (degenerate cache keys)
        d_lo, d_hi = _local(start_ms)[0], _local(end_ms - 1)[0]
        b_days = (date.fromisoformat(d_hi) - date.fromisoformat(d_lo)).days + 1 \
            if d_lo and d_hi else 1
    else:
        b_today = date.today()
        b_start = _day_ms((b_today - timedelta(days=6)).isoformat())
        b_end = _day_ms((b_today + timedelta(days=1)).isoformat())
        b_days = 7
    tb_total = tb_stream = tb_tool = tb_sub = 0.0
    tb_own = {}
    for t in turns:
        if not (t["completed"] and t["created"]) or not (b_start <= t["created"] < b_end):
            continue
        span = (t["completed"] - t["created"]) / 1000.0
        if span <= 0:
            continue
        tb_total += span
        tb_stream += (t.get("stream_ms") or 0) / 1000.0
        tb_own[t["msg_id"]] = t
    for tp in tool_parts:
        own = tb_own.get(tp["msg"])
        if own is None or own["out"] == 0:
            continue  # A3 stale guard (own is always completed here)
        if not tp["start"] or not tp["end"] or tp["end"] < tp["start"]:
            continue
        if tp["tool"] == "task":
            tb_sub += (tp["end"] - tp["start"]) / 1000.0
        else:
            tb_tool += (tp["end"] - tp["start"]) / 1000.0
    # Slices must sum to the total: if part timestamps overlap (stream + tool
    # + sub > span), scale them down so `other` stays >= 0 and the served
    # numbers always add up (A5 acceptance).
    s3 = tb_stream + tb_tool + tb_sub
    if s3 > tb_total > 0:
        f = tb_total / s3
        tb_stream, tb_tool, tb_sub = tb_stream * f, tb_tool * f, tb_sub * f
    tb_other = max(0.0, tb_total - tb_stream - tb_tool - tb_sub)
    total_r = round(tb_total, 1)
    stream_r = round(tb_stream, 1)
    tool_r = round(tb_tool, 1)
    sub_r = round(tb_sub, 1)
    # `other` absorbs the rounding remainder so the served slices sum exactly
    # to the served total.
    other_r = max(0.0, round(total_r - stream_r - tool_r - sub_r, 1))
    data["time_budget"] = {
        "days": b_days,
        "total_s": total_r,
        "model_s": stream_r,
        "tool_s": tool_r,
        "subagent_s": sub_r,
        "other_s": other_r,
    }

    # ---- errors ----------------------------------------------------------------
    api_err = Counter()
    for t in turns:
        if t["error"]:
            host = ""
            if t["err_url"]:
                host = t["err_url"].split("//", 1)[-1].split("/", 1)[0]
            api_err[" ".join(x for x in (t["error"], str(t["err_status"] or ""), host) if x)] += 1
    data["api_errors_top"] = [{"error": k, "count": v} for k, v in api_err.most_common(8)]

    # ---- context health -----------------------------------------------------------
    bin_edges = [0, 8000, 16000, 32000, 64000, 128000, float("inf")]
    hist = [0] * (len(bin_edges) - 1)
    big = 0
    for t in turns:
        for bi in range(len(bin_edges) - 1):
            if bin_edges[bi] <= t["in"] < bin_edges[bi + 1]:
                hist[bi] += 1
                break
        if t["in"] >= 64000:
            big += 1
    # 14d/prev-14d compaction windows anchor to min(range end, today);
    # all-time anchors to now (unchanged).
    comp_anchor = win_end if windowed else now_ms
    comp_recent = sum(1 for c, _sid in compactions if c and (comp_anchor - c) <= 14 * 86400000)
    comp_prev = sum(1 for c, _sid in compactions if c and 14 * 86400000 < (comp_anchor - c) <= 28 * 86400000)
    data["context"] = {
        "histogram": {
            "bins": [
                f"{bin_edges[i] // 1000}k-{bin_edges[i + 1] // 1000}k"
                if bin_edges[i + 1] != float("inf")
                else f"{bin_edges[i] // 1000}k+"
                for i in range(len(bin_edges) - 1)
            ],
            "values": hist,
        },
        "bloat_pct": round(100.0 * big / len(turns), 1) if turns else 0.0,
        "compactions_total": len(compactions),
        "compactions_14d": comp_recent,
        "compactions_prev_14d": comp_prev,
    }

    # ---- per-session compactions (A13) ---------------------------------------------
    # Top sessions by (in-window) compaction count, for the compact list under
    # the compaction chart. Titled from all_sessions (not the windowed
    # `sessions`) so a compaction in a session with no in-window turn still
    # resolves a title.
    comp_by_sess = Counter()
    for _c, sid in compactions:
        if sid:
            comp_by_sess[sid] += 1
    data["top_compactions"] = [
        {"id": sid,
         "title": all_sessions.get(sid, {}).get("title") or "(unknown session)",
         "compactions": n}
        for sid, n in comp_by_sess.most_common(10)
    ]

    # ---- projects -----------------------------------------------------------------
    projects = {}
    for s in sessions.values():
        p = projects.setdefault(s["dir"], {"sessions": 0, "tokens": 0})
        p["sessions"] += 1
    if windowed:
        for t in turns:
            s = sessions.get(t["session"])
            if s is None:
                # A2: turn's session row is missing from this scan's snapshot
                # (deleted/archived, or a torn write): degrade by skipping the
                # turn's tokens here instead of 500ing the whole request.
                continue
            d = s["dir"]
            projects.setdefault(d, {"sessions": 0, "tokens": 0})["tokens"] += t["in"] + t["out"] + t["reason"] + t["cache_r"]
    else:
        for s in sessions.values():
            projects[s["dir"]]["tokens"] += s["tokens"]
    data["projects"] = [{"dir": k, **v} for k, v in sorted(projects.items(), key=lambda kv: -kv[1]["tokens"])]

    # ---- top sessions ---------------------------------------------------------------
    turns_per_session = Counter(t["session"] for t in turns)
    errs_per_session = Counter(t["session"] for t in turns if t["error"])
    if windowed:
        tok_by_sess = Counter()
        for t in turns:
            tok_by_sess[t["session"]] += t["in"] + t["out"] + t["reason"] + t["cache_r"]
    span = {}
    if windowed:
        # in-window activity span per session (first turn start -> last turn
        # end) — session-lifetime duration would leak outside the window
        for t in turns:
            end_t = t["completed"] if (t["completed"] and t["completed"] > t["created"]) else t["created"]
            lo, hi = span.get(t["session"], (t["created"], end_t))
            span[t["session"]] = (min(lo, t["created"]), max(hi, end_t))
    top = []
    for sid, s in sessions.items():
        if windowed and sid in span:
            dur = (span[sid][1] - span[sid][0]) / 1000.0
        elif s["updated"] and s["created"] and s["updated"] >= s["created"]:
            dur = (s["updated"] - s["created"]) / 1000.0
        else:
            dur = None
        top.append({
            "id": sid,
            "title": s["title"],
            "agent": s["agent"],
            "model": _pick_model(None, None, s["model"])[0],
            "dir": (s["dir"] or "").rstrip("/").split("/")[-1] or (s["dir"] or ""),
            # windowed: ranked by in-window turn tokens; all-time: session-lifetime
            "tokens": tok_by_sess[sid] if windowed else s["tokens"],
            "turns": turns_per_session.get(sid, 0),
            "errors": errs_per_session.get(sid, 0),
            "duration_s": round(dur) if dur is not None else None,
            "subagent": 1 if s["parent"] else 0,
        })
    top.sort(key=lambda r: -r["tokens"])
    data["top_sessions"] = top[:20]

    # ---- insights ---------------------------------------------------------------------
    data["insights"] = _insights(turns, sessions, data, tool_parts, windowed)
    data["scan_ms"] = raw["scan_ms"]
    data["scan_rows"] = raw["scan_rows"]
    return data


def aggregate_cached(raw, start_ms=None, end_ms=None):
    """aggregate() with a small per-range LRU (see _agg).

    Windowed re-requests — the browser's 120s refresh, users flipping
    7d/30d/custom — otherwise re-aggregate the full raw (~400ms at ~34k
    turns) on every hit. Returns the stored payload on a hit; aggregate() is
    pure over raw, so the stored dict is safe to serve repeatedly. (A cached
    payload's generated_at is its computation time; the frontend does not
    display it.)
    """
    key = (start_ms, end_ms)
    with _ctx_lock:
        data = _agg.get(key)
        if data is not None:
            _agg.move_to_end(key)
            return data
    data = aggregate(raw, start_ms, end_ms)
    with _ctx_lock:
        _agg[key] = data
        _agg.move_to_end(key)
        while len(_agg) > AGG_CACHE_MAX:
            _agg.popitem(last=False)
    return data


def _day_ms(day_str):
    """Local midnight epoch-ms for a 'YYYY-MM-DD' date string.

    Uses `calendar.timegm` + `tm_gmtoff` rather than `time.mktime`, so the
    representable date range no longer depends on the C library: Darwin's
    `mktime()` only covers ~1900 onward while glibc's reaches ~20 AD, which
    made the identical range request 400 on macOS but 200 on Linux (issue #14).
    The offset is read at the UTC-approximated instant and corrected once more
    if the first correction crosses a DST boundary.
    """
    y, m, d = (int(x) for x in day_str.split("-"))
    t0 = calendar.timegm((y, m, d, 0, 0, 0, 0, 0, -1))
    o0 = time.localtime(t0).tm_gmtoff
    t = t0 - o0
    if time.localtime(t).tm_gmtoff != o0:  # crossed a DST boundary: re-correct
        t = t0 - time.localtime(t).tm_gmtoff
    return int(t * 1000)


def _parse_range(qs):
    """Parse a ?days=N or ?from=D&to=D query string into (start_ms, end_ms).

    (None, None) when unset (all-time). Raises ValueError with a short reason
    for bad input (callers map it to a 400). Semantics:
      - days=N: local [today-(N-1) .. today] inclusive
      - from/to: local [from .. to] inclusive, must be a paired, real, ordered
        YYYY-MM-DD pair
    """
    p = parse_qs(qs)
    days = p.get("days", [None])[0]
    frm = p.get("from", [None])[0]
    to = p.get("to", [None])[0]
    if frm is not None or to is not None:
        # explicit from/to win over days (issue #5 contract)
        if (frm is None) != (to is None):
            raise ValueError("from and to must be given together")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", frm) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", to):
            raise ValueError("from and to must be YYYY-MM-DD")
        try:
            d_f, d_t = date.fromisoformat(frm), date.fromisoformat(to)
        except ValueError:
            raise ValueError("invalid date")
        if d_f > d_t:
            raise ValueError("from is after to")
        try:
            start = _day_ms(frm)
            end = _day_ms((d_t + timedelta(days=1)).isoformat())
        except (OverflowError, ValueError):
            raise ValueError("range out of representable date range") from None
        return start, end
    if days is not None:
        if not re.fullmatch(r"\d+", days) or int(days) < 1:
            raise ValueError("days must be a positive integer")
        today = date.today()
        try:
            start = _day_ms((today - timedelta(days=int(days) - 1)).isoformat())
            end = _day_ms((today + timedelta(days=1)).isoformat())
        except (OverflowError, ValueError):
            raise ValueError("range out of representable date range") from None
        return start, end
    return None, None


def _insights(turns, sessions, data, tool_parts, windowed=False):
    out = []
    if not turns:
        # A6: scope the no-data copy to the active window — "in the database"
        # is a lie for a range that has no turns while the database does.
        return ["No assistant turns in this range." if windowed
                else "No assistant turns found in the database."]

    late = sum(
        1 for t in turns
        if t["created"] and time.localtime(t["created"] / 1000).tm_hour in (21, 22, 23, 0, 1)
    )
    out.append(f"Night-owl score {100.0 * late / len(turns):.0f}% — share of turns between 9pm and 2am.")

    de = data["n_subagents"]
    # Zero session rows (partially-missing snapshot, A2 semantics): derive the
    # denominator from the distinct session ids present on the turns so the
    # insight keeps a meaningful value instead of ZeroDivisionError'ing the
    # whole payload. The subagent count stays 0 — the parent pointers live on
    # the missing session rows.
    n_sessions = data["n_sessions"] or len({t["session"] for t in turns})
    out.append(f"Delegation rate {100.0 * de / n_sessions:.0f}% — {de} of {n_sessions} sessions are subagent spawns.")

    bloat = data["context"]["bloat_pct"]
    out.append(
        f"Context rot {bloat:.0f}% — turns running with 64k+ input tokens. "
        + ("That's a bloated context; tighter sessions or earlier compaction would help." if bloat > 25 else "Context usage looks manageable.")
    )

    c1, c2 = data["context"]["compactions_14d"], data["context"]["compactions_prev_14d"]
    if c1 or c2:
        # A12: a zero compactions in the previous window is not a trend —
        # "158 vs 0" is not "rising", it's pressure returning after a quiet
        # period. Only compare like with like when both windows have data.
        if c2 == 0:
            out.append(f"Compactions: {c1} in the last 14 days vs {c2} before — "
                       "compaction pressure returned after a quiet period.")
        else:
            word = "rising" if c1 > c2 else ("easing" if c1 < c2 else "flat")
            out.append(f"Compactions: {c1} in the last 14 days vs {c2} before — "
                       f"context pressure is {word}.")

    # A1-4: rank endpoints on DECODE tok/s (what the HUD plots) when the
    # endpoint has enough decode samples; fall back to the effective family
    # per endpoint so an endpoint with no streaming data can still be
    # ranked. Strict first-max-wins keeps the old max(..., key=) tie
    # behavior. The decode path is labeled "decode tok/s" so the two metric
    # families are never shown under one label.
    gen_by_endpoint = {g["endpoint"]: g for g in data.get("gen_tps_by_endpoint", [])}
    best_ep = None
    for m in data["models"]:
        if m["tps_samples"] < 5:
            continue
        g = gen_by_endpoint.get(m["label"])
        if g and g["tps_samples"] >= 5:
            cand = (g["tps_median"], g["tps_samples"], m["label"], "decode tok/s")
        else:
            cand = (m["tps_median"], m["tps_samples"], m["label"], "tok/s")
        if best_ep is None or cand[0] > best_ep[0]:
            best_ep = cand
    if best_ep:
        out.append(f"Fastest endpoint: {best_ep[2]} — {best_ep[0]:.0f} {best_ep[3]} median over {best_ep[1]} turns.")
    flaky = max(
        (m for m in data["models"] if m["turns"] >= 20),
        key=lambda m: m["error_rate"],
        default=None,
    )
    if flaky and flaky["error_rate"] > 0.05:
        out.append(f"Flakiest endpoint: {flaky['label']} — {100 * flaky['error_rate']:.0f}% of its turns errored.")

    errant = max(
        (t for t in data["tools"] if t["calls"] >= 10),
        key=lambda t: t["error_rate"],
        default=None,
    )
    if errant and errant["error_rate"] > 0.02:
        out.append(f"Most errant tool: {errant['tool']} — {100 * errant['error_rate']:.0f}% of its {errant['calls']} calls errored.")

    if data["api_errors"]:
        top_e, n_e = Counter(t["error"] for t in turns if t["error"]).most_common(1)[0]
        out.append(
            f"API errors: {data['api_errors']} failed turn{'s' if data['api_errors'] != 1 else ''} "
            f"— most common: {top_e} ({100 * n_e / data['api_errors']:.0f}% of errors)."
        )

    tot_wall = sum(t["wall_s"] for t in data["tools"])
    if tot_wall > 0:
        top_tool = max(data["tools"], key=lambda t: t["wall_s"])
        out.append(
            f"{top_tool['tool']} ate {100.0 * top_tool['wall_s'] / tot_wall:.0f}% of all tool wall-time ({top_tool['wall_s'] / 3600:.1f} h)."
        )

    if any(any(row) for row in data["hourly"]):
        best_w = max(range(7), key=lambda w: sum(data["hourly"][w]))
        best_h = max(range(24), key=lambda h: data["hourly"][best_w][h])
        dow = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][best_w]
        out.append(f"Peak hours: on {dow} around {best_h}:00 local time.")

    dur = [
        ((t["completed"] - t["created"]) / 1000.0, t)
        for t in turns
        # A3/E2: zero-output turns whose completion was batch-stamped at
        # session close (aborted shells, e.g. the 181.4 h zombie on the real
        # DB) must not set the longest-turn record — the span is an artifact
        # of the batch stamp, not generated work.
        if t["completed"] and t["created"] and t["completed"] > t["created"]
        and t["out"] > 0
    ]
    if dur:
        ln = max(dur, key=lambda x: x[0])
        s = sessions.get(ln[1]["session"], {})
        out.append(f"Longest turn: {ln[0] / 3600:.1f} h in {s.get('title', '(untitled)')[:70]}.")
    if data["top_sessions"]:
        hs = data["top_sessions"][0]
        out.append(f"Heaviest session: {hs['title'][:70]} — {_fmt_tokens(hs['tokens'])} tokens over {hs['turns']} turns.")

    q = sum(1 for tp in tool_parts if tp["tool"] == "question")
    if q:
        out.append(f"The agent asked {q} question(s) and waited for your answer.")
    return out


def _probe_sig(db_path):
    """Content staleness probe: per-table (count, max created, max updated).

    The mtime of a WAL database that opencode itself writes to churns on every
    commit (and on checkpoint noise), so an mtime gate rescans on every
    request. A content signature instead: both inserts and updates advance
    the timestamp maxima (opencode maintains time_updated), so the probe
    can tell real data changes from WAL churn. It is a few small scans —
    ~5% of a full scan's cost — and raises sqlite3.Error (missing/unreadable
    DB) exactly like a scan would.
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        sig = tuple(
            conn.execute(
                f"SELECT COUNT(*), MAX(time_created), MAX(time_updated) FROM {t}"
            ).fetchone()
            for t in ("session", "message", "part")
        )
        # v2 store: on a post-upgrade DB this is where every new write lands
        # while the v1 tables freeze — a v1-only signature would never flip,
        # so write-driven rescans would go dead (the TTL caps staleness, but
        # freshness would quietly degrade to it). Probe the triple only when
        # ALL THREE tables exist: partial stores (e.g. a bare session_message
        # shadow with no time columns) must not break the probe.
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )}
        if set(V2_TABLES) <= names:
            sig = sig + tuple(
                conn.execute(
                    f"SELECT COUNT(*), MAX(time_created), MAX(time_updated) FROM {t}"
                ).fetchone()
                for t in V2_TABLES
            )
        return sig
    finally:
        conn.close()


def get_cache(force=False):
    """Raw-scan cache: rescan when force'd, when the content signature
    changed, or when the TTL expires — but at most once per RESCAN_MIN_S
    (debounce: on a live DB the signature flips with every opencode commit,
    and a ~2.4 s full scan per request is the cost of that; a usage
    dashboard tolerates a 15 s freshness cap, and POST /api/refresh stays
    the explicit fresh-data escape hatch).
    """
    now = time.time()
    db = _cache["db_path"]
    if force:
        stale = True
    else:
        sig = _probe_sig(db)  # may raise sqlite3.Error -> 503 at the caller
        stale = (
            _cache["data"] is None
            or sig != _cache["key"]
            or (now - _cache["ts"]) > TTL_S
        )
        if stale and (now - _cache["ts"]) < RESCAN_MIN_S:
            stale = False  # debounce: bounded staleness beats a full scan
    if stale:
        with _ctx_lock:
            # re-check inside the lock (a concurrent caller may have refreshed)
            now = time.time()
            if force and now - _cache["ts"] < 1.0:
                return _cache["data"]  # throttle hammering refreshes
            if _cache["data"] is not None:
                should_scan = True
                if force:
                    pass
                else:
                    sig = _probe_sig(db)
                    fresh = sig == _cache["key"] and (now - _cache["ts"]) <= TTL_S
                    should_scan = (not fresh) and (now - _cache["ts"]) >= RESCAN_MIN_S
                if not should_scan:
                    return _cache["data"]
            _cache["data"] = scan(db)
            _cache["key"] = _probe_sig(db)
            _cache["ts"] = time.time()
            _agg.clear()  # new raw generation -> every cached aggregate is stale
    return _cache["data"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path, _, qs = self.path.partition("?")
        if path == "/api/health":
            try:
                d = get_cache()
            except sqlite3.Error as e:
                self._json({"ok": False, "error": f"database unavailable: {e}"}, 503)
                return
            self._json({
                "ok": d is not None,
                "cache_age_s": round(time.time() - _cache["ts"], 1),
                "scan_ms": (d or {}).get("scan_ms"),
                "rows": (d or {}).get("scan_rows"),
                "db": _cache["db_path"],
            })
        elif path == "/api/all":
            try:
                start, end = _parse_range(qs)
            except ValueError as e:
                self._json({"error": f"bad range: {e}"}, 400)
                return
            try:
                d = aggregate_cached(get_cache(), start, end)
            except sqlite3.Error as e:
                # 503 path returns before the payload is built, so no
                # raw_scan_ts to attach (also guards a still-None raw cache).
                self._json({"error": f"database unavailable: {e}"}, 503)
                return
            # raw_scan_ts = generation time of the raw scan this payload was
            # aggregated from (float, seconds). Attached here — at the HTTP
            # layer — on a FRESH shallow copy: the aggregate LRU stores the
            # payload by reference, so it must never carry this key. Lets the
            # live-mode client skip re-renders when nothing was rescanned.
            self._json({"raw_scan_ts": _cache["ts"], **d})
        elif path in STATIC_FILES:
            fpath = os.path.join(APP_DIR, "static", STATIC_FILES[path])
            try:
                with open(fpath, "rb") as f:
                    body = f.read()
            except OSError:
                self._json({"error": "not found"}, 404)
                return
            ct = "application/javascript" if path == "/chart.umd.min.js" else "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/refresh":
            try:
                d = get_cache(force=True)
            except sqlite3.Error as e:
                self._json({"error": f"database unavailable: {e}"}, 503)
                return
            self._json({"ok": d is not None, "scan_ms": (d or {}).get("scan_ms"), "rows": (d or {}).get("scan_rows")})
        else:
            self._json({"error": "not found"}, 404)


class DashboardServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that bypasses the stdlib's reverse-DNS lookup on bind.

    CPython's `HTTPServer.server_bind` calls `socket.getfqdn()` on the bind
    address before `serve_forever()` starts. On hosts whose reverse DNS is
    slow or broken (observed: a ~35s stall on macOS, issue #16), this makes the
    first startup appear hung with no log output and the port not yet
    listening. `server_name` is only consumed by the default request-log
    format, so it's safe to set directly from the bind address.
    """

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = self.server_address[0]
        self.server_port = self.server_address[1]


def main(argv=None):
    ap = argparse.ArgumentParser(description="OpenCode usage dashboard")
    ap.add_argument("--db", default=DEFAULT_DB, help="path to opencode.db")
    ap.add_argument("--demo", action="store_true",
                    help="serve a deterministic synthetic dataset "
                         "(no real data; for trying it out or screenshots)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8799)
    # Subcommand lane (dest="command"); with no subcommand the default
    # behavior is unchanged: start the server with the args above.
    sub = ap.add_subparsers(dest="command")
    agent_ap = sub.add_parser(
        "agent", help="manage the macOS LaunchAgent "
                      "(install | uninstall | status)")
    agent_sub = agent_ap.add_subparsers(dest="action", required=True)
    agent_sub.add_parser(
        "install", help="write and activate the LaunchAgent "
                        "(auto-start at login on 127.0.0.1:8799)")
    agent_sub.add_parser(
        "uninstall", help="deactivate and remove the LaunchAgent")
    agent_sub.add_parser("status", help="report install / running state")
    args = ap.parse_args(argv)
    if args.command == "agent":
        # The agent subcommand bakes its own address and DB into the plist;
        # a top-level server flag here would be silently ignored — refuse
        # instead.
        if (args.db != DEFAULT_DB or args.demo
                or args.host != "127.0.0.1" or args.port != 8799):
            ap.error("agent manages its own defaults (127.0.0.1:8799); "
                     "drop the top-level flags")
        from opencode_deck import agent as _agent
        sys.exit(_agent.run(args.action))
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        print("opencode-deck: WARNING — binding to a NON-LOOPBACK interface "
              f"({args.host}) with no authentication: anyone on your network "
              "can read your agent usage data. Use 127.0.0.1 unless you know "
              "why.", file=sys.stderr)
    if args.demo:
        from opencode_deck.demo import build_demo_db
        db = os.path.expanduser("~/.cache/opencode-deck/demo.db")
        os.makedirs(os.path.dirname(db), exist_ok=True)
        if not os.path.exists(db):
            build_demo_db(db)
        print(f"opencode-deck: demo mode — synthetic data at {db}",
              file=sys.stderr, flush=True)
    elif not os.path.exists(args.db):
        # Exit 0: a missing DB is a config state that respawning cannot fix;
        # a non-zero exit would make a launchd job crash-loop on it
        # (KeepAlive restarts on non-clean exit).
        print(f"DB not found: {args.db}", file=sys.stderr, flush=True)
        sys.exit(0)
    else:
        db = args.db
    _cache["db_path"] = os.path.abspath(db)
    get_cache(force=True)  # warm at startup
    try:
        srv = DashboardServer((args.host, args.port), Handler)
    except OSError as e:
        # Exit 0 for the same reason as above: an unbindable port (e.g.
        # already in use) is not a crash — launchd must not respawn into it.
        print(f"opencode-deck: cannot bind {args.host}:{args.port}: {e}",
              file=sys.stderr, flush=True)
        sys.exit(0)
    # flush=True: the banner goes to a log file under launchd/journal and
    # stdout is block-buffered there — without this, a slow startup looks
    # like no output until the buffer fills (issue #16).
    print(f"opencode-deck: http://{args.host}:{args.port} (db={_cache['db_path']})",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
