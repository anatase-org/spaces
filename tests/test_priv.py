from __future__ import annotations

import ast
import io
import json
import os
import signal
import stat
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from spaces import core, host_config, priv, session, shortcuts
from spaces.distro import ubuntu


STATUS_WRAPPER = [
    "/bin/sh", "-c",
    'exec 3>"$1" || exit 1; shift; trap ":" INT QUIT; '
    '"$@" 3>&-; status=$?; printf "%s\\n" "$status" >&3; exit "$status"',
    "spaces-enter", "/home/.spaces-exit-test",
]


class PrivilegedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.state_root = Path(self.temporary.name) / "spaces"
        self.cache_root = Path(self.temporary.name) / "cache"
        self.identity = core.Identity(0, 0, Path("/root"))
        self.info = core.create_info(
            "ubuntu",
            {"id": "ubuntu", "version": "resolute"},
            self.identity,
            "basic",
            ["Projects"],
        )
        self.patches = [
            mock.patch.object(core, "STATE_ROOT", self.state_root),
            mock.patch.object(core, "CACHE_ROOT", self.cache_root),
            mock.patch.object(
                shortcuts,
                "APPLICATIONS_ROOT",
                Path(self.temporary.name) / "applications",
            ),
            mock.patch.object(priv.os, "chown"),
            mock.patch.object(priv.os, "fchown"),
            mock.patch.dict(os.environ, {}, clear=True),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self) -> None:
        for patcher in reversed(self.patches):
            patcher.stop()
        self.temporary.cleanup()

    def mock_command_status(self, status: int = 0) -> None:
        @contextmanager
        def status_file(_space, _user):
            with tempfile.TemporaryFile() as stream:
                stream.write(f"{status}\n".encode())
                stream.flush()
                yield STATUS_WRAPPER[-1], stream.fileno()

        patcher = mock.patch.object(priv, "_command_status_file", status_file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_create_writes_metadata_and_bootstraps(self) -> None:
        with (
            mock.patch.object(ubuntu.subprocess, "run") as run,
            mock.patch.object(ubuntu, "print") as print_output,
        ):
            priv.create(self.info)
        space = self.state_root / "ubuntu"
        self.assertTrue((space / "rootfs").is_dir())
        self.assertTrue((space / "home").is_dir())
        self.assertTrue((self.cache_root / "ubuntu").is_dir())
        stored = json.loads((space / "info.json").read_text(encoding="utf-8"))
        self.assertEqual(stored, self.info)
        self.assertEqual(stat.S_IMODE(space.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((space / "home").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((space / "info.json").stat().st_mode), 0o644)
        run.assert_has_calls(
            [
                mock.call(
                    [
                        "/usr/bin/systemctl",
                        "stop",
                        "spaces@ubuntu.service",
                    ],
                    check=True,
                ),
                mock.call(
                    [
                        "mount",
                        "--bind",
                        str(self.cache_root / "ubuntu"),
                        str(space / "rootfs" / "var" / "cache"),
                    ],
                    check=True,
                ),
                mock.call(
                    [
                        "debootstrap",
                        "resolute",
                        str(space / "rootfs"),
                        "",
                        "gutsy",
                    ],
                    check=True,
                ),
                mock.call(
                    [
                        "mount",
                        "--types",
                        "proc",
                        "--options",
                        "nosuid,noexec,nodev",
                        "proc",
                        str(space / "rootfs" / "proc"),
                    ],
                    check=True,
                ),
                mock.call(
                    [
                        "mount",
                        "--types",
                        "sysfs",
                        "--options",
                        "ro,nosuid,noexec,nodev",
                        "sysfs",
                        str(space / "rootfs" / "sys"),
                    ],
                    check=True,
                ),
                mock.call(
                    ubuntu.chroot_command(
                        space / "rootfs",
                        "apt-get",
                        "update",
                    ),
                    check=True,
                ),
            ]
        )

        self.assertEqual(run.call_count, 10)
        self.assertEqual(
            run.call_args_list[-3],
            mock.call(
                ["umount", str(space / "rootfs" / "sys")],
                check=True,
            ),
        )
        self.assertEqual(
            run.call_args_list[-2],
            mock.call(
                ["umount", str(space / "rootfs" / "proc")],
                check=True,
            ),
        )
        self.assertEqual(
            run.call_args,
            mock.call(
                ["umount", str(space / "rootfs" / "var" / "cache")],
                check=True,
            ),
        )
        self.assertFalse(
            (
                space
                / "rootfs"
                / "usr"
                / "sbin"
                / "policy-rc.d"
            ).exists()
        )
        self.assertEqual(
            (
                space
                / "rootfs"
                / "etc"
                / "apt"
                / "sources.list.d"
                / "ubuntu.sources"
            ).read_text(encoding="utf-8"),
            "Types: deb\n"
            "URIs: http://archive.ubuntu.com/ubuntu\n"
            "Suites: resolute resolute-updates resolute-backports\n"
            "Components: main restricted universe multiverse\n"
            "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
            "\n"
            "Types: deb\n"
            "URIs: http://security.ubuntu.com/ubuntu\n"
            "Suites: resolute-security\n"
            "Components: main restricted universe multiverse\n"
            "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n",
        )
        self.assertEqual(
            (space / "rootfs" / "etc" / "apt" / "sources.list").read_text(
                encoding="utf-8"
            ),
            "# Ubuntu sources have moved to "
            "/etc/apt/sources.list.d/ubuntu.sources\n",
        )
        print_output.assert_any_call(
            "Bootstrapping Ubuntu Resolute (26.04)...",
            flush=True,
        )

    def test_create_passes_only_selected_distro_packages(self) -> None:
        driver = mock.Mock()
        configuration = host_config.HostConfig(
            version=1,
            distros={
                "arch": host_config.DistroConfig(packages=("screen",)),
                "ubuntu": host_config.DistroConfig(
                    packages=("tmux", "zsh")
                ),
            },
        )
        with (
            mock.patch.object(priv, "get_driver", return_value=driver),
            mock.patch.object(host_config, "load", return_value=configuration),
            mock.patch.object(priv.subprocess, "run"),
        ):
            priv.create(self.info)

        driver.bootstrap.assert_called_once_with(
            self.info["distribution"],
            self.state_root / "ubuntu" / "rootfs",
            additional_packages=("tmux", "zsh"),
        )

    def test_recreating_rootfs_resets_bind_manifest(self) -> None:
        space = self.state_root / "ubuntu"
        (space / "rootfs").mkdir(parents=True)
        manifest = space / "binds.json"
        manifest.write_text('["/usr/lib64/libcuda.so.1"]', encoding="utf-8")
        driver = mock.Mock()

        def bootstrap(*args: object, **kwargs: object) -> None:
            self.assertFalse(manifest.exists())

        driver.bootstrap.side_effect = bootstrap
        with (
            mock.patch.object(priv, "get_driver", return_value=driver),
            mock.patch.object(priv.subprocess, "run"),
        ):
            priv.create(self.info)
        driver.bootstrap.assert_called_once()
        self.assertFalse(manifest.exists())

    def test_space_lock_owns_the_specific_space_directory(self) -> None:
        space = self.state_root / "work"
        targets: list[Path] = []

        def flock(descriptor: int, operation: int) -> None:
            if operation == priv.fcntl.LOCK_EX:
                targets.append(
                    Path(os.readlink(f"/proc/self/fd/{descriptor}"))
                )

        with mock.patch.object(priv.fcntl, "flock", side_effect=flock):
            with priv._space_lock(space, create=True):
                pass

        self.assertEqual(targets, [space])

    def test_new_state_root_is_relabelled_when_selinux_is_active(self) -> None:
        selinuxfs = Path(self.temporary.name) / "selinux"
        (selinuxfs / "enforce").parent.mkdir()
        (selinuxfs / "enforce").touch()
        restorecon = Path(self.temporary.name) / "restorecon"
        restorecon.touch()

        with (
            mock.patch.object(priv, "SELINUXFS", selinuxfs),
            mock.patch.object(priv, "RESTORECON", str(restorecon)),
            mock.patch.object(priv.subprocess, "run") as run,
            priv._space_lock(self.state_root / "work", create=True),
        ):
            pass

        run.assert_called_once_with(
            [str(restorecon), "-F", str(self.state_root)],
            check=True,
        )

    def test_existing_state_root_context_is_checked(self) -> None:
        self.state_root.mkdir()
        selinuxfs = Path(self.temporary.name) / "selinux"
        (selinuxfs / "enforce").parent.mkdir()
        (selinuxfs / "enforce").touch()
        restorecon = Path(self.temporary.name) / "restorecon"
        restorecon.touch()

        with (
            mock.patch.object(priv, "SELINUXFS", selinuxfs),
            mock.patch.object(priv, "RESTORECON", str(restorecon)),
            mock.patch.object(priv.subprocess, "run") as run,
            priv._space_lock(self.state_root / "work", create=True),
        ):
            pass

        run.assert_called_once_with(
            [str(restorecon), "-F", str(self.state_root)],
            check=True,
        )

    def test_different_space_locks_can_run_concurrently(self) -> None:
        release = threading.Event()
        entered = {
            "first": threading.Event(),
            "second": threading.Event(),
        }
        errors: list[BaseException] = []

        def hold(name: str) -> None:
            try:
                with priv._space_lock(
                    self.state_root / name,
                    create=True,
                ):
                    entered[name].set()
                    release.wait(2)
            except BaseException as error:
                errors.append(error)

        threads = [
            threading.Thread(target=hold, args=(name,))
            for name in ("first", "second")
        ]
        try:
            threads[0].start()
            self.assertTrue(entered["first"].wait(1))
            threads[1].start()
            self.assertTrue(entered["second"].wait(1))
        finally:
            release.set()
            for thread in threads:
                thread.join(2)

        self.assertEqual(errors, [])
        self.assertTrue(all(not thread.is_alive() for thread in threads))

    def test_same_space_locks_remain_serialized(self) -> None:
        space = self.state_root / "work"
        release = threading.Event()
        first_entered = threading.Event()
        second_started = threading.Event()
        second_entered = threading.Event()
        errors: list[BaseException] = []

        def first() -> None:
            try:
                with priv._space_lock(space, create=True):
                    first_entered.set()
                    release.wait(2)
            except BaseException as error:
                errors.append(error)

        def second() -> None:
            try:
                second_started.set()
                with priv._space_lock(space, create=True):
                    second_entered.set()
            except BaseException as error:
                errors.append(error)

        first_thread = threading.Thread(target=first)
        second_thread = threading.Thread(target=second)
        try:
            first_thread.start()
            self.assertTrue(first_entered.wait(1))
            second_thread.start()
            self.assertTrue(second_started.wait(1))
            self.assertFalse(second_entered.wait(0.1))
        finally:
            release.set()
            first_thread.join(2)
            second_thread.join(2)

        self.assertTrue(second_entered.is_set())
        self.assertEqual(errors, [])
        self.assertFalse(first_thread.is_alive())
        self.assertFalse(second_thread.is_alive())

    def test_create_bootstraps_different_spaces_concurrently(self) -> None:
        release = threading.Event()
        entered = {
            "first": threading.Event(),
            "second": threading.Event(),
        }
        errors: list[BaseException] = []
        driver = mock.Mock()

        def bootstrap(
            metadata: dict[str, object],
            rootfs: Path,
        ) -> None:
            entered[rootfs.parent.name].set()
            release.wait(2)

        driver.bootstrap.side_effect = bootstrap

        def create(name: str) -> None:
            try:
                priv.create(
                    core.create_info(
                        name,
                        {"id": "custom"},
                        self.identity,
                        "basic",
                        [],
                    )
                )
            except BaseException as error:
                errors.append(error)

        threads = [
            threading.Thread(target=create, args=(name,))
            for name in ("first", "second")
        ]
        with (
            mock.patch.object(priv, "get_driver", return_value=driver),
            mock.patch.object(priv.subprocess, "run"),
        ):
            try:
                threads[0].start()
                self.assertTrue(entered["first"].wait(1))
                threads[1].start()
                self.assertTrue(entered["second"].wait(1))
            finally:
                release.set()
                for thread in threads:
                    thread.join(2)

        self.assertEqual(errors, [])
        self.assertEqual(driver.bootstrap.call_count, 2)
        for name in ("first", "second"):
            self.assertTrue(
                (self.state_root / name / "info.json").is_file()
            )

    def test_custom_stops_service_without_bootstrapping(self) -> None:
        info = core.create_info(
            "work", {"id": "custom"}, self.identity, "basic", ["Projects"]
        )
        with mock.patch.object(ubuntu.subprocess, "run") as run:
            priv.create(info)
        run.assert_called_once_with(
            [
                "/usr/bin/systemctl",
                "stop",
                "spaces@work.service",
            ],
            check=True,
        )

    def test_create_enables_service_for_initiating_user(self) -> None:
        info = core.create_info(
            "work", {"id": "custom"}, self.identity, "basic", []
        )
        request = {**info, "enable": True}
        with (
            mock.patch.object(ubuntu.subprocess, "run"),
            mock.patch.object(priv, "_enable_user_service") as enable,
        ):
            priv.create(request)

        enable.assert_called_once_with("work", 0, 0)

    def test_enable_user_service_uses_target_user_manager(self) -> None:
        account = mock.Mock(
            pw_dir="/home/alice",
            pw_gid=1002,
            pw_name="alice",
        )
        with (
            mock.patch.object(priv.pwd, "getpwuid", return_value=account),
            mock.patch.object(priv.subprocess, "run") as run,
        ):
            priv._enable_user_service("work", 1001, 1002)

        run.assert_called_once_with(
            [
                "/usr/bin/systemctl",
                "--machine=alice@.host",
                "--user",
                "--no-reload",
                "reenable",
                "spaces@work.service",
            ],
            check=True,
        )

    def test_rebuild_removes_existing_shortcut_versions(self) -> None:
        info = core.create_info(
            "work", {"id": "custom"}, self.identity, "basic", ["Projects"]
        )
        with (
            mock.patch.object(ubuntu.subprocess, "run"),
            mock.patch.object(shortcuts, "remove") as remove,
        ):
            priv.create(info)
        remove.assert_called_once_with("work")

    def test_rebuild_removes_rootfs_and_preserves_home(self) -> None:
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)
        space = self.state_root / "ubuntu"
        (space / "rootfs" / "partial").write_text("remove", encoding="utf-8")
        (space / "rootfs.fail").mkdir()
        (space / "rootfs.fail" / "previous").write_text(
            "remove",
            encoding="utf-8",
        )
        (space / "home" / "keep").write_text("preserve", encoding="utf-8")
        cache = self.cache_root / "ubuntu"
        (cache / "keep").write_text("preserve", encoding="utf-8")
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)
        self.assertFalse((space / "rootfs" / "partial").exists())
        self.assertFalse((space / "rootfs.fail").exists())
        self.assertEqual(
            (space / "home" / "keep").read_text(encoding="utf-8"), "preserve"
        )
        self.assertEqual(
            (cache / "keep").read_text(encoding="utf-8"), "preserve"
        )

    def test_rebuild_migrates_legacy_rootfs_cache_before_replacement(self) -> None:
        space = self.state_root / "ubuntu"
        legacy_cache = space / "rootfs" / "var" / "cache"
        legacy_cache.mkdir(parents=True)
        (legacy_cache / "package").write_text("cached", encoding="utf-8")
        (space / "home").mkdir()

        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)

        self.assertEqual(
            (self.cache_root / "ubuntu" / "package").read_text(
                encoding="utf-8"
            ),
            "cached",
        )

    def test_rebuild_with_purge_removes_home_contents(self) -> None:
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)
        space = self.state_root / "ubuntu"
        (space / "home" / "remove").write_text("remove", encoding="utf-8")
        cache = self.cache_root / "ubuntu"
        (cache / "remove").write_text("remove", encoding="utf-8")
        request = {**self.info, "purge": True}

        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(request)

        self.assertTrue((space / "home").is_dir())
        self.assertFalse((space / "home" / "remove").exists())
        self.assertFalse((cache / "remove").exists())
        stored = json.loads(
            (space / "info.json").read_text(encoding="utf-8")
        )
        self.assertNotIn("purge", stored)

    def test_bootstrap_failure_moves_rootfs_to_failed_path(self) -> None:
        space = self.state_root / "ubuntu"
        (space / "rootfs.fail").mkdir(parents=True)
        (space / "rootfs.fail" / "previous").write_text(
            "remove",
            encoding="utf-8",
        )
        error = subprocess.CalledProcessError(42, ["debootstrap"])
        with (
            mock.patch.object(
                ubuntu.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess(
                        [
                            "/usr/bin/systemctl",
                            "stop",
                            "spaces@ubuntu.service",
                        ],
                        0,
                    ),
                    subprocess.CompletedProcess([], 0),
                    error,
                    subprocess.CompletedProcess([], 0),
                ],
            ),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            priv.create(self.info)
        self.assertFalse((space / "rootfs").exists())
        self.assertTrue((space / "rootfs.fail").is_dir())
        self.assertFalse((space / "rootfs.fail" / "previous").exists())
        self.assertTrue((space / "home").is_dir())
        self.assertTrue((space / "info.json").is_file())

    def test_bootstrap_keyboard_interrupt_moves_rootfs_to_failed_path(
        self,
    ) -> None:
        space = self.state_root / "ubuntu"
        with (
            mock.patch.object(
                ubuntu.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess(
                        [
                            "/usr/bin/systemctl",
                            "stop",
                            "spaces@ubuntu.service",
                        ],
                        0,
                    ),
                    subprocess.CompletedProcess([], 0),
                    KeyboardInterrupt,
                    subprocess.CompletedProcess([], 0),
                ],
            ),
            self.assertRaises(KeyboardInterrupt),
        ):
            priv.create(self.info)

        self.assertFalse((space / "rootfs").exists())
        self.assertTrue((space / "rootfs.fail").is_dir())
        self.assertTrue((space / "home").is_dir())
        self.assertTrue((space / "info.json").is_file())

    def test_create_stop_failure_preserves_existing_space(self) -> None:
        space = self.state_root / "ubuntu"
        rootfs = space / "rootfs"
        rootfs.mkdir(parents=True)
        existing = rootfs / "keep"
        existing.write_text("preserve", encoding="utf-8")
        manifest = space / "binds.json"
        manifest.write_text('["/usr/lib64/libcuda.so.1"]', encoding="utf-8")
        error = subprocess.CalledProcessError(
            1,
            [
                "/usr/bin/systemctl",
                "stop",
                "spaces@ubuntu.service",
            ],
        )

        with (
            mock.patch.object(ubuntu.subprocess, "run", side_effect=error),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            priv.create(self.info)

        self.assertEqual(existing.read_text(encoding="utf-8"), "preserve")
        self.assertEqual(
            json.loads(manifest.read_text(encoding="utf-8")),
            ["/usr/lib64/libcuda.so.1"],
        )

    def test_keyboard_interrupt_returns_130(self) -> None:
        payload = json.dumps(self.info)
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(priv, "create", side_effect=KeyboardInterrupt),
            mock.patch.object(priv, "print") as print_output,
        ):
            self.assertEqual(priv.main(["create", payload]), 130)
        print_output.assert_called_once_with(
            "Exiting due to Ctrl+C", file=priv.sys.stderr
        )

    def test_configure_service_failure_does_not_claim_rootfs_was_moved(
        self,
    ) -> None:
        error = subprocess.CalledProcessError(
            5,
            [
                "/usr/bin/systemctl",
                "try-restart",
                "spaces@ubuntu.service",
            ],
        )
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(priv, "configure", side_effect=error),
            mock.patch.object(priv, "print") as print_output,
        ):
            self.assertEqual(priv.main(["configure", "{}"]), 5)

        print_output.assert_called_once_with(
            "Configuration saved but restarting the space failed.",
            file=priv.sys.stderr,
        )

    def test_configure_merges_user_and_system(self) -> None:
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)
        info_path = self.state_root / "ubuntu" / "info.json"
        stored = json.loads(info_path.read_text(encoding="utf-8"))
        stored["permissions"]["users"]["1001"] = {
            "gid": 1001,
            "permissions": {"home": ["Documents"]},
        }
        stored["permissions"]["users"]["0"]["permissions"]["future"] = {
            "enabled": True
        }
        priv._write_info(info_path.parent, stored)

        patch = {
            "schema_version": 1,
            "name": "ubuntu",
            "permissions": {
                "system": {"network": "admin"},
                "user": {
                    "uid": 0,
                    "gid": 0,
                    "permissions": {"home": ["Projects", "Documents"]},
                },
            },
        }
        with mock.patch.object(priv.subprocess, "run") as run:
            priv.configure(patch)
        updated = json.loads(info_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["distribution"], self.info["distribution"])
        self.assertEqual(updated["permissions"]["system"]["network"], "admin")
        self.assertIn("1001", updated["permissions"]["users"])
        self.assertEqual(
            updated["permissions"]["users"]["0"]["permissions"]["future"],
            {"enabled": True},
        )
        run.assert_called_once_with(
            [
                "/usr/bin/systemctl",
                "try-restart",
                "spaces@ubuntu.service",
            ],
            check=True,
        )

    def test_user_only_configure_preserves_system(self) -> None:
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)
        with mock.patch.object(priv.subprocess, "run"):
            priv.configure(
                {
                    "schema_version": 1,
                    "name": "ubuntu",
                    "permissions": {
                        "user": {
                            "uid": 0,
                            "gid": 0,
                            "permissions": {"home": []},
                        },
                    },
                }
            )
        updated = json.loads(
            (self.state_root / "ubuntu" / "info.json").read_text(encoding="utf-8")
        )
        self.assertEqual(updated["permissions"]["system"]["network"], "basic")

    def test_configure_disabled_shortcuts_removes_exports(self) -> None:
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)
        patch = {
            "schema_version": 1,
            "name": "ubuntu",
            "permissions": {
                "system": {"network": "basic", "shortcuts": False},
                "user": {
                    "uid": 0,
                    "gid": 0,
                    "permissions": {"home": ["Projects"]},
                },
            },
        }
        with (
            mock.patch.object(priv.subprocess, "run"),
            mock.patch.object(shortcuts, "remove") as remove,
            mock.patch.object(shortcuts, "reconcile") as reconcile,
        ):
            priv.configure(patch)
        remove.assert_called_once_with("ubuntu")
        reconcile.assert_not_called()

    def test_configure_can_target_another_user(self) -> None:
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)

        with mock.patch.object(priv.subprocess, "run"):
            priv.configure(
                {
                    "schema_version": 1,
                    "name": "ubuntu",
                    "permissions": {
                        "user": {
                            "uid": 1001,
                            "gid": 1002,
                            "permissions": {
                                "home": ["Documents"],
                                "administrator": False,
                            },
                        },
                    },
                }
            )

        updated = json.loads(
            (self.state_root / "ubuntu" / "info.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            updated["permissions"]["users"]["1001"],
            {
                "gid": 1002,
                "permissions": {
                    "home": ["Documents"],
                    "administrator": False,
                    "desktop": "basic",
                },
            },
        )

    def test_configure_enables_service_for_target_user(self) -> None:
        with mock.patch.object(ubuntu.subprocess, "run"):
            priv.create(self.info)
        patch = {
            "schema_version": 1,
            "name": "ubuntu",
            "enable": True,
            "permissions": {
                "user": {
                    "uid": 1001,
                    "gid": 1002,
                    "permissions": {"home": ["Documents"]},
                },
            },
        }
        with (
            mock.patch.object(priv.subprocess, "run"),
            mock.patch.object(priv, "_enable_user_service") as enable,
        ):
            priv.configure(patch)

        enable.assert_called_once_with("ubuntu", 1001, 1002)

    def test_delete_preserves_home_and_removes_space_contents(self) -> None:
        space = self.state_root / "work"
        (space / "rootfs").mkdir(parents=True)
        (space / "home").mkdir()
        (space / "home" / "file").write_text("preserve", encoding="utf-8")
        cache = self.cache_root / "work"
        cache.mkdir(parents=True)
        (cache / "file").write_text("delete", encoding="utf-8")
        (space / "info.json").write_text("{}", encoding="utf-8")

        with mock.patch.object(priv.subprocess, "run") as run:
            priv.delete({"name": "work"})

        self.assertTrue(space.is_dir())
        self.assertFalse((space / "rootfs").exists())
        self.assertFalse((space / "info.json").exists())
        self.assertFalse(cache.exists())
        self.assertEqual(
            (space / "home" / "file").read_text(encoding="utf-8"),
            "preserve",
        )
        run.assert_called_once_with(
            [
                "/usr/bin/systemctl",
                "stop",
                "spaces@work.service",
            ],
            check=True,
        )

    def test_delete_with_purge_removes_entire_space(self) -> None:
        space = self.state_root / "work"
        (space / "rootfs").mkdir(parents=True)
        (space / "home").mkdir()
        (space / "home" / "file").write_text("delete", encoding="utf-8")

        with mock.patch.object(priv.subprocess, "run"):
            priv.delete({"name": "work", "purge": True})

        self.assertFalse(space.exists())

    def test_delete_removes_shortcut_versions(self) -> None:
        space = self.state_root / "work"
        (space / "rootfs").mkdir(parents=True)
        with (
            mock.patch.object(priv.subprocess, "run"),
            mock.patch.object(shortcuts, "remove") as remove,
        ):
            priv.delete({"name": "work"})
        remove.assert_called_once_with("work")

    def test_delete_stop_failure_preserves_space(self) -> None:
        space = self.state_root / "work"
        (space / "rootfs").mkdir(parents=True)
        error = subprocess.CalledProcessError(
            1,
            [
                "/usr/bin/systemctl",
                "stop",
                "spaces@work.service",
            ],
        )

        with (
            mock.patch.object(priv.subprocess, "run", side_effect=error),
            mock.patch.object(shortcuts, "remove") as remove,
            self.assertRaises(subprocess.CalledProcessError),
        ):
            priv.delete({"name": "work"})

        self.assertTrue(space.is_dir())
        remove.assert_not_called()

    def test_delete_rejects_symlink(self) -> None:
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        self.state_root.mkdir()
        (self.state_root / "work").symlink_to(outside, target_is_directory=True)

        with self.assertRaises(core.SpacesError):
            priv.delete({"name": "work"})

        self.assertTrue(outside.is_dir())

    def test_delete_refuses_space_with_mount(self) -> None:
        space = self.state_root / "work"
        (space / "rootfs").mkdir(parents=True)
        mountinfo = f"1 0 0:1 / {space}/rootfs/proc rw - proc proc rw\n"

        with (
            mock.patch.object(priv.subprocess, "run"),
            mock.patch.object(Path, "read_text", return_value=mountinfo),
            self.assertRaises(core.SpacesError),
        ):
            priv.delete({"name": "work"})

        self.assertTrue(space.is_dir())

    def test_copy_runs_cp_with_authorized_arguments(self) -> None:
        completed = subprocess.CompletedProcess([], 42)
        with mock.patch.object(
            priv.subprocess, "run", return_value=completed
        ) as run:
            returncode = priv.copy(
                {
                    "arguments": [
                        "/var/lib/spaces/work/rootfs/source",
                        "/tmp/destination",
                        "--recursive",
                    ]
                }
            )

        self.assertEqual(returncode, 42)
        run.assert_called_once_with(
            [
                "/usr/bin/cp",
                "/var/lib/spaces/work/rootfs/source",
                "/tmp/destination",
                "--recursive",
            ],
            check=False,
        )

    def test_start_validates_configured_user_and_starts_space(self) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
        )
        space = self.state_root / "work"
        space.mkdir(parents=True)
        priv._write_info(space, info)
        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(
                priv,
                "_ensure_space_started",
                return_value=42,
            ) as ensure_started,
        ):
            self.assertEqual(priv.start("work"), 42)

        ensure_started.assert_called_once_with("work")

    def test_start_succeeds_when_space_is_already_running(self) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
        )
        space = self.state_root / "work"
        space.mkdir(parents=True)
        priv._write_info(space, info)
        available = subprocess.CompletedProcess([], 0)
        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(
                priv.subprocess,
                "run",
                return_value=available,
            ) as run,
        ):
            self.assertEqual(priv.start("work"), 0)

        run.assert_called_once_with(
            ["/usr/bin/machinectl", "--quiet", "show", "work"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def test_enter_status_is_only_shown_while_starting_space(self) -> None:
        class TerminalOutput(io.StringIO):
            def isatty(self) -> bool:
                return True

        for active, expected in (
            (True, ""),
            (
                False,
                "Starting space work and entering it...\n"
                "\033[F\033[2K",
            ),
        ):
            output = TerminalOutput()
            completed = [subprocess.CompletedProcess([], 0)]
            if not active:
                completed = [
                    subprocess.CompletedProcess([], 1),
                    subprocess.CompletedProcess([], 0),
                ]
            with (
                self.subTest(active=active),
                mock.patch.object(priv.sys, "stdout", output),
                mock.patch.object(
                    priv.subprocess,
                    "run",
                    side_effect=completed,
                ) as run,
            ):
                returncode = priv._ensure_space_started(
                    "work", entering=True
                )
                self.assertEqual(returncode, 0)
                self.assertEqual(output.getvalue(), expected)
            if active:
                self.assertEqual(run.call_count, 1)
            else:
                self.assertEqual(run.call_count, 2)
                self.assertEqual(
                    run.call_args_list[-1],
                    mock.call(
                        [
                            "/usr/bin/systemctl",
                            "start",
                            "spaces@work.service",
                        ],
                        check=False,
                    ),
                )

    def test_enter_status_is_hidden_when_output_is_not_a_terminal(self) -> None:
        output = io.StringIO()
        with (
            mock.patch.object(priv.sys, "stdout", output),
            mock.patch.object(
                priv.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 1),
                    subprocess.CompletedProcess([], 0),
                ],
            ),
        ):
            returncode = priv._ensure_space_started("work", entering=True)

        self.assertEqual(returncode, 0)
        self.assertEqual(output.getvalue(), "")

    def test_start_propagates_system_service_failure(self) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
        )
        space = self.state_root / "work"
        space.mkdir(parents=True)
        priv._write_info(space, info)
        unavailable = subprocess.CompletedProcess([], 1)
        failed = subprocess.CompletedProcess([], 42)
        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(
                priv.subprocess,
                "run",
                side_effect=[unavailable, failed],
            ) as run,
        ):
            self.assertEqual(priv.start("work"), 42)

        self.assertEqual(
            run.call_args_list[-1],
            mock.call(
                [
                    "/usr/bin/systemctl",
                    "start",
                    "spaces@work.service",
                ],
                check=False,
            ),
        )

    def test_start_rejects_unconfigured_user_without_starting(self) -> None:
        space = self.state_root / "ubuntu"
        space.mkdir(parents=True)
        priv._write_info(space, self.info)
        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(priv.subprocess, "run") as run,
            self.assertRaises(core.SpacesError),
        ):
            priv.start("ubuntu")

        run.assert_not_called()

    def test_start_rejects_missing_or_invalid_space_without_starting(
        self,
    ) -> None:
        mismatched = self.state_root / "work"
        mismatched.mkdir(parents=True)
        priv._write_info(mismatched, self.info)
        invalid = self.state_root / "invalid"
        invalid.mkdir()
        (invalid / "info.json").write_text("{}\n", encoding="utf-8")

        for name in ("../work", "missing", "work", "invalid"):
            with (
                self.subTest(name=name),
                mock.patch.object(priv.subprocess, "run") as run,
                self.assertRaises(core.SpacesError),
            ):
                priv.start(name)
            run.assert_not_called()

    def test_start_parser_dispatches_space(self) -> None:
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(priv, "start", return_value=42) as start,
        ):
            self.assertEqual(priv.main(["start", "work"]), 42)

        start.assert_called_once_with("work")

    def test_enter_validates_user_then_starts_and_runs_machinectl(self) -> None:
        self.mock_command_status(42)
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
            host_authentication=False,
            desktop=False,
            credential_agents=False,
        )
        space = self.state_root / "work"
        space.mkdir(parents=True)
        priv._write_info(space, info)
        unavailable = subprocess.CompletedProcess([], 1)
        started = subprocess.CompletedProcess([], 0)
        entered = subprocess.CompletedProcess([], 0)
        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(
                priv.pwd,
                "getpwnam",
                return_value=mock.Mock(
                    pw_uid=1000,
                    pw_name="alice@example",
                ),
            ) as getpwnam,
            mock.patch.object(
                priv.subprocess,
                "run",
                side_effect=[unavailable, started, entered],
            ) as run,
        ):
            self.assertEqual(
                priv.enter(
                    "alice@example@work",
                    ["--help", "literal value", "$HOME"],
                    cwd="/home/alice/Projects",
                ),
                42,
            )

        getpwnam.assert_called_once_with("alice@example")
        self.assertEqual(
            run.call_args_list,
            [
                mock.call(
                    ["/usr/bin/machinectl", "--quiet", "show", "work"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ),
                mock.call(
                    [
                        "/usr/bin/systemctl",
                        "start",
                        "spaces@work.service",
                    ],
                    check=False,
                ),
                mock.call(
                    [
                        "/usr/bin/machinectl",
                        "--quiet",
                        "--uid=alice@example",
                        "--setenv=AT_SPI_BUS_ADDRESS=",
                        "--",
                        "shell",
                        "work",
                        *STATUS_WRAPPER,
                        "/run/spaces-host/bin/spaces",
                        "--cwd",
                        "/home/alice/Projects",
                        "--direct",
                        "--",
                        "--help",
                        "literal value",
                        "$HOME",
                    ],
                    check=False,
                ),
            ],
        )

    def test_enter_without_command_uses_machinectl_shell(self) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
            host_authentication=False,
            desktop=False,
        )
        space = self.state_root / "work"
        space.mkdir(parents=True)
        priv._write_info(space, info)
        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(
                priv.pwd,
                "getpwnam",
                return_value=mock.Mock(pw_uid=1000, pw_name="alice"),
            ),
            mock.patch.object(
                priv.subprocess,
                "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0),
                    subprocess.CompletedProcess([], 0),
                ],
            ) as run,
        ):
            self.assertEqual(priv.enter("alice@work", []), 0)

        self.assertEqual(
            run.call_args_list[1].args[0][-2:],
            ["shell", "work"],
        )

    def test_enter_rejects_another_or_unconfigured_user(self) -> None:
        space = self.state_root / "ubuntu"
        space.mkdir(parents=True)
        self.info["permissions"]["system"]["host_authentication"] = False
        priv._write_info(space, self.info)
        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(
                priv.pwd,
                "getpwnam",
                return_value=mock.Mock(pw_uid=1001),
            ),
            mock.patch.object(priv.subprocess, "run") as run,
            self.assertRaises(core.SpacesError),
        ):
            priv.enter("alice@ubuntu", [])
        run.assert_not_called()

        with (
            mock.patch.dict(os.environ, {"PKEXEC_UID": "1000"}, clear=True),
            mock.patch.object(
                priv.pwd,
                "getpwnam",
                return_value=mock.Mock(pw_uid=1000),
            ),
            mock.patch.object(priv.subprocess, "run") as run,
            self.assertRaises(core.SpacesError),
        ):
            priv.enter("alice@ubuntu", [])
        run.assert_not_called()

    def test_enter_rejects_malformed_target_or_unknown_user(self) -> None:
        for target in ("alice", "@work", "alice@"):
            with (
                self.subTest(target=target),
                mock.patch.object(priv.pwd, "getpwnam") as getpwnam,
                mock.patch.object(priv.subprocess, "run") as run,
                self.assertRaises(core.SpacesError),
            ):
                priv.enter(target, [])
            getpwnam.assert_not_called()
            run.assert_not_called()

        with (
            mock.patch.object(
                priv.pwd,
                "getpwnam",
                side_effect=KeyError("alice"),
            ),
            mock.patch.object(priv.subprocess, "run") as run,
            self.assertRaises(core.SpacesError),
        ):
            priv.enter("alice@work", [])
        run.assert_not_called()

    def test_enter_parser_removes_argument_separator(self) -> None:
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(priv, "enter", return_value=42) as enter,
        ):
            self.assertEqual(
                priv.main(["enter", "alice@work", "--", "--help"]),
                42,
            )

        enter.assert_called_once_with("alice@work", ["--help"])

    def test_enter_parser_forwards_graphical_launch_environment(self) -> None:
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(
                priv, "_open_caller_pidfd", return_value=99
            ) as open_caller,
            mock.patch.object(priv.os, "close") as close,
            mock.patch.object(priv, "enter", return_value=42) as enter,
        ):
            self.assertEqual(
                priv.main(
                    [
                        "enter",
                        "--cwd=/home/alice/Projects/my project",
                        "--caller-pid=4321",
                        "--steam-app-id=1234",
                        "--launch-environment="
                        '{"DESKTOP_STARTUP_ID":"x11-id",'
                        '"XDG_ACTIVATION_TOKEN":"wayland-token"}',
                        "alice@work",
                        "--",
                        "/usr/bin/kate",
                    ]
                ),
                42,
            )

        enter.assert_called_once_with(
            "alice@work",
            ["/usr/bin/kate"],
            cwd="/home/alice/Projects/my project",
            launch_environment={
                "DESKTOP_STARTUP_ID": "x11-id",
                "XDG_ACTIVATION_TOKEN": "wayland-token",
            },
            steam_app_id="1234",
            caller_pidfd=99,
        )
        open_caller.assert_called_once_with("4321")
        close.assert_called_once_with(99)

    def test_caller_pidfd_requires_the_direct_parent(self) -> None:
        with (
            mock.patch.object(priv.os, "getppid", return_value=4321),
            mock.patch.object(priv.os, "pidfd_open", return_value=99) as open_pidfd,
        ):
            self.assertEqual(priv._open_caller_pidfd("4321"), 99)
        open_pidfd.assert_called_once_with(4321)

        for value in ("", "invalid", "0", "1", "4322"):
            with (
                self.subTest(value=value),
                mock.patch.object(priv.os, "getppid", return_value=4321),
                self.assertRaises(core.SpacesError),
            ):
                priv._open_caller_pidfd(value)

    def test_graphical_launch_environment_rejects_other_names(self) -> None:
        for name in ("DISPLAY", "SteamAppId", "SteamGameId"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(
                    core.SpacesError,
                    "Invalid graphical launch environment",
                ),
            ):
                priv._validate_launch_environment({name: "value"})

    def test_steam_application_id_validation(self) -> None:
        self.assertIsNone(priv._validate_steam_app_id(None))
        self.assertEqual(priv._validate_steam_app_id("1234"), 1234)
        self.assertEqual(priv._validate_steam_app_id(0xFFFFFFFF), 0xFFFFFFFF)
        for value in (True, "", "0", "-1", "12x", 0x100000000):
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(
                    core.SpacesError, "Invalid Steam application ID"
                ),
            ):
                priv._validate_steam_app_id(value)

    def test_enter_as_user_parser_rejects_launch_environment(self) -> None:
        with self.assertRaises(SystemExit):
            priv.build_parser().parse_args(
                [
                    "enter-as-user",
                    "--launch-environment={}",
                    "root",
                    "work",
                ]
            )

    def test_enter_parser_has_no_session_manifest_option(self) -> None:
        with self.assertRaises(SystemExit):
            priv.build_parser().parse_args(
                ["enter", "--session", "{}", "alice@work"]
            )

    def test_enter_reads_root_environment_file_and_uses_launcher(self) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
            host_authentication=False,
        )
        account = mock.Mock(
            pw_uid=1000,
            pw_gid=1000,
            pw_name="alice",
            pw_dir="/home/alice",
        )
        with (
            mock.patch.object(priv, "_caller_uid", return_value=1000),
            mock.patch.object(priv.pwd, "getpwnam", return_value=account),
            mock.patch.object(priv, "_space_info", return_value=info),
            mock.patch.object(
                priv,
                "_ensure_space_started",
                return_value=0,
            ),
            mock.patch.object(
                session,
                "desktop_environment",
                return_value={"DISPLAY": ":0"},
            ) as desktop_environment,
            mock.patch.object(session, "polkit_agent", return_value="/agent"),
            mock.patch.object(priv, "_space_directory", return_value=Path("/space")),
            mock.patch.object(priv, "_machine_shell", return_value=42) as shell,
        ):
            self.assertEqual(
                priv.enter(
                    "alice@work",
                    ["/usr/bin/kate"],
                    launch_environment={
                        "XDG_ACTIVATION_TOKEN": "wayland-token"
                    },
                    steam_app_id=1234,
                    cwd="/home/alice/Projects/my project",
                ),
                42,
            )

        desktop_environment.assert_called_once_with("work", 1000)
        shell.assert_called_once_with(
            "alice",
            "work",
            ["/usr/bin/kate"],
            environment={"DISPLAY": ":0"},
            launch_environment={
                "XDG_ACTIVATION_TOKEN": "wayland-token"
            },
            steam_app_id=1234,
            launcher=True,
            agent="/agent",
            cwd="/home/alice/Projects/my project",
        )

    def test_disabled_desktop_uses_launcher_without_environment(self) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
            host_authentication=False,
            desktop=False,
            credential_agents=False,
        )
        account = mock.Mock(
            pw_uid=1000,
            pw_name="alice",
        )
        with (
            mock.patch.object(priv, "_caller_uid", return_value=1000),
            mock.patch.object(priv.pwd, "getpwnam", return_value=account),
            mock.patch.object(priv, "_space_info", return_value=info),
            mock.patch.object(
                priv,
                "_ensure_space_started",
                return_value=0,
            ),
            mock.patch.object(session, "desktop_environment") as environment,
            mock.patch.object(
                priv,
                "_machine_shell",
                return_value=0,
            ) as shell,
        ):
            self.assertEqual(priv.enter("alice@work", []), 0)
        environment.assert_not_called()
        shell.assert_called_once_with("alice", "work", [])

    def test_credential_only_enter_injects_agent_without_gui_launcher(
        self,
    ) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/alice")),
            "basic",
            [],
            desktop=False,
            credential_agents=True,
        )
        account = mock.Mock(pw_uid=1000, pw_name="alice")
        forwarded = {
            "SSH_AUTH_SOCK": "/run/spaces/credentials/1000/ssh-agent"
        }
        with (
            mock.patch.object(priv, "_caller_uid", return_value=1000),
            mock.patch.object(priv.pwd, "getpwnam", return_value=account),
            mock.patch.object(priv, "_space_info", return_value=info),
            mock.patch.object(
                priv,
                "_ensure_space_started",
                return_value=0,
            ),
            mock.patch.object(
                session,
                "desktop_environment",
                return_value=forwarded,
            ),
            mock.patch.object(priv, "_machine_shell", return_value=0) as shell,
        ):
            self.assertEqual(priv.enter("alice@work", ["ssh", "host"]), 0)

        shell.assert_called_once_with(
            "alice",
            "work",
            ["ssh", "host"],
            environment=forwarded,
        )

    def test_machine_shell_runs_direct(self) -> None:
        self.mock_command_status(0)
        completed = subprocess.CompletedProcess([], 0)
        with mock.patch.object(
            priv.subprocess, "run", return_value=completed
        ) as run:
            self.assertEqual(
                priv._machine_shell("alice", "work", ["id", "-u"]),
                0,
            )

        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/machinectl",
                "--quiet",
                "--uid=alice",
                "--setenv=AT_SPI_BUS_ADDRESS=",
                "--",
                "shell",
                "work",
                *STATUS_WRAPPER,
                "/run/spaces-host/bin/spaces",
                "--direct",
                "--",
                "id",
                "-u",
            ],
        )

    def test_machine_shell_returns_guest_exit_status(self) -> None:
        home = self.state_root / "work" / "home"
        home.mkdir(parents=True)
        real_run = subprocess.run

        def run_machinectl(arguments, *, check):
            # Execute the actual reporting wrapper locally, replacing only
            # the guest mount path and native launcher.
            wrapper = arguments[arguments.index("shell") + 2:]
            wrapper[4] = str(home / Path(wrapper[4]).name)
            self.assertEqual(
                stat.S_IMODE(Path(wrapper[4]).stat().st_mode), 0o600
            )
            wrapper[5:] = wrapper[wrapper.index("--", 5) + 1:]
            result = real_run(wrapper, check=False, capture_output=True)
            self.assertEqual(result.stdout, b"command output")
            # machinectl itself returns success, irrespective of the command.
            return subprocess.CompletedProcess(arguments, 0)

        for status in (0, 1, 42, 127, 255):
            with (
                self.subTest(status=status),
                mock.patch.object(priv.subprocess, "run", side_effect=run_machinectl),
            ):
                self.assertEqual(
                    priv._machine_shell(
                        "root", "work",
                        ["/bin/sh", "-c", f"printf 'command output'; exit {status}"],
                    ),
                    status,
                )
                self.assertEqual(list(home.iterdir()), [])

    def test_machine_shell_handles_missing_or_invalid_guest_status(self) -> None:
        home = self.state_root / "work" / "home"
        home.mkdir(parents=True)

        for data, machine_status, expected in (
            (b"", 0, 1),
            (b"invalid\n", 0, 1),
            (b"256\n", 0, 1),
            (b"0000\n", 0, 1),
            (b"42\n", 7, 7),
        ):
            def run_machinectl(arguments, *, check):
                guest_path = arguments[arguments.index("spaces-enter") + 1]
                status_path = home / Path(guest_path).name
                status_path.write_bytes(data)
                return subprocess.CompletedProcess(arguments, machine_status)

            with (
                self.subTest(data=data, machine_status=machine_status),
                mock.patch.object(priv.subprocess, "run", side_effect=run_machinectl),
            ):
                self.assertEqual(
                    priv._machine_shell("root", "work", ["true"]),
                    expected,
                )
                self.assertEqual(list(home.iterdir()), [])

    def test_machine_shell_does_not_follow_replaced_status_path(self) -> None:
        home = self.state_root / "work" / "home"
        home.mkdir(parents=True)
        other = Path(self.temporary.name) / "other"
        other.write_bytes(b"99\n")

        def run_machinectl(arguments, *, check):
            guest_path = arguments[arguments.index("spaces-enter") + 1]
            status_path = home / Path(guest_path).name
            status_path.write_bytes(b"42\n")
            status_path.unlink()
            status_path.symlink_to(other)
            return subprocess.CompletedProcess(arguments, 0)

        with mock.patch.object(
            priv.subprocess, "run", side_effect=run_machinectl
        ):
            self.assertEqual(priv._machine_shell("root", "work", ["true"]), 42)
        self.assertEqual(other.read_bytes(), b"99\n")
        self.assertEqual(list(home.iterdir()), [])

    def test_machine_shell_preserves_cwd_with_direct_guest_execution(self) -> None:
        self.mock_command_status(0)
        cwd = "/home/alice/Projects/my project"
        for command in ([], ["./run", "--literal", "$HOME"]):
            with (
                self.subTest(command=command),
                mock.patch.object(
                    priv.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ) as run,
            ):
                self.assertEqual(
                    priv._machine_shell("alice", "work", command, cwd=cwd), 0
                )

            self.assertEqual(
                run.call_args.args[0],
                [
                    "/usr/bin/machinectl",
                    "--quiet",
                    "--uid=alice",
                    "--setenv=AT_SPI_BUS_ADDRESS=",
                    "--",
                    "shell",
                    "work",
                    *(STATUS_WRAPPER if command else []),
                    "/run/spaces-host/bin/spaces",
                    "--cwd",
                    cwd,
                    "--direct",
                    "--",
                    *command,
                ],
            )

    def test_machine_shell_translates_var_home_to_home(self) -> None:
        for host, guest in (
            ("/var/home", "/home"),
            ("/var/home/alice/Projects", "/home/alice/Projects"),
            ("/var/home-other/alice", "/var/home-other/alice"),
            ("/home/alice/Projects", "/home/alice/Projects"),
        ):
            with (
                self.subTest(host=host),
                mock.patch.object(
                    priv.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0),
                ) as run,
            ):
                self.assertEqual(
                    priv._machine_shell("alice", "work", [], cwd=host), 0
                )
                arguments = run.call_args.args[0]
                self.assertEqual(arguments[arguments.index("--cwd") + 1], guest)

    def test_machine_shell_stops_when_the_caller_exits(self) -> None:
        self.mock_command_status(0)
        real_popen = subprocess.Popen
        caller = real_popen(["/usr/bin/sleep", "0.1"])
        caller_pidfd = os.pidfd_open(caller.pid)
        machine = None

        def launch_machine(_command: list[str]) -> subprocess.Popen[bytes]:
            nonlocal machine
            machine = real_popen(["/usr/bin/sleep", "30"])
            return machine

        try:
            with mock.patch.object(
                priv.subprocess,
                "Popen",
                side_effect=launch_machine,
            ), mock.patch.object(
                priv.secrets, "token_hex", return_value="launch-token"
            ), mock.patch.object(
                priv.pwd,
                "getpwnam",
                return_value=mock.Mock(pw_uid=1000),
            ), mock.patch.object(priv, "_terminate_launch") as terminate:
                self.assertEqual(
                    priv._machine_shell(
                        "alice",
                        "work",
                        ["id", "-u"],
                        caller_pidfd=caller_pidfd,
                        launcher=True,
                    ),
                    128 + signal.SIGTERM,
                )
            terminate.assert_called_once_with("launch-token", 1000)
            assert machine is not None
            self.assertEqual(machine.returncode, -signal.SIGTERM)
        finally:
            os.close(caller_pidfd)
            caller.wait()
            if machine is not None and machine.poll() is None:
                machine.terminate()
                machine.wait()

    def test_machine_shell_terminates_steam_launch_if_both_pidfds_ready(self) -> None:
        self.mock_command_status(0)
        poller = mock.Mock()
        poller.poll.side_effect = [[], [(99, 1), (98, 1)]]
        machine = mock.Mock(pid=4321)
        machine.poll.return_value = 0
        with (
            mock.patch.object(priv.select, "poll", return_value=poller),
            mock.patch.object(priv.subprocess, "Popen", return_value=machine),
            mock.patch.object(priv.os, "pidfd_open", return_value=98),
            mock.patch.object(priv.os, "close"),
            mock.patch.object(priv.secrets, "token_hex", return_value="launch-token"),
            mock.patch.object(priv.pwd, "getpwnam", return_value=mock.Mock(pw_uid=1000)),
            mock.patch.object(priv, "_terminate_launch") as terminate,
        ):
            self.assertEqual(
                priv._machine_shell(
                    "alice", "work", ["id", "-u"],
                    caller_pidfd=99, steam_app_id=123, launcher=True,
                ),
                128 + signal.SIGTERM,
            )
        terminate.assert_called_once_with("launch-token", 1000)
        machine.terminate.assert_not_called()

    def test_machine_shell_terminates_steam_launch_if_machinectl_exits_first(self) -> None:
        self.mock_command_status(0)
        poller = mock.Mock()
        poller.poll.side_effect = [[], [(98, 1)]]
        machine = mock.Mock(pid=4321)
        machine.poll.return_value = -signal.SIGTERM
        with (
            mock.patch.object(priv.select, "poll", return_value=poller),
            mock.patch.object(priv.subprocess, "Popen", return_value=machine),
            mock.patch.object(priv.os, "pidfd_open", return_value=98),
            mock.patch.object(priv.os, "close"),
            mock.patch.object(priv.secrets, "token_hex", return_value="launch-token"),
            mock.patch.object(priv.pwd, "getpwnam", return_value=mock.Mock(pw_uid=1000)),
            mock.patch.object(priv, "_terminate_launch") as terminate,
        ):
            self.assertEqual(
                priv._machine_shell(
                    "alice", "work", ["id", "-u"],
                    caller_pidfd=99, steam_app_id=123, launcher=True,
                ),
                -signal.SIGTERM,
            )
        terminate.assert_called_once_with("launch-token", 1000)
        machine.terminate.assert_not_called()

    def test_terminate_launch_signals_only_the_matching_user_reaper(
        self,
    ) -> None:
        proc = Path(self.temporary.name) / "proc"
        matching = proc / "123"
        matching.mkdir(parents=True)
        (matching / "cmdline").write_bytes(
            b"/run/spaces-host/bin/spaces\0"
            b"--launch-id\0launch-token\0--\0application\0"
        )
        (matching / "status").write_text(
            "Name:\treaper\nUid:\t1000\t1000\t1000\t1000\n",
            encoding="utf-8",
        )
        wrong_user = proc / "124"
        wrong_user.mkdir()
        (wrong_user / "cmdline").write_bytes(
            (matching / "cmdline").read_bytes()
        )
        (wrong_user / "status").write_text(
            "Name:\treaper\nUid:\t1001\t1001\t1001\t1001\n",
            encoding="utf-8",
        )

        with (
            mock.patch.object(priv, "PROC_ROOT", proc),
            mock.patch.object(priv.os, "pidfd_open", side_effect=[23, 24]),
            mock.patch.object(priv.os, "close") as close,
            mock.patch.object(priv.signal, "pidfd_send_signal") as send,
        ):
            priv._terminate_launch("launch-token", 1000)

        send.assert_called_once()
        self.assertIn(send.call_args.args[0], {23, 24})
        self.assertEqual(send.call_args.args[1], signal.SIGTERM)
        self.assertEqual(close.call_args_list, [mock.call(23), mock.call(24)])

    def test_machine_shell_passes_file_environment_to_pam_command(self) -> None:
        self.mock_command_status(0)
        completed = subprocess.CompletedProcess([], 0)
        with mock.patch.object(
            priv.subprocess, "run", return_value=completed
        ) as run:
            self.assertEqual(
                priv._machine_shell(
                    "alice",
                    "work",
                    ["/usr/bin/code", "--reuse-window"],
                    environment={
                        "WAYLAND_DISPLAY": (
                            "/run/spaces/desktop/1000/wayland/wayland-0"
                        ),
                        "DISPLAY": ":0",
                        "XDG_DATA_DIRS": (
                            "/run/spaces/desktop/1000/open-data:"
                            "/usr/local/share:/usr/share"
                        ),
                    },
                    launcher=True,
                    agent="/usr/libexec/polkit-agent",
                    cwd="/home/alice/Projects/my project",
                ),
                0,
            )

        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/machinectl",
                "--quiet",
                "--uid=alice",
                "--setenv=AT_SPI_BUS_ADDRESS=",
                "--setenv=DISPLAY=:0",
                (
                    "--setenv=WAYLAND_DISPLAY="
                    "/run/spaces/desktop/1000/wayland/wayland-0"
                ),
                (
                    "--setenv=XDG_DATA_DIRS="
                    "/run/spaces/desktop/1000/open-data:"
                    "/usr/local/share:/usr/share"
                ),
                "--",
                "shell",
                "work",
                *STATUS_WRAPPER,
                "/run/spaces-host/bin/spaces",
                "--cwd",
                "/home/alice/Projects/my project",
                "--dbus-env",
                "AT_SPI_BUS_ADDRESS",
                "--dbus-env",
                "DISPLAY",
                "--dbus-env",
                "WAYLAND_DISPLAY",
                "--dbus-env-path",
                "XDG_DATA_DIRS",
                "--agent",
                "/usr/libexec/polkit-agent",
                "--",
                "/usr/bin/code",
                "--reuse-window",
            ],
        )

    def test_machine_shell_keeps_transient_launch_environment_scoped(
        self,
    ) -> None:
        self.mock_command_status(0)
        completed = subprocess.CompletedProcess([], 0)
        with mock.patch.object(
            priv.subprocess, "run", return_value=completed
        ) as run:
            self.assertEqual(
                priv._machine_shell(
                    "alice",
                    "work",
                    ["/usr/bin/kate"],
                    environment={"DISPLAY": ":0"},
                    launch_environment={
                        "DESKTOP_STARTUP_ID": "x11-id",
                        "XDG_ACTIVATION_TOKEN": "wayland-token",
                    },
                    steam_app_id=1234,
                    launcher=True,
                ),
                0,
            )

        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/machinectl",
                "--quiet",
                "--uid=alice",
                "--setenv=AT_SPI_BUS_ADDRESS=",
                "--setenv=DESKTOP_STARTUP_ID=x11-id",
                "--setenv=DISPLAY=:0",
                "--setenv=XDG_ACTIVATION_TOKEN=wayland-token",
                "--",
                "shell",
                "work",
                *STATUS_WRAPPER,
                "/run/spaces-host/bin/spaces",
                "--dbus-env",
                "AT_SPI_BUS_ADDRESS",
                "--dbus-env",
                "DISPLAY",
                "SteamLaunch",
                "AppId=1234",
                "--",
                "/usr/bin/kate",
            ],
        )

    def test_enter_as_user_checks_target_instead_of_privileged_caller(
        self,
    ) -> None:
        self.mock_command_status(42)
        space = self.state_root / "ubuntu"
        space.mkdir(parents=True)
        info = core.create_info(
            "ubuntu",
            {"id": "ubuntu", "version": "resolute"},
            core.Identity(1001, 1001, Path("/home/builder")),
            "basic",
            [],
            host_authentication=False,
        )
        priv._write_info(space, info)
        unavailable = subprocess.CompletedProcess([], 1)
        started = subprocess.CompletedProcess([], 0)
        entered = subprocess.CompletedProcess([], 0)
        with (
            mock.patch.object(
                priv.pwd,
                "getpwnam",
                return_value=mock.Mock(pw_uid=1001),
            ) as getpwnam,
            mock.patch.object(
                priv,
                "_caller_uid",
                side_effect=AssertionError("caller UID must not be checked"),
            ),
            mock.patch.object(
                priv.subprocess,
                "run",
                side_effect=[unavailable, started, entered],
            ) as run,
        ):
            self.assertEqual(
                priv.enter_as_user(
                    "builder",
                    "ubuntu",
                    ["id", "-u"],
                    cwd="/home/alice/Projects",
                ),
                42,
        )

        getpwnam.assert_called_once_with("builder")
        self.assertEqual(
            run.call_args_list,
            [
                mock.call(
                    ["/usr/bin/machinectl", "--quiet", "show", "ubuntu"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ),
                mock.call(
                    [
                        "/usr/bin/systemctl",
                        "start",
                        "spaces@ubuntu.service",
                    ],
                    check=False,
                ),
                mock.call(
                    [
                        "/usr/bin/machinectl",
                        "--quiet",
                        "--uid=builder",
                        "--setenv=AT_SPI_BUS_ADDRESS=",
                        "--",
                        "shell",
                        "ubuntu",
                        *STATUS_WRAPPER,
                        "/run/spaces-host/bin/spaces",
                        "--cwd",
                        "/home/alice/Projects",
                        "--direct",
                        "--",
                        "id",
                        "-u",
                    ],
                    check=False,
                ),
            ],
        )

    def test_enter_as_user_rejects_unconfigured_target(self) -> None:
        with (
            mock.patch.object(priv, "_space_info", return_value=self.info),
            mock.patch.object(
                priv.pwd,
                "getpwnam",
                return_value=mock.Mock(pw_uid=1001),
            ),
            mock.patch.object(priv, "_ensure_space_started") as start,
            self.assertRaisesRegex(
                core.SpacesError,
                "User 'builder' is not configured",
            ),
        ):
            priv.enter_as_user("builder", "ubuntu", [])

        start.assert_not_called()

    def test_enter_as_user_rejects_unknown_host_target(self) -> None:
        with (
            mock.patch.object(priv, "_space_info", return_value=self.info),
            mock.patch.object(priv.pwd, "getpwnam", side_effect=KeyError),
            mock.patch.object(priv, "_ensure_space_started") as start,
            self.assertRaisesRegex(
                core.SpacesError,
                "Host user 'builder' does not exist",
            ),
        ):
            priv.enter_as_user("builder", "ubuntu", [])

        start.assert_not_called()

    def test_enter_as_root_does_not_depend_on_guest_authentication_agent(
        self,
    ) -> None:
        self.mock_command_status(42)
        space = self.state_root / "ubuntu"
        space.mkdir(parents=True)
        priv._write_info(space, self.info)
        available = subprocess.CompletedProcess([], 0)
        entered = subprocess.CompletedProcess([], 0)
        with (
            mock.patch.object(
                priv.subprocess,
                "run",
                side_effect=[available, entered],
            ) as run,
            mock.patch.object(priv.pwd, "getpwnam") as getpwnam,
        ):
            self.assertEqual(
                priv.enter_as_user(
                    "root",
                    "ubuntu",
                    ["apt-get", "install", "polkitd"],
                ),
                42,
            )

        getpwnam.assert_not_called()
        self.assertEqual(
            run.call_args_list[1],
            mock.call(
                [
                    "/usr/bin/machinectl",
                    "--quiet",
                    "--uid=root",
                    "--setenv=AT_SPI_BUS_ADDRESS=",
                    "--",
                    "shell",
                    "ubuntu",
                    *STATUS_WRAPPER,
                    "/run/spaces-host/bin/spaces",
                    "--direct",
                    "--",
                    "apt-get",
                    "install",
                    "polkitd",
                ],
                check=False,
            ),
        )

    def test_enter_as_user_rejects_unsafe_user_name(self) -> None:
        for user_name in ("", ".", "..", "../root", "bad:name", "bad\nname"):
            with (
                self.subTest(user_name=user_name),
                mock.patch.object(priv.subprocess, "run") as run,
                self.assertRaises(core.SpacesError),
            ):
                priv.enter_as_user(user_name, "ubuntu", [])
            run.assert_not_called()

    def test_enter_as_user_parser_removes_argument_separator(self) -> None:
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(
                priv,
                "enter_as_user",
                return_value=42,
            ) as enter_as_user,
        ):
            self.assertEqual(
                priv.main(
                    [
                        "enter-as-user",
                        "--cwd=/home/alice/Projects/my project",
                        "root",
                        "work",
                        "--",
                        "--help",
                    ]
                ),
                42,
            )

        enter_as_user.assert_called_once_with(
            "root",
            "work",
            ["--help"],
            cwd="/home/alice/Projects/my project",
        )

    def test_launch_return_code_is_propagated(self) -> None:
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(priv, "launch", return_value=42) as launch,
        ):
            self.assertEqual(priv.main(["launch", "work"]), 42)

        launch.assert_called_once_with("work")

    def test_launch_rejects_invalid_name(self) -> None:
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(priv, "print") as print_output,
        ):
            self.assertEqual(priv.main(["launch", "../work"]), 1)

        print_output.assert_called_once_with(
            mock.ANY,
            file=priv.sys.stderr,
        )

    def test_launch_os_error_is_reported(self) -> None:
        with (
            mock.patch.object(priv.os, "geteuid", return_value=0),
            mock.patch.object(priv, "launch", side_effect=OSError("missing")),
            mock.patch.object(priv, "print") as print_output,
        ):
            self.assertEqual(priv.main(["launch", "work"]), 1)

        print_output.assert_called_once_with(
            "spaces.priv: missing",
            file=priv.sys.stderr,
        )

    def test_creation_rejects_another_uid(self) -> None:
        info = core.create_info(
            "work",
            {"id": "custom"},
            core.Identity(1000, 1000, Path("/home/user")),
            "basic",
            [],
        )
        with self.assertRaises(core.SpacesError):
            priv.create(info)

    def test_rootfs_with_mount_is_not_removed(self) -> None:
        rootfs = self.state_root / "ubuntu" / "rootfs"
        rootfs.mkdir(parents=True)
        mountinfo = (
            f"1 0 0:1 / {rootfs}/proc rw - proc proc rw\n"
        )
        with (
            mock.patch.object(Path, "read_text", return_value=mountinfo),
            self.assertRaises(core.SpacesError),
        ):
            priv._remove_rootfs(rootfs)

    def test_priv_module_does_not_import_textual_or_rich(self) -> None:
        path = Path(priv.__file__)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".", 1)[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".", 1)[0])
        self.assertTrue({"textual", "rich"}.isdisjoint(imports))


if __name__ == "__main__":
    unittest.main()
