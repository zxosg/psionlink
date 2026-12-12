"""Serial-mode connection handling in both GUIs, with a fake LinkManager (no ncpd, no port).

Skipped when this Python has no Tkinter or no display is available.
"""

import gc
import tempfile
import time
import unittest
from unittest import mock

from psionlink.gui_backend import Endpoint
from types import SimpleNamespace

from psionlink.serial_link import ConnectionSettings, ExternalNcpd, SerialPort
from tests.test_commander_app import CommanderDialogs
from tests.test_end_to_end import NcpPeer
from tests.test_gui_app import ScriptedDialogs

try:
    import tkinter as tk
    from psionlink.commander import CommanderApp
    from psionlink.connection_ui import ConnectionForm
    from psionlink.gui import PsionLinkApp
except ImportError:
    tk = None


class FakeLink:
    """Stands in for LinkManager: 'starts ncpd' by handing out the loopback peer."""

    def __init__(self, port):
        self.port, self.opened, self.closed, self.daemon = port, [], 0, None

    def open(self, settings, log=None):
        self.opened.append(settings)
        if settings.mode == "serial":
            self.daemon = object()
            return Endpoint("127.0.0.1", self.port, settings.timeout)
        self.close()
        return Endpoint(settings.host, settings.port, settings.timeout)

    def describe(self):
        return "ncpd pid 4242 on /dev/ttyUSB9 at 57600 baud" if self.daemon else ""

    def close(self):
        self.closed += 1
        self.daemon = None

    start = open

    def state(self):
        return ("running", self.describe()) if self.daemon else ("stopped", "")


class SerialDialogs(CommanderDialogs):
    def connection(self, settings, connected, controller=None):
        return self._next("connection")


SERIAL = ConnectionSettings(mode="serial", serial="/dev/ttyUSB9", baud="57600", timeout=5)


