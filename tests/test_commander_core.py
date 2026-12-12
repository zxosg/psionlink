import os
from pathlib import Path
import tempfile
import threading
import unittest

from psionlink.commander_core import (
    CROSS_DEVICE_MOVE, LOCAL, NO_RECURSION, PARENT, PSION, Item, Panel, PlanError,
    action_for, execute, local_items, plan_convert, plan_copy, plan_delete, plan_mkdir,
    plan_move, plan_rename, plan_view, text_preview,
)
from psionlink.gui_backend import Cancelled, DeviceSession, Endpoint, Progress
from tests.test_end_to_end import NcpPeer


def files(*names, directory=()):
    return ([Item(name, True, kind="Folder") for name in directory] +
            [Item(name, False, 10, kind=kind) for name, kind in names])


def psion(path="C:\\Docs\\", *names, directory=()):
    panel = Panel(PSION, path)
    panel.set_items(files(*names, directory=directory))
    return panel


class KeymapTests(unittest.TestCase):
    def test_keys(self):
        self.assertEqual(action_for("F5"), "copy")
        self.assertEqual(action_for("F5", shift=True), "convert")
        self.assertEqual(action_for("F6", shift=True), "rename")
        self.assertEqual(action_for("ISO_Left_Tab", shift=True), "switch")
        self.assertEqual(action_for("Tab"), "switch")
        self.assertEqual(action_for("Delete"), "delete")
        self.assertEqual(action_for("Insert"), action_for("space"))
        self.assertEqual(action_for("Prior"), "page_up")
        self.assertIsNone(action_for("F5", ctrl=True))
        self.assertIsNone(action_for("a"))
        self.assertIsNone(action_for("Up", shift=True))


