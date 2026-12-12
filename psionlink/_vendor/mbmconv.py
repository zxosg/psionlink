#!/usr/bin/env python3
"""Convert common raster images into Psion EPOC multi-bitmap (MBM) files."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import math
import struct
import sys
from pathlib import Path
from typing import Iterable


class MbmError(Exception):
    """An input image cannot be converted to an MBM file."""


@dataclass(frozen=True)
class TransformOptions:
    resize: bool = False
    resize_mode: str = "dimensions"
    width: int = 320
    height: int = 240
    scale_percent: int = 100
    width_percent: int = 100
    height_percent: int = 100
    resize_width: bool = True
    resize_height: bool = True
    interpolation: str = "bilinear"
    gamma_enabled: bool = False
    gamma: float = 1.0
    brightness_enabled: bool = False
    brightness: int = 100
    contrast_enabled: bool = False
    contrast: int = 100
    sharpen_enabled: bool = False
    sharpen: int = 0
    soften_enabled: bool = False
    soften: int = 0


def transform_image(image, options: TransformOptions | None = None):
    """Apply optional image adjustments in a fixed order before quantization."""
    Image = _require_pillow()
    from PIL import ImageEnhance

    options = options or TransformOptions()
    result = image.convert("RGB")

    if options.resize:
        width, height = result.size
        if options.resize_mode == "selected":
            if options.resize_width and options.resize_height:
                target_size = (options.width, options.height)
            elif options.resize_width:
                target_size = (options.width, max(1, round(height * options.width / width)))
            elif options.resize_height:
                target_size = (max(1, round(width * options.height / height)), options.height)
            else:
                target_size = (width, height)
        elif options.resize_mode == "selected_percent":
            if ((options.resize_width and not 1 <= options.width_percent <= 1000) or
                    (options.resize_height and not 1 <= options.height_percent <= 1000)):
                raise MbmError("resize percentages must be from 1 to 1000")
            wp, hp = options.width_percent, options.height_percent
            if options.resize_width and not options.resize_height:
                hp = wp
            elif options.resize_height and not options.resize_width:
                wp = hp
            elif not options.resize_width and not options.resize_height:
                wp = hp = 100
            target_size = (max(1, round(width * wp / 100)), max(1, round(height * hp / 100)))
        elif options.resize_mode == "dimensions":
            target_size = (options.width, options.height)
        elif options.resize_mode == "width":
            target_size = (options.width, max(1, round(height * options.width / width)))
        elif options.resize_mode == "height":
            target_size = (max(1, round(width * options.height / height)), options.height)
        elif options.resize_mode == "percent":
            if not 1 <= options.scale_percent <= 1000:
                raise MbmError("resize percentage must be from 1 to 1000")
            target_size = (
                max(1, round(width * options.scale_percent / 100)),
                max(1, round(height * options.scale_percent / 100)),
            )
        else:
            raise MbmError(f"unsupported resize mode: {options.resize_mode}")
        if any(not 1 <= dimension <= 0xFFFF for dimension in target_size):
            raise MbmError(f"resized dimensions must be between 1 and 65535 pixels: {target_size[0]}x{target_size[1]}")
        if options.interpolation == "nearest":
            resampling = Image.Resampling.NEAREST
        elif options.interpolation == "bilinear":
            resampling = Image.Resampling.BILINEAR
        else:
            raise MbmError(f"unsupported resize interpolation: {options.interpolation}")
        result = result.resize(target_size, resample=resampling)

    if options.gamma_enabled:
        if not math.isfinite(options.gamma) or not 0.1 <= options.gamma <= 3.0:
            raise MbmError("gamma must be from 0.1 to 3.0")
        lookup = [round(255 * ((value / 255) ** (1 / options.gamma))) for value in range(256)]
        result = Image.merge("RGB", tuple(channel.point(lookup) for channel in result.split()))

    if options.brightness_enabled:
        if not 0 <= options.brightness <= 200:
            raise MbmError("brightness must be from 0 to 200 percent")
        result = ImageEnhance.Brightness(result).enhance(options.brightness / 100)
    if options.contrast_enabled:
        if not 0 <= options.contrast <= 200:
            raise MbmError("contrast must be from 0 to 200 percent")
        result = ImageEnhance.Contrast(result).enhance(options.contrast / 100)
    if options.sharpen_enabled:
        if not 0 <= options.sharpen <= 100:
            raise MbmError("sharpen must be from 0 to 100")
        result = ImageEnhance.Sharpness(result).enhance(1 + options.sharpen / 50)
    if options.soften_enabled:
        if not 0 <= options.soften <= 100:
            raise MbmError("soften must be from 0 to 100")
        result = ImageEnhance.Sharpness(result).enhance(1 - options.soften / 100)
    return result


MODES = {
    "gray1": (1, 0),
    "gray2": (2, 0),
    "gray4": (4, 0),
    "gray8": (8, 0),
    "color4": (4, 1),
    "color8": (8, 1),
    "color12": (12, 1),
    "color16": (16, 1),
    "color24": (24, 1),
}

COLOR16 = [
    (0, 0, 0), (85, 85, 85), (128, 0, 0), (128, 128, 0),
    (0, 128, 0), (255, 0, 0), (255, 255, 0), (0, 255, 0),
    (255, 0, 255), (0, 0, 255), (0, 255, 255), (128, 0, 128),
    (0, 0, 128), (0, 128, 128), (170, 170, 170), (255, 255, 255),
]
_SUPPLEMENTAL = [0x11, 0x22, 0x44, 0x55, 0x77]
COLOR256 = (
    [(v, v, v) for v in _SUPPLEMENTAL]
    + [(v, 0, 0) for v in _SUPPLEMENTAL]
    + [(0, v, 0) for v in _SUPPLEMENTAL]
    + [(0, 0, v) for v in _SUPPLEMENTAL]
    + [(0, 0, v) for v in (0x88, 0xAA, 0xBB, 0xDD, 0xEE)]
    + [(0, v, 0) for v in (0x88, 0xAA, 0xBB, 0xDD, 0xEE)]
    + [(v, 0, 0) for v in (0x88, 0xAA, 0xBB, 0xDD, 0xEE)]
    + [(v, v, v) for v in (0x88, 0xAA, 0xBB, 0xDD, 0xEE)]
)


def _color256() -> list[tuple[int, int, int]]:
    palette: list[tuple[int, int, int]] = []
    for index in range(256):
        if 108 <= index < 148:
            palette.append(COLOR256[index - 108])
            continue
        value = index if index < 108 else index - 40
        palette.append(((value % 6) * 51, ((value % 36) // 6) * 51,
                        (value // 36) * 51))
    return palette


def _require_pillow():
    try:
        from PIL import Image
    except ImportError as exc:
        raise MbmError(
            "Pillow is required to read source images. Install it with "
            "`python3 -m pip install -r Tools/requirements.txt`."
        ) from exc
    return Image


def _parse_background(value: str) -> tuple[int, int, int]:
    value = value.removeprefix("#")
    if len(value) != 6:
        raise argparse.ArgumentTypeError("background must be a six-digit RGB hex value, e.g. ffffff")
    try:
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("background must be a six-digit RGB hex value") from exc


def _load_rgb(path: Path, background: tuple[int, int, int]):
    Image = _require_pillow()
    try:
        with Image.open(path) as opened:
            frame = opened.convert("RGBA")
            base = Image.new("RGBA", frame.size, (*background, 255))
            return Image.alpha_composite(base, frame).convert("RGB")
    except (OSError, ValueError) as exc:
        raise MbmError(f"cannot read {path}: {exc}") from exc


def _dither_level(value: str) -> int:
    try:
        level = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("dither level must be an integer from 0 to 100") from exc
    if not 0 <= level <= 100:
        raise argparse.ArgumentTypeError("dither level must be from 0 to 100")
    return level


def _make_palette_image(palette: list[tuple[int, int, int]]):
    Image = _require_pillow()
    palette_image = Image.new("P", (1, 1))
    flat_palette = [channel for rgb in palette for channel in rgb]
    flat_palette.extend([0] * (768 - len(flat_palette)))
    palette_image.putpalette(flat_palette)
    return palette_image


def _quantize_with_strength(source, palette: list[tuple[int, int, int]], level: int) -> bytes:
    """Use Pillow's native quantizer, blending in full Floyd-Steinberg output."""
    Image = _require_pillow()
    palette_image = _make_palette_image(palette)
    no_dither = source.quantize(palette=palette_image, dither=Image.Dither.NONE)
    if level == 0:
        return no_dither.tobytes()
    full_dither = source.quantize(palette=palette_image, dither=Image.Dither.FLOYDSTEINBERG)
    if level == 100:
        return full_dither.tobytes()
    softened = Image.blend(source.convert("RGB"), full_dither.convert("RGB"), level / 100)
    return softened.quantize(palette=palette_image, dither=Image.Dither.NONE).tobytes()


