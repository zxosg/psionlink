"""Psion Link desktop GUI (Tkinter).

Remote browsing, transfers, MBM conversion both ways and constrained SIS file
deployment over the existing PLPtools ncpd service.  Device work runs on one
background worker (see ``gui_backend.JobRunner``) so the window stays
responsive; errors are shown, never swallowed.

The conversion format table and preview approach are adapted from MBM Studio
(``Tools/mbm_gui.py`` in zxosg/epoc-image-tools, MIT licence; see
THIRD_PARTY_NOTICES.md).  Conversion itself is the vendored, unmodified
``mbmconv`` used through ``psionlink.images``.
"""

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys

try:
    import tkinter as tk
    from tkinter import filedialog, messagebox, simpledialog, ttk
except ImportError:  # pragma: no cover - depends on the Python build
    tk = None

from . import __version__
from .deps import dependency_text, missing_tkinter
from .errors import PsionError
from .gui_backend import (
    DeviceSession, Endpoint, JobRunner, encode_local_mbm, epoc_time, error_text, human_size,
    image_support, preview_hint, preview_support, is_directory, is_mbm, join_remote, open_local_mbm, parent_remote,
    save_images, sis_plan,
)
from .rfsv32 import remote_path
from .serial_link import (BAUD_CHOICES, ConnectionSettings, LinkManager, reconcile_settings,
                          save_settings,
                          settings_from_args)

if tk is not None:
    from .connection_ui import ConnectionForm

# Adapted from MBM Studio (epoc-image-tools, MIT).
FORMAT_LABELS = {
    "Gray 2 (1 bpp) — black & white": "gray1",
    "Gray 4 (2 bpp) — 4 shades": "gray2",
    "Gray 16 (4 bpp) — 16 shades": "gray4",
    "Gray 256 (8 bpp) — 256 shades": "gray8",
    "Color 16 (4 bpp) — palette": "color4",
    "Color 256 (8 bpp) — palette": "color8",
    "Color 4K (12 bpp) — RGB444": "color12",
    "Color 64K (16 bpp) — RGB565": "color16",
    "Color 16M (24 bpp) — RGB888": "color24",
}
DEFAULT_FORMAT = "Gray 16 (4 bpp) — 16 shades"
IMAGE_FILE_TYPES = [
    ("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.tif *.tiff *.webp *.ppm *.pgm *.pbm "
               "*.pnm *.ico *.PNG *.JPG *.JPEG *.BMP *.GIF"),
    ("All files", "*"),
]
MBM_FILE_TYPES = [("EPOC multi-bitmap", "*.mbm *.MBM *.mbr *.MBR"), ("All files", "*")]
SIS_LIMITATION = (
    "This copies the package's files to the Psion only.\n\n"
    "It does NOT run the Psion installer, install dependencies, run setup code, "
    "register the application for uninstall, or verify the package CRC/signatures. "
    "Existing files are never overwritten, and a failure part-way is not rolled back.")
ZOOMS = ("Fit", "1×", "2×", "3×", "4×")


class Dialogs:
    """All user prompts in one place so tests can substitute them."""

    def __init__(self, root):
        self.root = root

    def open_files(self, title, filetypes):
        return list(filedialog.askopenfilenames(parent=self.root, title=title,
                                                filetypes=filetypes))

    def open_file(self, title, filetypes):
        return filedialog.askopenfilename(parent=self.root, title=title,
                                          filetypes=filetypes) or None

    def save_file(self, title, initialfile, filetypes, defaultextension=""):
        return filedialog.asksaveasfilename(
            parent=self.root, title=title, initialfile=initialfile, filetypes=filetypes,
            defaultextension=defaultextension, confirmoverwrite=False) or None

    def folder(self, title):
        return filedialog.askdirectory(parent=self.root, title=title, mustexist=True) or None

    def text(self, title, prompt, initial=""):
        return simpledialog.askstring(title, prompt, initialvalue=initial, parent=self.root)

    def confirm(self, title, message):
        return messagebox.askokcancel(title, message, parent=self.root, icon="warning")

    def yes_no_cancel(self, title, message):
        return messagebox.askyesnocancel(title, message, parent=self.root)

    def error(self, title, message):
        messagebox.showerror(title, message, parent=self.root)

    def info(self, title, message):
        messagebox.showinfo(title, message, parent=self.root)

    def text_view(self, title, text):
        return TextView(self.root, title, text)


SCROLL_HINT = "Up/Down, PgUp/PgDn, Home/End: scroll"


