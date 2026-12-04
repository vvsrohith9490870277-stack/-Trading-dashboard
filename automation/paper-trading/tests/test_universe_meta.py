"""C3 universe provenance sidecar (audit C3).

The meta file in universe_meta.json must match universe.csv exactly:
any silent edit to the CSV — even one byte — fails the check, because
the recorded row count and sha256 stop matching. The as-of date is the
git last-modified date of the CSV (2026-11-07), not a claim about NSE
membership; the original source is unknown and recorded as such.
"""

import json
import shutil
import tempfile
import unittest
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import universe_meta as um


class UniverseMetaTests(unittest.TestCase):
    def test_meta_matches_actual_file(self):
        # (a) rows and sha256 in the JSON match the actual file.
        self.assertEqual(um.verify(), [])

    def test_meta_fields(self):
        meta = um.load_meta()
        self.assertEqual(meta["file"], "universe.csv")
        self.assertEqual(meta["rows"], 692)
        self.assertEqual(meta["sha256"], um.sha256_file(um.csv_path()))
        # (b) point_in_time is false and known_limitations is non-empty.
        self.assertIs(meta["point_in_time"], False)
        self.assertIsInstance(meta["known_limitations"], list)
        self.assertTrue(meta["known_limitations"])
        # (c) as_of parses as a date and is not in the future.
        as_of = date.fromisoformat(meta["as_of"])
        self.assertLessEqual(as_of, date.today())
        self.assertEqual(as_of, date(2026, 11, 7))
        self.assertEqual(meta["as_of_basis"], "git last-modified")
        # The original source is not proven anywhere in the repo.
        self.assertEqual(meta["source"], "unknown")

    def test_csv_header_exact(self):
        # (d) the CSV header is unchanged.
        header, rows = um.read_universe(um.csv_path())
        self.assertEqual(header, um.EXPECTED_HEADER)
        self.assertEqual(rows, 692)

    def test_one_byte_change_fails(self):
        # Acceptance: a one-byte edit to universe.csv fails the check.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(um.csv_path(), root / "universe.csv")
            shutil.copy(um.meta_path(), root / "universe_meta.json")
            self.assertEqual(um.verify(root), [])
            with open(root / "universe.csv", "ab") as fh:
                fh.write(b"X")
            problems = um.verify(root)
            self.assertTrue(problems)
            self.assertTrue(
                any("sha256" in p for p in problems), problems
            )

    def test_row_count_change_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(um.csv_path(), root / "universe.csv")
            shutil.copy(um.meta_path(), root / "universe_meta.json")
            lines = (root / "universe.csv").read_text().splitlines()
            (root / "universe.csv").write_text("\n".join(lines[:-1]) + "\n")
            problems = um.verify(root)
            self.assertTrue(any("rows" in p for p in problems), problems)

    def test_meta_tamper_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(um.csv_path(), root / "universe.csv")
            meta = um.load_meta()
            meta["rows"] = 691
            (root / "universe_meta.json").write_text(json.dumps(meta))
            problems = um.verify(root)
            self.assertTrue(any("rows" in p for p in problems), problems)

    def test_check_raises_on_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copy(um.csv_path(), root / "universe.csv")
            shutil.copy(um.meta_path(), root / "universe_meta.json")
            with open(root / "universe.csv", "ab") as fh:
                fh.write(b"X")
            with self.assertRaises(ValueError):
                um.check(root)


if __name__ == "__main__":
    unittest.main()
