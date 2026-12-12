import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from psionlink.errors import DeviceError, PsionError
from psionlink.rfsv32 import Entry
from psionlink.transfers import download, file_chunks, upload, upload_chunks


class MemoryDevice:
    """Filesystem double; wire fixtures are tested separately."""

    def __init__(self):
        self.files = {}
        self.directories = {"C:\\"}
        self.actions = []
        self.corrupt_read = False
        self.fail_write = False
        self.fail_rename = False
        self.fail_close = False

    def exists(self, path):
        return path in self.files or path in self.directories

    def stat(self, path):
        if path in self.directories:
            return Entry(path.rstrip("\\").split("\\")[-1], 0x10, 0, 0, (0, 0, 0))
        return Entry(path.split("\\")[-1], 0x20, len(self.files[path]), 0, (0, 0, 0))

    def read_chunks(self, path):
        data = self.files[path]
        for start in range(0, len(data), 13):
            part = data[start:start + 13]
            yield (bytes([part[0] ^ 1]) + part[1:]) if self.corrupt_read else part

    def write_new(self, path, chunks):
        if self.exists(path):
            raise DeviceError(-11, "create")
        self.actions.append(("create", path))
        self.files[path] = b""
        for part in chunks:
            self.files[path] += part
            if self.fail_write:
                raise DeviceError(-26, "write")
        if self.fail_close:
            raise DeviceError(-23, "close")
        return len(self.files[path])

    def rename(self, source, destination):
        if self.fail_rename:
            raise PsionError("rename disconnected; outcome unknown")
        if self.exists(destination):
            raise DeviceError(-11, "rename")
        self.actions.append(("rename", source, destination))
        self.files[destination] = self.files.pop(source)

    def mkdir(self, path):
        self.actions.append(("mkdir", path))
        if path in self.directories:
            raise DeviceError(-11, "mkdir")
        self.directories.add(path)


