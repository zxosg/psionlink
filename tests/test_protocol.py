import socket
import struct
import threading
import unittest

from psionlink.errors import DeviceError, ProtocolError, PsionError
from psionlink.rfsv32 import RFSV32, parse_entry, path_field, remote_path
from psionlink.transport import MAX_FRAME, NcpTransport


class ShortSocket:
    def __init__(self, data=b"", step=1):
        self.data = bytearray(data)
        self.sent = bytearray()
        self.step = step
        self.closed = False
        self.zero_send = False

    def recv(self, count):
        result = bytes(self.data[:min(count, self.step)])
        del self.data[:len(result)]
        return result

    def send(self, data):
        if self.zero_send:
            return 0
        count = min(self.step, len(data))
        self.sent.extend(data[:count])
        return count

    def close(self):
        self.closed = True


def frame(payload):
    return struct.pack("!I", len(payload)) + payload


def response(seq, payload=b"", code=0):
    return struct.pack("<HHi", 0x11, seq, code) + payload


def entry(name=b"file", size=3, attr=0x20, short=b""):
    data = struct.pack("<9I", len(short), attr, size, 1, 2, 3, 4, 5, len(name)) + name
    data += b"\0" * (-len(data) % 4)
    data += short
    return data + b"\0" * (-len(data) % 4)


class ScriptTransport:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.sent = []
        self.closed = False

    def send_frame(self, data):
        self.sent.append(data)

    def receive_frame(self):
        return next(self.replies)

    def close(self):
        self.closed = True


def ready(replies):
    transport = ScriptTransport(replies)
    client = RFSV32(transport)
    client.ready = True
    return client, transport


class TransportTests(unittest.TestCase):
    def test_fragmented_header_body_and_short_sends(self):
        data = bytes(range(256)) * 20
        sock = ShortSocket(frame(data))
        transport = NcpTransport(sock)
        self.assertEqual(transport.receive_frame(), data)
        transport.send_frame(data)
        self.assertEqual(sock.sent, frame(data))

    def test_consecutive_frames_not_combined(self):
        transport = NcpTransport(ShortSocket(frame(b"a") + frame(b"bc"), step=999))
        self.assertEqual(transport.receive_frame(), b"a")
        self.assertEqual(transport.receive_frame(), b"bc")

    def test_eof_in_header_or_body_poison_connection(self):
        for data in (b"", b"\0\0", b"\0\0\0\5ab"):
            with self.subTest(data=data):
                sock = ShortSocket(data)
                transport = NcpTransport(sock)
                with self.assertRaisesRegex(ProtocolError, "mid-frame"):
                    transport.receive_frame()
                self.assertTrue(sock.closed)
                with self.assertRaisesRegex(ProtocolError, "closed"):
                    transport.send_frame(b"x")

    def test_invalid_frame_sizes(self):
        for length in (0, MAX_FRAME + 1, 0xFFFFFFFF):
            sock = ShortSocket(struct.pack("!I", length))
            with self.assertRaises(ProtocolError):
                NcpTransport(sock).receive_frame()
            self.assertTrue(sock.closed)

    def test_outgoing_size_checked_without_sending(self):
        for data in (b"", b"x" * (MAX_FRAME + 1)):
            sock = ShortSocket()
            with self.assertRaises(ProtocolError):
                NcpTransport(sock).send_frame(data)
            self.assertFalse(sock.sent)

    def test_zero_send_is_failure_not_retry(self):
        sock = ShortSocket()
        sock.zero_send = True
        with self.assertRaisesRegex(ProtocolError, "outcome unknown"):
            NcpTransport(sock).send_frame(b"abc")
        self.assertTrue(sock.closed)

    def test_interrupted_frame_io_closes_connection(self):
        class InterruptedSocket(ShortSocket):
            def recv(self, count):
                raise KeyboardInterrupt

            def send(self, data):
                raise KeyboardInterrupt
        for operation in ("send", "receive"):
            sock = InterruptedSocket()
            transport = NcpTransport(sock)
            with self.subTest(operation=operation), self.assertRaises(KeyboardInterrupt):
                if operation == "send":
                    transport.send_frame(b"x")
                else:
                    transport.receive_frame()
            self.assertTrue(sock.closed)

    def test_socket_timeout_closes_session(self):
        class TimeoutSocket(ShortSocket):
            def recv(self, count):
                raise TimeoutError("test timeout")
        sock = TimeoutSocket()
        with self.assertRaisesRegex(ProtocolError, "timeout"):
            NcpTransport(sock).receive_frame()
        self.assertTrue(sock.closed)

    def test_real_socketpair_fragmented_handshake_and_request(self):
        left, right = socket.socketpair()
        left.settimeout(2)
        right.settimeout(2)
        failures = []

        def server():
            peer = NcpTransport(right)
            try:
                self.assertEqual(peer.receive_frame(), b"NCP$INFO\0")
                for byte in frame(b"Series 5\0"):
                    right.sendall(bytes([byte]))
                self.assertEqual(peer.receive_frame(), b"SYS$RFSV\0")
                peer.send_frame(b"Ok\0")
                self.assertEqual(peer.receive_frame(), b"\x13\0\0\0")
                peer.send_frame(response(0, b"\0\0\1" + b"\0" * 23))
            except BaseException as exc:
                failures.append(exc)
            finally:
                peer.close()

        thread = threading.Thread(target=server)
        thread.start()
        transport = NcpTransport(left)
        try:
            client = RFSV32(transport)
            self.assertIn("EPOC32", client.connect())
            self.assertEqual(client.drives(), ["C"])
        finally:
            transport.close()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        if failures:
            raise failures[0]


