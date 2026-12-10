"""Read-only integrity checks for the scheduled, simulated research archive.

Do not import research.py here: importing it executes a new research cycle
and rewrites the archive. These tests inspect committed JSON only.
"""
import json
import math
import unittest
from datetime import datetime
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
ARCHIVE = DATA_DIR / "research.json"
LATEST = DATA_DIR / "research-latest.json"
EXPECTED_NAMES = [
    "Fair coin frequency",
    "Uniform threshold frequency",
    "Monte Carlo pi estimation",
    "Rare-event frequency",
]


class ResearchArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records = json.loads(ARCHIVE.read_text(encoding="utf-8"))
        cls.latest_records = json.loads(LATEST.read_text(encoding="utf-8"))

    def test_cycle_structure_and_order(self):
        self.assertIsInstance(self.records, list)
        self.assertGreater(len(self.records), 0)
        self.assertLessEqual(len(self.records), 100)
        previous = None
        for index, cycle in enumerate(self.records):
            with self.subTest(cycle=index):
                timestamp = datetime.fromisoformat(cycle["time"])
                self.assertIsNotNone(timestamp.tzinfo)
                self.assertIsNotNone(timestamp.utcoffset())
                if "seed" in cycle:
                    seed = cycle["seed"]
                    self.assertIsInstance(seed, int)
                    self.assertNotIsInstance(seed, bool)
                    self.assertGreaterEqual(seed, 0)
                    self.assertLess(seed, 2**64)
                if previous is not None:
                    self.assertLessEqual(timestamp, previous)
                previous = timestamp
                self.assertEqual(
                    [item["name"] for item in cycle["experiments"]],
                    EXPECTED_NAMES,
                )
                self.assertIsInstance(cycle["interpretation"], str)
                self.assertTrue(cycle["interpretation"].strip())

    def test_latest_snapshot_is_exactly_the_archive_head(self):
        self.assertEqual(self.latest_records, [self.records[0]])
        self.assertEqual(len(self.latest_records), 1)
        # Keep the static frontend's preferred response small, and guarantee
        # a material payload reduction versus downloading the full history.
        self.assertLessEqual(
            LATEST.stat().st_size,
            2048,
            "latest-cycle snapshot should remain at or below 2 KiB",
        )
        self.assertLessEqual(
            LATEST.stat().st_size * 10,
            ARCHIVE.stat().st_size,
            "latest-cycle snapshot should remain at least 90% smaller than the archive",
        )

    def test_experiment_field_types(self):
        for index, cycle in enumerate(self.records):
            for item in cycle["experiments"]:
                with self.subTest(cycle=index, experiment=item["name"]):
                    for field in ("observed", "expected", "z_score"):
                        value = item[field]
                        self.assertIsInstance(value, (int, float))
                        self.assertNotIsInstance(value, bool)
                        self.assertTrue(math.isfinite(value))
                    self.assertIsInstance(item["trials"], int)
                    self.assertNotIsInstance(item["trials"], bool)
                    self.assertGreater(item["trials"], 0)
                    self.assertIsInstance(item["flag"], bool)

    def test_research_only_commit_skips_render(self):
        """Keep the hourly synthetic archive update out of production deploys."""
        workflow = (ARCHIVE.parents[1] / ".github" / "workflows" / "research.yml")
        content = workflow.read_text(encoding="utf-8")
        self.assertIn("cron: '17 * * * *'", content)
        self.assertIn(
            'git add data/research.json data/research-latest.json',
            content,
        )
        self.assertIn(
            'git commit -m "Record scheduled research cycle [skip render]"',
            content,
        )

    def test_flag_threshold_consistency(self):
        """Check flags against the documented |z| > 3.29 threshold.

        research.py computes flags before rounding z_score to 3 decimals,
        so a recorded score within 0.0005 of the threshold is ambiguous.
        """
        threshold = 3.29
        rounding_margin = 0.0005
        for index, cycle in enumerate(self.records):
            for item in cycle["experiments"]:
                with self.subTest(cycle=index, experiment=item["name"]):
                    magnitude = abs(item["z_score"])
                    if magnitude < threshold - rounding_margin:
                        self.assertFalse(item["flag"])
                    elif magnitude > threshold + rounding_margin:
                        self.assertTrue(item["flag"])


    def test_render_deploy_verification_is_revision_pinned_and_skips_synthetic_only_changes(self):
        workflow = DATA_DIR.parent / ".github" / "workflows" / "render-deploy-verification.yml"
        content = workflow.read_text(encoding="utf-8")
        self.assertIn("branches:" + chr(10) + "      - main", content)
        self.assertIn("paths-ignore:", content)
        for ignored_path in ("'data/**'", "'research.py'", "'tests/**'", "'.github/workflows/**'"):
            with self.subTest(ignored_path=ignored_path):
                self.assertIn(ignored_path, content)
        self.assertIn("EXPECTED_SHA: ${{ github.sha }}", content)
        self.assertIn("https://aether-infinity.onrender.com/health", content)
        self.assertIn('get("revision")', content)
        self.assertIn('== "$EXPECTED_SHA"', content)
        self.assertIn("contents: read", content)
        self.assertIn("timeout-minutes: 10", content)
        self.assertIn("seq 1 20", content)


if __name__ == "__main__":
    unittest.main()
