#!/usr/bin/env python3
"""Check Git inputs and release archives locally. Never print raw matches."""
from __future__ import annotations

import argparse
import pathlib
import re
import stat
import struct
import subprocess
import tarfile
import zlib
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 2 * 1024 * 1024
PATTERNS = (
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----", rb"gh[pousr]_[A-Za-z0-9]{30,}",
    rb"github_pat_[A-Za-z0-9_]{40,}", rb"AKIA[A-Z0-9]{16}", rb"\bsk-(?:ant-)?[A-Za-z0-9_-]{32,}",
    rb"(?i)(?:\b|(?<=/bot))[0-9]{6,15}:[A-Za-z0-9_-]{30,}", rb"https?://[^/\s:@\[\]{}]+:[^/\s@{}]{8,}@",
    rb"(?im)^\s*(?:CODEX_DEPLOY_(?:MASTER_KEY|TOKEN_PEPPER)|TELEGRAM_BOT_TOKEN|(?:CODEX_TG|ANTHROPIC|OPENAI)_API_KEY)\s*=\s*['\"]?[A-Za-z0-9_+/=:.-]{24,}",
)
BLOCKED = {'keys', 'data', 'logs', 'backups', 'releases', 'node_modules', 'artifacts', 'sessions', 'uploads',
           '.venv', '__pycache__', '.pytest_cache', '.git', '.mypy_cache', '.ruff_cache', 'private'}
SUFFIXES = {'.db', '.pem', '.key', '.whl', '.log', '.ctgbackup', '.sqlite', '.sqlite3', '.pyc', '.pyo', '.pfx', '.p12'}


def clean_png(raw: bytes) -> bool:
    """Accept only bounded screenshots. No metadata chunks, concatenated files or hidden attachments."""
    if not raw.startswith(b'\x89PNG\r\n\x1a\n') or len(raw) > LIMIT:
        return False
    offset, expected = 8, 0
    data = bytearray()
    while offset + 12 <= len(raw):
        size, kind = struct.unpack_from('>I4s', raw, offset)
        end = offset + 12 + size
        if end > len(raw) or size > LIMIT:
            return False
        contents = raw[offset + 8:end - 4]
        if zlib.crc32(kind + contents) != int.from_bytes(raw[end - 4:end], 'big'):
            return False
        if kind == b'IHDR' and offset == 8 and size == 13:
            width, height, depth, color, comp, filt, interlace = struct.unpack('>IIBBBBB', contents)
            if not (0 < width <= 4096 and 0 < height <= 8192 and depth == 8 and color in (2, 6)):
                return False
            if comp or filt or interlace:
                return False
            expected = (width * (3 if color == 2 else 4) + 1) * height
            if expected > 40_000_000:
                return False
        elif not expected:
            return False
        elif kind == b'IDAT':
            data.extend(contents)
        elif kind == b'IEND' and not size and end == len(raw):
            inflater = zlib.decompressobj()
            try:
                pixels = inflater.decompress(data, expected + 1)
            except zlib.error:
                return False
            return len(pixels) == expected and inflater.eof and not inflater.unused_data and not inflater.unconsumed_tail
        elif (kind, contents) not in {(b'sRGB', b'\0'), (b'gAMA', struct.pack('>I', 45455))}:
            return False
        offset = end
    return False


def inspect_bytes(name: str, raw: bytes, *, archive: bool = False) -> list[str]:
    path = PurePosixPath(name.casefold())
    bad_name = bool(pathlib.PureWindowsPath(name).drive) or path.is_absolute() or '..' in path.parts or '\\' in name or any(ord(c) < 32 for c in name)
    blocked = (BLOCKED.intersection(path.parts) or path.name.startswith(('.env', '.coverage'))
               or path.suffix in SUFFIXES or path.name in {'auth.json', 'credentials.json', 'hosts.yml'})
    public = archive and name == 'config-template-public.pem' and re.fullmatch(
        rb'-----BEGIN PUBLIC KEY-----\n[A-Za-z0-9+/=]{60}\n-----END PUBLIC KEY-----\n?', raw,
    )
    errors: list[str] = []
    # A Git source archive has one versioned root directory. Apply the full
    # screenshot content checks there, just as we do in a checkout.
    document = path
    if archive and path.parts and re.fullmatch(r"codex-tg-deploy-[0-9]+[.][0-9]+[.][0-9]+", path.parts[0]):
        document = PurePosixPath(*path.parts[1:])
    if bad_name or (blocked and not public):
        errors.append('prohibited path')
    if len(raw) > LIMIT:
        errors.append('oversized file')
    elif document.suffix == '.png' and document.parts[:2] == ('docs', 'assets'):
        if not clean_png(raw):
            errors.append('unexpected PNG metadata, structure or size')
    elif b'\0' in raw:
        errors.append('binary file')
    if any(re.search(pattern, raw) for pattern in PATTERNS):
        errors.append('credential pattern')
    return errors


