"""Drive the Tk window with scripted dialogs against the loopback ncpd peer.

Skipped when this Python has no Tkinter or no display is available.
"""

from pathlib import Path
import tempfile
import time
import unittest

from tests.test_end_to_end import NcpPeer
from tests.test_images import Image, needs_pillow, unused_port, without_imagetk

try:
    import tkinter as tk
    from psionlink.gui import FORMAT_LABELS, PsionLinkApp
except ImportError:
    tk = None


class ScriptedDialogs:
    """Answers prompts from a queue and records errors instead of showing them."""

    def __init__(self):
        self.answers = []
        self.errors = []
        self.infos = []
        self.confirmations = []

    def _next(self, kind):
        if not self.answers:
            raise AssertionError(f"unexpected {kind} dialog")
        expected, value = self.answers.pop(0)
        if expected != kind:
            raise AssertionError(f"expected a {expected} dialog, got {kind}")
        return value

    def open_files(self, title, filetypes):
        return self._next("open_files")

    def open_file(self, title, filetypes):
        return self._next("open_file")

    def save_file(self, title, initialfile, filetypes, defaultextension=""):
        return self._next("save_file")

    def folder(self, title):
        return self._next("folder")

    def text(self, title, prompt, initial=""):
        return self._next("text")

    def confirm(self, title, message):
        self.confirmations.append(message)
        return self._next("confirm")

    def yes_no_cancel(self, title, message):
        return self._next("yes_no_cancel")

    def error(self, title, message):
        self.errors.append(message)

    def info(self, title, message):
        self.infos.append(message)

    def text_view(self, title, text):
        self.infos.append(text)


def check_text_scrolling(test, root, text):
    """Send real key events to a viewer's Text and check scrolling and its limits."""
    root.update()
    test.assertIs(text.focus_lastfor(), text)  # keys work without clicking first
    test.assertEqual(str(text.cget("state")), "disabled")

    def key(name):
        text.event_generate(f"<{name}>")
        root.update()
        return text.yview()

    top, bottom = key("Up")
    test.assertEqual(top, 0.0)
    first, _ = key("Down")
    test.assertEqual(text.index("@0,0"), "2.0")
    test.assertGreater(first, 0.0)
    page, _ = key("Next")
    lines_per_page = int(float(text.index("@0,0"))) - 2
    test.assertGreater(lines_per_page, 3)
    key("Prior")
    test.assertEqual(text.index("@0,0"), "2.0")
    _, end = key("End")
    test.assertEqual(end, 1.0)
    test.assertEqual(key("Next")[1], 1.0)
    test.assertEqual(key("Down")[1], 1.0)
    test.assertEqual(key("Home")[0], 0.0)
    test.assertEqual(key("Prior")[0], 0.0)
    test.assertEqual(text.get("1.0", "1.end"), "line 1")


