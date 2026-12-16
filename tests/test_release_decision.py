import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from release.decision import changed_paths, decide, find_baseline, parse_ai_answer, reviewer_rule

AUTO = json.dumps({"decision": "auto", "reason": "Label text only."})


class DecisionRules(unittest.TestCase):
    def test_ui_only_patch_follows_valid_ai_answer(self):
        result = decide("abc", ["frontend/app.js"], AUTO)
        self.assertEqual((result["decision"], result["decided_by"]), ("auto", "ai"))

    def test_mixed_ui_and_sql_patch_ignores_simulated_auto(self):
        result = decide("abc", ["db/002_bonus.sql", "frontend/app.js"], AUTO)
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))
        self.assertIn("db/002_bonus.sql", result["reason"])

    def test_every_non_ui_area_needs_a_person(self):
        for path in ("api/plans.py", "db/001_plans.sql", "tests/test_catalog.py",
                     ".github/workflows/release.yml", "app.py", "frontend/sevan.svg",
                     "release/decision.py"):
            with self.subTest(path=path):
                self.assertEqual(decide("abc", [path], AUTO)["decision"], "review")

    def test_no_baseline_needs_review(self):
        result = decide(None, ["frontend/app.js"], AUTO)
        self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))

    def test_no_changes_needs_review(self):
        self.assertEqual(decide("abc", [], AUTO)["decision"], "review")

    def test_missing_or_invalid_ai_answer_needs_review(self):
        for raw in (None, "", "not json", "[]", '{"decision": "ship", "reason": "x"}',
                    '{"decision": "auto", "reason": ""}', '{"decision": "auto"}',
                    '{"decision": "auto", "reason": 5}'):
            with self.subTest(raw=raw):
                result = decide("abc", ["frontend/style.css"], raw)
                self.assertEqual((result["decision"], result["decided_by"]), ("review", "code"))

    def test_parse_ai_answer(self):
        self.assertEqual(parse_ai_answer(AUTO), ("auto", "Label text only."))
        self.assertIsNone(parse_ai_answer('{"decision": "AUTO", "reason": "x"}'))


class ReviewerRule(unittest.TestCase):
    def env(self, *rules):
        return {"name": "review-required", "protection_rules": list(rules)}

    def test_user_reviewer_is_verified(self):
        ok, message = reviewer_rule(self.env(
            {"type": "branch_policy"},
            {"type": "required_reviewers", "prevent_self_review": True,
             "reviewers": [{"type": "User", "reviewer": {"login": "partner"}}]}))
        self.assertTrue(ok)
        self.assertIn("partner", message)

    def test_team_reviewer_is_verified(self):
        ok, _ = reviewer_rule(self.env({"type": "required_reviewers",
                                        "reviewers": [{"type": "Team", "reviewer": {"slug": "qa"}}]}))
        self.assertTrue(ok)

    def test_missing_or_empty_rule_stops(self):
        for environment in (None, {}, self.env(), self.env({"type": "wait_timer", "wait_timer": 5}),
                            self.env({"type": "required_reviewers", "reviewers": []})):
            with self.subTest(environment=environment):
                self.assertFalse(reviewer_rule(environment)[0])


class Baseline(unittest.TestCase):
    RUNS = [
        {"id": 5, "event": "push", "head_branch": "main", "status": "in_progress", "head_sha": "e"},
        {"id": 4, "event": "push", "head_branch": "main", "status": "completed", "head_sha": "d"},
        {"id": 3, "event": "pull_request", "head_branch": "main", "status": "completed", "head_sha": "c"},
        {"id": 2, "event": "push", "head_branch": "main", "status": "completed", "head_sha": "b"},
        {"id": 1, "event": "push", "head_branch": "main", "status": "completed", "head_sha": "a"},
    ]
    JOBS = {
        4: [{"name": "Test and build", "conclusion": "success"},
            {"name": "Publish catalog", "conclusion": "skipped"}],
        3: [{"name": "Publish catalog", "conclusion": "success"}],
        2: [{"name": "Publish catalog", "conclusion": "success"}],
        1: [{"name": "Publish catalog", "conclusion": "success"}],
    }

    def test_newest_run_whose_publish_job_succeeded(self):
        self.assertEqual(find_baseline(self.RUNS, lambda i: self.JOBS.get(i, []), 5), "b")

    def test_test_only_history_has_no_baseline(self):
        jobs = {4: [{"name": "Test and build", "conclusion": "success"}]}
        self.assertIsNone(find_baseline(self.RUNS[:2], lambda i: jobs.get(i, []), 5))


class ChangedPaths(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.repo = Path(self.dir.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")
        self.write("frontend/app.js", "label = 'View details';\n" * 20)
        self.write("db/001_plans.sql", "-- plans\n")
        self.published = self.commit("starter")

    def tearDown(self):
        self.dir.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def paths(self):
        return changed_paths(self.published, "HEAD", cwd=self.repo)

    def test_rejected_migration_stays_in_later_comparisons(self):
        self.write("db/002_bonus.sql", "UPDATE plans SET data_gb = 35;\n")
        self.commit("migration (never approved)")
        self.write("frontend/app.js", "label = 'See details';\n" * 20)
        self.commit("label change")
        self.assertEqual(self.paths(), ["db/002_bonus.sql", "frontend/app.js"])
        self.assertEqual(decide(self.published, self.paths(), AUTO)["decision"], "review")

    def test_reverted_migration_drops_out(self):
        self.write("db/002_bonus.sql", "UPDATE plans SET data_gb = 35;\n")
        self.commit("migration")
        self.git("revert", "--no-edit", "HEAD")
        self.write("frontend/app.js", "label = 'See details';\n" * 20)
        self.commit("label change")
        self.assertEqual(self.paths(), ["frontend/app.js"])

    def test_rename_counts_both_sides(self):
        self.git("mv", "frontend/app.js", "frontend/main.js")
        self.commit("rename")
        self.assertEqual(self.paths(), ["frontend/app.js", "frontend/main.js"])

    def test_rename_into_ui_file_is_blocked(self):
        self.git("mv", "db/001_plans.sql", "frontend/style.css")
        self.commit("sneaky rename")
        self.assertIn("db/001_plans.sql", self.paths())
        self.assertEqual(decide(self.published, self.paths(), AUTO)["decision"], "review")

    def test_deletion_is_included(self):
        self.git("rm", "-q", "db/001_plans.sql")
        self.commit("delete")
        self.assertEqual(self.paths(), ["db/001_plans.sql"])


if __name__ == "__main__":
    unittest.main()
