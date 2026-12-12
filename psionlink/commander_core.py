"""Tk-free state, keymap and operations for the two-panel commander.

Each panel shows either a local folder or a Psion directory.  Planning
functions validate an action and explain refusals *before* anything runs;
``execute`` performs a plan on the GUI worker thread using the same verified
transfer and conversion code as the CLI and ``gui_backend``.
"""

from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import io
import os
from pathlib import Path

from .errors import PsionError
from .gui_backend import (
    DeviceSession, Progress, encode_local_mbm, epoc_time, human_size, is_directory, is_mbm, join_remote,
    open_local_mbm, parent_remote, save_images,
)
from .rfsv32 import Entry, remote_path
from .transfers import publish_local, read_verified, write_local_temporary

LOCAL = "local"
PSION = "psion"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp", ".ppm",
                  ".pgm", ".pbm", ".pnm", ".ico", ".tga"}
VIEW_LIMIT = 1024 * 1024
TEXT_VIEW_BYTES = 64 * 1024
CHUNK = 64 * 1024

NO_RECURSION = ("Folders cannot be copied: recursive folder copy is not supported in this "
                "version. Select files only (Insert/Space marks files).")
CROSS_DEVICE_MOVE = ("Moving between the computer and the Psion is disabled: a move would "
                     "have to copy and then delete. Copy with F5, check the result, then "
                     "delete the original with F8.")


class PlanError(PsionError):
    """An action was refused before anything ran; the message explains why."""


# ---- keymap ------------------------------------------------------------------
@dataclass(frozen=True)
class Key:
    keysym: str
    action: str
    shift: bool = False


KEYMAP = (
    Key("Tab", "switch"), Key("Tab", "switch", True), Key("ISO_Left_Tab", "switch"),
    Key("ISO_Left_Tab", "switch", True),
    Key("Up", "up"), Key("Down", "down"), Key("Home", "home"), Key("End", "end"),
    Key("Prior", "page_up"), Key("Next", "page_down"),
    Key("Return", "enter"), Key("KP_Enter", "enter"), Key("BackSpace", "parent"),
    Key("Insert", "toggle"), Key("space", "toggle"),
    Key("F1", "help"), Key("F2", "refresh"), Key("F3", "view"),
    Key("F5", "copy"), Key("F5", "convert", True),
    Key("F6", "move"), Key("F6", "rename", True),
    Key("F7", "mkdir"), Key("F8", "delete"), Key("Delete", "delete"),
    Key("F9", "location"), Key("F9", "connection", True), Key("F10", "quit"), Key("Escape", "cancel"),
)
_KEYS = {(key.keysym, key.shift): key.action for key in KEYMAP}

KEY_BAR = (("F1", "Help", "help"), ("F2", "Refresh", "refresh"), ("F3", "View", "view"),
           ("F5", "Copy", "copy"), ("F6", "Move", "move"), ("F7", "MkDir", "mkdir"),
           ("F8", "Delete", "delete"), ("F9", "Drive", "location"), ("F10", "Quit", "quit"))

HELP_TEXT = """\
Tab / Shift+Tab   switch active panel
Up / Down         move cursor
Home / End        first / last entry
PgUp / PgDn       page up / down
Enter             open folder, or view file
Backspace         parent folder
Insert / Space    mark or unmark file (moves down)
F1                this help
F2                refresh both panels (reconnects to ncpd)
F3                view: MBM sections or image (needs Pillow), else text/hex
  in the viewer:  Up/Down line, PgUp/PgDn page, Home/End start/end
                  (bitmaps: PgUp/PgDn previous/next); Esc/F3 close
F5                copy marked files (or the cursor file) to the other panel, raw bytes
Shift+F5          copy with conversion: MBM -> PNG, or images -> one MBM
F6                move to the other panel's folder (same device only); across
                  devices it is refused, and for one item a rename is offered
Shift+F6          rename in this panel
F7                new folder
F8 / Delete       delete files; folders only when empty
F9                choose computer or Psion drive for the active panel
Shift+F9          connection: existing ncpd, or serial port + baud (own ncpd)
F10               quit (asks first while an operation runs)
Esc               close a dialog, or cancel the running operation

Nothing is ever overwritten. Uploads are read back and verified. Folders are
never copied or deleted recursively. One device operation runs at a time;
Cancel takes effect between transfer chunks.

Needs Tkinter; Pillow for conversion and Pillow's Tk support (PIL.ImageTk) for
pictures in F3; ncpd for serial ports; pyserial is optional. Installation per
platform: README → Installation."""


