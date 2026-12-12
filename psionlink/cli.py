import argparse
import hashlib
import json
import sys

from . import __version__
from .errors import PsionError
from .rfsv32 import RFSV32
from .sis import SisPackage
from . import images, serial_link
from .transfers import download, read_verified, upload, upload_chunks
from .transport import NcpTransport


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Experimental EPOC32 file client via ncpd")
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--host", default="localhost")
    result.add_argument("--port", type=int, default=7501)
    result.add_argument("--timeout", type=float, default=20.0)
    result.add_argument("--serial", metavar="PORT",
                        help="start Psion Link's own ncpd on this serial port (COMn, "
                             "/dev/ttyUSB0, /dev/cu.usbserial-...) instead of using --host/--port")
    result.add_argument("--baud", default=serial_link.DEFAULT_BAUD,
                        choices=serial_link.BAUD_CHOICES,
                        help="serial speed for --serial; must match the Psion's Remote Link "
                             "setting (default 115200; auto lets ncpd cycle speeds)")
    result.add_argument("--ncpd", metavar="PATH", help="ncpd executable for --serial "
                                                       "(default: ncpd on PATH)")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("ports", help="list serial ports and the serial backend as JSON")
    commands.add_parser("device", help="discover the ncpd device protocol")
    commands.add_parser("drives", help="list available drive letters")
    drive = commands.add_parser("drive-info", help="drive metadata and free space")
    drive.add_argument("drive")
    for name in ("ls", "stat", "mkdir", "delete", "rmdir"):
        command = commands.add_parser(name)
        command.add_argument("path")
    rename = commands.add_parser("rename", help="rename without replacing an existing target")
    rename.add_argument("source")
    rename.add_argument("destination")
    for name in ("upload", "download"):
        command = commands.add_parser(name)
        command.add_argument("source")
        command.add_argument("destination")
        if name == "download":
            command.add_argument("--overwrite", action="store_true",
                                 help="atomically replace a local destination after transfer")
    add_image_commands(commands)
    install = commands.add_parser("install", help="restricted legacy SIS file-only deployment")
    install.add_argument("sis")
    install.add_argument("--drive", default="C")
    mode = install.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="validate and show plan without connecting")
    mode.add_argument("--files-only", action="store_true",
                      help="consent to unmanaged file deployment, NOT native installation")
    return result


def dither_level(value: str) -> int:
    level = int(value)
    if not 0 <= level <= 100:
        raise argparse.ArgumentTypeError("must be an integer from 0 to 100")
    return level


def background(value: str) -> tuple[int, int, int]:
    value = value.removeprefix("#")
    if len(value) != 6 or any(c not in "0123456789abcdefABCDEF" for c in value):
        raise argparse.ArgumentTypeError("must be six hex digits, e.g. ffffff")
    return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))


def add_image_commands(commands) -> None:
    """Optional conversion commands (need Pillow); raw transfers never convert."""
    def decode_options(command):
        command.add_argument("--bitmap", type=int, metavar="INDEX",
                             help="write only this 0-based bitmap section")
        command.add_argument("--format", dest="image_format",
                             help="Pillow output format (default: from extension, e.g. .png)")
        command.add_argument("--overwrite", action="store_true",
                             help="replace existing local images")

    def encode_options(command):
        command.add_argument("--mode", required=True, choices=images.MODES,
                             help="EPOC bitmap depth: gray1/2/4/8 or color4/8/12/16/24")
        command.add_argument("--dither-level", type=dither_level, default=100, metavar="0-100",
                             help="Floyd-Steinberg strength (default 100; 0 disables)")
        command.add_argument("--background", type=background, default=(255, 255, 255),
                             metavar="RRGGBB", help="matte for transparency (default ffffff)")

    pull = commands.add_parser(
        "mbm-download", help="Psion -> computer: download an MBM and write images")
    pull.add_argument("source", help="remote .mbm")
    pull.add_argument("destination", help="local image; multiple bitmaps become NAME-INDEX.EXT")
    decode_options(pull)
    push = commands.add_parser(
        "mbm-upload", help="computer -> Psion: encode images as one MBM and upload it")
    push.add_argument("sources", nargs="+", help="local images, one bitmap section each")
    push.add_argument("destination", help="remote .mbm (must not exist)")
    encode_options(push)
    decode_local = commands.add_parser("mbm-decode", help="local MBM -> images (no device)")
    decode_local.add_argument("source")
    decode_local.add_argument("destination")
    decode_options(decode_local)
    encode_local = commands.add_parser("mbm-encode", help="local images -> MBM (no device)")
    encode_local.add_argument("sources", nargs="+")
    encode_local.add_argument("-o", "--output", required=True)
    encode_local.add_argument("--overwrite", action="store_true")
    encode_options(encode_local)
    inspect = commands.add_parser("mbm-info", help="list bitmap sections of a local MBM")
    inspect.add_argument("source")


def read_local_mbm(path: str) -> bytes:
    with open(path, "rb") as stream:
        data = stream.read(images.MAX_MBM_BYTES + 1)
    if len(data) > images.MAX_MBM_BYTES:
        raise images.ConversionError(f"MBM is larger than {images.MAX_MBM_BYTES} bytes")
    return data


