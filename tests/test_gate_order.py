"""The coverage gate must run after the commit, never before it.

While it sat before the commit, one missed night failed every run for the next
ten days before anything was saved, so decisions and settlements the job had
made correctly were thrown away with the runner - and each discarded decision
became the next missed night. From 2026-11-30 the nightly saved nothing at all.

Read as text, like test_workflow_gates, because CI installs no YAML library.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

NIGHTLY = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "nightly.yml"
STEP = re.compile(r"^\s*- name:\s*(.+?)\s*$")


def _steps() -> list[str]:
    return [m.group(1) for line in NIGHTLY.read_text().splitlines()
            if (m := STEP.match(line))]


class TheCoverageGateNeverDiscardsWork(unittest.TestCase):
    def test_the_gate_runs_after_the_commit(self):
        steps = _steps()
        gate = next(i for i, s in enumerate(steps) if "has a decision on the chain" in s)
        commit = next(i for i, s in enumerate(steps) if s.startswith("Commit the ledger"))
        self.assertGreater(
            gate, commit,
            "the coverage gate runs before the commit, so one missed night makes "
            "every later run fail before its decision or settlement is saved")

    def test_nothing_that_can_fail_follows_the_commit_except_the_gate(self):
        steps = _steps()
        commit = next(i for i, s in enumerate(steps) if s.startswith("Commit the ledger"))
        after = steps[commit + 1:]
        self.assertEqual(len(after), 1, f"steps after the commit: {after}")


if __name__ == "__main__":
    unittest.main()