def scrolling_text(parent, content, **options):
    """A read-only, keyboard-scrollable Text with a scrollbar, focused for keys at once."""
    frame = ttk.Frame(parent)
    text = tk.Text(frame, **options)
    scroll = ttk.Scrollbar(frame, command=text.yview)
    text.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    text.pack(fill="both", expand=True)
    text.insert("1.0", content)
    text.configure(state="disabled")
    for key, action in (("<Up>", lambda: text.yview_scroll(-1, "units")),
                        ("<Down>", lambda: text.yview_scroll(1, "units")),
                        ("<Prior>", lambda: text.yview_scroll(-1, "pages")),
                        ("<Next>", lambda: text.yview_scroll(1, "pages")),
                        ("<Home>", lambda: text.yview_moveto(0)),
                        ("<End>", lambda: text.yview_moveto(1))):
        text.bind(key, lambda _event, action=action: (action(), "break")[1])
    frame.pack(fill="both", expand=True)
    text.focus_set()
    return text


class TextView:
    """A non-modal window showing long read-only text (help, logs)."""

    def __init__(self, root, title, content, geometry="720x520"):
        self.top = top = tk.Toplevel(root)
        top.title(title)
        top.transient(root)
        top.geometry(geometry)
        ttk.Label(top, text=f"{SCROLL_HINT}   Esc: close", padding=2).pack(
            fill="x", side="bottom")
        self.text = scrolling_text(top, content, wrap="word", padx=8, pady=6)
        top.bind("<Escape>", lambda _event: self.close())
        top.protocol("WM_DELETE_WINDOW", self.close)

    def close(self):
        self.top.destroy()


GUI_HELP = """\
Connect to an existing ncpd (host:port) or choose a serial port and baud rate;
Psion Link then starts its own ncpd (Linux, macOS, BSD). Double-click folders to
browse; MBM files can be previewed and converted. Nothing is overwritten and
uploads are read back and verified. A keyboard two-panel alternative is
python -m psionlink.commander."""


