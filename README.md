# Psion Link 0.1

An experimental Python CLI and Tkinter desktop GUI for EPOC32 file access
through **PLPtools ncpd**, with optional MBM image conversion. The core is standard-library-only; image
conversion needs the optional Pillow extra. This is a working protocol implementation tested against
deterministic fakes and smoke-tested on one real EPOC32 device (see
"Live hardware results"). It is still experimental: back up your Psion before
trying writes.

## Start

Requires Python 3.11+ and PLPtools ncpd. Either start ncpd yourself and connect
to it by host:port (the default, `localhost:7501`), or choose a serial port with
`--serial` (or in either GUI) and Psion Link starts and stops its own ncpd on
Linux and macOS; see "Serial ports and baud rate". Enable Remote Link on the
Psion with the same baud rate.

From this folder, without installing anything:

```sh
python -m psionlink --help
python -m psionlink device
python -m psionlink drives
python -m psionlink drive-info C
python -m psionlink ls 'C:\Documents\'
python -m psionlink stat 'C:\Documents\notes.txt'
python -m psionlink upload ./notes.txt 'C:\Documents\notes.txt'
python -m psionlink download 'C:\Documents\notes.txt' ./notes-backup.txt
python -m psionlink mkdir 'C:\Documents\New'
python -m psionlink rename 'C:\Documents\notes.txt' 'C:\Documents\old.txt'
python -m psionlink delete 'C:\Documents\old.txt'
python -m psionlink rmdir 'C:\Documents\New'
```

Alternatively install into your own virtual environment (see "Installation"
for every platform) with `python -m pip install -e '.[image,serial]'`, then use
`psionlink` in place of `python -m psionlink`. Plain transfers have no
third-party dependencies. Packaging uses setuptools.

The default endpoint is `localhost:7501`. Global options go **before** the command:

```sh
python -m psionlink --host 127.0.0.1 --port 7501 --timeout 30 drives
```

ncpd does not provide transport authentication or encryption; keep it bound to
loopback or use a trusted tunnel. The timeout is per socket operation, not a
whole-transfer deadline. `device` discovers the generation advertised by ncpd,
not the model name or battery health. Only an ncpd `Series 5` link is accepted;
SIBO/Series 3 is unsupported.

## Installation

What you need depends on what you use:

| Component | Needed for | Notes |
|---|---|---|
| Python 3.11+ | everything | the CLI's plain transfers need nothing else |
| PLPtools `ncpd` | talking to the Psion | started by you, or by Psion Link when you pick a serial port (not on Windows) |
| Tkinter (Tk) | GUI and commander | part of Python, but some builds/packages omit it |
| Pillow (`image` extra) | MBM/image conversion | |
| Pillow Tk support (`PIL.ImageTk`) | on-screen previews | included in pip's Pillow; some OS packages ship it separately |
| pyserial (`serial` extra) | better serial port discovery | optional |

### Portable route: a virtual environment

A venv with Pillow and pyserial from pip works the same on every platform, and
pip's Pillow wheels include `ImageTk`. Tkinter itself still comes from the
Python you create the venv with.

```sh
python3 -m venv .venv                  # Windows: py -m venv .venv
. .venv/bin/activate                   # Windows: .venv\Scripts\activate
python -m pip install -e '.[image,serial]'
python -c "import sys; print(sys.executable)"        # which Python runs Psion Link
python -c "import tkinter, PIL.ImageTk; print('Tk', tkinter.TkVersion, 'ImageTk ok')"
```

The GUI's Help (F1) and the commander's F1 show which components the running
Python has. A different `python` on PATH, or an older copy installed in another
environment, is the usual reason for "it is installed but not found": run the
GUI with the Python shown there, or reinstall into it (`pip install -e .`).

### Windows

* Python from python.org; in the installer keep **"tcl/tk and IDLE"** ticked
  (that is Tkinter). Then use the venv route above (`py -m venv .venv`).
* Pillow and pyserial from pip; COM ports are listed from pyserial or the
  registry.
* **Serial connection is not available on Windows**: PLPtools ncpd does not run
  there and Psion Link has no native serial backend yet. Run ncpd in WSL2 with
  the USB adapter attached through usbipd-win, or on another Linux/macOS
  machine, and connect with host:port (keep it on a trusted network; ncpd has no
  authentication).

