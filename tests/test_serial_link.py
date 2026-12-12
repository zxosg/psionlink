"""Serial-port selection and the app-owned ncpd lifecycle (no hardware, no real ncpd)."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from psionlink import cli, serial_link
from psionlink.errors import PsionError
from psionlink.serial_link import (ConnectionSettings, LinkManager, ManagedNcpd, SerialPort,
                                   list_ports, ncpd_command, parse_baud, reconcile_port,
                                   reconcile_settings, validate_port)


def comports(*devices):
    return lambda: [SimpleNamespace(device=d, description=f"desc {d}") for d in devices]


class FakeProcess:
    count = 0

    def __init__(self, args, **options):
        FakeProcess.count += 1
        self.pid = 1000 + FakeProcess.count
        self.args, self.options = args, options
        self.returncode = None
        self.stdout = io.StringIO(options.pop("output", ""))
        self.terminated = self.killed = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        return self.returncode


class Spawner:
    def __init__(self, output="", exit_code=None):
        self.processes, self.output, self.exit_code = [], output, exit_code

    def __call__(self, args, **options):
        process = FakeProcess(args, output=self.output, **options)
        process.returncode = self.exit_code
        self.processes.append(process)
        return process


def answers(*replies):
    replies = list(replies)

    def probe(port):
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply
    return probe


class PortDiscoveryTests(unittest.TestCase):
    def test_linux_filters_to_usb_and_acm_and_adds_glob_fallback(self):
        ports = list_ports("linux", comports("/dev/ttyS0", "/dev/ttyUSB10", "/dev/ttyUSB2"),
                           glob_fn=lambda pattern: ["/dev/ttyACM0"] if "ACM" in pattern else [])
        self.assertEqual([p.device for p in ports], ["/dev/ttyACM0", "/dev/ttyUSB2",
                                                     "/dev/ttyUSB10"])
        self.assertEqual(ports[1].source, "pyserial")
        self.assertEqual(ports[0].source, "glob")

    def test_linux_without_pyserial_uses_glob(self):
        ports = list_ports("linux", None, glob_fn=lambda p: ["/dev/ttyUSB0"] if "USB" in p else [])
        self.assertEqual([(p.device, p.source) for p in ports], [("/dev/ttyUSB0", "glob")])

    def test_macos_patterns(self):
        ports = list_ports("darwin", comports("/dev/cu.usbserial-14", "/dev/cu.Bluetooth-Port",
                                              "/dev/tty.usbserial-14", "/dev/cu.usbmodem3"),
                           glob_fn=lambda pattern: [])
        self.assertEqual([p.device for p in ports], ["/dev/cu.usbmodem3",
                                                     "/dev/cu.usbserial-14",
                                                     "/dev/tty.usbserial-14"])

    def test_bsd_call_out_devices(self):
        for platform in ("freebsd14", "openbsd7", "netbsd10"):
            ports = list_ports(platform, comports("/dev/cuaU1", "/dev/cuau0", "/dev/ttyU0"),
                               glob_fn=lambda p: ["/dev/dtyU0"] if "dtyU" in p else [])
            self.assertEqual([p.device for p in ports], ["/dev/cuaU1", "/dev/dtyU0"], platform)
        with self.assertRaisesRegex(PsionError, "such as /dev/cuaU0"):
            validate_port("COM3", "freebsd14", check_access=False)
        self.assertEqual(serial_link.os_family("linux"), "linux")

    def test_windows_com_ports_naturally_sorted_and_registry_fallback(self):
        ports = list_ports("win32", comports("COM10", "COM3", r"\\.\CNCA0"),
                           registry=lambda: self.fail("registry used despite pyserial"))
        self.assertEqual([p.device for p in ports], ["COM3", "COM10"])
        ports = list_ports("win32", None, registry=lambda: ["COM4", "CNCB0"])
        self.assertEqual([(p.device, p.source) for p in ports], [("COM4", "registry")])


    def test_linux_prefers_by_id_alias_and_keeps_current_node(self):
        alias = "/dev/serial/by-id/usb-1a86_USB2.0-Ser_-if00-port0"
        links = {alias: "/dev/ttyUSB1", "/dev/serial/by-id/usb-other": "/dev/ttyS0"}
        ports = list_ports("linux", comports("/dev/ttyUSB1", "/dev/ttyACM0"),
                           glob_fn=lambda p: list(links) if "by-id" in p else [],
                           realpath=lambda path: links.get(path, path))
        self.assertEqual([(p.device, p.target, p.description) for p in ports],
                         [("/dev/serial/by-id/usb-1a86_USB2.0-Ser_-if00-port0", "/dev/ttyUSB1",
                           "desc /dev/ttyUSB1"), ("/dev/ttyACM0", "", "desc /dev/ttyACM0")])
        self.assertEqual(ports[0].label, f"{alias} → /dev/ttyUSB1")

    def test_macos_has_no_alias_scan(self):
        ports = list_ports("darwin", None, glob_fn=lambda p: (
            ["/dev/cu.usbserial-14"] if "cu.usbserial" in p else
            self.fail("by-id scanned on macOS") if "by-id" in p else []))
        self.assertEqual([(p.device, p.target) for p in ports], [("/dev/cu.usbserial-14", "")])


class ReconcileTests(unittest.TestCase):
    alias = SerialPort("/dev/serial/by-id/usb-x-port0", "", "glob", "/dev/ttyUSB1")

    def reconcile(self, device, ports, exists=False, platform="linux"):
        return reconcile_port(device, platform, ports, exists=lambda path: exists)

    def test_present_port_uses_stable_name(self):
        self.assertEqual(self.reconcile(self.alias.device, [self.alias]), (self.alias.device, ""))
        device, note = self.reconcile("/dev/ttyUSB1", [self.alias], exists=True)
        self.assertEqual(device, self.alias.device)
        self.assertIn("stable name", note)

    def test_missing_saved_port_takes_the_only_adapter_and_says_so(self):
        device, note = self.reconcile("/dev/ttyUSB0", [self.alias])
        self.assertEqual(device, self.alias.device)
        self.assertIn("/dev/ttyUSB0 is not present; using the only detected adapter "
                      "/dev/serial/by-id/usb-x-port0 → /dev/ttyUSB1", note)

    def test_missing_port_with_several_or_none_asks(self):
        with self.assertRaisesRegex(PsionError, "choose one: .*ttyUSB1, /dev/ttyACM0"):
            self.reconcile("/dev/ttyUSB0", [self.alias, SerialPort("/dev/ttyACM0")])
        with self.assertRaisesRegex(PsionError, "No USB serial adapter is detected"):
            self.reconcile("/dev/ttyUSB0", [])

    def test_existing_manual_path_macos_and_windows_are_kept(self):
        self.assertEqual(self.reconcile("/dev/ttyS3", [self.alias], exists=True), ("/dev/ttyS3", ""))
        cu = SerialPort("/dev/cu.usbserial-14")
        self.assertEqual(self.reconcile("/dev/cu.usbserial-14", [cu], platform="darwin"),
                         ("/dev/cu.usbserial-14", ""))
        self.assertEqual(self.reconcile("COM7", [SerialPort("COM3")], platform="win32"), ("COM7", ""))

    def test_settings_only_change_in_serial_mode(self):
        tcp = ConnectionSettings(serial="/dev/ttyUSB0")
        self.assertIs(reconcile_settings(tcp, "linux", lambda p: self.fail("scanned"))[0], tcp)
        serial = ConnectionSettings(mode="serial", serial="/dev/psionlink-gone0")
        fixed, note = reconcile_settings(serial, "linux", lambda p: [self.alias])
        self.assertEqual((fixed.serial, serial.serial), (self.alias.device, "/dev/psionlink-gone0"))
        self.assertTrue(note)


class ValidationTests(unittest.TestCase):
    def test_port_names(self):
        self.assertEqual(validate_port(" com3 ", "win32"), "COM3")
        for bad in ("/dev/ttyUSB0", "COM", "COM3; del", ""):
            with self.assertRaises(PsionError):
                validate_port(bad, "win32")
        for bad in ("ttyUSB0", "/dev/tty USB0", "-s", "/dev/x\ny"):
            with self.assertRaises(PsionError):
                validate_port(bad, "linux", check_access=False)
        self.assertEqual(validate_port("/dev/null", "linux"), "/dev/null")

    def test_missing_and_permission_messages(self):
        with self.assertRaisesRegex(PsionError, "does not exist.*Detected now: /dev/ttyUSB3"):
            validate_port("/dev/psionlink-missing-port", "linux",
                          lister=lambda platform: [SerialPort("/dev/ttyUSB3")])
        with mock.patch("os.access", return_value=False), \
                self.assertRaisesRegex(PsionError, "'dialout' or 'uucp'.*README → Installation"):
            validate_port("/dev/null", "linux")
        with mock.patch("os.access", return_value=False), \
                self.assertRaisesRegex(PsionError, "'dialer'"):
            validate_port("/dev/null", "freebsd14")

    def test_baud_and_command_line(self):
        self.assertEqual(parse_baud("115200"), 115200)
        self.assertIsNone(parse_baud("auto"))
        for bad in ("12345", "", "115200 -x"):
            with self.assertRaises(PsionError):
                parse_baud(bad)
        self.assertEqual(ncpd_command("/usr/bin/ncpd", "/dev/ttyUSB0", 57600, 7600),
                         ["/usr/bin/ncpd", "-d", "-s", "/dev/ttyUSB0", "-b", "57600",
                          "-p", "127.0.0.1:7600"])
        self.assertNotIn("-b", ncpd_command("ncpd", "/dev/ttyUSB0", None, 7600))

    def test_find_ncpd(self):
        for platform in ("linux", "darwin", "freebsd14"):
            with self.assertRaisesRegex(PsionError, "ncpd .*not found on PATH.*README → Installation"):
                serial_link.find_ncpd(which=lambda name: None, platform=platform)
        with tempfile.NamedTemporaryFile() as plain, \
                self.assertRaisesRegex(PsionError, "not an executable"):
            serial_link.find_ncpd(plain.name)


class ManagedNcpdTests(unittest.TestCase):
    def test_start_waits_for_link_and_stops_only_its_process(self):
        spawn = Spawner()
        daemon = ManagedNcpd("/opt/ncpd", "/dev/ttyUSB0", 115200, port=7777, popen=spawn,
                             probe=answers(OSError("refused"), b"No Psion Connected",
                                           b"Series 5"))
        daemon.start()
        process = spawn.processes[0]
        self.assertEqual(process.args, ["/opt/ncpd", "-d", "-s", "/dev/ttyUSB0", "-b",
                                        "115200", "-p", "127.0.0.1:7777"])
        self.assertNotIn("shell", process.options)
        self.assertIs(process.options["stdin"], subprocess.DEVNULL)
        self.assertEqual(daemon.wait_ready(5, interval=0), "Series 5")
        daemon.stop()
        self.assertTrue(process.terminated)

    def test_exit_reports_output_and_hint(self):
        spawn = Spawner(output="/dev/ttyUSB0: Permission denied\n", exit_code=1)
        daemon = ManagedNcpd("/opt/ncpd", "/dev/ttyUSB0", 115200, port=7777, popen=spawn,
                             probe=answers(OSError()))
        daemon.start()
        with self.assertRaises(PsionError) as caught:
            daemon.wait_ready(5, interval=0)
        self.assertIn("status 1: /dev/ttyUSB0: Permission denied", str(caught.exception))
        daemon.stop()
        self.assertFalse(spawn.processes[0].terminated)  # already gone: not signalled

    def test_no_link_times_out_with_remote_link_hint(self):
        now = [0.0]
        daemon = ManagedNcpd("/opt/ncpd", "/dev/ttyUSB0", None, port=7777, popen=Spawner(),
                             probe=answers(b"No Psion Connected"))
        daemon.start()
        with self.assertRaises(PsionError) as caught:
            daemon.wait_ready(3, clock=lambda: now[0],
                              sleep=lambda s: now.__setitem__(0, now[0] + 1))
        self.assertIn("No Psion Connected", str(caught.exception))
        self.assertIn("auto baud", str(caught.exception))
        self.assertIn("Remote Link", str(caught.exception))
        daemon.stop()


def manager(spawn, probe=None, **options):
    options.setdefault("externals", lambda: [])
    return LinkManager("linux", popen=spawn, which=lambda name: "/opt/ncpd",
                       probe=probe or answers(b"Series 5"), check_access=False, **options)


class LinkManagerTests(unittest.TestCase):
    serial = ConnectionSettings(mode="serial", serial="/dev/ttyUSB0", baud="115200")

    def test_tcp_mode_never_spawns(self):
        spawn = Spawner()
        endpoint = manager(spawn).open(ConnectionSettings(host="10.0.0.2", port=7501))
        self.assertEqual((endpoint.host, endpoint.port), ("10.0.0.2", 7501))
        self.assertEqual(spawn.processes, [])

    def test_serial_reuse_restart_and_close(self):
        spawn = Spawner()
        link = manager(spawn)
        first = link.open(self.serial)
        self.assertEqual(first.host, "127.0.0.1")
        self.assertEqual(link.open(self.serial), first)
        self.assertEqual(len(spawn.processes), 1)
        self.assertIn("/dev/ttyUSB0 at 115200 baud", link.describe())
        link.open(ConnectionSettings(mode="serial", serial="/dev/ttyUSB0", baud="9600"))
        self.assertTrue(spawn.processes[0].terminated)
        self.assertIn("9600", spawn.processes[1].args)
        link.open(ConnectionSettings())          # switching to TCP stops our ncpd
        self.assertTrue(spawn.processes[1].terminated)
        link.close()
        self.assertEqual(len(spawn.processes), 2)

    def test_failed_start_is_stopped_and_forgotten(self):
        spawn = Spawner()
        link = manager(spawn, probe=answers(b"Series 3"))
        with self.assertRaisesRegex(PsionError, "SIBO"):
            link.open(self.serial)
        self.assertTrue(spawn.processes[0].terminated)
        self.assertIsNone(link.daemon)

    def test_state_stopped_starting_running_failed_stopped(self):
        spawn = Spawner()
        seen = []

        def probe(port):
            seen.append(link.state())
            return b"Series 5"
        link = manager(spawn, probe=probe)
        self.assertEqual(link.state(), ("stopped", ""))
        link.start(self.serial)
        self.assertEqual(seen[0], ("starting", "starting ncpd on /dev/ttyUSB0 at 115200 baud…"))
        state, detail = link.state()
        self.assertEqual(state, "running")
        self.assertIn("Series 5 detected — Psion Link's ncpd", detail)
        spawn.processes[0].returncode = 1        # ncpd exits by itself, e.g. after USB errors
        self.assertEqual(link.state()[0], "failed")
        link.close()
        self.assertEqual(link.state(), ("stopped", ""))
        with self.assertRaisesRegex(PsionError, "Existing ncpd"):
            link.start(ConnectionSettings())
        bad = manager(spawn, probe=answers(b"Series 3"))
        with self.assertRaises(PsionError):
            bad.start(self.serial)
        self.assertEqual(bad.state()[0], "failed")
        self.assertIn("SIBO", bad.state()[1])

    def test_refuses_port_held_by_foreign_ncpd_and_never_touches_it(self):
        spawn = Spawner()
        foreign = serial_link.ExternalNcpd(999, "/dev/ttyUSB0", "127.0.0.1", 45641)
        link = manager(spawn, externals=lambda: [foreign])
        with self.assertRaisesRegex(PsionError, "did not start .*pid 999.*127.0.0.1:45641"):
            link.start(self.serial)
        self.assertEqual(spawn.processes, [])
        link.close()
        link.start(ConnectionSettings(mode="serial", serial="/dev/ttyUSB1"))
        self.assertEqual(len(spawn.processes), 1)

    def test_external_ncpd_scan_parses_command_lines(self):
        processes = [(10, ["/usr/sbin/ncpd", "-d", "-s", "/dev/ttyUSB0", "-b", "115200",
                           "-p", "127.0.0.1:45641"]),
                     (11, ["ncpd", "--serial=/dev/ttyACM0", "--port=7600"]),
                     (12, ["/usr/sbin/ncpd"]),
                     (13, ["/usr/bin/ncpd-helper", "-s", "/dev/x"]),
                     (14, ["/usr/sbin/ncpd", "-s", "/dev/ttyUSB3"])]
        found = serial_link.external_ncpds(exclude={14}, lister=lambda: processes)
        self.assertEqual([(e.pid, e.serial, e.host, e.port) for e in found],
                         [(10, "/dev/ttyUSB0", "127.0.0.1", 45641),
                          (11, "/dev/ttyACM0", "127.0.0.1", 7600),
                          (12, "", "127.0.0.1", 7501)])

    def test_windows_serial_is_refused_honestly(self):
        spawn = Spawner()
        link = LinkManager("win32", popen=spawn)
        with self.assertRaisesRegex(PsionError, "not available on Windows"):
            link.open(ConnectionSettings(mode="serial", serial="COM3"))
        self.assertEqual(spawn.processes, [])


FAKE_NCPD = textwrap.dedent("""\
    import socket, struct, sys, time
    args = sys.argv[1:]
    port = int(args[args.index("-p") + 1].rsplit(":", 1)[1])
    open(sys.argv[0] + ".pids", "a").write(f"{__import__('os').getpid()}\\n")
    server = socket.socket(); server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", port)); server.listen()
    while True:
        conn, _ = server.accept()
        try:
            while True:
                head = conn.recv(4)
                if len(head) < 4: break
                body = conn.recv(struct.unpack("!I", head)[0])
                reply = {b"NCP$INFO\\0": b"Series 5\\0", b"SYS$RFSV\\0": b"Ok\\0"}.get(body, b"?")
                conn.sendall(struct.pack("!I", len(reply)) + reply)
        finally:
            conn.close()