class PanelTests(unittest.TestCase):
    def test_cursor_marks_and_targets(self):
        panel = psion("C:\\Docs\\", *[(f"f{i}", "File") for i in range(10)], directory=["Sub"])
        self.assertIs(panel.items[0], PARENT)
        self.assertEqual(panel.targets(), [])          # ".." is never a target
        panel.toggle()                                   # ".." cannot be marked; moves down
        self.assertEqual((panel.cursor, panel.marked), (1, set()))
        panel.move(-5)
        self.assertEqual(panel.cursor, 0)
        panel.page_size = 4
        panel.page(1)
        self.assertEqual(panel.cursor, 3)
        panel.end()
        self.assertEqual(panel.current.name, "f9")
        panel.move(3)
        self.assertEqual(panel.current.name, "f9")
        self.assertEqual([i.name for i in panel.targets()], ["f9"])
        panel.home()
        panel.move(3)
        panel.toggle()
        panel.toggle()
        self.assertEqual(panel.marked, {"f1", "f2"})
        self.assertEqual([i.name for i in panel.targets()], ["f1", "f2"])
        self.assertIn("2 of 11 marked", panel.summary())
        panel.set_items(files(("f2", "File"), ("new", "File")))   # refresh keeps cursor/marks
        self.assertEqual(panel.marked, {"f2"})
        self.assertEqual(panel.current.name, "..")    # cursor name f3 vanished
        panel.set_items(files(("f2", "File"), ("new", "File")), focus="f2")
        self.assertEqual(panel.current.name, "f2")

    def test_paths(self):
        root = Panel(PSION, "d:")
        root.set_items([])
        self.assertTrue(root.is_root)
        self.assertEqual(root.items, [])
        sub = Panel(PSION, "C:\\Docs")
        self.assertEqual(sub.path, "C:\\Docs\\")
        self.assertEqual(sub.child("a.txt"), "C:\\Docs\\a.txt")
        self.assertEqual(sub.parent_path(), "C:\\")
        self.assertFalse(sub.same_device(root))
        self.assertTrue(sub.same_device(Panel(PSION, "c:\\other")))
        sub.set_items(files(("Notes.TXT", "File")))
        self.assertTrue(sub.contains("notes.txt"))
        with tempfile.TemporaryDirectory() as directory:
            local = Panel(LOCAL, directory)
            self.assertEqual(local.child("x"), str(Path(directory).resolve() / "x"))
            self.assertEqual(local.parent_path(), str(Path(directory).resolve().parent))
            self.assertFalse(local.same_device(sub))
            Path(directory, "b.MBM").write_bytes(b"x")
            Path(directory, "a.png").write_bytes(b"x")
            os.mkdir(Path(directory, "z"))
            self.assertEqual([(i.name, i.kind) for i in local_items(directory)],
                             [("z", "Folder"), ("a.png", "Image"), ("b.MBM", "MBM")])


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.local = Panel(LOCAL, self.directory.name)
        self.local.set_items(files(("a.bin", "File"), ("pic.png", "Image"),
                                   ("art.mbm", "MBM"), directory=["Folder"]))

    def tearDown(self):
        self.directory.cleanup()

    def select(self, panel, *names):
        panel.marked = set(names)

    def test_copy_rules(self):
        remote = psion("C:\\", ("A.BIN", "File"))
        self.select(self.local, "Folder", "pic.png")
        with self.assertRaisesRegex(PlanError, "recursive"):
            plan_copy(self.local, remote)
        self.assertIn("recursive folder copy", NO_RECURSION)
        self.select(self.local, "a.bin")
        with self.assertRaisesRegex(PlanError, "nothing is overwritten.*a.bin"):
            plan_copy(self.local, remote)      # Psion names are case-insensitive
        self.select(self.local, "pic.png")
        plan = plan_copy(self.local, remote)
        self.assertEqual((plan.action, plan.sources),
                         ("upload", [str(Path(self.directory.name).resolve() / "pic.png")]))
        self.assertIn("read back and verified", plan.summary)
        remote.cursor = 0
        self.assertEqual(plan_copy(remote, self.local).action, "download")
        with self.assertRaisesRegex(PlanError, "Psion to Psion"):
            plan_copy(remote, psion("D:\\"))
        with self.assertRaisesRegex(PlanError, "same folder"):
            plan_copy(self.local, Panel(LOCAL, self.directory.name))
        self.local.marked = set()
        self.local.cursor = 0
        with self.assertRaisesRegex(PlanError, "Nothing selected"):
            plan_copy(self.local, remote)

    def test_convert_rules(self):
        remote = psion("C:\\", ("pic.mbm", "MBM"), ("x.png", "Image"))
        remote.cursor = 0
        plan = plan_convert(remote, self.local)
        self.assertEqual((plan.action, plan.name), ("mbm_to_png", "pic.png"))
        with self.assertRaisesRegex(PlanError, "computer"):
            plan_convert(self.local.__class__(PSION, "C:\\") if False else remote, remote)
        remote.cursor = 1
        with self.assertRaisesRegex(PlanError, "from a computer panel"):
            plan_convert(remote, self.local)
        self.select(self.local, "pic.png")
        plan = plan_convert(self.local, remote)
        self.assertEqual((plan.action, plan.name), ("images_to_mbm", "pic.mbm"))
        self.select(self.local, "pic.png", "a.bin")
        with self.assertRaisesRegex(PlanError, "other kinds"):
            plan_convert(self.local, remote)

    def test_move_rename_mkdir_delete_rules(self):
        remote = psion("C:\\", ("x", "File"))
        self.select(self.local, "a.bin")
        with self.assertRaises(PlanError) as caught:
            plan_move(self.local, remote)
        self.assertEqual(str(caught.exception), CROSS_DEVICE_MOVE)
        other = Panel(LOCAL, self.directory.name + "/Folder")
        other.set_items([])
        self.assertEqual(plan_move(self.local, other).action, "move")
        with self.assertRaisesRegex(PlanError, "Invalid name"):
            plan_rename(self.local, "a/b")
        with self.assertRaisesRegex(PlanError, "already exists"):
            plan_rename(self.local, "pic.png")
        self.assertEqual(plan_rename(self.local, "b.bin").name, "b.bin")
        with self.assertRaisesRegex(PlanError, "Invalid name"):
            plan_mkdir(remote, "a:b")
        with self.assertRaisesRegex(PlanError, "already exists"):
            plan_mkdir(remote, "X")
        Path(self.directory.name, "Folder").mkdir()
        Path(self.directory.name, "Folder", "inner").write_bytes(b"")
        self.select(self.local, "Folder")
        with self.assertRaisesRegex(PlanError, "not empty: recursive delete"):
            plan_delete(self.local)
        self.select(self.local, "a.bin")
        self.assertIn("cannot be undone", plan_delete(self.local).summary)
        self.local.marked = set()
        self.local.cursor = 1
        with self.assertRaisesRegex(PlanError, "Enter opens"):
            plan_view(self.local)

    def test_text_preview(self):
        self.assertEqual(text_preview(b"hello\n"), "hello\n")
        self.assertTrue(text_preview(bytes(range(32))).startswith("00000000  00 01 02"))
        self.assertIn("first 2 of 10 bytes", text_preview(b"ab", 10))


class ExecuteTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name).resolve()
        (self.root / "src").mkdir()
        (self.root / "dst").mkdir()
        self.source = Panel(LOCAL, self.root / "src")
        self.target = Panel(LOCAL, self.root / "dst")

    def tearDown(self):
        self.directory.cleanup()

    def refresh(self):
        self.source.set_items(local_items(self.source.path))
        self.target.set_items(local_items(self.target.path))

    def test_local_copy_move_rename_mkdir_delete(self):
        data = bytes(range(256)) * 600
        (self.root / "src" / "a.bin").write_bytes(data)
        os.utime(self.root / "src" / "a.bin", (1_000_000_000, 1_000_000_000))
        self.refresh()
        self.source.cursor = 1
        result = execute(plan_copy(self.source, self.target), None, Progress())
        self.assertEqual((self.root / "dst" / "a.bin").read_bytes(), data)
        self.assertEqual((self.root / "dst" / "a.bin").stat().st_mtime, 1_000_000_000)
        self.assertEqual(result["done"][0]["bytes"], len(data))
        with self.assertRaisesRegex(Exception, "exists"):  # target listing is stale: still safe
            self.target.set_items([])
            execute(plan_copy(self.source, self.target), None, Progress())
        self.assertEqual(sorted(p.name for p in (self.root / "dst").iterdir()), ["a.bin"])

        execute(plan_rename(self.source, "b.bin"), None, Progress())
        self.refresh()
        execute(plan_mkdir(self.source, "Sub"), None, Progress())
        self.refresh()
        self.source.marked = {"b.bin"}
        execute(plan_move(self.source, self.target), None, Progress())
        self.assertEqual(sorted(p.name for p in (self.root / "dst").iterdir()),
                         ["a.bin", "b.bin"])
        self.refresh()
        self.source.marked = {"Sub"}
        execute(plan_delete(self.source), None, Progress())
        self.assertEqual(list((self.root / "src").iterdir()), [])

    def test_cancelled_local_copy_leaves_nothing(self):
        (self.root / "src" / "big").write_bytes(b"x" * 300_000)
        self.refresh()
        self.source.cursor = 1
        cancel = threading.Event()
        progress = Progress(lambda label, done, total: done and cancel.set(), cancel)
        with self.assertRaisesRegex(Exception, "copy NOT completed: cancelled"):
            execute(plan_copy(self.source, self.target), None, progress)
        self.assertEqual(list((self.root / "dst").iterdir()), [])

    def test_device_operations_over_emulator(self):
        (self.root / "src" / "up.bin").write_bytes(b"\0\r\n\xff" * 100)
        self.refresh()
        with NcpPeer() as peer:
            peer.files["C:\\Docs\\down.txt"] = b"psion"
            peer.directories |= {"C:\\Docs\\", "C:\\Docs\\Full\\"}
            peer.files["C:\\Docs\\Full\\keep"] = b"k"
            session = DeviceSession(Endpoint("127.0.0.1", peer.port, 5))
            remote = Panel(PSION, "C:\\Docs\\")

            def list_remote():
                from psionlink.commander_core import remote_items
                remote.set_items(remote_items(session.listdir(remote.path)))

            list_remote()
            self.source.cursor = 1
            execute(plan_copy(self.source, remote), session, Progress())
            self.assertEqual(peer.files["C:\\Docs\\up.bin"], b"\0\r\n\xff" * 100)
            list_remote()
            remote.marked = {"down.txt"}
            execute(plan_copy(remote, self.target), session, Progress())
            self.assertEqual((self.root / "dst" / "down.txt").read_bytes(), b"psion")
            remote.marked = {"down.txt"}
            execute(plan_move(remote, Panel(PSION, "C:\\")), session, Progress())
            self.assertIn("C:\\down.txt", peer.files)
            list_remote()
            # The emulator lists files only, so add the folder entry by hand.
            remote.set_items([item for item in remote.items if not item.parent] +
                             [Item("Full", True, kind="Folder")])
            remote.marked = {"Full"}
            with self.assertRaisesRegex(Exception, "not empty: recursive delete"):
                execute(plan_delete(remote), session, Progress())
            self.assertIn("C:\\Docs\\Full\\keep", peer.files)
            remote.marked = {"up.bin"}
            view = execute(plan_view_of(remote, "up.bin"), session, Progress())
            self.assertEqual(view["kind"], "text")
            self.assertIn("00 0d 0a ff", view["text"])
            execute(plan_delete(remote), session, Progress())
            self.assertNotIn("C:\\Docs\\up.bin", peer.files)


def plan_view_of(panel, name):
    panel.cursor = [item.name for item in panel.items].index(name)
    return plan_view(panel)


if __name__ == "__main__":
    unittest.main()
