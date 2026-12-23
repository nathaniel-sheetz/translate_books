"""Book review: read a book's judge findings together and name what is systemic.

One judge finding says "this sentence is wrong". Thirty of them can say
something no single one does: that a glossary entry never reached the
translator, that the style guide and the address map disagree, that a rule was
written after the chapters it is judged against. This package collects every
judge finding a book has, runs coded detectors over the whole set, and reports
the patterns -- each with the evidence an operator (or a synthesis model) needs
to decide what to change upstream.

Only an approved apply (:mod:`src.book_review.apply`) edits the book -- its
glossary, style guide and address map. Nothing deletes a finding.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def review_dir(project_dir: Path) -> Path:
    """Working files for this stage: ``<project>/.harness/book_review/``."""
    return Path(project_dir) / ".harness" / "book_review"


def write_json_atomic(path: Path, doc: Any, *, indent: int = 2) -> None:
    """Write beside ``path`` and swap it in, so a reader never sees half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=indent), encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            # Windows refuses the swap while another process or thread is reading.
            if attempt == 9:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def reports_dir(project_dir: Path) -> Path:
    """Where the human-readable report lands: ``<project>/reports/``."""
    return Path(project_dir) / "reports"
