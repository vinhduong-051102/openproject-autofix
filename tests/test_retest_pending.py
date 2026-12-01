"""Nút "Test lại": tìm lượt chờ Gemini theo repo của dự án ticket; lượt thiếu worktree fe/ vẫn chạy được Claude."""
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import op_autofix as af  # noqa: E402


class GeminiPendingRun(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.run = os.path.join(self.root, "SOAR-1-1201-0856")
        os.makedirs(os.path.join(self.run, "soar-flow"))
        open(os.path.join(self.run, af.GEMINI_PENDING), "w").close()
        self.acfg = {"root": self.root, "repos": [{"label": "fe"}, {"label": "be"}]}

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_uses_ticket_project_repos(self):
        scoped = dict(self.acfg, repos=self.acfg["repos"] + [{"label": "soar-flow"}])
        seen = []

        def any_fix(acfg, run_dir):
            seen.append([r["label"] for r in acfg["repos"]])
            return "soar-flow" in seen[-1]

        with mock.patch.object(af, "ticket_acfg", return_value=scoped) as ta, \
                mock.patch.object(af, "any_fix", side_effect=any_fix):
            self.assertEqual(af.gemini_pending_run(self.acfg, "SOAR-1"), "SOAR-1-1201-0856")
        ta.assert_called_once_with(self.acfg, "SOAR-1")
        self.assertEqual(seen, [["fe", "be", "soar-flow"]])


class LiveTrees(unittest.TestCase):
    def test_skips_missing_worktrees(self):
        run = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(run, "be"))
            trees = [({"label": "fe"}, os.path.join(run, "fe")), ({"label": "be"}, os.path.join(run, "be"))]
            with mock.patch.object(af.R, "trees", return_value=trees):
                self.assertEqual(af.live_trees({}, run), [os.path.join(run, "be")])
        finally:
            shutil.rmtree(run)


if __name__ == "__main__":
    unittest.main()