def git(*args: str) -> bytes:
    return subprocess.check_output(['git', *args], cwd=ROOT, stderr=subprocess.DEVNULL)


def git_files(staged: bool, untracked: bool = False) -> list[str]:
    cmd = ['diff', '--cached', '--name-only', '--diff-filter=ACMR', '-z'] if staged else ['ls-files', '-z']
    if untracked:
        cmd.extend(['--cached', '--others', '--exclude-standard'])
    return [item.decode('utf-8') for item in git(*cmd).split(b'\0') if item]


def entries(names: list[str], staged: bool) -> Iterator[tuple[str, bytes | None]]:
    for name in names:
        try:
            if staged:
                mode = git('ls-files', '-s', '--', name).split(b' ', 1)[0]
                data = git('show', ':' + name) if mode in (b'100644', b'100755') else None
            else:
                target = ROOT / name
                data = (target.read_bytes() if stat.S_ISREG(target.lstat().st_mode)
                        and target.resolve().is_relative_to(ROOT) and target.stat().st_size <= LIMIT else None)
        except (OSError, subprocess.CalledProcessError):
            data = None
        yield name, data


def members(archive: Path) -> Iterator[tuple[str, bytes | None]]:
    """Read members without extracting to disk or following links."""
    seen: set[str] = set()
    total = 0
    with tarfile.open(archive, mode='r|gz') as bundle:
        for member in bundle:
            path = pathlib.PurePosixPath(member.name)
            if (member.name in seen or pathlib.PureWindowsPath(member.name).drive or path.is_absolute() or '..' in path.parts or '\\' in member.name
                    or member.size > LIMIT or member.size < 0 or not (member.isfile() or member.isdir())):
                yield member.name, None
                return
            seen.add(member.name)
            total += member.size
            if total > 64 * 1024 * 1024 or len(seen) > 4096:
                yield 'archive', None
                return
            if member.isfile():
                stream = bundle.extractfile(member)
                yield member.name, stream.read(LIMIT + 1) if stream else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--tracked', action='store_true', help='Check every tracked working-tree file')
    modes.add_argument('--working', action='store_true', help='Include non-ignored untracked files')
    modes.add_argument('--staged', action='store_true', help='Check changes as they appear in the index')
    modes.add_argument('--archive', type=Path, help='Inspect a gzip tarball in memory')
    args = parser.parse_args()
    if args.archive:
        label = 'archive'
        items = members(args.archive)
    else:
        staged = args.staged or (not (args.tracked or args.working) and bool(git_files(True)))
        label = 'staged' if staged else 'working' if args.working else 'tracked'
        items = entries(git_files(staged, args.working), staged)
    count, failures = 0, 0
    try:
        for name, raw in items:
            count += 1
            issues = inspect_bytes(name, raw, archive=bool(args.archive)) if raw is not None else ['unsafe, oversized or unreadable']
            if issues:
                for rule in PATTERNS:
                    name = re.sub(rule, b'[redacted]', name.encode()).decode(errors='replace')
                print(f'{ascii(name)}: {", ".join(issues)}')
                failures += len(issues)
    except (tarfile.TarError, EOFError, OSError, zlib.error):
        print('Unreadable archive')
        return 1
    if not count and label != 'staged':
        print('No files to inspect')
        return 1
    print(f'Secret scan ({label}): {count} files; {failures} findings')
    return int(bool(failures))


if __name__ == '__main__':
    raise SystemExit(main())
