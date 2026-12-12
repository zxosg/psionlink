"""MBM conversion: local encode/decode, multi-bitmap handling and CLI transfers."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest import mock

from psionlink import images
from psionlink.cli import main
from tests.test_end_to_end import NcpPeer

try:
    from PIL import Image
except ImportError:
    Image = None

needs_pillow = unittest.skipIf(Image is None, "Pillow (psionlink[image]) not installed")


def without_imagetk():
    """Simulate a Pillow build without Tk support (e.g. Debian without python3-pil.imagetk)."""
    import PIL
    patches = mock.patch.dict(sys.modules, {"PIL.ImageTk": None})
    if hasattr(PIL, "ImageTk"):
        attribute = mock.patch.object(PIL, "ImageTk", create=True)
        stack = __import__("contextlib").ExitStack()
        stack.enter_context(patches)
        stack.enter_context(attribute)
        delattr(PIL, "ImageTk")
        return stack
    return patches


def run(*args, expected=0):
    output, error = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(error):
        code = main([str(arg) for arg in args])
    if code != expected:
        raise AssertionError(f"exit {code} != {expected}: {error.getvalue()}")
    if expected:
        assert output.getvalue() == ""
        return error.getvalue()
    return json.loads(output.getvalue())


def unused_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def pattern(width, height, seed):
    image = Image.new("RGB", (width, height))
    image.putdata([((x * 37 + seed) % 256, (y * 53 + seed) % 256, (x * y + seed) % 256)
                   for y in range(height) for x in range(width)])
    return image


@needs_pillow
class LocalConversionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)

    def tearDown(self):
        self.directory.cleanup()

    def save(self, name, image):
        path = self.root / name
        image.save(path)
        return path

    def test_every_mode_encodes_and_decodes_with_source_dimensions(self):
        source = self.save("in.png", pattern(7, 5, 1))
        for mode in images.MODES:
            with self.subTest(mode=mode):
                data, conversion = images.encode([source], mode)
                (image, section), = images.decode(data)
                self.assertEqual(image.size, (7, 5))
                self.assertEqual(conversion["sections"], [section])

    def test_lossless_modes_round_trip_pixels(self):
        color = pattern(9, 4, 3)
        data, _ = images.encode([self.save("c.png", color)], "color24")
        self.assertEqual(images.decode(data)[0][0].tobytes(), color.tobytes())
        mono = Image.new("RGB", (11, 3), "white")
        mono.putpixel((0, 0), (0, 0, 0))
        mono.putpixel((10, 2), (0, 0, 0))
        data, _ = images.encode([self.save("m.png", mono)], "gray1", dither_level=0)
        self.assertEqual(images.decode(data)[0][0].tobytes(), mono.tobytes())

    def test_cli_multi_bitmap_encode_info_and_one_png_per_section(self):
        first, second = pattern(6, 4, 0), pattern(3, 8, 99)
        mbm = self.root / "pair.mbm"
        result = run("mbm-encode", self.save("a.png", first), self.save("b.bmp", second),
                     "-o", mbm, "--mode", "color24")
        self.assertEqual(result["conversion"]["bitmaps"], 2)
        self.assertEqual(result["bytes"], mbm.stat().st_size)
        sections = run("mbm-info", mbm)["sections"]
        self.assertEqual([(s["index"], s["width"], s["height"]) for s in sections],
                         [(0, 6, 4), (1, 3, 8)])
        outputs = run("mbm-decode", mbm, self.root / "out.png")["outputs"]
        self.assertEqual([o["path"] for o in outputs],
                         [str(self.root / "out-0.png"), str(self.root / "out-1.png")])
        self.assertIn("pixels identical", outputs[0]["verification"])
        for path, expected in zip(("out-0.png", "out-1.png"), (first, second)):
            with Image.open(self.root / path) as written:
                self.assertEqual(written.convert("RGB").tobytes(), expected.tobytes())
        run("mbm-decode", mbm, self.root / "one.png", "--bitmap", 1)
        with Image.open(self.root / "one.png") as written:
            self.assertEqual(written.size, (3, 8))
        self.assertIn("out of range", run("mbm-decode", mbm, self.root / "x.png",
                                          "--bitmap", 2, expected=1))
        self.assertFalse((self.root / "x.png").exists())

    def test_existing_output_refused_before_writing_any_section(self):
        mbm = self.root / "pair.mbm"
        source = self.save("a.png", pattern(2, 2, 0))
        run("mbm-encode", source, source, "-o", mbm, "--mode", "gray4")
        (self.root / "out-1.png").write_bytes(b"keep")
        self.assertIn("exists", run("mbm-decode", mbm, self.root / "out.png", expected=1))
        self.assertFalse((self.root / "out-0.png").exists())
        self.assertEqual((self.root / "out-1.png").read_bytes(), b"keep")
        self.assertIn("exists", run("mbm-encode", source, "-o", mbm, "--mode", "gray1",
                                    expected=1))
        run("mbm-decode", mbm, self.root / "out.png", "--overwrite")
        self.assertNotEqual((self.root / "out-1.png").read_bytes(), b"keep")

    def test_truncated_or_corrupt_mbm_writes_nothing(self):
        data, _ = images.encode([self.save("a.png", pattern(8, 8, 5))], "color16")
        for name, bad in (("short", data[:60]), ("table", data[:-4]),
                          ("header", b"\0" * 4 + data[4:])):
            with self.subTest(name):
                path = self.root / f"{name}.mbm"
                path.write_bytes(bad)
                self.assertIn("not a valid supported MBM",
                              run("mbm-decode", path, self.root / f"{name}.png", expected=1))
                self.assertEqual(sorted(p.name for p in self.root.glob(f"{name}*")),
                                 [f"{name}.mbm"])
        self.assertEqual(list(self.root.glob(".psionlink-*")), [])

    def test_unusable_inputs_and_formats_rejected(self):
        frames = [Image.new("RGB", (2, 2), c) for c in ("red", "blue")]
        animated = self.root / "anim.gif"
        frames[0].save(animated, save_all=True, append_images=frames[1:])
        self.assertIn("multi-frame", run("mbm-encode", animated, "-o", self.root / "a.mbm",
                                         "--mode", "color8", expected=1))
        (self.root / "junk.png").write_bytes(b"not an image")
        self.assertIn("cannot encode", run("mbm-encode", self.root / "junk.png", "-o",
                                           self.root / "j.mbm", "--mode", "gray2", expected=1))
        mbm = self.root / "ok.mbm"
        run("mbm-encode", self.save("ok.png", pattern(2, 2, 0)), "-o", mbm, "--mode", "gray8")
        self.assertIn("--format", run("mbm-decode", mbm, self.root / "noext", expected=1))
        result = run("mbm-decode", mbm, self.root / "lossy.jpg")
        self.assertIn("lossy", result["outputs"][0]["verification"])
        self.assertEqual(sorted(p.name for p in self.root.glob("*.mbm")), ["ok.mbm"])


@needs_pillow
class DeviceConversionTests(unittest.TestCase):
    def test_upload_encoded_images_and_download_as_pngs(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = pattern(5, 3, 7), pattern(4, 6, 8)
            first.save(root / "a.png")
            second.save(root / "b.png")
            base = ["--host", "127.0.0.1", "--port", peer.port]
            uploaded = run(*base, "mbm-upload", root / "a.png", root / "b.png",
                           "C:/pics.mbm", "--mode", "color24")
            self.assertEqual(uploaded["status"], "transferred")
            self.assertEqual(uploaded["conversion"]["bitmaps"], 2)
            remote = peer.files["C:\\pics.mbm"]
            self.assertEqual(uploaded["bytes"], len(remote))
            self.assertEqual([page.tobytes() for page, _ in images.decode(remote)],
                             [first.tobytes(), second.tobytes()])
            self.assertIn("remote overwrite", run(*base, "mbm-upload", root / "a.png",
                                                  "C:/pics.mbm", "--mode", "gray1",
                                                  expected=1))
            downloaded = run(*base, "mbm-download", "C:/pics.mbm", root / "back.png")
            self.assertEqual(downloaded["status"], "transferred-and-converted")
            self.assertEqual(downloaded["mbm_sha256"], uploaded["sha256"])
            for index, expected in enumerate((first, second)):
                with Image.open(root / f"back-{index}.png") as written:
                    self.assertEqual(written.convert("RGB").tobytes(), expected.tobytes())

    def test_download_of_non_mbm_or_corrupted_header_writes_nothing(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = ["--host", "127.0.0.1", "--port", peer.port]
            peer.files["C:\\text.mbm"] = b"definitely not an MBM file"
            self.assertIn("not a valid", run(*base, "mbm-download", "C:/text.mbm",
                                             root / "t.png", expected=1))
            data, _ = images.encode([self.save_pattern(root)], "color12")
            peer.files["C:\\good.mbm"] = data
            peer.corrupt_read = True
            run(*base, "mbm-download", "C:/good.mbm", root / "g.png", expected=1)
            self.assertEqual(sorted(p.name for p in root.iterdir()), ["p.png"])

    @staticmethod
    def save_pattern(root):
        pattern(3, 3, 1).save(root / "p.png")
        return root / "p.png"

    def test_conversion_failure_never_contacts_device(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.png"
            port = ["--port", unused_port()]
            self.assertIn("cannot encode", run(*port, "mbm-upload", missing, "C:/x.mbm",
                                               "--mode", "gray1", expected=1))
            self.assertIn("--format", run(*port, "mbm-download", "C:/x.mbm",
                                          Path(directory) / "out", expected=1))


class WithoutPillowTests(unittest.TestCase):
    def test_conversion_reports_extra_and_raw_transfers_still_work(self):
        with mock.patch.dict(sys.modules, {"PIL": None}), NcpPeer() as peer, \
                tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "raw.mbm"
            source.write_bytes(b"raw bytes, unconverted")
            base = ["--host", "127.0.0.1", "--port", peer.port]
            for args in (("mbm-upload", source, "C:/a.mbm", "--mode", "gray1"),
                         ("mbm-download", "C:/a.mbm", Path(directory) / "a.png"),
                         ("mbm-info", source)):
                self.assertIn("psionlink[image]", run(*base, *args, expected=1))
            self.assertEqual(peer.files, {})
            run(*base, "upload", source, "C:/raw.mbm")
            self.assertEqual(peer.files["C:\\raw.mbm"], source.read_bytes())
            run(*base, "download", "C:/raw.mbm", Path(directory) / "copy.mbm")
            self.assertEqual((Path(directory) / "copy.mbm").read_bytes(), source.read_bytes())


if __name__ == "__main__":
    unittest.main()