### macOS

* Python from python.org (includes Tk), or Homebrew `python` plus the matching
  `python-tk` formula (e.g. `brew install python-tk@3.12`).
* Pillow and pyserial with pip in a venv.
* ncpd: build PLPtools from source (<https://github.com/plptools/plptools>; its
  CI builds on macOS). Use the `/dev/cu.*` device of the USB serial adapter;
  some adapters need the vendor's driver.

### Linux

Either the venv route (needs only Tk from the distribution) or distribution
packages:

| Distribution | Tkinter | Pillow / Tk support | pyserial | ncpd |
|---|---|---|---|---|
| Debian, Ubuntu | `python3-tk` | `python3-pil`, `python3-pil.imagetk` | `python3-serial` | `plptools` (older release in some versions) or build from source |
| Fedora, RHEL | `python3-tkinter` | `python3-pillow`, `python3-pillow-tk` | `python3-pyserial` | build from source |
| Arch | `tk` | `python-pillow` | `python-pyserial` | build from source |
| Alpine | `python3-tkinter` | `py3-pillow` | `py3-pyserial` | build from source |
| openSUSE, others | your distribution's Tk package for Python | its Pillow package, plus a separate Tk subpackage if it has one | its pyserial package | build from source |

If a distribution's Pillow lacks `ImageTk`, use the venv route instead. Serial
ports are `/dev/ttyUSB*` / `/dev/ttyACM*` (Psion Link prefers the stable
`/dev/serial/by-id/...` name). Your user needs access to them: join the port's
group, usually `dialout` (Debian, Ubuntu, Fedora, openSUSE) or `uucp` (Arch),
e.g. `sudo usermod -aG dialout $USER`, then log out and in. `ls -l /dev/ttyUSB0`
shows the group.

### FreeBSD, OpenBSD and other BSDs

* FreeBSD ports/packages: `x11-toolkits/py-tkinter`, `graphics/py-pillow`,
  `comms/py-pyserial`; on other BSDs your system's Tk package for Python, or
  the venv route.
* ncpd: build PLPtools from source; it is not tested here on BSD.
* USB serial adapters are listed as `/dev/cuaU*` (FreeBSD, OpenBSD) or
  `/dev/dtyU*` (NetBSD); other names can be typed by hand. Access is usually
  through the `dialer` group.

### Troubleshooting

| Message | Fix |
|---|---|
| `Tkinter (Tk) is not available for <python>` | install Tk for that Python (python.org installer option, Homebrew `python-tk`, or the distribution package above), or use the CLI |
| `Pillow is not installed for <python>` | `python -m pip install -e '.[image]'` with that Python, or the distribution's Pillow package |
| `Image previews are unavailable: … no Tk image support (PIL.ImageTk…)` | install the distribution's Pillow Tk subpackage (above) or use a venv with pip's Pillow; conversion and saving still work meanwhile |
| `ncpd (PLPtools) was not found on PATH` | install/build PLPtools, or start ncpd yourself and use host:port |
| `Serial connection is not available on Windows yet` | see Windows above (WSL2 or another machine) |
| `no permission to open /dev/…` | join the port's group (Linux/BSD above) and log in again |
| `… does not exist; is the USB serial adapter plugged in? Detected now: …` | pick one of the listed ports; reconnect the adapter |
| `cannot connect to ncpd at host:port` | start ncpd, or choose a serial port so Psion Link starts it |
| ncpd starts but the Psion does not answer | enable Remote Link on the Psion with the same baud rate; check the cable |

## Implemented behavior and safety

Commands produce JSON on stdout and failures on stderr, with exit status 0 for
the stated outcome, 1 for runtime errors, 2 for usage errors, or 130 for an
interrupt. Errors preserve numeric EPOC status codes. Operation acknowledgement
is not a guarantee of persistence through power loss.

* `drives`, `drive-info`, `ls`, `stat`: drive letters, volume/capacity metadata,
  paged directory entries, file size, raw EPOC attributes, UID tuple and raw
  EPOC modification time in microseconds. Timestamps are deliberately not
  converted to local wall time.
