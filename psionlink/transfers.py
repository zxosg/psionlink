"""Streaming transfers with read-back verification and no-clobber publication."""

import hashlib
import os
from pathlib import Path
import tempfile
from collections.abc import Iterator
from uuid import uuid4

from .errors import PsionError
from .rfsv32 import CHUNK_SIZE, RFSV32, remote_path


def file_chunks(stream, length: int | None = None) -> Iterator[bytes]:
    remaining = length
    while remaining is None or remaining > 0:
        block = stream.read(CHUNK_SIZE if remaining is None else min(CHUNK_SIZE, remaining))
        if not block:
            if remaining:
                raise PsionError("local input ended before the declared payload length")
            return
        yield block
        if remaining is not None:
            remaining -= len(block)


def fingerprint(chunks: Iterator[bytes]) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    for block in chunks:
        size += len(block)
        digest.update(block)
    return size, digest.hexdigest()


def upload_chunks(client: RFSV32, chunks: Iterator[bytes], destination: str) -> dict:
    destination = remote_path(destination)
    if destination.endswith("\\"):
        raise PsionError("upload destination must name a file")
    if client.exists(destination):
        raise PsionError(f"destination exists; remote overwrite is not supported: {destination}")
    parent = destination.rsplit("\\", 1)[0] + "\\"
    staging = remote_path(parent + "pl" + uuid4().hex[:12] + ".tmp")
    expected_hash = hashlib.sha256()
    expected_size = 0

    def measured() -> Iterator[bytes]:
        nonlocal expected_size
        for block in chunks:
            expected_size += len(block)
            if expected_size > 0x7FFFFFFF:
                raise PsionError("files larger than 2 GiB - 1 are unsupported")
            expected_hash.update(block)
            yield block

    # A failed CREATE may mean a collision or an uncertain create outcome.
    # Do not delete the staging name blindly, including on a broken connection.
    try:
        written = client.write_new(staging, measured())
        actual = fingerprint(client.read_chunks(staging))
        if written != expected_size or actual != (expected_size, expected_hash.hexdigest()):
            raise PsionError("remote read-back does not match uploaded bytes")
        if client.stat(staging).size != expected_size:
            raise PsionError("remote metadata does not match uploaded size")
        client.rename(staging, destination)
    except (PsionError, OSError) as exc:
        raise PsionError(
            f"upload NOT completed: {exc}; staging path may remain: {staging}. "
            "If the connection failed during rename, inspect the destination too."
        ) from exc
    except KeyboardInterrupt as exc:
        exc.add_note(f"upload staging path may remain: {staging}; inspect the destination too")
        raise
    return dict(status="transferred", bytes=expected_size,
                sha256=expected_hash.hexdigest(), destination=destination,
                verification="staging read-back SHA-256; device acknowledged rename")


def upload(client: RFSV32, source: str | Path, destination: str) -> dict:
    with open(source, "rb") as stream:
        initial = os.fstat(stream.fileno())
        if initial.st_size > 0x7FFFFFFF:
            raise PsionError("files larger than 2 GiB - 1 are unsupported")

        def stable_chunks() -> Iterator[bytes]:
            yield from file_chunks(stream, initial.st_size)
            final = os.fstat(stream.fileno())
            if ((initial.st_size, initial.st_mtime_ns, initial.st_ctime_ns) !=
                    (final.st_size, final.st_mtime_ns, final.st_ctime_ns)):
                raise PsionError("local source changed during upload")

        return upload_chunks(client, stable_chunks(), destination)


def verified_chunks(client: RFSV32, source: str, max_size: int | None = None) -> Iterator[bytes]:
    """Yield a remote file; raise after the last block unless it was complete and unchanged."""
    source = remote_path(source)
    before = client.stat(source)
    if before.attributes & 0x10:
        raise PsionError("download source is a directory")
    if max_size is not None and before.size > max_size:
        raise PsionError(f"remote file is larger than the {max_size}-byte limit")
    size = 0
    for block in client.read_chunks(source):
        size += len(block)
        if size > before.size:
            raise PsionError("remote file grew during download")
        yield block
    after = client.stat(source)
    if size != before.size or before != after:
        raise PsionError("remote file changed or transfer ended prematurely")


def read_verified(client: RFSV32, source: str, max_size: int) -> bytes:
    return b"".join(verified_chunks(client, source, max_size))


def publish_local(temporary: Path, destination: Path, overwrite: bool) -> None:
    """Move a complete temporary file into place, never replacing unless asked."""
    if overwrite:
        os.replace(temporary, destination)
    else:
        os.link(temporary, destination)
        temporary.unlink()


def write_local_temporary(directory: Path, write) -> Path:
    """Create a synced temporary sibling via ``write(stream)``; remove it on failure."""
    with tempfile.NamedTemporaryFile(mode="wb", prefix=".psionlink-",
                                     dir=directory, delete=False) as output:
        temporary = Path(output.name)
        try:
            write(output)
            output.flush()
            os.fsync(output.fileno())
        except BaseException:
            output.close()
            temporary.unlink()
            raise
    return temporary


def download(client: RFSV32, source: str, destination: str | Path,
             overwrite: bool = False) -> dict:
    destination = Path(destination)
    if not overwrite and os.path.lexists(destination):
        raise PsionError(f"local destination exists: {destination}")
    digest = hashlib.sha256()
    size = 0

    def write(output) -> None:
        nonlocal size
        for block in verified_chunks(client, source):
            output.write(block)
            digest.update(block)
            size += len(block)

    temporary = write_local_temporary(destination.parent, write)
    try:
        publish_local(temporary, destination, overwrite)
    finally:
        if temporary.exists():
            temporary.unlink()
    return dict(status="transferred", bytes=size, sha256=digest.hexdigest(),
                destination=str(destination),
                verification="received size and unchanged remote metadata; local SHA-256")
