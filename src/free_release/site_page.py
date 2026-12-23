"""The release lines of a book's ``libro.toml`` in the site repo, and nothing else in it."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

#: In the order they are written when missing.
FIELDS = ("release", "archivo", "pdf", "archive")


def _line_re(key: str) -> re.Pattern[str]:
    return re.compile(rf'^({re.escape(key)}[ \t]*=[ \t]*)"(?:[^"\\\r\n]|\\.)*"', re.MULTILINE)


def set_fields(raw: str, values: dict[str, str]) -> str:
    """``raw`` with each field's value replaced, or its line added after the release lines."""
    eol = "\r\n" if "\r\n" in raw else "\n"
    before = tomllib.loads(raw)
    new = raw
    for key in FIELDS:
        value = values.get(key)
        if not value or before.get(key) == value:
            continue
        quoted = json.dumps(value, ensure_ascii=False)
        if key in before:
            new, count = _line_re(key).subn(lambda m: m.group(1) + quoted, new, count=1)
            if not count:
                raise ValueError(f"libro.toml {key} is not a plain one-line string: edit it by hand")
            continue
        anchors = [m for k in FIELDS for m in [_line_re(k).search(new)] if m]
        line = f"{key} = {quoted}"
        if anchors:
            at = max(m.end() for m in anchors)
            stop = new.find("\n", at)
            at = len(new) if stop < 0 else stop + 1
            lead = "" if stop >= 0 else eol
            new = new[:at] + lead + line + eol + new[at:]
        else:
            new = new.rstrip() + eol + eol + line + eol
    expected = {**before, **{k: v for k, v in values.items() if v}}
    if tomllib.loads(new) != expected:
        raise ValueError("the edited libro.toml would not read back the same: edit it by hand")
    return new


def write(path: Path, values: dict[str, str], *, dry_run: bool = False) -> dict[str, Any]:
    raw = path.read_bytes().decode("utf-8")
    new = set_fields(raw, values)
    before, after = tomllib.loads(raw), tomllib.loads(new)
    changes = [{"field": k, "before": before.get(k), "after": after.get(k)}
               for k in FIELDS if before.get(k) != after.get(k)]
    if changes and not dry_run:
        path.write_bytes(new.encode("utf-8"))
    return {"file": str(path), "changes": changes, "dry_run": dry_run,
            "written": bool(changes) and not dry_run}
