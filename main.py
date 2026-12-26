import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time

import decky

FLATPAK_APP_ID = "org.deskflow.deskflow"
CORE_BINARY = "deskflow-core"
DEFAULT_PORT = 24800

# Executables that are genuinely Deskflow. Used for process identification, so
# anything not listed here is never signalled.
DESKFLOW_EXECUTABLES = frozenset(
    {"deskflow", "deskflow-client", "deskflow-server", "deskflow-core"}
)
# Wrappers a Flatpak launch may sit behind.
FLATPAK_LAUNCHERS = frozenset(
    {"flatpak", "bwrap", "dbus-run-session", "xdg-dbus-proxy", "flatpak-session-helper"}
)
# Interpreters, used so a Deskflow shipped as a wrapper script is still
# identified by the script name in argv[1].
INTERPRETERS = frozenset({"sh", "bash", "dash", "zsh", "ash", "env", "python", "python3"})

# Processes of the graphical session whose environment tells us which display
# to use. Steam exists in both Gaming Mode and Desktop Mode, so it goes first.
SESSION_PROCESSES = ("steam", "gamescope", "plasmashell", "kwin_wayland", "kwin_x11")
# Only these are copied from the session. Steam's full environment carries the
# Steam runtime's LD_LIBRARY_PATH and the overlay LD_PRELOAD, which must not leak
# into Deskflow.
SESSION_ENV_KEYS = (
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_SESSION_TYPE",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_DESKTOP",
    "XDG_DATA_DIRS",
    "HYPRLAND_INSTANCE_SIGNATURE",
    "LANG",
    "LC_ALL",
)

# Turns XTest calls into uinput events (AUR: extest).
EXTEST_LIBRARY = "/usr/lib/libextest.so"

# Steam/Decky need a moment before the gamescope display is usable.
AUTOSTART_DELAY = 8
WATCHDOG_INTERVAL = 4
# A process that stayed up this long is considered healthy and resets the backoff.
HEALTHY_RUNTIME = 30
MAX_BACKOFF = 60
STOP_GRACE_PERIOD = 5
FLATPAK_CACHE_TTL = 60
LOG_MAX_BYTES = 512 * 1024
LOG_KEEP_BYTES = 64 * 1024

LOG_LEVELS = ("ERROR", "WARNING", "NOTE", "INFO", "DEBUG", "DEBUG1", "DEBUG2")

DEFAULT_SETTINGS = {
    "autostart": True,
    "keep_alive": True,
    "role": "client",
    # Client: host of the Deskflow server. Empty: use the Deskflow app's setting.
    "server": "",
    # Server: local address to listen on. Empty: all interfaces.
    "interface": "",
    # Empty: use the Deskflow app's setting.
    "port": "",
    "screen_name": "",
    # Server: path to an external layout file. Empty: the layout from the app.
    "config": "",
    "log_level": "INFO",
}


class DeskflowNotFound(Exception):
    pass


class NoSession(Exception):
    pass


# ---------------------------------------------------------------------- paths
def _settings_dir() -> str:
    return getattr(decky, "DECKY_PLUGIN_SETTINGS_DIR", None) or os.path.join(
        decky.DECKY_HOME, "settings", "DeskflowAutostart"
    )


def _runtime_dir() -> str:
    return getattr(decky, "DECKY_PLUGIN_RUNTIME_DIR", None) or os.path.join(
        decky.DECKY_HOME, "data", "DeskflowAutostart"
    )


def _settings_path() -> str:
    return os.path.join(_settings_dir(), "settings.json")


def _state_path() -> str:
    return os.path.join(_runtime_dir(), "state.json")


def _child_log_path() -> str:
    return os.path.join(_runtime_dir(), "deskflow.log")


def _user_home() -> str:
    return getattr(decky, "DECKY_USER_HOME", None) or os.path.expanduser("~")


def _native_config_dir() -> str:
    return os.path.join(_user_home(), ".config", "Deskflow")


def _flatpak_config_dir() -> str:
    return os.path.join(_user_home(), ".var", "app", FLATPAK_APP_ID, "config", "Deskflow")


# ----------------------------------------------------------------------- json
def _write_json(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2)
    os.replace(tmp_path, path)


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        decky.logger.warning("Could not read %s: %s", path, err)
        return {}
    return payload if isinstance(payload, dict) else {}


