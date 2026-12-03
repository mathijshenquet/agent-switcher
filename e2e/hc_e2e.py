#!/usr/bin/env python3
"""End-to-end test of parking and resuming Claude sessions in hc (herdr-core).

Runs against a private hc core (its own HC_SESSION and XDG folders) and the
fake claude in e2e/fake-claude, so no real Claude session, login or hc
terminal is touched. Linux only (the fake claude reads /proc).

    python3 e2e/hc_e2e.py [--shell fish|bash ...]
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def wait_until(what, check, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.3)
    raise AssertionError(f"timed out waiting for {what}")


def hc(*args):
    args = list(args)
    # --json belongs to hc, not to the program after "--".
    args.insert(args.index("--") if "--" in args else len(args), "--json")
    result = subprocess.run(["hc", *args], capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise AssertionError(f"hc {' '.join(args)}: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def launches(config):
    path = config / "launches.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child of the hc holder may linger as a zombie for a moment.
    stat = Path(f"/proc/{pid}/stat").read_text()
    return stat[stat.rindex(")") + 2] != "Z"


def run_scenario(shell, scratch):
    config = scratch / "claude"
    folders = {name: scratch / name for name in ("boss", "kid", "job", "shell-home")}
    for folder in folders.values():
        folder.mkdir(parents=True)
    # Point everything at the private core and fake claude before claude_park reads its environment.
    for key in ("HC_TERMINAL_ID", "HC_TERMINAL_SOCKET", "HC_SCOPE", "HC_SOCKET"):
        os.environ.pop(key, None)
    os.environ.update({
        "HC_SESSION": f"agent-switcher-e2e-{os.getpid()}-{shell}",
        "XDG_RUNTIME_DIR": str(scratch / "run"),
        "XDG_STATE_HOME": str(scratch / "state"),
        "XDG_DATA_HOME": str(scratch / "data"),
        "XDG_CONFIG_HOME": str(scratch / "config"),
        "CLAUDE_CONFIG_DIR": str(config),
        "PATH": f"{HERE / 'fake-claude'}:{os.environ['PATH']}",
        "SHELL": shutil.which(shell),
    })
    (scratch / "run").mkdir(mode=0o700)
    sys.path.insert(0, str(HERE.parent))
    import claude_park

    output = []
    hc("server", "start")
    try:
        # boss: Claude as the terminal's own program, with two children that must survive.
        hc("run", "--bg", "--no-parent", "--name", "boss", "--cwd", str(folders["boss"]),
           "--", "claude", "--model", "opus")
        hc("run", "--bg", "--parent", "boss", "--name", "worker", "--cwd", str(folders["boss"]),
           "--", "sleep", "100000")
        hc("run", "--bg", "--parent", "boss", "--name", "kid", "--cwd", str(folders["kid"]),
           "--", "claude", "--effort", "high", "--dangerously-skip-permissions")
        # shelly: Claude as a job of the terminal's shell, in another folder than the terminal's.
        hc("run", "--bg", "--no-parent", "--name", "shelly", "--cwd", str(folders["shell-home"]))
        wait_until("shelly's shell", lambda: (hc("get", "shelly").get("foreground") or {}).get("pid"))
        hc("send", "shelly", f"cd {folders['job']} && claude --permission-mode plan")
        before = {entry["cwd"]: entry for entry in wait_until("three claudes", lambda: len(launches(config)) == 3 and launches(config))}
        # hc notices a new foreground job with a short delay; real sessions have long been running.
        job_pid = before[str(folders["job"])]["pid"]
        wait_until("hc to see shelly's claude", lambda: (hc("get", "shelly").get("foreground") or {}).get("pid") == job_pid)
        worker_pid = hc("get", "worker")["pid"]

        lifecycle = claude_park.SwitchLifecycle(config, out=output.append, backends={"hc": claude_park.Hc()})
        # helper_pids would find the real Claude daemon of this user.
        with mock.patch("claude_park.helper_pids", return_value=[]):
            lifecycle.park()
        for entry in before.values():
            assert not alive(entry["pid"]), f"claude {entry['pid']} still runs after park"
        for name in ("boss", "kid", "shelly", "worker"):
            assert hc("get", name)["state"] == "live", f"{name} ended during park"
        assert hc("get", "worker")["pid"] == worker_pid, "the worker was restarted"
        assert len(claude_park.load_parked(lifecycle.path)) == 3

        lifecycle.restart()
        resumed = wait_until("three resumed claudes", lambda: len(launches(config)) == 6 and launches(config)[3:])
        resumed = {entry["cwd"]: entry for entry in resumed}
        expected = {
            str(folders["boss"]): ["--model", "opus"],
            str(folders["kid"]): ["--effort", "high", "--dangerously-skip-permissions"],
            str(folders["job"]): ["--permission-mode", "plan"],
        }
        for cwd, flags in expected.items():
            session_id = before[cwd]["sessionId"]
            assert resumed[cwd]["args"] == [*flags, "--resume", session_id], (cwd, resumed[cwd]["args"])
        for name in ("boss", "kid"):
            terminal = hc("get", name)
            assert terminal["keep"] is False, f"{name}: keep was not restored"
            assert terminal["foreground"]["pid"] in {e["pid"] for e in resumed.values()}, f"{name}: claude not in front"
        assert hc("get", "worker")["pid"] == worker_pid
        assert claude_park.load_parked(lifecycle.path) == []
        print(f"{shell}: ok ({'; '.join(output)})")
    except BaseException:
        print(f"lifecycle output: {output}", file=sys.stderr)
        for terminal in hc("ls", "--all")["terminals"]:
            details = hc("get", terminal["address"])
            print(json.dumps({key: details.get(key) for key in
                              ("address", "name", "state", "reason", "exit_code", "signal", "pid", "keep",
                               "parent", "die_with_parent", "argv")}), file=sys.stderr)
            screen = subprocess.run(["hc", "read", terminal["address"], "--lines", "15"], capture_output=True, text=True)
            print(screen.stdout.rstrip(), file=sys.stderr)
        print(f"launches: {json.dumps(launches(config), indent=1)}", file=sys.stderr)
        raise
    finally:
        hc("server", "stop")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shell", action="append", help="shell for hc's replacement shells (default: fish and bash)")
    shells = parser.parse_args().shell or ["fish", "bash"]
    for shell in shells:
        scratch = Path(tempfile.mkdtemp(prefix=f"hc-e2e-{shell}-"))
        # Each shell needs a fresh process: claude_park reads CLAUDE_CONFIG_DIR at import.
        result = subprocess.run([sys.executable, __file__, "--one", shell, str(scratch)])
        shutil.rmtree(scratch, ignore_errors=True)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--one":
        run_scenario(sys.argv[2], Path(sys.argv[3]))
    else:
        sys.exit(main())
