"""Login-scoped host session forwarding for running spaces.

Only this module knows which host-session resources may cross into a space.
The launch monitor supplies trusted logind records; terminal environments and
callers never supply paths, mount destinations, or systemd properties.
"""

from __future__ import annotations

import configparser
import array
import hashlib
import json
import logging
import os
import pwd
import re
import select
import signal
import socket
import stat
import subprocess
import tempfile
import time
from urllib.parse import quote, unquote
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Protocol

from . import _
from . import core


MAX_ENVIRONMENT_VALUE = 4096
MACHINECTL = "/usr/bin/machinectl"
SYSTEMCTL = "/usr/bin/systemctl"
BUSCTL = "/usr/bin/busctl"
SYSTEMD_RUN = "/usr/bin/systemd-run"
XDG_DBUS_PROXY = "/usr/bin/xdg-dbus-proxy"
DCONF = "/usr/bin/dconf"
INTEGRATION_BROKER = "/usr/lib/spaces/spaces-broker"
COMPUTER_SERVICE = "/usr/lib/spaces/scu-host"
RUNTIME_ROOT = Path("/run/spaces")
DESKTOP_ROOT = PurePosixPath("/run/spaces/desktop")
CREDENTIAL_ROOT = PurePosixPath("/run/spaces/credentials")
ENVIRONMENT_DIRECTORY = "env"
PORTAL_SOCKET_NAME = "bus"
PORTAL_READY_TIMEOUT = 5.0
MAX_MIME_INDEX_SIZE = 8 * 1024 * 1024
LOCAL_DISPLAY_PATTERN = re.compile(
    r"^(?:(?:unix)/)?:(?P<number>[0-9]+)(?:\.[0-9]+)?$"
)
SOCKET_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
GAMESCOPE_SOCKET_NAME_PATTERN = re.compile(r"^gamescope-[0-9]+$")
MIME_TYPE_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/"
    r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*$"
)
GTK_DECORATION_LAYOUT_PATTERN = re.compile(
    r"^[A-Za-z0-9_-]*(?:,[A-Za-z0-9_-]+)*:"
    r"[A-Za-z0-9_-]*(?:,[A-Za-z0-9_-]+)*$"
)
STATUS_STATES = frozenset({"active", "inactive", "pending"})

# Do not add DBUS_SESSION_BUS_ADDRESS, XDG_RUNTIME_DIR, or XDG_SESSION_ID here.
# Those identify the host login and must remain guest-native values established
# by pam_systemd. Every entry in this set is safe to copy from a selected host
# graphical session into a PAM-backed command environment, except
# AT_SPI_BUS_ADDRESS, which is synthesized only for a ready accessibility bridge.
DESKTOP_ENVIRONMENT = frozenset(
    {
        "AT_SPI_BUS_ADDRESS",
        "BROWSER",
        "COLORTERM",
        "DCONF_PROFILE",
        "DESKTOP_SESSION",
        "DISABLE_GAMESCOPE_WSI",
        "DISPLAY",
        "ENABLE_GAMESCOPE_WSI",
        "FONTCONFIG_FILE",
        "GAMESCOPE_WAYLAND_DISPLAY",
        "GDK_BACKEND",
        "GDK_DPI_SCALE",
        "GDK_SCALE",
        "GTK_IM_MODULE",
        "GTK_THEME",
        "GTK_USE_PORTAL",
        "KDE_APPLICATIONS_AS_SCOPE",
        "KDE_SESSION_UID",
        "KDE_SESSION_VERSION",
        "LANG",
        "LANGUAGE",
        "LC_ALL",
        "LC_ADDRESS",
        "LC_COLLATE",
        "LC_CTYPE",
        "LC_IDENTIFICATION",
        "LC_MEASUREMENT",
        "LC_MESSAGES",
        "LC_MONETARY",
        "LC_NAME",
        "LC_NUMERIC",
        "LC_PAPER",
        "LC_TELEPHONE",
        "LC_TIME",
        "PIPEWIRE_REMOTE",
        "PIPEWIRE_RUNTIME_DIR",
        "PULSE_SERVER",
        "QT_AUTO_SCREEN_SCALE_FACTOR",
        "QT_ENABLE_HIGHDPI_SCALING",
        "QT_FONT_DPI",
        "QT_IM_MODULE",
        "QT_QPA_PLATFORM",
        "QT_QPA_PLATFORMTHEME",
        "QT_SCALE_FACTOR",
        "QT_SCREEN_SCALE_FACTORS",
        "QT_STYLE_OVERRIDE",
        "QT_WAYLAND_DISABLE_WINDOWDECORATION",
        "SDL_VIDEODRIVER",
        "SPACES_INTEGRATION_BROKER",
        "SPACES_NAME",
        "SSH_AUTH_SOCK",
        "WAYLAND_DISPLAY",
        "XAUTHORITY",
        "XCURSOR_PATH",
        "XCURSOR_SIZE",
        "XCURSOR_THEME",
        "XDG_CURRENT_DESKTOP",
        "XDG_CONFIG_DIRS",
        "XDG_DATA_DIRS",
        "XDG_MENU_PREFIX",
        "XDG_SESSION_CLASS",
        "XDG_SESSION_DESKTOP",
        "XDG_SESSION_TYPE",
        "XMODIFIERS",
    }
)
CONFIG_DIRECTORIES = ("gtk-3.0", "gtk-4.0", "fontconfig")
CONFIG_FILES = ("kdeglobals",)
POLKIT_AGENTS = (
    "/usr/libexec/polkit-kde-authentication-agent-1",
    "/usr/libexec/kf6/polkit-kde-authentication-agent-1",
    "/usr/lib/polkit-kde-authentication-agent-1",
)
POLKIT_AGENT_GLOB = "usr/lib/*/libexec/polkit-kde-authentication-agent-1"
HOST_PORTAL_INTERFACES = (
    "Account",
    "Access",
    "Camera",
    "Clipboard",
    "Email",
    "GlobalShortcuts",
    "Inhibit",
    "InputCapture",
    "Location",
    "NetworkMonitor",
    "Notification",
    "PowerProfileMonitor",
    "Print",
    "ProxyResolver",
    "RemoteDesktop",
    "ScreenCast",
    "Settings",
    "Usb",
)
OPEN_DESKTOP_ID = "spaces-open.desktop"
OPEN_SCHEMES = (
    "http",
    "https",
    "ftp",
    "mailto",
    "webcal",
    "calendar",
)
PORTAL_DATA_ROOT = Path("/usr/share/spaces/portal")
PORTAL_DATA_BINDS = (
    (
        PORTAL_DATA_ROOT / "dbus-1" / "services",
        "/usr/local/share/dbus-1/services",
    ),
    (
        PORTAL_DATA_ROOT / "systemd" / "user",
        "/usr/local/share/systemd/user",
    ),
    (
        PORTAL_DATA_ROOT / "config",
        "/run/spaces-host/config",
    ),
)
GUEST_KDE_PORTAL = "usr/share/xdg-desktop-portal/portals/kde.portal"
GUEST_KWALLET_PROVIDERS = (
    "usr/bin/ksecretd",
    "usr/bin/kwalletd5",
)
GUEST_PIPEWIRE_CONFIGS = (
    "usr/share/pipewire/client.conf",
    "etc/pipewire/client.conf",
)
GRAPHICAL_SESSION_TARGET = "spaces-graphical-session.target"
DBUS_UPDATE_ACTIVATION_ENVIRONMENT = \
    "/usr/bin/dbus-update-activation-environment"


logger = logging.getLogger(__name__)


class DesktopUser(Protocol):
    uid: int
    gid: int
    name: str
    host_home: Path
    space_home: Path
    guest_home: PurePosixPath
    desktop: bool
    accessibility: bool
    credential_agents: bool


@dataclass(frozen=True)
class LoginSession:
    """The logind properties relevant to graphical-session selection."""

    session_id: str
    active: bool
    remote: bool
    session_type: str
    session_class: str


@dataclass(frozen=True, order=True)
class DesktopBind:
    """A validated and identity-pinned host resource."""

    destination: str
    source: Path
    device: int
    inode: int


@dataclass(frozen=True, order=True)
class OpenPathMapping:
    """A guest path prefix and the host directory containing its contents."""

    destination: str
    source: Path


@dataclass(frozen=True)
class PortalIdentity:
    """A hidden host desktop identity pinned against replacement."""

    path: Path
    device: int
    inode: int


@dataclass(frozen=True)
class DesktopPlan:
    session_id: str
    binds: tuple[DesktopBind, ...]
    environment: dict[str, str]
    generated_root: Path | None = None
    open_mappings: tuple[OpenPathMapping, ...] = ()
    mime_sources: tuple[tuple[Path, Path], ...] = ()
    open_data_root: Path | None = None
    desktop: bool = True
    accessibility: bool = False


class DesktopSetupError(Exception):
    """A forwarding setup failed but the space may continue safely."""


class SessionResourceChangedError(DesktopSetupError):
    """A pinned host session resource was replaced before it was mounted."""


class ComputerUnavailableError(DesktopSetupError):
    """Computer use cannot work until the desktop plan changes."""


class DesktopRevocationError(Exception):
    """A stale host resource could not be removed safely."""


@dataclass
class _ActiveDesktop:
    plan: DesktopPlan
    portal: PortalProxy | None = None
    portal_binding: DesktopBind | None = None
    graphical_session: bool = False
    accessibility: PortalProxy | None = None
    accessibility_binding: DesktopBind | None = None
    accessibility_source: DesktopBind | None = None
    accessibility_environment_dirty: bool = False
    accessibility_activation: bool = False
    computer: ComputerLease | None = None
    computer_binding: DesktopBind | None = None
    computer_unavailable: bool = False


@dataclass
class PortalProxy:
    """A login-scoped D-Bus proxy, optionally with a portal broker."""

    process: subprocess.Popen[bytes]
    control_fd: int
    socket_path: Path
    broker_process: subprocess.Popen[bytes] | None = None
    broker_name: str | None = None
    identity: PortalIdentity | None = None
    executable_identity: tuple[int, int] | None = None

    def close(self) -> None:
        if self.control_fd >= 0:
            os.close(self.control_fd)
            self.control_fd = -1
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.broker_process is not None:
            if self.broker_process.poll() is None:
                self.broker_process.send_signal(signal.SIGTERM)
                try:
                    self.broker_process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.broker_process.kill()
                    self.broker_process.wait()
            self.broker_process = None
        if self.identity is not None:
            try:
                metadata = self.identity.path.lstat()
                if (
                    stat.S_ISREG(metadata.st_mode)
                    and (metadata.st_dev, metadata.st_ino)
                    == (self.identity.device, self.identity.inode)
                ):
                    self.identity.path.unlink()
            except FileNotFoundError:
                pass
            self.identity = None


@dataclass
class ComputerLease:
    """A private listener, registered with SCU only while clients need it."""

    listener: socket.socket
    socket_path: Path
    user: DesktopUser
    session_id: str
    wayland: str
    control: socket.socket | None = None
    executable_identity: tuple[int, int] | None = None

    def alive(self) -> bool:
        if self.listener.fileno() < 0:
            return False
        if self.control is not None and select.select([self.control], [], [], 0)[0]:
            # The host released an idle listener or exited. Keep the listener
            # inode mounted; a fresh connection can activate a new host.
            self.control.close()
            self.control = None
            self.executable_identity = None
        if self.control is None and select.select([self.listener], [], [], 0)[0]:
            try:
                self._activate()
            except Exception as error:
                logger.warning(_("Could not activate shared SCU; retrying while a client is waiting: {error}", error=error))
        return True

    def _activate(self) -> None:
        executable = Path(COMPUTER_SERVICE).stat()
        identity = (executable.st_dev, executable.st_ino)
        _computer_unit(self.user, "start", "spaces-scu-host.socket")
        payload = json.dumps({"session": self.session_id, "wayland": self.wayland}).encode() + b"\n"
        for attempt in range(2):
            control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
            try:
                control.settimeout(PORTAL_READY_TIMEOUT)
                control.connect(f"/run/user/{self.user.uid}/spaces-scu/control")
                control.sendmsg([payload], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                           array.array("i", [self.listener.fileno()]))])
                reply = _computer_reply(control)
                if not reply or not reply.get("ready"):
                    raise DesktopSetupError(_("The shared SCU host rejected this desktop registration."))
            except Exception:
                control.close()
                raise
            self.control = control
            self.executable_identity = (reply["device"], reply["inode"])
            if self.executable_identity == identity:
                return
            self._release_control()
            if attempt:
                raise DesktopSetupError(_("The shared SCU executable changed during registration."))
            _computer_unit(self.user, "restart", "spaces-scu-host.service")

    def _release_control(self) -> None:
        if self.control is None:
            return
        try:
            self.control.settimeout(PORTAL_READY_TIMEOUT)
            try:
                self.control.sendall(b"R")
                reply = _computer_reply(self.control)
                if reply and not reply.get("released"):
                    raise DesktopRevocationError(_("SCU did not acknowledge access revocation."))
            except (BrokenPipeError, ConnectionResetError):
                pass  # The host exited; its desktop connections are gone.
            except TimeoutError:
                # A failed common host must not retain a revoked guest's live
                # descriptors. Other Spaces reconnect through reconciliation.
                _computer_unit(self.user, "stop", "spaces-scu-host.service")
                if self.control.recv(8192):
                    raise DesktopRevocationError(_("SCU access revocation did not complete."))
        finally:
            self.control.close()
            self.control = None
            self.executable_identity = None

    def close(self) -> None:
        self._release_control()
        self.listener.close()


