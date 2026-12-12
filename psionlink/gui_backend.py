"""Tk-free operations and job runner for the desktop GUI.

Everything here delegates to the same verified transfer, conversion and SIS code
as the CLI.  The only additions are per-chunk progress reporting and
cancellation, which take effect between protocol requests so the link stays
consistent; a cancelled upload reports where its staging file may remain.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from pathlib import Path
import queue
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator

from .deps import missing_imagetk, missing_pillow
from .errors import PsionError
from .rfsv32 import RFSV32, Entry, remote_path
from .sis import SisPackage
from .transfers import download, read_verified, upload, upload_chunks
from .transport import NcpTransport

MBM_UID1 = 0x10000037
DIRECTORY = 0x10


class Cancelled(PsionError):
    """The user cancelled the operation between protocol requests."""

    def __init__(self):
        super().__init__("cancelled by user")


def image_support() -> str | None:
    """Return None when Pillow (MBM conversion, saving images) is importable, else why not."""
    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        return missing_pillow()
    return None


def preview_support() -> str | None:
    """Return None when images can be drawn in Tk, else why not.

    Some Pillow builds (notably distribution packages) ship Tk support
    separately, so conversion may work while on-screen previews do not.
    """
    reason = image_support()
    if reason:
        return reason
    try:
        from PIL import ImageTk  # noqa: F401
    except ImportError as exc:
        return preview_hint(exc)
    return None


def preview_hint(exc: BaseException | None = None) -> str:
    return missing_imagetk(exc)


# Microseconds between the EPOC32 and Unix epochs, per PLPtools lib/psitime.cc.
EPOCH_DIFF_US = 62168256000000000


def epoc_time(microseconds: int) -> str:
    """Format an EPOC32 timestamp as the device's own wall-clock time."""
    try:
        return (datetime(1970, 1, 1) + timedelta(
            microseconds=microseconds - EPOCH_DIFF_US)).strftime("%Y-%m-%d %H:%M")
    except OverflowError:
        return ""


def human_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    for unit in ("KiB", "MiB", "GiB"):
        size /= 1024
        if size < 1024 or unit == "GiB":
            return f"{size:.1f} {unit}"


def is_directory(entry: Entry) -> bool:
    return bool(entry.attributes & DIRECTORY)


def is_mbm(entry: Entry) -> bool:
    return not is_directory(entry) and (
        entry.name.lower().endswith(".mbm") or entry.uids[0] == MBM_UID1)


def join_remote(directory: str, name: str) -> str:
    return remote_path(remote_path(directory, directory=True) + name)


def parent_remote(directory: str) -> str:
    directory = remote_path(directory, directory=True)
    if len(directory) <= 3:
        return directory
    return directory.rstrip("\\").rsplit("\\", 1)[0] + "\\"


@dataclass(frozen=True)
class Endpoint:
    host: str = "localhost"
    port: int = 7501
    timeout: float = 20.0

    def __post_init__(self):
        if not self.host.strip():
            raise PsionError("host must not be empty")
        if not 1 <= self.port <= 65535 or not 0 < self.timeout < math.inf:
            raise PsionError("port must be 1..65535 and timeout must be positive and finite")


