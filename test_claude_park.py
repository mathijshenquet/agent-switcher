import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import claude_park


class LiveSessionsTest(unittest.TestCase):
    @mock.patch("claude_park.sys.platform", "darwin")
    def test_macos_start_time_matches_claude_format(self):
        with mock.patch("claude_park.subprocess.run", return_value=
                        subprocess.CompletedProcess([], 0, "Tue Oct 27  09:24:28 2026\n", "")) as run:
            self.assertEqual(claude_park.proc_start(123), "Tue Oct 27 09:24:28 2026")
            self.assertEqual(run.call_args.kwargs["env"]["TZ"], "UTC")
            self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C")

    def test_filters_dead_and_reused_pids(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "1.json").write_text(json.dumps({"pid": 1, "sessionId": "a", "procStart": "10"}))
            (d / "2.json").write_text(json.dumps({"pid": 2, "sessionId": "b", "procStart": "20"}))
            (d / "3.json").write_text(json.dumps({"pid": 3, "sessionId": "c", "procStart": "30"}))
            (d / "4.json").write_text("not json")
            starts = {1: "10", 2: "99"}  # 2 was reused, 3 is gone
            live = claude_park.live_sessions(d, start_of=lambda pid: starts.get(pid))
            self.assertEqual([s["sessionId"] for s in live], ["a"])



from unittest.mock import Mock, patch
import subprocess


