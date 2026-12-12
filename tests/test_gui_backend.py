"""GUI-facing operations and the background job runner, without a display."""

from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

from psionlink.errors import PsionError
from psionlink.gui_backend import (
    DeviceSession, Endpoint, JobRunner, Progress, epoc_time, human_size, join_remote,
    parent_remote, sis_plan,
)
from tests.test_end_to_end import NcpPeer
from tests.test_images import Image, needs_pillow, without_imagetk
from tests.test_sis_cli import legacy_sis


def session(peer):
    return DeviceSession(Endpoint("127.0.0.1", peer.port, 5.0))


def png(path, size, colour):
    Image.new("RGB", size, colour).save(path)
    return path


class HelperTests(unittest.TestCase):
    def test_paths_times_and_sizes(self):
        self.assertEqual(join_remote("c:/Docs", "a.mbm"), "C:\\Docs\\a.mbm")
        self.assertEqual(parent_remote("C:\\Docs\\Sub\\"), "C:\\Docs\\")
        self.assertEqual(parent_remote("C:\\"), "C:\\")
        with self.assertRaises(PsionError):
            join_remote("C:\\", "..")
        self.assertEqual(epoc_time(62168256000000000), "1970-01-01 00:00")
        self.assertEqual(epoc_time(63963864000000000), "2026-11-25 12:00")
        self.assertEqual(human_size(1536), "1.5 KiB")
        with self.assertRaises(PsionError):
            Endpoint("localhost", 0)


class JobRunnerTests(unittest.TestCase):
    def test_result_and_progress_are_dispatched_in_poll_order(self):
        runner = JobRunner()
        seen = []

        def work(job):
            job.progress.phase("Writing", 10)
            job.progress.advance(4)
            return "ok"

        runner.submit("job", work, seen.append, seen.append,
                      lambda *update: seen.append(update))
        self.assertTrue(runner.busy)
        with self.assertRaises(PsionError):
            runner.submit("second", lambda job: None)
        runner.wait()
        self.assertFalse(runner.busy)
        self.assertEqual(seen, [("Writing", 0, 10), ("Writing", 4, 10), "ok"])

    def test_errors_and_unexpected_exceptions_are_reported_not_lost(self):
        runner = JobRunner()
        errors = []
        runner.submit("bad", lambda job: (_ for _ in ()).throw(PsionError("device said no")),
                      on_error=errors.append)
        runner.wait()
        with unittest.mock.patch("traceback.print_exc"):
            runner.submit("bug", lambda job: 1 / 0, on_error=errors.append)
            runner.wait()
        self.assertEqual(str(errors[0]), "device said no")
        self.assertIn("internal error: ZeroDivisionError", str(errors[1]))

    def test_cancel_sets_the_job_event(self):
        runner = JobRunner()
        started = threading.Event()

        def work(job):
            started.set()
            while True:
                job.progress.check()
                time.sleep(0.01)

        errors = []
        runner.submit("loop", work, on_error=errors.append)
        started.wait(2)
        runner.cancel()
        runner.wait()
        self.assertEqual(str(errors[0]), "cancelled by user")


