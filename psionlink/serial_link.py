"""Serial-port selection and an app-owned PLPtools ncpd.

Psion Link speaks the ncpd TCP protocol only. Choosing a serial port does not
make Psion Link speak the Psion's serial link protocol (PLP/NCP): it starts
PLPtools ncpd on that port, bound to loopback, and connects to it. That is
possible wherever ncpd runs (Linux, macOS). PLPtools does not support Windows,
and there is no native serial backend yet, so serial use on Windows is refused
with an explanation; a remote ncpd (for example in WSL2) still works over TCP.

Only the process started here is ever stopped; nothing searches for, signals or
reuses other ncpd processes.
"""

from __future__ import annotations

import collections
import fnmatch
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace, asdict, dataclass, fields
from pathlib import Path

from .deps import SEE_README, missing_ncpd
from .errors import PsionError
from .gui_backend import Endpoint
from .transport import NcpTransport

BAUD_RATES = (115200, 57600, 38400, 19200, 9600)
BAUD_CHOICES = tuple(str(rate) for rate in BAUD_RATES) + ("auto",)
DEFAULT_BAUD = "115200"
LOOPBACK = "127.0.0.1"
MODES = ("tcp", "serial")

PORT_PATTERNS = {
    "linux": ("/dev/ttyUSB*", "/dev/ttyACM*"),
    "macos": ("/dev/cu.usbserial*", "/dev/cu.usbmodem*", "/dev/tty.usbserial*"),
    # FreeBSD/OpenBSD USB serial call-out devices are cuaU*; NetBSD uses dtyU*.
    "bsd": ("/dev/cuaU*", "/dev/dtyU*"),
}
BY_ID_DIR = "/dev/serial/by-id"
WINDOWS_PORT = re.compile(r"^COM[1-9][0-9]{0,2}$", re.IGNORECASE)

WINDOWS_UNSUPPORTED = (
    "Serial connection is not available on Windows yet: PLPtools ncpd does not run on "
    "Windows, and Psion Link has no native serial (PLP/NCP) backend. Run ncpd on Linux or "
    "macOS, or in WSL2 with the USB adapter attached through usbipd-win, then use "
    "'Existing ncpd' mode with its host and port. " + SEE_README)
REMOTE_LINK_HINT = ("Enable Remote Link on the Psion (Tools > Remote link, or Ctrl+L) with "
                    "the same baud rate, and check the cable.")


def os_family(platform: str | None = None) -> str:
    platform = platform or sys.platform
    if platform.startswith("win"):
        return "windows"
    if platform == "darwin":
        return "macos"
    if "bsd" in platform or platform.startswith("dragonfly"):
        return "bsd"
    return "linux"


@dataclass(frozen=True)
class SerialPort:
    device: str
    description: str = ""
    source: str = ""
    target: str = ""   # kernel node a stable /dev/serial/by-id alias currently points to

    @property
    def label(self) -> str:
        return f"{self.device} → {self.target}" if self.target else self.device


def _natural(port: SerialPort):
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", port.device)]


def matches_family(device: str, family: str) -> bool:
    if family == "windows":
        return bool(WINDOWS_PORT.match(device))
    return any(fnmatch.fnmatchcase(device, pattern) for pattern in PORT_PATTERNS[family])


def pyserial_comports():
    """pyserial's port lister, or None when the optional extra is absent."""
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    return list_ports.comports


def windows_registry_ports() -> list[str]:
    try:
        import winreg
    except ImportError:
        return []
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM")
    except OSError:
        return []
    names = []
    with key:
        index = 0
        while True:
            try:
                names.append(str(winreg.EnumValue(key, index)[1]))
            except OSError:
                return names
            index += 1


def list_ports(platform: str | None = None, comports=..., glob_fn=glob.glob,
               registry=windows_registry_ports, realpath=os.path.realpath) -> list[SerialPort]:
    """Standard serial ports: COMn, /dev/ttyUSB*|ttyACM*, /dev/cu.usb*, /dev/cuaU*|dtyU*.

    On Linux a /dev/serial/by-id alias replaces the ttyUSBn/ttyACMn node it points
    to, because the alias survives re-plugging while the number can change."""
    family = os_family(platform)
    if comports is ...:
        comports = pyserial_comports()
    found: dict[str, SerialPort] = {}
    if comports is not None:
        for info in comports():
            device = str(info.device)
            if matches_family(device, family):
                description = info.description if info.description not in (None, "n/a") else ""
                found[device] = SerialPort(device, str(description), "pyserial")
    if family == "windows":
        if comports is None:
            for device in registry():
                if matches_family(device, family):
                    found.setdefault(device, SerialPort(device, "", "registry"))
    else:
        for pattern in PORT_PATTERNS[family]:
            for device in glob_fn(pattern):
                found.setdefault(device, SerialPort(device, "", "glob"))
    if family == "linux":
        for alias in glob_fn(BY_ID_DIR + "/*"):
            target = realpath(alias)
            if matches_family(target, family):
                plain = found.pop(target, None) or SerialPort(target, "", "by-id")
                found[alias] = SerialPort(alias, plain.description, plain.source, target)
    return sorted(found.values(), key=_natural)