def _computer_reply(control: socket.socket) -> dict | None:
    data = bytearray()
    while not data.endswith(b"\n"):
        part = control.recv(8192)
        if not part:
            return None
        data.extend(part)
        if len(data) > 8192:
            raise DesktopSetupError(_("SCU returned an oversized registration response."))
    return json.loads(data)


def prepare_user_paths(
    home: Path,
    uid: int,
    gid: int,
    user_name: str,
) -> None:
    """Precreate guest-owned configuration targets used by read-only binds.

    Keep this here with the forwarding constants: adding another conventional
    home destination without preparing it first makes ``machinectl bind
    --mkdir`` create a root-owned parent and breaks unrelated application data.
    """

    directory_flags = (
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    )
    home_descriptor: int | None = None
    config_descriptor: int | None = None
    try:
        home_descriptor = os.open(home, directory_flags)
        try:
            os.mkdir(".config", mode=0o700, dir_fd=home_descriptor)
        except FileExistsError:
            pass
        config_descriptor = os.open(
            ".config", directory_flags, dir_fd=home_descriptor
        )
        os.close(home_descriptor)
        home_descriptor = None
        os.fchown(config_descriptor, uid, gid)
        for name in CONFIG_DIRECTORIES:
            try:
                os.mkdir(name, mode=0o700, dir_fd=config_descriptor)
            except FileExistsError:
                pass
            descriptor = os.open(
                name, directory_flags, dir_fd=config_descriptor
            )
            try:
                os.fchown(descriptor, uid, gid)
            finally:
                os.close(descriptor)

        for name in CONFIG_FILES:
            created = False
            try:
                descriptor = os.open(
                    name,
                    os.O_RDONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | os.O_NOFOLLOW
                    | os.O_CLOEXEC,
                    0o600,
                    dir_fd=config_descriptor,
                )
                created = True
            except FileExistsError:
                descriptor = os.open(
                    name,
                    os.O_RDONLY
                    | os.O_NONBLOCK
                    | os.O_NOFOLLOW
                    | os.O_CLOEXEC,
                    dir_fd=config_descriptor,
                )
            try:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise core.SpacesError(
                        _("Unsafe user session path for {name!r}.", name=user_name)
                    )
                os.fchown(descriptor, uid, gid)
                if created:
                    os.fchmod(descriptor, 0o600)
            finally:
                os.close(descriptor)
    except OSError as error:
        raise core.SpacesError(
            _(
                "Could not prepare session paths for {name!r}: {error}",
                name=user_name,
                error=error,
            )
        ) from error
    finally:
        if config_descriptor is not None:
            os.close(config_descriptor)
        if home_descriptor is not None:
            os.close(home_descriptor)


def _safe_value(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_ENVIRONMENT_VALUE
        and "\0" not in value
        and "\n" not in value
        and "\r" not in value
    )


def _parse_environment(output: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in output.splitlines():
        name, separator, value = line.partition("=")
        if separator and name in DESKTOP_ENVIRONMENT | {
            "DBUS_SESSION_BUS_ADDRESS",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_RUNTIME_DIR",
            "XDG_SESSION_ID",
        } and _safe_value(value):
            result[name] = value
    return result


def host_manager_environment(user: DesktopUser | core.Identity) -> dict[str, str]:
    """Read the host user manager without creating another login session."""

    # Do not use ``--machine=<user>@.host`` here. That transport starts a
    # systemd-stdio-bridge PAM session; logind then wakes this monitor again,
    # turning one environment read into an unbounded reconciliation loop.
    completed = subprocess.run(
        [
            SYSTEMCTL,
            "--user",
            "--no-ask-password",
            "show-environment",
        ],
        check=False,
        capture_output=True,
        text=True,
        env={
            "DBUS_SESSION_BUS_ADDRESS": (
                f"unix:path=/run/user/{user.uid}/bus"
            ),
            "XDG_RUNTIME_DIR": f"/run/user/{user.uid}",
        },
        user=user.uid,
        group=user.gid,
    )
    if completed.returncode != 0:
        return {}
    return _parse_environment(completed.stdout)


def portal_bind_arguments(rootfs: Path) -> tuple[str, ...]:
    """Return immutable router assets.

    The public router does not require a guest xdg-desktop-portal frontend.
    File chooser, keyring and document services are optional guest features;
    their absence must not disable unrelated host portal interfaces.
    """

    assets = all(source.is_dir() for source, _destination in PORTAL_DATA_BINDS)
    if not assets:
        logger.warning(
            _("Host portal integration assets are missing; continuing without them.")
        )
        return ()
    return tuple(
        f"--bind-ro={source}:{destination}"
        for source, destination in PORTAL_DATA_BINDS
    )


def _portal_policy_arguments(broker_name: str | None = None) -> list[str]:
    name = "org.freedesktop.portal.Desktop"
    desktop = "/org/freedesktop/portal/desktop"
    arguments = [
        "--filter",
        "--own=org.mpris.MediaPlayer2.spaces.*",
        "--own=org.kde.StatusNotifierItem.spaces.*",
        (
            f"--call={name}=org.freedesktop.DBus.Introspectable."
            f"Introspect@{desktop}"
        ),
        f"--call={name}=org.freedesktop.DBus.Properties.*@{desktop}",
        (
            f"--broadcast={name}=org.freedesktop.DBus.Properties."
            f"PropertiesChanged@{desktop}"
        ),
        (
            f"--call={name}=org.freedesktop.host.portal.Registry."
            f"Register@{desktop}"
        ),
    ]
    if broker_name is not None:
        arguments.extend(
            (
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"OpenFile@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"OpenDirectory@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"MakeRealtime@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"MakeGameMode@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"Screenshot@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"StageFile@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"ResolvePath@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"RemoveStagedFile@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"PortalRequest@/org/anatase/Spaces/Integration"
                ),
                (
                    f"--call={broker_name}=org.anatase.Spaces.Integration1."
                    f"DynamicLauncherCall@/org/anatase/Spaces/Integration"
                ),
            )
        )
    for method in ("Get", "GetAll"):
        arguments.append(
            f"--call=org.a11y.Bus=org.freedesktop.DBus.Properties.{method}@/org/a11y/bus"
        )
    arguments.append(
        "--broadcast=org.a11y.Bus=org.freedesktop.DBus.Properties.PropertiesChanged@/org/a11y/bus"
    )
    for interface in HOST_PORTAL_INTERFACES:
        arguments.append(
            f"--call={name}=org.freedesktop.portal.{interface}.*@{desktop}"
        )
        arguments.append(
            f"--broadcast={name}=org.freedesktop.portal.{interface}.*@{desktop}"
        )
    for interface, methods in (
        ("OpenURI", ("OpenURI", "SchemeSupported")),
        ("Screenshot", ("PickColor",)),
        ("Background", ("SetStatus",)),
    ):
        for method in methods:
            arguments.append(
                f"--call={name}=org.freedesktop.portal.{interface}.{method}"
                f"@{desktop}"
            )
    for interface, subtree in (
        ("Request", f"{desktop}/request/*"),
        ("Session", f"{desktop}/session/*"),
    ):
        arguments.append(
            f"--call={name}=org.freedesktop.portal.{interface}.*@{subtree}"
        )
        arguments.append(
            f"--broadcast={name}=org.freedesktop.portal.{interface}.*@{subtree}"
        )
    notifications = "org.freedesktop.Notifications"
    notification_path = "/org/freedesktop/Notifications"
    for method in (
        "GetCapabilities",
        "Notify",
        "CloseNotification",
        "GetServerInformation",
    ):
        arguments.append(
            f"--call={notifications}={notifications}.{method}"
            f"@{notification_path}"
        )
    for signal_name in (
        "NotificationClosed",
        "ActionInvoked",
        "ActivationToken",
    ):
        arguments.append(
            f"--broadcast={notifications}={notifications}.{signal_name}"
            f"@{notification_path}"
        )
    screen_saver = "org.freedesktop.ScreenSaver"
    for path in ("/org/freedesktop/ScreenSaver", "/ScreenSaver"):
        arguments.append(
            f"--call={screen_saver}="
            f"org.freedesktop.DBus.Introspectable.Introspect@{path}"
        )
        for method in (
            "Lock",
            "SimulateUserActivity",
            "GetActive",
            "GetActiveTime",
            "GetSessionIdleTime",
            "SetActive",
            "Inhibit",
            "UnInhibit",
            "Throttle",
            "UnThrottle",
        ):
            arguments.append(
                f"--call={screen_saver}={screen_saver}.{method}@{path}"
            )
        arguments.append(
            f"--broadcast={screen_saver}="
            f"{screen_saver}.ActiveChanged@{path}"
        )
    power = "org.freedesktop.PowerManagement"
    power_path = "/org/freedesktop/PowerManagement"
    for method in (
        "CanHibernate",
        "CanHybridSuspend",
        "CanSuspend",
        "CanSuspendThenHibernate",
        "GetPowerSaveStatus",
    ):
        arguments.append(f"--call={power}={power}.{method}@{power_path}")
    for signal_name in (
        "CanHibernateChanged",
        "CanHybridSuspendChanged",
        "CanSuspendChanged",
        "CanSuspendThenHibernateChanged",
        "PowerSaveStatusChanged",
    ):
        arguments.append(
            f"--broadcast={power}={power}.{signal_name}@{power_path}"
        )
    watcher = "org.kde.StatusNotifierWatcher"
    arguments.append(
        f"--call={watcher}={watcher}.RegisterStatusNotifierItem"
        "@/StatusNotifierWatcher"
    )
    return arguments


def _dbus_name_value(value: str) -> str:
    """Return a readable, reversible D-Bus name component value."""

    escaped: list[str] = []
    for byte in value.encode("utf-8"):
        character = chr(byte)
        if character.isascii() and (character.isalnum() or character == "-"):
            escaped.append(character)
        elif character == "_":
            escaped.append("__")
        else:
            escaped.append(f"_{byte:02x}")
    return "".join(escaped)


def _broker_name(space_name: str, uid: int, session_id: str) -> str:
    identity = (
        f"{_dbus_name_value(space_name)}-u{uid}-"
        f"s{_dbus_name_value(session_id)}"
    )
    if identity[0].isdigit():
        identity = f"s{identity}"
    return f"org.anatase.Spaces.Integration.{identity}"


def _portal_app_id(space_name: str) -> str:
    """Return the stable host identity used for one Space's portal grants."""

    core.validate_space_name(space_name)
    return f"org.anatase.Spaces.{space_name}"


def _desktop_scope_name(
    space_name: str, generation: str, *, component: str = ""
) -> str:
    # Keep both helpers under the Space's desktop identity in application
    # monitors. Escape hyphens so they cannot be parsed as scope separators.
    app_id = _portal_app_id(space_name).replace("-", r"\x2d")
    instance = f"{component}-{generation}" if component else generation
    return f"app-spaces-{app_id}-{instance}.scope"


def _install_portal_identity(
    space_name: str,
    user: DesktopUser,
) -> PortalIdentity:
    """Install the desktop file required by the host portal Registry.

    The Registry deliberately rejects invented application IDs.  Keep the
    synthetic Space identity in the host user's application directory for the
    lifetime of the filtered connection, and pin its inode so cleanup never
    removes a file replaced by the user.
    """

    app_id = _portal_app_id(space_name)
    directory = user.host_home
    for component in (".local", "share", "applications"):
        directory /= component
        try:
            directory.mkdir(mode=0o700)
            os.chown(directory, user.uid, user.gid)
        except FileExistsError:
            pass
        metadata = directory.lstat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != user.uid
        ):
            raise core.SpacesError(
                _("Unsafe host application directory: {path}.", path=directory)
            )
    info = core.load_info(core.STATE_ROOT / space_name / "info.json")
    distribution_id = info["distribution"]["id"] if info is not None else None
    icon = (
        f"spaces-{distribution_id}"
        if distribution_id in {"arch", "fedora", "kali", "ubuntu"}
        else "computer"
    )
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name=Space ({space_name})\n"
        f"Icon={icon}\n"
        "NoDisplay=true\n"
        f"Exec=/usr/bin/spaces enter --graphical {space_name} -- /usr/bin/true\n"
        "DBusActivatable=false\n"
    ).encode("utf-8")
    path = directory / f"{app_id}.desktop"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{app_id}.", dir=directory
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
            output.flush()
            os.fchmod(output.fileno(), 0o600)
            os.fchown(output.fileno(), user.uid, user.gid)
            os.fsync(output.fileno())
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != user.uid:
                raise core.SpacesError(
                    _(
                        "Refusing to replace host application identity: {path}.",
                        path=path,
                    )
                )
        # Reinitialize from the current template and pin the replacement inode
        # so cleanup by an older proxy cannot remove the new identity.
        os.replace(temporary, path)
        metadata = path.lstat()
        return PortalIdentity(path, metadata.st_dev, metadata.st_ino)
    finally:
        temporary.unlink(missing_ok=True)


