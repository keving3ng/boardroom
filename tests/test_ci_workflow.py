import unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


class CiWorkflowTest(unittest.TestCase):
    def test_ci_runs_the_public_check_and_the_unit_tests(self):
        steps = [line.strip() for line in WORKFLOW.read_text(encoding="utf-8").splitlines()]
        self.assertIn("- run: python3 scripts/check_public.py", steps)
        self.assertIn("- run: python3 -m unittest discover -s tests", steps)
