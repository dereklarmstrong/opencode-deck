# Changelog

User-facing changes per release. Each release is tagged on the maintainer's
Forgejo instance (git.orcafam.com); this repo only ever receives tagged-tree
snapshots.

## v0.9.0 — 2027-01-01

- **OpenCode v2 storage support:** OpenCode v2 writes session history to a
  new store (`session_v2` / `session_message` / `session_part`) inside the
  same `opencode.db`, while the legacy `session` / `message` / `part` tables
  keep their pre-upgrade rows and then freeze — a dashboard reading only the
  legacy tables silently serves pre-upgrade data. The scan now detects the v2
  store and merges both in a single read transaction: legacy rows win every
  overlapping id (the v2 store's copies of pre-upgrade sessions are a strict
  subset), while v2-only sessions, turns, tool parts, and compaction markers
  are included — including parts kept inline in message rows that were never
  materialized into the part table. v2 message and part shapes are parsed
  (model as a dict, restructured error objects, per-part timings), renamed
  tools are aliased back (`shell` → `bash`, `subagent` → `task`) so tool
  stats stay continuous across the upgrade, and compaction markers
  de-duplicate across stores despite the migration's few-millisecond
  re-stamps. The schema-drift canary gains a `v2_store_unread` sentinel
  (newer store alive but matching no assistant rows — a type-column drift or
  the storage moving on again) with a fresh-install guard, and the rescan
  signature watches the v2 tables so write-driven freshness survives the
  migration.
- **Metrics accuracy (round r1):** tool wall-time and the longest-turn
  insight no longer include zombie turns (batch-stamped completion, zero
  output) — on the live DB the longest turn went 181 h → 67.5 h and
  ~81 h of phantom tool wall disappeared; `task` (subagent spawn) parts are
  reported in a new `subagent_time` view instead of `tools[]`; turn counts
  exclude zero-output interrupted turns; the "fastest endpoint" insight
  ranks on decode tok/s (per-endpoint effective fallback); the TTFT average
  ignores >1 h queue waits (raw values stay visible, marked ⚠); the tokens
  KPI shows an in/out/reasoning/cache breakdown instead of implying a sum;
  the DB scan runs as a single read transaction with a schema-drift canary
  (`data_canary`).
- **New views (round r1):** a 7-day time-budget card (wall-time split:
  model streaming / in-process tools / subagents / other, zero-filled
  calendar days); per-session compaction counts (`top_compactions` — which
  sessions are hitting the context wall); turn-level per-agent/per-model
  attribution (`attribution` — tokens and turns from message rows, fixing
  agents that read 0 in the session-row tables); the full in-flight list
  (every active concurrent turn, with an "as of" staleness cue).
- **Presentation (round r1):** one-line header (≤80 px at 700 px), 4×2 KPI
  grid, human-formatted p50/p95 latencies (raw seconds in tooltips),
  log-scale p95 chart (a single outlier no longer flattens the other bars),
  "context health" / "sessions & projects" section split, copy pass.
