# OpenCode Dashboard

| Field | Value |
|-------|-------|
| Created | 2026-08-21 |

Read-only analytics dashboard for my OpenCode usage. Point it at
`~/.local/share/opencode/opencode.db` and get a single-page web app with
usage, activity patterns, agent/model/tool breakdowns, latency, context-health,
and auto-generated insights.

## Run

```bash
./run.sh                 # http://localhost:8799
# or:
python3 -m opencode_deck.server --port 8799 --db ~/.local/share/opencode/opencode.db
# demo data — no real opencode DB required:
python3 -m opencode_deck.server --demo
```

No dependencies: Python 3 stdlib only (sqlite3, http.server, json).
Chart.js is vendored in `static/`, no build step, no internet needed.

`--demo` builds a synthetic ~90-day dataset (~150 sessions, ~32k turns,
4 models, subagents, compactions, error turns, night-owl curve) into
`~/.cache/opencode-deck/demo.db`. The corpus is fully deterministic for a
given seed and day: same seed (default 42) + same day → identical content and
totals (timestamps are anchored to the current date, so a rebuild on a later
day shifts the dates but not the data). Every identifier is fictional — no
real projects, hosts, or sessions — so it's safe for trying the dashboard out
or for privacy-free screenshots.

## Install (optional)

If you want `opencode-deck` on your PATH in an isolated env:

```bash
pipx install .          # -> ~/.local/bin/opencode-deck
# or: uv tool install .
```

Then:

```bash
opencode-deck                    # http://127.0.0.1:8799
opencode-deck --port 9000 --db /path/to/opencode.db
opencode-deck --demo             # synthetic data, no real DB
```

Or straight from the repo:

```bash
pipx install "opencode-deck @ git+https://github.com/dereklarmstrong/opencode-deck.git"
```

## Auto-start (macOS launchd)

macOS: start the dashboard at login and keep it running.

```bash
opencode-deck agent install     # write + activate the LaunchAgent
opencode-deck agent status      # not installed / installed but not running / running (pid N)
opencode-deck agent uninstall   # deactivate + remove the plist
```

`agent install` refuses to run while something is already serving on 8799
(installing a job that crash-loops against a running instance would be
pointless). Otherwise it writes
`~/Library/LaunchAgents/com.derek.armstrong.opencode-deck.plist` — atomically:
tmp file, `plutil -lint`, rename — then bootstraps it into the user's `gui`
domain via `launchctl`. The plist runs `opencode-deck --host 127.0.0.1
--port 8799` (`RunAtLoad`, `KeepAlive` on non-clean exit only, 30 s
`ThrottleInterval`) against the default
`~/.local/share/opencode/opencode.db` — no `--db` in the plist, so the agent
always tracks the live DB. The plist stores the *absolute path of the
installed script*: if you reinstall opencode-deck into a different venv or
path, run `agent uninstall && agent install` again. Logs land in
`~/Library/Logs/opencode-deck.log` / `opencode-deck-error.log`; they are not
auto-rotated — `agent install` truncates them. Config errors (DB missing,
port busy) print a message and exit 0 so the daemon never crash-loops — which
means `set -eu` scripts won't fail on misconfiguration; check `agent status`
or the logs instead. On non-macOS hosts the
subcommand prints `macOS only — see
systemd/opencode-dashboard.service for Linux` and exits non-zero (see Ops
below).

## What it shows

- Performance HUD (top of the page): last completed turn's DECODE tok/s
  (streamed tokens ÷ streaming time — queue wait and prefill excluded) plus
  "wait" = time-to-first-token (queue + prefill), last-30-turn trend vs median,
  avg-last-10 delta, and in-progress turn heads-up (queued vs generating,
  in-flight count)
- Date-range knob (top bar): all time / 7d / 30d / 90d / custom — windows every
  metric; deep-linkable via `?days=N` or `?from=…&to=…`
- Live mode (top bar): optional 30 s auto-refresh, persisted; re-renders only
  when the DB was actually rescanned (`raw_scan_ts` unchanged → skip)
- Six themes (dark, light, nord, dracula, everforest, everforest light) —
  WCAG 4.5:1 / 3:1 contrast-tested, persisted, defaults to system preference
- KPIs: sessions, turns, subagent calls, total tokens, streaks, API errors
- Auto-generated insights (night-owl score, fastest/flakiest model, context rot, compaction trend, ...)
- Daily token flow, sessions/turns over time
- Hour × weekday heatmap + calendar heatmap
- Agent usage, model usage with estimated tok/s throughput + error rates
- Tool usage with error rates and p50/p95 latency
- Context-health histogram, compactions per week
- Top token-burning sessions

## A look at the dashboard

Screenshots below are from `--demo` mode — synthetic data, no real sessions
behind them.

![Performance HUD](screenshots/01-hud.png)