def _quantize_channel(channel, levels: int, dither_level: int) -> list[int]:
    palette = [(round(index * 255 / levels),) * 3 for index in range(levels + 1)]
    return list(_quantize_with_strength(channel.convert("RGB"), palette, dither_level))


def _pixel_values(image, mode: str, dither_level: int) -> list[int] | list[tuple[int, int, int]]:
    bits, is_color = MODES[mode]
    if not is_color:
        levels = (1 << bits) - 1
        gray = image.convert("L").convert("RGB")
        palette = [(round(index * 255 / levels),) * 3 for index in range(levels + 1)]
        return list(_quantize_with_strength(gray, palette, dither_level))
    if bits == 4:
        return list(_quantize_with_strength(image, COLOR16, dither_level))
    if bits == 8:
        return list(_quantize_with_strength(image, _color256(), dither_level))
    if bits in (12, 16):
        quant_levels = (15, 15, 15) if bits == 12 else (31, 63, 31)
        red, green, blue = (
            _quantize_channel(channel, levels, dither_level)
            for channel, levels in zip(image.split(), quant_levels)
        )
        if bits == 12:
            return [(r << 8) | (g << 4) | b for r, g, b in zip(red, green, blue)]
        return [(r << 11) | (g << 5) | b for r, g, b in zip(red, green, blue)]
    raw = image.tobytes()
    return [tuple(raw[pos:pos + 3]) for pos in range(0, len(raw), 3)]