@unittest.skipIf(tk is None, "Tkinter not available in this Python")
class SerialGuiTests(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        self.root.withdraw()
        self.directory = tempfile.TemporaryDirectory()
        self.detected = [SerialPort("/dev/ttyUSB9")]
        self.external = []
        patcher = mock.patch("psionlink.connection_ui.external_ncpds",
                             lambda exclude=(): list(self.external))
        patcher.start()
        self.addCleanup(patcher.stop)
        for target in ("psionlink.connection_ui.list_ports", "psionlink.commander.list_ports"):
            patcher = mock.patch(target, lambda platform=None: list(self.detected))
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        self.root = None
        gc.collect()
        self.directory.cleanup()

    def settle(self, app, timeout=10):
        deadline = time.monotonic() + timeout
        quiet = 0
        while time.monotonic() < deadline:
            self.root.update()
            quiet = 0 if app.runner.busy else quiet + 1
            if quiet > 5:
                return
            time.sleep(0.01)
        self.fail("job did not finish")

    def test_gui_connects_through_link_and_disconnect_stops_it(self):
        dialogs = ScriptedDialogs()
        with NcpPeer() as peer:
            link = FakeLink(peer.port)
            app = PsionLinkApp(self.root, dialogs=dialogs, settings=SERIAL, link=link)
            self.assertEqual(link.opened, [])          # never opens a port unasked
            self.assertEqual(app.connection.mode, "serial")
            app.connect()
            self.settle(app)
            self.assertEqual(dialogs.errors, [])
            self.assertEqual(link.opened, [SERIAL])
            self.assertIn("/dev/ttyUSB9 at 57600 baud", app.device_var.get())
            self.assertEqual(app.cwd, "C:\\")
            app.disconnect()
            self.assertEqual(link.closed, 1)
            self.assertEqual(app.device_var.get(), "Not connected")

    def test_commander_serial_waits_for_f2_and_shift_f9_disconnects(self):
        dialogs = SerialDialogs()
        with NcpPeer() as peer:
            peer.files["C:\\readme.txt"] = b"hi"
            link = FakeLink(peer.port)
            app = CommanderApp(self.root, dialogs=dialogs, settings=SERIAL, link=link,
                               local_path=self.directory.name)
            self.settle(app)
            self.assertEqual(link.opened, [])
            self.assertIn("F2 connects", app.panels[1].error)
            app.press("F2")
            self.settle(app)
            self.assertEqual(dialogs.errors, [])
            self.assertEqual(link.opened, [SERIAL])
            self.assertIn("/dev/ttyUSB9 at 57600 baud", app.connection_var.get())
            self.assertEqual([item.name for item in app.panels[1].items], ["readme.txt"])
            dialogs.answers = [("connection", ("disconnect", None))]
            app.press("F9", shift=True)
            self.assertEqual(link.closed, 1)
            self.assertIn("disconnected; stopped ncpd pid 4242", app.connection_var.get())
            self.assertIsNone(app.drives)

    def test_windows_form_lists_com_ports_and_explains_gap(self):
        form = ConnectionForm(self.root, ConnectionSettings(mode="serial"), platform="win32",
                              lister=lambda platform: [SerialPort("COM3"), SerialPort("COM10")])
        self.assertEqual(list(form.port_combo.cget("values")), ["COM3", "COM10"])
        self.assertEqual(form.serial_var.get(), "COM3")
        self.assertIn("not available on Windows", form.note_var.get())
        form.baud_var.set("auto")
        settings = form.settings()
        self.assertEqual((settings.mode, settings.serial, settings.baud), ("serial", "COM3", "auto"))
        form.mode_var.set("Existing ncpd")
        form.update_mode()
        self.assertEqual((form.settings().mode, form.note_var.get()), ("tcp", ""))

    def test_form_replaces_missing_saved_port_with_lone_stable_name(self):
        alias = "/dev/serial/by-id/usb-1a86_USB2.0-Ser_-if00-port0"
        self.detected = [SerialPort(alias, "", "glob", "/dev/ttyUSB1")]
        form = ConnectionForm(self.root, ConnectionSettings(mode="serial", serial="/dev/psionlink-gone0"),
                              platform="linux")
        self.assertEqual(form.serial_var.get(), alias)
        self.assertEqual(form.target_var.get(), "→ /dev/ttyUSB1")
        self.assertIn("/dev/psionlink-gone0 is not present; using the only detected adapter",
                      form.note_var.get())
        self.detected.append(SerialPort("/dev/ttyACM0"))
        form.serial_var.set("/dev/ttyUSB7")
        form.refresh_ports()
        self.assertEqual(form.serial_var.get(), "/dev/ttyUSB7")
        self.assertIn("choose one", form.note_var.get())

    def test_commander_asks_to_choose_when_several_ports_and_saved_one_is_gone(self):
        self.detected = [SerialPort("/dev/ttyACM0"), SerialPort("/dev/ttyUSB1")]
        link, dialogs = FakeLink(1), SerialDialogs()
        with NcpPeer():
            app = CommanderApp(self.root, dialogs=dialogs, link=link, local_path=self.directory.name,
                               settings=ConnectionSettings(mode="serial", serial="/dev/psionlink-gone0"))
            app.press("F2")
            self.assertEqual(link.opened, [])
            self.assertIn("choose one: /dev/ttyACM0, /dev/ttyUSB1", str(dialogs.errors))
            self.assertIn("Shift+F9", app.connection_var.get())


    def test_gui_start_and_stop_link_separately_from_connect(self):
        dialogs = ScriptedDialogs()
        with NcpPeer() as peer:
            link = FakeLink(peer.port)
            app = PsionLinkApp(self.root, dialogs=dialogs, settings=SERIAL, link=link)
            form = app.connection
            self.assertEqual(form.link_var.get(), "Link stopped")
            self.assertEqual((str(form.start_button["state"]), str(form.stop_button["state"])),
                             ("normal", "disabled"))
            form.start_button.invoke()
            self.settle(app)
            form.refresh_link()
            self.assertEqual(link.opened, [SERIAL])
            self.assertIsNone(app.session)                  # started, not connected
            self.assertIn("Link running: ncpd pid 4242", form.link_var.get())
            self.assertEqual([str(w["state"]) for w in (form.start_button, form.stop_button,
                                                         form.port_combo, form.baud_combo)],
                             ["disabled", "normal", "disabled", "disabled"])
            app.connect()
            self.settle(app)
            self.assertIsNotNone(app.session)
            form.stop_button.invoke()                       # disconnects, then stops
            self.assertEqual((link.closed, app.session), (1, None))
            self.assertEqual(form.link_var.get(), "Link stopped")
            self.assertEqual(str(form.port_combo["state"]), "normal")
            self.assertEqual(dialogs.errors, [])

    def test_form_locks_link_controls_while_busy_and_offers_external_ncpd(self):
        busy = [True]
        controller = SimpleNamespace(link=SimpleNamespace(state=lambda: ("stopped", ""),
                                                          daemon=None),
                                     link_busy=lambda: busy[0])
        self.external = [ExternalNcpd(652274, "/dev/ttyUSB0", "127.0.0.1", 45641)]
        form = ConnectionForm(self.root, SERIAL, platform="linux", controller=controller)
        self.assertEqual([str(w["state"]) for w in (form.start_button, form.stop_button,
                                                    form.port_combo, form.baud_combo)],
                         ["disabled"] * 4)
        busy[0] = False
        form.refresh_link()
        self.assertEqual(str(form.start_button["state"]), "normal")
        self.assertIn("pid 652274, /dev/ttyUSB0, 127.0.0.1:45641", form.external_var.get())
        self.assertIn("never stop it", form.external_var.get())
        form.use_external_button.invoke()
        self.assertEqual((form.mode, form.host_var.get(), form.port_var.get()),
                         ("tcp", "127.0.0.1", "45641"))
        self.assertEqual(str(form.start_button["state"]), "disabled")   # not in serial mode


if __name__ == "__main__":
    unittest.main()
