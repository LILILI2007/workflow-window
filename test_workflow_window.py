import itertools
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from workflow_window import assess, load_triggers, matches, queue_status, read_filter, scan


def parse(value):
    return read_filter(("on:\n  pull_request:\n    " + value).encode())


class Rules(unittest.TestCase):
    def test_glob(self):
        for pattern, path, result in [
            ("*.py", "main.py", True), ("*.py", "a/main.py", False),
            ("**/*.py", "main.py", True), ("a/**/x", "a/b/c/x", True),
            ("a/**/x", "a/x", True), ("a/**", "a", False),
            ("a/**", "a/.config", True), ("A/*", "a/b", False),
            ("a/**/b/**/c", "a/d/b/c", True)]:
            self.assertEqual(matches(pattern.split("/"), path.split("/")), result, path)

    def test_order(self):
        rule = parse("paths: ['app/**', '!app/test/**', 'app/test/unit/*']")
        result = assess(rule, ["app/test/x", "app/test/unit/z", "app/x", "other"], 2)
        self.assertEqual(result["matching"], 2)
        self.assertTrue(result["risk"])

    def test_ignore(self):
        spec = parse("paths-ignore: ['docs/**']")
        self.assertTrue(assess(spec, ["docs/x", "docs/y", "x"], 2)["risk"])
        self.assertFalse(assess(spec, ["docs/x", "docs/y"], 1)["risk"])

    def test_window_against_exhaustive_subsets(self):
        for n in range(8):
            for k in range(n + 1):
                paths = ["yes"] * k + ["no"] * (n - k)
                for limit in range(1, 9):
                    visible = min(s.count("yes") for s in
                                  itertools.combinations(paths, min(n, limit)))
                    result = assess(parse("paths: [yes]"), paths, limit)
                    self.assertEqual(result["minimum_visible"], visible)
                    self.assertEqual(result["risk"], bool(k and not visible))

    def test_unknown(self):
        for value in ("paths: []", "paths: ['!x']", "paths: ['a**']",
                      "paths-ignore: ['!x']", "paths: ['[ab]']",
                      "paths: [a]\n    paths-ignore: [b]", "paths: [a]\n    paths: [b]",
                      "paths: [", "paths: '**'"):
            with self.assertRaises(ValueError, msg=value):
                parse(value)

    def test_push_selection(self):
        raw = b"on: {push: {paths: [src]}, pull_request: {paths-ignore: [lib]}}"
        self.assertEqual(read_filter(raw, push=True)[0], "paths")
        self.assertEqual(read_filter(raw)[0], "paths-ignore")
        for key in ("tags", "tags-ignore"):
            raw = ("on: {push: {" + key + ": [v], paths: [src]}}").encode()
            self.assertIsNone(read_filter(raw, push=True))
            self.assertIsNotNone(read_filter(raw.replace(b"paths:", b"branches: [main], paths:"),
                                             push=True))

    def test_queue_forms(self):
        for trigger, expected in [
            ("merge_group", "present"), ("pull_request", "missing"),
            ("[merge_group, push]", "present"), ("[pull_request]", "missing"),
            ("{merge_group: null}", "present"), ("{merge_group: {}}", "present"),
            ("{merge_group: {types: [checks_requested]}}", "present"),
            ("{merge_group: {types: [other]}}", "excluded"),
            ("{merge_group: {branches-ignore: [dev]}}", "branch-review"),
            ("{merge_group: {branches: [main]}}", "branch-review"),
        ]:
            self.assertEqual(queue_status(load_triggers(("on: " + trigger).encode())),
                             expected, trigger)

    def test_queue_malformed(self):
        for event in ("wrong", {"types": "wrong"}, {"types": [{}]}):
            with self.assertRaises(ValueError):
                queue_status({"merge_group": event})

    def test_irrelevant(self):
        for value in (b"on: pull_request", b"on: [pull_request, push]",
                      b"on: {pull_request: null}", b"on: {push: {paths: [a]}}"):
            self.assertIsNone(read_filter(value))


