"""Build the Teams app package that installs the interview bot.

    python3 scripts/teams_app_package.py --app-id <bot app ID> \
        --developer "Contoso" --website https://contoso.com \
        --privacy https://contoso.com/privacy --terms https://contoso.com/terms

Upload the zip under Teams > Apps > Manage your apps, or in the Teams admin
center for the whole organization. The same app ID always gives the same Teams
app, so raise --version to publish an update.
"""

from __future__ import annotations

import argparse
import json
import struct
import uuid
import zipfile
import zlib
from collections.abc import Callable
from pathlib import Path

SCHEMA = "1.19"
ACCENT = (0x2F, 0x5D, 0x62)
WHITE = (255, 255, 255)
Pixel = tuple[int, int, int, int]


def png(size: int, pixel: Callable[[float, float], Pixel]) -> bytes:
    """Draw a square RGBA image. `pixel` gets coordinates from 0 to 1."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(kind + data)
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    rows = b"".join(
        b"\0" + b"".join(bytes(pixel((x + 0.5) / size, (y + 0.5) / size)) for x in range(size))
        for y in range(size)
    )
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    body = chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body


def in_bubble(x: float, y: float, inset: float = 0.0) -> bool:
    """Tell whether a point is inside a speech bubble, shrunk by `inset`."""
    left, right, top, bottom = 0.2 + inset, 0.8 - inset, 0.24 + inset, 0.66 - inset
    radius = 0.12 - inset
    dx = max(left + radius - x, 0, x - right + radius)
    dy = max(top + radius - y, 0, y - bottom + radius)
    body = dx * dx + dy * dy <= radius * radius
    tail = inset == 0 and 0.32 <= x <= 0.48 and 0.6 <= y <= 0.8 - (x - 0.32)
    return body or tail


def color_icon(x: float, y: float) -> Pixel:
    """Draw a white bubble on the accent colour."""
    return (*(WHITE if in_bubble(x, y) else ACCENT), 255)


def outline_icon(x: float, y: float) -> Pixel:
    """Draw a white outline on a transparent background."""
    return (*WHITE, 255 if in_bubble(x, y) and not in_bubble(x, y, 0.07) else 0)


def manifest(args: argparse.Namespace) -> dict:
    """Describe an app that has only a one-to-one bot."""
    return {
        "$schema": f"https://developer.microsoft.com/json-schemas/teams/v{SCHEMA}/MicrosoftTeams.schema.json",
        "manifestVersion": SCHEMA,
        "version": args.version,
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"pyinterviewbot:{args.app_id}")),
        "developer": {
            "name": args.developer,
            "websiteUrl": args.website,
            "privacyUrl": args.privacy,
            "termsOfUseUrl": args.terms,
        },
        "name": {"short": args.name, "full": args.name},
        "description": {
            "short": "Take a text interview in Teams chat.",
            "full": (
                "Send the link code from your invitation to start. The interviewer is an AI. "
                "It asks for your consent first, and a person reviews the result."
            ),
        },
        "icons": {"color": "color.png", "outline": "outline.png"},
        "accentColor": "#{:02X}{:02X}{:02X}".format(*ACCENT),
        "bots": [{"botId": str(args.app_id), "scopes": ["personal"]}],
    }


def https_url(value: str) -> str:
    """Accept only https addresses, as Teams does."""
    if not value.startswith("https://"):
        raise argparse.ArgumentTypeError("must start with https://")
    return value


def short(limit: int) -> Callable[[str], str]:
    """Limit a name to the length Teams accepts."""

    def check(value: str) -> str:
        if not 1 <= len(value) <= limit:
            raise argparse.ArgumentTypeError(f"must have 1 to {limit} characters")
        return value

    return check


def build(argv: list[str] | None = None) -> Path:
    """Write the package and return its path."""
    parser = argparse.ArgumentParser(description="Build the Teams app package.")
    parser.add_argument("--app-id", type=uuid.UUID, required=True)
    parser.add_argument("--developer", type=short(32), required=True)
    parser.add_argument("--website", type=https_url, required=True)
    parser.add_argument("--privacy", type=https_url, required=True)
    parser.add_argument("--terms", type=https_url, required=True)
    parser.add_argument("--name", type=short(30), default="PyInterviewBot")
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--out", type=Path, default=Path("teams-app.zip"))
    args = parser.parse_args(argv)
    with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("manifest.json", json.dumps(manifest(args), indent=2))
        package.writestr("color.png", png(192, color_icon))
        package.writestr("outline.png", png(32, outline_icon))
    return args.out


if __name__ == "__main__":
    print(f"wrote {build()}")