class Progress:
    """Counts device payload bytes and raises Cancelled between requests."""

    def __init__(self, report: Callable[[str, int, int], None] | None = None,
                 cancel: threading.Event | None = None):
        self.report = report
        self.cancel = cancel
        self.label = ""
        self.done = 0
        self.total = 0

    def phase(self, label: str, total: int) -> None:
        self.check()
        self.label, self.done, self.total = label, 0, total
        self.emit()

    def advance(self, count: int) -> None:
        self.done += count
        self.emit()
        self.check()

    def emit(self) -> None:
        if self.report:
            self.report(self.label, self.done, self.total)

    def check(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled()


class ProgressClient(RFSV32):
    """RFSV32 client whose file reads and writes report progress per chunk."""

    def __init__(self, transport, progress: Progress):
        super().__init__(transport)
        self.progress = progress

    def read_chunks(self, path: str) -> Iterator[bytes]:
        inner = super().read_chunks(path)
        try:
            for block in inner:
                self.progress.advance(len(block))
                yield block
        finally:
            inner.close()

    def empty(self, opcode: int, payload: bytes = b"") -> None:
        super().empty(opcode, payload)
        if opcode == 0x19:
            self.progress.advance(len(payload) - 4)


class _PhasedUploadClient(ProgressClient):
    """Switches the progress label between writing and read-back verification."""

    def __init__(self, transport, progress: Progress, size: int, name: str):
        super().__init__(transport, progress)
        self.size = size
        self.name = name

    def write_new(self, path: str, chunks) -> int:
        self.progress.phase(f"Writing {self.name}", self.size)
        return super().write_new(path, chunks)

    def read_chunks(self, path: str) -> Iterator[bytes]:
        self.progress.phase(f"Verifying {self.name}", self.size)
        return super().read_chunks(path)


class DeviceSession:
    """Opens one short ncpd connection per operation, like the CLI."""

    def __init__(self, endpoint: Endpoint, connect=NcpTransport.connect):
        self.endpoint = endpoint
        self._connect = connect

    @contextmanager
    def client(self, progress: Progress | None = None, factory=ProgressClient, **extra):
        progress = progress or Progress()
        progress.check()
        transport = self._connect(self.endpoint.host, self.endpoint.port, self.endpoint.timeout)
        try:
            client = factory(transport, progress, **extra)
            client.device_name = client.connect()
            yield client
        finally:
            transport.close()

    def device(self) -> dict:
        with self.client() as client:
            return dict(device=client.device_name, drives=client.drives())

    def drive_info(self, drive: str) -> dict:
        with self.client() as client:
            return client.drive_info(drive)

    def listdir(self, path: str) -> list[Entry]:
        path = remote_path(path, directory=True)
        with self.client() as client:
            entries = client.listdir(path)
        return sorted(entries, key=lambda e: (not is_directory(e), e.name.casefold()))

    def browse(self, path: str) -> dict:
        """Drive information and listing for a directory in one connection."""
        path = remote_path(path, directory=True)
        with self.client() as client:
            entries = client.listdir(path)
            info = client.drive_info(path[0])
        return dict(path=path, drive=info,
                    entries=sorted(entries, key=lambda e: (not is_directory(e),
                                                           e.name.casefold())))

    def upload_files(self, sources: list[str | Path], directory: str,
                     progress: Progress | None = None) -> list[dict]:
        progress = progress or Progress()
        directory = remote_path(directory, directory=True)
        done = []
        for source in sources:
            source = Path(source)
            destination = join_remote(directory, source.name)
            try:
                size = source.stat().st_size
                with self.client(progress, _PhasedUploadClient, size=size,
                                 name=source.name) as client:
                    done.append(upload(client, source, destination))
            except (PsionError, OSError) as exc:
                completed = ", ".join(item["destination"] for item in done) or "none"
                raise PsionError(f"{source.name}: {exc}; files completed before this: "
                                 f"{completed}") from exc
        return done

    def download_files(self, sources: list[str], target: str | Path, overwrite: bool = False,
                       progress: Progress | None = None) -> list[dict]:
        """One source to a file path, or several sources into an existing folder."""
        progress = progress or Progress()
        target = Path(target)
        if len(sources) > 1 and not target.is_dir():
            raise PsionError(f"not a local folder: {target}")
        done = []
        for source in sources:
            source = remote_path(source)
            name = source.rsplit("\\", 1)[-1]
            destination = target / name if len(sources) > 1 else target
            try:
                with self.client(progress) as client:
                    progress.phase(f"Downloading {name}", client.stat(source).size)
                    done.append(download(client, source, destination, overwrite))
            except (PsionError, OSError) as exc:
                completed = ", ".join(item["destination"] for item in done) or "none"
                raise PsionError(f"{name}: {exc}; files completed before this: "
                                 f"{completed}") from exc
        return done

    def mkdir(self, path: str) -> None:
        with self.client() as client:
            client.mkdir(remote_path(path, directory=True))

    def rename(self, source: str, destination: str) -> None:
        with self.client() as client:
            if client.exists(destination):
                raise PsionError(f"destination exists: {remote_path(destination)}")
            client.rename(source, destination)

    def delete(self, paths: list[str]) -> list[str]:
        done = []
        with self.client() as client:
            for path in paths:
                try:
                    client.delete(path)
                except PsionError as exc:
                    raise PsionError(f"{exc}; deleted before this: {done or 'none'}") from exc
                done.append(remote_path(path))
        return done

    def rmdir(self, path: str) -> None:
        with self.client() as client:
            client.rmdir(path)

    def fetch_mbm(self, source: str, progress: Progress | None = None) -> dict:
        """Download a remote MBM completely and decode every section, or fail."""
        from . import images
        images.require_pillow()
        progress = progress or Progress()
        source = remote_path(source)
        with self.client(progress) as client:
            progress.phase(f"Downloading {source.rsplit(chr(92), 1)[-1]}",
                           client.stat(source).size)
            data = read_verified(client, source, images.MAX_MBM_BYTES)
        return dict(source=source, data=data, pages=images.decode(data))

    def upload_mbm(self, sources: list[str | Path], destination: str, mode: str,
                   dither_level: int = 100, background=(255, 255, 255),
                   progress: Progress | None = None) -> dict:
        """Encode and self-verify locally before connecting, then upload."""
        from . import images
        progress = progress or Progress()
        data, conversion = images.encode(list(sources), mode, background, dither_level)
        name = remote_path(destination).rsplit("\\", 1)[-1]
        with self.client(progress, _PhasedUploadClient, size=len(data), name=name) as client:
            result = upload_chunks(client, iter([data]), destination)
        return dict(result, conversion=conversion, data=data, pages=images.decode(data))

    def deploy_sis(self, path: str | Path, drive: str = "C",
                   progress: Progress | None = None) -> dict:
        with open(path, "rb") as stream:
            package = SisPackage.read(stream, drive)
            with self.client(progress) as client:
                return package.install_files(client, stream)


def sis_plan(path: str | Path, drive: str = "C") -> dict:
    with open(path, "rb") as stream:
        return SisPackage.read(stream, drive).plan()


def open_local_mbm(path: str | Path) -> dict:
    from . import images
    path = Path(path)
    with open(path, "rb") as stream:
        data = stream.read(images.MAX_MBM_BYTES + 1)
    if len(data) > images.MAX_MBM_BYTES:
        raise PsionError(f"MBM is larger than {images.MAX_MBM_BYTES} bytes")
    return dict(source=str(path), data=data, pages=images.decode(data))


def encode_local_mbm(sources: list[str | Path], destination: str | Path, mode: str,
                     dither_level: int = 100, background=(255, 255, 255),
                     overwrite: bool = False) -> dict:
    from . import images
    data, conversion = images.encode(list(sources), mode, background, dither_level)
    images.write_mbm(data, destination, overwrite)
    return dict(destination=str(destination), bytes=len(data), conversion=conversion,
                data=data, pages=images.decode(data))


def save_images(data: bytes, destination: str | Path, bitmap: int | None = None,
                overwrite: bool = False) -> dict:
    from . import images
    return images.write_images(data, destination, bitmap=bitmap, overwrite=overwrite)


def error_text(exc: BaseException) -> str:
    text = str(exc) or type(exc).__name__
    notes = getattr(exc, "__notes__", ())
    return "\n".join([text, *notes])


class Job:
    def __init__(self, name: str, runner: "JobRunner"):
        self.name = name
        self.cancel_event = threading.Event()
        self._runner = runner
        self.progress = Progress(self._report, self.cancel_event)

    def _report(self, label: str, done: int, total: int) -> None:
        self._runner._events.put(("progress", self, (label, done, total)))


class JobRunner:
    """Runs one job at a time on a worker thread; callbacks run in ``poll()``.

    The GUI calls ``poll()`` from the Tk event loop, so widgets are only touched
    on the UI thread and the device is never driven by two jobs at once.
    """

    def __init__(self):
        self._events: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self.current: Job | None = None
        self._callbacks: dict[Job, tuple] = {}

    @property
    def busy(self) -> bool:
        return self.current is not None

    def submit(self, name: str, work: Callable[[Job], object], on_done=None, on_error=None,
               on_progress=None) -> Job:
        with self._lock:
            if self.current is not None:
                raise PsionError(f"busy with {self.current.name}")
            job = Job(name, self)
            self.current = job
        self._callbacks[job] = (on_done, on_error, on_progress)

        def run():
            try:
                result = work(job)
            except (PsionError, OSError) as exc:
                self._events.put(("error", job, exc))
            except Exception as exc:  # surface unexpected defects instead of hanging
                traceback.print_exc()
                self._events.put(("error", job, PsionError(
                    f"internal error: {type(exc).__name__}: {exc}")))
            else:
                self._events.put(("done", job, result))

        threading.Thread(target=run, name=f"psionlink-{name}", daemon=True).start()
        return job

    def cancel(self) -> None:
        if self.current is not None:
            self.current.cancel_event.set()

    def poll(self) -> int:
        handled = 0
        while True:
            try:
                kind, job, value = self._events.get_nowait()
            except queue.Empty:
                return handled
            handled += 1
            on_done, on_error, on_progress = self._callbacks.get(job, (None, None, None))
            if kind == "progress":
                if on_progress:
                    on_progress(*value)
                continue
            self._callbacks.pop(job, None)
            with self._lock:
                self.current = None
            callback = on_done if kind == "done" else on_error
            if callback:
                callback(value)

    def wait(self, timeout: float = 10.0) -> None:
        """Block until the current job finishes and dispatch its callbacks (tests)."""
        deadline = time.monotonic() + timeout
        while self.busy and time.monotonic() < deadline:
            self.poll()
            time.sleep(0.01)
        if self.busy:
            raise TimeoutError("job did not finish")