* `upload`: binary streaming in 2,000-byte protocol writes to an exclusively
  created sibling temporary file. Flush and close must succeed. The temporary
  file is downloaded and its size and SHA-256 compared with the streamed input,
  then renamed to the destination with no replacement. An existing target,
  including a race at publication, is an error. There is deliberately **no
  remote overwrite option**; move or delete an old file explicitly.
* `download`: binary streaming to a temporary file in the local destination
  directory. Received length must match device metadata, and metadata must be
  unchanged afterwards. The flushed file is published without replacing an
  existing target (including a race). `download --overwrite` explicitly permits
  atomic local replacement after the checks. The reported SHA-256 is of the
  received bytes; unlike upload, it is not compared with an independent remote
  hash. Remote changes that preserve size and metadata cannot be detected.
* `mkdir` uses the device's create-all-parents operation. `rename` is the
  device's no-replacement rename, not copy-and-delete. `delete` removes a file;
  `rmdir` removes an empty directory, never recursively.

Use absolute device paths, e.g. `'C:\Documents\file'` or `C:/Documents/file`.
Quote shell backslashes. This release intentionally limits remote names to
CP1252, paths to 255 encoded bytes, and uploads to 2 GiB minus one byte.
Wildcards and relative/parent-traversing paths are rejected. Directory listing
is collected in memory; file payload transfers are streamed.

Framed TCP I/O handles fragmented headers/bodies and short sends. Frames are
bounded to 16,384 bytes. RFSV32 response type, sequence and status are checked.
There is **no automatic reconnection or replay** after a transport failure:
replaying a mutation could corrupt files. Errors may leave an explicitly named
remote staging file; inspect and remove it manually after reconnecting.
A disconnect during rename has an uncertain outcome, never reported as success.
Interrupted downloads remove their local temporary files. There is no resume,
recursive copy, recursive removal, attribute/time editing, or native (ncpd-free) serial backend.

## Optional MBM image conversion

EPOC multi-bitmap (`.mbm`) files can be converted in both directions. This needs
Pillow, which is the only optional dependency:

```sh
python -m pip install '.[image]'        # or: python -m pip install 'Pillow>=10,<13'
```

```sh
# Psion -> computer: download an MBM and write one PNG per bitmap section
python -m psionlink mbm-download 'C:\Documents\pics.mbm' ./pics.png
# Computer -> Psion: encode images (one section each) and upload one MBM
python -m psionlink mbm-upload ./a.png ./b.jpg 'C:\Documents\pics.mbm' --mode color12
# Local only, no device
python -m psionlink mbm-info ./pics.mbm
python -m psionlink mbm-decode ./pics.mbm ./pics.png
python -m psionlink mbm-encode ./a.png ./b.jpg -o ./pics.mbm --mode gray4 --dither-level 50
```

Plain `upload` and `download` **never convert**, and they work without Pillow.
Without Pillow, the conversion commands fail with an install hint before
contacting the device.

* **Sections.** An MBM can hold several bitmaps, numbered from 0.
  * Decoding writes every section. One section is written to exactly the
    destination name. Several sections become `NAME-0.EXT`, `NAME-1.EXT`, and so
    on.
  * `--bitmap INDEX` writes only that section.
  * `mbm-info` lists each section's size, depth, color flag and compression.
  * Encoding makes one section per input file, in argument order.
* **Modes.** `--mode` is required for encoding: `gray1`, `gray2`, `gray4`,
  `gray8`, `color4`, `color8`, `color12`, `color16` or `color24`.
  * Encoding reduces colors, so it is lossy except where the source already
    fits the target depth. `color24` is pixel-exact.
  * Dithering defaults to 100 and can be reduced to 0 with `--dither-level`.
  * Transparency is matted onto `--background` (default `ffffff`).
  * Choose a depth your device and application support. For example, 24-bit
    color is not displayable on a Series 5.
* **Inputs.** Any still image Pillow can read is accepted. Multi-frame inputs
  (animated GIF, multi-page TIFF) are rejected rather than silently truncated;
  export each frame to its own file.
