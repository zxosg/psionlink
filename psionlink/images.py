"""Optional MBM <-> raster conversion using the vendored epoc-image-tools mbmconv.

Pillow is imported only when a conversion is requested, so plain transfers keep
working without it.  Every encoded MBM is decoded again before it is written or
uploaded, and every written image is reloaded before it is reported.
"""

import os
from pathlib import Path
import struct

from .errors import PsionError
from .transfers import publish_local, write_local_temporary
from ._vendor import mbmconv

MODES = tuple(mbmconv.MODES)
MAX_MBM_BYTES = 64 * 1024 * 1024
LOSSLESS_FORMATS = {"PNG", "BMP", "TIFF", "PPM", "TGA"}
INSTALL_HINT = ("install the optional 'image' extra, e.g. python -m pip install "
                "'psionlink[image]' (see README → Installation)")


class ConversionError(PsionError):
    """An image or MBM could not be converted safely."""


def require_pillow():
    try:
        from PIL import Image
    except ImportError:
        raise ConversionError(f"image conversion requires Pillow; {INSTALL_HINT}") from None
    return Image


def _pillow_errors(Image) -> tuple:
    return (mbmconv.MbmError, struct.error, ValueError, OSError, Image.DecompressionBombError)


def output_format(destination: str | Path, image_format: str | None = None) -> str:
    """Resolve the Pillow writer before any device access or decoding."""
    Image = require_pillow()
    Image.init()
    if image_format:
        name = image_format.upper()
        if name not in Image.SAVE:
            raise ConversionError(f"Pillow cannot write image format {image_format!r}")
        return name
    name = Image.registered_extensions().get(Path(destination).suffix.lower())
    if name is None or name not in Image.SAVE:
        raise ConversionError(
            f"cannot infer a writable image format from {destination!s}; use --format")
    return name


def decode(data: bytes) -> list[tuple[object, dict]]:
    """Decode every bitmap section; reject the whole MBM if any section is bad."""
    Image = require_pillow()
    try:
        pages = mbmconv.decode_mbm(data)
    except _pillow_errors(Image) as exc:
        raise ConversionError(f"not a valid supported MBM: {exc}") from exc
    return [(image, dict(info, index=index)) for index, (image, info) in enumerate(pages)]


def info(data: bytes) -> dict:
    sections = [section for _, section in decode(data)]
    return dict(bytes=len(data), bitmaps=len(sections), sections=sections)


def output_paths(destination: Path, count: int, bitmap: int | None) -> list[tuple[int, Path]]:
    """One file per section: DEST when there is one, else STEM-INDEX.SUFFIX."""
    if bitmap is not None:
        if not 0 <= bitmap < count:
            raise ConversionError(f"bitmap index {bitmap} out of range; MBM has {count} bitmap(s)")
        return [(bitmap, destination)]
    if count == 1:
        return [(0, destination)]
    return [(index, destination.with_name(f"{destination.stem}-{index}{destination.suffix}"))
            for index in range(count)]


def _write_image(image, directory: Path, image_format: str) -> tuple[Path, str]:
    Image = require_pillow()
    temporary = write_local_temporary(
        directory, lambda stream: image.save(stream, format=image_format))
    try:
        with Image.open(temporary) as reloaded:
            reloaded.load()
            if reloaded.size != image.size:
                raise ConversionError("written image dimensions do not match the bitmap")
            if image_format in LOSSLESS_FORMATS:
                if reloaded.convert("RGB").tobytes() != image.convert("RGB").tobytes():
                    raise ConversionError("written image pixels do not match the bitmap")
                return temporary, "reloaded; pixels identical to decoded bitmap"
        return temporary, "reloaded; dimensions match (lossy format, pixels not compared)"
    except BaseException as exc:
        temporary.unlink()
        if isinstance(exc, _pillow_errors(Image)) and not isinstance(exc, ConversionError):
            raise ConversionError(f"cannot write {image_format} image: {exc}") from exc
        raise


def write_images(data: bytes, destination: str | Path, *, bitmap: int | None = None,
                 image_format: str | None = None, overwrite: bool = False) -> dict:
    destination = Path(destination)
    image_format = output_format(destination, image_format)
    pages = decode(data)
    targets = output_paths(destination, len(pages), bitmap)
    if not overwrite:
        existing = [str(path) for _, path in targets if os.path.lexists(path)]
        if existing:
            raise ConversionError(f"local destination exists: {', '.join(existing)}")
    staged = []
    try:
        for index, path in targets:
            image, section = pages[index]
            temporary, verification = _write_image(image, path.parent, image_format)
            staged.append((temporary, path, dict(section, path=str(path), format=image_format,
                                                 verification=verification)))
        published = []
        for temporary, path, section in staged:
            try:
                publish_local(temporary, path, overwrite)
            except OSError as exc:
                done = ", ".join(entry["path"] for entry in published) or "none"
                raise ConversionError(
                    f"writing images NOT completed: {exc}; already written: {done}") from exc
            published.append(section)
    finally:
        for temporary, _, _ in staged:
            if temporary.exists():
                temporary.unlink()
    return dict(bitmaps=len(pages), outputs=published)


def encode(paths: list[str | Path], mode: str, background=(255, 255, 255),
           dither_level: int = 100) -> tuple[bytes, dict]:
    """Encode one MBM section per still image, then decode it again to verify."""
    Image = require_pillow()
    if mode not in MODES:
        raise ConversionError(f"unsupported MBM mode {mode!r}; choose one of {', '.join(MODES)}")
    if not paths:
        raise ConversionError("provide at least one source image")
    sizes = []
    try:
        for path in paths:
            with Image.open(path) as image:
                if getattr(image, "n_frames", 1) != 1:
                    raise ConversionError(
                        f"{path}: multi-frame images are not supported; "
                        "export each frame to its own file")
                sizes.append(image.size)
        data = mbmconv.encode_mbm([Path(path) for path in paths], mode, tuple(background),
                                  dither_level)
    except ConversionError:
        raise
    except _pillow_errors(Image) as exc:
        raise ConversionError(f"cannot encode MBM: {exc}") from exc
    sections = [section for _, section in decode(data)]
    bits, is_color = mbmconv.MODES[mode]
    if [(s["width"], s["height"], s["bits"], s["color"]) for s in sections] != [
            (*size, bits, bool(is_color)) for size in sizes]:
        raise ConversionError("encoded MBM does not decode to the source dimensions and mode")
    return data, dict(mode=mode, bitmaps=len(sections), sections=sections,
                      sources=[str(path) for path in paths], dither_level=dither_level,
                      verification="encoded MBM decoded again; sections match sources")


def write_mbm(data: bytes, destination: str | Path, overwrite: bool = False) -> None:
    destination = Path(destination)
    if not overwrite and os.path.lexists(destination):
        raise ConversionError(f"local destination exists: {destination}")
    temporary = write_local_temporary(destination.parent, lambda stream: stream.write(data))
    try:
        if Path(temporary).read_bytes() != data:
            raise ConversionError("written MBM does not match the encoded bytes")
        publish_local(temporary, destination, overwrite)
    finally:
        if temporary.exists():
            temporary.unlink()
