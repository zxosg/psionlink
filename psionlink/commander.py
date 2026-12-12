"""Psion Link Commander: a two-panel, keyboard-driven file manager (Tkinter).

Modelled on Norton/Total Commander.  The left panel starts on this computer,
the right one on the Psion.  Tab switches panels and F-keys act on the
marked files, or on the file under the cursor (see ``commander_core.HELP_TEXT``).
State, planning and the operations themselves live in the Tk-free
``commander_core``; device work reuses ``gui_backend`` and runs on its single
worker thread.
"""

import argparse
import os
from pathlib import Path
import sys

try:
    import tkinter as tk
    from tkinter import font as tkfont, ttk
except ImportError:  # pragma: no cover - depends on the Python build
    tk = None

from . import __version__
from .commander_core import (
    HELP_TEXT, KEY_BAR, LOCAL, PSION, Panel, PlanError, action_for, execute, local_items,
    plan_convert, plan_copy, plan_delete, plan_mkdir, plan_move, plan_rename, plan_view,
    remote_items,
)
from .deps import dependency_text, missing_tkinter
from .errors import PsionError
from .gui import DEFAULT_FORMAT, FORMAT_LABELS, SCROLL_HINT, Dialogs, scrolling_text
from .gui_backend import (DeviceSession, Endpoint, JobRunner, error_text, human_size,
                          image_support, preview_hint, preview_support)
from .serial_link import (BAUD_CHOICES, ConnectionSettings, LinkManager, list_ports,
                          reconcile_settings, save_settings,
                          settings_from_args)

if tk is not None:
    from .connection_ui import connection_dialog

# Same look as the desktop GUI: the platform ttk theme, its fonts and colours.
ERROR_COLOR = "#a00000"     # as in gui.py
INACTIVE_CURSOR = "#dcdcdc"
# Actions that never touch the device and so stay available while a job runs.
WHILE_BUSY = {"switch", "up", "down", "home", "end", "page_up", "page_down", "toggle",
              "help", "cancel", "quit"}
SHIFT, CONTROL, ALT = 0x1, 0x4, 0x8 | 0x20000


class CommanderDialogs(Dialogs):
    def connection(self, settings, connected, controller=None):
        return connection_dialog(self.root, settings, connected, controller=controller)

    def convert_options(self, title, message, name, choose_mode):
        """Ask for an output name and, for images → MBM, format and dither."""
        top = tk.Toplevel(self.root)
        top.title(title)
        top.transient(self.root)
        result = {}
        name_var = tk.StringVar(value=name)
        format_var = tk.StringVar(value=DEFAULT_FORMAT)
        dither_var = tk.IntVar(value=100)
        frame = ttk.Frame(top, padding=10)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=message, justify="left").grid(row=0, column=0, columnspan=2,
                                                            sticky="w", pady=(0, 8))
        ttk.Label(frame, text="Output name:").grid(row=1, column=0, sticky="w")
        entry = ttk.Entry(frame, textvariable=name_var, width=40)
        entry.grid(row=1, column=1, sticky="ew")
        if choose_mode:
            ttk.Label(frame, text="MBM format:").grid(row=2, column=0, sticky="w")
            ttk.Combobox(frame, textvariable=format_var, values=list(FORMAT_LABELS),
                         state="readonly", width=38).grid(row=2, column=1, sticky="ew")
            ttk.Label(frame, text="Dither %:").grid(row=3, column=0, sticky="w")
            ttk.Spinbox(frame, from_=0, to=100, textvariable=dither_var,
                        width=6).grid(row=3, column=1, sticky="w")

        def ok(_event=None):
            try:
                dither = int(dither_var.get())
            except (tk.TclError, ValueError):
                dither = -1
            if not 0 <= dither <= 100:
                self.error(title, "Dither must be a whole number from 0 to 100.")
                return
            result.update(name=name_var.get().strip(), mode=FORMAT_LABELS[format_var.get()],
                          dither=dither)
            top.destroy()

        buttons = ttk.Frame(frame)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(buttons, text="Convert", command=ok).pack(side="left", padx=4)
        ttk.Button(buttons, text="Cancel", command=top.destroy).pack(side="left")
        top.bind("<Return>", ok)
        top.bind("<Escape>", lambda _event: top.destroy())
        entry.focus_set()
        entry.select_range(0, "end")
        top.wait_visibility()
        top.grab_set()
        top.wait_window()
        return result or None