The **performance HUD** is the point of the tool: the last completed turn's
tok/s, the last-30-turn trend versus your median, and a heads-up on the turn
currently running. The tok/s is the per-turn DECODE rate — tokens streamed ÷
streaming time, excluding queue wait and prefill — and "wait" is the
time-to-first-token (queue + prefill), so both sit below the vLLM engine's
aggregate tok/s whenever requests queue. Below it, **insights** flags what's
off — the flakiest endpoint, context rot building, compaction pressure, the
sessions that ate your budget.

![Activity](screenshots/02-activity.png)

**Activity** is the shape of how you work: tokens per day, sessions and turns
over time, hour × weekday heat, calendar.

![Agents and models](screenshots/03-agents-models.png)

**Agents & models**: where your sessions went, per-endpoint throughput (tok/s
median), the model split by tokens — and the raw numbers behind it in a table.

![Tools](screenshots/04-tools.png)

**Tools**: which ones you actually use, what they cost, and how slow they get
(p95 latency).

![Context health and errors](screenshots/05-context-health.png)

**Context health & errors**: input tokens per turn (how big your contexts are
getting), when compactions kick in, error rates, the per-project breakdown,
and the top token-burning sessions.

Six themes, switchable from the top bar and persisted:

![Nord theme](screenshots/06-theme-nord.png)

## API

- `GET /api/all` — full aggregate payload (one round trip), including
  `raw_scan_ts`, the generation time (float seconds) of the raw scan the
  payload was aggregated from. Optional range:
  `days=N` (last N days incl. today) or `from=YYYY-MM-DD&to=YYYY-MM-DD`
  (inclusive, server-local dates); explicit from/to win over days; no params =
  all-time; malformed ranges → 400 `{"error": "bad range: …"}`
- `POST /api/refresh` — force re-scan of the DB
- `GET /api/health` — cache age, scan duration, row counts

The DB is opened read-only (`mode=ro`); the dashboard never writes to it.
Aggregates are computed on each scan and served from memory.

**Caching.** The DB this dashboard watches is the one OpenCode itself writes
to while sessions run, and a WAL database's mtime churns on every commit — so
an mtime gate would force a full ~2.5 s rescan on every request. Instead the
cache is gated on a content signature: per-table `COUNT(*)`,
`MAX(time_created)`, `MAX(time_updated)` probes (~5% of a scan's cost) detect
real data changes, rescans are floored at one per 15 s (`RESCAN_MIN_S`), and
per-range aggregates are LRU-cached for the current raw generation, so
repeating a range is near-free. `POST /api/refresh` stays as the fresh-data
escape hatch.

## Security

Local, single-user tool: no authentication, no TLS, no cookies.

- Binds to `127.0.0.1` by default (`run.sh` and the systemd unit hardcode it).
  The DB is opened read-only (`mode=ro`) and is never written to.
- Treat the port as sensitive: the pages expose what is in your opencode DB —
  session titles, project directory paths, agent/model/provider names, tool
  names, latency/error details, and auto-generated insights.
- There is no token/cookie mechanism. If you deliberately bind to a network
  interface (`--host 0.0.0.0`), the server prints a warning, but do not do this
  on an untrusted network — everything above is served to any peer with no auth.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests run against a synthetic fixture DB in a temp dir — never the real one.

## Ops (optional)

`systemd/opencode-dashboard.service` is a unit file you *can* install if this
survives the fun phase:

```bash
sudo cp systemd/opencode-dashboard.service /etc/systemd/system/
sudo systemctl enable --now opencode-dashboard
```

Edit `User=` and `WorkingDirectory=` in the unit first — they ship as
placeholders (`<your-user>`, `<path-to-your-opencode-dashboard-checkout>`).
The unit binds to `127.0.0.1`.

## Publishing (maintainers)

Development happens on the maintainer's Forgejo instance (git.orcafam.com);
this GitHub repo is the public release home — it only ever receives a
single-commit snapshot of the exact tagged tree. To ship a release:

```bash
git tag v0.1.0
./publish.sh v0.1.0    # gate: secret-scan the tagged tree, then mirror it to GitHub main
```

`publish.sh` refuses to run if the tagged tree contains private keys, provider
tokens, or forbidden files (`.env`, `*.pem`, `*.key`). The gate also runs
standalone against any ref (`./publish.sh --gate HEAD`) — that's the entry
point CI and the local pre-push hook invoke.

**Checks (on the private Forgejo primary).** `git config core.hooksPath
.githooks` enables a local pre-push gate there: every `git push` runs the
unit tests + the scanner against HEAD first, so nothing bad reaches `main`
even on days when no runner is online. A `CI` workflow (`.gitea/workflows/
ci.yml`) does the same on a runner — unit tests, wheel build +
install-into-clean-venv smoke, gate — on pushes, PRs, and publish tags.
These files live on the primary and are not part of this snapshot.

Inbound: issues and PRs are welcome here (see `CONTRIBUTING.md`). PRs are
pulled down, reviewed with the test suite, and shipped as tags — PRs are
never merged directly into `main`.