def _normalise(settings: dict) -> dict:
    clean = dict(DEFAULT_SETTINGS)
    for key in DEFAULT_SETTINGS:
        if key in settings:
            clean[key] = settings[key]
    if clean["role"] not in ("client", "server"):
        clean["role"] = DEFAULT_SETTINGS["role"]
    for key in ("autostart", "keep_alive"):
        clean[key] = bool(clean[key])
    for key in ("server", "interface", "port", "screen_name", "config", "log_level"):
        value = clean[key]
        clean[key] = "" if value is None else str(value).strip()
    if clean["port"]:
        try:
            port = int(clean["port"])
            clean["port"] = str(port) if 0 < port < 65536 else ""
        except ValueError:
            clean["port"] = ""
    if clean["log_level"] not in LOG_LEVELS:
        clean["log_level"] = DEFAULT_SETTINGS["log_level"]
    return clean


# ----------------------------------------------------------- Deskflow install
def _find_binary(name: str):
    found = shutil.which(name)
    if found:
        return found
    for base in (os.path.join(_user_home(), ".local", "bin"), "/usr/local/bin", "/usr/bin"):
        candidate = os.path.join(base, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


_flatpak_cache = {"checked_at": 0.0, "installed": False}


def _flatpak_installed() -> bool:
    """Cached, because the panel polls get_status() and flatpak list is slow."""
    now = time.monotonic()
    if _flatpak_cache["checked_at"] and now - _flatpak_cache["checked_at"] < FLATPAK_CACHE_TTL:
        return _flatpak_cache["installed"]
    installed = False
    if shutil.which("flatpak"):
        try:
            result = subprocess.run(
                ["flatpak", "list", "--app", "--columns=application"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            installed = FLATPAK_APP_ID in result.stdout.split()
        except (OSError, subprocess.SubprocessError) as err:
            decky.logger.debug("flatpak list failed: %s", err)
    _flatpak_cache.update({"checked_at": now, "installed": installed})
    return installed


def _launcher():
    """How to run deskflow-core, or None when Deskflow is not installed.

    Deskflow 1.18+ ships a single core binary that takes the mode as a positional
    argument and reads everything else from a QSettings INI file.
    """
    path = _find_binary(CORE_BINARY)
    if path:
        return {
            "kind": "native",
            "label": path,
            "argv": [path],
            "config_dir": _native_config_dir(),
        }
    if _flatpak_installed():
        return {
            "kind": "flatpak",
            "label": f"Flatpak ({FLATPAK_APP_ID})",
            "argv": ["flatpak", "run", f"--command={CORE_BINARY}", FLATPAK_APP_ID],
            "config_dir": _flatpak_config_dir(),
        }
    return None


# ------------------------------------------------------------ QSettings INI
_SECTION_RE = re.compile(r"^\s*\[(.+)\]\s*$")


def _ini_quote(value: str) -> str:
    # QSettings reads a bare comma as a list separator, and strips unquoted
    # surrounding whitespace, so such values have to be quoted.
    if value == "" or re.search(r'[,;"\\=]', value) or value != value.strip():
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


def _ini_get(text: str, section: str, key: str):
    current = None
    for line in text.splitlines():
        match = _SECTION_RE.match(line)
        if match:
            current = match.group(1)
            continue
        if current == section and "=" in line:
            name, _, value = line.partition("=")
            if name.strip() == key:
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] == '"':
                    value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                return value
    return None


def _ini_set(text: str, section: str, key: str, value: str) -> str:
    """Set one key in a QSettings INI document, keeping everything else."""
    lines = text.splitlines()
    entry = f"{key}={_ini_quote(value)}"
    current = None
    section_end = None
    for index, line in enumerate(lines):
        match = _SECTION_RE.match(line)
        if match:
            if current == section:
                break
            current = match.group(1)
            if current == section:
                section_end = index + 1
            continue
        if current == section:
            if line.strip():
                section_end = index + 1
            if "=" in line and line.partition("=")[0].strip() == key:
                lines[index] = entry
                return "\n".join(lines) + "\n"
    if section_end is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines += [f"[{section}]", entry]
    else:
        lines.insert(section_end, entry)
    return "\n".join(lines) + "\n"


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def _base_config_path(launcher) -> str:
    directory = launcher["config_dir"] if launcher else _native_config_dir()
    return os.path.join(directory, "Deskflow.conf")


def _generated_config_path(launcher) -> str:
    # A Flatpak can only see its own data, so the file goes next to its config.
    if launcher and launcher["kind"] == "flatpak":
        return os.path.join(launcher["config_dir"], "decky-autostart.conf")
    return os.path.join(_runtime_dir(), "deskflow-settings.conf")


def _describe_base_config(launcher) -> dict:
    path = _base_config_path(launcher)
    text = _read_text(path)
    return {
        "path": path,
        "exists": bool(text),
        "remote_host": _ini_get(text, "client", "remoteHost") or "",
        "port": _ini_get(text, "core", "port") or str(DEFAULT_PORT),
        "computer_name": _ini_get(text, "core", "computerName") or "",
        "tls": (_ini_get(text, "security", "tlsEnabled") or "false").lower() == "true",
    }


def _write_generated_config(settings: dict, launcher) -> str:
    """Write the INI deskflow-core is started with.

    It starts as a copy of the Deskflow app's own settings, so the screen layout,
    TLS certificate and every other option configured in Desktop Mode carry over,
    and only what the panel sets is overridden.
    """
    text = _read_text(_base_config_path(launcher))
    overrides = [("log", "level", settings["log_level"])]
    if settings["port"]:
        overrides.append(("core", "port", settings["port"]))
    if settings["screen_name"]:
        overrides.append(("core", "computerName", settings["screen_name"]))
    if settings["role"] == "client":
        if settings["server"]:
            overrides.append(("client", "remoteHost", settings["server"]))
    else:
        if settings["interface"]:
            overrides.append(("core", "interface", settings["interface"]))
        if settings["config"]:
            overrides.append(("server", "externalConfig", "true"))
            overrides.append(("server", "externalConfigFile", settings["config"]))
    for section, key, value in overrides:
        text = _ini_set(text, section, key, value)

    path = _generated_config_path(launcher)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(tmp_path, path)
    return path


# -------------------------------------------------------------- session env
def _read_environ(pid: int) -> dict:
    try:
        with open(f"/proc/{pid}/environ", "rb") as handle:
            raw = handle.read().decode("utf-8", "replace")
    except OSError:
        return {}
    env = {}
    for item in raw.split("\0"):
        key, sep, value = item.partition("=")
        if sep:
            env[key] = value
    return env


def _read_comm(pid: int) -> str:
    try:
        with open(f"/proc/{pid}/comm", "r", encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _x_display_alive(display: str) -> bool:
    match = re.match(r"^[^:]*:(\d+)", display or "")
    if not match:
        return False
    return os.path.exists(f"/tmp/.X11-unix/X{match.group(1)}")


def _session_env():
    """The display environment of the user's running graphical session.

    Decky starts plugins from a system service, so they have no DISPLAY at all,
    and Deskflow aborts immediately without one. The values are taken from the
    session's own processes, which also follows Gaming Mode <-> Desktop Mode
    switches.
    """
    own_uid = os.getuid()
    candidates = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        comm = _read_comm(pid)
        if comm not in SESSION_PROCESSES or comm in candidates:
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != own_uid:
                continue
        except OSError:
            continue
        env = _read_environ(pid)
        if env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"):
            candidates[comm] = env
    for comm in SESSION_PROCESSES:
        env = candidates.get(comm)
        if not env:
            continue
        display = env.get("DISPLAY", "")
        if env.get("WAYLAND_DISPLAY") or _x_display_alive(display):
            session = {key: env[key] for key in SESSION_ENV_KEYS if env.get(key)}
            session["_source"] = comm
            return session
    return None


def _child_env(session: dict) -> dict:
    # A clean environment: Decky is a PyInstaller bundle and its LD_LIBRARY_PATH
    # points into the bundle, which breaks Qt in the child.
    home = _user_home()
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/bin:/bin",
        "HOME": home,
        "USER": getattr(decky, "DECKY_USER", None) or os.environ.get("USER", "deck"),
        "LOGNAME": getattr(decky, "DECKY_USER", None) or os.environ.get("USER", "deck"),
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
        "LANG": "C.UTF-8",
    }
    env.update({key: value for key, value in session.items() if not key.startswith("_")})
    return env


def _hyprland_client_env(session: dict) -> dict:
    """Extra environment for a native client in a Hyprland session.

    Deskflow's Wayland client needs the RemoteDesktop portal, which Hyprland's
    portal backend does not implement, so it exits right after starting. Its X11
    backend injects input through XTest instead, and extest forwards that to
    uinput, which reaches Wayland windows too. WAYLAND_DISPLAY has to stay set:
    extest uses it to read the screen size.
    """
    if "hyprland" not in session.get("XDG_CURRENT_DESKTOP", "").lower().split(":"):
        return {}
    if not session.get("DISPLAY"):
        return {}
    if not os.path.isfile(EXTEST_LIBRARY):
        decky.logger.warning(
            "%s not found; Deskflow needs the extest package under Hyprland", EXTEST_LIBRARY
        )
        return {}
    return {
        "XDG_SESSION_TYPE": "x11",
        "QT_QPA_PLATFORM": "xcb",
        "LD_PRELOAD": EXTEST_LIBRARY,
    }


def _hyprland_displays(session: dict):
    """Name, position, size, scale and rotation of every display, or None if unknown."""
    try:
        result = subprocess.run(
            ["hyprctl", "-i", session.get("HYPRLAND_INSTANCE_SIGNATURE") or "0", "monitors", "-j"],
            env=_child_env(session),
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        keys = ("name", "x", "y", "width", "height", "scale", "transform")
        return sorted([monitor[key] for key in keys] for monitor in json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as err:
        decky.logger.debug("Could not read the displays: %s", err)
        return None


# ------------------------------------------------------------------- procfs
def _read_cmdline(pid: int) -> list:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            raw = handle.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return []
    return [part for part in raw.split("\0") if part]


def _executable_names(argv: list) -> list:
    names = [os.path.basename(argv[0])]
    if names[0] in INTERPRETERS and len(argv) > 1:
        names.append(os.path.basename(argv[1]))
    return names


def _is_deskflow_process(argv: list) -> bool:
    """Match on the executable itself, never on a substring of the whole command.

    A path that merely contains "deskflow" (this plugin's own directory, a log
    file, a Steam shortcut name) must never be treated as Deskflow, or stopping
    it would signal an unrelated process.
    """
    if not argv:
        return False
    names = _executable_names(argv)
    if any(name in DESKFLOW_EXECUTABLES for name in names):
        return True
    if names[0] in FLATPAK_LAUNCHERS and any(FLATPAK_APP_ID in arg for arg in argv):
        return True
    return False


def _proc_stat_fields(pid: int) -> list:
    """The fields of /proc/<pid>/stat that follow the (comm) field."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
            stat = handle.read()
    except (OSError, ValueError):
        return []
    try:
        return stat[stat.rindex(")") + 1:].split()
    except ValueError:
        return []


def _parent_pid(pid: int) -> int:
    fields = _proc_stat_fields(pid)
    try:
        return int(fields[1]) if len(fields) >= 2 else 0
    except ValueError:
        return 0


def _proc_state(pid: int) -> str:
    fields = _proc_stat_fields(pid)
    return fields[0] if fields else ""


def _proc_starttime(pid: int) -> int:
    """Kernel start time of a pid; paired with the pid it identifies one process."""
    fields = _proc_stat_fields(pid)
    if len(fields) < 20:
        return 0
    try:
        return int(fields[19])
    except ValueError:
        return 0


def _protected_pids() -> set:
    """Pids this plugin must never signal: itself, its ancestors, and pid 1.

    The ancestors are the Decky/Steam processes that keep the session alive.
    """
    protected = {1, os.getpid(), os.getpgrp()}
    seen = set()
    pid = os.getpid()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        parent = _parent_pid(pid)
        if parent <= 0:
            break
        protected.add(parent)
        pid = parent
    return protected


def _iter_deskflow_processes():
    """Yield (pid, argv) for running Deskflow processes owned by this user."""
    own_pid = os.getpid()
    own_pgid = os.getpgrp()
    own_uid = os.getuid()
    protected = _protected_pids()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == own_pid or pid in protected:
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != own_uid:
                continue
        except OSError:
            continue
        argv = _read_cmdline(pid)
        if not _is_deskflow_process(argv):
            continue
        if _proc_state(pid) == "Z":
            continue
        try:
            if os.getpgid(pid) == own_pgid:
                continue
        except (ProcessLookupError, OSError):
            continue
        yield pid, argv


def _reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def _alive(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if _proc_state(pid) == "Z":
        _reap(pid)
        return False
    return True


def _recorded_pid(state: dict):
    """The pid from the state file, only if it is still the process we started."""
    pid = state.get("pid")
    if not isinstance(pid, int) or pid <= 1 or not _alive(pid):
        return None
    expected_start = state.get("starttime")
    if isinstance(expected_start, int) and expected_start > 0:
        if _proc_starttime(pid) != expected_start:
            return None
        return pid
    if not _is_deskflow_process(_read_cmdline(pid)):
        return None
    return pid


def _group_pids(pgid: int) -> list:
    """Pids in a process group: a Flatpak launch puts deskflow-core under bwrap."""
    pids = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                if os.getpgid(int(entry)) == pgid:
                    pids.append(int(entry))
            except (ProcessLookupError, OSError):
                pass
    return pids


# --------------------------------------------------------------- connection
_TCP_ESTABLISHED = "01"
_TCP_LISTEN = "0A"


def _socket_inodes(pids) -> set:
    inodes = set()
    for pid in pids:
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
    return inodes


def _tcp_sockets(pids):
    """(local_port, remote_port, state) of the TCP sockets the pids hold."""
    inodes = _socket_inodes(pids)
    if not inodes:
        return []
    found = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, "r", encoding="ascii", errors="replace") as handle:
                next(handle, None)
                for line in handle:
                    parts = line.split()
                    if len(parts) < 10 or parts[9] not in inodes:
                        continue
                    local_port = int(parts[1].rsplit(":", 1)[1], 16)
                    remote_port = int(parts[2].rsplit(":", 1)[1], 16)
                    found.append((local_port, remote_port, parts[3]))
        except OSError:
            continue
    return found


def _connection(role: str, port: int, pids) -> dict:
    """Connection state, read from the sockets rather than the log.

    deskflow-core 1.27 only logs "connected to server" at DEBUG level, so the log
    cannot be relied on at the default level.
    """
    sockets = _tcp_sockets(pids)
    if role == "client":
        connected = any(
            state == _TCP_ESTABLISHED and remote == port for _, remote, state in sockets
        )
        return {"state": "connected" if connected else "connecting", "peers": int(connected)}
    listening = any(state == _TCP_LISTEN and local == port for local, _, state in sockets)
    peers = sum(1 for local, _, state in sockets if state == _TCP_ESTABLISHED and local == port)
    if peers:
        return {"state": "connected", "peers": peers}
    return {"state": "listening" if listening else "starting", "peers": 0}


# ---------------------------------------------------------------------- log
def _tail_lines(path: str, count: int) -> list:
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 16 * 1024))
            data = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = [line.rstrip() for line in data.splitlines() if line.strip()]
    return lines[-count:]


def _trim_log(path: str) -> None:
    try:
        if os.path.getsize(path) <= LOG_MAX_BYTES:
            return
        with open(path, "rb") as handle:
            handle.seek(-LOG_KEEP_BYTES, os.SEEK_END)
            data = handle.read()
        with open(path, "wb") as handle:
            handle.write(data)
    except OSError:
        pass


_LOG_PREFIX_RE = re.compile(r"^\[[^\]]+\]\s*")


def _error_summary(path: str) -> str:
    lines = [_LOG_PREFIX_RE.sub("", line) for line in _tail_lines(path, 30)]
    for marker in ("FATAL", "ERROR"):
        hits = [line for line in lines if line.startswith(marker)]
        if hits:
            return hits[-1][:300]
    return " ".join(lines[-3:])[:300]


# -------------------------------------------------------------- signalling
def _send_signal(pid: int, sig: int, group: bool) -> bool:
    try:
        if group:
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _terminate(pid: int, allow_group: bool = False) -> bool:
    """Signal one process, escalating from SIGTERM to SIGKILL.

    ``allow_group`` must only be True for a process this plugin spawned with
    ``start_new_session=True``: any other process may share a group with Steam.
    Returns True only when the process is gone by the end.
    """
    if not isinstance(pid, int) or pid <= 1 or pid in _protected_pids():
        decky.logger.warning("Refusing to signal protected pid %s", pid)
        return False

    group = False
    if allow_group:
        try:
            group = os.getpgid(pid) == pid
        except (ProcessLookupError, OSError):
            group = False

    for sig, wait in ((signal.SIGTERM, STOP_GRACE_PERIOD), (signal.SIGKILL, 1)):
        if not _send_signal(pid, sig, group):
            return not _alive(pid)
        deadline = time.time() + wait
        while time.time() < deadline:
            if not _alive(pid):
                return True
            time.sleep(0.2)
        _reap(pid)
        if not _alive(pid):
            return True
    decky.logger.warning("Deskflow pid %s did not exit", pid)
    return False


# ------------------------------------------------------------------- plugin
class Plugin:
    def __init__(self):
        self._watchdog_task = None
        self._last_error = None
        self._child = None
        self._lock = threading.Lock()
        # What the user asked for: True after Start / autostart, False after Stop.
        self._desired = False
        self._started_at = 0.0
        self._failures = 0
        self._next_attempt = 0.0
        self._waiting_reason = None
        # A changed display layout, seen once and not acted on yet.
        self._new_displays = None

    # ------------------------------------------------------------- settings
    def _load_settings(self) -> dict:
        return _normalise(_read_json(_settings_path()))

    async def get_settings(self) -> dict:
        return self._load_settings()

    async def set_settings(self, updates: dict) -> dict:
        settings = self._load_settings()
        for key, value in (updates or {}).items():
            if key in DEFAULT_SETTINGS:
                settings[key] = value
        settings = _normalise(settings)
        try:
            _write_json(_settings_path(), settings)
        except OSError as err:
            decky.logger.error("Could not persist settings: %s", err)
            self._last_error = f"Could not save settings: {err}"
        return settings

    # -------------------------------------------------------------- queries
    async def get_configs(self) -> list:
        """External server layout files (*.conf) next to the Deskflow config."""
        launcher = _launcher()
        directories = [launcher["config_dir"] if launcher else _native_config_dir()]
        directories += [os.path.join(_user_home(), ".config", "deskflow"), _user_home()]
        found = []
        seen = set()
        for directory in directories:
            try:
                entries = sorted(os.listdir(directory))
            except OSError:
                continue
            for entry in entries:
                if not entry.endswith(".conf") or entry in ("Deskflow.conf", "decky-autostart.conf"):
                    continue
                path = os.path.join(directory, entry)
                if path in seen or not os.path.isfile(path):
                    continue
                seen.add(path)
                label = entry if directory != _user_home() else f"~/{entry}"
                found.append({"label": label, "path": path})
        return found

    async def get_status(self) -> dict:
        return await asyncio.to_thread(self._status)

    def _status(self) -> dict:
        settings = self._load_settings()
        launcher = _launcher()
        base = _describe_base_config(launcher)
        processes = list(_iter_deskflow_processes())
        pids = [pid for pid, _ in processes]
        recorded = _recorded_pid(_read_json(_state_path()))
        managed = recorded is not None and recorded in pids
        port = int(settings["port"] or base["port"] or DEFAULT_PORT)
        connection = None
        if managed and recorded is not None:
            connection = _connection(settings["role"], port, _group_pids(recorded) or [recorded])
        elif processes:
            connection = _connection(settings["role"], port, pids)
        session = _session_env()
        return {
            "running": bool(processes),
            "managed": managed,
            "desired": self._desired,
            "pids": pids,
            "processes": [" ".join(argv) for _, argv in processes],
            "role": settings["role"],
            "connection": connection,
            "uptime": int(time.time() - self._started_at) if managed and self._started_at else None,
            "launcher": {
                "available": launcher is not None,
                "label": launcher["label"] if launcher else None,
            },
            "session": {
                "available": session is not None,
                "display": (session or {}).get("DISPLAY") or (session or {}).get("WAYLAND_DISPLAY"),
                "type": (session or {}).get("XDG_SESSION_TYPE"),
            },
            "base_config": base,
            "waiting": self._waiting_reason if self._desired and not managed else None,
            "last_error": self._last_error,
            "log_tail": _tail_lines(_child_log_path(), 12),
            "log_path": _child_log_path(),
        }

    # -------------------------------------------------------------- control
    async def start_deskflow(self) -> dict:
        self._desired = True
        self._failures = 0
        self._next_attempt = 0.0
        result = await asyncio.to_thread(self._start)
        if not result.get("started") and not result.get("already"):
            # A failed manual start is reported, not retried behind the user's back.
            self._desired = False
        return result

    async def stop_deskflow(self) -> dict:
        self._desired = False
        return await asyncio.to_thread(self._stop)

    async def restart_deskflow(self) -> dict:
        self._desired = True
        self._failures = 0
        await asyncio.to_thread(self._stop)
        return await asyncio.to_thread(self._start)

    async def clear_log(self) -> bool:
        try:
            open(_child_log_path(), "w").close()
        except OSError:
            return False
        return True

    def _start(self) -> dict:
        with self._lock:
            return self._start_locked()

    def _start_locked(self) -> dict:
        settings = self._load_settings()
        launcher = _launcher()
        if launcher is None:
            self._last_error = (
                "Deskflow is not installed. Install the deskflow package or the "
                f"{FLATPAK_APP_ID} Flatpak."
            )
            return {"started": False, "error": self._last_error}

        processes = list(_iter_deskflow_processes())
        if processes:
            recorded = _recorded_pid(_read_json(_state_path()))
            if recorded is not None and recorded in [pid for pid, _ in processes]:
                return {"started": False, "already": True}
            self._last_error = (
                "Another Deskflow is already running (started outside this plugin). "
                "Close it first; the plugin will not terminate it."
            )
            return {"started": False, "error": self._last_error}

        if settings["role"] == "client" and not (
            settings["server"] or _describe_base_config(launcher)["remote_host"]
        ):
            self._last_error = "Set the server address first."
            return {"started": False, "error": self._last_error}

        session = _session_env()
        if session is None:
            self._last_error = "No graphical session found yet (Steam is not running)."
            return {"started": False, "error": self._last_error, "no_session": True}

        try:
            config_path = _write_generated_config(settings, launcher)
        except OSError as err:
            self._last_error = f"Could not write Deskflow settings: {err}"
            return {"started": False, "error": self._last_error}

        argv = launcher["argv"] + [settings["role"], "--settings", config_path]
        env = _child_env(session)
        extest = False
        if settings["role"] == "client" and launcher["kind"] == "native":
            hyprland_env = _hyprland_client_env(session)
            extest = bool(hyprland_env)
            env.update(hyprland_env)
        self._new_displays = None
        displays = _hyprland_displays(session) if extest else None
        log_path = _child_log_path()
        os.makedirs(_runtime_dir(), exist_ok=True)
        _trim_log(log_path)
        decky.logger.info(
            "Starting Deskflow (%s, display %s): %s",
            session.get("_source"),
            session.get("DISPLAY") or session.get("WAYLAND_DISPLAY"),
            " ".join(argv),
        )
        try:
            with open(log_path, "a", encoding="utf-8") as log_handle:
                log_handle.write(
                    f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} starting {settings['role']} ===\n"
                )
                log_handle.flush()
                process = subprocess.Popen(
                    argv,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    cwd=_user_home(),
                    env=env,
                    start_new_session=True,
                )
        except (OSError, ValueError) as err:
            self._last_error = f"Could not start Deskflow: {err}"
            decky.logger.error("%s", err)
            return {"started": False, "error": self._last_error}

        self._child = process
        try:
            _write_json(
                _state_path(),
                {
                    "pid": process.pid,
                    "starttime": _proc_starttime(process.pid),
                    "argv": argv,
                    "started_at": time.time(),
                    "extest": extest,
                    "displays": displays,
                },
            )
        except OSError as err:
            decky.logger.error("Could not record Deskflow state: %s", err)
            _terminate(process.pid, allow_group=True)
            self._child = None
            self._last_error = f"Could not start Deskflow: {err}"
            return {"started": False, "error": self._last_error}

        for _ in range(12):
            time.sleep(0.25)
            if process.poll() is not None:
                self._child = None
                self._last_error = _error_summary(log_path) or "Deskflow exited immediately."
                decky.logger.error("Deskflow exited immediately with code %s", process.returncode)
                return {"started": False, "error": self._last_error}

        self._started_at = time.time()
        self._last_error = None
        self._waiting_reason = None
        decky.logger.info("Deskflow started with pid %s", process.pid)
        return {"started": True, "pid": process.pid}

    def _stop(self) -> dict:
        with self._lock:
            return self._stop_locked()

    def _stop_locked(self) -> dict:
        # Only ever the process this plugin started; a Deskflow the user launched
        # themselves is deliberately left alone.
        pid = _recorded_pid(_read_json(_state_path()))
        stopped, failed = [], []
        if pid is not None:
            (stopped if _terminate(pid, allow_group=True) else failed).append(pid)
        if self._child is not None:
            try:
                self._child.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
            self._child = None
        self._started_at = 0.0
        if failed:
            self._last_error = f"Could not stop Deskflow pid(s): {', '.join(map(str, failed))}"
            return {"stopped": False, "pids": stopped, "failed": failed, "error": self._last_error}
        try:
            os.remove(_state_path())
        except OSError:
            pass
        self._last_error = None
        self._waiting_reason = None
        if stopped:
            decky.logger.info("Stopped Deskflow pid(s): %s", stopped)
        return {"stopped": True, "pids": stopped}

    # ------------------------------------------------------------- watchdog
    def _tick(self) -> None:
        """Keep Deskflow running while the user wants it to.

        Deskflow dies with the display it is attached to, which happens every
        time Steam or gamescope restarts and when switching between Gaming Mode
        and Desktop Mode, so a one-shot launch at boot is not enough.
        """
        with self._lock:
            exited = self._child is not None and self._child.poll() is not None
            code = self._child.returncode if exited else None
            if exited:
                self._child = None
        if exited:
            runtime = time.time() - self._started_at if self._started_at else 0
            self._started_at = 0.0
            decky.logger.warning("Deskflow exited with code %s after %ds", code, runtime)
            if runtime < HEALTHY_RUNTIME:
                self._failures += 1
            else:
                self._failures = 0
            self._last_error = _error_summary(_child_log_path()) or f"Deskflow exited ({code})."
            settings = self._load_settings()
            if not settings["keep_alive"]:
                self._desired = False
                return
            backoff = min(MAX_BACKOFF, 2 ** min(self._failures, 6)) if self._failures else 2
            self._next_attempt = time.time() + backoff

        if not self._desired:
            return
        state = _read_json(_state_path())
        if _recorded_pid(state) is not None:
            self._follow_displays(state)
            if self._started_at and time.time() - self._started_at > HEALTHY_RUNTIME:
                self._failures = 0
            return
        if any(True for _ in _iter_deskflow_processes()):
            self._waiting_reason = "Another Deskflow is running"
            return
        if _session_env() is None:
            self._waiting_reason = "Waiting for Steam to start"
            return
        if time.time() < self._next_attempt:
            self._waiting_reason = f"Retrying in {int(self._next_attempt - time.time()) + 1}s"
            return

        result = self._start()
        if result.get("started") or result.get("already"):
            return
        self._failures += 1
        if not self._load_settings()["keep_alive"]:
            self._desired = False
            return
        backoff = min(MAX_BACKOFF, 2 ** min(self._failures, 6))
        self._next_attempt = time.time() + backoff
        self._waiting_reason = f"Start failed, retrying in {backoff}s"

    def _follow_displays(self, state: dict) -> None:
        """Restart Deskflow when the displays are no longer the ones it started with.

        extest reads the screen size once, at the first mouse movement, while
        Deskflow follows every change. Once they disagree, the mouse only reaches
        part of the screen, or moves at the wrong speed.
        """
        if not state.get("extest"):
            return
        session = _session_env()
        displays = _hyprland_displays(session) if session else None
        if not displays:
            return
        if not state.get("displays"):
            # They could not be read at the start: compare with these from now on.
            with self._lock:
                if _read_json(_state_path()) == state:
                    _write_json(_state_path(), {**state, "displays": displays})
            return
        if displays == state["displays"]:
            self._new_displays = None
            return
        if displays != self._new_displays:
            # Plugging in a display changes the layout a few times, so wait until
            # it is the same twice in a row.
            self._new_displays = displays
            return
        with self._lock:
            # Stop or Restart may have been pressed in the meantime.
            if not self._desired or _read_json(_state_path()) != state:
                return
            decky.logger.info("The displays changed, restarting Deskflow")
            if self._stop_locked()["stopped"]:
                self._start_locked()

    async def _watchdog(self):
        await asyncio.sleep(AUTOSTART_DELAY)
        while True:
            try:
                await asyncio.to_thread(self._tick)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - the loop must survive
                decky.logger.error("Watchdog error: %s", err)
            await asyncio.sleep(WATCHDOG_INTERVAL)

    # ------------------------------------------------------------ lifecycle
    async def _main(self):
        decky.logger.info("Deskflow Autostart loaded")
        settings = self._load_settings()
        # Deskflow left running by a previous load is adopted, not restarted.
        if _recorded_pid(_read_json(_state_path())) is not None:
            self._desired = True
            self._started_at = time.time()
        else:
            self._desired = settings["autostart"]
            if self._desired:
                self._waiting_reason = "Starting shortly"
        self._watchdog_task = asyncio.create_task(self._watchdog())

    async def _unload(self):
        if self._watchdog_task:
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
            self._watchdog_task = None
        if _recorded_pid(_read_json(_state_path())) is not None:
            decky.logger.info("Unloading, stopping Deskflow started by this plugin")
            await asyncio.to_thread(self._stop)

    async def _uninstall(self):
        await asyncio.to_thread(self._stop)
        for path in (_state_path(), _child_log_path()):
            try:
                os.remove(path)
            except OSError:
                pass