- **Performance HUD: per-turn decode tps + wait time (issue #21):** the HUD
  now reports per-turn DECODE throughput — (output + reasoning tokens) ÷
  streaming time of the text/reasoning parts, excluding queue wait and
  prefill (tool time between text blocks stays in the span) — alongside
  "wait" = time-to-first-token (queue + prefill),
  instead of the old wall-clock tok/s that buried long queue waits. Additive
  `/api/all` fields (no existing field changed): per-entry `gen_tps`,
  `gen_dur`, `ttft` in `recent_tps`; top-level `recent_gen_tps_avg10`,
  `median_gen_tps`, `recent_ttft_avg10`, `recent_in_flight` (in-progress turns
  active within the last 10 min — stale/interrupted turns excluded;
  `recent_in_progress` is likewise gated, so a days-old interrupted turn no
  longer shows as "in progress"); and `phase` (queued vs generating) +
  `phase_anchor_ms` (the HUD computes a live elapsed from it on every render)
  + `phase_elapsed_s` on `recent_in_progress`. The chart plots decode tps
  (fallback to the old tps for entries without part timing) against the decode
  median; the HUD's avg/median/delta chips move to the decode values, a new
  "wait (10)" chip shows the mean TTFT, and the in-progress line shows the
  phase elapsed plus the in-flight count.
- **Command-level error rate (per tool):** opencode marks a shell `completed`
   even when the command exits non-zero, so the tool table's opencode-level
   `err%` (state.status "error") undercounts real command failures. Each
   `tools[]` entry now also reports `cmd_errors` (completed/finished commands
   whose `state.metadata.exit` was non-zero) and `cmd_error_rate`
   (`cmd_errors / calls`, 2 decimals; `null` when the tool never emits an exit
   code, so non-shell tools show "—"). The two error metrics are independent —
   a part is either state.status "error" or completed/finished, never both.
   Additive `/api/all` fields (no existing field changed); two new compact
   columns in the tool table.
- Test suite grown to 184 (22 new `tests/test_v2_storage.py`: store
  detection, v1-wins merge, v2 message/tool-part shapes, inline-part
  fallback, compaction dedupe window incl. NULL/malformed rows, windowed
  queries over a merged store, and both canary modes).

## v0.8.0 — 2026-09-21

- **macOS auto-start:** new `opencode-deck agent install|uninstall|status`
  subcommand. `install` pre-flights port 8799 (refuses while something else
  serves it), writes
  `~/Library/LaunchAgents/com.derek.armstrong.opencode-deck.plist`
  atomically (tmp file → `plutil -lint` → rename) and cuts the two log files,
  then `launchctl bootstrap gui/<uid>` + `enable`s the label. The plist runs
  `opencode-deck --host 127.0.0.1 --port 8799` at login (`RunAtLoad`,
  `KeepAlive` on non-clean exit only, 30 s `ThrottleInterval`) against the
  default DB — no `--db` — with stdout/stderr under
  `~/Library/Logs/opencode-deck*.log` (not auto-rotated; `agent install`
  truncates them if present). To avoid crash-loops on config errors, the server's
  DB-not-found and bind-failure paths now print the error and exit 0;
  `resolve_script()` refuses non-executable argv[0] (falls back to
  `shutil.which`) since a plist pointing at a non-executable would be dead.
  `status` reports not-installed / installed-but-not-running / running (pid,
  or "pid unknown" when a manual server holds the port) via `launchctl print`
  plus a port probe; `uninstall` boots the job out
  (idempotent) and removes the plist. `agent` + top-level server flags
  (`--port` / `--db` / `--demo` / `--host`) → parser error. Non-Darwin:
  refuses with a pointer to the systemd unit.
- Test suite grown to 113 (34 `tests/test_agent.py`: plist rendering
  incl. hostile paths, keep-alive/throttle policy, plist path, script
  resolution, platform guard, launchctl state parsing, install/uninstall/
  status flows with mocked subprocess, CLI wiring).
- **README tour:** new "A look at the dashboard" section with demo-mode
  screenshots of every section (`screenshots/`). The sdist now ships those
  images; internal-only files (`docs/`, `AGENTS.md`, CI config) are excluded
  from the sdist and the public GitHub snapshot, enforced fail-closed by
  `publish.sh` hygiene checks + `MANIFEST.in`.

## v0.7.1 — 2026-09-16

Pre-publication audit round (security + packaging + docs):

- **Leak fixes for publication:** fixture paths in `tests/` no longer
  reference a personal home directory (now `/tmp/deck-fixture/...`); the sdist
  no longer ships `tests/` or the build directory (`MANIFEST.in`); the
  shipped `systemd/opencode-dashboard.service` is generic
  (`User=` / `WorkingDirectory=` placeholders) instead of one maintainer's
  machine; the privacy gate in `tests/test_demo.py` checks generic patterns
  only (no personal literals in the public repo); demo project dirs use a
  neutral name (demo corpus regenerated, same determinism guarantees).
- **Trust boundary documented:** README gained a Security section (no auth,
  loopback-only by default, what the pages expose). The server now warns on
  stderr whenever bound to a non-loopback `--host` (any value other than
  `127.0.0.1` / `::1` / `localhost`).
- **Hardening:** `esc()` in the frontend now also escapes single quotes
  (defensive; no exploitable path was found); the `days=` API error no longer
  echoes the raw request value.
- **Packaging:** PEP 639 `license = "MIT"` (build requires `setuptools>=77`,
  redundant License classifier dropped).
- **systemd unit:** `WantedBy=multi-user.target` (matches the documented
  system-unit install).
- **UI:** the status line shows `scanning…` during manual loads (initial
  load, range change, rescan) so slow uncached scans are visible; live-mode
  retries restore the last good status line instead of leaving a stale one.
- **Docs:** README demo wording fixed (determinism is per seed *and* day);
  the v0.5.1 range-overflow entry now matches actual behavior (representable
  large windows serve; unrepresentable ones 400).
- Artifacts rebuilt at 0.7.1 and re-scanned: wheel and sdist contain no
  personal paths, private hostnames, internal IPs, keys, or tokens.

## v0.7.0 — 2026-09-15

- **Demo mode** (`--demo`): `opencode-deck --demo` serves a deterministic
  synthetic ~90-day dataset (`opencode_deck/demo.py`) — ~150 sessions, ~32k
  turns, ~47k tool parts, 4 models across anthropic/openai/google/ollama, 7
  tools, ~20% subagent children, context compactions, realistic API-error
  turns (429/502/503/504), a night-owl hourly curve, and in-progress work on
  the current day. Every identifier is fictional (no real projects, hosts,
  people, or sessions), so it is safe for trying the dashboard without an
  opencode install or for privacy-free screenshots. Built once into
  `~/.cache/opencode-deck/demo.db`; same seed (default 42) → identical data.
- Test suite is now green at any time of day: fixtures pin "today" activity
  to a recent-past instant (now − 5 min) instead of a fixed 08:00 wall time,
  which previously made the windowed range/debounce tests fail whenever the
  suite ran before 08:00 local (new turns must never be in the future for a
  `?days=N` window that is clamped to `now`).
- Test suite grown to 76 (11 new `tests/test_demo.py`: schema, size, seed
  determinism, seed divergence, no-private-strings, full aggregate coverage,
  realistic error classes, night-owl curve, windowing, CLI smoke).

## v0.6.0 — 2026-09-14

- **Live mode** (issue #13): optional auto-refresh. A `live` toggle in the
  header (default off, persisted) polls `/api/all` every 30 s. The server now
  stamps each response with `raw_scan_ts`, the generation time of the raw
  scan it was aggregated from; a poll with an unchanged stamp skips the
  re-render entirely, so idle polling costs nothing but a sub-second round
  trip. Poll failures keep the last data, flag a connection error, and
  auto-recover. Indicators respect `prefers-reduced-motion`.
- Test suite grown to 65.

## v0.5.2 — 2026-09-14

**Performance (cycle 2).**

- Per-range aggregate LRU: `/api/all` results are memoized per
  `(start_ms, end_ms)` (bounded, 64 entries) for the current raw generation —
  repeating a range is now near-free instead of re-aggregating the full raw
  scan every request.
- Content-signature staleness gate replaced the mtime gate. The DB this
  dashboard watches is the one opencode itself writes to while it runs, and a
  WAL database's mtime churns on every commit — so the old gate forced a full
  ~2.5 s rescan on *every* request. Staleness is now detected with a few
  small per-table probes (`COUNT(*)`, `MAX(time_created)`,
  `MAX(time_updated)`, ~5% of a scan's cost), and rescans are floored at one
  per 15 s (`RESCAN_MIN_S`); the 120 s TTL stays as the upper bound.
  `POST /api/refresh` remains the fresh-data escape hatch.
- Measured on the live ~34k-turn DB: repeated same-range request ~2.9 s →
  ~0.12 s; distinct ranges 0.1–0.7 s; real data changes still land within the
  debounce floor.
- Test suite grown to 60.

## v0.5.1 — 2026-09-14

**Defect cycle (issues #6–#12).**

- #6: `/api/all` robustness — unrepresentable date ranges (e.g.
  `days=99999999`, before year 1) → 400 `bad range` instead of 500; a large
  but representable window (e.g. `days=365200`) still serves normally;
  missing/unreadable DB → 503 `database unavailable` JSON (not 500) on all
  endpoints incl. health.
- #7: Calendar windows match the selected range (n days = trailing n days
  incl. today).
- #8: p50/p95 use nearest-rank; `recent_tps_avg10` is over the last 10
  completed turns in completion order, unrounded.
- #9: Insights — full weekday names in "peak hours", `128k+` context bin,
  "flakiest" needs ≥20 samples, new "API errors: N failed turns — most
  common: X (P%)" insight.
- #10: No page overflow at 1440/1280/375 — in-card `.tscroll`, `min-width:0`,
  label ellipsis + title tooltips, `#range` flex-wrap.
- #11: Header meta and KPIs are scoped to the selected window ("lifetime" vs
  "in window" qualifiers); no whole-DB headlines.
- #12: Phantom model rows dropped; `provider:model` shorthand resolved
  per-message (model id no longer swallows the provider).
- Test suite grown to 54.

## v0.5.0 — 2026-09-13

- **Theme support** (issue #2): six palettes (dark, light, nord, dracula,
  everforest, everforest light), WCAG 4.5:1/3:1 contrast-gated, persisted in
  localStorage, defaults to system preference.
- **Date-range knob** (issue #5): all time / 7d / 30d / 90d / custom; the
  server now serves windowed payloads (`days=N` or `from=…&to=…`, inclusive
  local dates, from/to beat days, malformed → 400); URL-deep-linkable.
- `scan()` refactored to raw + `aggregate(raw, start_ms, end_ms)`; golden
  replay suite (`tests/golden_alltime.json`) pins the all-time payload to the
  pre-refactor implementation.
- Favicon 404 suppressed; range URL clears on "all".

## v0.4.0 — 2026-09-13

- **Performance HUD** (top of page): last completed turn's tok/s, last-30
  turn trend vs median, avg-last-10 delta, and in-progress turn heads-up.

## v0.3.0 — 2026-09-11

- **Sortable table headers** (issue #1): endpoint / tools / sessions tables.
- CONTRIBUTING: issue label set + triage convention.

## v0.2.1 — 2026-09-11

- QA: reusable gate mode in `publish.sh`, CI workflow, local pre-push hook —
  unit tests + secret scan now run on every push even when no runner is
  online.
- CI suite hardening (manual dispatch, runner label match, gate on HEAD).

## v0.2.0 — 2026-08-22

- Shipping pipeline: `publish.sh` (secret-scan gate + GitHub snapshot
  mirror), `ssh.github.com:443` fallback for flaky :22 egress; inbound PR
  lane docs.

## v0.1.0 — 2026-08-21

- First release: read-only single-page dashboard over `opencode.db` — KPIs,
  auto-generated insights, activity (daily flow, hour×weekday + calendar
  heatmaps), agent/model/tool breakdowns with p50/p95 latency,
  context-health, top sessions, error breakdowns. Stdlib Python server,
  vanilla JS + vendored Chart.js, fixture-based test suite.