def missing_port_message(device: str, ports: list[SerialPort]) -> str:
    detected = (f"Detected now: {', '.join(port.label for port in ports)}." if ports
                else "No USB serial adapter is detected now.")
    return f"{device} does not exist; is the USB serial adapter plugged in? {detected}"


def reconcile_port(device: str, platform: str | None = None, ports: list[SerialPort] | None = None,
                   exists=os.path.exists) -> tuple[str, str]:
    """(port to use, note for the user) for a saved or typed port.

    Prefers the stable by-id name of a detected port. A missing port is replaced by
    the only detected adapter; with several, the user has to choose."""
    device = (device or "").strip()
    ports = list_ports(platform) if ports is None else ports
    if os_family(platform) == "windows":
        return (device or (ports[0].device if ports else "")), ""
    for port in ports:
        if device and device in (port.device, port.target):
            note = "" if port.device == device else f"Using the stable name {port.label}."
            return port.device, note
    if device and exists(device):
        return device, ""
    if len(ports) == 1:
        port = ports[0]
        if not device:
            return port.device, f"Using the detected adapter {port.label}."
        return port.device, f"{device} is not present; using the only detected adapter {port.label}."
    if not ports:
        raise PsionError(missing_port_message(device or "The serial port", ports))
    raise PsionError(f"{device + ' is not present. ' if device else ''}Several serial ports are "
                     f"detected; choose one: {', '.join(port.label for port in ports)}.")


def permission_hint(family: str) -> str:
    if family in ("linux", "bsd"):
        group = "'dialout' or 'uucp'" if family == "linux" else "'dialer'"
        return (f"Your user needs access to the port, usually via its group ({group}); "
                f"log out and in after joining it. {SEE_README}")
    return "Check the port's permissions and that no other program has it open."


def validate_port(device: str, platform: str | None = None, check_access: bool = True,
                  lister=None) -> str:
    device = (device or "").strip()
    family = os_family(platform)
    if not device:
        raise PsionError("choose or type a serial port")
    if family == "windows":
        if not WINDOWS_PORT.match(device):
            raise PsionError(f"{device!r} is not a Windows serial port name such as COM3")
        return device.upper()
    if not device.startswith("/dev/") or any(ch.isspace() or ord(ch) < 32 for ch in device):
        raise PsionError(f"{device!r} is not a serial device path such as "
                         f"{PORT_PATTERNS[family][0].replace('*', '0')}")
    if check_access:
        if not os.path.exists(device):
            try:
                ports = (lister or list_ports)(platform)
            except Exception:  # noqa: BLE001 - discovery only improves the message
                ports = []
            raise PsionError(missing_port_message(device, ports))
        if not os.access(device, os.R_OK | os.W_OK):
            raise PsionError(f"no permission to open {device}. {permission_hint(family)}")
    return device


def parse_baud(value) -> int | None:
    """An allowed rate as int, or None for ncpd's automatic speed cycling."""
    text = str(value).strip().lower()
    if text == "auto":
        return None
    if text not in BAUD_CHOICES:
        raise PsionError(f"baud rate must be one of {', '.join(BAUD_CHOICES)}")
    return int(text)


def ncpd_missing(family: str = "") -> str:
    return missing_ncpd()


def find_ncpd(explicit: str | None = None, which=None,
              platform: str | None = None) -> str:
    """An absolute path to an executable ncpd, or a PsionError explaining why not."""
    which = which or shutil.which
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            resolved = which(explicit)
            if not resolved:
                raise PsionError(f"ncpd {explicit!r} is not an absolute path or on PATH")
            path = Path(resolved)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise PsionError(f"{path} is not an executable file")
        return str(path)
    resolved = which("ncpd")
    if not resolved:
        raise PsionError(ncpd_missing(os_family(platform)))
    return str(Path(resolved).resolve())


def ncpd_command(ncpd: str, device: str, baud: int | None, port: int) -> list[str]:
    command = [ncpd, "-d", "-s", device]
    if baud is not None:
        command += ["-b", str(baud)]
    return command + ["-p", f"{LOOPBACK}:{port}"]


