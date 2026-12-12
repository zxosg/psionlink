"""Restricted EPOC Release 3/4 file-only SIS deployment, not a native installer."""

import binascii
from dataclasses import dataclass
import ntpath
import struct
from typing import BinaryIO

from .errors import DeviceError, PsionError
from .rfsv32 import RFSV32, remote_path
from .transfers import file_chunks, upload_chunks

MAX_SIS_SIZE = 64 * 1024 * 1024


@dataclass(frozen=True)
class SisFile:
    destination: str
    offset: int
    length: int


@dataclass(frozen=True)
class SisPackage:
    uid: int
    name: str
    files: tuple[SisFile, ...]

    @classmethod
    def read(cls, stream: BinaryIO, drive: str = "C") -> "SisPackage":
        if len(drive) != 1 or not drive.isascii() or not drive.isalpha():
            raise PsionError("SIS drive must be one ASCII drive letter")
        stream.seek(0, 2)
        size = stream.tell()
        if not 68 <= size <= MAX_SIS_SIZE:
            raise PsionError("SIS must be between 68 bytes and 64 MiB")
        regions: list[tuple[int, int]] = []

        def region(offset: int, length: int) -> bytes:
            if offset < 0 or length < 0 or offset + length > size:
                raise PsionError("SIS contains an out-of-bounds offset or length")
            if length:
                if any(offset < end and start < offset + length for start, end in regions):
                    raise PsionError("overlapping SIS regions are unsupported")
                regions.append((offset, offset + length))
            stream.seek(offset)
            data = stream.read(length)
            if len(data) != length:
                raise PsionError("truncated SIS input")
            return data

        header = region(0, 68)
        uid, uid2, uid3, check = struct.unpack_from("<4I", header)
        if (uid2, uid3) != (0x1000006D, 0x10000419):
            raise PsionError("only pre-Unicode legacy EPOC SIS packages are supported")
        uid_bytes = header[:12]
        calculated = (binascii.crc_hqx(uid_bytes[::2], 0) |
                      binascii.crc_hqx(uid_bytes[1::2], 0) << 16)
        if check != calculated:
            raise PsionError("SIS UID checksum mismatch")
        languages, count, dependencies, selected, installed = struct.unpack_from("<5H", header, 18)
        install_drive, version = struct.unpack_from("<2I", header, 28)
        options, kind = struct.unpack_from("<2H", header, 36)
        language_ptr, files_ptr, req_ptr, extension_ptr, component_ptr = struct.unpack_from("<5I", header, 48)
        if (languages != 1 or not count or dependencies or selected or installed or
                install_drive or version != 100 or options not in (0, 2) or kind or extension_ptr):
            raise PsionError(
                "unsupported SIS variant: require fresh installer-v100, one-language, "
                "uncompressed CP1252, application/file-only package without dependencies "
                "or reserved extensions"
            )
        if req_ptr > size:
            raise PsionError("invalid SIS dependency pointer")
        region(language_ptr, 2)
        component = region(component_ptr, 8)
        name_len, name_ptr = struct.unpack("<2I", component)
        if not 0 < name_len <= 255:
            raise PsionError("unsupported SIS component name length")
        try:
            name = region(name_ptr, name_len).decode("cp1252")
        except UnicodeDecodeError as exc:
            raise PsionError("invalid SIS component name encoding") from exc
        records = region(files_ptr, count * 36)
        result = []
        seen: set[str] = set()
        for index in range(count):
            (flags, file_type, details, source_len, source_ptr,
             dest_len, dest_ptr, length, offset) = struct.unpack_from("<9I", records, index * 36)
            if flags or file_type or details:
                raise PsionError("SIS scripts, language variants, nested packages, run/text/null records unsupported")
            if source_len > 255 or not 0 < dest_len <= 255:
                raise PsionError("unsupported SIS filename length")
            region(source_ptr, source_len)
            try:
                destination = region(dest_ptr, dest_len).decode("cp1252")
            except UnicodeDecodeError as exc:
                raise PsionError("invalid SIS destination encoding") from exc
            if destination.startswith("!"):
                destination = drive.upper() + destination[1:]
            destination = remote_path(destination)
            if destination.endswith("\\") or destination.casefold() in seen:
                raise PsionError("SIS has a directory destination or duplicate target")
            seen.add(destination.casefold())
            # Validate the payload interval without loading it into memory.
            if offset < 68 or offset + length > size:
                raise PsionError("SIS file payload is truncated or has an invalid offset")
            if length:
                if any(offset < end and start < offset + length for start, end in regions):
                    raise PsionError("overlapping SIS payload regions are unsupported")
                regions.append((offset, offset + length))
            result.append(SisFile(destination, offset, length))
        destinations = {f.destination.casefold() for f in result}
        for item in result:
            parent = ntpath.dirname(item.destination)
            while len(parent) > 3:
                if parent.casefold() in destinations:
                    raise PsionError("SIS file/directory target conflict")
                parent = ntpath.dirname(parent)
        return cls(uid, name, tuple(result))

    def plan(self) -> dict:
        return dict(
            name=self.name, uid=f"0x{self.uid:08x}",
            mode="unmanaged file-only deployment",
            files=[dict(destination=f.destination, bytes=f.length) for f in self.files],
            limitations=["no dependencies, native installer, execution, or uninstall registration",
                         "UID checksum checked; legacy package CRC16 and signatures not verified"],
        )

    def install_files(self, client: RFSV32, stream: BinaryIO) -> dict:
        # Complete target preflight before the first mutation.
        for item in self.files:
            if client.exists(item.destination):
                raise PsionError(f"SIS target exists; refusing overwrite: {item.destination}")
        completed: list[str] = []
        try:
            for item in self.files:
                parent = ntpath.dirname(item.destination).rstrip("\\") + "\\"
                if len(parent) > 3:
                    try:
                        client.mkdir(parent)
                    except DeviceError as exc:
                        if exc.code != -11:
                            raise
                        if not client.stat(parent).attributes & 0x10:
                            raise PsionError(f"SIS parent is not a directory: {parent}") from exc
                stream.seek(item.offset)
                upload_chunks(client, file_chunks(stream, item.length), item.destination)
                completed.append(item.destination)
        except (PsionError, OSError) as exc:
            raise PsionError(
                f"SIS deployment NOT complete: {exc}; verified files already deployed: "
                f"{completed!r}. No automatic rollback; directories/staging files may remain."
            ) from exc
        return dict(status="files-deployed", verified_files=completed,
                    native_installation="NOT performed",
                    registration="NOT performed", verification="per-file read-back SHA-256",
                    limitations=self.plan()["limitations"])