* **Outputs.** The image format comes from the destination extension, or from
  `--format` (any format Pillow can write).
  * Decoded bitmaps are RGB.
  * File-store MBMs (as created by bmconv) and ROM MBMs can be decoded.
    Compressions supported are RLE8 and EPOC 12/16/24-bit RLE.
  * Encoding writes uncompressed sections, except `color12`, which uses
    EPOC's RLE12 compression.
* **Integrity.**
  * Every encoded MBM is decoded again and checked against the source
    dimensions and mode before it is written or uploaded.
  * Uploads then use the normal staging read-back SHA-256 and no-replacement
    rename.
  * A downloaded MBM must pass the normal size and metadata checks and decode
    completely before any image is written.
  * Each image is written to a temporary file and reloaded before it is
    published. For PNG, BMP, TIFF, PPM and TGA, the pixels are compared.
  * Existing local outputs are refused before anything is written, unless
    `--overwrite` is given. Remote MBMs are never replaced.
  * Decoding detects structural corruption, such as a bad header, a truncated
    file, or offsets outside the file. RFSV has no end-to-end checksum, so a
    same-length change to pixel bytes in transit relies on the serial link's
    own CRC.
  * MBM inputs are limited to 64 MiB and are converted in memory.
* **Not supported.** Other EPOC document or image formats, palette/colour-table
  editing, and image adjustment options (resize, gamma and so on) from the
  upstream library. The desktop GUI (below) uses the same conversion code.