class Viewer:
    """F3 window: MBM sections / images fitted to the window, or text/hex."""

    def __init__(self, app, result):
        self.app = app
        self.result = result
        self.page = 0
        self.photo = None
        self.top = top = tk.Toplevel(app.root)
        top.title(f"View — {result['title']}")
        top.transient(app.root)
        top.geometry("820x620")
        if result["kind"] == "images":
            self.caption = tk.StringVar()
            ttk.Label(top, textvariable=self.caption, padding=4).pack(fill="x")
            self.canvas = tk.Canvas(top, background="#d8d8d8", highlightthickness=0)
            self.canvas.pack(fill="both", expand=True)
            self.canvas.bind("<Configure>", lambda _event: self.draw())
            for key in ("<Next>", "<Right>", "<space>"):
                top.bind(key, lambda _event: self.turn(1))
            for key in ("<Prior>", "<Left>", "<BackSpace>"):
                top.bind(key, lambda _event: self.turn(-1))
            hint = "PgDn/PgUp: next/previous bitmap   Esc/F3: close"
        else:
            hint = f"{SCROLL_HINT}   Esc/F3: close"
        ttk.Label(top, text=hint, padding=2).pack(fill="x", side="bottom")
        if result["kind"] != "images":
            self.text = scrolling_text(top, result["text"], wrap="none", font="TkFixedFont")
        for key in ("<Escape>", "<F3>", "<F10>", "<KeyPress-q>"):
            top.bind(key, lambda _event: self.close())
        top.protocol("WM_DELETE_WINDOW", self.close)
        if result["kind"] == "images":
            top.focus_set()

    def turn(self, step):
        self.page = max(0, min(len(self.result["pages"]) - 1, self.page + step))
        self.draw()

    def draw(self):
        image, caption = self.result["pages"][self.page]
        self.caption.set(caption)
        width = max(self.canvas.winfo_width(), 50)
        height = max(self.canvas.winfo_height(), 50)
        self.canvas.delete("all")
        if self.app.preview_reason:
            self._hint(width, height)
            return
        from PIL import Image
        scale = min(width / image.width, height / image.height)
        scale = int(scale) if scale >= 1 else scale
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
            self.app.preview_reason = preview_hint(exc)
            self._hint(width, height)
            return
        self.canvas.create_image(width // 2, height // 2, image=self.photo, anchor="center")

    def _hint(self, width, height):
        self.canvas.create_text(width // 2, height // 2, text=self.app.preview_reason,
                                width=max(width - 40, 100), justify="center")

    def close(self):
        self.top.destroy()
        if self.app.viewer is self:
            self.app.viewer = None
        self.app.focus_active()


class PanelView:
    # Widths in characters of the default font.
    COLUMNS = (("name", "Name", 26), ("size", "Size", 11), ("modified", "Modified", 17),
               ("kind", "Type", 7))

    def __init__(self, app, parent, index):
        self.app = app
        self.index = index
        self.frame = ttk.LabelFrame(parent, padding=4, style="Panel.TLabelframe")
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(1, weight=1)
        header = ttk.Frame(self.frame)
        header.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        header.columnconfigure(1, weight=1)
        self.location_var = tk.StringVar()
        self.location = ttk.Combobox(header, textvariable=self.location_var, state="readonly",
                                     width=12, takefocus=False)
        self.location.grid(row=0, column=0)
        self.location.bind("<<ComboboxSelected>>",
                           lambda _event: app.choose_location(index, self.location_var.get()))
        self.path_var = tk.StringVar()
        ttk.Entry(header, textvariable=self.path_var, state="readonly", takefocus=False).grid(
            row=0, column=1, sticky="ew", padx=(4, 0))
        body = ttk.Frame(self.frame)
        body.grid(row=1, column=0, sticky="nsew")
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(body, columns=[c[0] for c in self.COLUMNS], show="headings",
                                 selectmode="none", style="Commander.Treeview")
        char = tkfont.nametofont("TkDefaultFont").measure("0")
        for key, label, width in self.COLUMNS:
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width * char, stretch=key == "name",
                             minwidth=40 if key == "name" else width * char,
                             anchor="e" if key == "size" else "w")
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        self.footer = ttk.Label(self.frame, anchor="w")
        self.footer.grid(row=2, column=0, sticky="ew", pady=(4, 0))
        self.tree.bindtags((str(self.tree), "CommanderPanel", str(app.root), "all"))
        self.tree.bind("<Configure>", self._resized)
        bold = app.bold_font
        selected_bg, selected_fg = app.selection_colors
        self.tree.tag_configure("marked", font=bold)
        self.tree.tag_configure("cursor", background=selected_bg, foreground=selected_fg)
        self.tree.tag_configure("cursor_marked", background=selected_bg,
                                foreground=selected_fg, font=bold)
        self.tree.tag_configure("inactive", background=INACTIVE_CURSOR)
        self.tree.tag_configure("inactive_marked", background=INACTIVE_CURSOR, font=bold)

    @property
    def panel(self) -> Panel:
        return self.app.panels[self.index]

    def _resized(self, event):
        rows = event.height // max(1, self.app.row_height) - 1
        self.panel.page_size = max(2, rows)

    def tag(self, index):
        panel = self.panel
        item = panel.items[index]
        marked = item.name in panel.marked
        if index == panel.cursor:
            prefix = "cursor" if self.app.active == self.index else "inactive"
            return prefix + "_marked" if marked else prefix
        return "marked" if marked else "plain"

    def values(self, index):
        panel = self.panel
        item = panel.items[index]
        if item.parent:
            return ("..", "", "", "")
        separator = "\\" if panel.side == PSION else os.sep
        name = item.name + (separator if item.is_dir else "")
        if item.name in panel.marked:
            name = "* " + name
        size = "" if item.is_dir else human_size(item.size)
        return (name, size, item.modified, item.kind)

    def render(self):
        panel = self.panel
        self.tree.delete(*self.tree.get_children())
        for index in range(len(panel.items)):
            self.tree.insert("", "end", iid=str(index), tags=(self.tag(index),),
                             values=self.values(index))
        self.decorate()
        self.show_cursor()

    def decorate(self):
        panel = self.panel
        active = self.app.active == self.index
        title = "Computer" if panel.side == LOCAL else f"Psion {panel.drive}:"
        self.frame.configure(text=f"\u25B6 {title}" if active else title,
                             style="Active.TLabelframe" if active else "Panel.TLabelframe")
        self.path_var.set(panel.path)
        self.location["values"] = self.app.location_choices()
        self.location_var.set(self.app.location_label(panel))
        if panel.error:
            self.footer.configure(text=panel.error, foreground=ERROR_COLOR)
        else:
            self.footer.configure(text=panel.summary(), foreground="")

    def retag(self, *indices):
        for index in indices:
            if 0 <= index < len(self.panel.items):
                self.tree.item(str(index), tags=(self.tag(index),), values=self.values(index))

    def show_cursor(self):
        if self.panel.items:
            self.tree.see(str(self.panel.cursor))


