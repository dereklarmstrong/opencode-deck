"""macOS LaunchAgent management — `opencode-deck agent install|uninstall|status`.

Stdlib only. Installs a user LaunchAgent
(``~/Library/LaunchAgents/com.derek.armstrong.opencode-deck.plist``) that
starts the dashboard at login and keeps it alive on 127.0.0.1:8799. The plist
runs the opencode-deck executable with ``--host 127.0.0.1 --port 8799`` and
*no* ``--db``: the server default
(``~/.local/share/opencode/opencode.db``) applies, so the agent always tracks
the live DB.

KeepAlive is a dict (restart only on non-clean exit) with a 30 s
ThrottleInterval, so a config error (missing DB, busy port) does not make the
job crash-loop against an already-running instance; the server's config-error
paths exit 0 to go along with that. ``install()`` pre-flights port 8799 and
refuses while something else serves it.

On non-Darwin hosts every action prints a pointer to
``systemd/opencode-dashboard.service`` and exits non-zero. The platform check
is centralized in :func:`is_darwin` so tests can mock it; the tests never
drive the real launchctl or plutil (subprocess is mocked).
"""

import os
import platform
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from xml.sax.saxutils import escape

LABEL = "com.derek.armstrong.opencode-deck"
HOST = "127.0.0.1"
PORT = 8799
_THROTTLE_S = 30
_NON_DARWIN_MSG = "macOS only — see systemd/opencode-dashboard.service for Linux"
_PORT_REFUSED_MSG = (
    f"opencode-deck agent: dashboard already running on {PORT} — stop it first "
    "(deck-down / launchctl), then re-run agent install")

# `launchctl print` outputs indented `key = value` lines, e.g.
#     state = running
#     pid = 4242
_PID_RE = re.compile(r"^\s*pid\s*=\s*(\d+)\s*$", re.MULTILINE)
_STATE_RE = re.compile(r"^\s*state\s*=\s*(\w+)\s*$", re.MULTILINE)


def is_darwin():
    """Platform gate for the agent subcommand (mocked in tests)."""
    return platform.system() == "Darwin"


def plist_path():
    """Path of the user LaunchAgent plist."""
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def build_plist(script_path):
    """Render the LaunchAgent plist XML for the given executable path."""
    script = os.path.abspath(script_path)
    logs = Path.home() / "Library" / "Logs"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
\t<key>Label</key>
\t<string>{LABEL}</string>
\t<key>ProgramArguments</key>
\t<array>
\t\t<string>{escape(script)}</string>
\t\t<string>--host</string>
\t\t<string>{HOST}</string>
\t\t<string>--port</string>
\t\t<string>{PORT}</string>
\t</array>
\t<key>WorkingDirectory</key>
\t<string>{escape(os.path.dirname(script))}</string>
\t<key>RunAtLoad</key>
\t<true/>
\t<key>KeepAlive</key>
\t<dict>
\t\t<key>SuccessfulExit</key>
\t\t<false/>
\t</dict>
\t<key>ThrottleInterval</key>
\t<integer>{_THROTTLE_S}</integer>
\t<key>StandardOutPath</key>
\t<string>{escape(str(logs / "opencode-deck.log"))}</string>
\t<key>StandardErrorPath</key>
\t<string>{escape(str(logs / "opencode-deck-error.log"))}</string>
</dict>
</plist>
"""


def resolve_script():
    """Absolute path of an executable opencode-deck to point the plist at.

    Accepts ``sys.argv[0]`` only if it is a file *and* executable — pipx/uv
    shims and console-script entries are, but the module file (what argv[0]
    is under ``python -m opencode_deck.server``) is not, and a plist pointing
    at a non-executable would be dead. Falls back to
    ``shutil.which('opencode-deck')``; if neither is executable, give up.
    """
    argv0 = os.path.abspath(sys.argv[0])
    if os.path.isfile(argv0) and os.access(argv0, os.X_OK):
        return Path(argv0)
    which = shutil.which("opencode-deck")
    if which is not None:
        return Path(which)
    raise SystemExit(
        f"opencode-deck agent: no executable opencode-deck found "
        f"(argv[0] {argv0} is not an executable, and `opencode-deck` is not "
        "on PATH). Reinstall (e.g. `pip install opencode-deck`) or run "
        "`opencode-deck agent install` via the console script — a plist "
        "pointing at a non-executable would be dead.")


def _run(cmd):
    """Run cmd without a shell; return the CompletedProcess (never raise)."""
    return subprocess.run(cmd, capture_output=True, text=True)


def launchctl_bootstrap(plist=None, uid=None):
    """`launchctl bootstrap gui/<uid> <plist>`."""
    plist = plist or plist_path()
    uid = os.getuid() if uid is None else uid
    return _run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)])


def launchctl_bootout(label=LABEL, uid=None):
    """`launchctl bootout gui/<uid>/<label>`."""
    uid = os.getuid() if uid is None else uid
    return _run(["launchctl", "bootout", f"gui/{uid}/{label}"])


def launchctl_enable(label=LABEL, uid=None):
    """`launchctl enable gui/<uid>/<label>` (best effort)."""
    uid = os.getuid() if uid is None else uid
    return _run(["launchctl", "enable", f"gui/{uid}/{label}"])


def launchctl_print(label=LABEL, uid=None):
    """`launchctl print gui/<uid>/<label>`."""
    uid = os.getuid() if uid is None else uid
    return _run(["launchctl", "print", f"gui/{uid}/{label}"])


def launchctl_state(label=LABEL, uid=None):
    """(pid, state) parsed from `launchctl print`, else (None, None)."""
    r = launchctl_print(label=label, uid=uid)
    if r.returncode != 0:
        return None, None
    pid_m = _PID_RE.search(r.stdout)
    state_m = _STATE_RE.search(r.stdout)
    return (int(pid_m.group(1)) if pid_m else None,
            state_m.group(1) if state_m else None)


def port_open(host=HOST, port=PORT, timeout=2.0):
    """True if something accepts a TCP connect on host:port."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _already_bootstrapped(err):
    e = err.lower()
    return ("already bootstrapped" in e) or ("bootstrap failed: 5" in e)


