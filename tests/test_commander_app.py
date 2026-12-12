"""Drive the commander window with keys and scripted dialogs against the ncpd peer.

Skipped when this Python has no Tkinter or no display is available.
"""

from pathlib import Path
import gc
import tempfile
import time
import unittest

from tests.test_end_to_end import NcpPeer
from tests.test_gui_app import ScriptedDialogs, check_text_scrolling
from tests.test_images import Image, needs_pillow, without_imagetk
from psionlink.gui_backend import Endpoint

try:
    import tkinter as tk
    from psionlink.commander import CommanderApp
except ImportError:
    tk = None


class CommanderDialogs(ScriptedDialogs):
    def convert_options(self, title, message, name, choose_mode):
        self.confirmations.append(message)
        return self._next("convert")


@unittest.skipIf(tk is None, "Tkinter not available in this Python")
class CommanderTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        self.dialogs = CommanderDialogs()
        self.directory = tempfile.TemporaryDirectory()
        self.local = Path(self.directory.name).resolve()

    def tearDown(self):
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        self.root = None
        gc.collect()  # free Tk variables here, not later on a worker thread
        self.directory.cleanup()

    def start(self, port):
        app = CommanderApp(self.root, Endpoint("127.0.0.1", port, 5), dialogs=self.dialogs,
                           local_path=self.local)
        self.settle(app)
        return app

    def settle(self, app, timeout=10):
        deadline = time.monotonic() + timeout
        quiet = 0
        while time.monotonic() < deadline:
            self.root.update()
            quiet = 0 if app.runner.busy else quiet + 1
            if quiet > 5:
                return
            time.sleep(0.01)
        self.fail("commander job did not finish")

    def names(self, app, index):
        return [item.name for item in app.panels[index].items]

    def cursor_to(self, app, name):
        panel = app.panels[app.active]
        app.set_cursor(app.active, self.names(app, app.active).index(name))
        self.assertEqual(panel.current.name, name)

    def test_keyboard_workflow(self):
        (self.local / "a.bin").write_bytes(bytes(range(256)) * 20)
        (self.local / "b.txt").write_bytes(b"text\n")
        (self.local / "Folder").mkdir()
        with NcpPeer() as peer:
            peer.files["C:\\readme.txt"] = b"hello psion"
            app = self.start(peer.port)
            self.assertEqual(self.dialogs.errors, [])
            self.assertIn("EPOC32", app.connection_var.get())
            self.assertEqual(self.names(app, 1), ["readme.txt"])
            self.assertEqual(self.names(app, 0)[:2], ["..", "Folder"])

            # Real key events go through the panel bindings.
            tree = app.views[0].tree
            tree.focus_force()
            tree.event_generate("<KeyPress>", keysym="Down", when="tail")
            tree.event_generate("<KeyPress>", keysym="Tab", when="tail")
            self.root.update()
            self.assertEqual((app.panels[0].cursor, app.active), (1, 1))
            app.press("Tab", shift=True)
            self.assertEqual(app.active, 0)

            # F5 on a folder explains that there is no recursive copy.
            app.press("F5")
            self.assertIn("recursive folder copy", self.dialogs.errors.pop())
            # Mark two files, F5 uploads both after confirmation.
            app.press("End")
            app.press("Insert")                   # last row: the cursor stays put
            app.press("Up")
            app.press("space")
            self.assertEqual(app.panels[0].marked, {"a.bin", "b.txt"})
            self.dialogs.answers = [("confirm", True)]
            app.press("F5")
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            self.assertIn("read back and verified", self.dialogs.confirmations[-1])
            self.assertEqual(peer.files["C:\\a.bin"], bytes(range(256)) * 20)
            self.assertEqual(self.names(app, 1), ["a.bin", "b.txt", "readme.txt"])
            # A second F5 is refused before anything runs: nothing is overwritten.
            app.press("F5")
            self.assertIn("nothing is overwritten", self.dialogs.errors.pop())

            # Psion panel: F5 downloads, F3 views, F6 renames (cross-device move disabled).
            app.press("Tab")
            self.cursor_to(app, "readme.txt")
            self.dialogs.answers = [("confirm", True)]
            app.press("F5")
            self.settle(app)
            self.assertEqual((self.local / "readme.txt").read_bytes(), b"hello psion")
            app.press("F3")
            self.settle(app)
            self.assertIn("hello psion", app.viewer.text.get("1.0", "end"))
            app.viewer.close()
            self.dialogs.answers = [("text", "renamed.txt")]
            app.press("F6")
            self.settle(app)
            self.assertIn("C:\\renamed.txt", peer.files)
            self.assertEqual(app.panels[1].current.name, "renamed.txt")
            self.dialogs.answers = [("text", "New")]
            app.press("F7")
            self.settle(app)
            self.assertIn("C:\\New\\", peer.directories)
            self.cursor_to(app, "renamed.txt")
            self.dialogs.answers = [("confirm", False)]
            app.press("F8")
            self.assertIn("C:\\renamed.txt", peer.files)
            self.dialogs.answers = [("confirm", True)]
            app.press("Delete")
            self.settle(app)
            self.assertNotIn("C:\\renamed.txt", peer.files)
            self.assertEqual(self.dialogs.errors, [])
            app.press("BackSpace")   # at the root: nothing happens
            app.press("F1")
            self.assertIn("Shift+F5", app.viewer.text.get("1.0", "end"))
            self.assertIn("README → Installation", app.viewer.text.get("1.0", "end"))
            self.assertIn("[ok] Python", app.viewer.text.get("1.0", "end"))
            app.viewer.close()
            app.press("F10")

    def test_errors_busy_and_quit_protection(self):
        from tests.test_images import unused_port
        app = self.start(unused_port())
        self.assertEqual(len(self.dialogs.errors), 1)
        self.assertIn("not connected", app.connection_var.get())
        self.assertIn("F2", app.panels[1].error)
        app.press("Tab")
        with NcpPeer() as peer:
            peer.files["C:\\big"] = b"x" * 50000
            app.endpoint = Endpoint("127.0.0.1", peer.port, 5)
            app.session = app.session.__class__(app.endpoint)
            app.press("F2")
            self.settle(app)
            self.assertEqual(self.names(app, 1), ["big"])
            app.press("Home")
            self.dialogs.answers = [("confirm", True)]
            app.press("F5")
            self.assertTrue(app.runner.busy)
            app.press("F7")                       # refused while busy, no dialog
            self.assertIn("Busy", app.status_var.get())
            self.dialogs.answers = [("confirm", True)]
            app.press("F10")                      # asks, cancels, quits after the job stops
            self.assertTrue(app.quit_pending)
            deadline = time.monotonic() + 10
            while not app.closed and time.monotonic() < deadline:
                self.root.update()
                time.sleep(0.01)
            self.assertTrue(app.closed)
            self.assertIn("cancelled by user", self.dialogs.errors[-1])
            self.assertFalse((self.local / "big").exists())

    @needs_pillow
    def test_conversion_both_ways(self):
        image = Image.new("RGB", (8, 6), (255, 0, 0))
        image.save(self.local / "red.png")
        with NcpPeer() as peer:
            app = self.start(peer.port)
            self.cursor_to(app, "red.png")
            self.dialogs.answers = [("convert", dict(name="red.mbm", mode="color24",
                                                     dither=0))]
            app.press("F5", shift=True)
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            self.assertEqual(peer.files["C:\\red.mbm"][:4], bytes.fromhex("37000010"))
            app.press("Tab")
            self.cursor_to(app, "red.mbm")
            app.press("F3")
            self.settle(app)
            self.assertIn("8×6, 24 bpp colour", app.viewer.caption.get())
            app.viewer.close()
            self.dialogs.answers = [("convert", dict(name="back.png", mode="", dither=0))]
            app.press("F5", shift=True)
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            with Image.open(self.local / "back.png") as back:
                self.assertEqual(back.convert("RGB").tobytes(), image.tobytes())
            self.assertIn("back.png", self.names(app, 0))
            app.press("F10")

    @needs_pillow
    def test_view_without_tk_support_shows_metadata_and_fix(self):
        Image.new("RGB", (8, 6), (255, 0, 0)).save(self.local / "red.png")
        with without_imagetk(), NcpPeer() as peer:
            app = self.start(peer.port)
            self.assertIsNone(app.image_reason)
            self.cursor_to(app, "red.png")
            app.press("F3")
            self.settle(app)
            self.assertEqual(self.dialogs.errors, [])
            self.assertIn("8×6", app.viewer.caption.get())
            canvas = app.viewer.canvas
            hints = [canvas.itemcget(item, "text") for item in canvas.find_all()]
            self.assertTrue(any("PIL.ImageTk" in text for text in hints))
            app.viewer.close()
            app.press("F10")

    def test_text_viewer_scrolls_with_keys_and_panels_keep_their_keys(self):
        (self.local / "long.txt").write_text("\n".join(f"line {n}" for n in range(1, 301)))
        with NcpPeer() as peer:
            app = self.start(peer.port)
            self.cursor_to(app, "long.txt")
            app.press("F3")
            self.settle(app)
            viewer = app.viewer
            check_text_scrolling(self, self.root, viewer.text)
            self.assertEqual(app.panels[0].current.name, "long.txt")  # panel untouched
            viewer.text.event_generate("<Escape>")
            self.root.update()
            self.assertIsNone(app.viewer)
            before = app.panels[0].cursor
            app.press("Down")
            self.assertEqual(app.panels[0].cursor, min(before + 1, len(app.panels[0].items) - 1))
            app.press("F10")


if __name__ == "__main__":
    unittest.main()