def local_image_command(args: argparse.Namespace) -> dict:
    if args.command == "mbm-info":
        return dict(images.info(read_local_mbm(args.source)), source=args.source)
    if args.command == "mbm-decode":
        images.output_format(args.destination, args.image_format)
        return dict(images.write_images(read_local_mbm(args.source), args.destination,
                                        bitmap=args.bitmap, image_format=args.image_format,
                                        overwrite=args.overwrite),
                    status="converted", source=args.source)
    data, conversion = images.encode(args.sources, args.mode, args.background,
                                     args.dither_level)
    images.write_mbm(data, args.output, args.overwrite)
    return dict(status="converted", destination=args.output, bytes=len(data),
                conversion=conversion)


def prepare_image_transfer(args: argparse.Namespace):
    """Do all local conversion work that can fail before touching the device."""
    if args.command == "mbm-download":
        images.output_format(args.destination, args.image_format)
        return None
    return images.encode(args.sources, args.mode, args.background, args.dither_level)


def image_transfer(args: argparse.Namespace, client: RFSV32, prepared) -> dict:
    if args.command == "mbm-upload":
        data, conversion = prepared
        result = upload_chunks(client, iter([data]), args.destination)
        return dict(result, conversion=conversion)
    data = read_verified(client, args.source, images.MAX_MBM_BYTES)
    result = images.write_images(data, args.destination, bitmap=args.bitmap,
                                 image_format=args.image_format, overwrite=args.overwrite)
    return dict(result, status="transferred-and-converted", source=args.source,
                mbm_bytes=len(data), mbm_sha256=hashlib.sha256(data).hexdigest())


def execute(args: argparse.Namespace, client: RFSV32) -> dict | list:
    if args.command == "drives":
        return client.drives()
    if args.command == "drive-info":
        return client.drive_info(args.drive)
    if args.command == "ls":
        return [entry.to_dict() for entry in client.listdir(args.path)]
    if args.command == "stat":
        return client.stat(args.path).to_dict()
    if args.command == "upload":
        return upload(client, args.source, args.destination)
    if args.command == "download":
        return download(client, args.source, args.destination, args.overwrite)
    if args.command == "rename":
        client.rename(args.source, args.destination)
    elif args.command in ("mkdir", "delete", "rmdir"):
        getattr(client, args.command)(args.path)
    else:
        raise PsionError(f"unknown command: {args.command}")
    return dict(status="device-acknowledged", operation=args.command)


LOCAL_COMMANDS = ("mbm-info", "mbm-decode", "mbm-encode")


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    transport = None
    link = None
    try:
        if args.command == "ports":
            print(json.dumps(serial_link.ports_report(), indent=2, ensure_ascii=True))
            return 0
        if args.serial and args.command not in LOCAL_COMMANDS and not getattr(args, "dry_run", 0):
            link = serial_link.LinkManager()
            endpoint = link.open(serial_link.ConnectionSettings(
                mode="serial", serial=args.serial, baud=args.baud, ncpd=args.ncpd or "",
                timeout=args.timeout), log=lambda text: print(text, file=sys.stderr))
            args.host, args.port = endpoint.host, endpoint.port
        if not 1 <= args.port <= 65535 or not 0 < args.timeout < float("inf"):
            raise PsionError("port must be 1..65535 and timeout must be positive and finite")
        if args.command == "install":
            with open(args.sis, "rb") as stream:
                package = SisPackage.read(stream, args.drive)
                if args.dry_run:
                    output = package.plan()
                else:
                    transport = NcpTransport.connect(args.host, args.port, args.timeout)
                    client = RFSV32(transport)
                    client.connect()
                    output = package.install_files(client, stream)
        elif args.command in ("mbm-info", "mbm-decode", "mbm-encode"):
            output = local_image_command(args)
        elif args.command in ("mbm-download", "mbm-upload"):
            prepared = prepare_image_transfer(args)
            transport = NcpTransport.connect(args.host, args.port, args.timeout)
            client = RFSV32(transport)
            client.connect()
            output = image_transfer(args, client, prepared)
        else:
            transport = NcpTransport.connect(args.host, args.port, args.timeout)
            client = RFSV32(transport)
            device = client.connect()
            output = (dict(device=device, endpoint=f"{args.host}:{args.port}",
                           **(dict(serial=args.serial, baud=args.baud) if args.serial else {}))
                      if args.command == "device" else execute(args, client))
        print(json.dumps(output, indent=2, ensure_ascii=True))
        return 0
    except (PsionError, OSError) as exc:
        print(f"psionlink: {exc}", file=sys.stderr)
        for note in getattr(exc, "__notes__", ()):
            print(f"  {note}", file=sys.stderr)
        return 1
    except KeyboardInterrupt as exc:
        print("psionlink: interrupted; operation may be partial; inspect device/staging files",
              file=sys.stderr)
        for note in getattr(exc, "__notes__", ()):
            print(f"  {note}", file=sys.stderr)
        return 130
    finally:
        if transport is not None:
            transport.close()
        if link is not None:
            link.close()