def _open_mapping_descriptors(
    plan: DesktopPlan,
    rootfs: Path,
    space_home: Path,
    space_cache: Path,
) -> tuple[list[int], list[str]]:
    mappings = [
        OpenPathMapping("/", rootfs),
        OpenPathMapping("/home", space_home),
        OpenPathMapping("/root", space_home / "root"),
        OpenPathMapping("/var/cache", space_cache),
        *plan.open_mappings,
    ]
    for binding in plan.binds:
        try:
            metadata = binding.source.stat()
        except OSError:
            continue
        if stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode):
            mappings.append(
                OpenPathMapping(binding.destination, binding.source)
            )
    # Later entries replace an identical guest prefix. Longest-prefix
    # selection happens in the broker.
    by_destination = {mapping.destination: mapping for mapping in mappings}
    descriptors: list[int] = []
    arguments: list[str] = []
    try:
        for mapping in sorted(by_destination.values()):
            descriptor = os.open(
                mapping.source,
                os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW,
            )
            metadata = os.fstat(descriptor)
            if not (
                stat.S_ISDIR(metadata.st_mode)
                or stat.S_ISREG(metadata.st_mode)
            ):
                os.close(descriptor)
                raise core.SpacesError(
                    _(
                        "Open mapping has an unsupported source type: {path}.",
                        path=mapping.source,
                    )
                )
            descriptors.append(descriptor)
            arguments.extend(
                ("--map", mapping.destination, str(descriptor))
            )
    except Exception:
        for descriptor in descriptors:
            os.close(descriptor)
        raise
    return descriptors, arguments


def _start_open_broker(
    space_name: str,
    user: DesktopUser,
    session_id: str,
    plan: DesktopPlan,
    rootfs: Path,
    space_home: Path,
) -> tuple[subprocess.Popen[bytes], str]:
    name = _broker_name(space_name, user.uid, session_id)
    descriptors, mapping_arguments = _open_mapping_descriptors(
        plan,
        rootfs,
        space_home,
        core.CACHE_ROOT / space_name,
    )
    try:
        ready_read, ready_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    except Exception:
        for descriptor in descriptors:
            os.close(descriptor)
        raise
    command = [
        INTEGRATION_BROKER,
        "--name",
        name,
        "--space",
        space_name,
        "--app-id",
        _portal_app_id(space_name),
        "--ready-fd",
        str(ready_write),
        *mapping_arguments,
    ]
    try:
        process = subprocess.Popen(
            command,
            env={
                "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{user.uid}/bus",
                "LANG": "C.UTF-8",
                "PATH": "/usr/bin",
                "XDG_RUNTIME_DIR": f"/run/user/{user.uid}",
            },
            user=user.uid,
            group=user.gid,
            pass_fds=(*descriptors, ready_write),
            stdout=subprocess.DEVNULL,
            # Keep registration failures visible in the supervising service journal.
            stderr=None,
        )
    except Exception:
        os.close(ready_read)
        os.close(ready_write)
        raise
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    os.close(ready_write)
    poller = select.poll()
    poller.register(ready_read, select.POLLIN | select.POLLHUP | select.POLLERR)
    try:
        events = poller.poll(round(PORTAL_READY_TIMEOUT * 1000))
        ready = os.read(ready_read, 1) if events else b""
        if not ready or process.poll() is not None:
            raise core.SpacesError(_("Timed out starting the host open broker."))
        return process, name
    except Exception:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        raise
    finally:
        os.close(ready_read)


def _prepare_portal_directory(
    space_name: str, user: DesktopUser, *, component: str = "portal"
) -> Path:
    core.validate_space_name(space_name)
    space = RUNTIME_ROOT / space_name
    desktop = space / "desktop"
    parent = desktop / str(user.uid)
    if component not in {"portal", "a11y", "computer"}:
        raise ValueError(component)
    directory = parent / component
    expected_owner = 0 if os.geteuid() == 0 else os.getuid()
    for path in (space, desktop, parent):
        if path.is_symlink():
            raise core.SpacesError(_("Unsafe portal runtime path: {path}.", path=path))
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        metadata = path.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != expected_owner:
            raise core.SpacesError(_("Unsafe portal runtime path: {path}.", path=path))
        os.chmod(path, 0o711)
    if directory.is_symlink():
        raise core.SpacesError(_("Unsafe portal runtime path: {path}.", path=directory))
    directory.mkdir(mode=0o700, exist_ok=True)
    os.chown(directory, user.uid, user.gid)
    os.chmod(directory, 0o700)
    socket_path = directory / PORTAL_SOCKET_NAME
    socket_path.unlink(missing_ok=True)
    return socket_path


