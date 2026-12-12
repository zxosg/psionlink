"""Shared Tk connection form: existing ncpd (host:port) or a serial port + baud."""

import tkinter as tk
from tkinter import ttk

from .errors import PsionError
from .serial_link import (BAUD_CHOICES, WINDOWS_UNSUPPORTED, ConnectionSettings,
                          external_ncpds, find_ncpd, list_ports, os_family, reconcile_port)

MODE_LABELS = {"tcp": "Existing ncpd", "serial": "Serial port"}
LABEL_MODES = {label: mode for mode, label in MODE_LABELS.items()}
STATE_TEXT = {"stopped": "Link stopped", "starting": "Link starting", "running": "Link running",
              "failed": "Link failed"}
STATE_COLORS = {"running": "#1a7f37", "failed": "#cf222e", "starting": "#9a6700"}
LINK_POLL_MS = 300


def serial_note(platform=None, which=None) -> tuple[str, bool]:
    """(text, usable) describing what choosing a serial port will do on this OS."""
    if os_family(platform) == "windows":
        return WINDOWS_UNSUPPORTED, False
    try:
        path = find_ncpd(platform=platform, **({"which": which} if which else {}))
    except PsionError as exc:
        return str(exc), False
    return (f"Psion Link starts its own ncpd ({path}) on this port and stops it on "
            f"disconnect. The baud rate must match the Psion's Remote Link setting."), True


