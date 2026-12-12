"""ncpd TCP envelopes; no serial-link logic belongs at this boundary."""

import socket
import struct
import math
from typing import Protocol

from .errors import ProtocolError, PsionError

MAX_FRAME = 16384


class FrameTransport(Protocol):
    def send_frame(self, data: bytes) -> None: ...
    def receive_frame(self) -> bytes: ...
    def close(self) -> None: ...


class NcpTransport:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.closed = False

    @classmethod
    def connect(cls, host: str = "localhost", port: int = 7501,
                timeout: float = 20.0) -> "NcpTransport":
        if not math.isfinite(timeout) or timeout <= 0 or not 1 <= port <= 65535:
            raise PsionError("port must be 1..65535 and timeout must be positive and finite")
        try:
            return cls(socket.create_connection((host, port), timeout))
        except OSError as exc:
            raise PsionError(f"cannot connect to ncpd at {host}:{port}: {exc}") from exc

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.sock.close()

    def _fail(self, message: str) -> None:
        self.close()
        raise ProtocolError(message)

    def _read_exact(self, size: int) -> bytes:
        result = bytearray()
        while len(result) < size:
            part = self.sock.recv(size - len(result))
            if not part:
                self._fail(f"ncpd disconnected mid-frame ({len(result)}/{size} bytes)")
            result.extend(part)
        return bytes(result)

    def send_frame(self, data: bytes) -> None:
        if self.closed:
            raise ProtocolError("transport is closed; reconnect explicitly")
        if not 0 < len(data) <= MAX_FRAME:
            raise ProtocolError(f"invalid outgoing frame length: {len(data)}")
        wire = memoryview(struct.pack("!I", len(data)) + data)
        try:
            while wire:
                count = self.sock.send(wire)
                if count <= 0:
                    self._fail("ncpd disconnected during send; outcome unknown")
                wire = wire[count:]
        except OSError as exc:
            self._fail(f"ncpd send failed; outcome unknown: {exc}")
        except KeyboardInterrupt:
            self.close()
            raise

    def receive_frame(self) -> bytes:
        if self.closed:
            raise ProtocolError("transport is closed; reconnect explicitly")
        try:
            size, = struct.unpack("!I", self._read_exact(4))
            if not 0 < size <= MAX_FRAME:
                self._fail(f"invalid ncpd frame length: {size}")
            return self._read_exact(size)
        except OSError as exc:
            self._fail(f"ncpd receive failed; outcome unknown: {exc}")
        except KeyboardInterrupt:
            self.close()
            raise