class HerdrTest(unittest.TestCase):
    def test_all_running_servers_and_pid_matching(self):
        h = claude_park.Herdr()
        pane = {"agent": "claude", "pane_id": "w1:p1", "terminal_id": "term1"}
        calls = []

        def call(*args, session=None):
            calls.append((args, session))
            if args[:2] == ("session", "list"):
                return {"sessions": [{"name": "one", "running": True},
                                     {"name": "two", "running": True},
                                     {"name": "stopped", "running": False}]}
            if args[:2] == ("agent", "list"):
                return {"agents": [pane, {"agent": "codex"}]}
            return {"process_info": {"shell_pid": 10, "foreground_processes": [
                {"pid": 1 if session == "one" else 2, "argv": ["claude", "--dangerously-skip-permissions"]}]}}

        h.call = call
        with patch("claude_park.shutil.which", return_value="herdr"):
            found = h.discover([{"pid": 1, "sessionId": "a"}, {"pid": 2, "sessionId": "b"}])
        self.assertEqual({k: v["session"] for k, v in found.items()}, {"a": "one", "b": "two"})
        self.assertFalse(any(session == "stopped" for _, session in calls))

    def test_explicit_server_ignores_inherited_socket(self):
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '{"result": {"agents": []}}', ''))
        h = claude_park.Herdr(run=run, env={"PATH": "/bin", "HERDR_SOCKET_PATH": "/wrong", "HERDR_PANE_ID": "wrong"})
        h.call("agent", "list", session="other")
        self.assertEqual(run.call_args.args[0], ["herdr", "--session", "other", "agent", "list"])
        self.assertEqual(run.call_args.kwargs["env"], {"PATH": "/bin"})

    def test_restart_checks_terminal_shell_and_cwd(self):
        entry = {"sessionId": "abc", "cwd": "/work", "herdr": {
            "session": "one", "pane": "w1:p1", "terminal": "term1", "shell_pid": 10,
            "args": ["--permission-mode", "plan"]}}
        for terminal, shell, cwd, valid in [("term1", 10, "/work", True),
                                             ("new", 10, "/work", False),
                                             ("term1", 11, "/work", False),
                                             ("term1", 10, "/other", False)]:
            with self.subTest(terminal=terminal, shell=shell, cwd=cwd):
                h = claude_park.Herdr()
                h.call = Mock(side_effect=[
                    {"pane": {"terminal_id": terminal, "cwd": cwd}},
                    {"process_info": {"shell_pid": shell, "foreground_process_group_id": shell, "foreground_processes": [{"pid": shell}]}}, {}])
                if valid:
                    h.restart(entry)
                    self.assertEqual(h.call.call_args.args[-5:], ("--", "--permission-mode", "plan", "--resume", "abc"))
                else:
                    with self.assertRaises(claude_park.Error):
                        h.restart(entry)
                    self.assertEqual(h.call.call_count, 2)

    def test_restart_flags_exclude_old_resume_and_prompts(self):
        self.assertEqual(claude_park.restart_flags([
            "claude", "--resume", "old", "--model=opus", "--effort", "high",
            "--dangerously-skip-permissions", "old prompt"]),
            ["--model=opus", "--effort", "high", "--dangerously-skip-permissions"])


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        # The platform patches below must not make park read this process tree with ps.
        ancestors = patch("claude_park.ancestor_pids", return_value=[])
        ancestors.start()
        self.addCleanup(ancestors.stop)

    @patch("claude_park.sys.platform", "win32")
    def test_unsupported_platform_stops_before_discovery_or_signals(self):
        h = Mock()
        lifecycle = claude_park.SwitchLifecycle(Path("/unused"), backends={"herdr": h})
        with patch("claude_park.live_sessions") as sessions, patch("claude_park.terminate") as stop:
            with self.assertRaisesRegex(claude_park.Error, "requires Linux or macOS"):
                lifecycle.park()
            sessions.assert_not_called()
            h.discover.assert_not_called()
            stop.assert_not_called()

    @patch("claude_park.sys.platform", "linux")
    def test_headless_blocks_before_discovery_or_signals(self):
        h = Mock()
        lifecycle = claude_park.SwitchLifecycle(Path('/unused'), backends={"herdr": h})
        with patch('claude_park.live_sessions', return_value=[{'kind': 'headless'}]), patch('claude_park.terminate') as stop:
            with self.assertRaisesRegex(claude_park.Error, 'headless'):
                lifecycle.park()
            h.discover.assert_not_called()
            stop.assert_not_called()

    @patch("claude_park.sys.platform", "linux")
    def test_save_before_stop_and_keep_failed_restarts(self):
        with tempfile.TemporaryDirectory() as d:
            h = Mock()
            h.discover.return_value = {'a': {'pane': 'w1:p1', 'session': 'one'}}
            lifecycle = claude_park.SwitchLifecycle(Path(d), out=lambda _: None, backends={"herdr": h})
            sessions = [{'pid': 123, 'sessionId': 'a', 'cwd': '/work'}]

            def stop(_):
                self.assertEqual(claude_park.load_parked(lifecycle.path)[0]['sessionId'], 'a')
                return []

            with patch('claude_park.live_sessions', return_value=sessions), patch('claude_park.helper_pids', return_value=[]), patch('claude_park.terminate', side_effect=stop):
                lifecycle.park()
            h.restart.side_effect = claude_park.Error('not ready')
            with self.assertRaisesRegex(claude_park.Error, 'account switched'):
                lifecycle.restart()
            self.assertEqual(len(claude_park.load_parked(lifecycle.path)), 1)
            h.restart.side_effect = None
            lifecycle.restart()
            self.assertEqual(claude_park.load_parked(lifecycle.path), [])

    @patch("claude_park.sys.platform", "darwin")
    def test_macos_parks_sessions_and_browser_helper(self):
        with tempfile.TemporaryDirectory() as d:
            h = Mock()
            h.discover.return_value = {}
            lifecycle = claude_park.SwitchLifecycle(Path(d), out=lambda _: None, backends={"herdr": h})
            sessions = [{"pid": 123, "sessionId": "a", "cwd": "/work"}]
            with patch("claude_park.live_sessions", return_value=sessions), \
                    patch("claude_park.helper_pids", return_value=[456]), \
                    patch("claude_park.terminate", return_value=[]) as stop:
                lifecycle.park()
            self.assertEqual(stop.call_args_list[0].args[0], [123, 456])
            self.assertEqual(claude_park.load_parked(lifecycle.path)[0]["sessionId"], "a")
            h.discover.assert_called_once_with(sessions)

    def test_browser_native_host_is_a_helper(self):
        import re
        self.assertIsNotNone(re.search(claude_park.HELPER_PATTERN,
                                      "/Users/test/.local/bin/claude --chrome-native-host"))
        self.assertIsNone(re.search(claude_park.HELPER_PATTERN, "claude --resume abc"))