def install():
    """Write the plist (atomic: tmp + plutil + rename), bootstrap + enable."""
    if port_open():
        print(_PORT_REFUSED_MSG, file=sys.stderr)
        return 1
    script = resolve_script()
    plist = plist_path()
    plist.parent.mkdir(parents=True, exist_ok=True)
    logs = Path.home() / "Library" / "Logs"
    logs.mkdir(parents=True, exist_ok=True)
    # No log rotation under ~/Library/Logs — truncate on each install so the
    # files do not grow unbounded.
    for log in (logs / "opencode-deck.log", logs / "opencode-deck-error.log"):
        try:
            if log.exists():
                open(log, "w").close()
        except OSError:
            pass
    tmp = plist.parent / (plist.name + ".tmp")
    tmp.write_text(build_plist(script), encoding="utf-8")
    lint = _run(["plutil", "-lint", str(tmp)])
    if lint.returncode != 0:
        tmp.unlink(missing_ok=True)
        print(f"opencode-deck agent: plutil -lint failed: "
              f"{(lint.stderr or lint.stdout).strip()}", file=sys.stderr)
        return 1
    os.replace(tmp, plist)  # atomic swap — the live path never holds partial XML

    boot = launchctl_bootstrap(plist=plist)
    if boot.returncode != 0:
        err = f"{boot.stderr} {boot.stdout}".strip()
        if _already_bootstrapped(err):
            print("opencode-deck agent: WARNING — label already bootstrapped; "
                  "the running job keeps its old plist. Reinstall with "
                  "`agent uninstall && agent install`.",
                  file=sys.stderr)
        else:
            print(f"opencode-deck agent: launchctl bootstrap failed: {err}",
                  file=sys.stderr)
            return 1

    launchctl_enable()  # best effort — a job that fails here still runs

    print(f"opencode-deck agent: installed — {LABEL} is loaded; dashboard at "
          f"http://{HOST}:{PORT}\n"
          f"  plist: {plist}\n"
          f"  logs:  ~/Library/Logs/opencode-deck.log, "
          f"~/Library/Logs/opencode-deck-error.log")
    return 0


def uninstall():
    """Boot the job out (idempotent) and remove the plist."""
    booted = launchctl_bootout()
    plist = plist_path()
    if plist.exists():
        plist.unlink()
        note = "removed" if booted.returncode == 0 else "removed (job was not loaded)"
        print(f"opencode-deck agent: uninstalled — {plist} {note}")
    elif booted.returncode == 0:
        print(f"opencode-deck agent: uninstalled — job booted out ({plist} already absent)")
    else:
        print("opencode-deck agent: nothing to uninstall (not loaded, no plist)")
    return 0


def status():
    """Report install/running state; exit code 0 only while running."""
    if not plist_path().exists():
        print("opencode-deck agent: not installed (no plist)")
        return 1
    pid, state = launchctl_state()
    if pid and state == "running":
        print(f"opencode-deck agent: running (pid {pid}) -> http://{HOST}:{PORT}")
        return 0
    if port_open():
        # Serving even though launchctl does not report a live pid (e.g. a
        # manual `opencode-deck` from the terminal): say so honestly.
        print(f"opencode-deck agent: running ({'pid ' + str(pid) if pid else 'pid unknown'})"
              f" -> http://{HOST}:{PORT}")
        return 0
    print("opencode-deck agent: installed but not running")
    print(f"restart: launchctl kickstart -k gui/$(id -u)/{LABEL}"
          " (or: opencode-deck agent uninstall && opencode-deck agent install)")
    return 1


def run(action):
    """CLI dispatch for `opencode-deck agent <action>`; returns the exit code."""
    if not is_darwin():
        print(_NON_DARWIN_MSG)
        return 1
    if action == "install":
        return install()
    if action == "uninstall":
        return uninstall()
    if action == "status":
        return status()
    print(f"opencode-deck agent: unknown action {action!r} "
          "(expected install, uninstall, or status)", file=sys.stderr)
    return 2