def _pack_low_depth(values: list[int], width: int, height: int, bits: int) -> bytes:
    stride = ((width * bits + 31) // 32) * 4
    output = bytearray(stride * height)
    mask = (1 << bits) - 1
    for y in range(height):
        for x in range(width):
            value = values[y * width + x] & mask
            bit = x * bits
            output[y * stride + bit // 8] |= value << (bit % 8)
    return bytes(output)


def _rle12(rows: Iterable[list[int]], width: int) -> bytes:
    """Encode RGB444 samples with EPOC's 4-bit-count RLE12 packets."""
    output = bytearray()
    for row in rows:
        padded = row + ([0] if width & 1 else [])
        i = 0
        while i < len(padded):
            value = padded[i]
            count = 1
            while i + count < len(padded) and padded[i + count] == value and count < 16:
                count += 1
            packet = ((count - 1) << 12) | value
            output.extend(struct.pack("<H", packet))
            i += count
    return bytes(output)


def _paint_section(image, mode: str, dither_level: int) -> bytes:
    bits, is_color = MODES[mode]
    width, height = image.size
    if not (1 <= width <= 0xFFFF and 1 <= height <= 0xFFFF):
        raise MbmError(f"image dimensions must be between 1 and 65535 pixels: {width}x{height}")

    values = _pixel_values(image, mode, dither_level)
    compression = 0
    if bits in (1, 2, 4):
        pixels = _pack_low_depth(values, width, height, bits)  # type: ignore[arg-type]
    elif bits == 8:
        pixels = _pack_low_depth(values, width, height, bits)  # type: ignore[arg-type]
    elif bits == 12:
        rows = (values[y * width:(y + 1) * width] for y in range(height))  # type: ignore[index]
        pixels = _rle12(rows, width)
        compression = 2
    elif bits == 16:
        stride = ((width * 16 + 31) // 32) * 4
        output = bytearray(stride * height)
        for y in range(height):
            row = values[y * width:(y + 1) * width]
            struct.pack_into(f"<{width}H", output, y * stride, *row)  # type: ignore[arg-type]
        pixels = bytes(output)
    elif bits == 24:
        stride = ((width * 24 + 95) // 96) * 12
        output = bytearray(stride * height)
        for y in range(height):
            row = values[y * width:(y + 1) * width]
            packed = bytes(channel for rgb in row for channel in rgb)  # type: ignore[union-attr]
            output[y * stride:y * stride + len(packed)] = packed
        pixels = bytes(output)
    else:  # pragma: no cover - MODES constrains the available depths.
        raise MbmError(f"unsupported depth: {bits}")

    section_size = 40 + len(pixels)
    header = bytearray(40)
    struct.pack_into("<I", header, 0, section_size)
    struct.pack_into("<I", header, 4, 40)
    struct.pack_into("<H", header, 8, width)
    struct.pack_into("<H", header, 12, height)
    struct.pack_into("<I", header, 24, bits)
    struct.pack_into("<I", header, 28, is_color)
    struct.pack_into("<I", header, 36, compression)
    return bytes(header) + pixels


def encode_mbm(paths: list[Path], mode: str,
               background: tuple[int, int, int] = (255, 255, 255),
               dither_level: int = 100) -> bytes:
    if not paths:
        raise MbmError("provide at least one input image")
    if not 0 <= dither_level <= 100:
        raise MbmError("dither level must be from 0 to 100")
    sections = [_paint_section(_load_rgb(path, background), mode, dither_level) for path in paths]

    return _assemble_mbm(sections)


def encode_mbm_images(images, mode: str, dither_level: int = 100) -> bytes:
    """Encode already-open Pillow images as MBM pages."""
    if not images:
        raise MbmError("provide at least one image")
    if mode not in MODES:
        raise MbmError(f"unsupported pixel mode: {mode}")
    if not 0 <= dither_level <= 100:
        raise MbmError("dither level must be from 0 to 100")
    sections = [_paint_section(image.convert("RGB"), mode, dither_level) for image in images]
    return _assemble_mbm(sections)


def _assemble_mbm(sections: list[bytes]) -> bytes:

    # EPOC MBM UID1/UID2 identify a multi-bitmap store. UID3 is null; the
    # standard checked-UID value is shared by existing EPOC MBM files.
    uid_header = struct.pack("<IIII", 0x10000037, 0x10000042, 0, 0x47396439)
    output = bytearray(uid_header + bytes(4))  # Reserve the jump-table offset.
    offsets: list[int] = []
    for section in sections:
        offsets.append(len(output))
        output.extend(section)
        while len(output) % 4:
            output.append(0)
    table_offset = len(output)
    output.extend(struct.pack("<I", len(offsets)))
    output.extend(struct.pack(f"<{len(offsets)}I", *offsets))
    struct.pack_into("<I", output, 16, table_offset)
    return bytes(output)


def _decode_rle(data: bytes, compression: int, bits: int) -> bytes:
    output = bytearray()
    pos = 0
    if compression == 1:
        while pos < len(data):
            control = data[pos]
            pos += 1
            if control <= 0x7F:
                if pos >= len(data):
                    raise MbmError("truncated MBM RLE8 data")
                output.extend([data[pos]] * (control + 1))
                pos += 1
            else:
                count = 256 - control
                if pos + count > len(data):
                    raise MbmError("truncated MBM RLE8 literal data")
                output.extend(data[pos:pos + count])
                pos += count
    elif compression == 2 and bits == 12:
        while pos + 1 < len(data):
            packet = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            count = ((packet >> 12) & 0xF) + 1
            rgb = bytes((((packet >> 8) & 0xF) * 17,
                         ((packet >> 4) & 0xF) * 17,
                         (packet & 0xF) * 17))
            output.extend(rgb * count)
        if pos != len(data):
            raise MbmError("truncated MBM RLE12 data")
    elif compression in (3, 4) and bits in (16, 24):
        bytes_per_pixel = bits // 8
        while pos < len(data):
            control = data[pos]
            pos += 1
            if control <= 0x7F:
                count = control + 1
                if pos + bytes_per_pixel > len(data):
                    raise MbmError("truncated MBM repeated-pixel data")
                pixel = data[pos:pos + bytes_per_pixel]
                pos += bytes_per_pixel
                output.extend(pixel * count)
            else:
                count = 256 - control
                size = count * bytes_per_pixel
                if pos + size > len(data):
                    raise MbmError("truncated MBM literal-pixel data")
                output.extend(data[pos:pos + size])
                pos += size
    else:
        raise MbmError(f"unsupported MBM compression {compression} for {bits} bpp")
    return bytes(output)


def _decode_section(
    data: bytes,
    offset: int,
    end_offset: int | None = None,
    pixel_offset_adjust: int = 0,
):
    Image = _require_pillow()
    limit = len(data) if end_offset is None else min(end_offset, len(data))
    if offset < 0 or offset + 40 > limit:
        raise MbmError("MBM bitmap offset is outside the file")
    section_size = struct.unpack_from("<I", data, offset)[0]
    if section_size < 40 or offset + section_size > limit:
        raise MbmError("invalid MBM paint section size")
    width = struct.unpack_from("<H", data, offset + 8)[0]
    height = struct.unpack_from("<H", data, offset + 12)[0]
    bits = struct.unpack_from("<I", data, offset + 24)[0]
    is_color = struct.unpack_from("<I", data, offset + 28)[0]
    compression = struct.unpack_from("<I", data, offset + 36)[0]
    if not width or not height:
        raise MbmError("MBM bitmap dimensions must be positive")
    if bits not in (1, 2, 4, 8, 12, 16, 24):
        raise MbmError(f"unsupported MBM pixel depth: {bits}")

    pixel_start = offset + 40 + pixel_offset_adjust
    pixel_end = offset + section_size + pixel_offset_adjust
    if pixel_start > limit or pixel_end > limit:
        raise MbmError("MBM bitmap pixel data is outside its record")
    pixels = data[pixel_start:pixel_end]
    if compression:
        pixels = _decode_rle(pixels, compression, bits)
    indexed_palette = (COLOR16 if bits == 4 else _color256()) if is_color and bits in (4, 8) else None

    def palette_value(index: int) -> tuple[int, int, int]:
        if not is_color:
            gray = round(index * 255 / ((1 << bits) - 1))
            return gray, gray, gray
        if indexed_palette is not None:
            return indexed_palette[index]
        raise MbmError(f"unexpected indexed EPOC color depth: {bits}")

    colors: list[tuple[int, int, int]] = []
    if bits in (1, 2, 4, 8):
        stride = ((width * bits + 31) // 32) * 4
        if len(pixels) < stride * height:
            raise MbmError("MBM bitmap pixel data is truncated")
        for y in range(height):
            row = pixels[y * stride:(y + 1) * stride]
            for x in range(width):
                bit = x * bits
                index = (row[bit // 8] >> (bit % 8)) & ((1 << bits) - 1)
                colors.append(palette_value(index))
    elif bits == 12:
        stride = width * 3 + (3 if width & 1 else 0)
        if len(pixels) < stride * height:
            raise MbmError("MBM 12-bit bitmap pixel data is truncated")
        for y in range(height):
            row = pixels[y * stride:y * stride + width * 3]
            colors.extend(tuple(row[pos:pos + 3]) for pos in range(0, len(row), 3))
    elif bits == 16:
        stride = ((width * 16 + 31) // 32) * 4
        if len(pixels) < stride * height:
            raise MbmError("MBM 16-bit bitmap pixel data is truncated")
        for y in range(height):
            for x in range(width):
                value = struct.unpack_from("<H", pixels, y * stride + x * 2)[0]
                r, g, b = (value >> 11) & 31, (value >> 5) & 63, value & 31
                colors.append((round(r * 255 / 31), round(g * 255 / 63), round(b * 255 / 31)))
    else:  # 24 bpp
        stride = ((width * 24 + 95) // 96) * 12
        if len(pixels) < stride * height:
            raise MbmError("MBM 24-bit bitmap pixel data is truncated")
        for y in range(height):
            row = pixels[y * stride:y * stride + width * 3]
            colors.extend(tuple(row[pos:pos + 3]) for pos in range(0, len(row), 3))

    image = Image.new("RGB", (width, height))
    image.putdata(colors)
    return image, {"width": width, "height": height, "bits": bits,
                   "color": bool(is_color), "compression": compression}


def decode_mbm(data: bytes):
    """Decode supported EPOC MBM bitmap pages into Pillow RGB images."""
    if len(data) < 8:
        raise MbmError("file is too short to be an EPOC MBM")
    uid1, uid2 = struct.unpack_from("<II", data)
    if uid1 == 0x10000041:
        # ROM MBMs store a count and an offset table immediately after the
        # file UID. Each offset points to a ROM bitmap wrapper (UID 0x10000040)
        # followed 20 bytes later by the usual Paint Data Section.
        count = uid2
        table_end = 8 + count * 4
        if count == 0 or count > 10000 or table_end > len(data):
            raise MbmError("invalid ROM MBM bitmap count or offset table")
        offsets = struct.unpack_from(f"<{count}I", data, 8)
        if offsets[0] < table_end or any(a >= b for a, b in zip(offsets, offsets[1:])):
            raise MbmError("invalid ROM MBM bitmap offsets")

        pages = []
        for index, offset in enumerate(offsets):
            item_end = offsets[index + 1] if index + 1 < count else len(data)
            if offset < table_end or offset + 20 > item_end:
                raise MbmError("ROM MBM bitmap offset is outside the file")
            if struct.unpack_from("<I", data, offset)[0] != 0x10000040:
                raise MbmError("unrecognized ROM MBM bitmap wrapper")
            # ROM MBM records place the pixel payload eight bytes past the
            # file-store PDS data position; those bytes are included in the
            # ROM record extent after the declared PDS size.
            pages.append(_decode_section(data, offset + 20, item_end, pixel_offset_adjust=8))
        return pages

    if uid1 != 0x10000037 or uid2 not in (0x10000042, 0x1000008A):
        raise MbmError("file does not have a recognized EPOC MBM header")
    if len(data) < 20:
        raise MbmError("file is too short to contain an MBM jump table")
    table_offset = struct.unpack_from("<I", data, 16)[0]
    if table_offset < 20 or table_offset + 4 > len(data):
        raise MbmError("MBM jump table is outside the file")
    count = struct.unpack_from("<I", data, table_offset)[0]
    if count == 0 or count > 10000 or table_offset + 4 + count * 4 > len(data):
        raise MbmError("invalid MBM bitmap count or jump table")
    offsets = struct.unpack_from(f"<{count}I", data, table_offset + 4)
    if any(offset < 20 for offset in offsets):
        raise MbmError("MBM bitmap offset is outside the file")
    return [_decode_section(data, offset) for offset in offsets]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert PNG, JPEG, BMP, GIF, and other Pillow-readable images to Psion EPOC MBM."
    )
    parser.add_argument("images", nargs="+", type=Path, help="source images; one bitmap is added per file")
    parser.add_argument("-o", "--output", required=True, type=Path, help="output .mbm path")
    parser.add_argument("--mode", required=True, choices=MODES,
                        help="target pixel mode: gray1/2/4/8 or color4/8/12/16/24")
    parser.add_argument("--background", type=_parse_background, default=(255, 255, 255), metavar="RRGGBB",
                        help="matte for transparent input pixels (default: ffffff)")
    parser.add_argument("--dither-level", type=_dither_level, default=100, metavar="0-100",
                        help="Floyd-Steinberg strength, including grayscale/black-white (default: 100; 0 disables it)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = encode_mbm(args.images, args.mode, args.background, args.dither_level)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(payload)
    except (MbmError, OSError, struct.error) as exc:
        print(f"mbmconv: error: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {args.output} ({len(args.images)} bitmap(s), {args.mode}, {len(payload)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
