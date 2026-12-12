"""RFSV32 wire operations, implemented from protocol facts, not upstream code."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import re
import struct
from collections.abc import Iterator

from .errors import DeviceError, ProtocolError, PsionError
from .transport import FrameTransport

CHUNK_SIZE = 2000


def remote_path(value: str, *, directory: bool = False) -> str:
    value = value.replace("/", "\\")
    if not re.fullmatch(r"[A-Za-z]:\\.*", value):
        raise PsionError("remote paths must be absolute, e.g. C:\\Documents\\file")
    parts = value[3:].rstrip("\\").split("\\")
    if any(p in (".", "..") or any(ord(c) < 32 or c in '*?:"<>|' for c in p)
           or (p and (p.endswith(" ") or p.endswith("."))) for p in parts):
        raise PsionError(f"unsafe remote path: {value!r}")
    if "" in parts and parts != [""]:
        raise PsionError("empty remote path component")
    value = value[0].upper() + value[1:]
    if directory and not value.endswith("\\"):
        value += "\\"
    try:
        encoded = value.encode("cp1252")
    except UnicodeEncodeError as exc:
        raise PsionError("this release supports CP1252 remote names only") from exc
    if len(encoded) > 255:
        raise PsionError("remote path exceeds 255 encoded bytes")
    return value


def path_field(value: str, *, directory: bool = False) -> bytes:
    encoded = remote_path(value, directory=directory).encode("cp1252")
    return struct.pack("<H", len(encoded)) + encoded


def exact(data: bytes, size: int, what: str) -> bytes:
    if len(data) != size:
        raise ProtocolError(f"{what}: expected {size} bytes, got {len(data)}")
    return data


def decode_name(data: bytes) -> str:
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError as exc:
        raise ProtocolError("device returned a name outside the supported CP1252 encoding") from exc


@dataclass(frozen=True)
class Entry:
    name: str
    attributes: int
    size: int
    modified_epoc_us: int
    uids: tuple[int, int, int]

    def to_dict(self) -> dict:
        return asdict(self)


def parse_entry(data: bytes, name: str | None = None) -> tuple[Entry, int]:
    if len(data) < 36:
        raise ProtocolError("truncated RFSV32 entry header")
    short_len, attr, size, lo, hi, uid1, uid2, uid3, long_len = struct.unpack_from("<9I", data)
    long_end = 36 + long_len
    end = (((long_end + 3) & ~3) + short_len + 3) & ~3
    if long_len > 255 or short_len > 255 or end > len(data):
        raise ProtocolError("truncated or oversized RFSV32 entry names")
    decoded = decode_name(data[36:long_end])
    return Entry(name if name is not None else decoded, attr, size,
                 lo | hi << 32, (uid1, uid2, uid3)), end


class RFSV32:
    """One synchronous session. Never replay mutations after a connection loss."""

    def __init__(self, transport: FrameTransport):
        self.transport = transport
        self.sequence = 0
        self.ready = False

    def connect(self) -> str:
        self.transport.send_frame(b"NCP$INFO\0")
        info = self.transport.receive_frame()
        if info.startswith(b"No Psion Connected"):
            raise PsionError("ncpd is running but no Psion is connected: enable Remote Link on "
                             "the Psion at ncpd's baud rate and check the cable")
        if info != b"Series 5\0":
            raise PsionError(f"ncpd reports {info!r}; an EPOC32/Series 5 link is required")
        self.transport.send_frame(b"SYS$RFSV\0")
        if self.transport.receive_frame() != b"Ok\0":
            raise ProtocolError("ncpd could not open SYS$RFSV")
        self.ready = True
        return "EPOC32 (ncpd Series 5)"

    def request(self, opcode: int, payload: bytes = b"") -> bytes:
        if not self.ready:
            raise ProtocolError("RFSV32 session is not connected")
        seq = self.sequence
        self.sequence = (seq + 1) & 0xFFFF
        try:
            self.transport.send_frame(struct.pack("<HH", opcode, seq) + payload)
            reply = self.transport.receive_frame()
            if len(reply) < 8:
                raise ProtocolError("truncated RFSV32 response")
            kind, serial, code = struct.unpack_from("<HHi", reply)
            if kind != 0x11 or serial != seq:
                raise ProtocolError(f"unexpected RFSV32 response type/sequence: {kind:#x}/{serial}")
            if code > 0 or code < -43:
                raise ProtocolError(f"invalid RFSV32 status: {code}")
        except (PsionError, OSError, KeyboardInterrupt):
            self.ready = False
            self.transport.close()
            raise
        if code:
            raise DeviceError(code, f"RFSV32 opcode {opcode:#x}")
        return reply[8:]

    def empty(self, opcode: int, payload: bytes = b"") -> None:
        exact(self.request(opcode, payload), 0, f"opcode {opcode:#x}")

    @contextmanager
    def handle(self, opcode: int, payload: bytes) -> Iterator[int]:
        data = self.request(opcode, payload)
        handle, = struct.unpack("<I", exact(data, 4, "open handle"))
        try:
            yield handle
        except BaseException as exc:
            if self.ready:
                try:
                    self.empty(0x01, struct.pack("<I", handle))
                except (PsionError, OSError) as close_error:
                    exc.add_note(f"also failed to close remote handle: {close_error}")
            raise
        else:
            self.empty(0x01, struct.pack("<I", handle))

    def drives(self) -> list[str]:
        data = exact(self.request(0x13), 26, "drive list")
        return [chr(65 + i) for i, present in enumerate(data) if present]

    def drive_info(self, drive: str) -> dict:
        if not re.fullmatch("[A-Za-z]:?", drive):
            raise PsionError("drive must be a letter, e.g. C")
        data = self.request(0x14, struct.pack("<I", ord(drive[0].upper()) - 65))
        if len(data) < 40:
            raise ProtocolError("truncated drive information")
        media, battery, attrs, media_attrs, uid = struct.unpack_from("<5I", data)
        size, free = struct.unpack_from("<QQ", data, 20)
        label_len, = struct.unpack_from("<I", data, 36)
        if label_len > 255 or len(data) != 40 + label_len:
            raise ProtocolError("invalid drive volume label length")
        return dict(drive=drive[0].upper(), media_type=media, battery=battery,
                    attributes=attrs, media_attributes=media_attrs, uid=uid,
                    size=size, free=free, label=decode_name(data[40:]))

    def stat(self, path: str) -> Entry:
        data = self.request(0x1C, path_field(path))
        entry, used = parse_entry(data, remote_path(path).rstrip("\\").split("\\")[-1])
        exact(data, used, "remote entry")
        return entry

    def exists(self, path: str) -> bool:
        try:
            self.stat(path)
            return True
        except DeviceError as exc:
            if exc.code in (-1, -12):
                return False
            raise

    def listdir(self, path: str) -> list[Entry]:
        entries = []
        with self.handle(0x10, struct.pack("<I", 0x10000016) +
                         path_field(path, directory=True)) as handle:
            while True:
                try:
                    data = self.request(0x12, struct.pack("<I", handle))
                except DeviceError as exc:
                    if exc.code == -25:
                        break
                    raise
                if not data:
                    raise ProtocolError("empty directory page without EOF")
                while data:
                    entry, used = parse_entry(data)
                    entries.append(entry)
                    data = data[used:]
        return entries

    def read_chunks(self, path: str) -> Iterator[bytes]:
        with self.handle(0x16, struct.pack("<I", 1) + path_field(path)) as handle:
            while True:
                try:
                    data = self.request(0x18, struct.pack("<II", handle, CHUNK_SIZE))
                except DeviceError as exc:
                    if exc.code == -25:
                        break
                    raise
                if len(data) > CHUNK_SIZE:
                    raise ProtocolError("device returned more file data than requested")
                if not data:
                    break
                yield data

    def write_new(self, path: str, chunks: Iterator[bytes]) -> int:
        count = 0
        with self.handle(0x29, struct.pack("<I", 0x200) + path_field(path)) as handle:
            for block in chunks:
                for offset in range(0, len(block), CHUNK_SIZE):
                    part = block[offset:offset + CHUNK_SIZE]
                    self.empty(0x19, struct.pack("<I", handle) + part)
                    count += len(part)
            self.empty(0x1D, struct.pack("<I", handle))
        return count

    def mkdir(self, path: str) -> None:
        self.empty(0x20, path_field(path, directory=True))

    def rename(self, source: str, destination: str) -> None:
        self.empty(0x1F, path_field(source) + path_field(destination))

    def delete(self, path: str) -> None:
        self.empty(0x1B, path_field(path))

    def rmdir(self, path: str) -> None:
        if len(remote_path(path).rstrip("\\")) <= 2:
            raise PsionError("refusing to remove a drive root")
        self.empty(0x21, path_field(path, directory=True))