@unittest.skipIf(tk is None, "Tkinter not available in this Python")
class GuiTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        self.root.withdraw()
        self.dialogs = ScriptedDialogs()
        self.directory = tempfile.TemporaryDirectory()
        self.local = Path(self.directory.name)

    def tearDown(self):
        self.root.destroy()
        self.directory.cleanup()

    def app(self, port):
        app = PsionLinkApp(self.root, dialogs=self.dialogs)
        app.host_var.set("127.0.0.1")
        app.port_var.set(str(port))
        app.timeout_var.set("5")
        return app

    def settle(self, app, timeout=10):
        """Pump Tk until chained jobs (e.g. connect -> list) have all finished."""
        deadline = time.monotonic() + timeout
        quiet = 0
        while time.monotonic() < deadline:
            self.root.update()
            quiet = 0 if app.runner.busy else quiet + 1
            if quiet > 5:
                return
            time.sleep(0.01)
        self.fail("GUI job did not finish")

    def names(self, app):
        return [app.tree.item(iid, "text") for iid in app.tree.get_children()]

    def select(self, app, name):
        for iid in app.tree.get_children():
            if app.tree.item(iid, "text") == name:
                app.tree.selection_set(iid)
                self.root.update()
                return
        self.fail(f"{name} not listed")

    def test_connect_browse_upload_download_rename_delete(self):
        with NcpPeer() as peer:
            peer.files["C:\\readme.txt"] = b"hello"
            app = self.app(peer.port)
            self.assertEqual(str(app.file_buttons["upload"]["state"]), "disabled")
            app.connect()
            self.assertEqual(str(app.connect_button["state"]), "disabled")
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            self.assertIn("EPOC32", app.device_var.get())
            self.assertEqual(app.cwd, "C:\\")
            self.assertEqual(self.names(app), ["readme.txt"])
            self.assertIn("free of", app.drive_info_var.get())

            source = self.local / "data.bin"
            source.write_bytes(bytes(range(256)) * 30)
            self.dialogs.answers = [("open_files", [str(source)])]
            app.upload()
            self.settle(app)
            self.assertEqual(peer.files["C:\\data.bin"], source.read_bytes())
            self.assertEqual(self.names(app), ["data.bin", "readme.txt"])

            self.select(app, "readme.txt")
            target = self.local / "readme.txt"
            target.write_bytes(b"old")
            self.dialogs.answers = [("save_file", str(target)), ("confirm", True)]
            app.download()
            self.settle(app)
            self.assertEqual(target.read_bytes(), b"hello")

            self.select(app, "data.bin")
            self.dialogs.answers = [("text", "renamed.bin")]
            app.rename()
            self.settle(app)
            self.assertIn("C:\\renamed.bin", peer.files)

            self.select(app, "renamed.bin")
            self.dialogs.answers = [("confirm", True)]
            app.delete()
            self.settle(app)
            self.assertEqual(sorted(peer.files), ["C:\\readme.txt"])
            self.assertEqual(self.dialogs.errors, [])
            image_state = "disabled" if Image is None else "normal"
            self.assertEqual(str(app.file_buttons["push_mbm"]["state"]), image_state)
            self.assertEqual(str(app.open_mbm_button["state"]), image_state)
            self.assertEqual(str(app.connect_button["state"]), "normal")

    def test_errors_are_shown_and_window_stays_usable(self):
        app = self.app(unused_port())
        app.connect()
        self.settle(app)
        self.assertEqual(len(self.dialogs.errors), 1)
        self.assertIn("FAILED", app.status_var.get())
        self.assertIsNone(app.session)
        app.port_var.set("not a port")
        app.connect()
        self.assertEqual(len(self.dialogs.errors), 2)

        with NcpPeer() as peer:
            peer.files["C:\\taken"] = b"x"
            app.port_var.set(str(peer.port))
            app.connect()
            self.settle(app)
            source = self.local / "taken"
            source.write_bytes(b"new")
            self.dialogs.answers = [("open_files", [str(source)])]
            app.upload()
            self.settle(app)
            self.assertIn("destination exists", self.dialogs.errors[-1])
            self.assertEqual(peer.files["C:\\taken"], b"x")

    def test_sis_deployment_requires_confirmation_of_limits(self):
        from tests.test_sis_cli import legacy_sis
        with NcpPeer() as peer:
            app = self.app(peer.port)
            app.connect()
            self.settle(app)
            package = self.local / "demo.sis"
            package.write_bytes(legacy_sis())
            self.dialogs.answers = [("open_file", str(package)), ("confirm", False)]
            app.deploy_sis()
            self.settle(app)
            self.assertIn("does NOT run the Psion installer", self.dialogs.confirmations[-1])
            self.assertEqual(peer.files, {})
            self.dialogs.answers = [("open_file", str(package)), ("confirm", True)]
            app.deploy_sis()
            self.settle(app)
            self.assertEqual(peer.files, {"C:\\Apps\\Demo\\data.bin": b"\0\xff\r\n"})
            self.assertIn("NOT run", self.dialogs.infos[-1])

    @needs_pillow
    def test_mbm_upload_preview_and_save_images(self):
        with NcpPeer() as peer:
            app = self.app(peer.port)
            app.connect()
            self.settle(app)
            sources = []
            for name, size, colour in (("a.png", (24, 16), (255, 0, 0)),
                                       ("b.png", (10, 20), (0, 0, 255))):
                Image.new("RGB", size, colour).save(self.local / name)
                sources.append(str(self.local / name))
            app.format_var.set(next(k for k, v in FORMAT_LABELS.items() if v == "color24"))
            self.dialogs.answers = [("open_files", sources), ("text", "pics.mbm")]
            app.upload_images()
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            self.assertIn("C:\\pics.mbm", peer.files)
            self.assertIn("MBM", [app.tree.set(iid, "kind") for iid in app.tree.get_children()])

            app.preview = None
            self.select(app, "pics.mbm")
            app.preview_remote()
            self.settle(app)
            self.assertEqual(len(app.preview["pages"]), 2)
            self.assertIn("Bitmap 1 of 2: 24×16, 24 bpp colour", app.preview_info_var.get())
            app.turn(1)
            self.assertIn("Bitmap 2 of 2: 10×20", app.preview_info_var.get())

            self.dialogs.answers = [("save_file", str(self.local / "out.png")),
                                    ("yes_no_cancel", True)]
            app.save_preview_images()
            self.settle(app)
            for index, colour in ((0, (255, 0, 0)), (1, (0, 0, 255))):
                with Image.open(self.local / f"out-{index}.png") as saved:
                    self.assertEqual(saved.convert("RGB").getpixel((0, 0)), colour)

            self.dialogs.answers = [("open_file", str(self.local / "a.png"))]
            app.open_local()
            self.settle(app)
            self.assertIn("not a valid supported MBM", self.dialogs.errors[-1])

    @needs_pillow
    def test_local_images_to_mbm_and_back(self):
        app = self.app(unused_port())
        Image.new("RGB", (8, 8), (0, 0, 0)).save(self.local / "dot.png")
        app.format_var.set(next(k for k, v in FORMAT_LABELS.items() if v == "gray2"))
        self.dialogs.answers = [("open_files", [str(self.local / "dot.png")]),
                                ("save_file", str(self.local / "dot.mbm"))]
        app.encode_local()
        self.settle(app)
        self.assertEqual(self.dialogs.errors, [])
        self.assertIn("2 bpp grey", app.preview_info_var.get())
        app.preview = None
        self.dialogs.answers = [("open_file", str(self.local / "dot.mbm"))]
        app.open_local()
        self.settle(app)
        self.assertEqual(app.preview["pages"][0][0].size, (8, 8))

    @needs_pillow
    def test_preview_without_tk_support_still_converts_and_saves(self):
        with without_imagetk():
            app = self.app(unused_port())
            self.assertIsNone(app.image_reason)
            self.assertIn("PIL.ImageTk", app.preview_reason)
            app.root.event_generate("<F1>")
            app.show_help()
            self.assertIn("Pillow Tk support", self.dialogs.infos[-1])
            self.assertIn("README → Installation", self.dialogs.infos[-1])
            Image.new("RGB", (8, 8), (0, 0, 0)).save(self.local / "dot.png")
            self.dialogs.answers = [("open_files", [str(self.local / "dot.png")]),
                                    ("save_file", str(self.local / "dot.mbm"))]
            app.encode_local()
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            self.assertIn("Bitmap 1 of 1: 8×8", app.preview_info_var.get())
            hints = [app.canvas.itemcget(item, "text") for item in app.canvas.find_all()]
            self.assertTrue(any("PIL.ImageTk" in text for text in hints))
            self.dialogs.answers = [("save_file", str(self.local / "back.png"))]
            app.save_preview_images()
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            self.assertTrue((self.local / "back.png").exists())

    def test_help_viewer_scrolls_with_keys(self):
        from psionlink.gui import Dialogs
        self.root.deiconify()  # as in real use; a withdrawn parent never maps the viewer
        content = "\n".join(f"line {n}" for n in range(1, 301))
        view = Dialogs(self.root).text_view("Help", content)
        check_text_scrolling(self, self.root, view.text)
        view.top.event_generate("<Escape>")
        self.root.update()
        self.assertFalse(view.top.winfo_exists())


if __name__ == "__main__":
    unittest.main()
