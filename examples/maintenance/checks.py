"""Run via python -I -B checks.py in the sample directory."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from labels import unique_labels  # noqa: E402


class LabelTests(unittest.TestCase):
    def test_deduplicates(self) -> None:
        self.assertEqual(unique_labels("docs, cli, docs"), ["cli", "docs"])

    def test_trim(self) -> None:
        self.assertEqual(unique_labels("  bug  "), ["bug"])

    def test_blank_fields(self) -> None:
        self.assertEqual(unique_labels("docs, , cli,"), ["cli", "docs"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
