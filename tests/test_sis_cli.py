import binascii
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from psionlink.cli import main
from psionlink.errors import DeviceError, PsionError
from psionlink.sis import SisPackage
from tests.test_transfers import MemoryDevice


def legacy_sis(files=None):
    """Synthetic v100 SIS: one language, ordinary files, no dependencies."""
    if files is None:
        files = [("!:\\Apps\\Demo\\data.bin", b"\0\xff\r\n")]
    data = bytearray(68)
    struct.pack_into("<3I", data, 0, 0x12345678, 0x1000006D, 0x10000419)
    checksum = (binascii.crc_hqx(data[:12:2], 0) |
                binascii.crc_hqx(data[1:12:2], 0) << 16)
    struct.pack_into("<I", data, 12, checksum)
    struct.pack_into("<3H", data, 18, 1, len(files), 0)
    struct.pack_into("<I", data, 32, 100)
    language = len(data)
    data.extend(b"\1\0")
    component = len(data)
    data.extend(b"\0" * 8)
    name = len(data)
    data.extend(b"Demo")
    struct.pack_into("<2I", data, component, 4, name)
    records = len(data)
    data.extend(b"\0" * (36 * len(files)))
    for index, (destination, payload) in enumerate(files):
        source = b"data.bin"
        source_ptr = len(data)
        data.extend(source)
        dest_ptr = len(data)
        dest = destination.encode("cp1252")
        data.extend(dest)
        payload_ptr = len(data)
        data.extend(payload)
        struct.pack_into("<9I", data, records + index * 36, 0, 0, 0,
                         len(source), source_ptr, len(dest), dest_ptr,
                         len(payload), payload_ptr)
    struct.pack_into("<5I", data, 48, language, records, 0, 0, component)
    return data