class ConnectionForm:
    """Widgets for one ConnectionSettings; layout='row' (toolbar) or 'grid' (dialog)."""

    def __init__(self, master, settings: ConnectionSettings, platform=None, lister=None,
                 layout="row", which=None, controller=None, externals=None):
        """controller (optional) runs the link: start_link(settings), stop_link(),
        link_busy() and .link (a LinkManager); it adds the Start/Stop link row."""
        self.controller = controller
        self.busy_widgets = []
        self.externals = externals or external_ncpds
        self.external = []
        self.platform = platform
        self.lister = lister or list_ports
        self.which = which
        self.ncpd = settings.ncpd
        self.frame = ttk.Frame(master)
        self.mode_var = tk.StringVar(value=MODE_LABELS.get(settings.mode, MODE_LABELS["tcp"]))
        self.host_var = tk.StringVar(value=settings.host)
        self.port_var = tk.StringVar(value=str(settings.port))
        self.timeout_var = tk.StringVar(value=str(settings.timeout))
        self.serial_var = tk.StringVar(value=settings.serial)
        self.baud_var = tk.StringVar(value=settings.baud)
        self.note_var = tk.StringVar()
        self.target_var = tk.StringVar()
        self.port_note = ""
        self.ports = []
        self.mode_combo = ttk.Combobox(self.frame, textvariable=self.mode_var, state="readonly",
                                       values=list(LABEL_MODES), width=14)
        self.mode_combo.bind("<<ComboboxSelected>>", lambda _event: self.update_mode())
        self.tcp = ttk.Frame(self.frame)
        self.serial = ttk.Frame(self.frame)
        for label, var, width in (("host", self.host_var, 14), ("port", self.port_var, 6)):
            ttk.Label(self.tcp, text=label).pack(side="left", padx=(6, 3))
            ttk.Entry(self.tcp, textvariable=var, width=width).pack(side="left")
        ttk.Label(self.serial, text="port").pack(side="left", padx=(6, 3))
        self.port_combo = ttk.Combobox(self.serial, textvariable=self.serial_var, width=30)
        self.port_combo.pack(side="left")
        ttk.Button(self.serial, text="↻", width=3, command=self.refresh_ports).pack(
            side="left", padx=(2, 0))
        ttk.Label(self.serial, textvariable=self.target_var).pack(side="left", padx=(4, 0))
        self.serial_var.trace_add("write", lambda *_args: self._show_target())
        ttk.Label(self.serial, text="baud").pack(side="left", padx=(6, 3))
        self.baud_combo = ttk.Combobox(self.serial, textvariable=self.baud_var,
                                       values=list(BAUD_CHOICES), state="readonly", width=7)
        self.baud_combo.pack(side="left")
        self.timeout_label = ttk.Label(self.frame, text="timeout s")
        self.timeout_entry = ttk.Entry(self.frame, textvariable=self.timeout_var, width=5)
        self.note = ttk.Label(self.frame, textvariable=self.note_var, wraplength=520,
                              justify="left")
        self.layout = layout
        self.mode_combo.grid(row=0, column=0, sticky="w")
        if layout == "row":
            self.timeout_label.grid(row=0, column=2, padx=(8, 3))
            self.timeout_entry.grid(row=0, column=3)
        else:
            self.timeout_label.grid(row=2, column=0, sticky="w", pady=(6, 0))
            self.timeout_entry.grid(row=2, column=1, sticky="w", pady=(6, 0))
        if controller is not None:
            self._build_link(layout)
        self.refresh_ports()
        self.update_mode()
        if controller is not None:
            self.refresh_link()
            self._link_poll = self.frame.after(LINK_POLL_MS, self._poll_link)

    # ---- link start/stop ---------------------------------------------------
    def _build_link(self, layout):
        self.link_var = tk.StringVar(value=STATE_TEXT["stopped"])
        self.external_var = tk.StringVar()
        row = ttk.Frame(self.frame)
        self.start_button = ttk.Button(row, text="Start link", command=self.start_link)
        self.stop_button = ttk.Button(row, text="Stop link", command=self.stop_link)
        self.start_button.pack(side="left")
        self.stop_button.pack(side="left", padx=(4, 8))
        self.link_label = ttk.Label(row, textvariable=self.link_var, wraplength=700,
                                    justify="left")
        self.link_label.pack(side="left", fill="x")
        external = ttk.Frame(self.frame)
        ttk.Label(external, textvariable=self.external_var, wraplength=600,
                  justify="left").pack(side="left")
        self.use_external_button = ttk.Button(external, text="Use it", command=self.use_external)
        self.use_external_button.pack(side="left", padx=(8, 0))
        self.link_row, self.external_row = row, external
        base = 2 if layout == "row" else 4
        row.grid(row=base, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self._external_grid = dict(row=base + 1, column=0, columnspan=4, sticky="w",
                                   pady=(4, 0))

    def start_link(self):
        try:
            settings = self.settings()
        except PsionError as exc:
            self.link_var.set(f"{STATE_TEXT['failed']}: {exc}")
            return
        self.controller.start_link(settings)
        self.refresh_link()

    def stop_link(self):
        self.controller.stop_link()
        self.refresh_link()

    def use_external(self):
        if not self.external:
            return
        chosen = self.external[0]
        self.mode_var.set(MODE_LABELS["tcp"])
        self.host_var.set(chosen.host)
        self.port_var.set(str(chosen.port))
        self.update_mode()
        self.refresh_link()

    def scan_external(self):
        daemon = self.controller.link.daemon
        own = {daemon.pid} if daemon is not None and daemon.pid else set()
        try:
            self.external = self.externals(exclude=own)
        except Exception:  # noqa: BLE001 - only an offer; never required to connect
            self.external = []
        if self.external:
            first = self.external[0]
            self.external_var.set(f"An ncpd not started by Psion Link is running ({first.label}). "
                                  "Psion Link can use it but will never stop it.")
            self.external_row.grid(**self._external_grid)
        else:
            self.external_row.grid_forget()

    def refresh_link(self):
        """Show the link state and enable only the controls that are safe now."""
        state, detail = self.controller.link.state()
        busy = bool(self.controller.link_busy())
        text = STATE_TEXT[state] + (f": {detail}" if detail else "")
        self.link_var.set(text if len(text) < 400 else text[:400] + "…")
        self.link_label.configure(foreground=STATE_COLORS.get(state, ""))
        serial = self.mode == "serial"
        locked = busy or state in ("running", "starting")
        self.start_button.configure(
            state="normal" if serial and not busy and state in ("stopped", "failed") else "disabled")
        self.stop_button.configure(
            state="normal" if not busy and state in ("running", "failed") else "disabled")
        for widget in (self.port_combo, self.baud_combo, self.mode_combo):
            widget.configure(state="disabled" if locked else
                             ("normal" if widget is self.port_combo else "readonly"))
        self.use_external_button.configure(state="disabled" if locked else "normal")
        for widget in self.busy_widgets:
            widget.configure(state="disabled" if busy else "normal")

    def _poll_link(self):
        try:
            self.refresh_link()
            self._link_poll = self.frame.after(LINK_POLL_MS, self._poll_link)
        except tk.TclError:
            pass                      # the form was destroyed

    @property
    def mode(self) -> str:
        return LABEL_MODES.get(self.mode_var.get(), "tcp")

    def update_mode(self):
        self.tcp.grid_forget()
        self.serial.grid_forget()
        self.note.grid_forget()
        widget = self.serial if self.mode == "serial" else self.tcp
        if self.layout == "row":
            widget.grid(row=0, column=1, sticky="w")
        else:
            widget.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        if self.mode == "serial":
            text, _usable = serial_note(self.platform, self.which)
            self.note_var.set(f"{self.port_note}\n{text}" if self.port_note else text)
            if self.layout == "row":
                self.note.configure(wraplength=900)
                self.note.grid(row=1, column=0, columnspan=4, sticky="w", pady=(3, 0))
            else:
                self.note.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))
        else:
            self.note_var.set("")
        if self.controller is not None and hasattr(self, "_external_grid"):
            self.refresh_link()

    def refresh_ports(self) -> list[str]:
        """Rescan; keep a present port (as its stable name), else pick a lone adapter."""
        try:
            self.ports = list(self.lister(self.platform))
        except Exception:  # noqa: BLE001 - discovery is advisory; manual entry remains
            self.ports = []
        devices = [port.device for port in self.ports]
        self.port_combo.configure(values=devices)
        try:
            device, self.port_note = reconcile_port(self.serial_var.get(), self.platform,
                                                    self.ports)
        except PsionError as exc:
            device, self.port_note = self.serial_var.get().strip(), str(exc)
        if device != self.serial_var.get():
            self.serial_var.set(device)
        self._show_target()
        if self.mode == "serial":
            self.update_mode()
        if self.controller is not None:
            self.scan_external()
        return devices

    def _show_target(self):
        current = self.serial_var.get().strip()
        target = next((port.target for port in self.ports if port.device == current), "")
        self.target_var.set(f"→ {target}" if target else "")

    def settings(self) -> ConnectionSettings:
        """Validated settings; raises PsionError with a readable message."""
        try:
            port, timeout = int(self.port_var.get()), float(self.timeout_var.get())
        except ValueError:
            raise PsionError("port must be a whole number and timeout a number") from None
        return ConnectionSettings(
            mode=self.mode, host=self.host_var.get().strip(), port=port, timeout=timeout,
            serial=self.serial_var.get().strip(), baud=self.baud_var.get(),
            ncpd=self.ncpd).checked()


