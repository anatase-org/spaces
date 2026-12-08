from __future__ import annotations

import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]

# Like pressure-vessel, each descendant runs in its own POSIX session.
# Keep one intermediate child alive even after TERM to exercise adoption.
APPLICATION = r"""
import os, pathlib, signal, sys, time
root = pathlib.Path(sys.argv[1])
(root / "monitor").write_text(str(os.getppid()))
(root / "application").write_text(str(os.getpid()))
if os.fork() == 0:
    os.setsid()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    (root / "child").write_text(str(os.getpid()))
    if os.fork() == 0:
        os.setsid()
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        (root / "grandchild").write_text(str(os.getpid()))
        while True:
            time.sleep(1)
    while True:
        time.sleep(1)
if sys.argv[2] == "daemon":
    sys.exit(7)
while True:
    time.sleep(1)
"""


class GuestLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.binary = Path(cls.build.name) / "spaces"
        subprocess.run(
            [*shlex.split(os.environ.get("CC", "cc")), "-std=gnu11", "-Wall", "-Wextra",
             "-Werror", "-Wl,--wrap=__libc_start_main", "-o", str(cls.binary),
             str(ROOT / "native" / "spaces.c")],
            check=True, capture_output=True, text=True,
        )

    def wait_until(self, condition, timeout=8):
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() >= deadline:
                self.fail("timed out waiting for launch process state")
            time.sleep(0.02)

    def launch(self, directory, mode, steam=True):
        args = [str(self.binary)]
        if steam:
            args += ["SteamLaunch", "AppId=123"]
        args += ["--", sys.executable, "-c", APPLICATION, str(directory), mode]
        process = subprocess.Popen(args, start_new_session=True,
                                   stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.addCleanup(self.clean_process, process, directory)
        self.wait_until(lambda: all((directory / name).is_file() for name in (
            "monitor", "application", "child", "grandchild")))
        return process

    @staticmethod
    def clean_process(process, directory):
        # On an assertion failure, terminate only PIDs written by our fixture.
        for name in ("grandchild", "child", "application", "monitor"):
            descriptor = None
            try:
                pid = int((directory / name).read_text())
                descriptor = os.pidfd_open(pid)
                args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
                if os.fsencode(directory) in args:
                    signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            except (OSError, ValueError):
                pass
            finally:
                if descriptor is not None:
                    os.close(descriptor)
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)

    def assert_children_gone(self, directory):
        pids = [int((directory / name).read_text()) for name in (
            "application", "child", "grandchild")]
        self.wait_until(lambda: all(not Path(f"/proc/{pid}").exists() for pid in pids))

    def directory(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name)

    def test_steam_stop_terminates_separate_sessions(self):
        directory = self.directory()
        # The reaper must not signal another launch or an unrelated task.
        unrelated = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
        self.addCleanup(unrelated.wait)
        self.addCleanup(unrelated.terminate)
        process = self.launch(directory, "foreground")
        process.terminate()
        self.assertEqual(process.wait(timeout=8), 128 + signal.SIGTERM)
        self.assert_children_gone(directory)
        self.assertIsNone(unrelated.poll())

    def test_steam_launch_waits_for_daemonized_children(self):
        directory = self.directory()
        process = self.launch(directory, "daemon")
        app = int((directory / "application").read_text())
        self.wait_until(lambda: not Path(f"/proc/{app}").exists())
        self.assertIsNone(process.poll())
        process.terminate()
        self.assertEqual(process.wait(timeout=8), 128 + signal.SIGTERM)
        self.assert_children_gone(directory)

    def test_non_steam_launch_preserves_daemonizing_behavior(self):
        directory = self.directory()
        process = self.launch(directory, "daemon", steam=False)
        self.assertEqual(process.wait(timeout=3), 7)
        monitor = int((directory / "monitor").read_text())
        os.kill(monitor, signal.SIGTERM)
        self.assert_children_gone(directory)

    def test_steam_launch_returns_application_exit_code(self):
        result = subprocess.run(
            [str(self.binary), "SteamLaunch", "AppId=123", "--", "/bin/sh", "-c", "exit 7"],
            timeout=5, capture_output=True,
        )
        self.assertEqual(result.returncode, 7)

    def test_working_directory_is_preserved_when_accessible(self):
        directory = self.directory()
        project = directory / "my project $literal"
        project.mkdir()
        for options in ([], ["--direct"]):
            with self.subTest(options=options):
                result = subprocess.run(
                    [str(self.binary), *options, "--cwd", str(project),
                     "--", sys.executable, "-c",
                     'import os; print(os.getcwd()); print(os.environ["PWD"])'],
                    cwd=directory, timeout=5, capture_output=True, text=True,
                    check=True,
                )
                self.assertEqual(result.stdout.splitlines(), [str(project)] * 2)

    def test_working_directory_falls_back_when_unavailable(self):
        directory = self.directory()
        file_path = directory / "file"
        file_path.touch()
        inaccessible = directory / "inaccessible"
        inaccessible.mkdir(mode=0o600)
        self.addCleanup(inaccessible.chmod, 0o700)
        paths = [directory / "missing", file_path]
        if os.geteuid() != 0:
            paths.append(inaccessible)
        for path in paths:
            for options in ([], ["--direct"]):
                with self.subTest(path=path, options=options):
                    result = subprocess.run(
                        [str(self.binary), *options, "--cwd", str(path),
                         "--", "/bin/pwd"],
                        cwd=directory, timeout=5, capture_output=True, text=True,
                        check=True,
                    )
                    self.assertEqual(result.stdout.strip(), str(directory))