class SisTests(unittest.TestCase):
    def test_validate_plan_and_deploy_verified_files(self):
        stream = io.BytesIO(legacy_sis())
        package = SisPackage.read(stream, "D")
        self.assertEqual(package.name, "Demo")
        self.assertEqual(package.uid, 0x12345678)
        self.assertEqual(package.files[0].destination, "D:\\Apps\\Demo\\data.bin")
        self.assertEqual(package.plan()["mode"], "unmanaged file-only deployment")
        device = MemoryDevice()
        result = package.install_files(device, stream)
        self.assertEqual(device.files["D:\\Apps\\Demo\\data.bin"], b"\0\xff\r\n")
        self.assertEqual(result["status"], "files-deployed")
        self.assertEqual(result["native_installation"], "NOT performed")
        self.assertEqual(result["registration"], "NOT performed")

    def test_reject_unsupported_headers_before_device_access(self):
        changes = [
            (18, "H", 2),  # multiple languages
            (22, "H", 1),  # dependencies
            (24, "H", 1),  # installed language
            (26, "H", 1),  # installed files
            (28, "I", 67),  # installed drive
            (32, "I", 200),  # newer installer/compression variants
            (36, "H", 1),  # Unicode
            (36, "H", 8),  # new options
            (38, "H", 1),  # non-application package
            (60, "I", 1),  # capabilities
        ]
        for offset, fmt, value in changes:
            data = legacy_sis()
            struct.pack_into("<" + fmt, data, offset, value)
            with self.subTest(offset=offset, value=value), self.assertRaises(PsionError):
                SisPackage.read(io.BytesIO(data))

    def test_uid_checksum_and_new_format_rejected(self):
        data = legacy_sis()
        data[0] ^= 1
        with self.assertRaisesRegex(PsionError, "checksum"):
            SisPackage.read(io.BytesIO(data))
        struct.pack_into("<I", data, 4, 0x10201A7A)
        with self.assertRaisesRegex(PsionError, "pre-Unicode"):
            SisPackage.read(io.BytesIO(data))

    def test_reject_run_text_nested_conditional_and_variant_records(self):
        for field in (0, 4, 8):
            for value in (1, 2, 3, 4):
                data = legacy_sis()
                record, = struct.unpack_from("<I", data, 52)
                struct.pack_into("<I", data, record + field, value)
                with self.subTest(field=field, value=value), self.assertRaises(PsionError):
                    SisPackage.read(io.BytesIO(data))

    def test_malformed_pointers_truncation_and_overlap(self):
        data = legacy_sis()
        record, = struct.unpack_from("<I", data, 52)
        for offset, value in ((48, 0xFFFFFFFF), (52, 0), (64, 0),
                              (record + 32, len(data)), (record + 32, 68),
                              (record + 20, 0xFFFFFFFF)):
            altered = bytearray(data)
            struct.pack_into("<I", altered, offset, value)
            with self.subTest(offset=offset, value=value), self.assertRaises(PsionError):
                SisPackage.read(io.BytesIO(altered))
        with self.assertRaises(PsionError):
            SisPackage.read(io.BytesIO(data[:-1]))

    def test_unsafe_duplicate_and_conflicting_destinations(self):
        for files in (
            [("!:\\..\\bad", b"x")],
            [("!:\\a?", b"x")],
            [("relative", b"x")],
            [("!:\\a", b"x"), ("!:\\A", b"y")],
            [("!:\\a", b"x"), ("!:\\a\\b", b"y")],
        ):
            with self.subTest(files=files), self.assertRaises(PsionError):
                SisPackage.read(io.BytesIO(legacy_sis(files)))

    def test_all_targets_preflighted_no_partial_overwrite(self):
        stream = io.BytesIO(legacy_sis([("!:\\a", b"x"), ("!:\\b", b"y")]))
        package = SisPackage.read(stream)
        device = MemoryDevice()
        device.files["C:\\b"] = b"precious"
        with self.assertRaisesRegex(PsionError, "target exists"):
            package.install_files(device, stream)
        self.assertFalse(device.actions)
        self.assertEqual(device.files, {"C:\\b": b"precious"})

    def test_root_target_does_not_attempt_to_create_drive_root(self):
        stream = io.BytesIO(legacy_sis([("!:\\a", b"x")]))
        device = MemoryDevice()
        SisPackage.read(stream).install_files(device, stream)
        self.assertEqual(device.files["C:\\a"], b"x")
        self.assertNotIn("mkdir", [action[0] for action in device.actions])

    def test_partial_deployment_is_explicit(self):
        stream = io.BytesIO(legacy_sis([("!:\\d\\a", b"x"), ("!:\\d\\b", b"y")]))
        package = SisPackage.read(stream)
        device = MemoryDevice()
        # Fail after the first verified publish, not at preflight.
        original = device.rename

        def rename_then_fail(source, destination):
            original(source, destination)
            device.fail_close = True

        device.rename = rename_then_fail
        with self.assertRaisesRegex(PsionError, "NOT complete.*verified files already deployed"):
            package.install_files(device, stream)
        self.assertEqual(device.files["C:\\d\\a"], b"x")
        self.assertNotIn("C:\\d\\b", device.files)

    def test_mkdir_permission_failure_propagates(self):
        class Denied(MemoryDevice):
            def mkdir(self, path):
                raise DeviceError(-21, "mkdir")
        stream = io.BytesIO(legacy_sis())
        with self.assertRaisesRegex(PsionError, "NOT complete.*access denied"):
            SisPackage.read(stream).install_files(Denied(), stream)


class CliTests(unittest.TestCase):
    def test_dry_run_never_connects(self):
        with tempfile.TemporaryDirectory() as directory:
            sis = Path(directory) / "demo.sis"
            sis.write_bytes(legacy_sis())
            output = io.StringIO()
            with patch("psionlink.cli.NcpTransport.connect") as connect, redirect_stdout(output):
                self.assertEqual(main(["install", str(sis), "--dry-run"]), 0)
            connect.assert_not_called()
            plan = json.loads(output.getvalue())
            self.assertEqual(plan["files"][0]["bytes"], 4)
            self.assertIn("CRC16", " ".join(plan["limitations"]))

    def test_install_requires_explicit_mode(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            main(["install", "demo.sis"])
        self.assertEqual(caught.exception.code, 2)

    def test_connection_errors_nonzero_no_success_output(self):
        output, error = io.StringIO(), io.StringIO()
        with patch("psionlink.cli.NcpTransport.connect", side_effect=PsionError("no device")):
            with redirect_stdout(output), redirect_stderr(error):
                self.assertEqual(main(["drives"]), 1)
        self.assertFalse(output.getvalue())
        self.assertIn("no device", error.getvalue())

    def test_invalid_network_arguments_do_not_connect(self):
        for args in (["--port", "0"], ["--timeout", "0"], ["--timeout", "nan"]):
            with patch("psionlink.cli.NcpTransport.connect") as connect:
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(main(args + ["device"]), 1)
            connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
