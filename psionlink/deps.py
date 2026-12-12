"""Optional dependency checks and short, OS-neutral messages about them.

Runtime messages say what is missing and for which interpreter; how to install
it on each platform is in README → Installation (and summarised in F1 help).
"""

from __future__ import annotations

import importlib
import shutil
import sys

SEE_README = "See README → Installation."
SEE_HELP = "See README → Installation or the F1 help."


def interpreter() -> str:
    return sys.executable or "this Python"


def missing_pillow() -> str:
    return (f"Pillow is not installed for {interpreter()}, so MBM/image conversion is "
            f"unavailable (optional 'image' extra). {SEE_HELP}")


def missing_imagetk(exc: BaseException | None = None) -> str:
    detail = f": {exc}" if exc else ""
    return (f"Image previews are unavailable: Pillow for {interpreter()} has no Tk image "
            f"support (PIL.ImageTk{detail}). Conversion and saving still work. {SEE_HELP}")


def missing_tkinter(program: str) -> str:
    return (f"{program}: Tkinter (Tk) is not available for {interpreter()}, so the window "
            f"cannot open. Use the CLI, or install Tk support. {SEE_HELP}")


def missing_ncpd() -> str:
    return (f"ncpd (PLPtools) was not found on PATH (Psion Link is running on "
            f"{interpreter()}), so serial connections are unavailable; install PLPtools "
            f"or give the full path to ncpd. {SEE_HELP}")


def _importable(name: str) -> tuple[bool, str]:
    try:
        module = importlib.import_module(name)
    except Exception as exc:  # noqa: BLE001 - any failure means "not usable"
        return False, f"missing ({type(exc).__name__})"
    return True, str(getattr(module, "__version__", getattr(module, "TkVersion", "")) or "ok")


def dependency_status(which=shutil.which) -> list[tuple[str, bool, str]]:
    """(component, available, detail) for the help screens."""
    rows = [("Python", True, f"{sys.version.split()[0]} at {interpreter()}")]
    for label, module, purpose in (
            ("Tkinter (Tk)", "tkinter", "needed by the GUI and Commander"),
            ("Pillow", "PIL.Image", "MBM/image conversion ('image' extra)"),
            ("Pillow Tk support", "PIL.ImageTk", "on-screen image previews"),
            ("pyserial", "serial", "serial port discovery ('serial' extra; optional)")):
        ok, detail = _importable(module)
        if module == "PIL.Image" and ok:
            detail = _importable("PIL")[1]
        rows.append((label, ok, f"{detail} — {purpose}"))
    ncpd = which("ncpd")
    rows.append(("ncpd (PLPtools)", bool(ncpd),
                 f"{ncpd or 'not on PATH'} — needed for serial connections (not on Windows)"))
    return rows


def dependency_text(which=shutil.which) -> str:
    lines = ["Dependencies for this Python:"]
    for label, ok, detail in dependency_status(which):
        lines.append(f"  [{'ok' if ok else '--'}] {label}: {detail}")
    lines.append("")
    lines.append("Only the CLI's plain transfers are required; the rest is optional.")
    lines.append("Per-platform install steps (Windows, macOS, Linux, BSD) and a "
                 "troubleshooting table are in README → Installation.")
    return "\n".join(lines)