class TransferTests(unittest.TestCase):
    def test_upload_binary_stream_verified_then_renamed(self):
        device = MemoryDevice()
        payload = bytes(range(256)) * 17
        result = upload_chunks(device, iter([payload[:100], payload[100:]]), "C:/out")
        self.assertEqual(device.files, {"C:\\out": payload})
        self.assertEqual(result["bytes"], len(payload))
        self.assertEqual(result["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual([action[0] for action in device.actions], ["create", "rename"])

    def test_upload_empty_file(self):
        device = MemoryDevice()
        result = upload_chunks(device, iter([]), "C:/empty")
        self.assertEqual(result["bytes"], 0)
        self.assertEqual(device.files["C:\\empty"], b"")

    def test_upload_existing_never_mutates(self):
        device = MemoryDevice()
        device.files["C:\\out"] = b"precious"
        with self.assertRaisesRegex(PsionError, "exists"):
            upload_chunks(device, iter([b"new"]), "C:/out")
        self.assertFalse(device.actions)
        self.assertEqual(device.files["C:\\out"], b"precious")

    def test_corruption_write_close_or_rename_failure_not_success(self):
        for setting in ("corrupt_read", "fail_write", "fail_close", "fail_rename"):
            with self.subTest(setting=setting):
                device = MemoryDevice()
                setattr(device, setting, True)
                with self.assertRaisesRegex(PsionError, "NOT completed.*staging path"):
                    upload_chunks(device, iter([b"data"]), "C:/out")
                self.assertNotIn("C:\\out", device.files)

    def test_remote_collision_at_publish_is_not_overwritten(self):
        class RaceDevice(MemoryDevice):
            def rename(self, source, destination):
                self.files[destination] = b"raced"
                super().rename(source, destination)
        device = RaceDevice()
        with self.assertRaisesRegex(PsionError, "NOT completed"):
            upload_chunks(device, iter([b"new"]), "C:/out")
        self.assertEqual(device.files["C:\\out"], b"raced")

    def test_lost_rename_acknowledgement_is_not_success(self):
        class LostAckDevice(MemoryDevice):
            def rename(self, source, destination):
                super().rename(source, destination)
                raise PsionError("connection lost after rename")
        device = LostAckDevice()
        with self.assertRaisesRegex(PsionError, "NOT completed.*inspect the destination"):
            upload_chunks(device, iter([b"new"]), "C:/out")
        self.assertEqual(device.files["C:\\out"], b"new")

    def test_interrupt_identifies_staging_path_without_success(self):
        device = MemoryDevice()

        def interrupted():
            yield b"first"
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt) as caught:
            upload_chunks(device, interrupted(), "C:/out")
        self.assertIn("staging path may remain", " ".join(caught.exception.__notes__))
        self.assertNotIn("C:\\out", device.files)

    def test_local_binary_upload(self):
        device = MemoryDevice()
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "in"
            source.write_bytes(b"\0\xff\r\n" * 1000)
            result = upload(device, source, "C:/out")
            self.assertEqual(device.files["C:\\out"], source.read_bytes())
            self.assertEqual(result["bytes"], 4000)

    def test_changing_local_source_prevents_publish(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "in"
            source.write_bytes(b"x" * 4000)

            class ChangingDevice(MemoryDevice):
                def write_new(self, path, chunks):
                    def changing_chunks():
                        for index, part in enumerate(chunks):
                            if index == 0:
                                with source.open("ab") as writer:
                                    writer.write(b"changed")
                            yield part
                    return super().write_new(path, changing_chunks())

            device = ChangingDevice()
            with self.assertRaisesRegex(PsionError, "source changed"):
                upload(device, source, "C:/out")
            self.assertNotIn("C:\\out", device.files)

    def test_download_binary_and_zero_byte(self):
        for data in (b"", bytes(range(256)) * 20):
            with self.subTest(size=len(data)), tempfile.TemporaryDirectory() as directory:
                device = MemoryDevice()
                device.files["C:\\in"] = data
                destination = Path(directory) / "out"
                result = download(device, "C:/in", destination)
                self.assertEqual(destination.read_bytes(), data)
                self.assertEqual(result["bytes"], len(data))
                self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(list(Path(directory).iterdir()), [destination])

    def test_download_no_overwrite_and_explicit_atomic_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            device = MemoryDevice()
            device.files["C:\\in"] = b"new"
            destination = Path(directory) / "out"
            destination.write_bytes(b"old")
            with self.assertRaisesRegex(PsionError, "exists"):
                download(device, "C:/in", destination)
            self.assertEqual(destination.read_bytes(), b"old")
            download(device, "C:/in", destination, overwrite=True)
            self.assertEqual(destination.read_bytes(), b"new")

    def test_failed_or_truncated_download_keeps_existing_destination(self):
        class BrokenDevice(MemoryDevice):
            def read_chunks(self, path):
                yield b"x"
                if self.fail_write:
                    raise DeviceError(-36, "read")
        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect), tempfile.TemporaryDirectory() as directory:
                device = BrokenDevice()
                device.files["C:\\in"] = b"long"
                device.fail_write = disconnect
                destination = Path(directory) / "out"
                destination.write_bytes(b"old")
                with self.assertRaises(PsionError):
                    download(device, "C:/in", destination, overwrite=True)
                self.assertEqual(destination.read_bytes(), b"old")
                self.assertEqual(list(Path(directory).iterdir()), [destination])

    def test_local_publish_race_refuses_to_clobber(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "out"
            device = MemoryDevice()
            device.files["C:\\in"] = b"new"

            def raced_link(source, target):
                Path(target).write_bytes(b"raced")
                raise FileExistsError("race")

            with patch("psionlink.transfers.os.link", side_effect=raced_link):
                with self.assertRaises(FileExistsError):
                    download(device, "C:/in", destination)
            self.assertEqual(destination.read_bytes(), b"raced")
            self.assertEqual(list(Path(directory).iterdir()), [destination])

    def test_changed_remote_metadata_rejects_download(self):
        class ChangedDevice(MemoryDevice):
            def read_chunks(self, path):
                yield self.files[path]
                self.files[path] += b"!"
        with tempfile.TemporaryDirectory() as directory:
            device = ChangedDevice()
            device.files["C:\\in"] = b"x"
            with self.assertRaisesRegex(PsionError, "changed"):
                download(device, "C:/in", Path(directory) / "out")
            self.assertFalse(list(Path(directory).iterdir()))

    def test_bounded_file_chunks_reject_short_input(self):
        with self.assertRaisesRegex(PsionError, "declared payload"):
            list(file_chunks(io.BytesIO(b"x"), 2))
        self.assertEqual(list(file_chunks(io.BytesIO(b"abcdef"), 3)), [b"abc"])


if __name__ == "__main__":
    unittest.main()