class ProtocolTests(unittest.TestCase):
    def test_handshake_wrong_generation_and_service_nak(self):
        for replies in ([b"Series 3\0"], [b"Unknown!\0"], [b"Series 5\0", b"NAK\0"]):
            with self.subTest(replies=replies):
                client = RFSV32(ScriptTransport(replies))
                with self.assertRaises(PsionError):
                    client.connect()
                self.assertFalse(client.ready)

    def test_sequence_status_and_malformed_replies(self):
        for reply in (b"", response(1), response(0, code=1), response(0, code=-44),
                      b"\x12\0" + response(0)[2:]):
            client, transport = ready([reply])
            with self.subTest(reply=reply), self.assertRaises(ProtocolError):
                client.request(0x13)
            self.assertFalse(client.ready)
            self.assertTrue(transport.closed)
            self.assertEqual(len(transport.sent), 1)

    def test_interrupted_request_does_not_send_handle_close_over_partial_frame(self):
        class InterruptedTransport(ScriptTransport):
            def receive_frame(self):
                reply = super().receive_frame()
                if reply is None:
                    raise KeyboardInterrupt
                return reply
        transport = InterruptedTransport([response(0, b"\1\0\0\0"), None])
        client = RFSV32(transport)
        client.ready = True
        with self.assertRaises(KeyboardInterrupt):
            list(client.read_chunks("C:/f"))
        self.assertTrue(transport.closed)
        self.assertFalse(client.ready)
        self.assertEqual([x[:2] for x in transport.sent], [b"\x16\0", b"\x18\0"])

    def test_device_error_preserves_session_and_code(self):
        client, _ = ready([response(0, code=-26), response(1)])
        with self.assertRaises(DeviceError) as caught:
            client.request(0x19)
        self.assertEqual(caught.exception.code, -26)
        self.assertIn("disk full", str(caught.exception))
        self.assertEqual(client.request(0x1D), b"")

    def test_sequence_wraps(self):
        client, transport = ready([response(65535), response(0)])
        client.sequence = 65535
        client.request(0x13)
        client.request(0x13)
        self.assertEqual(transport.sent, [b"\x13\0\xff\xff", b"\x13\0\0\0"])

    def test_path_wire_is_counted_nonterminated_cp1252(self):
        self.assertEqual(path_field("c:/caf\u00e9"), b"\x07\0C:\\caf\xe9")
        for path in ("relative", "C:file", "C:\\..\\x", "C:\\x?y", "C:\\a\0b",
                     "C:\\a:b", "C:\\x\\.", "C:\\a.\\b", "C:\\\u2603",
                     "C:\\" + "x" * 253):
            with self.subTest(path=path), self.assertRaises(PsionError):
                remote_path(path)

    def test_entry_padding_and_metadata(self):
        data = entry(b"abcde", size=19, short=b"SHORT")
        parsed, used = parse_entry(data)
        self.assertEqual(used, 52)
        self.assertEqual(parsed.name, "abcde")
        self.assertEqual(parsed.size, 19)
        self.assertEqual(parsed.modified_epoc_us, (2 << 32) + 1)
        self.assertEqual(parsed.uids, (3, 4, 5))
        for bad in (data[:35], data[:-1], struct.pack("<I", 256) + data[4:]):
            with self.subTest(bad=bad), self.assertRaises(ProtocolError):
                parse_entry(bad)
        with self.assertRaisesRegex(ProtocolError, "CP1252"):
            parse_entry(entry(b"\x81"))

    def test_directory_pages_close_on_eof(self):
        client, transport = ready([
            response(0, struct.pack("<I", 7)),
            response(1, entry(b"a") + entry(b"b")),
            response(2, code=-25), response(3),
        ])
        self.assertEqual([item.name for item in client.listdir("C:/")], ["a", "b"])
        self.assertEqual(transport.sent[0], b"\x10\0\0\0\x16\0\0\x10\x03\0C:\\")
        self.assertEqual(transport.sent[-1], b"\x01\0\x03\0\x07\0\0\0")

    def test_directory_empty_page_is_error_but_handle_closed(self):
        client, transport = ready([response(0, b"\1\0\0\0"), response(1), response(2)])
        with self.assertRaisesRegex(ProtocolError, "without EOF"):
            client.listdir("C:/")
        self.assertEqual(transport.sent[-1][:2], b"\1\0")

    def test_read_short_blocks_not_treated_as_eof(self):
        client, transport = ready([
            response(0, b"\1\0\0\0"), response(1, b"\0\xff"),
            response(2, b"z"), response(3), response(4),
        ])
        self.assertEqual(b"".join(client.read_chunks("C:/f")), b"\0\xffz")
        self.assertEqual(transport.sent[1], bytes.fromhex("1800010001000000d0070000"))
        self.assertEqual(transport.sent[-1][:2], b"\1\0")

    def test_write_chunks_flush_and_close_acknowledged(self):
        client, transport = ready([response(0, b"\2\0\0\0")] +
                                  [response(i) for i in range(1, 5)])
        data = b"\0\xff" * 1001
        self.assertEqual(client.write_new("C:/f", iter([data])), len(data))
        self.assertEqual([struct.unpack_from("<H", x)[0] for x in transport.sent],
                         [0x29, 0x19, 0x19, 0x1D, 0x01])
        self.assertEqual(transport.sent[1][8:] + transport.sent[2][8:], data)
        self.assertEqual(transport.sent[0][4:], b"\0\2\0\0\x04\0C:\\f")

    def test_write_failure_is_not_counted_and_closes(self):
        client, transport = ready([response(0, b"\2\0\0\0"),
                                   response(1, code=-26), response(2)])
        with self.assertRaises(DeviceError):
            client.write_new("C:/f", iter([b"x"]))
        self.assertEqual(len(transport.sent), 3)
        self.assertEqual(transport.sent[-1][:2], b"\1\0")

    def test_close_failure_propagates(self):
        client, _ = ready([response(0, b"\2\0\0\0"), response(1), response(2, code=-23)])
        with self.assertRaisesRegex(DeviceError, "write failed"):
            client.write_new("C:/empty", iter([]))

    def test_unknown_exists_error_not_absence(self):
        client, _ = ready([response(0, code=-21)])
        with self.assertRaises(DeviceError):
            client.exists("C:/f")

    def test_drive_info_64bit(self):
        data = struct.pack("<5IQQI", 1, 2, 3, 4, 5, 2**35 + 7, 2**34 + 9, 3) + b"RAM"
        client, transport = ready([response(0, data)])
        info = client.drive_info("c:")
        self.assertEqual(info["size"], 2**35 + 7)
        self.assertEqual(info["free"], 2**34 + 9)
        self.assertEqual(info["label"], "RAM")
        self.assertEqual(transport.sent[0], bytes.fromhex("1400000002000000"))

    def test_mutation_wire_layout(self):
        client, transport = ready([response(i) for i in range(4)])
        client.mkdir("C:/d")
        client.rename("C:/a", "C:/b")
        client.delete("C:/a")
        client.rmdir("C:/d")
        self.assertEqual(transport.sent, [
            bytes.fromhex("200000000500") + b"C:\\d\\",
            bytes.fromhex("1f0001000400") + b"C:\\a" + b"\4\0C:\\b",
            bytes.fromhex("1b0002000400") + b"C:\\a",
            bytes.fromhex("210003000500") + b"C:\\d\\",
        ])


if __name__ == "__main__":
    unittest.main()