def action_for(keysym: str, shift: bool = False, ctrl: bool = False,
               alt: bool = False) -> str | None:
    if ctrl or alt:
        return None
    return _KEYS.get((keysym, shift))


# ---- items and panels ----------------------------------------------------------
@dataclass(frozen=True)
class Item:
    name: str
    is_dir: bool
    size: int = 0
    modified: str = ""
    kind: str = "File"
    parent: bool = False


PARENT = Item("..", True, kind="Up", parent=True)


def kind_of(name: str, is_dir: bool = False) -> str:
    if is_dir:
        return "Folder"
    suffix = os.path.splitext(name)[1].lower()
    if suffix in (".mbm", ".mbr"):
        return "MBM"
    if suffix in IMAGE_SUFFIXES:
        return "Image"
    if suffix == ".sis":
        return "SIS"
    return "File"


def _sort(items):
    return sorted(items, key=lambda item: (not item.is_dir, item.name.casefold()))


def local_items(path: str | Path) -> list[Item]:
    items = []
    with os.scandir(path) as listing:
        for entry in listing:
            try:
                is_dir = entry.is_dir()
                stat = entry.stat()
                size, modified = (0 if is_dir else stat.st_size,
                                  datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"))
            except OSError:  # dangling link or permission problem: still list it
                is_dir, size, modified = False, 0, ""
            items.append(Item(entry.name, is_dir, size, modified, kind_of(entry.name, is_dir)))
    return _sort(items)


def remote_items(entries: list[Entry]) -> list[Item]:
    items = []
    for entry in entries:
        directory = is_directory(entry)
        kind = "MBM" if is_mbm(entry) else kind_of(entry.name, directory)
        items.append(Item(entry.name, directory, 0 if directory else entry.size,
                          epoc_time(entry.modified_epoc_us), kind))
    return _sort(items)


class Panel:
    """One side: location, listing, cursor and marked names (no Tk)."""

    def __init__(self, side: str, path: str):
        self.side = side
        self.path = self.normalise(side, path)
        self.items: list[Item] = []
        self.cursor = 0
        self.marked: set[str] = set()
        self.page_size = 20
        self.error = ""
        self.drive_info: dict | None = None

    @staticmethod
    def normalise(side: str, path: str) -> str:
        if side == PSION:
            if len(path) == 2 and path[1] == ":":
                path += "\\"
            return remote_path(path, directory=True)
        return str(Path(path).expanduser().resolve())

    # location
    @property
    def drive(self) -> str:
        return self.path[0].upper() if self.side == PSION else ""

    @property
    def is_root(self) -> bool:
        if self.side == PSION:
            return len(self.path) <= 3
        return Path(self.path).parent == Path(self.path)

    @property
    def title(self) -> str:
        return f"Psion {self.path}" if self.side == PSION else f"Computer {self.path}"

    def child(self, name: str) -> str:
        if self.side == PSION:
            return join_remote(self.path, name)
        return str(Path(self.path) / name)

    def parent_path(self) -> str:
        if self.side == PSION:
            return parent_remote(self.path)
        return str(Path(self.path).parent)

    def same_device(self, other: "Panel") -> bool:
        return self.side == other.side and (self.side == LOCAL or self.drive == other.drive)

    def same_folder(self, other: "Panel") -> bool:
        if self.side != other.side:
            return False
        if self.side == PSION:
            return self.path.casefold() == other.path.casefold()
        return self.path == other.path

    def set_location(self, side: str, path: str) -> None:
        self.side = side
        self.path = self.normalise(side, path)
        self.items, self.cursor, self.marked, self.drive_info = [], 0, set(), None

    # listing
    def set_items(self, items: list[Item], focus: str | None = None, error: str = "") -> None:
        """Install a listing, keeping the cursor on ``focus`` or the same name."""
        if focus is None and self.current is not None:
            focus = self.current.name
        self.items = ([] if self.is_root else [PARENT]) + list(items)
        self.error = error
        names = {item.name for item in self.items}
        self.marked &= names
        self.cursor = 0
        if focus is not None:
            for index, item in enumerate(self.items):
                if item.name == focus:
                    self.cursor = index
                    break

    def names(self) -> set[str]:
        names = {item.name for item in self.items if not item.parent}
        return {name.casefold() for name in names} if self.side == PSION else names

    def contains(self, name: str) -> bool:
        return (name.casefold() if self.side == PSION else name) in self.names()

    # cursor
    @property
    def current(self) -> Item | None:
        return self.items[self.cursor] if 0 <= self.cursor < len(self.items) else None

    def move(self, delta: int) -> None:
        if self.items:
            self.cursor = max(0, min(len(self.items) - 1, self.cursor + delta))

    def home(self) -> None:
        self.cursor = 0

    def end(self) -> None:
        self.cursor = max(0, len(self.items) - 1)

    def page(self, direction: int) -> None:
        self.move(direction * max(1, self.page_size - 1))

    def toggle(self) -> None:
        item = self.current
        if item is not None and not item.parent:
            self.marked ^= {item.name}
        self.move(1)

    def targets(self) -> list[Item]:
        """Marked items in listing order, else the item under the cursor."""
        marked = [item for item in self.items if item.name in self.marked]
        if marked:
            return marked
        item = self.current
        return [] if item is None or item.parent else [item]

    def summary(self) -> str:
        files = [item for item in self.items if not item.parent]
        marked = [item for item in files if item.name in self.marked]
        text = f"{len(files)} entries"
        if marked:
            text = (f"{len(marked)} of {len(files)} marked, "
                    f"{sum(item.size for item in marked):,} bytes")
        if self.drive_info:
            text += (f" | {human_size(self.drive_info['free'])} free of "
                     f"{human_size(self.drive_info['size'])}")
        return text


# ---- plans --------------------------------------------------------------------
@dataclass
class Plan:
    action: str
    summary: str
    source: Panel
    target: Panel | None = None
    items: list[Item] = field(default_factory=list)
    name: str = ""

    @property
    def sources(self) -> list[str]:
        return [self.source.child(item.name) for item in self.items]


def _need(panel: Panel) -> list[Item]:
    items = panel.targets()
    if not items:
        raise PlanError("Nothing selected: move the cursor to a file or mark files with "
                        "Insert/Space.")
    return items


def _names(items: list[Item], limit: int = 8) -> str:
    lines = ["  " + item.name + (" (folder)" if item.is_dir else "") for item in items[:limit]]
    if len(items) > limit:
        lines.append(f"  … and {len(items) - limit} more")
    return "\n".join(lines)


def _clashes(target: Panel, names: list[str]) -> None:
    taken = [name for name in names if target.contains(name)]
    if taken:
        raise PlanError(f"Already exists in {target.title} (nothing is overwritten): "
                        f"{', '.join(taken)}")


def validate_name(name: str, side: str) -> str:
    name = (name or "").strip()
    forbidden = "\\/:*?\"<>|" if side == PSION else "/" + ("\\" if os.sep == "\\" else "")
    if not name or name in (".", "..") or any(char in forbidden for char in name) or "\0" in name:
        raise PlanError(f"Invalid name {name!r}: it must not be empty, '.', '..' or contain "
                        f"any of {forbidden}")
    return name


def plan_copy(source: Panel, target: Panel) -> Plan:
    items = _need(source)
    if any(item.is_dir for item in items):
        raise PlanError(NO_RECURSION)
    if source.side == PSION and target.side == PSION:
        raise PlanError("Copying from Psion to Psion is not supported; copy to a computer "
                        "folder first.")
    if source.same_folder(target):
        raise PlanError("Source and target are the same folder.")
    _clashes(target, [item.name for item in items])
    action = {(LOCAL, PSION): "upload", (PSION, LOCAL): "download",
              (LOCAL, LOCAL): "local_copy"}[source.side, target.side]
    verify = ("each upload is read back and verified" if action == "upload"
              else "each copy is verified before it appears")
    total = sum(item.size for item in items)
    return Plan(action, f"Copy {len(items)} file(s), {total:,} bytes, raw bytes\n"
                        f"from {source.title}\nto   {target.title}\n\n{_names(items)}\n\n"
                        f"Nothing is overwritten; {verify}.", source, target, items)


def plan_convert(source: Panel, target: Panel) -> Plan:
    items = _need(source)
    if any(item.is_dir for item in items):
        raise PlanError(NO_RECURSION)
    kinds = {item.kind for item in items}
    if kinds == {"MBM"}:
        if len(items) > 1:
            raise PlanError("Convert one MBM at a time (each becomes one PNG per bitmap).")
        if target.side != LOCAL:
            raise PlanError("MBM → PNG writes images to the computer: switch the other panel "
                            "to a computer folder (F9).")
        stem = os.path.splitext(items[0].name)[0]
        return Plan("mbm_to_png", f"Convert {items[0].name} from {source.title}\n"
                                  f"to PNG in {target.title}\n(one PNG per bitmap section; "
                                  f"several sections are numbered NAME-0.png, NAME-1.png, …)",
                    source, target, items, stem + ".png")
    if kinds == {"Image"}:
        if source.side != LOCAL:
            raise PlanError("Images → MBM takes images from a computer panel.")
        stem = os.path.splitext(items[0].name)[0]
        return Plan("images_to_mbm", f"Encode {len(items)} image(s) as one MBM "
                                     f"({len(items)} bitmap section(s))\nfrom {source.title}\n"
                                     f"to   {target.title}\n\n{_names(items)}",
                    source, target, items, stem + ".mbm")
    raise PlanError("Shift+F5 converts either one MBM into PNG images, or one or more images "
                    "(PNG, JPEG, BMP, …) into a single MBM. The selection contains other "
                    "kinds of file; use F5 for a raw copy.")


def plan_move(source: Panel, target: Panel) -> Plan:
    items = _need(source)
    if not source.same_device(target):
        raise PlanError(CROSS_DEVICE_MOVE)
    if source.same_folder(target):
        raise PlanError("The other panel shows the same folder; use Shift+F6 to rename.")
    _clashes(target, [item.name for item in items])
    return Plan("move", f"Move {len(items)} item(s)\nfrom {source.title}\nto   {target.title}"
                        f"\n\n{_names(items)}\n\nNothing is overwritten.", source, target, items)


def plan_rename(panel: Panel, new_name: str) -> Plan:
    items = _need(panel)
    if len(items) != 1:
        raise PlanError("Rename works on one item: unmark the others or move the cursor.")
    new_name = validate_name(new_name, panel.side)
    if new_name == items[0].name:
        raise PlanError("The new name is the same as the old one.")
    if panel.contains(new_name) and new_name.casefold() != items[0].name.casefold():
        raise PlanError(f"{new_name} already exists (nothing is overwritten).")
    return Plan("rename", f"Rename {items[0].name} to {new_name}", panel, None, items, new_name)


def plan_mkdir(panel: Panel, name: str) -> Plan:
    name = validate_name(name, panel.side)
    if panel.contains(name):
        raise PlanError(f"{name} already exists.")
    return Plan("mkdir", f"Create folder {name} in {panel.title}", panel, None, [], name)


def plan_delete(panel: Panel) -> Plan:
    items = _need(panel)
    folders = [item for item in items if item.is_dir]
    if panel.side == LOCAL:
        for item in folders:
            with os.scandir(panel.child(item.name)) as listing:
                occupied = any(listing)
            if occupied:
                raise PlanError(f"{item.name} is not empty: recursive delete is not supported "
                                f"in this version. Delete its contents first.")
    note = ("\n\nFolders are removed only if empty (no recursive delete)." if folders else "")
    return Plan("delete", f"Delete {len(items)} item(s) from {panel.title}?\n\n"
                          f"{_names(items)}{note}\n\nThis cannot be undone.", panel, None, items)


def plan_view(panel: Panel) -> Plan:
    item = panel.current
    if item is None or item.parent or item.is_dir:
        raise PlanError("F3 views a file; Enter opens a folder.")
    if panel.side == PSION and item.kind != "MBM" and item.size > VIEW_LIMIT:
        raise PlanError(f"{item.name} is larger than {VIEW_LIMIT // 1024} KiB; copy it to "
                        f"the computer with F5 to inspect it.")
    return Plan("view", f"View {item.name}", panel, None, [item])


# ---- execution (worker thread) ---------------------------------------------------
def local_copy(sources: list[str], directory: str, progress: Progress) -> list[dict]:
    """No-clobber local copy, verified by digest before the file is published."""
    done = []
    for source in map(Path, sources):
        destination = Path(directory) / source.name
        if os.path.lexists(destination):
            raise PsionError(f"local destination exists: {destination}")
        size = source.stat().st_size
        digest = hashlib.sha256()

        def write(output):
            progress.phase(f"Copying {source.name}", size)
            with open(source, "rb") as stream:
                while block := stream.read(CHUNK):
                    output.write(block)
                    digest.update(block)
                    progress.advance(len(block))

        try:
            temporary = write_local_temporary(destination.parent, write)
        except (PsionError, OSError) as exc:
            completed = ", ".join(item["destination"] for item in done) or "none"
            raise PsionError(f"{source.name}: copy NOT completed: {exc}; files completed "
                             f"before this: {completed}") from exc
        try:
            with open(temporary, "rb") as check:
                copied = hashlib.file_digest(check, "sha256").hexdigest()
            if copied != digest.hexdigest():
                raise PsionError(f"{source.name}: copy verification failed")
            stat = source.stat()
            os.utime(temporary, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            publish_local(temporary, destination, False)
        finally:
            if temporary.exists():
                temporary.unlink()
        done.append(dict(source=str(source), destination=str(destination),
                         bytes=size, sha256=copied))
    return done


def view_data(plan: Plan, session: DeviceSession | None, progress: Progress) -> dict:
    """Load a file for F3: decoded MBM/image pages when possible, else text."""
    item = plan.items[0]
    path = plan.sources[0]
    if item.kind == "MBM":
        result = (session.fetch_mbm(path, progress) if plan.source.side == PSION
                  else open_local_mbm(path))
        return dict(kind="images", title=path, pages=[
            (image, f"Bitmap {index + 1} of {len(result['pages'])}: {section['width']}×"
                    f"{section['height']}, {section['bits']} bpp "
                    f"{'colour' if section['color'] else 'grey'}, "
                    f"compression {section['compression']}")
            for index, (image, section) in enumerate(result["pages"])])
    if plan.source.side == PSION:
        with session.client(progress) as client:
            progress.phase(f"Reading {item.name}", client.stat(path).size)
            data = read_verified(client, path, VIEW_LIMIT)
    else:
        with open(path, "rb") as stream:
            data = stream.read(VIEW_LIMIT if item.kind == "Image" else TEXT_VIEW_BYTES)
    if item.kind == "Image":
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                return dict(kind="images", title=path, pages=[
                    (image.copy(), f"{image.width}×{image.height}, {image.mode}")])
        except ImportError:
            pass
        except Exception as exc:  # Pillow raises many types for bad files
            raise PsionError(f"cannot read image {item.name}: {exc}") from exc
    return dict(kind="text", title=path, text=text_preview(data, item.size))


def text_preview(data: bytes, size: int | None = None) -> str:
    data = data[:TEXT_VIEW_BYTES]
    note = (f"\n\n[first {len(data):,} of {size:,} bytes shown]"
            if size is not None and size > len(data) else "")
    printable = sum(32 <= byte < 127 or byte in (9, 10, 13) for byte in data)
    if not data or printable / len(data) > 0.9:
        return data.decode("cp1252", "replace") + note
    lines = []
    for offset in range(0, len(data), 16):
        row = data[offset:offset + 16]
        text = "".join(chr(byte) if 32 <= byte < 127 else "." for byte in row)
        lines.append(f"{offset:08x}  {row.hex(' '):<47}  {text}")
    return "\n".join(lines) + note


def execute(plan: Plan, session: DeviceSession | None, progress: Progress,
            options: dict | None = None) -> dict:
    """Perform a plan. Runs on the worker thread; raises PsionError/OSError on failure."""
    options = options or {}
    action, source, target = plan.action, plan.source, plan.target
    remote = source.side == PSION
    if (remote or (target and target.side == PSION)) and session is None:
        raise PsionError("not connected to ncpd; press F2 to retry")

    if action == "upload":
        return dict(done=session.upload_files(plan.sources, target.path, progress))
    if action == "download":
        destination = target.path if len(plan.items) > 1 else target.child(plan.items[0].name)
        return dict(done=session.download_files(plan.sources, destination, progress=progress))
    if action == "local_copy":
        return dict(done=local_copy(plan.sources, target.path, progress))
    if action == "mbm_to_png":
        name = validate_name(options.get("name") or plan.name, LOCAL)
        result = (session.fetch_mbm(plan.sources[0], progress) if remote
                  else open_local_mbm(plan.sources[0]))
        return save_images(result["data"], target.child(name))
    if action == "images_to_mbm":
        name = validate_name(options.get("name") or plan.name, target.side)
        mode, dither = options["mode"], int(options.get("dither", 100))
        if target.side == PSION:
            result = session.upload_mbm(plan.sources, target.child(name), mode, dither,
                                        progress=progress)
        else:
            result = encode_local_mbm(plan.sources, target.child(name), mode, dither)
        return {key: value for key, value in result.items() if key not in ("data", "pages")}
    if action == "move":
        moves = [(source.child(item.name), target.child(item.name)) for item in plan.items]
        return dict(done=_rename_all(source.side, moves, session, progress))
    if action == "rename":
        moves = [(source.child(plan.items[0].name), source.child(plan.name))]
        return dict(done=_rename_all(source.side, moves, session, progress))
    if action == "mkdir":
        if remote:
            session.mkdir(source.child(plan.name))
        else:
            Path(source.child(plan.name)).mkdir()
        return dict(done=[source.child(plan.name)])
    if action == "delete":
        return dict(done=_delete_all(plan, session, progress))
    if action == "view":
        return view_data(plan, session, progress)
    raise PsionError(f"unknown action {action}")


def _rename_all(side, moves, session, progress) -> list[str]:
    done = []

    def failed(exc):
        return PsionError(f"{exc}; completed before this: {', '.join(done) or 'none'}")

    if side == LOCAL:
        for old, new in moves:
            progress.check()
            try:
                if os.path.lexists(new) and not (
                        os.path.lexists(old) and os.path.samefile(old, new)):
                    raise PsionError(f"destination exists: {new}")
                os.rename(old, new)
            except (PsionError, OSError) as exc:
                raise failed(exc) from exc
            done.append(new)
        return done
    with session.client(progress) as client:
        for old, new in moves:
            progress.check()
            try:
                case_only = old.casefold() == new.casefold()
                if not case_only and client.exists(new):
                    raise PsionError(f"destination exists: {remote_path(new)}")
                client.rename(old, new)
            except PsionError as exc:
                raise failed(exc) from exc
            done.append(remote_path(new))
    return done


def _delete_all(plan: Plan, session, progress) -> list[str]:
    done = []
    panel = plan.source

    def one(item, client=None):
        path = panel.child(item.name)
        if client is None:
            if item.is_dir:
                os.rmdir(path)
            else:
                os.unlink(path)
        elif item.is_dir:
            if client.listdir(remote_path(path, directory=True)):
                raise PsionError(f"{item.name} is not empty: recursive delete is not supported "
                                 f"in this version")
            client.rmdir(path)
        else:
            client.delete(path)
        done.append(path)

    def run(client=None):
        for item in plan.items:
            progress.check()
            try:
                one(item, client)
            except (PsionError, OSError) as exc:
                raise PsionError(f"{exc}; deleted before this: {', '.join(done) or 'none'}"
                                 ) from exc

    if panel.side == PSION:
        with session.client(progress) as client:
            run(client)
    else:
        run()
    return done