def free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK, 0))
        return sock.getsockname()[1]


def probe_ncpd(port: int, timeout: float = 2.0) -> bytes:
    """ncpd's NCP$INFO answer, e.g. b"Series 5" or b"No Psion Connected"."""
    transport = NcpTransport.connect(LOOPBACK, port, timeout)
    try:
        transport.send_frame(b"NCP$INFO\0")
        return transport.receive_frame().rstrip(b"\0").strip()
    finally:
        transport.close()


class ManagedNcpd:
    """One ncpd child process owned by this object; stop() affects only that process."""

    def __init__(self, ncpd: str, device: str, baud: int | None, port: int | None = None,
                 popen=subprocess.Popen, probe=probe_ncpd):
        self.device = device
        self.baud = baud
        self.port = port or free_local_port()
        self.command = ncpd_command(ncpd, device, baud, self.port)
        self.popen = popen
        self.probe = probe
        self.process = None
        self.lines = collections.deque(maxlen=40)
        self._reader = None

    @property
    def speed(self) -> str:
        return f"{self.baud} baud" if self.baud else "auto baud"

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process else None

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def output(self) -> str:
        return "\n".join(self.lines)

    def start(self) -> None:
        if self.process is not None:
            raise PsionError("this ncpd was already started")
        try:
            self.process = self.popen(
                self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, errors="replace",
                start_new_session=os.name == "posix")
        except OSError as exc:
            raise PsionError(f"cannot start ncpd: {exc}") from exc
        if self.process.stdout is not None:
            self._reader = threading.Thread(target=self._read, daemon=True)
            self._reader.start()

    def _read(self):
        for line in self.process.stdout:
            line = line.rstrip()
            if line:
                self.lines.append(line)

    def _exit_error(self) -> PsionError:
        if self._reader is not None:
            self._reader.join(1)
        output = self.output() or "no output"
        message = f"ncpd exited with status {self.process.returncode}: {output}"
        if "ermission denied" in output:
            message += f"\n{permission_hint(os_family())}"
        elif "nput/output error" in output:
            message += ("\nThe operating system reports an I/O error on the serial adapter "
                        "itself; unplug and replug it (or try another USB port or cable).")
        return PsionError(message)

    def wait_ready(self, timeout: float = 30.0, interval: float = 0.25,
                   clock=time.monotonic, sleep=time.sleep) -> str:
        """Wait until ncpd is linked to an EPOC32 device; return its NCP$INFO answer."""
        deadline = clock() + timeout
        state = "ncpd did not open its local port"
        while True:
            if not self.running:
                raise self._exit_error()
            try:
                info = self.probe(self.port)
            except (PsionError, OSError):
                pass
            else:
                text = info.decode("ascii", "replace")
                if text == "Series 5":
                    return text
                if text.startswith("Series 3"):
                    raise PsionError("ncpd linked to a SIBO/Series 3 device, which is unsupported")
                state = f"ncpd is running but reports {text!r}"
            if clock() >= deadline:
                raise PsionError(f"{state} after {timeout:g} s on {self.device} at "
                                 f"{self.speed}. {REMOTE_LINK_HINT}")
            sleep(interval)

    def stop(self, timeout: float = 5.0) -> None:
        process = self.process
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout)
        if self._reader is not None:
            self._reader.join(1)
        if process.stdout is not None:
            process.stdout.close()


@dataclass
class ConnectionSettings:
    mode: str = "tcp"
    host: str = "localhost"
    port: int = 7501
    timeout: float = 20.0
    serial: str = ""
    baud: str = DEFAULT_BAUD
    ncpd: str = ""

    def checked(self) -> "ConnectionSettings":
        if self.mode not in MODES:
            raise PsionError(f"connection mode must be one of {', '.join(MODES)}")
        Endpoint(self.host or "localhost", int(self.port), float(self.timeout))
        parse_baud(self.baud)
        return self

    def describe(self) -> str:
        if self.mode == "serial":
            return f"{self.serial or '?'} at {self.baud} baud"
        return f"ncpd {self.host}:{self.port}"


def reconcile_settings(settings: "ConnectionSettings", platform: str | None = None,
                       lister=None) -> tuple["ConnectionSettings", str]:
    """Serial settings with the port reconciled (see reconcile_port), plus a note."""
    if settings.mode != "serial":
        return settings, ""
    device, note = reconcile_port(settings.serial, platform, (lister or list_ports)(platform))
    return replace(settings, serial=device), note