class CommanderApp:
    def __init__(self, root, endpoint: Endpoint | None = None, session_factory=DeviceSession,
                 dialogs: Dialogs | None = None, local_path: str | Path | None = None,
                 connect: bool = True, settings: ConnectionSettings | None = None,
                 link: LinkManager | None = None, remember: bool = False):
        self.root = root
        self.endpoint = endpoint or Endpoint()
        self.settings = settings or ConnectionSettings(
            host=self.endpoint.host, port=self.endpoint.port, timeout=self.endpoint.timeout)
        if self.settings.mode == "tcp":
            self.endpoint = Endpoint(self.settings.host, self.settings.port, self.settings.timeout)
        self.link = link or LinkManager()
        self.port_lister = list_ports
        self.remember = remember
        self.session_factory = session_factory
        self.session = session_factory(self.endpoint)
        self.dialogs = dialogs or CommanderDialogs(root)
        self.runner = JobRunner()
        self.image_reason = image_support()
        self.preview_reason = preview_support()
        self.drives: list[str] | None = None
        self.device = ""
        local = str(Path(local_path or Path.cwd()).resolve())
        self.local_paths = [local, local]
        self.panels = [Panel(LOCAL, local), Panel(PSION, "C:\\")]
        self.active = 0
        self.viewer = None
        self.quit_pending = False
        self.closed = False
        self.message = "Tab switches panels, F1 shows all keys."
        root.title(f"Psion Link Commander {__version__}")
        root.geometry("1100x680")
        root.minsize(760, 420)
        self._build()
        root.protocol("WM_DELETE_WINDOW", lambda: self.do("quit"))
        self._poll_id = root.after(50, self._poll)
        self.load(0)
        connect = connect and self.settings.mode == "tcp"   # never open a serial port unasked
        self.panels[1].error = ("Connecting to ncpd…" if connect else
                                f"Not connected ({self.where()}) — F2 connects, Shift+F9 setup")
        self.views[1].render()
        if connect:
            self.connect()
        self.focus_active()

    # ---- layout -------------------------------------------------------------
    def _build(self):
        style = ttk.Style(self.root)
        font = tkfont.nametofont("TkDefaultFont")
        self.bold_font = font.copy()
        self.bold_font.configure(weight="bold")
        self.row_height = font.metrics("linespace") + 6
        style.configure("Commander.Treeview", rowheight=self.row_height)
        background = style.lookup("Treeview", "background", ("selected", "focus")) or \
            style.lookup("Treeview", "background", ("selected",)) or "#4a6984"
        foreground = style.lookup("Treeview", "foreground", ("selected", "focus")) or \
            style.lookup("Treeview", "foreground", ("selected",)) or "#ffffff"
        self.selection_colors = (background, foreground)
        style.configure("Active.TLabelframe.Label", font=self.bold_font)

        outer = ttk.Frame(self.root, padding=6)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(1, weight=1)

        self.connection_var = tk.StringVar(value=f"{self.where()} — not connected")
        top = ttk.Frame(outer)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        top.columnconfigure(0, weight=1)
        ttk.Label(top, textvariable=self.connection_var, anchor="w").grid(
            row=0, column=0, sticky="ew")
        ttk.Button(top, text="Connection… (Shift+F9)", takefocus=False,
                   command=lambda: self.do("connection")).grid(row=0, column=1)
        panes = ttk.Frame(outer)
        panes.grid(row=1, column=0, sticky="nsew")
        panes.columnconfigure((0, 1), weight=1, uniform="panels")
        panes.rowconfigure(0, weight=1)
        self.views = [PanelView(self, panes, 0), PanelView(self, panes, 1)]
        for index, view in enumerate(self.views):
            view.frame.grid(row=0, column=index, sticky="nsew",
                            padx=(0, 3) if index == 0 else (3, 0))

        footer = ttk.Frame(outer)
        footer.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        footer.columnconfigure(1, weight=1)
        self.progress = ttk.Progressbar(footer, length=220, mode="determinate")
        self.progress.grid(row=0, column=0, sticky="w")
        self.status_var = tk.StringVar(value=self.message)
        self.status_label = ttk.Label(footer, textvariable=self.status_var, anchor="w")
        self.status_label.grid(row=0, column=1, sticky="ew", padx=6)
        self.cancel_button = ttk.Button(footer, text="Cancel", takefocus=False,
                                        command=lambda: self.do("cancel"), state="disabled")
        self.cancel_button.grid(row=0, column=2)

        bar = ttk.Frame(outer)
        bar.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        for column, (key, label, action) in enumerate(KEY_BAR):
            ttk.Button(bar, text=f"{key} {label}", takefocus=False,
                       command=lambda action=action: self.do(action)).grid(
                row=0, column=column, sticky="ew", padx=(0 if column == 0 else 2, 0))
            bar.columnconfigure(column, weight=1, uniform="keys")
        ttk.Label(outer, text="Tab switch panel   Enter open   Backspace up   Ins/Space mark   "
                              "Shift+F5 copy with MBM conversion   Shift+F6 rename   Esc cancel",
                  anchor="w", foreground="#606060").grid(row=4, column=0, sticky="ew",
                                                         pady=(4, 0))

        self.root.bind_class("CommanderPanel", "<KeyPress>", self.on_key)
        self.root.bind_class("CommanderPanel", "<Button-1>", self.on_click)
        self.root.bind_class("CommanderPanel", "<Double-Button-1>",
                             lambda event: self._clicked(event) and self.do("enter"))
        self.root.bind_class("CommanderPanel", "<Button-3>",
                             lambda event: self._clicked(event) and self.do("toggle"))
        self.root.bind_class("CommanderPanel", "<MouseWheel>",
                             lambda event: self.wheel(event, -1 if event.delta > 0 else 1))
        self.root.bind_class("CommanderPanel", "<Button-4>", lambda e: self.wheel(e, -1))
        self.root.bind_class("CommanderPanel", "<Button-5>", lambda e: self.wheel(e, 1))

    # ---- events -------------------------------------------------------------------
    def view_of(self, widget):
        for view in self.views:
            if view.tree is widget:
                return view
        return self.views[self.active]

    def on_key(self, event):
        state = event.state if isinstance(event.state, int) else 0
        action = action_for(event.keysym, bool(state & SHIFT), bool(state & CONTROL),
                            bool(state & ALT))
        if action is None:
            return None
        self.set_active(self.view_of(event.widget).index)
        self.do(action)
        return "break"

    def _clicked(self, event):
        view = self.view_of(event.widget)
        self.set_active(view.index)
        row = view.tree.identify_row(event.y)
        if row:
            self.set_cursor(view.index, int(row))
        view.tree.focus_set()
        return bool(row)

    def on_click(self, event):
        self._clicked(event)
        return "break"

    def wheel(self, event, direction):
        view = self.view_of(event.widget)
        self.set_active(view.index)
        self.set_cursor(view.index, view.panel.cursor + 3 * direction)
        return "break"

    def press(self, keysym, shift=False):
        """Dispatch a key exactly as the panel binding does (used by tests)."""
        action = action_for(keysym, shift)
        if action:
            self.do(action)
        return action

    def do(self, action):
        if self.runner.busy and action not in WHILE_BUSY:
            self.status_var.set(f"Busy with {self.runner.current.name}: wait, or press Esc "
                                f"to cancel.")
            return
        handler = getattr(self, f"action_{action}")
        try:
            handler()
        except PlanError as exc:
            self.dialogs.error("Not possible", str(exc))
        except (PsionError, OSError) as exc:
            self.dialogs.error("Error", error_text(exc))

    # ---- panel helpers -------------------------------------------------------------
    @property
    def source(self) -> Panel:
        return self.panels[self.active]

    @property
    def target(self) -> Panel:
        return self.panels[1 - self.active]

    def focus_active(self):
        if self.root.winfo_exists():
            self.views[self.active].tree.focus_set()

    def set_active(self, index):
        if index != self.active:
            self.active = index
            for view in self.views:
                view.decorate()
                view.retag(view.panel.cursor)
        self.focus_active()

    def set_cursor(self, index, cursor):
        panel, view = self.panels[index], self.views[index]
        old = panel.cursor
        panel.move(cursor - panel.cursor)
        view.retag(old, panel.cursor)
        view.show_cursor()

    def location_choices(self):
        drives = [f"Psion {drive}:" for drive in self.drives or []]
        return ["Computer"] + (drives or ["Psion (F2)"])

    @staticmethod
    def location_label(panel):
        return "Computer" if panel.side == LOCAL else f"Psion {panel.drive}:"

    def choose_location(self, index, label):
        self.set_active(index)
        if label == "Computer":
            self.navigate(index, LOCAL, self.local_paths[index])
        elif label.startswith("Psion ") and len(label) == 8:
            if self.runner.busy:
                self.status_var.set("Busy: try again when the current operation finishes.")
                self.views[index].decorate()
                return
            self.navigate(index, PSION, f"{label[6]}:\\")
        else:
            self.connect()

    # ---- jobs ---------------------------------------------------------------------
    def _poll(self):
        try:
            self.runner.poll()
            if self.quit_pending and not self.runner.busy:
                self.destroy()
                return
        except tk.TclError:
            return
        self._poll_id = self.root.after(50, self._poll)

    def run(self, title, work, on_done=None, on_error=None, quiet=False):
        if self.runner.busy:
            self.status_var.set(f"Busy with {self.runner.current.name}.")
            return False

        def done(result):
            self._idle(self.message if quiet else f"{title}: done")
            if on_done:
                try:
                    on_done(result)
                except (PsionError, OSError) as exc:
                    failed(exc)

        def failed(exc):
            message = error_text(exc)
            self._idle(f"{title}: FAILED — {message.splitlines()[0]}", error=True)
            self.dialogs.error(f"{title} failed", message)
            if on_error:
                on_error(exc)

        def progress(label, done_bytes, total):
            if total:
                self.progress.stop()
                self.progress.configure(mode="determinate", maximum=total,
                                        value=min(done_bytes, total))
                self.status_var.set(f"{label}: {human_size(done_bytes)} of "
                                    f"{human_size(total)}   (Esc cancels)")
            else:
                self.status_var.set(f"{label}: {human_size(done_bytes)}")

        self.runner.submit(title, work, done, failed, progress)
        self.status_var.set(f"{title}…")
        self.status_label.configure(foreground="")
        self.cancel_button.configure(state="normal")
        self.progress.configure(mode="indeterminate")
        self.progress.start(15)
        return True

    def _idle(self, status, error=False):
        self.progress.stop()
        self.progress.configure(mode="determinate", value=0)
        if not error and status != self.message:
            self.message = status
        self.status_var.set(status)
        self.status_label.configure(foreground=ERROR_COLOR if error else "")
        self.cancel_button.configure(state="disabled")

    def where(self) -> str:
        if self.settings.mode == "serial":
            return f"{self.settings.serial} at {self.settings.baud} baud (Psion Link's ncpd)"
        return f"ncpd {self.endpoint.host}:{self.endpoint.port}"

    def connect(self):
        try:
            self.settings, note = reconcile_settings(self.settings, lister=self.port_lister)
        except PsionError as exc:
            self.drives = None
            self.connection_var.set(f"{self.where()} — not connected (Shift+F9 chooses the port)")
            self._psion_message("Not connected — Shift+F9 chooses the serial port")
            self.dialogs.error("Choose the serial port", str(exc))
            return
        if note:
            self.status_var.set(note)
        settings, link, factory = self.settings, self.link, self.session_factory
        current = (self.endpoint, self.session)

        def work(job):
            if settings.mode == "serial":
                endpoint = link.open(settings)
                session = current[1] if endpoint == current[0] else factory(endpoint)
            else:
                link.close()
                endpoint, session = current
            return endpoint, session, session.device()

        def connected(value):
            self.endpoint, self.session, result = value
            self.drives = result["drives"]
            self.device = result["device"]
            self.connection_var.set(f"{self.where()} — {self.device}; "
                                    f"drives {', '.join(self.drives)}")
            if self.remember:
                try:
                    save_settings(self.settings)
                except OSError:
                    pass
            for index, panel in enumerate(self.panels):
                if panel.side == PSION and panel.drive not in self.drives:
                    panel.set_location(PSION, f"{'C' if 'C' in self.drives else self.drives[0]}:\\")
            self.reload(focus={})

        def failed(_exc):
            self.drives = None
            self.connection_var.set(f"{self.where()} — not connected (F2 retries, "
                                    f"Shift+F9 setup)")
            self._psion_message("Not connected — F2 retries, Shift+F9 changes the connection")

        self.run("Connect", work, connected, failed)

    def _psion_message(self, message):
        for index, panel in enumerate(self.panels):
            if panel.side == PSION:
                panel.set_items([], error=message)
                self.views[index].render()

    def action_connection(self):
        connected = self.drives is not None or self.link.daemon is not None
        choice = self.dialogs.connection(self.settings, connected, controller=self)
        self.focus_active()
        if not choice:
            return
        action, settings = choice
        if action == "disconnect":
            return self.disconnect()
        self.settings = settings
        if settings.mode == "tcp":
            self.endpoint = Endpoint(settings.host, settings.port, settings.timeout)
            self.session = self.session_factory(self.endpoint)
        self.drives = None
        self.connection_var.set(f"{self.where()} — connecting…")
        self.connect()

    # ---- link start/stop (connection dialog controller) --------------------
    def link_busy(self) -> bool:
        return self.runner.busy

    def start_link(self, settings):
        """Start Psion Link's own ncpd on the chosen port; F2/Connect then uses it."""
        if self.runner.busy:
            return
        try:
            settings, note = reconcile_settings(settings, lister=self.port_lister)
        except PsionError as exc:
            self.dialogs.error("Cannot start the link", str(exc))
            return
        self.settings, link = settings, self.link
        if note:
            self.status_var.set(note)

        def work(job):
            job.progress.phase(f"Starting link on {settings.describe()}", 0)
            link.start(settings)

        def started(_result):
            self.connection_var.set(f"{self.where()} — link running, not connected (F2 connects)")

        self.run("Start link", work, started)

    def stop_link(self):
        """Disconnect first, then stop only the ncpd that Psion Link started."""
        if not self.runner.busy:
            self.disconnect()

    def disconnect(self):
        owned = self.link.describe()
        self.link.close()
        self.drives = None
        self.connection_var.set(f"{self.where()} — disconnected"
                                + (f"; stopped {owned}" if owned else ""))
        self._psion_message("Disconnected — F2 connects, Shift+F9 changes the connection")

    def navigate(self, index, side, path, focus=None, then=None):
        """List a new location; the panel changes only if listing succeeds."""
        panel, view = self.panels[index], self.views[index]
        if side == LOCAL:
            try:
                path = Panel.normalise(LOCAL, path)
                items = local_items(path)
            except OSError as exc:
                view.decorate()
                raise PsionError(f"cannot list {path}: {exc}") from exc
            if panel.side != LOCAL or panel.path != path:
                panel.set_location(LOCAL, path)
            panel.set_items(items, focus)
            self.local_paths[index] = path
            view.render()
            if then:
                then()
            return
        if self.drives is None:
            view.decorate()
            raise PsionError("not connected to ncpd; press F2 to connect")
        path = Panel.normalise(PSION, path)

        def listed(result):
            if panel.side != PSION or panel.path.casefold() != result["path"].casefold():
                panel.set_location(PSION, result["path"])
            panel.drive_info = result["drive"]
            panel.set_items(remote_items(result["entries"]), focus)
            view.render()
            if then:
                then()

        if not self.run(f"List {path}", lambda job: self.session.browse(path), listed,
                        lambda _exc: view.decorate(), quiet=True):
            view.decorate()

    def load(self, index, focus=None, then=None):
        panel = self.panels[index]
        try:
            self.navigate(index, panel.side, panel.path, focus, then)
        except PsionError as exc:
            panel.set_items([], error=str(exc))
            self.views[index].render()
            if then:
                then()

    def reload(self, focus=None, then=None):
        """Refresh both panels in turn, keeping cursors (or moving to ``focus``)."""
        focus = focus or {}

        def second():
            self.load(1, focus.get(1), then)

        self.load(0, focus.get(0), second)

    def perform(self, plan, options=None, focus=None):
        index = self.active
        focus = {index: focus} if focus else {}

        def done(result):
            outputs = result.get("done") or result.get("outputs") or [result.get("destination")]
            self.message = f"{plan.summary.splitlines()[0]}: done ({len(outputs)} item(s))"
            self.reload(focus)

        self.run(plan.summary.splitlines()[0],
                 lambda job: execute(plan, self.session, job.progress, options),
                 done, lambda _exc: self.reload())

    # ---- actions --------------------------------------------------------------------
    def action_switch(self):
        self.set_active(1 - self.active)

    def _move(self, delta):
        self.set_cursor(self.active, self.source.cursor + delta)

    def action_up(self):
        self._move(-1)

    def action_down(self):
        self._move(1)

    def action_home(self):
        self.set_cursor(self.active, 0)

    def action_end(self):
        self.set_cursor(self.active, len(self.source.items) - 1)

    def action_page_up(self):
        self._move(-(self.source.page_size - 1))

    def action_page_down(self):
        self._move(self.source.page_size - 1)

    def action_toggle(self):
        panel, view = self.source, self.views[self.active]
        old = panel.cursor
        panel.toggle()
        view.retag(old, panel.cursor)
        view.show_cursor()
        view.decorate()

    def action_enter(self):
        item = self.source.current
        if item is None:
            return
        if item.parent:
            return self.action_parent()
        if item.is_dir:
            return self.navigate(self.active, self.source.side, self.source.child(item.name))
        return self.action_view()

    def action_parent(self):
        panel = self.source
        if panel.is_root:
            return
        name = Path(panel.path).name if panel.side == LOCAL else \
            panel.path.rstrip("\\").rsplit("\\", 1)[-1]
        self.navigate(self.active, panel.side, panel.parent_path(), focus=name)

    def action_help(self):
        self.viewer = Viewer(self, dict(kind="text", title="Psion Link Commander keys",
                                        text=HELP_TEXT + "\n\n" + dependency_text()))

    def action_refresh(self):
        if self.drives is None:
            self.connect()
        else:
            self.reload()

    def action_view(self):
        plan = plan_view(self.source)
        if plan.items[0].kind == "MBM" and self.image_reason:
            raise PlanError(self.image_reason)

        def show(result):
            if result["kind"] == "images" and self.image_reason:
                raise PsionError(self.image_reason)
            self.viewer = Viewer(self, result)

        self.run(plan.summary, lambda job: execute(plan, self.session, job.progress), show,
                 quiet=True)

    def action_copy(self):
        plan = plan_copy(self.source, self.target)
        if self.dialogs.confirm("Copy", plan.summary):
            self.perform(plan)

    def action_convert(self):
        if self.image_reason:
            raise PlanError(self.image_reason)
        plan = plan_convert(self.source, self.target)
        options = self.dialogs.convert_options("Copy with conversion", plan.summary, plan.name,
                                               plan.action == "images_to_mbm")
        if options:
            self.perform(plan, options)

    def action_move(self):
        try:
            plan = plan_move(self.source, self.target)
        except PlanError as exc:
            if len(self.source.targets()) == 1:
                return self.action_rename(note=str(exc))
            raise
        if self.dialogs.confirm("Move", plan.summary):
            self.perform(plan)

    def action_rename(self, note=""):
        items = self.source.targets()
        if len(items) != 1:
            return plan_rename(self.source, "")
        prompt = (note + "\n\n" if note else "") + f"Rename {items[0].name} to:"
        name = self.dialogs.text("Rename", prompt, items[0].name)
        if name is not None:
            plan = plan_rename(self.source, name)
            self.perform(plan, focus=plan.name)

    def action_mkdir(self):
        name = self.dialogs.text("New folder", f"Create a folder in {self.source.title}:")
        if name is not None:
            plan = plan_mkdir(self.source, name)
            self.perform(plan, focus=plan.name)

    def action_delete(self):
        plan = plan_delete(self.source)
        if self.dialogs.confirm("Delete", plan.summary):
            self.perform(plan)

    def action_location(self):
        view = self.views[self.active]
        menu = tk.Menu(self.root, tearoff=False)
        for label in self.location_choices():
            menu.add_command(label=label, command=lambda label=label: self.choose_location(
                self.active, label))
        x = view.tree.winfo_rootx() + 20
        y = view.tree.winfo_rooty() + 20
        try:
            menu.tk_popup(x, y, 0)
        finally:
            menu.grab_release()

    def action_cancel(self):
        if self.runner.busy:
            self.runner.cancel()
            self.status_var.set("Cancelling after the current chunk…")
        else:
            self.status_var.set("Nothing to cancel.")

    def action_quit(self):
        if not self.runner.busy:
            return self.destroy()
        if self.dialogs.confirm(
                "Operation in progress",
                f"{self.runner.current.name} is still running.\n\nCancel it and quit once it "
                f"has stopped? (A cancelled upload can leave its staging file on the Psion; "
                f"this is reported.)"):
            self.quit_pending = True
            self.runner.cancel()
            self.status_var.set("Cancelling, then quitting…")

    def destroy(self):
        self.closed = True
        self.link.close()
        try:
            self.root.after_cancel(self._poll_id)
        except (tk.TclError, ValueError):
            pass
        self.root.destroy()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Psion Link Commander (two-panel GUI)")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--timeout", type=float, default=None)
    parser.add_argument("--serial", metavar="PORT",
                        help="preselect a serial port (Psion Link starts its own ncpd; F2 connects)")
    parser.add_argument("--baud", choices=BAUD_CHOICES, default=None)
    parser.add_argument("--local", default=None, help="starting computer folder")
    args = parser.parse_args(argv)
    if tk is None:
        print(missing_tkinter("psionlink-commander"), file=sys.stderr)
        return 1
    try:
        settings = settings_from_args(args)
        root = tk.Tk()
    except PsionError as exc:
        print(f"psionlink-commander: {exc}", file=sys.stderr)
        return 1
    except tk.TclError as exc:
        print(f"psionlink-commander: cannot open a window: {exc}", file=sys.stderr)
        return 1
    CommanderApp(root, local_path=args.local, settings=settings, remember=True)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