class PsionLinkApp:
    def __init__(self, root, endpoint: Endpoint | None = None, session_factory=DeviceSession,
                 dialogs: Dialogs | None = None, settings: ConnectionSettings | None = None,
                 link: LinkManager | None = None, remember: bool = False):
        self.root = root
        self.link = link or LinkManager()
        self.remember = remember
        self.session_factory = session_factory
        self.dialogs = dialogs or Dialogs(root)
        self.runner = JobRunner()
        self.session = None
        self.cwd = None
        self.entries = {}
        self.preview = None
        self.page = 0
        self.photo = None
        self.image_reason = image_support()
        self.preview_reason = preview_support()
        endpoint = endpoint or Endpoint()
        self.initial_settings = settings or ConnectionSettings(
            host=endpoint.host, port=endpoint.port, timeout=endpoint.timeout)
        root.title(f"Psion Link {__version__}")
        root.minsize(900, 560)
        self.device_var = tk.StringVar(value="Not connected")
        self.drive_var = tk.StringVar()
        self.drive_info_var = tk.StringVar()
        self.path_var = tk.StringVar()
        self.status_var = tk.StringVar(
            value="Choose an existing ncpd or a serial port, then press Connect.")
        self.preview_info_var = tk.StringVar(value="No MBM previewed.")
        self.zoom_var = tk.StringVar(value="Fit")
        self.format_var = tk.StringVar(value=DEFAULT_FORMAT)
        self.dither_var = tk.IntVar(value=100)
        self.background_var = tk.StringVar(value="ffffff")
        self._build()
        self._update_actions()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._poll_id = root.after(50, self._poll)

    # ---- layout -------------------------------------------------------
    def _build(self):
        outer = ttk.Frame(self.root, padding=6)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        bar = ttk.Frame(outer)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        self.connection = ConnectionForm(bar, self.initial_settings, controller=self)
        self.connection.frame.pack(side="left", anchor="n")
        self.host_var = self.connection.host_var
        self.port_var = self.connection.port_var
        self.timeout_var = self.connection.timeout_var
        self.connect_button = ttk.Button(bar, text="Connect", command=self.connect)
        self.connect_button.pack(side="left", padx=(8, 2), anchor="n")
        self.disconnect_button = ttk.Button(bar, text="Disconnect", command=self.disconnect)
        self.disconnect_button.pack(side="left", padx=(0, 8), anchor="n")
        ttk.Label(bar, textvariable=self.device_var).pack(side="left", anchor="n", pady=3)
        ttk.Button(bar, text="Help (F1)", command=self.show_help).pack(side="right", anchor="n")
        self.root.bind("<F1>", lambda _event: self.show_help())

        panes = ttk.PanedWindow(outer, orient="horizontal")
        panes.grid(row=1, column=0, sticky="nsew")
        panes.add(self._build_browser(panes), weight=3)
        panes.add(self._build_preview(panes), weight=2)

        footer = ttk.Frame(outer)
        footer.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        footer.columnconfigure(1, weight=1)
        self.progress = ttk.Progressbar(footer, length=220, mode="determinate")
        self.progress.grid(row=0, column=0, sticky="w")
        ttk.Label(footer, textvariable=self.status_var, anchor="w").grid(
            row=0, column=1, sticky="ew", padx=6)
        self.cancel_button = ttk.Button(footer, text="Cancel", command=self.cancel,
                                        state="disabled")
        self.cancel_button.grid(row=0, column=2)
        log_box = ttk.Frame(outer)
        log_box.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        log_box.columnconfigure(0, weight=1)
        self.log_text = tk.Text(log_box, height=6, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(log_box, orient="vertical", command=self.log_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)

    def _build_browser(self, parent):
        frame = ttk.Frame(parent, padding=(0, 0, 6, 0))
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(2, weight=1)
        drive_bar = ttk.Frame(frame)
        drive_bar.grid(row=0, column=0, sticky="ew")
        ttk.Label(drive_bar, text="Drive").pack(side="left")
        self.drive_combo = ttk.Combobox(drive_bar, textvariable=self.drive_var, width=4,
                                        state="disabled")
        self.drive_combo.pack(side="left", padx=4)
        self.drive_combo.bind("<<ComboboxSelected>>", lambda _e: self.change_drive())
        ttk.Label(drive_bar, textvariable=self.drive_info_var).pack(side="left", padx=4)

        path_bar = ttk.Frame(frame)
        path_bar.grid(row=1, column=0, sticky="ew", pady=4)
        path_bar.columnconfigure(1, weight=1)
        self.up_button = ttk.Button(path_bar, text="Up", width=4, command=self.go_up)
        self.up_button.grid(row=0, column=0)
        self.path_entry = ttk.Entry(path_bar, textvariable=self.path_var)
        self.path_entry.grid(row=0, column=1, sticky="ew", padx=4)
        self.path_entry.bind("<Return>", lambda _e: self.go_path())
        self.refresh_button = ttk.Button(path_bar, text="Refresh", command=self.refresh)
        self.refresh_button.grid(row=0, column=2)

        tree_box = ttk.Frame(frame)
        tree_box.grid(row=2, column=0, sticky="nsew")
        tree_box.columnconfigure(0, weight=1)
        tree_box.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(tree_box, columns=("size", "modified", "kind"),
                                 selectmode="extended")
        for column, title, width in (("#0", "Name", 240), ("size", "Size", 90),
                                     ("modified", "Modified", 130), ("kind", "Type", 70)):
            self.tree.heading(column, text=title)
            self.tree.column(column, width=width, stretch=column == "#0")
        self.tree.grid(row=0, column=0, sticky="nsew")
        tree_scroll = ttk.Scrollbar(tree_box, orient="vertical", command=self.tree.yview)
        tree_scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=tree_scroll.set)
        self.tree.bind("<Double-1>", lambda _e: self.open_selected())
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_actions())

        files = ttk.LabelFrame(frame, text="Files", padding=4)
        files.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        self.file_buttons = {}
        for column, (key, text, command) in enumerate((
                ("upload", "Upload…", self.upload),
                ("download", "Download…", self.download),
                ("mkdir", "New folder…", self.mkdir),
                ("rename", "Rename…", self.rename),
                ("delete", "Delete…", self.delete),
                ("rmdir", "Remove folder…", self.rmdir))):
            button = ttk.Button(files, text=text, command=command)
            button.grid(row=0, column=column, padx=2, sticky="ew")
            files.columnconfigure(column, weight=1)
            self.file_buttons[key] = button

        mbm = ttk.LabelFrame(frame, text="MBM images on the Psion", padding=4)
        mbm.grid(row=4, column=0, sticky="ew", pady=(6, 0))
        for column, (key, text, command) in enumerate((
                ("preview", "Preview MBM", self.preview_remote),
                ("pull_images", "Download as images…", self.download_images),
                ("push_mbm", "Upload images as MBM…", self.upload_images))):
            button = ttk.Button(mbm, text=text, command=command)
            button.grid(row=0, column=column, padx=2, sticky="ew")
            mbm.columnconfigure(column, weight=1)
            self.file_buttons[key] = button

        sis = ttk.LabelFrame(frame, text="SIS (file-only deployment)", padding=4)
        sis.grid(row=5, column=0, sticky="ew", pady=(6, 0))
        sis.columnconfigure(1, weight=1)
        self.file_buttons["sis"] = ttk.Button(sis, text="Deploy SIS files…",
                                              command=self.deploy_sis)
        self.file_buttons["sis"].grid(row=0, column=0, padx=2)
        ttk.Label(sis, text="Copies files only: no installer, dependencies or uninstall "
                            "registration.", wraplength=420).grid(row=0, column=1, sticky="w")
        return frame

    def _build_preview(self, parent):
        frame = ttk.Frame(parent, padding=(6, 0, 0, 0))
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        top = ttk.Frame(frame)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        ttk.Label(top, textvariable=self.preview_info_var, anchor="w",
                  wraplength=360).grid(row=0, column=0, sticky="ew")
        ttk.Label(top, text="Zoom").grid(row=0, column=1, padx=(6, 2))
        zoom = ttk.Combobox(top, textvariable=self.zoom_var, values=ZOOMS, width=5,
                            state="readonly")
        zoom.grid(row=0, column=2)
        zoom.bind("<<ComboboxSelected>>", lambda _e: self._draw_preview())
        self.canvas = tk.Canvas(frame, background="#d8d8d8", highlightthickness=0,
                                width=360, height=280)
        self.canvas.grid(row=1, column=0, sticky="nsew", pady=4)
        self.canvas.bind("<Configure>", lambda _e: self._draw_preview())
        pager = ttk.Frame(frame)
        pager.grid(row=2, column=0, sticky="ew")
        self.prev_button = ttk.Button(pager, text="◀ Previous", command=lambda: self.turn(-1))
        self.prev_button.pack(side="left")
        self.next_button = ttk.Button(pager, text="Next ▶", command=lambda: self.turn(1))
        self.next_button.pack(side="left", padx=4)
        self.save_images_button = ttk.Button(pager, text="Save as images…",
                                             command=self.save_preview_images)
        self.save_images_button.pack(side="right")

        local = ttk.LabelFrame(frame, text="Conversion (computer)", padding=4)
        local.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        local.columnconfigure(1, weight=1)
        ttk.Label(local, text="Format").grid(row=0, column=0, sticky="w")
        self.format_combo = ttk.Combobox(local, textvariable=self.format_var,
                                         values=list(FORMAT_LABELS), state="readonly")
        self.format_combo.grid(row=0, column=1, columnspan=2, sticky="ew", pady=2)
        ttk.Label(local, text="Dither").grid(row=1, column=0, sticky="w")
        self.dither_scale = tk.Scale(local, variable=self.dither_var, from_=0, to=100,
                                     orient="horizontal", showvalue=True)
        self.dither_scale.grid(row=1, column=1, columnspan=2, sticky="ew")
        ttk.Label(local, text="Background").grid(row=2, column=0, sticky="w")
        self.background_entry = ttk.Entry(local, textvariable=self.background_var, width=8)
        self.background_entry.grid(row=2, column=1, sticky="w", pady=2)
        ttk.Label(local, text="RRGGBB matte for transparency").grid(row=2, column=2, sticky="w")
        buttons = ttk.Frame(local)
        buttons.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(4, 0))
        self.open_mbm_button = ttk.Button(buttons, text="Open MBM file…",
                                          command=self.open_local)
        self.open_mbm_button.pack(side="left")
        self.encode_button = ttk.Button(buttons, text="Images → MBM file…",
                                        command=self.encode_local)
        self.encode_button.pack(side="left", padx=4)
        hint = self.image_reason or self.preview_reason
        if hint:
            ttk.Label(local, text=hint, foreground="#a00000",
                      wraplength=360).grid(row=4, column=0, columnspan=3, sticky="w")
        return frame

    # ---- state --------------------------------------------------------
    def _selected(self):
        return [self.entries[iid] for iid in self.tree.selection() if iid in self.entries]

    def _update_actions(self):
        busy = self.runner.busy
        connected = self.session is not None and self.cwd is not None
        selected = self._selected() if connected else []
        files = [e for e in selected if not is_directory(e)]
        dirs = [e for e in selected if is_directory(e)]
        images = self.image_reason is None
        single_mbm = len(selected) == 1 and is_mbm(selected[0])
        enabled = {
            "upload": connected,
            "download": bool(files) and len(files) == len(selected),
            "mkdir": connected,
            "rename": len(selected) == 1,
            "delete": bool(files) and len(files) == len(selected),
            "rmdir": len(dirs) == 1 and len(selected) == 1,
            "preview": images and single_mbm,
            "pull_images": images and single_mbm,
            "push_mbm": images and connected,
            "sis": connected,
        }
        for key, button in self.file_buttons.items():
            button.configure(state="normal" if enabled[key] and not busy else "disabled")
        for widget in (self.up_button, self.refresh_button):
            widget.configure(state="normal" if connected and not busy else "disabled")
        self.connect_button.configure(state="disabled" if busy else "normal")
        self.disconnect_button.configure(
            state="normal" if not busy and (self.session or self.link.daemon) else "disabled")
        self.drive_combo.configure(state="readonly" if connected and not busy else "disabled")
        for widget in (self.open_mbm_button, self.encode_button):
            widget.configure(state="normal" if images and not busy else "disabled")
        count = len(self.preview["pages"]) if self.preview else 0
        self.prev_button.configure(state="normal" if self.page > 0 else "disabled")
        self.next_button.configure(state="normal" if self.page < count - 1 else "disabled")
        self.save_images_button.configure(
            state="normal" if count and images and not busy else "disabled")
        self.cancel_button.configure(state="normal" if busy else "disabled")

    def log(self, message):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"{datetime.now():%H:%M:%S}  {message}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _poll(self):
        try:
            self.runner.poll()
        finally:
            self._poll_id = self.root.after(50, self._poll)

    def run(self, title, work, on_done=None):
        """Run ``work(job)`` on the worker; report errors visibly."""
        if self.runner.busy:
            self.dialogs.info("Busy", "Wait for the current operation to finish or cancel it.")
            return None

        def done(result):
            self._idle(f"{title}: done")
            if on_done:
                try:
                    on_done(result)
                except (PsionError, OSError) as exc:
                    failed(exc)

        def failed(exc):
            message = error_text(exc)
            self._idle(f"{title}: FAILED")
            self.log(f"{title} FAILED: {message}")
            self.dialogs.error(f"{title} failed", message)

        def progress(label, done_bytes, total):
            if total:
                self.progress.configure(mode="determinate", maximum=total,
                                        value=min(done_bytes, total))
                self.status_var.set(f"{label}: {human_size(done_bytes)} of {human_size(total)}")
            else:
                self.status_var.set(f"{label}: {human_size(done_bytes)}")

        self.runner.submit(title, work, done, failed, progress)
        self.status_var.set(f"{title}…")
        self.progress.configure(mode="indeterminate")
        self.progress.start(15)
        self._update_actions()
        return True

    def _idle(self, status):
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        self.status_var.set(status)
        self._update_actions()

    def cancel(self):
        if self.runner.busy:
            self.runner.cancel()
            self.status_var.set("Cancelling after the current chunk…")

    def close(self):
        if self.runner.busy and not self.dialogs.confirm(
                "Operation in progress",
                "An operation is still running. Quitting now can leave a partial "
                "staging file on the Psion or an unfinished download. Quit anyway?"):
            return
        self.runner.cancel()
        self.link.close()
        self.root.after_cancel(self._poll_id)
        self.root.destroy()

    def show_help(self):
        self.dialogs.text_view("Psion Link help", GUI_HELP + "\n\n" + dependency_text())

    # ---- connection and browsing --------------------------------------
    def connect(self):
        try:
            settings, note = reconcile_settings(self.connection.settings(),
                                                lister=self.connection.lister)
        except PsionError as exc:
            self.dialogs.error("Invalid connection settings", str(exc))
            return
        if settings.mode == "serial" and settings.serial != self.connection.serial_var.get():
            self.connection.serial_var.set(settings.serial)
        if note:
            self.log(note)
        link, factory = self.link, self.session_factory

        def work(job):
            job.progress.phase(f"Connecting to {settings.describe()}", 0)
            endpoint = link.open(settings)
            session = factory(endpoint)
            return session, endpoint, session.device()

        def connected(value):
            session, endpoint, result = value
            self.session = session
            where = (f"{settings.serial} at {settings.baud} baud (Psion Link's ncpd)"
                     if settings.mode == "serial" else f"{endpoint.host}:{endpoint.port}")
            self.device_var.set(f"{result['device']} via {where}")
            if self.link.describe():
                self.log(f"Started {self.link.describe()}")
            self.log(f"Connected: {result['device']}; drives {', '.join(result['drives'])}")
            if self.remember:
                try:
                    save_settings(settings)
                except OSError as exc:
                    self.log(f"Could not save connection settings: {exc}")
            self.drive_combo.configure(values=result["drives"])
            if not result["drives"]:
                raise PsionError("the device reported no drives")
            drive = "C" if "C" in result["drives"] else result["drives"][0]
            self.browse(f"{drive}:\\")

        self.run("Connect", work, connected)

    # ---- link start/stop (ConnectionForm controller) ---------------------
    def link_busy(self) -> bool:
        return self.runner.busy

    def start_link(self, settings):
        """Start Psion Link's own ncpd on the chosen port without connecting yet."""
        if self.runner.busy:
            return
        try:
            settings, note = reconcile_settings(settings, lister=self.connection.lister)
        except PsionError as exc:
            self.dialogs.error("Cannot start the link", str(exc))
            return
        if settings.serial != self.connection.serial_var.get():
            self.connection.serial_var.set(settings.serial)
        if note:
            self.log(note)
        link = self.link

        def work(job):
            job.progress.phase(f"Starting link on {settings.describe()}", 0)
            link.start(settings)

        self.run("Start link", work, lambda _result: self.log(f"Link running: {link.describe()}"))

    def stop_link(self):
        """Disconnect first, then stop only the ncpd that Psion Link started."""
        self.disconnect()

    def disconnect(self):
        if self.runner.busy:
            return
        owned = self.link.describe()
        self.link.close()
        self.session = None
        self.cwd = None
        self.entries = {}
        self.tree.delete(*self.tree.get_children())
        self.device_var.set("Not connected")
        self.log(f"Disconnected; stopped {owned}" if owned else "Disconnected")
        self._update_actions()

    def browse(self, path):
        try:
            path = remote_path(path, directory=True)
        except PsionError as exc:
            self.dialogs.error("Invalid path", str(exc))
            return
        session = self.session
        self.run(f"List {path}", lambda job: session.browse(path), self._show_listing)

    def _show_listing(self, result):
        self.cwd = result["path"]
        self.path_var.set(self.cwd)
        self.drive_var.set(self.cwd[0])
        info = result["drive"]
        label = f" “{info['label']}”" if info.get("label") else ""
        self.drive_info_var.set(
            f"{human_size(info['free'])} free of {human_size(info['size'])}{label}")
        self.tree.delete(*self.tree.get_children())
        self.entries = {}
        for index, entry in enumerate(result["entries"]):
            iid = f"e{index}"
            directory = is_directory(entry)
            kind = "Folder" if directory else ("MBM" if is_mbm(entry) else "File")
            self.tree.insert("", "end", iid=iid, text=entry.name + ("\\" if directory else ""),
                             values=("" if directory else human_size(entry.size),
                                     epoc_time(entry.modified_epoc_us), kind))
            self.entries[iid] = entry
        self.status_var.set(f"{self.cwd}: {len(self.entries)} item(s)")
        self._update_actions()

    def change_drive(self):
        if self.drive_var.get():
            self.browse(f"{self.drive_var.get()}:\\")

    def refresh(self):
        if self.cwd:
            self.browse(self.cwd)

    def go_up(self):
        if self.cwd:
            self.browse(parent_remote(self.cwd))

    def go_path(self):
        if self.session:
            self.browse(self.path_var.get())

    def open_selected(self):
        selected = self._selected()
        if len(selected) != 1 or self.runner.busy:
            return
        if is_directory(selected[0]):
            self.browse(join_remote(self.cwd, selected[0].name) + "\\")
        elif is_mbm(selected[0]) and self.image_reason is None:
            self.preview_remote()

    def _remote(self, entry):
        return join_remote(self.cwd, entry.name)

    # ---- file operations -----------------------------------------------
    def upload(self):
        sources = self.dialogs.open_files("Upload files to the Psion", [("All files", "*")])
        if not sources:
            return
        session, directory = self.session, self.cwd

        def done(results):
            for item in results:
                self.log(f"Uploaded {item['destination']} ({item['bytes']} bytes, "
                         f"read-back verified, SHA-256 {item['sha256'][:16]}…)")
            self.refresh()

        self.run("Upload", lambda job: session.upload_files(sources, directory, job.progress),
                 done)

    def download(self):
        selected = self._selected()
        sources = [self._remote(entry) for entry in selected]
        if len(sources) == 1:
            target = self.dialogs.save_file("Save downloaded file", selected[0].name,
                                            [("All files", "*")])
        else:
            target = self.dialogs.folder("Download selected files into folder")
        if not target:
            return
        overwrite = False
        targets = ([Path(target)] if len(sources) == 1
                   else [Path(target) / entry.name for entry in selected])
        existing = [str(path) for path in targets if os.path.lexists(path)]
        if existing:
            if not self.dialogs.confirm("Replace local files?",
                                        "Replace after a complete transfer:\n" +
                                        "\n".join(existing)):
                return
            overwrite = True
        session = self.session

        def done(results):
            for item in results:
                self.log(f"Downloaded {item['destination']} ({item['bytes']} bytes, "
                         f"SHA-256 {item['sha256'][:16]}…)")

        self.run("Download", lambda job: session.download_files(
            sources, target, overwrite, job.progress), done)

    def mkdir(self):
        name = self.dialogs.text("New folder", f"Folder name in {self.cwd}")
        if not name:
            return
        session = self.session
        try:
            path = join_remote(self.cwd, name.strip())
        except PsionError as exc:
            self.dialogs.error("Invalid name", str(exc))
            return
        self.run("New folder", lambda job: session.mkdir(path), lambda _r: (
            self.log(f"Created {path}\\"), self.refresh()))

    def rename(self):
        entry = self._selected()[0]
        name = self.dialogs.text("Rename", f"New name for {entry.name}", entry.name)
        if not name or name == entry.name:
            return
        try:
            source, destination = self._remote(entry), join_remote(self.cwd, name.strip())
        except PsionError as exc:
            self.dialogs.error("Invalid name", str(exc))
            return
        session = self.session
        self.run("Rename", lambda job: session.rename(source, destination), lambda _r: (
            self.log(f"Renamed {source} to {destination}"), self.refresh()))

    def delete(self):
        paths = [self._remote(entry) for entry in self._selected()]
        if not self.dialogs.confirm("Delete from the Psion?",
                                    "Permanently delete:\n" + "\n".join(paths)):
            return
        session = self.session
        self.run("Delete", lambda job: session.delete(paths), lambda done: (
            self.log(f"Deleted {', '.join(done)}"), self.refresh()))

    def rmdir(self):
        path = self._remote(self._selected()[0]) + "\\"
        if not self.dialogs.confirm("Remove folder?",
                                    f"Remove the empty folder {path}?\n"
                                    "The Psion refuses folders that are not empty."):
            return
        session = self.session
        self.run("Remove folder", lambda job: session.rmdir(path), lambda _r: (
            self.log(f"Removed {path}"), self.refresh()))

    # ---- MBM ------------------------------------------------------------
    def _settings(self):
        mode = FORMAT_LABELS[self.format_var.get()]
        value = self.background_var.get().strip().removeprefix("#")
        if len(value) != 6 or any(c not in "0123456789abcdefABCDEF" for c in value):
            raise PsionError("background must be six hex digits, e.g. ffffff")
        background = tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))
        return mode, int(self.dither_var.get()), background

    def show_preview(self, result, origin):
        self.preview = dict(result, origin=origin)
        self.page = 0
        self._draw_preview()
        self._update_actions()

    def turn(self, step):
        if self.preview:
            self.page = max(0, min(len(self.preview["pages"]) - 1, self.page + step))
            self._draw_preview()
            self._update_actions()

    def _draw_preview(self):
        self.canvas.delete("all")
        if not self.preview or self.image_reason:
            return
        pages = self.preview["pages"]
        image, section = pages[self.page]
        mode = "colour" if section["color"] else "grey"
        self.preview_info_var.set(
            f"{self.preview['origin']}\nBitmap {self.page + 1} of {len(pages)}: "
            f"{section['width']}×{section['height']}, {section['bits']} bpp {mode}, "
            f"compression {section['compression']}")
        width = max(self.canvas.winfo_width(), 50)
        height = max(self.canvas.winfo_height(), 50)
        if self.preview_reason:
            self._canvas_hint(width, height)
            return
        from PIL import Image
        zoom = self.zoom_var.get()
        if zoom == "Fit":
            scale = min(width / image.width, height / image.height)
            scale = int(scale) if scale >= 1 else scale
        else:
            scale = int(zoom.rstrip("×"))
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        shown = image.convert("RGB")
        if size != image.size:
            shown = shown.resize(size, Image.Resampling.NEAREST if scale >= 1
                                 else Image.Resampling.LANCZOS)
        try:
            from PIL import ImageTk
            self.photo = ImageTk.PhotoImage(shown)
        except (ImportError, tk.TclError) as exc:
            self.photo = None
            self.preview_reason = preview_hint(exc)
            self.log(self.preview_reason)
            self._canvas_hint(width, height)
            return
        self.canvas.create_image(width // 2, height // 2, image=self.photo, anchor="center")

    def _canvas_hint(self, width, height):
        self.canvas.create_text(width // 2, height // 2, text=self.preview_reason,
                                width=max(width - 40, 100), justify="center")

    def preview_remote(self):
        entry = self._selected()[0]
        source, session = self._remote(entry), self.session
        self.run("Preview MBM", lambda job: session.fetch_mbm(source, job.progress),
                 lambda result: self.show_preview(result, f"Psion: {source}"))

    def _ask_image_target(self, default_name, count):
        target = self.dialogs.save_file(
            "Save bitmaps as images", default_name, [("PNG image", "*.png"),
                                                     ("All files", "*")], ".png")
        if not target:
            return None, None, None
        bitmap = None
        if count > 1:
            choice = self.dialogs.yes_no_cancel(
                "Several bitmaps",
                f"This MBM has {count} bitmaps.\nYes: save all as NAME-0, NAME-1, …\n"
                f"No: save only bitmap {self.page + 1} (the one previewed)")
            if choice is None:
                return None, None, None
            bitmap = None if choice else self.page
        from .images import output_paths
        paths = [path for _, path in output_paths(Path(target), count, bitmap)]
        existing = [str(path) for path in paths if os.path.lexists(path)]
        overwrite = False
        if existing:
            if not self.dialogs.confirm("Replace local files?",
                                        "Replace:\n" + "\n".join(existing)):
                return None, None, None
            overwrite = True
        return target, bitmap, overwrite

    def _log_saved(self, saved):
        for output in saved["outputs"]:
            self.log(f"Saved bitmap {output['index']} to {output['path']} "
                     f"({output['verification']})")

    def save_preview_images(self):
        preview = self.preview
        stem = Path(preview["origin"].split(": ", 1)[-1].replace("\\", "/")).stem or "bitmap"
        target, bitmap, overwrite = self._ask_image_target(f"{stem}.png",
                                                           len(preview["pages"]))
        if target:
            self.run("Save images", lambda job: save_images(preview["data"], target, bitmap,
                                                            overwrite), self._log_saved)

    def download_images(self):
        entry = self._selected()[0]
        source, session = self._remote(entry), self.session
        stem = Path(entry.name).stem or "bitmap"
        target = self.dialogs.save_file("Save MBM bitmaps as images", f"{stem}.png",
                                        [("PNG image", "*.png"), ("All files", "*")], ".png")
        if not target:
            return
        existing = os.path.lexists(target)
        if existing and not self.dialogs.confirm("Replace local files?", f"Replace {target}?"):
            return

        def work(job):
            result = session.fetch_mbm(source, job.progress)
            result["saved"] = save_images(result["data"], target, overwrite=existing)
            return result

        def done(result):
            self.show_preview(result, f"Psion: {source}")
            self._log_saved(result["saved"])

        self.run("Download as images", work, done)

    def upload_images(self):
        try:
            mode, dither, background = self._settings()
        except PsionError as exc:
            self.dialogs.error("Invalid conversion settings", str(exc))
            return
        sources = self.dialogs.open_files("Images to convert (one bitmap each)",
                                          IMAGE_FILE_TYPES)
        if not sources:
            return
        name = self.dialogs.text("Upload as MBM", f"MBM file name in {self.cwd}",
                                 f"{Path(sources[0]).stem}.mbm")
        if not name:
            return
        try:
            destination = join_remote(self.cwd, name.strip())
        except PsionError as exc:
            self.dialogs.error("Invalid name", str(exc))
            return
        session = self.session

        def done(result):
            self.log(f"Uploaded {result['destination']}: {result['conversion']['bitmaps']} "
                     f"bitmap(s), {mode}, {result['bytes']} bytes, read-back verified")
            self.show_preview(result, f"Uploaded: {result['destination']}")
            self.refresh()

        self.run("Upload as MBM", lambda job: session.upload_mbm(
            sources, destination, mode, dither, background, job.progress), done)

    def open_local(self):
        path = self.dialogs.open_file("Open MBM file", MBM_FILE_TYPES)
        if path:
            self.run("Open MBM", lambda job: open_local_mbm(path),
                     lambda result: self.show_preview(result, f"Computer: {path}"))

    def encode_local(self):
        try:
            mode, dither, background = self._settings()
        except PsionError as exc:
            self.dialogs.error("Invalid conversion settings", str(exc))
            return
        sources = self.dialogs.open_files("Images to convert (one bitmap each)",
                                          IMAGE_FILE_TYPES)
        if not sources:
            return
        target = self.dialogs.save_file("Save MBM file", f"{Path(sources[0]).stem}.mbm",
                                        MBM_FILE_TYPES, ".mbm")
        if not target:
            return
        if any(Path(target).resolve() == Path(source).resolve() for source in sources):
            self.dialogs.error("Invalid destination", "choose a file that is not a source image")
            return
        overwrite = os.path.lexists(target)
        if overwrite and not self.dialogs.confirm("Replace file?", f"Replace {target}?"):
            return

        def done(result):
            self.log(f"Wrote {result['destination']}: {result['conversion']['bitmaps']} "
                     f"bitmap(s), {mode}, {result['bytes']} bytes (decoded again and checked)")
            self.show_preview(result, f"Computer: {result['destination']}")

        self.run("Images → MBM", lambda job: encode_local_mbm(
            sources, target, mode, dither, background, overwrite), done)

    # ---- SIS --------------------------------------------------------------
    def deploy_sis(self):
        path = self.dialogs.open_file("Legacy SIS package", [("SIS package", "*.sis *.SIS"),
                                                             ("All files", "*")])
        if not path:
            return
        drive = self.cwd[0]
        try:
            plan = sis_plan(path, drive)
        except (PsionError, OSError) as exc:
            self.dialogs.error("Unsupported or invalid SIS", error_text(exc))
            return
        files = "\n".join(f"  {item['destination']} ({item['bytes']} bytes)"
                          for item in plan["files"])
        if not self.dialogs.confirm(
                "Deploy SIS files?",
                f"{plan['name']} ({plan['uid']}), target drive {drive}:\n\n{files}\n\n"
                f"{SIS_LIMITATION}"):
            return
        session = self.session

        def done(result):
            self.log("SIS files deployed and read-back verified (native installation NOT "
                     f"performed): {', '.join(result['verified_files'])}")
            self.dialogs.info("Files deployed", "Files copied and verified.\n\nThe Psion "
                              "installer was NOT run and nothing was registered.")
            self.refresh()

        self.log(f"SIS plan: {json.dumps(plan)}")
        self.run("Deploy SIS files", lambda job: session.deploy_sis(path, drive, job.progress),
                 done)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Psion Link desktop GUI")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--serial", metavar="PORT",
                        help="preselect a serial port (Psion Link starts its own ncpd)")
    parser.add_argument("--baud", choices=BAUD_CHOICES, default=None)
    args = parser.parse_args(argv)
    if tk is None:
        print(missing_tkinter("psionlink-gui"), file=sys.stderr)
        return 1
    try:
        settings = settings_from_args(args)
        root = tk.Tk()
    except PsionError as exc:
        print(f"psionlink-gui: {exc}", file=sys.stderr)
        return 1
    except tk.TclError as exc:
        print(f"psionlink-gui: cannot open a window: {exc}", file=sys.stderr)
        return 1
    PsionLinkApp(root, settings=settings, remember=True)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