The converter is the unmodified `Tools/mbmconv.py` from
[zxosg/epoc-image-tools](https://github.com/zxosg/epoc-image-tools)
(MIT, Copyright (c) 2026 zxosg), vendored at commit
`750e92b895b619f930b7bb3ab2c63fb78f8ae7f4` in `psionlink/_vendor/`. See
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Serial ports and baud rate

The protocol still goes through ncpd. Choosing a serial port makes Psion Link
start its **own** ncpd as `ncpd -d -s PORT [-b BAUD] -p 127.0.0.1:FREEPORT`
(argument list, no shell, loopback only), wait until ncpd reports a linked
`Series 5` device, and stop that process on disconnect or exit. It never stops
an ncpd it did not start; an ncpd you run yourself is used through the
"existing ncpd" host:port mode as before. If ncpd exits (for example
permission denied or an I/O error on the adapter), its output is shown.

```sh
python -m psionlink ports                                 # JSON: detected ports, ncpd, backend
python -m psionlink --serial /dev/ttyUSB0 --baud 115200 device
python -m psionlink --serial /dev/ttyUSB0 --baud 115200 ls 'C:\'
python -m psionlink --serial /dev/cu.usbserial-1410 --baud 57600 drives   # macOS
python -m psionlink --serial /dev/ttyUSB0 --ncpd /opt/plptools/sbin/ncpd drives
```

Baud rates: 115200 (default), 57600, 38400, 19200, 9600, or `auto` (ncpd cycles
115200/57600/38400/19200). **The rate must match the Psion's Remote Link
setting.** Port lists come from pyserial when installed (`pip install
'.[serial]'`), otherwise from a device-name scan on Linux/macOS (or the
registry on Windows); any port can also be typed by hand. Listing a port does
not mean a Psion is on it.

| OS | Ports offered | Serial connection |
|---|---|---|
| Linux | `/dev/ttyUSB*`, `/dev/ttyACM*` (shown by `/dev/serial/by-id` name) | managed ncpd; your user needs the port's group (`dialout` or `uucp`); see "Installation" |
| macOS | `/dev/cu.usbserial*`, `/dev/cu.usbmodem*`, `/dev/tty.usbserial*` | managed ncpd (build PLPtools from source; prefer the `cu.*` device) |
| FreeBSD, OpenBSD, NetBSD | `/dev/cuaU*`, `/dev/dtyU*` | managed ncpd if you build PLPtools (untested on BSD); `dialer` group |
| Windows | `COM1`, `COM2`, … | **not available**: PLPtools ncpd does not run on Windows and Psion Link has no native PLP/NCP serial backend yet. The port and baud UI is shown, but connecting explains this. Workaround: run ncpd in WSL2 with the adapter attached via usbipd-win (or on another machine) and use host:port mode |

The GUIs remember the last connection (mode, host/port, port, baud) in
`~/.config/psionlink/connection.json` (Linux), `~/Library/Application
Support/psionlink/connection.json` (macOS) or `%APPDATA%\psionlink\connection.json`
(Windows). Command-line options override it. The CLI neither reads nor saves this file.
Neither GUI opens a serial port until you press Connect (GUI) or F2/Shift+F9
(commander).

**Linux adapter renumbering.** USB serial adapters often come back as a
different `ttyUSBn` after a replug. On Linux, Psion Link lists, saves and
connects through the stable `/dev/serial/by-id/...` name when one exists and
shows the device it currently maps to (for example
`usb-1a86_USB2.0-Ser_-if00-port0 → /dev/ttyUSB1`). If the saved port is gone
and exactly one adapter is detected, that adapter is selected and you are told
so. If several adapters are detected, you are asked to choose one. The "does
not exist" error lists the ports detected at that moment. macOS keeps its
`/dev/cu.*` names.

**Starting and stopping the link.** The toolbar connection form (GUI) and the
Shift+F9 dialog (commander) have **Start link** and **Stop link** buttons,
separate from Connect/Disconnect. Start launches Psion Link's own ncpd on the
chosen port and baud, the same thing `--serial … device` does implicitly.
Connect starts the link itself if it is not running. Stop disconnects first,
then stops only the ncpd Psion Link started. The status line shows the link
state:

* *stopped*
* *starting*
* *running*, with the device (e.g. "Series 5 detected"), the pid, the actual
  port and the baud rate
* *failed*, with ncpd's error

If an ncpd that Psion Link did not start is already running, the form shows it
with a **Use it** button that switches to Existing ncpd (host:port) mode.
Psion Link never stops that ncpd, and Start refuses a port it already holds.
While a transfer runs, Start, Stop, Connect and the port, baud and mode
choices are disabled. Quitting either GUI stops the managed link.

## Desktop GUI

```sh
python -m psionlink.gui                       # localhost:7501
python -m psionlink.gui --host 127.0.0.1 --port 7501 --timeout 30
python -m psionlink.gui --serial /dev/ttyUSB0 --baud 115200   # own ncpd; press Connect
psionlink-gui                                 # after pip install '.[image]'
```

Requires Tkinter; without it the GUI says so and exits. MBM conversion needs
Pillow (the `image` extra); without Pillow the file manager still works and
image actions are disabled with a hint. On-screen previews also need Pillow's
Tk support (`PIL.ImageTk`); without it, previews show the bitmap details and a
hint naming the Python in use, while conversion and saving images keep
working. Install steps per platform are in "Installation"; Help (F1) shows
which of these the running Python has.

The window offers:
* connect to an existing ncpd (host:port) or a serial port and baud rate
  (port list with ↻ refresh, or type a port), and disconnect, which stops
  Psion Link's own ncpd; choose a drive (with free/total space), browse folders
  (double-click, Up, Refresh, or type a path);
* upload files, download files (one file to a chosen name, several into a
  folder), new folder, rename, delete file, remove empty folder;
* **MBM images on the Psion**: preview a remote MBM (all sections, zoom,
  previous/next), save sections as images, download an MBM as images, and
  encode local images into one uploaded MBM (format, dither, background);
* local conversion without a device: open an MBM file, or convert images to
  an MBM file;
* **Deploy SIS files…**: the same file-only deployment as `install
  --files-only`. The plan and its limitation are shown and must be confirmed.
  It is not a native installation (see below).

It reuses the CLI's tested transfer, conversion and SIS code. Every device
operation runs on a worker thread with its own short ncpd connection, so the
window stays responsive; only one operation runs at a time. A progress bar and
status show bytes transferred, and errors appear in a dialog and the log
without closing the window. The same safety rules apply: nothing is
overwritten (on the Psion or locally), uploads are read back and verified, and
an interrupted transfer is reported as not completed.

Limitations: Cancel takes effect between transfer chunks; a cancelled upload
may leave its hidden staging file on the Psion, as reported. There is no
remote overwrite, drag and drop, recursive folder transfer, or
cut/copy/paste. Timestamps are shown as the device's local clock. MBM Studio's
resize/transform and batch folder export are not included. The GUI was
exercised on hardware read-only (connect, browse, MBM preview and local save);
its write actions are tested against the TCP device emulator only.

## Two-panel commander

A keyboard-driven alternative to the desktop GUI, in the style of Norton or
Total Commander. It is a separate program; the GUI above is unchanged.

```sh
python -m psionlink.commander                 # localhost:7501, left panel = cwd
python -m psionlink.commander --host 127.0.0.1 --port 7501 --timeout 30 --local ~/psion
python -m psionlink.commander --serial /dev/ttyUSB0 --baud 115200   # F2 connects
psionlink-commander                           # after pip install '.[image]'
```

The left panel shows the computer and the right panel a Psion drive. F9 or the
location box switches either panel between the computer and any Psion drive.
Each panel keeps its own folder, cursor and marked files. It uses the same
theme, fonts and layout as the desktop GUI: the active panel has a bold
▶ title and a selection-coloured cursor, while the inactive panel's cursor is
grey. Marked files are bold with a `*`. The bottom row of buttons mirrors the
function keys, and the progress bar, status line and Cancel button work as in
the desktop GUI. Only the two-panel layout and keyboard model follow Norton or
Total Commander.

| Key | Action |
|---|---|
| Tab / Shift+Tab | switch active panel |
| Up / Down, Home / End, PgUp / PgDn | move the cursor |
| Enter | open folder, or view file |
| Backspace | parent folder |
| Insert / Space | mark or unmark file (moves down) |
| F1 | help |
| F2 | refresh both panels |
| F3 | view: MBM sections or image (needs Pillow), otherwise text or hex |
| F5 | copy marked files (or the cursor file) to the other panel, raw bytes, after confirmation |
| Shift+F5 | copy with conversion: MBM to PNG (download) or images to one MBM (upload), with format and dither |
| F6 | move to the other panel's folder (same device only); across devices it is refused with the reason, and for a single item a rename in this panel is offered instead |
| Shift+F6 | rename in this panel |
| F7 | new folder |
| F8 / Delete | delete after confirmation; folders only when empty |
| F9 | choose computer or Psion drive for the active panel |
| Shift+F9 | connection: existing ncpd or serial port and baud; connect or disconnect |
| F10 | quit (asks first while an operation runs) |
| Esc | close a dialog, or cancel the running operation |

In the F3 viewer and the F1 help, text and hex scroll with Up/Down (one line),
PgUp/PgDn (one screen) and Home/End (start/end) as soon as the window opens;
for bitmaps, PgUp/PgDn (also Left/Right) show the previous/next section. Esc or
F3 closes the viewer and returns the keys to the panels. The desktop GUI's Help
(F1) window scrolls the same way and closes with Esc.

Mouse clicks, double-clicks and the wheel also work.

Rules and limitations:
* **F6 between the computer and the Psion never moves anything.** It shows
  why, and for a single item it offers a rename within the current panel
  instead (with several items it only shows the refusal). To move across
  devices, copy with F5, check, then delete the source with F8. F6 within one
  device is a no-replacement rename into the other panel's folder; if both
  panels show the same folder it likewise falls back to a rename prompt.
* Folders are never copied or deleted recursively. Selecting a folder for F5
  is refused with an explanation, and F8 removes only empty folders.
* Nothing is overwritten. Name clashes are refused before anything runs.
  Psion-to-Psion copy is not offered.
* Uploads are read back and verified. Local copies are verified by SHA-256 and
  published without clobbering.
* One device operation runs at a time on a worker thread. Esc cancels between
  transfer chunks.
* Remote files other than MBMs larger than 1 MiB are not previewed. Text
  preview shows the first 64 KiB.
* Shift+F5 converts one MBM per download; uploads take any number of local
  images into one MBM.

## Legacy SIS: deliberately limited file-only deployment

```sh
python -m psionlink install ./demo.sis --dry-run
python -m psionlink install ./demo.sis --files-only --drive C
```

`--dry-run` parses and shows the complete plan **without connecting**.
`--files-only` is required consent to **unmanaged file deployment**, not to a
native installer invocation. This can deploy the ordinary file payloads of a
supported legacy application package, with parent directory creation and
per-file upload read-back verification. A final result says `files-deployed`,
`native_installation: NOT performed`, and `registration: NOT performed`.
It does **not** establish that the application will run or is properly installed.

The intentionally narrow accepted subset is fresh, installer-version-100
pre-Unicode SIS (UID2 `0x1000006d`, UID3 `0x10000419`), one language, application
package type, options 0 or distributable-only, ordinary single-file records
with no special details, no dependencies or reserved extensions. `!:` destinations
use `--drive`; explicit drive letters are retained. The parser bounds-checks
offsets and payloads, rejects overlapping regions, unsafe paths and duplicate
or file/directory-conflicting targets, and verifies the interleaved UID checksum.
The **legacy package CRC16 and signatures are not verified**: only use packages
from trusted sources, verify a separately obtained package hash, and inspect
the dry-run plan. Successful read-back verifies transfer, not package trust.
SIS inputs are limited to 64 MiB, with payloads streamed from their file offsets.

Unsupported packages are rejected before device writes: Unicode/newer or
compressed formats, multiple languages/language-specific files, dependencies,
embedded SIS, conditions, executable installer records, text/dialog records,
null/delete records, upgrades/patches and non-application package types.
This tool does not check installed versions, resolve dependencies, execute
programs, stop applications, write native uninstall records, register an
installation, or offer uninstall. Use the Psion's native installer instead when
any of those behaviors matter; transferring a `.sis` with `upload` is also
possible, but transfer alone is not installation.

All file targets are checked for existing files before deployment begins, and
none are overwritten. Multi-file deployment is **not transactional**. A later
failure reports already verified files and leaves them in place; directories
and staging files can also remain. There is no automatic rollback.

## Validation and release boundary

```sh
python -m unittest discover -s tests -v
python -m compileall -q psionlink tests
```

Tests use standard-library unittest, synthetic byte-level fixtures, a fragmented
real socketpair exchange, a loopback TCP device emulator, and in-memory device
doubles. The emulator exercises the CLI's entire file lifecycle and SIS
file-only deployment through real TCP framing. Tests cover ncpd framing,
handshake, sequence/status validation, directory record alignment, wire layouts,
short/binary file I/O, flush/close failures, no-clobber publication, corrupt or
partial transfers, strict SIS parsing, dry-run isolation, partial deployment and
CLI error exits. They require neither ncpd nor Psion hardware.

`tests/test_images.py` covers MBM conversion:
* encode and decode in every mode;
* pixel-exact `color24` and `gray1` round trips;
* multi-section encoding, decoding and `--bitmap` selection;
* truncated or corrupt MBMs and multi-frame or unreadable inputs;
* no-clobber behavior and lossy output formats;
* conversion over the TCP emulator in both directions;
* missing Pillow, where conversion fails cleanly and raw transfers still work.

These tests are skipped when Pillow is absent. Run the suite with Pillow
installed to exercise them.

`tests/test_gui_backend.py` covers the Tk-free GUI layer (worker thread
ordering and errors, progress, cancellation semantics, SIS plan/deploy and MBM
operations over the emulator). `tests/test_gui_app.py` drives the real Tk
window with scripted dialogs against the emulator; it is skipped without
Tkinter or a display.

`tests/test_commander_core.py` covers the commander's Tk-free logic: the keymap,
panel cursor, marks and paths, operation planning and refusals, and execution
over the emulator. `tests/test_commander_app.py` drives the commander window
with key presses against the emulator. Like the GUI tests, it is skipped without
Tkinter or a display.

`tests/test_serial_link.py` covers port discovery per OS (mocked pyserial,
glob and registry), port and baud validation, the ncpd command line, readiness
and failure reporting with a mocked process, and a real child process standing
in for ncpd: the CLI `--serial` path starts and stops it while a separately
started "foreign" ncpd keeps running. `tests/test_connection_gui.py` checks
serial mode in both GUIs with a fake link manager and the Windows form.

### Live hardware results

Smoke-tested on one EPOC32 machine ("Series 5" per ncpd) via PLPtools ncpd
on `localhost:7501` over a USB serial adapter at 115200 baud, with no code
changes needed:

- `device`, `drives`, `drive-info` (internal, ROM and several removable
  drives; empty slots correctly report EPOC error -18 *not ready*), `ls` and
  `stat` work, so response sequence echo and the entry/drive-info layouts match.
- `download` of a 12408-byte ROM file (multi-chunk) produced a SHA-256 hash
  identical to a plpftp download of the same file. Local no-clobber refusal
  works.
- In a uniquely named scratch directory on `C:`, the following all worked:
  `mkdir`, `upload` (5162-byte binary fixture and a zero-byte file, with no
  staging file left over), `stat`, `ls`, a byte-identical `download` round
  trip, `rename`, `delete` and `rmdir`.
- Upload onto an existing name was refused before any write. The device itself
  refuses CREATE onto an existing file and RENAME onto an existing name
  (-11). It also refuses RMDIR on a non-empty directory (-14). The existing
  file stayed unchanged.
- `install --dry-run`, then `install --files-only` of a *synthetic* SIS whose
  targets were all inside the scratch directory, deployed and read-back
  verified both files. A second deployment was refused (no overwrite).
- MBM conversion was tested in both directions inside a fresh scratch directory
  on `C:`, using only synthetic images. No existing files were involved.
  - `mbm-upload` uploaded two images (24x16 and 10x20) as one two-section
    `color24` MBM of 1984 bytes. It also uploaded one 32x8 image as a `gray4`
    MBM of 196 bytes.
  - For both files, these SHA-256 hashes were identical:
    - the upload read-back;
    - the `mbm-download` hash;
    - a raw `download` of the same file;
    - a local `mbm-encode` of the same sources.
  - `mbm-download` wrote `NAME-0.png` and `NAME-1.png`, pixel-identical to the
    two sources. The gray4 PNG matched a local `mbm-decode`.
  - Both files and the scratch directory were then deleted. `stat` reported the
    directory as not found, and the root listing of `C:` was identical to its
    listing before the test.
  - Whether a given Psion application displays these MBMs was **not** checked.
- Cleanup was verified after testing. The root of `C:` had its original five
  entries, and a recursive listing of every non-ROM drive found no scratch
  directory, synthetic SIS files or staging (`pl*.tmp`) files.

**Still unverified:** other ROM revisions and devices; power-loss or
disconnect during a transfer; and any real SIS package. No actual application
installation or compatibility has been tested.

- Desktop GUI, read-only: connected through ncpd, listed drives and `C:`,
  previewed a device-made 640×540 8 bpp colour MBM and saved it locally (PNG
  identical to the CLI `mbm-download` output); the listing was unchanged
  afterwards. GUI write actions were not exercised on hardware.

Other image/document conversions are **not included**. Native serial
transport is a later stage, not a hidden capability of this release.

## Provenance and license

Optional MBM conversion uses vendored MIT-licensed code from zxosg/epoc-image-tools;
its license is kept in `psionlink/_vendor/LICENSE.epoc-image-tools` and
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Pillow is installed separately
under its own (MIT-CMU) license and is not vendored.

Psion Link's Python implementation is independently written and MIT licensed
(see [LICENSE](LICENSE)). It is not a translation of JPL or PLPtools and does
not include their source, binaries, or vendored dependencies. Protocol facts
(opcodes, byte order, field layouts and handshakes) were established from the
[PLPtools v1.0.26 primary source](https://github.com/plptools/plptools/tree/v1.0.26):
`lib/ppsocket.cc`, `ncpd/socketchan.cc`, `lib/rfsvfactory.cc`, `lib/rfsv.cc`,
`lib/rfsv32.{cc,h}`, `lib/plpdirent.{cc,h}` and `lib/sis*.{cpp,h}`.
PLPtools is a separately distributed GPL project, credited to its contributors
including Philip Proudman, Fritz Elfert, Matt J. Gumbley and Daniel Brahneborg.
Keep its own license obligations when redistributing it.

[Java Psion Link 2 alpha 5](https://sourceforge.net/projects/javapsionlink/files/javapsionlink/jpl2alpha5/jpl2alpha5-src.tar.gz/download)
was part of the project's historical research context; its source was not used
or translated for this implementation. The transport boundary
`FrameTransport` is replaceable; a future native serial implementation must
implement link/NCP channel negotiation in addition to this message interface.
