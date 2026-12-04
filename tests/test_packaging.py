from __future__ import annotations

import base64
import configparser
import shutil
import subprocess
import tempfile
import tomllib
import unittest
import xml.etree.ElementTree as ElementTree
from pathlib import Path

from PIL import Image, ImageChops


ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    def test_git_spec_tracks_checkout_without_changing_release_spec(self) -> None:
        release_spec = (ROOT / "spaces.spec").read_text(encoding="utf-8")
        git_spec = (ROOT / "spaces-git.spec").read_text(encoding="utf-8")

        self.assertIn("Version:        0.0.1", release_spec)
        self.assertNotIn("%global commit", release_spec)
        self.assertIn("%global commit %(git rev-parse --verify HEAD)", git_spec)
        self.assertIn("%global shortcommit", git_spec)
        self.assertIn("%global gitversion", git_spec)
        self.assertIn("Version:        %{gitversion}", git_spec)
        self.assertIn(
            "Source:         %{url}/archive/%{commit}/"
            "%{name}-%{commit}.tar.gz",
            git_spec,
        )
        self.assertIn("%autosetup -n %{name}-%{commit}", git_spec)
        for spec in (release_spec, git_spec):
            self.assertIn(
                "Requires:       %{name}-selinux",
                spec,
            )
            self.assertNotIn(
                "%{name}-selinux = %{version}-%{release}",
                spec,
            )
            self.assertIn("%package selinux", spec)
            self.assertIn("BuildArch:      noarch", spec)
            self.assertIn("Requires:       container-selinux", spec)
            self.assertIn("Requires:       selinux-policy-targeted", spec)
            self.assertIn("%description selinux", spec)

            main_post = spec.split("%post\n", 1)[1].split("%preun", 1)[0]
            self.assertNotIn("%selinux_modules_install", main_post)
            policy_post = spec.split("%post selinux\n", 1)[1].split(
                "%postun selinux",
                1,
            )[0]
            self.assertIn("%selinux_modules_install", policy_post)

            main_files = spec.split("%files\n", 1)[1].split(
                "%files selinux",
                1,
            )[0]
            self.assertNotIn("selinux/packages/spaces.pp", main_files)
            self.assertIn("%dir %{_localstatedir}/lib/spaces", main_files)
            self.assertIn(
                "%{buildroot}%{_localstatedir}/lib/spaces",
                spec,
            )
            policy_files = spec.split("%files selinux\n", 1)[1]
            self.assertIn("selinux/packages/spaces.pp", policy_files)

    def test_console_scripts_and_package_data(self) -> None:
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        scripts = project["project"]["entry-points"]["console_scripts"]
        self.assertEqual(scripts["spaces"], "spaces.__main__:main")
        self.assertEqual(scripts["spaces.priv"], "spaces.priv:main")
        package_data = project["tool"]["setuptools"]["package-data"]["spaces"]
        self.assertIn("Pillow>=11.0", project["project"]["dependencies"])
        self.assertNotIn("distro/*.toml", package_data)
        for distribution in ("arch", "fedora", "kali", "ubuntu"):
            self.assertTrue(
                (
                    ROOT / "src" / "spaces" / "distro" / f"{distribution}.py"
                ).is_file()
            )
        self.assertFalse(
            (ROOT / "src" / "spaces" / "distro" / "ubuntu.toml").exists()
        )
        self.assertTrue((ROOT / "src" / "spaces" / "auth.py").is_file())
        self.assertFalse((ROOT / "src" / "spaces" / "auth").exists())
        core_source = (ROOT / "src" / "spaces" / "core.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("ubuntu", core_source.casefold())

    def test_systemd_templates_launch_unescaped_space_name(self) -> None:
        service = ROOT / "data" / "spaces@.service"
        unit = configparser.ConfigParser(interpolation=None, strict=False)
        unit.read(service, encoding="utf-8")

        self.assertEqual(unit["Service"]["Type"], "notify")
        self.assertEqual(unit["Service"]["NotifyAccess"], "all")
        self.assertEqual(unit["Service"]["Delegate"], "yes")
        self.assertEqual(unit["Service"]["DelegateSubgroup"], "supervisor")
        self.assertEqual(unit["Service"]["KillMode"], "mixed")
        self.assertEqual(unit["Service"]["SyslogIdentifier"], "spaces-%I")
        self.assertEqual(unit["Service"]["DevicePolicy"], "closed")
        service_text = service.read_text(encoding="utf-8")
        self.assertIn("DeviceAllow=/dev/net/tun rwm", service_text)
        self.assertIn("DeviceAllow=char-pts rw", service_text)
        self.assertIn("DeviceAllow=/dev/fuse rwm", service_text)
        self.assertEqual(
            unit["Service"]["Environment"],
            "PYTHONDONTWRITEBYTECODE=1",
        )
        self.assertEqual(
            unit["Service"]["ExecStart"],
            "/usr/bin/spaces.priv launch %I",
        )
        self.assertNotIn("ExecStartPost", unit["Service"])
        self.assertEqual(unit["Install"]["WantedBy"], "multi-user.target")

        project = tomllib.loads(
            (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        data_files = project["tool"]["setuptools"]["data-files"]
        self.assertEqual(
            data_files["lib/systemd/system"],
            ["data/spaces@.service"],
        )

        user_service = ROOT / "data" / "systemd" / "user" / "spaces@.service"
        user_unit = configparser.ConfigParser(
            interpolation=None,
            strict=False,
        )
        user_unit.read(user_service, encoding="utf-8")
        self.assertEqual(
            user_unit["Unit"]["ConditionPathExists"],
            "/var/lib/spaces/%I/info.json",
        )
        self.assertEqual(user_unit["Service"]["Type"], "oneshot")
        self.assertEqual(
            user_unit["Service"]["ExecStart"],
            "/usr/bin/spaces start %I",
        )
        self.assertNotIn("pkexec", user_unit["Service"]["ExecStart"])
        self.assertNotIn("RemainAfterExit", user_unit["Service"])
        self.assertEqual(
            user_unit["Install"]["WantedBy"],
            "default.target",
        )
        self.assertEqual(
            data_files["lib/systemd/user"],
            ["data/systemd/user/spaces@.service",
             "data/systemd/user/spaces-scu-host.service",
             "data/systemd/user/spaces-scu-host.socket"],
        )

        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("include data/spaces@.service", manifest)
        self.assertIn(
            "include data/systemd/user/spaces@.service",
            manifest,
        )

        spec = (ROOT / "spaces.spec").read_text(encoding="utf-8")
        self.assertIn("%{_unitdir}/spaces@.service", spec)
        self.assertIn("%{_userunitdir}/spaces@.service", spec)
        self.assertIn("%dir %{_sysconfdir}/spaces", spec)
        self.assertIn("%systemd_post spaces@.service", spec)
        self.assertIn("%systemd_preun spaces@.service", spec)
        self.assertIn("%systemd_postun_with_restart spaces@.service", spec)
        self.assertIn("%systemd_user_post spaces@.service", spec)
        self.assertIn("%systemd_user_preun spaces@.service", spec)
        self.assertIn(
            "%systemd_user_postun_with_restart spaces@.service",
            spec,
        )
        self.assertIn("Requires:       systemd\n", spec)
        self.assertIn("Requires:       systemd-container\n", spec)
        self.assertIn("Requires:       container-selinux\n", spec)
        self.assertIn("BuildRequires:  container-selinux\n", spec)
        self.assertIn(
            "restorecon -RF %{_bindir}/spaces.priv "
            "%{_localstatedir}/lib/spaces",
            spec,
        )
        self.assertIn("%{_localstatedir}/cache/spaces", spec)
        self.assertEqual(
            spec.count(
                "restorecon -F /home/*/.ssh/config /root/.ssh/config"
            ),
            2,
        )
        self.assertIn(
            "%{_prefix}/local/share/applications/spaces-icons",
            spec,
        )
        self.assertIn(
            "/usr/lib/spaces/guest %{_datadir}/spaces/portal "
            "%{_rundir}/spaces",
            spec,
        )
        self.assertIn("selinux/spaces.pp", spec)
        self.assertTrue((ROOT / "selinux" / "spaces.te").is_file())
        self.assertTrue((ROOT / "selinux" / "spaces.fc").is_file())
        self.assertTrue((ROOT / "selinux" / "spaces.if").is_file())
        type_enforcement = (ROOT / "selinux" / "spaces.te").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "allow spaces_t spaces_file_t:{ file dir } mounton;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_t spaces_file_t:filesystem "
            "{ mount remount unmount };",
            type_enforcement,
        )
        self.assertIn(
            "allow systemd_machined_t spaces_file_t:{ file dir } mounton;",
            type_enforcement,
        )
        self.assertIn(
            "allow systemd_machined_t "
            "spaces_apifs_file_t:{ file dir } mounton;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t ssh_home_config_t:file {",
            type_enforcement,
        )
        self.assertIn(
            "allow ssh_t ssh_home_config_t:file manage_file_perms;",
            type_enforcement,
        )
        self.assertNotIn(
            "allow spaces_container_t ssh_home_t:file",
            type_enforcement,
        )
        self.assertIn(
            "create_dirs_pattern(\n"
            "\tsystemd_machined_t,\n"
            "\tspaces_apifs_file_t,\n"
            "\tspaces_apifs_file_t\n"
            ")",
            type_enforcement,
        )
        self.assertIn(
            "create_files_pattern(\n"
            "\tsystemd_machined_t,\n"
            "\tspaces_apifs_file_t,\n"
            "\tspaces_apifs_file_t\n"
            ")",
            type_enforcement,
        )
        self.assertIn(
            "allow systemd_machined_t user_home_type:file getattr;",
            type_enforcement,
        )
        self.assertIn(
            "allow systemd_machined_t "
            "spaces_var_run_t:{ dir file sock_file } getattr;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t tmpfs_t:file mounton;",
            type_enforcement,
        )
        self.assertIn(
            "domain_obj_id_change_exemption(spaces_t)",
            type_enforcement,
        )
        self.assertIn(
            "dev_mounton_all_device_nodes(spaces_t)",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t cgroup_t:filesystem mount;",
            type_enforcement,
        )
        self.assertIn(
            "dev_mount_sysfs_fs(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "dev_unmount_sysfs_fs(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "term_mount_pty_fs(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t devpts_t:chr_file "
            "{ mounton open setattr };",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t hugetlbfs_t:filesystem "
            "{ mount remount unmount };",
            type_enforcement,
        )
        self.assertIn(
            "manage_dirs_pattern("
            "spaces_container_t, hugetlbfs_t, hugetlbfs_t)",
            type_enforcement,
        )
        self.assertIn(
            "manage_files_pattern("
            "spaces_container_t, hugetlbfs_t, hugetlbfs_t)",
            type_enforcement,
        )
        self.assertIn(
            "manage_dirs_pattern(\n"
            "\tspaces_container_t,\n"
            "\tcontainer_runtime_tmpfs_t,\n"
            "\tcontainer_runtime_tmpfs_t\n"
            ")",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t fixed_disk_device_t:blk_file "
            "rw_blk_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t device_t:chr_file "
            "rw_chr_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t device_t:chr_file map;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t hsa_device_t:chr_file "
            "rw_chr_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t hsa_device_t:chr_file map;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t xserver_misc_device_t:chr_file "
            "rw_chr_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t xserver_misc_device_t:chr_file map;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t lvm_control_t:chr_file "
            "rw_chr_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t sound_device_t:chr_file "
            "rw_chr_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t cpu_device_t:chr_file "
            "{ open read };",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t tun_tap_device_t:chr_file "
            "rw_chr_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t vhost_device_t:chr_file "
            "rw_chr_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t user_tty_device_t:chr_file {\n"
            "\topen watch watch_reads\n"
            "};",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t fonts_t:dir "
            "{ watch watch_reads };",
            type_enforcement,
        )
        self.assertIn(
            "dontaudit spaces_container_t proc_security_t:file write;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t rpc_pipefs_t:filesystem mount;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t mtrr_device_t:file "
            "{ mounton write };",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t tmpfs_t:file { execute execmod };",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t spaces_file_t:file execmod;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t user_home_t:file execmod;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t tmpfs_t:{ dir file } relabelfrom;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t tmpfs_t:chr_file relabelfrom;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t tmpfs_t:lnk_file relabelfrom;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_t spaces_container_t:process setrlimit;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t spaces_var_run_t:dir "
            "list_dir_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t spaces_var_run_t:dir watch;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t spaces_var_run_t:file map;",
            type_enforcement,
        )
        file_contexts = (ROOT / "selinux" / "spaces.fc").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            "/usr/local/share/applications/"
            "spaces-[a-z0-9_-]+-v[0-9]+-.*\\.desktop",
            file_contexts,
        )
        self.assertIn(
            "/usr/local/share/applications/spaces-icons(/.*)?",
            file_contexts,
        )
        self.assertIn("/var/cache/spaces(/.*)?", file_contexts)
        self.assertIn(
            'files_var_filetrans(spaces_t, spaces_file_t, dir, "spaces")',
            type_enforcement,
        )
        self.assertIn(
            "seutil_run_setfiles(spaces_t, system_r)",
            type_enforcement,
        )
        self.assertIn(
            "type_transition spaces_t usr_t:file spaces_shortcut_t;",
            type_enforcement,
        )
        self.assertIn(
            'type_transition spaces_t usr_t:dir spaces_shortcut_t '
            '"spaces-icons";',
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_t usr_t:dir {\n"
            "\tadd_name create list_dir_perms remove_name rmdir write\n"
            "};",
            type_enforcement,
        )
        self.assertIn(
            "/usr/lib/spaces/guest(/.*)?",
            file_contexts,
        )
        self.assertIn(
            "/usr/share/spaces/portal(/.*)?",
            file_contexts,
        )
        self.assertIn(
            "HOME_DIR/\\.ssh/config",
            file_contexts,
        )
        self.assertIn(
            "/root/\\.ssh/config",
            file_contexts,
        )
        self.assertIn(
            "allow spaces_container_t spaces_file_t:dir "
            "{ watch watch_reads };",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t spaces_apifs_file_t:dir "
            "{ watch watch_reads };",
            type_enforcement,
        )
        self.assertIn(
            "userdom_write_user_tmp_sockets(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "spaces_container_t,\n\t\tgpg_agent_tmp_t,\n"
            "\t\tgpg_agent_tmp_t,\n\t\tgpg_agent_t",
            type_enforcement,
        )
        self.assertIn("attribute ssh_agent_type;", type_enforcement)
        self.assertIn(
            "spaces_container_t,\n\t\tssh_agent_tmp_t,\n"
            "\t\tssh_agent_tmp_t,\n\t\tssh_agent_type",
            type_enforcement,
        )
        self.assertIn(
            "dbus_connect_session_bus(spaces_t)",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_t userdomain:system start;",
            type_enforcement,
        )
        self.assertIn(
            "unconfined_use_fds(spaces_t)",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_t unconfined_t:unix_stream_socket "
            "rw_stream_socket_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t unconfined_t:unix_stream_socket\n"
            "\t\trw_stream_socket_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_t spaces_container_t:fd use;",
            type_enforcement,
        )
        self.assertIn(
            "rtkit_daemon_dbus_chat(spaces_t)",
            type_enforcement,
        )
        self.assertIn(
            "rtkit_scheduled(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t user_tmp_t:file write;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t user_tmp_t:file map;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t config_home_t:file read_file_perms;",
            type_enforcement,
        )
        self.assertIn(
            "read_files_pattern(\n"
            "\tspaces_container_t,\n"
            "\tspaces_var_run_t,\n"
            "\tspaces_var_run_t\n"
            ")",
            type_enforcement,
        )
        self.assertIn(
            "xserver_stream_connect(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "unconfined_stream_connect(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "unconfined_use_fds(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "dev_rw_dma_dev(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "kernel_io_uring_use(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "userdom_manage_user_home_content(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "userdom_exec_user_home_content_files(spaces_container_t)",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_t mnt_t:dir { add_name create setattr write };",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t { mnt_t removable_t unlabeled_t }:dir "
            "manage_dir_perms;",
            type_enforcement,
        )
        self.assertIn(
            "allow spaces_container_t { mnt_t removable_t unlabeled_t }:file",
            type_enforcement,
        )
        self.assertIn(
            "allow systemd_machined_t { mnt_t removable_t unlabeled_t }:dir",
            type_enforcement,
        )
        self.assertIn(
            "allow systemd_machined_t tmpfs_t:sock_file mounton;",
            type_enforcement,
        )
        self.assertIn(
            "dbus_write_session_tmp_sock_files(spaces_t)",
            type_enforcement,
        )
        self.assertIn(
            "dbus_session_bus_client(spaces_t)",
            type_enforcement,
        )

    def test_polkit_policy_scopes_authorization_by_operation(self) -> None:
        policy = ROOT / "data" / "org.anatase.spaces.policy"
        root = ElementTree.parse(policy).getroot()
        actions = {
            action.attrib["id"]: action for action in root.findall("./action")
        }
        expected = {
            "org.anatase.spaces.create": ("create", "auth_admin"),
            "org.anatase.spaces.configure": ("configure", "auth_admin"),
            "org.anatase.spaces.delete": ("delete", "auth_admin"),
            "org.anatase.spaces.cp": ("cp", "auth_admin"),
            "org.anatase.spaces.start": ("start", "yes"),
            "org.anatase.spaces.enter": ("enter", "yes"),
            "org.anatase.spaces.enter-as-user": (
                "enter-as-user",
                "auth_admin",
            ),
        }
        self.assertEqual(set(actions), set(expected))
        for action_id, (operation, authorization) in expected.items():
            action = actions[action_id]
            defaults = action.find("./defaults")
            self.assertIsNotNone(defaults)
            self.assertEqual(
                [child.text for child in defaults],
                [authorization, authorization, authorization],
            )
            annotations = {
                item.attrib["key"]: item.text
                for item in action.findall("./annotate")
            }
            self.assertEqual(
                annotations,
                {
                    "org.freedesktop.policykit.exec.path": (
                        "/usr/bin/spaces.priv"
                    ),
                    "org.freedesktop.policykit.exec.argv1": operation,
                },
            )

    def test_pkgbuild_uses_current_checkout(self) -> None:
        pkgbuild = (ROOT / "pkg" / "PKGBUILD").read_text(encoding="utf-8")
        self.assertIn("${_rankmirrors_commit}/src/rankmirrors.sh.in", pkgbuild)
        self.assertIn('_project_dir="$PWD/.."', pkgbuild)
        self.assertNotIn("archive/refs/tags", pkgbuild)
        self.assertIn("arch=('x86_64' 'aarch64')", pkgbuild)
        self.assertIn("make -C native", pkgbuild)
        self.assertIn(
            'data/pam/spaces.system-auth "$pkgdir/etc/pam.d/spaces"',
            pkgbuild,
        )
        self.assertIn("'python-textual'", pkgbuild)
        self.assertIn("'python-pillow'", pkgbuild)
        self.assertIn("'librsvg'", pkgbuild)
        self.assertNotIn("'ubuntu-keyring'", pkgbuild)
        self.assertIn("'debootstrap'", pkgbuild)
        self.assertIn("'dnf5'", pkgbuild)
        self.assertIn("if [[ $CARCH == x86_64 ]]", pkgbuild)
        self.assertIn("depends+=('arch-install-scripts')", pkgbuild)
        self.assertIn("'systemd'", pkgbuild)
        self.assertIn(
            "/usr/bin/python -m unittest discover -s tests -v", pkgbuild
        )

    def test_distribution_launchers_are_packaged(self) -> None:
        spec = (ROOT / "spaces.spec").read_text(encoding="utf-8")
        pkgbuild = (ROOT / "pkg" / "PKGBUILD").read_text(encoding="utf-8")
        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn("recursive-include data/applications *.desktop", manifest)
        self.assertIn("recursive-include data/icons *.png", manifest)
        self.assertIn(
            "%{_datadir}/applications/spaces-*.desktop",
            spec,
        )
        self.assertIn(
            "%{_datadir}/icons/hicolor/256x256/apps/spaces-*.png",
            spec,
        )
        self.assertIn(
            "data/applications/spaces-${distro}.desktop",
            spec,
        )
        self.assertIn(
            "data/icons/hicolor/256x256/apps/spaces-${distro}.png",
            spec,
        )
        self.assertIn(
            "data/applications/spaces-$distro.desktop",
            pkgbuild,
        )
        self.assertIn(
            "data/icons/hicolor/256x256/apps/spaces-$distro.png",
            pkgbuild,
        )
        self.assertIn("local distros=(fedora ubuntu)", pkgbuild)
        self.assertIn("data/icons/hicolor/256x256/apps/spaces-kali.png", pkgbuild)
        self.assertIn('distros=(arch "${distros[@]}")', pkgbuild)
        for rpm_spec in (spec, (ROOT / "spaces-git.spec").read_text()):
            self.assertIn("%ifarch x86_64", rpm_spec)
            self.assertIn('distros="fedora ubuntu"', rpm_spec)
            self.assertIn("data/icons/hicolor/256x256/apps/spaces-kali.png", rpm_spec)
            self.assertIn('distros="arch ${distros}"', rpm_spec)

        expected_names = {
            "arch": "Space (Arch)",
            "fedora": "Space (Fedora)",
            "ubuntu": "Space (Ubuntu)",
        }
        for distribution, name in expected_names.items():
            desktop_path = (
                ROOT
                / "data"
                / "applications"
                / f"spaces-{distribution}.desktop"
            )
            desktop = configparser.ConfigParser(interpolation=None)
            desktop.read(desktop_path, encoding="utf-8")
            entry = desktop["Desktop Entry"]
            self.assertEqual(entry["Type"], "Application")
            self.assertEqual(entry["Name"], name)
            self.assertEqual(entry["TryExec"], "/usr/bin/spaces")
            self.assertEqual(
                entry["Exec"],
                f"/usr/bin/spaces enter {distribution}",
            )
            self.assertEqual(entry["Icon"], f"spaces-{distribution}")
            self.assertTrue(entry.getboolean("Terminal"))
            self.assertEqual(entry["Categories"], "Development;")

        self.assertFalse((ROOT / "data/applications/spaces-kali.desktop").exists())
        icon_hashes: set[bytes] = set()
        for distribution in (*expected_names, "kali"):
            icon_path = (
                ROOT
                / "data"
                / "icons"
                / "hicolor"
                / "256x256"
                / "apps"
                / f"spaces-{distribution}.png"
            )
            distribution_path = (
                ROOT / "art" / "distros" / f"{distribution}.png"
            )
            with (
                Image.open(icon_path) as icon_source,
                Image.open(distribution_path) as distribution_source,
            ):
                self.assertEqual(icon_source.mode, "RGBA")
                icon = icon_source.convert("RGBA")
                distribution_icon = distribution_source.convert("RGBA")
            self.assertEqual(icon.size, (256, 256))
            self.assertEqual(icon.getpixel((0, 0))[3], 0)
            self.assertEqual(icon.getpixel((255, 255))[3], 0)

            expected_distribution = Image.new("RGBA", icon.size)
            expected_distribution.alpha_composite(
                distribution_icon,
                (
                    (icon.width - distribution_icon.width) // 2,
                    (icon.height - distribution_icon.height) // 2,
                ),
            )
            difference = ImageChops.difference(icon, expected_distribution)
            badge_bounds = difference.getbbox()
            self.assertIsNotNone(badge_bounds)
            assert badge_bounds is not None
            self.assertGreaterEqual(badge_bounds[0], 146)
            self.assertGreaterEqual(badge_bounds[1], 146)
            icon_hashes.add(icon.tobytes())
        self.assertEqual(len(icon_hashes), len(expected_names) + 1)

    def test_native_authentication_assets_are_packaged_per_architecture(
        self,
    ) -> None:
        spec = (ROOT / "spaces.spec").read_text(encoding="utf-8")
        main_package = spec.split("%package selinux", 1)[0]
        self.assertIn("ExclusiveArch:  x86_64 aarch64", spec)
        self.assertNotIn("BuildArch:      noarch", main_package)
        self.assertIn("%make_build -C native", spec)
        self.assertIn("%{_sysconfdir}/pam.d/spaces", spec)
        self.assertIn("%{_datadir}/spaces/pam/spaces.ubuntu", spec)
        self.assertIn("%{_datadir}/spaces/pam/spaces.kali", spec)
        self.assertIn("Requires:       dnf5", spec)
        self.assertIn("Requires:       debootstrap", spec)
        self.assertNotIn("ubuntu-keyring", spec)
        arch_dependency = (
            "%ifarch x86_64\n"
            "Requires:       arch-install-scripts\n"
            "%endif"
        )
        self.assertIn(arch_dependency, spec)

        makefile = (ROOT / "native" / "Makefile").read_text(encoding="utf-8")
        self.assertIn("install: check-guest-abi", makefile)
        self.assertIn("check_guest_abi.py", makefile)
        for name in (
            "pam_spaces.so",
            "spaces-portal",
            "spaces-open",
            "spaces-broker",
            "spaces-secret-helper",
            "spaces-pam",
            "spaces",
        ):
            self.assertIn(name, makefile)
        self.assertNotIn("spaces-polkit", makefile)
        self.assertNotIn("polkit-agent-1", spec)
        self.assertIn(
            "/usr/lib/spaces/guest/spaces",
            spec,
        )
        self.assertIn("/usr/lib/spaces/guest/spaces-portal", spec)
        self.assertIn("/usr/lib/spaces/guest/spaces-open", spec)
        self.assertIn("/usr/lib/spaces/spaces-broker", spec)
        for filename in ("spaces.spec", "spaces-git.spec"):
            computer_spec = (ROOT / filename).read_text(encoding="utf-8")
            self.assertIn("/usr/lib/spaces/guest/scu", computer_spec)
            self.assertIn("/usr/lib/spaces/scu-host", computer_spec)
            self.assertIn("%{_datadir}/applications/org.anatase.spaces.scu.desktop", computer_spec)
            self.assertNotIn("pkgconfig(libpipewire-0.3)", computer_spec)
            self.assertIn("Recommends:     libkscreen", computer_spec)
            self.assertIn("Recommends:     krfb", computer_spec)
            self.assertNotIn("Requires:       libkscreen", computer_spec)
            self.assertNotIn("Requires:       krfb", computer_spec)
        identity = configparser.ConfigParser(interpolation=None)
        identity.read(ROOT / "data/applications/org.anatase.spaces.scu.desktop")
        self.assertEqual(identity["Desktop Entry"]["Exec"], "/usr/lib/spaces/scu-host")
        self.assertEqual(identity["Desktop Entry"]["X-KDE-DBUS-Restricted-Interfaces"], "org.kde.KWin.ScreenShot2")
        self.assertTrue(identity["Desktop Entry"].getboolean("NoDisplay"))
        self.assertIn(
            "/usr/lib/spaces/guest/spaces-secret-helper", spec
        )
        self.assertIn("Requires:       glib2", spec)
        self.assertIn("Requires:       dconf", spec)
        self.assertIn("Requires:       xdg-dbus-proxy", spec)
        self.assertIn("Requires:       python3-pillow", spec)
        self.assertIn("Requires:       librsvg2-tools", spec)
        self.assertIn("BuildRequires:  glib2-devel", spec)
        self.assertTrue(
            (ROOT / "native" / "spaces.c").exists()
        )
        self.assertFalse(
            (ROOT / "native" / "spaces_session.c").exists()
        )
        self.assertFalse(
            (ROOT / "native" / "spaces_polkit_worker.c").exists()
        )
        self.assertFalse(
            (ROOT / "native" / "spaces_polkit_agent.c").exists()
        )
        self.assertFalse((ROOT / "native" / "glibc_compat.c").exists())

        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertIn(
            "recursive-include native Makefile *.c *.h *.py", manifest
        )
        self.assertIn("recursive-include data/pam *", manifest)
        profile = (
            ROOT / "data" / "pam" / "spaces.ubuntu"
        ).read_text(encoding="utf-8")
        self.assertIn("Default: yes", profile)
        self.assertIn("open_err=ignore", profile)
        self.assertIn("default=die", profile)
        self.assertIn(
            "/run/spaces-host/bin/pam_spaces.so",
            profile,
        )
        pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('"data/pam/spaces.ubuntu"', pyproject)
        self.assertIn('"data/pam/spaces.kali"', pyproject)
        self.assertIn('"data/repos/fedora.repo"', pyproject)
        self.assertIn(
            '"data/keys/RPM-GPG-KEY-fedora-44-primary"',
            pyproject,
        )
        self.assertIn(
            '"data/keys/RPM-GPG-KEY-fedora-45-primary"',
            pyproject,
        )
        self.assertIn(
            '"data/keys/kali-archive-key.gpg.base64"',
            pyproject,
        )
        for asset in (
            "org.freedesktop.secrets.service",
            "org.kde.secretservicecompat.service",
            "org.kde.kwalletd5.service",
            "org.kde.kwalletd6.service",
            "data/portal/config/kwalletrc",
        ):
            self.assertIn(asset, pyproject)

    def test_packaged_bootstrap_keys_have_expected_fingerprints(self) -> None:
        if shutil.which("gpg") is None:
            self.skipTest("gpg is required to inspect packaged keys")

        def fingerprints(path: Path) -> set[str]:
            completed = subprocess.run(
                [
                    "gpg",
                    "--batch",
                    "--with-colons",
                    "--show-keys",
                    str(path),
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            return {
                fields[9]
                for line in completed.stdout.splitlines()
                if (fields := line.split(":"))[0] == "fpr"
            }

        fedora_key = (
            ROOT / "data" / "keys" / "RPM-GPG-KEY-fedora-44-primary"
        )
        kali_key = ROOT / "data" / "keys" / "kali-archive-key.asc"
        encoded_kali_key = (
            ROOT / "data" / "keys" / "kali-archive-key.gpg.base64"
        )
        self.assertIn(
            "36F612DCF27F7D1A48A835E4DBFCF71C6D9F90A6",
            fingerprints(fedora_key),
        )
        self.assertIn(
            "4F50A6114CD5C6976A7F1179655A4B02F577861E",
            fingerprints(ROOT / "data" / "keys" / "RPM-GPG-KEY-fedora-45-primary"),
        )
        expected_kali = "827C8569F2518CC677FECA1AED65462EC8D5E4C5"
        self.assertIn(expected_kali, fingerprints(kali_key))
        with tempfile.TemporaryDirectory() as temporary:
            binary_key = Path(temporary) / "kali.gpg"
            binary_key.write_bytes(
                base64.b64decode(encoded_kali_key.read_bytes())
            )
            self.assertIn(expected_kali, fingerprints(binary_key))

    def test_distro_overlays_are_packaged_at_export_resolution(self) -> None:
        for name in ("arch", "fedora", "kali", "ubuntu"):
            path = ROOT / "src" / "spaces" / "overlay" / f"{name}.png"
            with Image.open(path) as image:
                self.assertEqual(image.size, (256, 256))

    def test_pam_module_has_no_session_registration(self) -> None:
        source = (ROOT / "native" / "pam_spaces.c").read_text(
            encoding="utf-8"
        )
        setcred = source.split("PAM_EXTERN int pam_sm_setcred(", 1)[1]
        setcred, account = setcred.split(
            "PAM_EXTERN int pam_sm_acct_mgmt(", 1
        )
        account, opening = account.split(
            "PAM_EXTERN int pam_sm_open_session(", 1
        )
        opening, closing = opening.split(
            "PAM_EXTERN int pam_sm_close_session(", 1
        )
        closing = closing.split("PAM_EXTERN int pam_sm_chauthtok(", 1)[0]

        self.assertNotIn("notify_session", setcred)
        self.assertNotIn("notify_session", account)
        self.assertNotIn("notify_session", opening)
        self.assertNotIn("launch_polkit_agent", source)
        self.assertNotIn("notify_session", closing)
        self.assertNotIn("SPACES_AUTH_SESSION", source)

    def test_host_pam_worker_defers_empty_password_policy_to_pam(
        self,
    ) -> None:
        source = (ROOT / "native" / "spaces_pam.c").read_text(
            encoding="utf-8"
        )

        self.assertIn("pam_authenticate(handle, 0)", source)
        self.assertIn("pam_acct_mgmt(handle, 0)", source)
        self.assertNotIn("PAM_DISALLOW_NULL_AUTHTOK", source)

    def test_pkgbuild_is_not_in_source_manifest(self) -> None:
        manifest = (ROOT / "MANIFEST.in").read_text(encoding="utf-8")
        self.assertNotIn("PKGBUILD", manifest)
        self.assertFalse((ROOT / "src" / "spaces" / "utils.py").exists())


if __name__ == "__main__":
    unittest.main()