class ParallelRestoreTest(unittest.TestCase):
    def test_all_starts_overlap_and_only_coordinator_writes_state(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            barrier = threading.Barrier(6)
            coordinator = threading.get_ident()
            h = Mock()
            lifecycle = claude_park.SwitchLifecycle(Path(d), out=lambda _: None, backends={"herdr": h})
            lifecycle.entries = [{"sessionId": str(i), "cwd": "/work", "herdr": {
                "session": "one", "pane": str(i)}} for i in range(6)]
            manual = {"sessionId": "manual", "cwd": "/elsewhere"}
            claude_park.save_parked([*lifecycle.entries, manual], lifecycle.path)
            lifecycle.entries.append(manual)

            def restart(entry):
                barrier.wait(timeout=3)
                if entry["sessionId"] == "2":
                    raise claude_park.Error("startup failed")

            save = claude_park.save_parked

            def coordinated_save(*args):
                self.assertEqual(threading.get_ident(), coordinator)
                return save(*args)

            h.restart.side_effect = restart
            with patch("claude_park.save_parked", side_effect=coordinated_save):
                with self.assertRaisesRegex(claude_park.Error, "startup failed"):
                    lifecycle.restart()
            self.assertEqual({e["sessionId"] for e in claude_park.load_parked(lifecycle.path)}, {"2", "manual"})

    def entry(self):
        return {"sessionId": "abc", "cwd": "/work", "herdr": {
            "session": "one", "pane": "w1:p1", "terminal": "term1", "shell_pid": 10}}

    def responses(self):
        return [{"pane": {"terminal_id": "term1", "cwd": "/work"}},
                {"process_info": {"shell_pid": 10, "foreground_process_group_id": 10,
                                  "foreground_processes": [{"pid": 10}]}}]

    def test_waits_for_shell_children_to_finish(self):
        busy = self.responses()
        busy[1]["process_info"]["foreground_processes"].append({"pid": 11})
        h = claude_park.Herdr()
        h.call = Mock(side_effect=[*busy, *self.responses(), {}])
        with patch("claude_park.time.sleep") as sleep:
            h.restart(self.entry())
        sleep.assert_called_once()
        self.assertEqual([c.args[:2] for c in h.call.call_args_list].count(("agent", "start")), 1)

    def test_only_busy_errors_are_retried(self):
        for code in ("agent_pane_busy", "agent_not_ready"):
            with self.subTest(code=code):
                h = claude_park.Herdr()
                h.call = Mock(side_effect=[*self.responses(), claude_park.HerdrError("failed", code),
                                          *self.responses(), {}])
                with patch("claude_park.time.sleep"):
                    if code == "agent_pane_busy":
                        h.restart(self.entry())
                        self.assertEqual(h.call.call_count, 6)
                    else:
                        with self.assertRaises(claude_park.HerdrError):
                            h.restart(self.entry())
                        self.assertEqual(h.call.call_count, 3)


def hc_target(**overrides):
    return {"terminal": "t1", "name": "boss", "created_ms": 1000, "root_pid": 100, "root": True,
            "keep": False, "args": ["--model", "opus"], **overrides}


def hc_terminal(pid, foreground_pid, created_ms=1000, state="live"):
    return {"address": "t1", "state": state, "created_ms": created_ms, "pid": pid,
            "foreground": {"pid": foreground_pid}}


class HcTest(unittest.TestCase):
    def test_discover_matches_foreground_pid_and_root(self):
        listed = [{"address": "t1", "state": "live"}, {"address": "t2", "state": "live"},
                  {"address": "dev2/t3", "state": "live"}, {"address": "t4", "state": "finished"},
                  {"address": "t5", "state": "live"}]
        terminals = {
            "t1": {"address": "t1", "name": "boss", "created_ms": 1, "pid": 1, "keep": False,
                   "foreground": {"pid": 1, "argv": ["claude", "--model", "opus", "--resume", "old"]}},
            "t2": {"address": "t2", "name": None, "created_ms": 2, "pid": 50, "keep": True,
                   "foreground": {"pid": 2, "argv": ["claude", "--dangerously-skip-permissions"]}},
            "t5": {"address": "t5", "created_ms": 5, "pid": 60, "foreground": {"pid": 99, "argv": ["claude"]}},
        }
        h = claude_park.Hc()
        h.call = Mock(side_effect=lambda *args, **_: {"terminals": listed} if args[0] == "ls" else terminals[args[1]])
        with patch("claude_park.shutil.which", return_value="hc"):
            found = h.discover([{"pid": 1, "sessionId": "a"}, {"pid": 2, "sessionId": "b"}])
        self.assertEqual(found["a"], {"terminal": "t1", "name": "boss", "created_ms": 1, "root_pid": 1,
                                      "root": True, "keep": False, "args": ["--model", "opus"]})
        self.assertEqual((found["b"]["root"], found["b"]["root_pid"], found["b"]["keep"]), (False, 50, True))
        self.assertEqual(set(found), {"a", "b"})
        self.assertNotIn(("get", "dev2/t3"), [c.args for c in h.call.call_args_list])
        self.assertNotIn(("get", "t4"), [c.args for c in h.call.call_args_list])

    def test_call_asks_for_json_and_reports_hc_errors(self):
        run = Mock(return_value=subprocess.CompletedProcess([], 0, '{"terminals": []}', ""))
        h = claude_park.Hc(run=run, env={"PATH": "/bin", "HC_SESSION": "s"})
        self.assertEqual(h.call("ls"), {"terminals": []})
        self.assertEqual(run.call_args.args[0], ["hc", "ls", "--json"])
        self.assertEqual(run.call_args.kwargs["env"], {"PATH": "/bin", "HC_SESSION": "s"})
        run.return_value = subprocess.CompletedProcess([], 11, "", '{"error":{"kind":"finished"}}')
        with self.assertRaisesRegex(claude_park.Error, "finished"):
            h.call("send", "t1", "x")

    def test_hold_turns_keep_on_only_for_root_claude(self):
        for target, calls in [(hc_target(), [("keep", "t1")]), (hc_target(keep=True), []),
                              (hc_target(root=False), [])]:
            with self.subTest(target=target):
                h = claude_park.Hc()
                h.call = Mock()
                h.hold(target)
                self.assertEqual([c.args for c in h.call.call_args_list], calls)

    def fake(self, before, after=None):
        """An hc whose `get` plays `before` until the send and `after` once it, repeating the last."""
        resumed = hc_terminal(70, 80)
        resumed["foreground"]["argv"] = ["claude", "--resume", "abc"]
        queues = {"before": list(before), "after": list(after or [resumed])}
        phase = ["before"]
        calls = []

        def call(*args, **_):
            calls.append(args)
            if args[0] == "send":
                phase[0] = "after"
            if args[0] != "get":
                return {}
            queue = queues[phase[0]]
            return queue.pop(0) if len(queue) > 1 else queue[0]

        h = claude_park.Hc()
        h.call = call
        return h, calls

    def restart(self, h, target, cwd="/work"):
        """Restart on a clock that only moves when restart sleeps."""
        now = [0.0]

        def sleep(seconds):
            now[0] += seconds

        with patch("claude_park.time.sleep", side_effect=sleep), \
                patch("claude_park.time.monotonic", side_effect=lambda: now[0]):
            h.restart({"sessionId": "abc", "cwd": cwd, "hc": target})

    def test_restart_root_waits_for_completed_recovery(self):
        recovering = hc_terminal(70, 70)
        recovering["reason"] = "signaled"
        h, calls = self.fake([hc_terminal(100, 100), hc_terminal(None, None), recovering,
                              hc_terminal(70, 71), hc_terminal(70, 70)])
        self.restart(h, hc_target(), cwd="/my work")
        self.assertEqual([c for c in calls if c[0] != "get"], [
            ("keep", "t1", "--off"),
            ("send", "t1", "cd '/my work' && claude --model opus --resume abc"),
        ])
        self.assertEqual(calls.index(("keep", "t1", "--off")), 5)

    def test_restart_shell_job_waits_for_the_shell_in_front(self):
        h, calls = self.fake([hc_terminal(100, 101), hc_terminal(100, 101), hc_terminal(100, 100)])
        self.restart(h, hc_target(root=False))
        self.assertEqual([c[0] for c in calls].index("send"), 3)

    def test_restart_keeps_keep_that_was_already_on(self):
        h, calls = self.fake([hc_terminal(70, 70)])
        self.restart(h, hc_target(keep=True))
        self.assertEqual([c[0] for c in calls if c[0] != "get"], ["send"])

    def test_restart_reports_a_send_that_started_nothing(self):
        h, calls = self.fake([hc_terminal(70, 70)], after=[hc_terminal(70, 70)])
        with self.assertRaisesRegex(claude_park.Error, "Claude did not start"):
            self.restart(h, hc_target())
        self.assertEqual([c[0] for c in calls].count("send"), 1)

    def test_restart_shell_job_needs_the_same_shell(self):
        h, calls = self.fake([hc_terminal(100, 100)])
        self.restart(h, hc_target(root=False))
        self.assertIn(("send", "t1", "cd /work && claude --model opus --resume abc"), calls)
        h, calls = self.fake([hc_terminal(101, 101)])
        with self.assertRaisesRegex(claude_park.Error, "different shell"):
            self.restart(h, hc_target(root=False))

    def test_restart_refuses_closed_or_replaced_terminals(self):
        for terminal in (hc_terminal(70, 70, state="finished"), hc_terminal(70, 70, created_ms=2000)):
            with self.subTest(terminal=terminal):
                h, calls = self.fake([terminal])
                with self.assertRaisesRegex(claude_park.Error, "closed or replaced"):
                    self.restart(h, hc_target())
                self.assertEqual(calls, [("get", "t1")])


class StopTest(unittest.TestCase):
    def test_root_hc_claude_gets_sigkill_before_the_rest_stops(self):
        import signal
        sessions = [{"pid": 1, "sessionId": "a"}, {"pid": 2, "sessionId": "b"}, {"pid": 3, "sessionId": "c"}]
        targets = {"a": {"hc": hc_target()}, "b": {"hc": hc_target(root=False)}, "c": {"herdr": {}}}
        with patch("claude_park.os.kill") as kill, patch("claude_park.helper_pids", return_value=[9]), \
                patch("claude_park.terminate", return_value=[]) as stop:
            self.assertEqual(claude_park.stop_sessions(sessions, targets), [])
        kill.assert_called_once_with(1, signal.SIGKILL)
        self.assertEqual(stop.call_args_list[0].args[0], [1, 2, 3, 9])

    def test_refuses_to_stop_its_own_claude(self):
        sessions = [{"pid": 5, "sessionId": "abcdef123", "name": "boss"}]
        claude_park.refuse_inside(sessions, ancestors=[7, 8])
        with self.assertRaisesRegex(claude_park.Error, "inside Claude session boss"):
            claude_park.refuse_inside(sessions, ancestors=[7, 5])

    def test_ancestors_stop_at_init(self):
        parents = {10: 9, 9: 1}
        self.assertEqual(claude_park.ancestor_pids(11, parent_of=lambda pid: parents.get(pid, 10)), [10, 9])


class HcLifecycleTest(unittest.TestCase):
    @patch("claude_park.sys.platform", "linux")
    def test_hold_before_saving_then_resume_in_hc(self):
        with tempfile.TemporaryDirectory() as d:
            herdr, hc = Mock(), Mock()
            herdr.discover.return_value = {}
            hc.discover.return_value = {"a": hc_target()}
            output = []
            lifecycle = claude_park.SwitchLifecycle(Path(d), out=output.append, backends={"herdr": herdr, "hc": hc})
            hc.hold.side_effect = lambda _: self.assertEqual(claude_park.load_parked(lifecycle.path), [])
            sessions = [{"pid": 100, "sessionId": "a", "cwd": "/work"}]
            with patch("claude_park.live_sessions", return_value=sessions), \
                    patch("claude_park.refuse_inside"), \
                    patch("claude_park.stop_sessions", return_value=[]) as stop:
                lifecycle.park()
            hc.hold.assert_called_once_with(hc_target())
            self.assertEqual(stop.call_args.args[1], {"a": {"hc": hc_target()}})
            self.assertEqual(claude_park.load_parked(lifecycle.path)[0]["hc"], hc_target())
            lifecycle.restart()
            hc.restart.assert_called_once()
            herdr.restart.assert_not_called()
            self.assertEqual(claude_park.load_parked(lifecycle.path), [])
            self.assertIn("resumed a in hc boss", output)

    @patch("claude_park.sys.platform", "linux")
    def test_inside_a_session_stops_nothing(self):
        hc = Mock()
        lifecycle = claude_park.SwitchLifecycle(Path("/unused"), backends={"hc": hc})
        with patch("claude_park.live_sessions", return_value=[{"pid": 5, "sessionId": "a"}]), \
                patch("claude_park.ancestor_pids", return_value=[5]), patch("claude_park.terminate") as stop:
            with self.assertRaisesRegex(claude_park.Error, "inside Claude session"):
                lifecycle.park()
        hc.discover.assert_not_called()
        stop.assert_not_called()

    def test_first_backend_that_knows_a_session_wins(self):
        herdr, hc = Mock(), Mock()
        herdr.discover.return_value = {"a": {"pane": "p1"}}
        hc.discover.return_value = {"a": hc_target(), "b": hc_target(terminal="t2")}
        lifecycle = claude_park.SwitchLifecycle(Path("/unused"), backends={"herdr": herdr, "hc": hc})
        self.assertEqual(lifecycle.discover([]), {"a": {"herdr": {"pane": "p1"}}, "b": {"hc": hc_target(terminal="t2")}})


class ParkedFileTest(unittest.TestCase):
    def test_migrates_out_of_switch_store(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            legacy = d / "switch" / "parked.json"
            legacy.parent.mkdir()
            legacy.write_text(json.dumps([{"sessionId": "a"}]))
            with (
                mock.patch.object(claude_park, "PARKED_FILE", d / "parked.json"),
                mock.patch.object(claude_park, "LEGACY_PARKED_FILE", legacy),
            ):
                entries = claude_park.load_parked()
                self.assertEqual(entries, [{"sessionId": "a"}])
                claude_park.save_parked(entries)
                self.assertFalse(legacy.exists())
                self.assertEqual(claude_park.load_parked(), [{"sessionId": "a"}])


if __name__ == "__main__":
    unittest.main()
