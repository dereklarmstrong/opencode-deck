"""Tests for the macOS LaunchAgent subcommand (opencode_deck/agent.py).

Guards: build_plist renders a valid plist with the label, command line,
keep-alive/throttle policy, and log paths this dashboard owns (including
hostile script paths); script resolution refuses non-executables; the
non-Darwin guard is enforced with a mocked platform check (subprocess must
stay untouched); the install / uninstall / status flows run against a fake
HOME with subprocess mocked; top-level server flags combined with `agent`
are rejected. Nothing in this file drives the real launchctl or plutil.
"""

import io
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
from opencode_deck import agent  # noqa: E402


def _dict_from_plist(xml):
    """plist XML -> {key: <value element>} for the top-level dict."""
    entries = ET.fromstring(xml).find("dict")
    out = {}
    for i in range(0, len(entries), 2):
        out[entries[i].text] = entries[i + 1]
    return out


def _proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess(args=[], returncode=rc,
                                       stdout=out, stderr=err)


@contextmanager
def _capture():
    """Capture stdout+stderr into one buffer."""
    buf = io.StringIO()
    with redirect_stdout(buf), redirect_stderr(buf):
        yield buf


class FakeHomeTest(unittest.TestCase):
    """Shared machinery: fake HOME + mocked platform + mocked subprocess."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="deck-agent-")
        self.home = Path(self.tmp.name)
        self.script = self.home / "bin" / "opencode-deck"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("#!/bin/sh\n")
        self.script.chmod(0o755)  # an installed console script is executable
        self.plist = self.home / "Library" / "LaunchAgents" / f"{agent.LABEL}.plist"
        self.tmp_plist = self.home / "Library" / "LaunchAgents" / f"{agent.LABEL}.plist.tmp"
        self.logs = self.home / "Library" / "Logs"
        self._patches = [
            mock.patch("pathlib.Path.home", return_value=self.home),
            mock.patch.object(agent, "is_darwin", return_value=True),
            mock.patch("subprocess.run", return_value=_proc()),
            mock.patch.object(sys, "argv", [str(self.script), "agent"]),
            mock.patch.object(agent, "port_open", return_value=False),
        ]
        self._mocks = [p.start() for p in self._patches]
        # Started mocks tests redirect.
        self.run_mock = self._mocks[2]
        self.port_mock = self._mocks[4]

    def tearDown(self):
        for p in self._patches:
            p.stop()
        self.tmp.cleanup()

    def _run(self, action):
        with _capture() as buf:
            code = agent.run(action)
        return code, buf.getvalue()

    def _calls(self):
        return [c.args[0] for c in self.run_mock.call_args_list]


class TestBuildPlist(FakeHomeTest):
    def test_round_trips_through_xml(self):
        # Parsing succeeds (well-formed) and the label is exact.
        root = ET.fromstring(agent.build_plist(self.script))
        self.assertEqual(root.tag, "plist")
        p = _dict_from_plist(agent.build_plist(self.script))
        self.assertEqual(p["Label"].text, agent.LABEL)
        self.assertEqual(p["Label"].text,
                         "com.derek.armstrong.opencode-deck")

    def test_hostile_script_path_round_trips(self):
        # & < > " ' non-ASCII and spaces must all be XML-safe.
        hostile = str(self.home / "a&b<c>\"d' \u00e9 space")
        xml = agent.build_plist(hostile)
        ET.fromstring(xml)  # raises if not well-formed
        p = _dict_from_plist(xml)
        self.assertEqual(p["Label"].text, agent.LABEL)
        self.assertEqual([n.text for n in p["ProgramArguments"]][0], hostile)

    def test_program_arguments_no_db(self):
        p = _dict_from_plist(agent.build_plist(self.script))
        args = [n.text for n in p["ProgramArguments"]]
        self.assertEqual(args, [str(self.script), "--host", "127.0.0.1",
                                "--port", "8799"])
        self.assertNotIn("--db", args)

    def test_working_directory_is_script_dir(self):
        p = _dict_from_plist(agent.build_plist(self.script))
        self.assertEqual(p["WorkingDirectory"].text, str(self.home / "bin"))

    def test_log_paths(self):
        p = _dict_from_plist(agent.build_plist(self.script))
        self.assertEqual(p["StandardOutPath"].text,
                         str(self.logs / "opencode-deck.log"))
        self.assertEqual(p["StandardErrorPath"].text,
                         str(self.logs / "opencode-deck-error.log"))

    def test_keepalive_only_on_non_clean_exit(self):
        # KeepAlive as a dict: restart on failure only, so a config error
        # (missing DB, busy port) does not crash-loop the job.
        p = _dict_from_plist(agent.build_plist(self.script))
        self.assertEqual(p["KeepAlive"].tag, "dict")
        entries = list(p["KeepAlive"])
        self.assertEqual(entries[0].tag, "key")
        self.assertEqual(entries[0].text, "SuccessfulExit")
        self.assertEqual(entries[1].tag, "false")

    def test_throttle_interval(self):
        p = _dict_from_plist(agent.build_plist(self.script))
        self.assertEqual(p["ThrottleInterval"].tag, "integer")
        self.assertEqual(p["ThrottleInterval"].text, str(agent._THROTTLE_S))

    def test_run_at_load_true(self):
        p = _dict_from_plist(agent.build_plist(self.script))
        self.assertEqual(p["RunAtLoad"].tag, "true")


class TestPlistPath(FakeHomeTest):
    def test_user_launch_agents(self):
        self.assertEqual(agent.plist_path(), self.plist)
        self.assertEqual(agent.plist_path().parent,
                         self.home / "Library" / "LaunchAgents")


class TestResolveScript(FakeHomeTest):
    def test_argv0_when_it_is_an_executable(self):
        with mock.patch.object(sys, "argv", [str(self.script), "agent", "install"]):
            self.assertEqual(agent.resolve_script(), self.script)

    def test_non_executable_argv0_falls_back_to_which(self):
        # The `python -m opencode_deck.server` case: argv[0] is the module
        # file — a file, but not an executable.
        plain = self.home / "server.py"
        plain.write_text("#!/bin/sh\n")
        plain.chmod(0o644)
        with mock.patch.object(sys, "argv", [str(plain), "agent", "install"]), \
             mock.patch("shutil.which", return_value="/usr/local/bin/opencode-deck") as w:
            self.assertEqual(agent.resolve_script(),
                             Path("/usr/local/bin/opencode-deck"))
            w.assert_called_once_with("opencode-deck")

    def test_no_executable_anywhere_systemexits(self):
        plain = self.home / "server.py"
        plain.write_text("#!/bin/sh\n")
        plain.chmod(0o644)
        with mock.patch.object(sys, "argv", [str(plain), "agent", "install"]), \
             mock.patch("shutil.which", return_value=None):
            with self.assertRaises(SystemExit) as cm:
                agent.resolve_script()
        self.assertIn("pip install opencode-deck", cm.exception.code)
        self.assertIn("non-executable", cm.exception.code)


class TestPlatformGuard(unittest.TestCase):
    """Non-Darwin: refuse, point at systemd, never touch subprocess."""

    def _run_non_darwin(self, action):
        run = mock.patch("subprocess.run")
        run_m = run.start()
        try:
            with mock.patch.object(agent, "is_darwin", return_value=False), \
                 _capture() as buf:
                code = agent.run(action)
        finally:
            run.stop()
        return code, run_m, buf.getvalue()

    def test_refused_with_systemd_pointer(self):
        code, m, out = self._run_non_darwin("install")
        self.assertEqual(code, 1)
        self.assertIn("macOS only", out)
        self.assertIn("systemd/opencode-dashboard.service for Linux", out)

    def test_all_actions_refused_without_subprocess(self):
        for action in ("install", "uninstall", "status"):
            code, m, out = self._run_non_darwin(action)
            self.assertEqual(code, 1, action)
            self.assertIn("macOS only", out, action)
            m.assert_not_called()


class TestLaunchctlState(FakeHomeTest):
    STATE_OUT = (
        "gui/501/com.derek.armstrong.opencode-deck = {\n"
        "    Active count = 1\n"
        "    pid = 4242\n"
        "    state = running\n"
        "    last exit code = 0\n"
        "    last exit reason = 0\n"
        "}\n"
    )

    def test_parses_pid_and_state(self):
        self.run_mock.return_value = _proc(0, out=self.STATE_OUT)
        self.assertEqual(agent.launchctl_state(), (4242, "running"))

    def test_stopped_state(self):
        self.run_mock.return_value = _proc(0, out="    pid = 0\n    state = stopped\n")
        self.assertEqual(agent.launchctl_state(), (0, "stopped"))

    def test_service_absent(self):
        self.run_mock.return_value = _proc(113, err="Could not find service")
        self.assertEqual(agent.launchctl_state(), (None, None))


class TestInstallFlow(FakeHomeTest):
    def test_refuses_when_port_in_use(self):
        self.port_mock.return_value = True
        code, out = self._run("install")
        self.assertEqual(code, 1)
        self.assertIn("dashboard already running on 8799", out)
        self.assertIn("stop it first", out)
        self.assertFalse(self.plist.exists())
        self.assertTrue(all(c[0] != "plutil" for c in self._calls()))

    def test_write_lint_bootstrap_enable(self):
        code, out = self._run("install")
        self.assertEqual(code, 0)
        self.assertTrue(self.plist.is_file())
        self.assertFalse(self.tmp_plist.exists())  # atomic replace consumed it
        p = _dict_from_plist(self.plist.read_text())  # re-parse what landed
        self.assertEqual(p["Label"].text, agent.LABEL)
        self.assertEqual([n.text for n in p["ProgramArguments"]][0], str(self.script))
        calls = self._calls()
        # Lint runs against the tmp file, before it becomes the live plist.
        self.assertEqual(calls[0], ["plutil", "-lint", str(self.tmp_plist)])
        self.assertIn(["launchctl", "bootstrap",
                       f"gui/{os.getuid()}", str(self.plist)], calls)
        self.assertIn(["launchctl", "enable",
                       f"gui/{os.getuid()}/{agent.LABEL}"], calls)
        self.assertIn(f"http://{agent.HOST}:{agent.PORT}", out)

    def test_creates_logs_dir_if_missing(self):
        self.assertFalse((self.home / "Library").exists())
        self._run("install")
        self.assertTrue(self.logs.is_dir())

    def test_truncates_existing_logs_on_install(self):
        self.logs.mkdir(parents=True)
        old = self.logs / "opencode-deck.log"
        old.write_text("x" * 5000)
        self._run("install")
        self.assertEqual(old.stat().st_size, 0)

    def test_plutil_failure_aborts_before_launchctl_and_cleans_tmp(self):
        def fake(cmd, **kw):
            if cmd[0] == "plutil":
                return _proc(1, err="format error")
            return _proc()
        self.run_mock.side_effect = fake
        code, out = self._run("install")
        self.assertEqual(code, 1)
        self.assertIn("plutil -lint failed", out)
        self.assertFalse(self.plist.exists())  # live path never written
        self.assertFalse(self.tmp_plist.exists())  # tmp cleaned up
        self.assertFalse(any(c[0] == "launchctl" for c in self._calls()))

    def test_already_bootstrapped_warns_and_succeeds(self):
        def fake(cmd, **kw):
            if cmd[0] == "launchctl" and cmd[1] == "bootstrap":
                return _proc(5, err="Bootstrap failed: 5: Input/output error")
            return _proc()
        self.run_mock.side_effect = fake
        code, out = self._run("install")
        self.assertEqual(code, 0)
        self.assertIn("already bootstrapped", out)
        self.assertIn("agent uninstall && agent install", out)

    def test_bootstrap_failure_aborts(self):
        def fake(cmd, **kw):
            if cmd[0] == "launchctl" and cmd[1] == "bootstrap":
                return _proc(15, err="Bootstrap failed: 15: Operation not permitted")
            return _proc()
        self.run_mock.side_effect = fake
        code, out = self._run("install")
        self.assertEqual(code, 1)
        self.assertIn("launchctl bootstrap failed", out)


class TestUninstallFlow(FakeHomeTest):
    def test_removes_plist(self):
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("<plist/>")
        code, out = self._run("uninstall")
        self.assertEqual(code, 0)
        self.assertFalse(self.plist.exists())
        self.assertIn("uninstalled", out)
        calls = self._calls()
        self.assertEqual(calls[0],
                         ["launchctl", "bootout", f"gui/{os.getuid()}/{agent.LABEL}"])

    def test_not_installed_is_noop(self):
        # bootout fails (service not loaded) and there is no plist.
        self.run_mock.return_value = _proc(1, err="Could not find service")
        code, out = self._run("uninstall")
        self.assertEqual(code, 0)
        self.assertIn("nothing to uninstall", out)


class TestStatusFlow(FakeHomeTest):
    def _with_state(self, state_out, port=False):
        self.run_mock.return_value = _proc(0, out=state_out)
        with mock.patch.object(agent, "port_open", return_value=port):
            return self._run("status")

    def test_not_installed(self):
        code, out = self._run("status")
        self.assertEqual(code, 1)
        self.assertIn("not installed (no plist)", out)

    def test_installed_not_running(self):
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("<plist/>")
        code, out = self._with_state("    state = stopped\n")
        self.assertEqual(code, 1)
        self.assertIn("installed but not running", out)
        self.assertIn(f"launchctl kickstart -k gui/$(id -u)/{agent.LABEL}", out)

    def test_running_with_pid(self):
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("<plist/>")
        code, out = self._with_state(
            "    pid = 4242\n    state = running\n", port=True)
        self.assertEqual(code, 0)
        self.assertIn("running (pid 4242)", out)
        self.assertIn("http://127.0.0.1:8799", out)

    def test_port_open_without_launchctl_pid(self):
        self.plist.parent.mkdir(parents=True)
        self.plist.write_text("<plist/>")
        code, out = self._with_state("nothing here\n", port=True)
        self.assertEqual(code, 0)
        self.assertIn("running (pid unknown)", out)


class TestCliWiring(unittest.TestCase):
    def _cli(self, *argv):
        return subprocess.run(
            [sys.executable, "-m", "opencode_deck.server", *argv],
            capture_output=True, text=True, cwd=REPO_ROOT)

    def test_help_lists_agent(self):
        r = self._cli("--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("agent", r.stdout)
        self.assertIn("--demo", r.stdout)  # existing top-level args intact

    def test_agent_help_lists_actions(self):
        r = self._cli("agent", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)
        for action in ("install", "uninstall", "status"):
            self.assertIn(action, r.stdout)

    def test_agent_with_port_flag_refused(self):
        r = self._cli("--port", "9000", "agent", "install")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("agent manages its own defaults (127.0.0.1:8799)", r.stderr)
        self.assertIn("drop the top-level flags", r.stderr)

    def test_agent_with_db_flag_refused(self):
        r = self._cli("--db", "/tmp/some-other.db", "agent", "status")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("drop the top-level flags", r.stderr)


if __name__ == "__main__":
    unittest.main()
