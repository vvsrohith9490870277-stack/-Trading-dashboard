"""Universe provenance sidecar (audit C3).

`universe.csv` is the frozen paper-trading universe, but the file itself
records no as-of date, source or version, and its 692 symbols are the
present-day list: stocks that were delisted, suspended or dropped are
missing, so historical backtests over it are survivorship-biased by an
unmeasured amount.

This module records the provenance in `universe_meta.json` (a sidecar, so
the CSV is never touched) and checks the claim against the actual file.
`verify()` returns a list of problems; an empty list means the meta
matches the file. Any silent edit to `universe.csv` — even one byte —
fails the check, because the recorded row count and sha256 stop matching.

Provenance facts (all from git history, nothing invented):
- `as_of` is the date of the commit that last changed `universe.csv`
  (0825b9f, 2026-11-07). It is the file's last-modified date, NOT a
  claim about when these 692 names were NSE members.
- `source` is `unknown`: no commit message or repo doc records where
  the list originally came from.
"""

import csv
import hashlib
import json
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
META_FILENAME = "universe_meta.json"
CSV_FILENAME = "universe.csv"
EXPECTED_HEADER = [
    "Company Name",
    "Industry",
    "Symbol",
    "Series",
    "ISIN Code",
    "db_symbol",
]


def meta_path(root=None):
    """Path of the provenance sidecar."""
    return (Path(root) if root is not None else ROOT) / META_FILENAME


def csv_path(root=None):
    """Path of the universe file the sidecar describes."""
    return (Path(root) if root is not None else ROOT) / CSV_FILENAME


def load_meta(root=None):
    """Load and return the provenance sidecar as a dict."""
    return json.loads(meta_path(root).read_text(encoding="utf-8"))


def sha256_file(path):
    """SHA-256 hex digest of a file's bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_universe(path):
    """Return (header, data-row count) for a universe CSV."""
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    if not rows:
        return [], 0
    return rows[0], len(rows) - 1


def verify(root=None):
    """Check the sidecar against the actual universe file.

    Returns a list of problem strings; an empty list means the meta
    matches the file. `root` overrides the directory holding both
    files (tests use a scratch copy so the real files are never
    mutated).
    """
    problems = []
    try:
        meta = load_meta(root)
    except FileNotFoundError:
        return ["universe_meta.json is missing"]
    except (json.JSONDecodeError, UnicodeDecodeError) as ex:
        return ["universe_meta.json is not valid JSON: %s" % ex]

    path = csv_path(root)
    if not path.exists():
        return problems + ["universe.csv is missing"]

    header, rows = read_universe(path)
    if header != EXPECTED_HEADER:
        problems.append("universe.csv header changed: %r" % (header,))
    if meta.get("rows") != rows:
        problems.append(
            "universe_meta.json rows %r != actual rows %d"
            % (meta.get("rows"), rows)
        )
    actual_sha = sha256_file(path)
    if meta.get("sha256") != actual_sha:
        problems.append(
            "universe_meta.json sha256 %r != actual sha256 %s"
            % (meta.get("sha256"), actual_sha)
        )

    as_of = meta.get("as_of")
    try:
        as_of_date = date.fromisoformat(str(as_of))
    except (TypeError, ValueError):
        problems.append("universe_meta.json as_of %r is not a date" % (as_of,))
    else:
        if as_of_date > date.today():
            problems.append(
                "universe_meta.json as_of %s is in the future" % as_of
            )

    if meta.get("point_in_time") is not False:
        problems.append(
            "universe_meta.json point_in_time must be false, got %r"
            % (meta.get("point_in_time"),)
        )
    limitations = meta.get("known_limitations")
    if not isinstance(limitations, list) or not limitations:
        problems.append("universe_meta.json known_limitations must be non-empty")
    return problems


def check(root=None):
    """Raise ValueError unless the sidecar matches the universe file."""
    problems = verify(root)
    if problems:
        raise ValueError("; ".join(problems))