def start_portal_proxy(
    space_name: str,
    user: DesktopUser,
    session_id: str,
    plan: DesktopPlan | None = None,
    rootfs: Path | None = None,
    space_home: Path | None = None,
) -> tuple[PortalProxy, DesktopBind]:
    """Start a filtered host bus in an app-scoped user systemd unit."""

    socket_path = _prepare_portal_directory(space_name, user)
    generation = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    unit = _desktop_scope_name(space_name, generation)
    control_read, control_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    address = f"unix:path=/run/user/{user.uid}/bus"
    broker_process: subprocess.Popen[bytes] | None = None
    broker_name: str | None = None
    identity: PortalIdentity | None = None
    try:
        identity = _install_portal_identity(space_name, user)
        if plan is not None:
            if rootfs is None or space_home is None:
                raise ValueError("rootfs and space_home are required with a plan")
            broker_process, broker_name = _start_open_broker(
                space_name,
                user,
                session_id,
                plan,
                rootfs,
                space_home,
            )
    except Exception:
        os.close(control_read)
        os.close(control_write)
        try:
            metadata = identity.path.lstat() if identity is not None else None
            if (
                identity is not None
                and metadata is not None
                and (metadata.st_dev, metadata.st_ino) == (identity.device, identity.inode)
            ):
                identity.path.unlink()
        except FileNotFoundError:
            pass
        raise
    command = [
        SYSTEMD_RUN,
        "--user",
        "--scope",
        "--quiet",
        f"--unit={unit}",
        f"--description=Space ({space_name})",
        "--",
        XDG_DBUS_PROXY,
        address,
        str(socket_path),
        f"--fd={control_write}",
        *_portal_policy_arguments(broker_name),
    ]
    try:
        process = subprocess.Popen(
            command,
            env={
                "DBUS_SESSION_BUS_ADDRESS": address,
                "LANG": "C.UTF-8",
                "PATH": "/usr/bin",
                "XDG_RUNTIME_DIR": f"/run/user/{user.uid}",
            },
            user=user.uid,
            group=user.gid,
            pass_fds=(control_write,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        os.close(control_read)
        os.close(control_write)
        if broker_process is not None:
            broker_process.terminate()
            try:
                broker_process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                broker_process.kill()
                broker_process.wait()
        try:
            metadata = identity.path.lstat()
            if (metadata.st_dev, metadata.st_ino) == (
                identity.device,
                identity.inode,
            ):
                identity.path.unlink()
        except FileNotFoundError:
            pass
        raise
    os.close(control_write)
    proxy = PortalProxy(
        process,
        control_read,
        socket_path,
        broker_process,
        broker_name,
        identity,
    )
    poller = select.poll()
    poller.register(control_read, select.POLLIN | select.POLLHUP | select.POLLERR)
    try:
        events = poller.poll(round(PORTAL_READY_TIMEOUT * 1000))
        if not events or process.poll() is not None:
            raise core.SpacesError(_("Timed out starting the host portal proxy."))
        try:
            ready = os.read(control_read, 1)
        except BlockingIOError:
            ready = b""
        if not ready:
            raise core.SpacesError(_("The host portal proxy exited before readiness."))
        metadata = socket_path.lstat()
        if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != user.uid:
            raise core.SpacesError(_("Unsafe host portal proxy socket."))
        binding = DesktopBind(
            destination=str(
                DESKTOP_ROOT
                / str(user.uid)
                / "portal"
                / PORTAL_SOCKET_NAME
            ),
            source=socket_path,
            device=metadata.st_dev,
            inode=metadata.st_ino,
        )
        return proxy, binding
    except Exception:
        proxy.close()
        socket_path.unlink(missing_ok=True)
        raise


def discover_accessibility_bus(user: DesktopUser) -> DesktopBind:
    """Discover only the selected user's local, dedicated accessibility bus."""
    completed = subprocess.run(
        [
            BUSCTL,
            f"--address=unix:path=/run/user/{user.uid}/bus",
            "--timeout=5",
            "--json=short",
            "call",
            "org.a11y.Bus",
            "/org/a11y/bus",
            "org.a11y.Bus",
            "GetAddress",
        ],
        user=user.uid,
        group=user.gid,
        env={
            "PATH": "/usr/bin",
            "LANG": "C.UTF-8",
            "XDG_RUNTIME_DIR": f"/run/user/{user.uid}",
        },
        check=True,
        capture_output=True,
        text=True,
        timeout=6,
    )
    reply = json.loads(completed.stdout)
    if not isinstance(reply, dict) or reply.get("type") != "s":
        raise core.SpacesError(_("Invalid host accessibility bus reply."))
    data = reply.get("data")
    if (
        not isinstance(data, list)
        or len(data) != 1
        or not isinstance(data[0], str)
    ):
        raise core.SpacesError(_("Invalid host accessibility bus reply."))
    # Accept a single filesystem Unix address (optionally with a bus GUID).
    # Never let the discovery service redirect the privileged proxy to TCP,
    # an abstract socket, another bus, or outside this user's runtime.
    match = re.fullmatch(
        r"unix:path=([^,;]+)(?:,guid=[0-9a-fA-F]{32})?", data[0]
    )
    if match is None:
        raise core.SpacesError(
            _("Unsupported host accessibility bus address.")
        )
    encoded = match.group(1)
    if re.search(r"%(?![0-9a-fA-F]{2})", encoded):
        raise core.SpacesError(_("Invalid host accessibility bus path."))
    path = Path(unquote(encoded, errors="strict"))
    runtime = Path(f"/run/user/{user.uid}")
    if not path.is_absolute() or path == runtime / "bus":
        raise core.SpacesError(_("Invalid host accessibility bus path."))
    # Accessibility sockets must not be supplied through symlink aliases.
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise core.SpacesError(_("Unsafe host accessibility bus path."))
    checked = _validated_source(
        path,
        roots=(runtime,),
        kinds=(stat.S_IFSOCK,),
        user=pwd.getpwuid(user.uid),
        owner=user.uid,
    )
    if checked is None:
        raise core.SpacesError(_("Host accessibility bus is unavailable."))
    source, metadata = checked
    if source == runtime.resolve() / "bus":
        raise core.SpacesError(
            _("The host session bus is not an accessibility bus.")
        )
    return DesktopBind(str(source), source, metadata.st_dev, metadata.st_ino)


def accessibility_provider_policy() -> list[str]:
    """Flatpak's provider-only AT-SPI policy; host clients may call back."""
    registry = "org.a11y.atspi.Registry"
    root = "/org/a11y/atspi/accessible/root"
    path = "/org/a11y/atspi/registry"
    arguments = ["--filter", "--sloppy-names"]
    for signal_name in ("EventListenerRegistered", "EventListenerDeregistered"):
        arguments.append(f"--broadcast={registry}={registry}.{signal_name}@{path}")
    for method in ("Embed", "Unembed"):
        arguments.append(f"--call={registry}=org.a11y.atspi.Socket.{method}@{root}")
    arguments.append(f"--call={registry}={registry}.GetRegisteredEvents@{path}")
    for method in (
        "GetKeystrokeListeners", "GetDeviceEventListeners",
        "NotifyListenersSync", "NotifyListenersAsync",
    ):
        arguments.append(
            f"--call={registry}=org.a11y.atspi.DeviceEventController.{method}"
            f"@{path}/deviceeventcontroller"
        )
    return arguments


def start_accessibility_proxy(
    space_name: str,
    user: DesktopUser,
    session_id: str,
    source: DesktopBind,
    *,
    unrestricted: bool = True,
) -> tuple[PortalProxy, DesktopBind]:
    """Forward AT-SPI providers, optionally permitting host inspection too."""
    metadata = source.source.lstat()
    if (
        not stat.S_ISSOCK(metadata.st_mode)
        or metadata.st_uid != user.uid
        or (metadata.st_dev, metadata.st_ino) != (source.device, source.inode)
    ):
        raise SessionResourceChangedError(_("Host accessibility bus changed."))
    socket_path = _prepare_portal_directory(space_name, user, component="a11y")
    generation = hashlib.sha256(session_id.encode()).hexdigest()[:16]
    unit = _desktop_scope_name(
        space_name, generation, component="accessibility"
    )
    control_read, control_write = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    # D-Bus address escaping differs from shell quoting.
    address = "unix:path=" + quote(str(source.source), safe="/._-")
    try:
        process = subprocess.Popen(
            [
                SYSTEMD_RUN,
                "--user",
                "--scope",
                "--quiet",
                f"--unit={unit}",
                f"--description=Space Accessibility ({space_name})",
                "--",
                XDG_DBUS_PROXY,
                address,
                str(socket_path),
                f"--fd={control_write}",
                *([] if unrestricted else accessibility_provider_policy()),
            ],
            env={
                "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{user.uid}/bus",
                "XDG_RUNTIME_DIR": f"/run/user/{user.uid}",
                "PATH": "/usr/bin",
                "LANG": "C.UTF-8",
            },
            user=user.uid,
            group=user.gid,
            pass_fds=(control_write,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        os.close(control_read)
        raise
    finally:
        os.close(control_write)
    proxy = PortalProxy(process, control_read, socket_path)
    poller = select.poll()
    poller.register(
        control_read, select.POLLIN | select.POLLHUP | select.POLLERR
    )
    try:
        if (
            not poller.poll(round(PORTAL_READY_TIMEOUT * 1000))
            or process.poll() is not None
        ):
            raise core.SpacesError(
                _("Timed out starting the host accessibility proxy.")
            )
        if not os.read(control_read, 1):
            raise core.SpacesError(
                _("Host accessibility proxy exited before readiness.")
            )
        metadata = socket_path.lstat()
        if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != user.uid:
            raise core.SpacesError(
                _("Unsafe host accessibility proxy socket.")
            )
        os.chmod(socket_path, 0o600)
        return proxy, DesktopBind(
            str(DESKTOP_ROOT / str(user.uid) / "a11y" / "bus"),
            socket_path,
            metadata.st_dev,
            metadata.st_ino,
        )
    except Exception:
        proxy.close()
        socket_path.unlink(missing_ok=True)
        raise


def _computer_unit(user: DesktopUser, action: str, unit: str) -> None:
    """Use the host user's manager so SCU outlives any individual Space."""
    subprocess.run(
        [SYSTEMCTL, "--user", action, unit],
        env={"XDG_RUNTIME_DIR": f"/run/user/{user.uid}",
             "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{user.uid}/bus",
             "PATH": "/usr/bin", "LANG": "C.UTF-8"},
        user=user.uid, group=user.gid, check=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=15,
    )


def start_computer_service(
    space_name: str, user: DesktopUser, plan: DesktopPlan,
) -> tuple[ComputerLease, DesktopBind]:
    """Prepare a private guest listener without starting the SCU engine."""
    destination = plan.environment.get("WAYLAND_DISPLAY")
    wayland = next((item.source for item in plan.binds
                    if item.destination == destination), None)
    if wayland is None:
        raise ComputerUnavailableError(_("SCU requires a validated host Wayland socket."))
    socket_path = _prepare_portal_directory(space_name, user, component="computer")
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    try:
        listener.bind(str(socket_path))
        os.chown(socket_path, user.uid, user.gid)
        os.chmod(socket_path, 0o600)
        os.fchown(listener.fileno(), user.uid, user.gid)
        # SO_PEERCRED records the UID at listen(), before a guest connects.
        # This short setup helper exits immediately; no engine is initialized.
        subprocess.run([COMPUTER_SERVICE, "--listen", str(listener.fileno())],
                       user=user.uid, group=user.gid, pass_fds=(listener.fileno(),),
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                       timeout=PORTAL_READY_TIMEOUT)
        service = ComputerLease(listener, socket_path, user, plan.session_id, str(wayland))
        metadata = socket_path.lstat()
        return service, DesktopBind(
            str(DESKTOP_ROOT / str(user.uid) / "computer" / "bus"),
            socket_path, metadata.st_dev, metadata.st_ino,
        )
    except Exception:
        listener.close()
        socket_path.unlink(missing_ok=True)
        raise


def select_graphical_session(
    sessions: tuple[LoginSession, ...],
    environment: dict[str, str],
) -> LoginSession | None:
    """Select one unambiguous active local graphical user session."""

    manager_session = environment.get("XDG_SESSION_ID")
    # COSMIC and other desktops may import display variables into the user
    # manager without XDG_SESSION_ID. In that case logind must identify exactly
    # one eligible session. An explicit ID still has to match; never fall back
    # from a stale or ineligible ID to an unrelated login.
    candidates = [
        item
        for item in sessions
        if (not manager_session or item.session_id == manager_session)
        and item.active
        and not item.remote
        and item.session_class == "user"
        and item.session_type in {"wayland", "x11"}
    ]
    return candidates[0] if len(candidates) == 1 else None


def _permissions(metadata: os.stat_result, user: pwd.struct_passwd) -> int:
    groups = set(os.getgrouplist(user.pw_name, user.pw_gid))
    if metadata.st_uid == user.pw_uid:
        return (metadata.st_mode >> 6) & 0o7
    if metadata.st_gid in groups:
        return (metadata.st_mode >> 3) & 0o7
    return metadata.st_mode & 0o7


def _validated_source(
    path: Path,
    *,
    roots: tuple[Path, ...],
    kinds: tuple[int, ...],
    user: pwd.struct_passwd,
    owner: int | None = None,
    require_access: bool = True,
) -> tuple[Path, os.stat_result] | None:
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise core.SpacesError(
            _(
                "Could not inspect session resource {path}: {error}",
                path=path,
                error=error,
            )
        ) from error
    try:
        resolved = path.resolve(strict=True)
        resolved_roots = tuple(root.resolve(strict=True) for root in roots)
    except (OSError, RuntimeError) as error:
        raise core.SpacesError(
            _("Could not resolve desktop resource {path}.", path=path)
        ) from error
    if not any(
        resolved == root or resolved.is_relative_to(root)
        for root in resolved_roots
    ):
        raise core.SpacesError(
            _("Session resource escapes its allowed directory: {path}.", path=path)
        )
    metadata = resolved.stat()
    if stat.S_IFMT(metadata.st_mode) not in kinds:
        raise core.SpacesError(
            _("Session resource has an unexpected file type: {path}.", path=path)
        )
    if owner is not None and metadata.st_uid != owner:
        raise core.SpacesError(
            _("Session resource has the wrong owner: {path}.", path=path)
        )
    if require_access:
        required = (
            0o2
            if stat.S_ISSOCK(metadata.st_mode)
            else 0o5
            if stat.S_ISDIR(metadata.st_mode)
            else 0o4
        )
        if _permissions(metadata, user) & required != required:
            raise core.SpacesError(
                _("Session resource is inaccessible to its user: {path}.", path=path)
            )
        for parent in resolved.parents:
            if _permissions(parent.stat(), user) & 0o1 == 0:
                raise core.SpacesError(
                    _(
                        "Session resource has an inaccessible parent: {path}.",
                        path=path,
                    )
                )
            if parent in resolved_roots:
                break
    return resolved, metadata


def _mime_types(
    sources: tuple[tuple[Path, Path], ...],
) -> tuple[str, ...]:
    """Return the registered guest MIME types from shared-mime-info indexes."""

    discovered = {
        "inode/directory",
        *(f"x-scheme-handler/{scheme}" for scheme in OPEN_SCHEMES),
    }
    for source, allowed_root in sources:
        descriptor = -1
        try:
            descriptor = os.open(
                source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
            )
            metadata = os.fstat(descriptor)
            opened = Path(
                os.readlink(f"/proc/self/fd/{descriptor}")
            ).resolve(strict=True)
            root = allowed_root.resolve(strict=True)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_size > MAX_MIME_INDEX_SIZE
                or not (opened == root or opened.is_relative_to(root))
            ):
                continue
            with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                descriptor = -1
                lines = stream.read().splitlines()
        except (OSError, RuntimeError, UnicodeError):
            continue
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        for line in lines:
            mime_type = line.strip()
            if (
                mime_type
                and not mime_type.startswith("#")
                and MIME_TYPE_PATTERN.fullmatch(mime_type)
            ):
                discovered.add(mime_type)
    return tuple(sorted(discovered))


def _replace_text(path: Path, contents: str, mode: int = 0o644) -> None:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _replace_text_if_changed(
    path: Path, contents: str, mode: int = 0o644
) -> bool:
    try:
        if path.read_text(encoding="utf-8") == contents:
            return False
    except (FileNotFoundError, OSError, UnicodeError):
        pass
    _replace_text(path, contents, mode)
    return True


def _gtk_decoration_layout(
    config: Path,
    home: Path,
    host_user: pwd.struct_passwd,
    uid: int,
) -> str | None:
    """Read the host GTK window-button layout without trusting keyfile paths."""

    for toolkit in ("gtk-4.0", "gtk-3.0"):
        checked = _validated_source(
            config / toolkit / "settings.ini",
            roots=(home,),
            kinds=(stat.S_IFREG,),
            user=host_user,
            owner=uid,
        )
        if checked is None:
            continue
        path, metadata = checked
        if metadata.st_size > 64 * 1024:
            continue
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with path.open("r", encoding="utf-8") as stream:
                parser.read_file(stream)
            layout = parser.get("Settings", "gtk-decoration-layout")
        except (OSError, UnicodeError, configparser.Error):
            continue
        if (
            len(layout) <= 256
            and GTK_DECORATION_LAYOUT_PATTERN.fullmatch(layout) is not None
        ):
            return layout
    return None


def _write_desktop_settings(
    generated_root: Path,
    guest_root: PurePosixPath,
    layout: str,
) -> tuple[Path, Path]:
    """Build a session-only dconf default layered below guest user settings.

    Chromium and several GTK-integrated clients read the GNOME window-manager
    key directly instead of GtkSettings or the Settings portal.  A dconf
    profile keeps that conventional API aligned with the host while leaving
    explicit settings in the Space's user database at higher priority.
    """

    dconf_root = generated_root / "dconf"
    keyfiles = dconf_root / "spaces-host.d"
    keyfiles_changed = _replace_text_if_changed(
        keyfiles / "00-window-buttons",
        "[org/gnome/desktop/wm/preferences]\n"
        f"button-layout='{layout}'\n",
    )
    database = dconf_root / "spaces-host"
    if keyfiles_changed or not database.is_file():
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".spaces-host.", dir=dconf_root
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            temporary.unlink()
            subprocess.run(
                [DCONF, "compile", str(temporary), str(keyfiles)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=5,
            )
            os.chmod(temporary, 0o644)
            os.replace(temporary, database)
        finally:
            temporary.unlink(missing_ok=True)
    profile = dconf_root / "profile"
    _replace_text_if_changed(
        profile,
        "user-db:user\n"
        f"file-db:{guest_root}/dconf/spaces-host\n",
    )
    return profile, database


def _write_open_data(
    data_root: Path,
    mime_sources: tuple[tuple[Path, Path], ...],
) -> bool:
    """Refresh the generated handler metadata, returning whether it changed."""

    mime_types = _mime_types(mime_sources)
    applications = data_root / "applications"
    desktop = applications / OPEN_DESKTOP_ID
    mimeapps = applications / "mimeapps.list"
    mime_list = ";".join(mime_types) + ";"
    desktop_contents = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Open on Host\n"
        "NoDisplay=true\n"
        "Terminal=false\n"
        "Exec=/run/spaces-host/bin/spaces-open %u\n"
        f"MimeType={mime_list}\n"
    )
    associations = "".join(
        f"{mime_type}={OPEN_DESKTOP_ID};\n" for mime_type in mime_types
    )
    mimeapps_contents = (
        "[Default Applications]\n"
        f"{associations}"
        "\n[Added Associations]\n"
        f"{associations}"
    )
    changed = False
    for path, contents in (
        (desktop, desktop_contents),
        (mimeapps, mimeapps_contents),
    ):
        try:
            current = path.read_text(encoding="utf-8")
        except (FileNotFoundError, OSError, UnicodeError):
            current = None
        if current != contents:
            _replace_text(path, contents)
            changed = True
    return changed


def _credential_plan(
    user: DesktopUser,
    source_environment: dict[str, str],
) -> DesktopPlan:
    """Plan login-scoped credential sockets without exposing host paths."""

    host_user = pwd.getpwuid(user.uid)
    runtime = Path(f"/run/user/{user.uid}")
    home = user.host_home
    root = CREDENTIAL_ROOT / str(user.uid)
    binds: list[DesktopBind] = []
    environment: dict[str, str] = {}

    def add(
        source: Path,
        destination: PurePosixPath | str,
        *,
        roots: tuple[Path, ...],
    ) -> bool:
        existing_roots = tuple(root for root in roots if root.exists())
        if not existing_roots:
            return False
        checked = _validated_source(
            source,
            roots=existing_roots,
            kinds=(stat.S_IFSOCK,),
            user=host_user,
            owner=user.uid,
        )
        if checked is None:
            return False
        resolved, metadata = checked
        binds.append(
            DesktopBind(
                destination=str(destination),
                source=resolved,
                device=metadata.st_dev,
                inode=metadata.st_ino,
            )
        )
        return True

    ssh_value = source_environment.get("SSH_AUTH_SOCK")
    if not ssh_value:
        ssh_value = str(runtime / "ssh-agent.socket")
    if ssh_value and _safe_value(ssh_value):
        ssh_source = Path(ssh_value)
        if not ssh_source.is_absolute():
            raise core.SpacesError(_("SSH_AUTH_SOCK must be an absolute path."))
        ssh_destination = root / "ssh-agent"
        if add(
            ssh_source,
            ssh_destination,
            roots=(runtime, home, Path("/tmp")),
        ):
            environment["SSH_AUTH_SOCK"] = str(ssh_destination)

    # The extra socket is GnuPG's deliberately restricted forwarding
    # interface. Present it at the guest's ordinary agent location for GnuPG
    # clients and at the extra location for onward SSH forwarding.
    socket_directories = (
        runtime / "gnupg",
        home / ".gnupg",
    )
    extra_candidates = [
        *(directory / "S.gpg-agent.extra" for directory in socket_directories),
        *sorted((runtime / "gnupg").glob("d.*/S.gpg-agent.extra")),
    ]
    for candidate in extra_candidates:
        if add(
            candidate,
            PurePosixPath(f"/run/user/{user.uid}/gnupg/S.gpg-agent"),
            roots=(runtime, home),
        ):
            binding = binds[-1]
            binds.append(
                replace(binding, destination=f"{binding.destination}.extra")
            )
            break

    return DesktopPlan(
        session_id="credentials",
        binds=tuple(sorted(binds)),
        environment=environment,
        desktop=False,
    )


def _gamescope_binding(
    user: DesktopUser,
    host_user: pwd.struct_passwd,
    runtime: Path,
    source_environment: dict[str, str],
) -> DesktopBind | None:
    """Forward the selected login's private Gamescope presentation socket."""
    if (
        source_environment.get("ENABLE_GAMESCOPE_WSI") == "0"
        or source_environment.get("DISABLE_GAMESCOPE_WSI") == "1"
    ):
        return None
    requested = source_environment.get("GAMESCOPE_WAYLAND_DISPLAY")
    if requested:
        source = Path(requested)
        if not source.is_absolute():
            source = runtime / source
        if (
            source.parent != runtime
            or not GAMESCOPE_SOCKET_NAME_PATTERN.fullmatch(source.name)
        ):
            return None
    else:
        # Gaming Mode may import DISPLAY but not Gamescope's private socket
        # name into the systemd user manager. Only infer it for a recognized
        # gaming session with a single matching socket owned by this user.
        desktops = {
            item.casefold()
            for key in (
                "DESKTOP_SESSION", "XDG_SESSION_DESKTOP", "XDG_CURRENT_DESKTOP"
            )
            for item in source_environment.get(key, "").split(":")
        }
        if not desktops.intersection({"gamescope", "gamemode"}):
            return None
        candidates = []
        for candidate in runtime.glob("gamescope-*"):
            if not GAMESCOPE_SOCKET_NAME_PATTERN.fullmatch(candidate.name):
                continue
            try:
                metadata = candidate.lstat()
            except OSError:
                continue
            if (
                stat.S_ISSOCK(metadata.st_mode) and metadata.st_uid == user.uid
            ):
                candidates.append(candidate)
        if len(candidates) != 1:
            return None
        source = candidates[0]

    try:
        checked = _validated_source(
            source, roots=(runtime,), kinds=(stat.S_IFSOCK,),
            user=host_user, owner=user.uid,
        )
        if checked is None:
            return None
        resolved, metadata = checked
        # A similarly named symlink must not grant access to some other
        # runtime socket (for example the host user's session bus).
        if resolved != runtime.resolve(strict=True) / source.name:
            return None
    except (OSError, RuntimeError, core.SpacesError) as error:
        logger.warning(
            _("Could not forward Gamescope presentation socket: %s."), error
        )
        return None

    # Keep the standard relative Wayland socket name under the guest's own
    # runtime directory. pressure-vessel explicitly forwards the socket
    # named by GAMESCOPE_WAYLAND_DISPLAY into its nested container.
    return DesktopBind(
        str(runtime / source.name), resolved, metadata.st_dev, metadata.st_ino
    )


def _plan(
    user: DesktopUser,
    selected: LoginSession,
    source_environment: dict[str, str],
    generated_root: Path,
    *,
    rootfs: Path | None = None,
    open_mappings: tuple[OpenPathMapping, ...] = (),
) -> DesktopPlan:
    host_user = pwd.getpwuid(user.uid)
    runtime = Path(f"/run/user/{user.uid}")
    home = user.host_home
    root = DESKTOP_ROOT / str(user.uid)
    environment = {
        name: value
        for name, value in source_environment.items()
        if name in DESKTOP_ENVIRONMENT and _safe_value(value)
    }
    for forbidden in (
        "AT_SPI_BUS_ADDRESS",
        "DBUS_SESSION_BUS_ADDRESS",
        "DCONF_PROFILE",
        "FONTCONFIG_FILE",
        "GAMESCOPE_WAYLAND_DISPLAY",
        "ENABLE_GAMESCOPE_WSI",
        "DISABLE_GAMESCOPE_WSI",
        "GTK_USE_PORTAL",
        "PIPEWIRE_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
        "XCURSOR_PATH",
        "XDG_DATA_DIRS",
        "XDG_CONFIG_DIRS",
        "XDG_RUNTIME_DIR",
        "XDG_SESSION_ID",
    ):
        environment.pop(forbidden, None)
    binds: list[DesktopBind] = []

    def add(
        source: Path,
        destination: PurePosixPath | str,
        *,
        roots: tuple[Path, ...],
        kinds: tuple[int, ...],
        owner: int | None = None,
        require_access: bool = True,
    ) -> bool:
        checked = _validated_source(
            source,
            roots=roots,
            kinds=kinds,
            user=host_user,
            owner=owner,
            require_access=require_access,
        )
        if checked is None:
            return False
        resolved, metadata = checked
        binds.append(
            DesktopBind(
                destination=str(destination),
                source=resolved,
                device=metadata.st_dev,
                inode=metadata.st_ino,
            )
        )
        return True

    wayland = environment.pop("WAYLAND_DISPLAY", None)
    if wayland is not None:
        source = Path(wayland)
        if not source.is_absolute():
            if not SOCKET_NAME_PATTERN.fullmatch(wayland):
                raise core.SpacesError(_("Invalid Wayland display name."))
            source = runtime / wayland
        destination = root / "wayland" / source.name
        if add(
            source,
            destination,
            roots=(runtime,),
            kinds=(stat.S_IFSOCK,),
            owner=user.uid,
        ):
            environment["WAYLAND_DISPLAY"] = str(destination)

    display = environment.pop("DISPLAY", None)
    if display is not None:
        match = LOCAL_DISPLAY_PATTERN.fullmatch(display)
        if match is None:
            raise core.SpacesError(_("Only local X11 displays may be forwarded."))
        source = Path(f"/tmp/.X11-unix/X{match.group('number')}")
        if add(
            source,
            source,
            roots=(Path("/tmp/.X11-unix"),),
            kinds=(stat.S_IFSOCK,),
        ):
            environment["DISPLAY"] = display

    if "DISPLAY" in environment or "WAYLAND_DISPLAY" in environment:
        gamescope = _gamescope_binding(
            user, host_user, runtime, source_environment
        )
        if gamescope is not None:
            binds.append(gamescope)
            environment["GAMESCOPE_WAYLAND_DISPLAY"] = Path(
                gamescope.destination
            ).name
            environment["ENABLE_GAMESCOPE_WSI"] = "1"

    xauthority_value = source_environment.get("XAUTHORITY")
    if "DISPLAY" in environment:
        xauthority = (
            Path(xauthority_value)
            if xauthority_value
            else home / ".Xauthority"
        )
        if not xauthority.is_absolute():
            raise core.SpacesError(_("XAUTHORITY must be an absolute path."))
        destination = root / "xauthority"
        if add(
            xauthority,
            destination,
            roots=(home, runtime),
            kinds=(stat.S_IFREG,),
            owner=user.uid,
        ):
            environment["XAUTHORITY"] = str(destination)

    pulse_value = source_environment.get("PULSE_SERVER")
    pulse_source = runtime / "pulse" / "native"
    if pulse_value and pulse_value.startswith("unix:"):
        pulse_source = Path(pulse_value.removeprefix("unix:"))
    pulse_destination = root / "pulse" / "native"
    if add(
        pulse_source,
        pulse_destination,
        roots=(runtime,),
        kinds=(stat.S_IFSOCK,),
        owner=user.uid,
    ):
        environment["PULSE_SERVER"] = f"unix:{pulse_destination}"
    else:
        environment.pop("PULSE_SERVER", None)

    pipewire_remote = source_environment.get("PIPEWIRE_REMOTE", "pipewire-0")
    if not SOCKET_NAME_PATTERN.fullmatch(pipewire_remote):
        raise core.SpacesError(_("Invalid PipeWire remote name."))
    pipewire_root = root / "pipewire"
    if add(
        runtime / pipewire_remote,
        pipewire_root / pipewire_remote,
        roots=(runtime,),
        kinds=(stat.S_IFSOCK,),
        owner=user.uid,
    ):
        environment["PIPEWIRE_RUNTIME_DIR"] = str(pipewire_root)
        environment["PIPEWIRE_REMOTE"] = pipewire_remote
        add(
            runtime / f"{pipewire_remote}-manager",
            pipewire_root / f"{pipewire_remote}-manager",
            roots=(runtime,),
            kinds=(stat.S_IFSOCK,),
            owner=user.uid,
        )
    else:
        environment.pop("PIPEWIRE_REMOTE", None)
        environment.pop("PIPEWIRE_RUNTIME_DIR", None)

    config_value = source_environment.get("XDG_CONFIG_HOME")
    config = Path(config_value) if config_value else home / ".config"
    if not config.is_absolute():
        raise core.SpacesError(_("XDG_CONFIG_HOME must be an absolute path."))
    add(
        config / "kdeglobals",
        user.guest_home / ".config" / "kdeglobals",
        roots=(home,),
        kinds=(stat.S_IFREG,),
        owner=user.uid,
    )
    for name in CONFIG_DIRECTORIES:
        add(
            config / name,
            user.guest_home / ".config" / name,
            roots=(home,),
            kinds=(stat.S_IFDIR,),
            owner=user.uid,
        )
    layout = _gtk_decoration_layout(config, home, host_user, user.uid)
    if layout is not None:
        try:
            profile, database = _write_desktop_settings(
                generated_root, root, layout
            )
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning(
                _("Could not forward host desktop settings: %s."), error
            )
        else:
            profile_added = add(
                profile,
                root / "dconf" / "profile",
                roots=(generated_root,),
                kinds=(stat.S_IFREG,),
                require_access=False,
            )
            database_added = add(
                database,
                root / "dconf" / "spaces-host",
                roots=(generated_root,),
                kinds=(stat.S_IFREG,),
                require_access=False,
            )
            if profile_added and database_added:
                environment["DCONF_PROFILE"] = str(root / "dconf" / "profile")

    data_home_value = source_environment.get("XDG_DATA_HOME")
    data_home = Path(data_home_value) if data_home_value else home / ".local/share"
    if not data_home.is_absolute():
        raise core.SpacesError(_("XDG_DATA_HOME must be an absolute path."))
    data_roots: list[str] = []
    appearance_sources = (
        ("user", data_home, (home,), user.uid),
        ("local", Path("/usr/local/share"), (Path("/usr/local/share"),), None),
        ("system", Path("/usr/share"), (Path("/usr/share"),), None),
    )
    for label, source_root, roots, owner in appearance_sources:
        destination_root = root / "data" / label
        found = False
        for name in ("icons", "themes", "color-schemes"):
            found = (
                add(
                    source_root / name,
                    destination_root / name,
                    roots=roots,
                    kinds=(stat.S_IFDIR,),
                    owner=owner,
                )
                or found
            )
        if found:
            data_roots.append(str(destination_root))
    for label, source, kind in (
        ("legacy-icons", home / ".icons", "icons"),
        ("legacy-themes", home / ".themes", "themes"),
    ):
        destination_root = root / "data" / label
        if add(
            source,
            destination_root / kind,
            roots=(home,),
            kinds=(stat.S_IFDIR,),
            owner=user.uid,
        ):
            data_roots.append(str(destination_root))

    font_destinations: list[str] = []
    for label, source, roots, owner in (
        ("user", home / ".local/share/fonts", (home,), user.uid),
        ("legacy", home / ".fonts", (home,), user.uid),
        ("local", Path("/usr/local/share/fonts"), (Path("/usr/local/share"),), None),
        ("system", Path("/usr/share/fonts"), (Path("/usr/share"),), None),
    ):
        destination = root / "fonts" / label
        if add(
            source,
            destination,
            roots=roots,
            kinds=(stat.S_IFDIR,),
            owner=owner,
        ):
            font_destinations.append(str(destination))
    if font_destinations:
        generated_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        font_config = generated_root / "fonts.conf"
        directories = "".join(
            f"  <dir>{destination}</dir>\n"
            for destination in font_destinations
        )
        font_config.write_text(
            "<?xml version=\"1.0\"?>\n"
            "<!DOCTYPE fontconfig SYSTEM \"fonts.dtd\">\n"
            "<fontconfig>\n"
            f"{directories}"
            "  <include ignore_missing=\"yes\">/etc/fonts/fonts.conf</include>\n"
            "</fontconfig>\n",
            encoding="utf-8",
        )
        os.chmod(font_config, 0o644)
        if add(
            font_config,
            root / "fonts.conf",
            roots=(generated_root,),
            kinds=(stat.S_IFREG,),
            require_access=False,
        ):
            environment["FONTCONFIG_FILE"] = str(root / "fonts.conf")

    open_data_root = generated_root / "open-data"
    space_home = getattr(user, "space_home", None)
    mime_sources: list[tuple[Path, Path]] = []
    if rootfs is not None:
        mime_sources.extend(
            (
                (rootfs / "usr/share/mime/types", rootfs),
                (rootfs / "usr/local/share/mime/types", rootfs),
            )
        )
    if space_home is not None:
        guest_types = str(
            user.guest_home / ".local" / "share" / "mime" / "types"
        )
        active = [
            mapping
            for mapping in open_mappings
            if guest_types == mapping.destination
            or guest_types.startswith(mapping.destination.rstrip("/") + "/")
        ]
        if active:
            mapping = max(active, key=lambda item: len(item.destination))
            relative = guest_types[len(mapping.destination) :].lstrip("/")
            mime_sources.append(
                (mapping.source / relative, mapping.source)
            )
        else:
            mime_sources.append(
                (
                    space_home / ".local/share/mime/types",
                    space_home,
                )
            )
    _write_open_data(open_data_root, tuple(mime_sources))
    add(
        open_data_root,
        root / "open-data",
        roots=(generated_root,),
        kinds=(stat.S_IFDIR,),
        require_access=False,
    )
    environment["XDG_DATA_DIRS"] = ":".join(
        [str(root / "open-data"), *data_roots, "/usr/local/share", "/usr/share"]
    )
    if data_roots:
        environment["XCURSOR_PATH"] = ":".join(
            [
                *(f"{item}/icons" for item in data_roots),
                "/usr/local/share/icons",
                "/usr/share/icons",
            ]
        )
    current_desktop = environment.get("XDG_CURRENT_DESKTOP", "")
    desktops = [
        item
        for item in current_desktop.split(":")
        if item and item.casefold() != "spaces"
    ]
    environment["XDG_CURRENT_DESKTOP"] = ":".join(["Spaces", *desktops])
    # xdg-utils' generic backend falls through to $BROWSER when its optional
    # file(1) MIME detector is unavailable. Keep that stock fallback on the
    # same URI/file/directory-aware launcher instead of selecting a guest
    # browser.
    environment["BROWSER"] = "/run/spaces-host/bin/spaces-open"
    environment["XDG_CONFIG_DIRS"] = "/run/spaces-host/config:/etc/xdg"
    environment["XDG_SESSION_TYPE"] = selected.session_type
    environment["XDG_SESSION_CLASS"] = "user"
    return DesktopPlan(
        session_id=selected.session_id,
        binds=tuple(sorted(binds)),
        environment=environment,
        generated_root=generated_root if generated_root.exists() else None,
        open_mappings=open_mappings,
        mime_sources=tuple(mime_sources),
        open_data_root=open_data_root,
        accessibility=getattr(user, "accessibility", False),
    )


def _environment_path(space_name: str, uid: int) -> Path:
    core.validate_space_name(space_name)
    if not isinstance(uid, int) or isinstance(uid, bool) or uid < 0:
        raise core.SpacesError(_("Invalid desktop environment user ID."))
    return (
        core.STATE_ROOT
        / space_name
        / ENVIRONMENT_DIRECTORY
        / f"{uid}.json"
    )


def _environment_directory(space_name: str) -> Path:
    path = _environment_path(space_name, 0).parent
    path.mkdir(mode=0o700, exist_ok=True)
    metadata = path.lstat()
    expected_owner = 0 if os.geteuid() == 0 else os.getuid()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != expected_owner
        or metadata.st_mode & 0o077
    ):
        raise core.SpacesError(
            _("Unsafe desktop environment directory: {path}.", path=path)
        )
    return path


def _validate_desktop_environment(
    environment: object,
) -> dict[str, str]:
    if not isinstance(environment, dict):
        raise core.SpacesError(_("Invalid desktop environment data."))
    if any(
        not isinstance(name, str)
        or name not in DESKTOP_ENVIRONMENT
        or not _safe_value(value)
        for name, value in environment.items()
    ):
        raise core.SpacesError(_("Invalid desktop environment data."))
    return {
        name: value
        for name, value in sorted(environment.items())
        if isinstance(value, str)
    }


def _write_record(
    space_name: str,
    uid: int,
    state: str,
    session_id: str | None,
    environment: dict[str, str],
) -> None:
    if state not in STATUS_STATES:
        raise ValueError(state)
    if session_id is not None and not isinstance(session_id, str):
        raise core.SpacesError(_("Invalid desktop session ID."))
    validated = _validate_desktop_environment(environment)
    path = _environment_path(space_name, uid)
    directory = _environment_directory(space_name)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{uid}.",
        dir=directory,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(
                {
                    "environment": validated,
                    "session_id": session_id,
                    "state": state,
                },
                stream,
                separators=(",", ":"),
                sort_keys=True,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o600)
            if os.geteuid() == 0:
                os.fchown(stream.fileno(), 0, 0)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_record(
    space_name: str,
    uid: int,
    *,
    missing_ok: bool = False,
) -> tuple[str, str | None, dict[str, str]]:
    path = _environment_path(space_name, uid)
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except FileNotFoundError as error:
        if missing_ok:
            return "inactive", None, {}
        raise core.SpacesError(
            _("Desktop environment data is unavailable.")
        ) from error
    except OSError as error:
        raise core.SpacesError(
            _("Could not open desktop environment data: {error}", error=error)
        ) from error
    try:
        metadata = os.fstat(descriptor)
        expected_owner = 0 if os.geteuid() == 0 else os.getuid()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != expected_owner
            or metadata.st_mode & 0o077
        ):
            raise core.SpacesError(
                _("Unsafe desktop environment file: {path}.", path=path)
            )
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            descriptor = -1
            value = json.load(stream)
        if not isinstance(value, dict) or set(value) != {
            "environment",
            "session_id",
            "state",
        }:
            raise core.SpacesError(_("Invalid desktop environment data."))
        state = value["state"]
        session_id = value["session_id"]
        if state not in STATUS_STATES or (
            session_id is not None and not isinstance(session_id, str)
        ):
            raise core.SpacesError(_("Invalid desktop environment data."))
        environment = _validate_desktop_environment(value["environment"])
        return state, session_id, environment
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise core.SpacesError(
            _("Could not read desktop environment data: {error}", error=error)
        ) from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def set_status(
    space_name: str,
    uid: int,
    state: str,
    *,
    session_id: str | None = None,
) -> None:
    _previous_state, previous_session, environment = _read_record(
        space_name,
        uid,
        missing_ok=True,
    )
    if state == "inactive":
        environment = {}
        previous_session = None
    _write_record(
        space_name,
        uid,
        state,
        session_id if session_id is not None else previous_session,
        environment,
    )


def initialize_status(space_name: str, users: tuple[DesktopUser, ...]) -> None:
    for user in users:
        # Replace any record left by a service crash before this generation
        # becomes visible to ``spaces enter``.
        _write_record(
            space_name,
            user.uid,
            (
                "pending"
                if (
                    user.desktop
                    or getattr(user, "credential_agents", False)
                )
                and user.uid != 0
                else "inactive"
            ),
            None,
            {},
        )


def _status_record(space_name: str, uid: int) -> tuple[str, str | None]:
    state, session_id, _environment = _read_record(
        space_name,
        uid,
        missing_ok=True,
    )
    return state, session_id


def _read_status(space_name: str, uid: int) -> str:
    return _status_record(space_name, uid)[0]


def desktop_environment(
    space_name: str,
    uid: int,
    *,
    timeout: float = 30,
) -> dict[str, str]:
    """Wait through reconciliation and read its root-only session environment."""

    deadline = time.monotonic() + timeout
    while True:
        state, _session_id, environment = _read_record(
            space_name,
            uid,
            missing_ok=True,
        )
        if state == "inactive":
            return {}
        if state == "active":
            return environment
        if time.monotonic() >= deadline:
            raise core.SpacesError(
                _("Timed out waiting for host session forwarding to settle.")
            )
        time.sleep(0.05)


def polkit_agent(rootfs: Path) -> str | None:
    """Find a recognized executable guest polkit agent."""

    candidates = [rootfs / item.removeprefix("/") for item in POLKIT_AGENTS]
    candidates.extend(sorted(rootfs.glob(POLKIT_AGENT_GLOB)))
    resolved_root = rootfs.resolve(strict=True)
    expected_owner = 0 if os.geteuid() == 0 else os.getuid()
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
            metadata = resolved.stat()
        except (OSError, RuntimeError):
            continue
        if (
            resolved.is_relative_to(resolved_root)
            and stat.S_ISREG(metadata.st_mode)
            and metadata.st_uid == expected_owner
            and metadata.st_mode & 0o111
        ):
            return "/" + str(resolved.relative_to(resolved_root))
    return None


class DesktopController:
    """Reconcile login-scoped desktop resources for one running space."""

    def __init__(
        self,
        space_name: str,
        users: tuple[DesktopUser, ...],
        *,
        portals_enabled: bool = False,
    ) -> None:
        self.space_name = space_name
        self.users = {user.uid: user for user in users}
        self.rootfs = core.STATE_ROOT / space_name / "rootfs"
        self.space_home = core.STATE_ROOT / space_name / "home"
        self.portals_enabled = portals_enabled
        self.active: dict[int, _ActiveDesktop] = {}
        self.guest_sessions: set[int] = set()
        self.destination_users: dict[str, set[int]] = {}
        self.destination_sources: dict[str, tuple[int, int]] = {}

    def reconcile(
        self,
        user: DesktopUser,
        sessions: tuple[LoginSession, ...],
        open_mappings: tuple[OpenPathMapping, ...] = (),
        *,
        session_active: bool = True,
    ) -> None:
        credential_agents = getattr(user, "credential_agents", False)
        if (
            user.uid == 0
            or (not user.desktop and not credential_agents)
            or not session_active
        ):
            if user.uid in self.active or user.uid in self.guest_sessions:
                self.deactivate(user)
            return
        current = self.active.get(user.uid)
        if current is not None and (
            not user.desktop or not getattr(user, "accessibility", False)
        ):
            self._revoke_computer(user, current)
            if not user.desktop:
                self._revoke_accessibility(user, current)
        environment = host_manager_environment(user)
        selected = (
            select_graphical_session(sessions, environment)
            if user.desktop
            else None
        )
        if current is not None and (
            selected is None or selected.session_id != current.plan.session_id
        ):
            # Revoke before planning: an unrelated setup failure must never
            # preserve access to a superseded login or permission grant.
            self._revoke_computer(user, current)
            self._revoke_accessibility(user, current)
        if selected is None and not credential_agents:
            self.deactivate(user)
            return

        generation_id = (
            selected.session_id if selected is not None else "credentials"
        )
        generation = hashlib.sha256(
            generation_id.encode("utf-8")
        ).hexdigest()[:16]
        generated = (
            RUNTIME_ROOT
            / self.space_name
            / "desktop"
            / str(user.uid)
            / "generated"
            / generation
        )
        previous = current
        try:
            if selected is not None:
                plan = _plan(
                    user,
                    selected,
                    environment,
                    generated,
                    rootfs=self.rootfs,
                    open_mappings=open_mappings,
                )
                plan.environment["SPACES_NAME"] = self.space_name
                plan.environment["SPACES_INTEGRATION_BROKER"] = _broker_name(
                    self.space_name, user.uid, selected.session_id
                )
                if self.portals_enabled:
                    plan.environment["GTK_USE_PORTAL"] = "1"
            else:
                plan = DesktopPlan(
                    "credentials", (), {}, desktop=False
                )
            if credential_agents:
                credentials = _credential_plan(user, environment)
                plan = replace(
                    plan,
                    binds=tuple(
                        sorted((*plan.binds, *credentials.binds))
                    ),
                    environment={
                        **plan.environment,
                        **credentials.environment,
                    },
                )
        except Exception as error:
            self._remove_generated(
                DesktopPlan(generation_id, (), {}, generated)
            )
            set_status(
                self.space_name,
                user.uid,
                "active" if previous is not None else "inactive",
                session_id=(
                    previous.plan.session_id if previous is not None else None
                ),
            )
            raise DesktopSetupError(str(error)) from error
        if current is not None and (
            current.plan == plan or self._refresh_settings(user, current, plan)
        ):
            self._repair_accessibility(user, current)
            self._repair_portal(user, current)
            self._repair_computer(user, current)
            return
        set_status(self.space_name, user.uid, "pending")
        if previous is not None:
            self._deactivate(user, previous, remove_generated=False)
        try:
            activated = self._activate(user, plan)
        except DesktopRevocationError:
            set_status(self.space_name, user.uid, "inactive")
            raise
        except Exception as error:
            shared_generated_root = (
                previous is not None
                and plan.generated_root is not None
                and plan.generated_root == previous.plan.generated_root
            )
            if not shared_generated_root:
                self._remove_generated(plan)
            if previous is not None:
                try:
                    self.active[user.uid] = self._activate(
                        user,
                        replace(
                            previous.plan,
                            accessibility=(
                                previous.plan.accessibility
                                and getattr(user, "accessibility", False)
                                and selected is not None
                                and selected.session_id
                                == previous.plan.session_id
                            ),
                        ),
                    )
                except DesktopRevocationError:
                    set_status(self.space_name, user.uid, "inactive")
                    raise
                except Exception as rollback_error:
                    if shared_generated_root:
                        self._remove_generated(plan)
                    set_status(self.space_name, user.uid, "inactive")
                    raise DesktopSetupError(
                        _(
                            "Could not enable the updated host session "
                            "forwarding ({setup_error}) or restore the "
                            "previous generation ({rollback_error}).",
                            setup_error=error,
                            rollback_error=rollback_error,
                        )
                    ) from rollback_error
            else:
                set_status(self.space_name, user.uid, "inactive")
            raise DesktopSetupError(str(error)) from error
        self.active[user.uid] = activated
        if (
            previous is not None
            and previous.plan.generated_root != plan.generated_root
        ):
            self._remove_generated(previous.plan)

    def _refresh_settings(
        self, user: DesktopUser, current: _ActiveDesktop, plan: DesktopPlan
    ) -> bool:
        """Refresh appearance mounts without revoking login-scoped services.

        KDE atomically replaces kdeglobals when saving file-dialog settings.
        Its new inode needs a new bind, not a new accessibility/input session.
        Changes outside these settings still use the full teardown path.
        """

        if replace(plan, binds=current.plan.binds) != current.plan:
            return False
        previous = set(current.plan.binds)
        desired = set(plan.binds)
        removed = sorted(previous - desired)
        added = sorted(desired - previous)
        config = user.guest_home / ".config"
        settings = {
            config / name for name in (*CONFIG_FILES, *CONFIG_DIRECTORIES)
        }
        root = PurePosixPath(DESKTOP_ROOT / str(user.uid))
        settings.add(root / "fonts.conf")
        settings_roots = tuple(root / name for name in ("data", "fonts", "dconf"))
        for binding in (*removed, *added):
            destination = PurePosixPath(binding.destination)
            if destination not in settings and not any(
                destination.is_relative_to(prefix) for prefix in settings_roots
            ):
                return False

        # The portal broker holds descriptors for these file mappings. Retire
        # it before changing them; _repair_portal rebuilds just that bridge.
        # Never stop the graphical-session target or touch AT-SPI/SCU here.
        try:
            if current.portal is not None:
                current.portal.close()
                current.portal.socket_path.unlink(missing_ok=True)
                current.portal = None
            if current.portal_binding is not None:
                self._unmount(user.uid, current.portal_binding)
                current.portal_binding = None
            # Record each successful change immediately. If a source changes
            # again or a mount fails, reconciliation retries from the mounts
            # actually left in place, not an already-replaced source inode.
            for binding in removed:
                self._unmount(user.uid, binding)
                previous.remove(binding)
                current.plan = replace(current.plan, binds=tuple(sorted(previous)))
            for binding in added:
                self._mount(user.uid, binding)
                previous.add(binding)
                current.plan = replace(current.plan, binds=tuple(sorted(previous)))
        except Exception as error:
            raise DesktopSetupError(
                _("Could not refresh host desktop settings: {error}", error=error)
            ) from error
        current.plan = plan
        return True

    def deactivate(self, user: DesktopUser) -> None:
        current = self.active.get(user.uid)
        if current is None:
            self._stop_guest_session(user)
            set_status(self.space_name, user.uid, "inactive")
            return
        set_status(self.space_name, user.uid, "pending")
        self._deactivate(user, current)
        self._stop_guest_session(user)
        set_status(self.space_name, user.uid, "inactive")

    def close(self) -> None:
        for user in self.users.values():
            if user.uid in self.active:
                self.deactivate(user)
            elif (
                user.desktop
                or getattr(user, "credential_agents", False)
            ) and user.uid != 0:
                self.deactivate(user)

    def reconcile_portals(self) -> None:
        """Retry optional bus bridges without rebuilding desktop forwarding."""

        for current in self.active.values():
            if (
                current.plan.open_data_root is not None
                and _write_open_data(
                    current.plan.open_data_root,
                    current.plan.mime_sources,
                )
            ):
                logger.info(
                    _("Refreshed guest MIME defaults for {space}.", space=self.space_name)
                )
        for uid, current in tuple(self.active.items()):
            user = self.users.get(uid)
            if user is not None:
                self._repair_accessibility(user, current)
                self._repair_portal(user, current)
                self._repair_computer(user, current)

    def computer_descriptors(self) -> tuple[int, ...]:
        """Wake reconciliation when a dormant socket or its lease is ready."""
        return tuple(
            descriptor
            for current in self.active.values()
            if current.computer is not None
            for descriptor in [(current.computer.control or current.computer.listener).fileno()]
            if descriptor >= 0
        )

    def abandon(self) -> None:
        """Forget state after the machine has already removed its namespaces."""

        for current in self.active.values():
            if current.computer is not None:
                current.computer.close()
                current.computer.socket_path.unlink(missing_ok=True)
            if current.accessibility is not None:
                current.accessibility.close()
                current.accessibility.socket_path.unlink(missing_ok=True)
            if current.portal is not None:
                current.portal.close()
                current.portal.socket_path.unlink(missing_ok=True)
        self.active.clear()
        self.guest_sessions.clear()
        self.destination_users.clear()
        self.destination_sources.clear()
        for user in self.users.values():
            if (
                user.desktop
                or getattr(user, "credential_agents", False)
            ) and user.uid != 0:
                set_status(self.space_name, user.uid, "inactive")

    def _activate(
        self, user: DesktopUser, plan: DesktopPlan
    ) -> _ActiveDesktop:
        self._prepare_guest_root(user)
        mounted: list[DesktopBind] = []
        portal: PortalProxy | None = None
        portal_binding: DesktopBind | None = None
        graphical_session = False
        try:
            for binding in plan.binds:
                self._mount(user.uid, binding)
                mounted.append(binding)
            if self.portals_enabled and plan.desktop:
                try:
                    portal, portal_binding = start_portal_proxy(
                        self.space_name,
                        user,
                        plan.session_id,
                        plan,
                        self.rootfs,
                        self.space_home,
                    )
                    self._mount(user.uid, portal_binding)
                    mounted.append(portal_binding)
                except Exception as error:
                    if portal is not None:
                        portal.close()
                        portal.socket_path.unlink(missing_ok=True)
                    portal = None
                    portal_binding = None
                    logger.warning(
                        _(
                            "Could not enable host portals for {user}; "
                            "desktop forwarding will continue: {error}",
                            user=user.name,
                            error=error,
                        )
                    )
            _write_record(
                self.space_name,
                user.uid,
                "active",
                plan.session_id,
                plan.environment,
            )
        except Exception:
            if portal is not None:
                portal.close()
                portal.socket_path.unlink(missing_ok=True)
            cleanup_errors: list[Exception] = []
            for binding in reversed(mounted):
                try:
                    self._unmount(user.uid, binding)
                except Exception as cleanup_error:
                    cleanup_errors.append(cleanup_error)
            if cleanup_errors:
                cleanup_error = cleanup_errors[0]
                raise DesktopRevocationError(
                    _(
                        "Could not revoke a partially configured desktop "
                        "generation: {error}",
                        error=cleanup_error,
                    )
                ) from cleanup_error
            raise
        current = _ActiveDesktop(
            plan=plan,
            portal=portal,
            portal_binding=portal_binding,
            graphical_session=graphical_session,
        )
        self._repair_accessibility(user, current)
        if portal is not None:
            current.accessibility_activation = True
            try:
                self._start_graphical_session(
                    user, replace(plan, environment=self._active_environment(current))
                )
                current.graphical_session = True
            except Exception as error:
                logger.warning(
                    _("Could not activate the guest graphical session for {user}; retrying later: {error}",
                      user=user.name, error=error)
                )
        self._repair_computer(user, current)
        return current

    @staticmethod
    def _active_environment(current: _ActiveDesktop) -> dict[str, str]:
        environment = dict(current.plan.environment)
        if (
            current.accessibility is not None
            and current.accessibility_binding is not None
        ):
            environment["AT_SPI_BUS_ADDRESS"] = (
                "unix:path=" + current.accessibility_binding.destination
            )
        return environment

    def _publish_accessibility(
        self, user: DesktopUser, current: _ActiveDesktop
    ) -> None:
        current.accessibility_environment_dirty = True
        environment = self._active_environment(current)
        # The D-Bus activation API has no unset operation. Empty means native
        # discovery to libatspi, and removes the stale host address everywhere.
        address = environment.get("AT_SPI_BUS_ADDRESS", "")
        self._machine_user(
            user,
            [
                DBUS_UPDATE_ACTIVATION_ENVIRONMENT,
                "--systemd",
                f"AT_SPI_BUS_ADDRESS={address}",
            ],
        )
        _write_record(
            self.space_name,
            user.uid,
            "active",
            current.plan.session_id,
            environment,
        )
        current.accessibility_environment_dirty = False

    def _revoke_accessibility(
        self,
        user: DesktopUser,
        current: _ActiveDesktop,
    ) -> None:
        if (
            current.accessibility is None
            and current.accessibility_binding is None
            and not current.accessibility_environment_dirty
        ):
            return
        if current.accessibility is not None:
            # Closing the proxy revokes already-open connections, even if
            # unmounting the old generation fails.
            current.accessibility.close()
            current.accessibility.socket_path.unlink(missing_ok=True)
            current.accessibility = None
        current.accessibility_source = None
        try:
            self._publish_accessibility(user, current)
        except Exception as error:
            logger.warning(
                _(
                    "Could not clear accessibility environment for {user}: {error}",
                    user=user.name,
                    error=error,
                )
            )
            _write_record(
                self.space_name,
                user.uid,
                "active",
                current.plan.session_id,
                current.plan.environment,
            )
        if current.accessibility_binding is not None:
            try:
                self._unmount(user.uid, current.accessibility_binding)
            except Exception as error:
                raise DesktopRevocationError(
                    _(
                        "Could not remove the revoked accessibility socket: {error}",
                        error=error,
                    )
                ) from error
            current.accessibility_binding = None

    def _repair_accessibility(
        self, user: DesktopUser, current: _ActiveDesktop
    ) -> None:
        if not (
            current.plan.desktop
            and user.desktop
            and user.uid != 0
        ):
            try:
                self._revoke_accessibility(user, current)
            except Exception as cleanup_error:
                logger.warning(
                    _(
                        "Could not remove accessibility bridge for {user}: {error}",
                        user=user.name,
                        error=cleanup_error,
                    )
                )
            return
        proxy: PortalProxy | None = None
        try:
            source = discover_accessibility_bus(user)
            if (
                current.accessibility is not None
                and current.accessibility.process.poll() is None
                and current.accessibility_source == source
                and current.accessibility_binding is not None
            ):
                metadata = current.accessibility.socket_path.lstat()
                binding = current.accessibility_binding
                if (
                    stat.S_ISSOCK(metadata.st_mode)
                    and metadata.st_uid == user.uid
                    and (metadata.st_dev, metadata.st_ino)
                    == (binding.device, binding.inode)
                ):
                    return
            self._revoke_accessibility(user, current)
            proxy, binding = start_accessibility_proxy(
                self.space_name,
                user,
                current.plan.session_id,
                source,
                unrestricted=current.plan.accessibility,
            )
            self._mount(user.uid, binding)
            current.accessibility = proxy
            current.accessibility_binding = binding
            current.accessibility_source = source
            self._publish_accessibility(user, current)
        except Exception as error:
            if proxy is not None and current.accessibility is not proxy:
                proxy.close()
                proxy.socket_path.unlink(missing_ok=True)
            try:
                self._revoke_accessibility(user, current)
            except Exception as cleanup_error:
                logger.warning(
                    _(
                        "Could not remove failed accessibility bridge for {user}: {error}",
                        user=user.name,
                        error=cleanup_error,
                    )
                )
            logger.warning(
                _(
                    "Could not enable host accessibility for {user}; retrying "
                    "without affecting desktop forwarding: {error}",
                    user=user.name,
                    error=error,
                )
            )

    def _revoke_computer(self, user: DesktopUser, current: _ActiveDesktop) -> None:
        if current.computer is not None:
            # Revoke only this Space, waiting for active work to be neutralized.
            current.computer.close()
            current.computer.socket_path.unlink(missing_ok=True)
            current.computer = None
        if current.computer_binding is not None:
            try:
                self._unmount(user.uid, current.computer_binding)
            except Exception as error:
                raise DesktopRevocationError(
                    _("Could not remove the revoked computer-use socket: {error}", error=error)
                ) from error
            current.computer_binding = None

    def _repair_computer(self, user: DesktopUser, current: _ActiveDesktop) -> None:
        if not (user.desktop and current.plan.desktop and current.plan.accessibility
                and getattr(user, "accessibility", False) and user.uid != 0):
            self._revoke_computer(user, current)
            return
        # A missing validated Wayland bind cannot appear in this plan. A new
        # desktop generation clears this state when its resources change.
        if current.computer_unavailable:
            return
        service = current.computer
        binding = current.computer_binding
        if service is not None and binding is not None and service.alive():
            try:
                metadata = service.socket_path.lstat()
                executable = Path(COMPUTER_SERVICE).stat() if service.executable_identity else None
                if (stat.S_ISSOCK(metadata.st_mode) and metadata.st_uid == user.uid
                        and not metadata.st_mode & 0o077
                        and (executable is None or service.executable_identity
                             == (executable.st_dev, executable.st_ino))
                        and (metadata.st_dev, metadata.st_ino) == (binding.device, binding.inode)):
                    return
            except OSError:
                pass
        self._revoke_computer(user, current)
        service = None
        try:
            service, binding = start_computer_service(self.space_name, user, current.plan)
            self._mount(user.uid, binding)
            current.computer = service
            current.computer_binding = binding
        except Exception as error:
            if service is not None:
                service.close()
                service.socket_path.unlink(missing_ok=True)
            if isinstance(error, ComputerUnavailableError):
                current.computer_unavailable = True
                logger.warning(
                    _("Could not enable KWin computer use for {user}; waiting for the host desktop to change: {error}",
                      user=user.name, error=error)
                )
                return
            logger.warning(
                _("Could not enable KWin computer use for {user}; retrying without affecting desktop forwarding: {error}",
                  user=user.name, error=error)
            )

    def _repair_portal(
        self,
        user: DesktopUser,
        current: _ActiveDesktop,
    ) -> None:
        if not self.portals_enabled or not current.plan.desktop:
            return
        if (
            current.portal is not None
            and current.portal_binding is not None
            and current.portal.process.poll() is None
            and (
                current.portal.broker_process is None
                or current.portal.broker_process.poll() is None
            )
        ):
            try:
                metadata = current.portal.socket_path.lstat()
            except OSError:
                metadata = None
            if (
                metadata is not None
                and stat.S_ISSOCK(metadata.st_mode)
                and metadata.st_uid == user.uid
                and (metadata.st_dev, metadata.st_ino)
                == (
                    current.portal_binding.device,
                    current.portal_binding.inode,
                )
            ):
                if not current.graphical_session:
                    current.accessibility_activation = True
                    try:
                        self._start_graphical_session(
                            user,
                            replace(
                                current.plan,
                                environment=self._active_environment(current),
                            ),
                        )
                        current.graphical_session = True
                    except Exception as error:
                        logger.warning(
                            _(
                                "Could not activate the guest graphical "
                                "session for {user}; retrying later: {error}",
                                user=user.name,
                                error=error,
                            )
                        )
                return

        if current.portal_binding is not None:
            try:
                self._unmount(user.uid, current.portal_binding)
                current.portal_binding = None
            except Exception as error:
                logger.warning(
                    _(
                        "Could not revoke the failed host portal bridge for "
                        "{user}; retrying later: {error}",
                        user=user.name,
                        error=error,
                    )
                )
                return
        if current.portal is not None:
            current.portal.close()
            current.portal.socket_path.unlink(missing_ok=True)
        current.portal = None
        current.portal_binding = None

        portal: PortalProxy | None = None
        try:
            portal, binding = start_portal_proxy(
                self.space_name,
                user,
                current.plan.session_id,
                current.plan,
                self.rootfs,
                self.space_home,
            )
            self._mount(user.uid, binding)
        except Exception as error:
            if portal is not None:
                portal.close()
                portal.socket_path.unlink(missing_ok=True)
            logger.warning(
                _(
                    "Could not enable host portals for {user}; retrying "
                    "without affecting desktop forwarding: {error}",
                    user=user.name,
                    error=error,
                )
            )
            return
        graphical_session = False
        current.accessibility_activation = True
        try:
            self._start_graphical_session(
                user,
                replace(
                    current.plan, environment=self._active_environment(current)
                ),
            )
            graphical_session = True
        except Exception as error:
            logger.warning(
                _(
                    "Could not activate the guest graphical session for "
                    "{user}; retrying later: {error}",
                    user=user.name,
                    error=error,
                )
            )
        current.portal = portal
        current.portal_binding = binding
        current.graphical_session = graphical_session

    def _deactivate(
        self,
        user: DesktopUser,
        current: _ActiveDesktop,
        *,
        remove_generated: bool = True,
    ) -> None:
        self._revoke_computer(user, current)
        if current.accessibility_activation:
            try:
                self._machine_user(
                    user, ["/usr/bin/systemctl", "--user", "stop", "spaces-portal.service"]
                )
                self._machine_user(
                    user, ["/run/spaces-host/bin/spaces-portal", "--remove-accessibility"]
                )
                current.accessibility_activation = False
            except Exception as error:
                logger.warning(
                    _("Could not restore native guest accessibility for {user}: {error}",
                      user=user.name, error=error)
                )
        self._revoke_accessibility(user, current)
        if self.portals_enabled and current.plan.desktop:
            try:
                self._machine_user(
                    user,
                    [
                        "/usr/bin/systemctl",
                        "--user",
                        "--no-block",
                        "stop",
                        GRAPHICAL_SESSION_TARGET,
                    ],
                )
            except Exception as error:
                logger.warning(
                    _(
                        "Could not stop the guest graphical session for "
                        "{user}; revoking desktop forwarding anyway: {error}",
                        user=user.name,
                        error=error,
                    )
                )
        try:
            if current.portal_binding is not None:
                self._unmount(user.uid, current.portal_binding)
                current.portal_binding = None
            for binding in reversed(current.plan.binds):
                self._unmount(user.uid, binding)
        except Exception as error:
            raise DesktopRevocationError(
                _(
                    "Could not safely revoke host session forwarding for {user}: "
                    "{error}",
                    user=user.name,
                    error=error,
                )
            ) from error
        finally:
            if current.portal is not None:
                current.portal.close()
                current.portal.socket_path.unlink(missing_ok=True)
                current.portal = None
        self.active.pop(user.uid, None)
        if remove_generated:
            self._remove_generated(current.plan)

    def _start_graphical_session(
        self, user: DesktopUser, plan: DesktopPlan
    ) -> None:
        self._machine_user(
            user,
            [
                DBUS_UPDATE_ACTIVATION_ENVIRONMENT,
                "--systemd",
                *sorted(name for name in plan.environment if name != "AT_SPI_BUS_ADDRESS"),
                "AT_SPI_BUS_ADDRESS="
                + plan.environment.get("AT_SPI_BUS_ADDRESS", ""),
            ],
            environment=plan.environment,
        )
        self._machine_user(
            user, ["/run/spaces-host/bin/spaces-portal", "--install-accessibility"]
        )
        try:
            self._machine_user(
                user, ["/usr/bin/systemctl", "--user", "stop", "at-spi-dbus-bus.service"]
            )
        except Exception:
            # Some guests have no native launcher; direct launchers allow
            # replacement by spaces-portal's org.a11y.Bus ownership request.
            pass
        self._machine_user(
            user, ["/usr/bin/systemctl", "--user", "start", "spaces-portal.service"]
        )
        try:
            self._machine_user(
                user, ["/run/spaces-host/bin/spaces-portal", "--check-accessibility"]
            )
        except Exception as error:
            logger.warning(
                _("Guest accessibility is not ready for {user}; desktop forwarding will continue: {error}",
                  user=user.name, error=error)
            )
        self._machine_user(
            user,
            [
                "/usr/bin/systemctl",
                "--user",
                "start",
                GRAPHICAL_SESSION_TARGET,
            ],
        )

    @staticmethod
    def _remove_generated(plan: DesktopPlan) -> None:
        root = plan.generated_root
        if root is None:
            return
        try:
            (root / "fonts.conf").unlink(missing_ok=True)
            if plan.open_data_root is not None:
                applications = plan.open_data_root / "applications"
                (applications / OPEN_DESKTOP_ID).unlink(missing_ok=True)
                (applications / "mimeapps.list").unlink(missing_ok=True)
                applications.rmdir()
                plan.open_data_root.rmdir()
            root.rmdir()
            root.parent.rmdir()
        except OSError:
            pass

    def _prepare_guest_root(self, user: DesktopUser) -> None:
        # A one-shot PAM command only keeps the guest user manager alive
        # until logind's stop delay expires. Its teardown removes the GPG
        # bind and forgets D-Bus activation state, even though the host login
        # and our plan have not changed. Hold a PAM session for the lifetime
        # of forwarding, including across plan updates. Type=exec waits for
        # PAM to establish /run/user/<uid> before we mount anything beneath it.
        if user.uid not in self.guest_sessions:
            self._machine_root(
                [
                    SYSTEMD_RUN,
                    f"--unit=spaces-session-{user.uid}",
                    "--collect",
                    "--property=Type=exec",
                    f"--property=User={user.uid}",
                    "--property=PAMName=login",
                    "/usr/bin/sleep",
                    "infinity",
                ]
            )
            self.guest_sessions.add(user.uid)
        self._machine_root(
            [
                "/usr/bin/install",
                "-d",
                "-m",
                "0700",
                "-o",
                str(user.uid),
                "-g",
                str(user.gid),
                str(DESKTOP_ROOT / str(user.uid)),
                str(CREDENTIAL_ROOT / str(user.uid)),
                f"/run/user/{user.uid}",
                f"/run/user/{user.uid}/gnupg",
            ]
        )

    def _stop_guest_session(self, user: DesktopUser) -> None:
        if user.uid not in self.guest_sessions:
            return
        self._machine_root(
            [SYSTEMCTL, "stop", f"spaces-session-{user.uid}.service"]
        )
        self.guest_sessions.remove(user.uid)

    def _mount(self, uid: int, binding: DesktopBind) -> None:
        identity = (binding.device, binding.inode)
        users = self.destination_users.get(binding.destination)
        if users is not None:
            if self.destination_sources[binding.destination] != identity:
                raise core.SpacesError(
                    _(
                        "Session destination {path} is already bound to a "
                        "different source.",
                        path=binding.destination,
                    )
                )
            users.add(uid)
            return
        descriptor = os.open(
            binding.source, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW
        )
        try:
            metadata = os.fstat(descriptor)
            if (metadata.st_dev, metadata.st_ino) != identity:
                raise SessionResourceChangedError(
                    _(
                        "Host session resource {source} changed before it "
                        "could be mounted at {destination}.",
                        source=binding.source,
                        destination=binding.destination,
                    )
                )
            subprocess.run(
                [
                    MACHINECTL,
                    "--quiet",
                    "--no-ask-password",
                    "--mkdir",
                    "--read-only",
                    "bind",
                    self.space_name,
                    f"/proc/{os.getpid()}/fd/{descriptor}",
                    binding.destination,
                ],
                check=True,
            )
        finally:
            os.close(descriptor)
        self.destination_users[binding.destination] = {uid}
        self.destination_sources[binding.destination] = identity

    def _unmount(self, uid: int, binding: DesktopBind) -> None:
        users = self.destination_users.get(binding.destination)
        if users is None or uid not in users:
            return
        if len(users) > 1:
            users.remove(uid)
            return
        # Lazy detachment is intentional: GUI clients frequently keep socket
        # descriptors open while the login disappears. Existing users may
        # finish, but no process can open the revoked host path afterward.
        self._machine_root(
            ["/usr/bin/umount", "--lazy", "--", binding.destination]
        )
        self.destination_users.pop(binding.destination, None)
        self.destination_sources.pop(binding.destination, None)

    def _machine_root(self, command: list[str]) -> None:
        subprocess.run(
            [
                MACHINECTL,
                "--quiet",
                "--uid=root",
                "--",
                "shell",
                self.space_name,
                *command,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

    def _machine_user(
        self,
        user: DesktopUser,
        command: list[str],
        *,
        environment: dict[str, str] | None = None,
    ) -> None:
        subprocess.run(
            [
                MACHINECTL,
                "--quiet",
                f"--uid={user.name}",
                *(
                    f"--setenv={name}={value}"
                    for name, value in sorted((environment or {}).items())
                ),
                "--",
                "shell",
                self.space_name,
                *command,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