class Repository(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgSign", "false")
        self.workflows = self.root / ".github/workflows"
        self.workflows.mkdir(parents=True)
        self.file = self.workflows / "test.yml"
        self.file.write_text("on: {pull_request: {paths: ['*.py']}}\n")
        (self.root / "gone").write_text("old")
        self.commit()
        self.git("branch", "topic")
        (self.root / "base.py").write_text("base")
        self.commit()
        self.git("checkout", "topic")
        (self.root / "gone").unlink()
        (self.root / "PRIVATE name.py").write_text("topic")
        (self.root / "other").write_text("unrelated")
        self.commit()
        self.file.write_text("uncommitted")

    def git(self, *args):
        subprocess.run(["git", "-C", self.root, *args], capture_output=True, check=True)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-m", "test")

    def cli(self, *args):
        return subprocess.run([sys.executable, "-B", Path(__file__).with_name("workflow_window.py"),
                               "-C", self.root, "main", *args], capture_output=True)

    def test_history(self):
        report = scan(str(self.root), "main", "topic", 2)
        self.assertEqual(report["changed"], 3)
        row, = report["filters"]
        self.assertEqual(row["matching"], 1)
        self.assertTrue(row["risk"])
        self.assertEqual(self.file.read_text(), "uncommitted")

    def test_cli(self):
        result = self.cli("--limit", "2", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn(b"PRIVATE", result.stdout)
        self.assertTrue(json.loads(result.stdout)["filters"][0]["risk"])
        result = self.cli()
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"COVERED", result.stdout)
        self.assertEqual(self.cli("--limit", "0").returncode, 2)
        self.assertEqual(self.cli("bad-ref").returncode, 2)

    def test_push(self):
        self.file.write_text("on: {push: {paths: ['*.py']}}\n")
        self.commit()
        cmd = [sys.executable, "-B", Path(__file__).with_name("workflow_window.py"),
               "-C", self.root, "HEAD~2", "--push", "--json", "--limit", "2"]
        result = subprocess.run(cmd, capture_output=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        row = json.loads(result.stdout)
        self.assertEqual(row["commits"], 2)
        self.assertFalse(row["bypass"])
        self.assertTrue(row["filters"][0]["risk"])
        self.assertEqual(self.cli("--push").returncode, 2)
        self.assertEqual(self.cli().returncode, 0)

    def test_queue_cli(self):
        path = ".github/workflows/test.yml"
        result = self.cli("--require-queue", path, "--json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["required_queue"], {path: "missing"})
        self.file.write_text("on: [pull_request, merge_group]\n")
        self.commit()
        result = self.cli("--require-queue", path, "--require-pr", path)
        self.assertEqual(result.returncode, 0)
        self.assertIn(b"QUEUE", result.stdout)
        self.assertIn(b"present", result.stdout)
        self.assertIn(b"unfiltered", result.stdout)
        self.assertEqual(self.cli("--require-queue", "absent").returncode, 2)
        self.assertEqual(self.cli("--push", "--require-queue", path).returncode, 2)

    def test_required(self):
        self.file.write_text("on: {pull_request: {paths: ['app/**']}}\n")
        (self.workflows / "all.yml").write_text("on: [push, pull_request]\n")
        self.commit()
        self.assertEqual(self.cli().returncode, 0)
        a, b = ".github/workflows/test.yml", ".github/workflows/all.yml"
        result = self.cli("--require-pr", a, "--require-pr", b, "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["required_pr"], {a: "no-match", b: "unfiltered"})
        self.assertFalse(report["filters"][0]["risk"])
        self.assertEqual(self.cli("--require-pr", b).returncode, 0)

    def test_required_errors(self):
        self.file.write_text("on: push\n")
        self.commit()
        path = ".github/workflows/test.yml"
        result = self.cli("--require-pr", path, "--require-pr", "missing.yml")
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"no pull_request trigger", result.stdout)
        self.assertIn(b"missing at head", result.stdout)
        self.assertEqual(self.cli("--push", "--require-pr", path).returncode, 2)

    def test_required_window(self):
        path = ".github/workflows/test.yml"
        for limit, expected, code in [(2, "risk", 1), (3, "covered", 0)]:
            result = self.cli("--require-pr", path, "--limit", str(limit), "--json")
            self.assertEqual(result.returncode, code)
            self.assertEqual(json.loads(result.stdout)["required_pr"], {path: expected})

    def test_partial(self):
        self.file.write_text("on: {pull_request: {paths: ['*.py']}}\n")
        (self.workflows / "broken.yaml").write_text("on: [PRIVATE")
        self.commit()
        result = self.cli("--limit", "2")
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"UNKNOWN", result.stdout)
        self.assertIn(b"RISK", result.stdout)
        self.assertNotIn(b"PRIVATE", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
