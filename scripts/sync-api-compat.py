#!/usr/bin/env python3
"""Deterministically embed scripts/api-compat-preload.js into docker-compose.portainer.yaml.

Compresses the preload script with gzip (mtime=0) + base64 and updates (or
verifies) the fixed FC-COMPAT-PRELOAD marker block inside api.command.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE = REPO_ROOT / "scripts" / "api-compat-preload.js"
DEFAULT_COMPOSE = REPO_ROOT / "docker-compose.portainer.yaml"

BEGIN_MARKER = "# BEGIN FC-COMPAT-PRELOAD"
END_MARKER = "# END FC-COMPAT-PRELOAD"

MARKER_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    + re.escape(BEGIN_MARKER)
    + r"\r?\n(?P<body>.*?)^(?P=indent)"
    + re.escape(END_MARKER)
    + r"[ \t]*$",
    re.MULTILINE | re.DOTALL,
)


def encode_source(raw: bytes) -> tuple[bytes, str]:
    gz = gzip.compress(raw, compresslevel=9, mtime=0)
    b64 = base64.b64encode(gz).decode("ascii")
    return gz, b64


def render_block(indent: str, b64: str) -> str:
    decode_cmd = (
        "node -e 'require(\"fs\").writeFileSync(\"/tmp/fc-compat.js\","
        "require(\"zlib\").gunzipSync(Buffer.from(process.argv[1],\"base64\")))'"
        f" -- '{b64}'"
    )
    return (
        f"{indent}{BEGIN_MARKER}\n"
        f"{indent}{decode_cmd}\n"
        f"{indent}{END_MARKER}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="Update compose marker block in place.")
    mode.add_argument("--check", action="store_true", help="Verify compose marker block matches source.")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="Path to api-compat-preload.js.")
    parser.add_argument("--compose", type=Path, default=DEFAULT_COMPOSE, help="Path to docker-compose.portainer.yaml.")
    args = parser.parse_args(argv)

    if not args.source.is_file():
        print(f"ERROR: source file not found: {args.source}", file=sys.stderr)
        return 2
    if not args.compose.is_file():
        print(f"ERROR: compose file not found: {args.compose}", file=sys.stderr)
        return 2

    raw = args.source.read_bytes()
    gz, b64 = encode_source(raw)
    digest = hashlib.sha256(raw).hexdigest()[:12]

    compose_text = args.compose.read_text(encoding="utf-8")
    matches = list(MARKER_RE.finditer(compose_text))
    if len(matches) != 1:
        print(
            f"ERROR: expected exactly 1 {BEGIN_MARKER} ... {END_MARKER} block in {args.compose}, found {len(matches)}",
            file=sys.stderr,
        )
        return 2

    match = matches[0]
    expected_block = render_block(match.group("indent"), b64)
    current_block = match.group(0).replace("\r\n", "\n")

    if args.check:
        if current_block == expected_block:
            print(
                f"OK: {args.compose.name} matches {args.source.name} "
                f"(sha256={digest}, raw={len(raw)}B, gz={len(gz)}B, b64={len(b64)}B)"
            )
            return 0
        print(
            f"DRIFT: {args.compose.name} FC-COMPAT-PRELOAD block is out of date with {args.source.name} "
            f"(sha256={digest}, expected b64={len(b64)}B). Run with --write.",
            file=sys.stderr,
        )
        return 1

    updated = compose_text[: match.start()] + expected_block + compose_text[match.end() :]
    if updated == compose_text:
        print(
            f"UNCHANGED: {args.compose.name} already matches {args.source.name} "
            f"(sha256={digest}, raw={len(raw)}B, gz={len(gz)}B, b64={len(b64)}B)"
        )
        return 0

    args.compose.write_text(updated, encoding="utf-8")
    print(
        f"UPDATED: {args.compose.name} from {args.source.name} "
        f"(sha256={digest}, raw={len(raw)}B, gz={len(gz)}B, b64={len(b64)}B)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