class DeviceSessionTests(unittest.TestCase):
    def test_browse_upload_download_rename_delete_with_progress(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            peer.directories.add("C:\\Docs\\")
            device = session(peer)
            self.assertEqual(device.device()["drives"], ["C"])
            payload = bytes(range(256)) * 20
            source = Path(directory) / "data.bin"
            source.write_bytes(payload)
            updates = []
            progress = Progress(lambda *update: updates.append(update))
            result = device.upload_files([source], "C:\\Docs", progress)
            self.assertEqual(result[0]["destination"], "C:\\Docs\\data.bin")
            self.assertEqual(peer.files["C:\\Docs\\data.bin"], payload)
            self.assertIn(("Writing data.bin", len(payload), len(payload)), updates)
            self.assertEqual(updates[-1], ("Verifying data.bin", len(payload), len(payload)))

            listing = device.browse("C:\\Docs")
            self.assertEqual([e.name for e in listing["entries"]], ["data.bin"])
            self.assertEqual(listing["drive"]["free"], 90000)

            copy = Path(directory) / "copy.bin"
            device.download_files(["C:\\Docs\\data.bin"], copy)
            self.assertEqual(copy.read_bytes(), payload)
            with self.assertRaisesRegex(PsionError, "local destination exists"):
                device.download_files(["C:\\Docs\\data.bin"], copy)
            with self.assertRaisesRegex(PsionError, "destination exists"):
                device.upload_files([source], "C:\\Docs")

            peer.files["C:\\Docs\\other"] = b"x"
            with self.assertRaisesRegex(PsionError, "destination exists"):
                device.rename("C:\\Docs\\data.bin", "C:\\Docs\\other")
            device.rename("C:\\Docs\\data.bin", "C:\\Docs\\moved.bin")
            folder = Path(directory) / "many"
            folder.mkdir()
            device.download_files(["C:\\Docs\\moved.bin", "C:\\Docs\\other"], folder)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["moved.bin", "other"])
            self.assertEqual(device.delete(["C:\\Docs\\moved.bin", "C:\\Docs\\other"]),
                             ["C:\\Docs\\moved.bin", "C:\\Docs\\other"])
            device.rmdir("C:\\Docs\\")
            self.assertEqual(peer.files, {})
            self.assertEqual(peer.directories, {"C:\\"})

    def test_cancelled_upload_reports_failure_and_staging(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "big"
            source.write_bytes(b"\xaa" * 9000)
            cancel = threading.Event()

            def report(label, done, total):
                if done >= 2000:
                    cancel.set()

            with self.assertRaises(PsionError) as caught:
                session(peer).upload_files([source], "C:\\", Progress(report, cancel))
            message = str(caught.exception)
            self.assertIn("upload NOT completed: cancelled by user", message)
            self.assertIn("staging path may remain", message)
            self.assertNotIn("C:\\big", peer.files)
            self.assertLess(len(next(iter(peer.files.values()))), 9000)

    def test_cancelled_download_leaves_no_local_file(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            peer.files["C:\\big"] = b"\x55" * 9000
            cancel = threading.Event()
            progress = Progress(lambda label, done, total: done and cancel.set(), cancel)
            with self.assertRaisesRegex(PsionError, "cancelled by user"):
                session(peer).download_files(["C:\\big"], Path(directory) / "out", False,
                                             progress)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_sis_plan_and_file_only_deployment(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            package = Path(directory) / "demo.sis"
            package.write_bytes(legacy_sis())
            plan = sis_plan(package)
            self.assertEqual(plan["mode"], "unmanaged file-only deployment")
            result = session(peer).deploy_sis(package)
            self.assertEqual(result["native_installation"], "NOT performed")
            self.assertEqual(peer.files, {"C:\\Apps\\Demo\\data.bin": b"\0\xff\r\n"})

    @needs_pillow
    def test_mbm_upload_then_fetch_round_trip_with_several_bitmaps(self):
        with NcpPeer() as peer, tempfile.TemporaryDirectory() as directory:
            sources = [png(Path(directory) / "a.png", (24, 16), (255, 0, 0)),
                       png(Path(directory) / "b.png", (10, 20), (0, 0, 255))]
            device = session(peer)
            uploaded = device.upload_mbm(sources, "C:\\pics.mbm", "color24")
            self.assertEqual(peer.files["C:\\pics.mbm"], uploaded["data"])
            fetched = device.fetch_mbm("C:\\pics.mbm")
            self.assertEqual(fetched["data"], uploaded["data"])
            self.assertEqual([image.size for image, _ in fetched["pages"]], [(24, 16), (10, 20)])
            self.assertEqual(fetched["pages"][1][0].convert("RGB").getpixel((0, 0)), (0, 0, 255))

    @needs_pillow
    def test_invalid_mbm_upload_fails_before_connecting(self):
        def refuse(*args):
            raise AssertionError("must not connect")

        device = DeviceSession(Endpoint(), connect=refuse)
        with tempfile.TemporaryDirectory() as directory:
            source = png(Path(directory) / "a.png", (4, 4), (0, 0, 0))
            with self.assertRaisesRegex(PsionError, "unsupported MBM mode"):
                device.upload_mbm([source], "C:\\x.mbm", "color99")


class ImageSupportTests(unittest.TestCase):
    """Runtime messages name what is missing and where to read how to install it."""

    @needs_pillow
    def test_pillow_without_tk_support_keeps_conversion(self):
        from psionlink.gui_backend import image_support, preview_support
        with without_imagetk():
            self.assertIsNone(image_support())
            reason = preview_support()
        for text in (sys.executable, "PIL.ImageTk", "Conversion and saving still work",
                     "README → Installation", "F1 help"):
            self.assertIn(text, reason)
        for platform_specific in ("apt", "brew", "pip install", "dnf"):
            self.assertNotIn(platform_specific, reason)

    def test_missing_pillow_message(self):
        from psionlink.gui_backend import image_support, preview_support
        with unittest.mock.patch.dict(sys.modules, {"PIL": None, "PIL.Image": None}):
            reason = image_support()
            self.assertEqual(preview_support(), reason)
        self.assertIn(f"Pillow is not installed for {sys.executable}", reason)
        self.assertIn("README → Installation", reason)

    def test_dependency_summary_and_missing_tkinter(self):
        from psionlink import deps
        with unittest.mock.patch.dict(sys.modules, {"serial": None}):
            text = deps.dependency_text(which=lambda name: None)
        self.assertIn(sys.executable, text)
        self.assertIn("[--] pyserial", text)
        self.assertIn("[--] ncpd (PLPtools): not on PATH", text)
        self.assertIn("README → Installation", text)
        self.assertIn("Tkinter (Tk) is not available for", deps.missing_tkinter("psionlink-gui"))
        for message in (deps.missing_tkinter("psionlink-gui"), deps.missing_ncpd(),
                        deps.missing_pillow(), deps.missing_imagetk()):
            self.assertIn(deps.interpreter(), message)
            self.assertIn(deps.SEE_HELP, message)
            self.assertNotIn("apt ", message)


if __name__ == "__main__":
    unittest.main()