""")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:  # a zombie child of this test process still counts as gone
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return True


@unittest.skipUnless(sys.platform.startswith("linux"), "uses /dev/null and /proc")
class RealProcessTests(unittest.TestCase):
    """A real child process stands in for ncpd; a second 'foreign' one must survive."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.ncpd = Path(directory.name) / "ncpd"
        self.ncpd.write_text(f"#!{sys.executable}\n{FAKE_NCPD}")
        self.ncpd.chmod(0o755)
        self.foreign = subprocess.Popen([str(self.ncpd), "-p", f"127.0.0.1:"
                                         f"{serial_link.free_local_port()}"])
        self.addCleanup(self.foreign.wait)
        self.addCleanup(self.foreign.kill)

    def pids(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            path = Path(f"{self.ncpd}.pids")
            if path.exists() and len(path.read_text().split()) >= 2:
                return [int(pid) for pid in path.read_text().split()]
            time.sleep(0.02)
        self.fail("fake ncpd did not start")

    def test_cli_serial_device_starts_and_stops_its_own_ncpd(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--serial", "/dev/null", "--baud", "38400", "--ncpd",
                             str(self.ncpd), "device"])
        self.assertEqual(code, 0, err.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual((result["serial"], result["baud"]), ("/dev/null", "38400"))
        self.assertIn("-s /dev/null -b 38400 -p 127.0.0.1:", err.getvalue())
        pids = self.pids()
        self.assertIn(self.foreign.pid, pids)
        own, = [pid for pid in pids if pid != self.foreign.pid]
        self.assertFalse(alive(own), "the app-owned ncpd is still running")
        self.assertIsNone(self.foreign.poll(), "a foreign ncpd was stopped")

    def test_cli_reports_missing_ncpd_and_ports_json(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                mock.patch("shutil.which", return_value=None):
            self.assertEqual(cli.main(["--serial", "/dev/null", "drives"]), 1)
        self.assertIn("ncpd (PLPtools) was not found", err.getvalue())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["ports"]), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["platform"], "linux")
        self.assertIn("auto", report["baud_rates"])
        self.assertIsInstance(report["ports"], list)


class SettingsTests(unittest.TestCase):
    def test_round_trip_invalid_file_and_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "psionlink" / "connection.json"
            self.assertEqual(serial_link.load_settings(path), ConnectionSettings())
            saved = ConnectionSettings(mode="serial", serial="/dev/ttyUSB0", baud="57600")
            serial_link.save_settings(saved, path)
            self.assertEqual(serial_link.load_settings(path), saved)
            args = SimpleNamespace(host=None, port=None, timeout=None, serial=None, baud=None)
            self.assertEqual(serial_link.settings_from_args(args, path), saved)
            args.port = 7600
            self.assertEqual(serial_link.settings_from_args(args, path).mode, "tcp")
            path.write_text('{"mode": "serial", "baud": "12"}')
            self.assertEqual(serial_link.load_settings(path), ConnectionSettings())

    def test_config_locations(self):
        self.assertEqual(serial_link.config_path("win32", {"APPDATA": "C:/AppData"}),
                         Path("C:/AppData/psionlink/connection.json"))
        self.assertEqual(serial_link.config_path("linux", {"XDG_CONFIG_HOME": "/cfg"}),
                         Path("/cfg/psionlink/connection.json"))


if __name__ == "__main__":
    unittest.main()