def config_path(platform: str | None = None, environ=os.environ) -> Path:
    family = os_family(platform)
    if family == "windows":
        base = Path(environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif family == "macos":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "psionlink" / "connection.json"


def load_settings(path: Path | None = None) -> ConnectionSettings:
    """Saved settings, or defaults when the file is missing or invalid."""
    path = path or config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        known = {field.name for field in fields(ConnectionSettings)}
        return ConnectionSettings(**{k: v for k, v in data.items() if k in known}).checked()
    except (OSError, ValueError, TypeError, PsionError):
        return ConnectionSettings()


def save_settings(settings: ConnectionSettings, path: Path | None = None) -> None:
    path = path or config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(settings), indent=2), encoding="utf-8")
    os.replace(temporary, path)


def settings_from_args(args, path: Path | None = None) -> ConnectionSettings:
    """Saved settings overridden by --host/--port/--timeout/--serial/--baud (if given)."""
    settings = load_settings(path)
    if getattr(args, "host", None) is not None or getattr(args, "port", None) is not None:
        settings.mode = "tcp"
        settings.host = args.host if args.host is not None else "localhost"
        settings.port = args.port if args.port is not None else 7501
    if getattr(args, "serial", None):
        settings.mode, settings.serial = "serial", args.serial
    if getattr(args, "baud", None):
        settings.baud = args.baud
    if getattr(args, "timeout", None) is not None:
        settings.timeout = args.timeout
    return settings.checked()


class LinkManager:
    """Turns connection settings into an ncpd Endpoint, owning at most one ncpd."""

    def __init__(self, platform: str | None = None, popen=subprocess.Popen, which=None,
                 probe=probe_ncpd, ready_timeout: float = 30.0, check_access: bool = True,
                 externals=None):
        self.platform = platform
        self.popen = popen
        self.which = which
        self.probe = probe
        self.ready_timeout = ready_timeout
        self.check_access = check_access
        self.externals = externals or external_ncpds
        self.daemon: ManagedNcpd | None = None
        self._key = None
        self._lock = threading.Lock()
        self.starting = ""
        self.error = ""
        self.info = ""

    def state(self) -> tuple[str, str]:
        """("stopped"|"starting"|"running"|"failed", human-readable detail)."""
        daemon = self.daemon
        if self.starting:
            return "starting", f"starting ncpd on {self.starting}…"
        if daemon is not None and daemon.running:
            return "running", f"{self.info or 'linked'} detected — {self.describe()}"
        if daemon is not None and daemon.process is not None:
            return "failed", str(daemon._exit_error())
        if self.error:
            return "failed", self.error
        return "stopped", ""

    def start(self, settings: ConnectionSettings, log=None) -> Endpoint:
        """Start (or reuse) the managed link for serial settings; records the state."""
        if settings.mode != "serial":
            raise PsionError("choose a serial port to start a link; 'Existing ncpd' mode "
                             "uses an ncpd you run yourself")
        return self.open(settings, log)

    def open(self, settings: ConnectionSettings, log=None) -> Endpoint:
        settings.checked()
        if settings.mode == "tcp":
            self.close()
            return Endpoint(settings.host, int(settings.port), float(settings.timeout))
        family = os_family(self.platform)
        if family == "windows":
            self.error = WINDOWS_UNSUPPORTED
            raise PsionError(WINDOWS_UNSUPPORTED)
        try:
            return self._open_serial(settings, log)
        except BaseException as exc:
            self.error = str(exc) or type(exc).__name__
            raise

    def _open_serial(self, settings: ConnectionSettings, log=None) -> Endpoint:
        device = validate_port(settings.serial, self.platform, self.check_access)
        baud = parse_baud(settings.baud)
        ncpd = find_ncpd(settings.ncpd or None, self.which, self.platform)
        key = (ncpd, device, baud)
        with self._lock:
            if self.daemon is not None and self.daemon.running and self._key == key:
                return Endpoint(LOOPBACK, self.daemon.port, float(settings.timeout))
            self._close_locked()
            busy = [ext for ext in self.externals()
                    if ext.serial and same_device(ext.serial, device)]
            if busy:
                raise PsionError(f"{device} is already used by an ncpd that Psion Link did not "
                                 f"start ({busy[0].label}). Use it with 'Existing ncpd' mode "
                                 f"({busy[0].host}:{busy[0].port}), or stop it yourself first.")
            daemon = ManagedNcpd(ncpd, device, baud, popen=self.popen, probe=self.probe)
            if log:
                log(f"Starting ncpd: {' '.join(daemon.command)}")
            self.error, self.info = "", ""
            self.starting = f"{port_label(device)} at {daemon.speed}"
            try:
                daemon.start()
            except BaseException:
                self.starting = ""
                raise
            self.daemon, self._key = daemon, key
        # Waiting happens outside the lock so close() can stop a slow start at once.
        try:
            info = daemon.wait_ready(self.ready_timeout)
        except BaseException:
            with self._lock:
                if self.daemon is daemon:
                    self.daemon, self._key = None, None
            daemon.stop()
            raise
        finally:
            self.starting = ""
        if not daemon.running:
            raise PsionError("the connection was closed while ncpd was starting")
        self.info = info
        return Endpoint(LOOPBACK, daemon.port, float(settings.timeout))

    def describe(self) -> str:
        daemon = self.daemon
        if daemon is None or not daemon.running:
            return ""
        return (f"Psion Link's ncpd (pid {daemon.pid}) on {port_label(daemon.device)} at "
                f"{daemon.speed}, "
                f"{LOOPBACK}:{daemon.port}")

    def _close_locked(self):
        daemon, self.daemon, self._key = self.daemon, None, None
        self.error, self.info = "", ""
        if daemon is not None:
            daemon.stop()

    def close(self) -> None:
        with self._lock:
            self._close_locked()


