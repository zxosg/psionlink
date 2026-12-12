"""CLI integration over real loopback TCP, with a tiny independent peer."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest

from psionlink.cli import main
from tests.test_sis_cli import legacy_sis


class NcpPeer:
    def __init__(self):
        self.files = {}
        self.directories = {"C:\\"}
        self.corrupt_read = False
        self.failures = []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen()
        self.listener.settimeout(0.1)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.serve)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.stop.set()
        self.thread.join(3)
        self.listener.close()
        if self.thread.is_alive():
            raise AssertionError("protocol peer failed to stop")
        if self.failures:
            raise self.failures[0]

    @staticmethod
    def receive(sock):
        def exact(count):
            data = bytearray()
            while len(data) < count:
                part = sock.recv(count - len(data))
                if not part:
                    if not data:
                        return None
                    raise AssertionError("client truncated a frame")
                data.extend(part)
            return bytes(data)
        header = exact(4)
        if header is None:
            return None
        size = int.from_bytes(header, "big")
        if not 0 < size <= 16384:
            raise AssertionError("client sent an invalid frame length")
        return exact(size)

    @staticmethod
    def send(sock, payload):
        message = len(payload).to_bytes(4, "big") + payload
        sock.sendall(message[:2])
        sock.sendall(message[2:5])
        sock.sendall(message[5:])

    @staticmethod
    def path(data, offset=0):
        length = int.from_bytes(data[offset:offset + 2], "little")
        start = offset + 2
        return data[start:start + length].decode("cp1252"), start + length

    def metadata(self, path):
        name = path.rstrip("\\").split("\\")[-1].encode("cp1252")
        directory = path in self.directories
        content = b"" if directory else self.files[path]
        data = struct.pack("<9I", 0, 0x10 if directory else 0x20, len(content),
                           0, 0, 0, 0, 0, len(name)) + name
        return data + b"\0" * (-len(data) % 4)

    def serve(self):
        while not self.stop.is_set():
            try:
                sock, _ = self.listener.accept()
            except TimeoutError:
                continue
            with sock:
                sock.settimeout(2)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    if self.receive(sock) != b"NCP$INFO\0":
                        raise AssertionError("missing ncpd information request")
                    self.send(sock, b"Series 5\0")
                    if self.receive(sock) != b"SYS$RFSV\0":
                        raise AssertionError("missing service selection")
                    self.send(sock, b"Ok\0")
                    self.session(sock)
                except BaseException as exc:
                    self.failures.append(exc)

    def session(self, sock):
        handles = {}
        next_handle = 1
        expected_serial = 0
        while True:
            message = self.receive(sock)
            if message is None:
                return
            opcode, serial = struct.unpack_from("<HH", message)
            if serial != expected_serial:
                raise AssertionError("client sent incorrect sequence")
            expected_serial = (serial + 1) & 65535
            data = message[4:]
            payload = b""
            status = 0
            if opcode == 0x13:
                payload = b"\0\0\1" + b"\0" * 23
            elif opcode == 0x14:
                payload = struct.pack("<5IQQI", 1, 0, 0, 0, 12, 100000, 90000, 3) + b"RAM"
            elif opcode == 0x1C:
                path, _ = self.path(data)
                if path in self.files or path in self.directories:
                    payload = self.metadata(path)
                else:
                    status = -1
            elif opcode in (0x16, 0x29, 0x10):
                path, _ = self.path(data, 4)
                if opcode == 0x29 and (path in self.files or path in self.directories):
                    status = -11
                elif opcode == 0x16 and path not in self.files:
                    status = -1
                else:
                    if opcode == 0x29:
                        self.files[path] = b""
                    handles[next_handle] = [path, 0, opcode]
                    payload = struct.pack("<I", next_handle)
                    next_handle += 1
            elif opcode in (0x01, 0x18, 0x19, 0x1D, 0x12):
                handle, = struct.unpack_from("<I", data)
                path, offset, opened_as = handles[handle]
                if opcode == 0x01:
                    del handles[handle]
                elif opcode == 0x18:
                    requested, = struct.unpack_from("<I", data, 4)
                    payload = self.files[path][offset:offset + min(requested, 137)]
                    handles[handle][1] += len(payload)
                    if payload and self.corrupt_read:
                        payload = bytes([payload[0] ^ 1]) + payload[1:]
                elif opcode == 0x19:
                    if opened_as != 0x29:
                        raise AssertionError("client wrote to a read-only handle")
                    self.files[path] += data[4:]
                elif opcode == 0x12:
                    if offset:
                        status = -25
                    else:
                        children = [name for name in sorted(self.files)
                                    if name.startswith(path) and "\\" not in name[len(path):]]
                        payload = b"".join(self.metadata(name) for name in children)
                        handles[handle][1] = 1
                        if not payload:
                            status = -25
            elif opcode == 0x20:
                path, _ = self.path(data)
                if path in self.directories:
                    status = -11
                else:
                    self.directories.add(path)
            elif opcode == 0x1F:
                old, end = self.path(data)
                new, _ = self.path(data, end)
                if new in self.files:
                    status = -11
                else:
                    self.files[new] = self.files.pop(old)
            elif opcode == 0x1B:
                path, _ = self.path(data)
                del self.files[path]
            elif opcode == 0x21:
                path, _ = self.path(data)
                self.directories.remove(path)
            else:
                raise AssertionError(f"unhandled client opcode {opcode:#x}")
            self.send(sock, struct.pack("<HHi", 0x11, serial, status) + payload)


class EndToEndTests(unittest.TestCase):
    def command(self, peer, *args, expected=0):
        output, error = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            code = main(["--host", "127.0.0.1", "--port", str(peer.port)] + list(args))
        self.assertEqual(code, expected, error.getvalue())
        if expected:
            self.assertEqual(output.getvalue(), "")
            return error.getvalue()
        self.assertEqual(error.getvalue(), "")
        return json.loads(output.getvalue())

    def test_complete_cli_file_lifecycle_over_tcp(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            self.assertIn("EPOC32", self.command(peer, "device")["device"])
            self.assertEqual(self.command(peer, "drives"), ["C"])
            self.assertEqual(self.command(peer, "drive-info", "C")["free"], 90000)
            self.command(peer, "mkdir", "C:/Documents")
            source = Path(directory) / "source"
            destination = Path(directory) / "download"
            payload = bytes(range(256)) * 20 + b"\0\xff\r\n"
            source.write_bytes(payload)
            uploaded = self.command(peer, "upload", str(source), "C:/Documents/file")
            self.assertEqual(uploaded["bytes"], len(payload))
            self.assertEqual(peer.files, {"C:\\Documents\\file": payload})
            self.assertEqual(self.command(peer, "stat", "C:/Documents/file")["size"], len(payload))
            self.assertEqual(self.command(peer, "ls", "C:/Documents")[0]["name"], "file")
            downloaded = self.command(peer, "download", "C:/Documents/file", str(destination))
            self.assertEqual(downloaded["sha256"], uploaded["sha256"])
            self.assertEqual(destination.read_bytes(), payload)
            self.command(peer, "rename", "C:/Documents/file", "C:/Documents/moved")
            self.command(peer, "delete", "C:/Documents/moved")
            self.command(peer, "rmdir", "C:/Documents")
            self.assertEqual(peer.files, {})
            self.assertEqual(peer.directories, {"C:\\"})

    def test_cli_sis_file_deployment_over_tcp(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "demo.sis"
            source.write_bytes(legacy_sis())
            result = self.command(peer, "install", str(source), "--files-only")
            self.assertEqual(result["status"], "files-deployed")
            self.assertEqual(result["native_installation"], "NOT performed")
            self.assertEqual(peer.files, {"C:\\Apps\\Demo\\data.bin": b"\0\xff\r\n"})

    def test_cli_corrupt_readback_reports_failure_and_leaves_staging(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            peer.corrupt_read = True
            source = Path(directory) / "source"
            source.write_bytes(b"test data")
            error = self.command(peer, "upload", str(source), "C:/out", expected=1)
            self.assertIn("NOT completed", error)
            self.assertIn("staging path may remain", error)
            self.assertNotIn("C:\\out", peer.files)
            self.assertEqual(len(peer.files), 1)


if __name__ == "__main__":
    unittest.main()