def connection_dialog(root, settings: ConnectionSettings, connected: bool, **form_options):
    # form_options may include controller=… to add the Start/Stop link row.
    """Modal dialog; returns ("connect", settings), ("disconnect", None) or None."""
    top = tk.Toplevel(root)
    top.title("Connection")
    top.transient(root)
    frame = ttk.Frame(top, padding=10)
    frame.pack(fill="both", expand=True)
    form = ConnectionForm(frame, settings, layout="grid", **form_options)
    form.frame.pack(fill="x")
    result = []

    def finish(value):
        result.append(value)
        top.destroy()

    def connect(_event=None):
        try:
            finish(("connect", form.settings()))
        except PsionError as exc:
            form.note_var.set(f"⚠ {exc}")
            form.note.grid(row=3, column=0, columnspan=2, sticky="w", pady=(8, 0))

    buttons = ttk.Frame(frame)
    buttons.pack(fill="x", pady=(10, 0))
    connect_button = ttk.Button(buttons, text="Connect", command=connect)
    connect_button.pack(side="right")
    form.busy_widgets.append(connect_button)
    ttk.Button(buttons, text="Cancel", command=top.destroy).pack(side="right", padx=4)
    if connected:
        ttk.Button(buttons, text="Disconnect",
                   command=lambda: finish(("disconnect", None))).pack(side="left")
    top.bind("<Return>", connect)
    top.bind("<Escape>", lambda _event: top.destroy())
    form.mode_combo.focus_set()
    top.wait_visibility()
    top.grab_set()
    top.wait_window()
    return result[0] if result else None