def port_label(device: str, realpath=os.path.realpath) -> str:
    """'/dev/serial/by-id/x → /dev/ttyUSB1' for an alias, else the device itself."""
    target = realpath(device) if device.startswith(BY_ID_DIR + "/") else device
    return f"{device} → {target}" if target != device else device


def same_device(first: str, second: str, realpath=os.path.realpath) -> bool:
    return first == second or realpath(first) == realpath(second)


@dataclass(frozen=True)
class ExternalNcpd:
    pid: int
    serial: str
    host: str
    port: int

    @property
    def label(self) -> str:
        return f"pid {self.pid}, {self.serial or 'default serial port'}, {self.host}:{self.port}"


def parse_ncpd_args(args: list[str]) -> tuple[str, str, int]:
    """(serial device, host, port) from an ncpd command line, using ncpd's defaults."""
    serial, listen = "", ""
    options = {"-s": "serial", "--serial": "serial", "-p": "port", "--port": "port"}
    index = 1
    while index < len(args):
        arg = args[index]
        name, value = arg, None
        if "=" in arg and arg.startswith("--"):
            name, value = arg.split("=", 1)
        elif len(arg) > 2 and arg[:2] in ("-s", "-p"):
            name, value = arg[:2], arg[2:]
        if name in options:
            if value is None:
                index += 1
                value = args[index] if index < len(args) else ""
            if options[name] == "serial":
                serial = value
            else:
                listen = value
        index += 1
    host, _, port = listen.rpartition(":") if ":" in listen else ("", "", listen)
    try:
        number = int(port) if port else 7501
    except ValueError:
        number = 7501
    return serial, host or LOOPBACK, number


def external_ncpds(exclude=(), lister=None) -> list[ExternalNcpd]:
    """ncpd processes on this computer that Psion Link did not start (Linux/macOS)."""
    found = []
    for pid, args in (lister or _ncpd_processes)():
        if pid in exclude or not args or Path(args[0]).name != "ncpd":
            continue
        serial, host, port = parse_ncpd_args(args)
        found.append(ExternalNcpd(pid, serial, host, port))
    return found


def _ncpd_processes():
    """(pid, argv) for processes named ncpd; empty where this cannot be determined."""
    proc = Path("/proc")
    if proc.is_dir():
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                args = (entry / "cmdline").read_bytes().split(b"\0")
            except OSError:
                continue
            args = [part.decode(errors="replace") for part in args if part]
            if args and Path(args[0]).name == "ncpd":
                yield int(entry.name), args
        return
    if os_family() == "windows":
        return
    try:
        output = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True,
                                timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return
    for line in output.splitlines():
        pid, _, command = line.strip().partition(" ")
        args = command.split()
        if pid.isdigit() and args and Path(args[0]).name == "ncpd":
            yield int(pid), args


def ports_report(platform: str | None = None, which=None) -> dict:
    family = os_family(platform)
    try:
        ncpd = find_ncpd(None, which, platform) if family != "windows" else None
    except PsionError:
        ncpd = None
    if family == "windows":
        backend = WINDOWS_UNSUPPORTED
    elif ncpd:
        backend = "managed ncpd"
    else:
        backend = ncpd_missing(family)
    return dict(platform=family, pyserial=pyserial_comports() is not None,
                serial_backend=backend, ncpd=ncpd, baud_rates=list(BAUD_CHOICES),
                ports=[asdict(port) for port in list_ports(platform)])
