"""Offline validation for the documentation selected by scripts.dev."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
REVIEW = Path("docs/reviews/convergence-20261226")
_LINK = re.compile(r"\]\(\s*<?([^>\s)]+)>?(?:\s+[\"'][^)]*)?\s*\)")
_IMAGES = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
_EXTENSIONS = {".md", ".rst", ".json", ".csv", ".txt", ".log", ".xml", *_IMAGES}


def _local(root: Path, name: Path) -> Path:
    path = (root / name).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError("outside repository")
    return path


def _unique(entries):
    result = dict(entries)
    if len(result) != len(entries):
        raise ValueError("duplicate object member")
    return result


def _invalid_number(_):
    raise ValueError("non-finite number")


def _data(path: Path, text: str, root: Path):
    if path.suffix.lower() == ".xml":
        if "<!DOCTYPE" in text or "<!ENTITY" in text:
            raise ValueError("document type forbidden")
        tree = ET.fromstring(text)
        if tree.tag not in {"testsuite", "testsuites"}:
            raise ValueError("expected JUnit results")
    elif path.suffix.lower() == ".json":
        data = json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_number)
        if path == root / REVIEW / "project-check.json":
            if not isinstance(data, list) or not data:
                raise ValueError("missing project fixtures")
            seen = set()
            for row in data:
                for key in ("id", "material", "question", "must", "forbid"):
                    if (
                        not isinstance(row, dict)
                        or not isinstance(row.get(key), str)
                        or not row[key].strip()
                    ):
                        raise ValueError("incomplete project fixture")
                if row["id"] in seen:
                    raise ValueError("duplicate project fixture")
                seen.add(row["id"])
    elif path.suffix.lower() == ".csv":
        rows = csv.reader(io.StringIO(text, newline=""), strict=True)
        header = next(rows, [])
        if not header or len(set(header)) != len(header) or not all(header):
            raise ValueError("invalid columns")
        inventory = path == root / REVIEW / "scripts.csv"
        seen = set()
        for row in rows:
            if len(row) != len(header):
                raise ValueError("inconsistent columns")
            if inventory:
                source = _local(root, Path(row[header.index("路径")]))
                if source in seen or not source.is_file():
                    raise ValueError("invalid script inventory")
                seen.add(source)
        if inventory and not seen:
            raise ValueError("empty script inventory")


def _destinations(text: str, *, rst=False, reverse=False):
    fence = ""
    for number, line in enumerate(text.splitlines(), 1):
        mark = re.match(r"^\s{0,3}([~]{3,}|[\x60]{3,})", line)
        if mark:
            if not fence:
                fence = mark[1]
            elif mark[1].startswith(fence) and not line[mark.end() :].strip():
                fence = ""
            continue
        if fence:
            continue
        if rst:
            urls = re.findall(r"<([^<>\s]+)>\x60_{1,2}", line)
            urls += re.findall(r"^\s*\.\.\s+(?:_[^:]+:|image::|figure::)\s+(\S+)", line)
        else:
            line = re.sub(r"\x60[^\x60]*\x60", "", line)
            urls = _LINK.findall(line) + re.findall(r"^\s*\[[^]]+\]:\s*<?([^>\s]+)", line)
        for url in urls:
            try:
                parsed = urlsplit(url)
            except ValueError:
                if reverse:
                    continue
                raise
            if parsed.scheme in {"http", "https", "mailto"}:
                continue
            if parsed.netloc or parsed.scheme:
                if reverse:
                    continue
                raise ValueError("unsupported URL")
            if parsed.path:
                yield number, unquote(parsed.path)
    if fence and not reverse:
        raise ValueError("unclosed code block")


def _tracked_docs(root: Path):
    names = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "*.md", "*.rst"], cwd=root
    ).decode("utf-8")
    return (Path(s) for s in names.split("\0") if s)


def check(root: Path, names: list[str]) -> list[str]:
    root = root.resolve()
    paths = [Path(n) for n in names] or [
        Path("README.md"),
        *(p.relative_to(root) for p in sorted((root / REVIEW).glob("*"))),
    ]
    errors = []
    missing = set()
    for name in dict.fromkeys(paths):
        try:
            path = _local(root, name)
            if path.suffix.lower() not in _EXTENSIONS:
                raise ValueError("unsupported format")
            if not path.exists():
                missing.add(path)
                continue
            if path.suffix.lower() in _IMAGES:
                from PIL import Image

                with Image.open(path, formats=[_IMAGES[path.suffix.lower()]]) as image:
                    image.verify()
                continue
            text = path.read_text(encoding="utf-8-sig")
            if not text.strip() or "\x00" in text or re.search(r"(?m)^<{7} ", text):
                raise ValueError("empty or unresolved file")
            _data(path, text, root)
            if path.suffix.lower() in {".md", ".rst"}:
                for line, raw in _destinations(text, rst=path.suffix.lower() == ".rst"):
                    target = _local(root, path.parent / raw)
                    if not target.exists():
                        errors.append(f"{name}:{line} missing local target")
        except (OSError, ValueError, csv.Error, ET.ParseError, SyntaxError) as exc:
            errors.append(f"{name}: {type(exc).__name__}")
    if missing:
        for name in _tracked_docs(root):
            try:
                source = _local(root, name)
                if source in missing or not source.is_file():
                    continue
                for n, raw in _destinations(
                    source.read_text(encoding="utf-8-sig"),
                    rst=source.suffix.lower() == ".rst",
                    reverse=True,
                ):
                    if (source.parent / raw).resolve() in missing:
                        errors.append(f"{name}:{n} references removed file")
            except (OSError, ValueError):
                errors.append(f"{name}: cannot verify removed references")
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*")
    errors = check(ROOT, parser.parse_args().paths)
    for error in errors:
        print(error)
    print(f"documentation errors: {len(errors)}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
