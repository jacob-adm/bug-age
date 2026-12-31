# SPDX-License-Identifier: MIT OR Apache-2.0
"""catalog and szz against repositories and inputs that try to steer git."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from bug_age.git import GitError, run as git_run
from bug_age.szz import removed_ranges
from helpers import SyntheticRepo, clean_env, cli, cli_json, commit, run_git


class RepoConfig(unittest.TestCase):
    """A repository's own config must not run commands or change what szz reads."""

    def setUp(self):
        self.r = SyntheticRepo()
        self.tmp = Path(tempfile.mkdtemp(prefix="bug-age-hostile-"))

    def tearDown(self):
        self.r.cleanup()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def script(self, name):
        """An executable that leaves a marker file when run and passes its input through."""
        path = self.tmp / name
        path.write_text(f"#!/bin/sh\ntouch '{(self.tmp / (name + '.ran')).as_posix()}'\ncat \"$1\" 2>/dev/null\n", encoding="utf-8", newline="\n")
        path.chmod(0o755)
        return path.as_posix()

    def test_szz_runs_no_textconv_or_external_diff_from_the_repository(self):
        """diff.external, a textconv driver and diff.noprefix in .git/config change nothing and run nothing."""
        d = self.r.dir
        (d / ".git" / "info").mkdir(exist_ok=True)
        (d / ".git" / "info" / "attributes").write_text("*.rs diff=rx\n", encoding="utf-8", newline="\n")
        run_git(d, ["config", "diff.rx.textconv", self.script("textconv")], "2025-01-01T00:00:00Z")
        run_git(d, ["config", "diff.external", self.script("external")], "2025-01-01T00:00:00Z")
        run_git(d, ["config", "diff.noprefix", "true"], "2025-01-01T00:00:00Z")
        cat = self.tmp / "catalog.json"
        cli("catalog", "--repo", d, "--path", "core", "--out", cat)
        bug = cli_json("szz", "--repo", d, "--catalog", cat)["bugs"][0]
        self.assertEqual(sorted(p.name for p in self.tmp.glob("*.ran")), [])
        self.assertEqual([n["sha"] for n in bug["nominees"]], [self.r.intro])

    def test_a_missing_object_is_not_fetched(self):
        """In a partial clone git would run the remote's uploadpack command to fetch it."""
        d = self.r.dir
        cat = self.tmp / "catalog.json"
        cli("catalog", "--repo", d, "--path", "core", "--out", cat)
        listed = subprocess.run(["git", "-C", str(d), "ls-tree", "-r", "HEAD"], env=clean_env(), check=True,
                                capture_output=True, encoding="utf-8").stdout
        for key, value in [("core.repositoryformatversion", "1"), ("extensions.partialClone", "o"),
                           ("remote.o.promisor", "true"), ("remote.o.url", str(self.tmp / "none")),
                           ("remote.o.uploadpack", self.script("uploadpack"))]:
            run_git(d, ["config", key, value], "2025-01-01T00:00:00Z")
        for oid in {line.split()[2] for line in listed.splitlines()}:
            file = d / ".git" / "objects" / oid[:2] / oid[2:]
            if file.exists():
                file.chmod(0o600)  # git makes it read-only, and Windows does not delete such a file
                file.unlink()
        out = cli("szz", "--repo", d, "--catalog", cat, check=False)
        self.assertEqual(sorted(p.name for p in self.tmp.glob("*.ran")), [])
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertIn("partial clone", out.stderr)
        # A check that allows failure must not read this as "the file is not there".
        with self.assertRaisesRegex(GitError, "partial clone"):
            git_run(d, ["cat-file", "-e", "HEAD:" + listed.splitlines()[0].split("\t")[1]], check=False)


class QuotedNames(unittest.TestCase):
    """File names git quotes in a diff header are still blamed."""

    def test_names_with_spaces_quotes_tabs_and_non_ascii_are_blamed(self):
        for name in ("with space.rs", "café.rs") + (() if os.name == "nt" else ('q"x.rs', "tab\tx.rs")):  # Windows has no such names
            with self.subTest(name=name):
                d = Path(tempfile.mkdtemp(prefix="bug-age-names-"))
                try:
                    run_git(d, ["init", "-q"], "2025-01-01T00:00:00Z")
                    intro = commit(d, f"src/{name}", "fn a() {\n    1\n}\n", "add a", "2025-01-01T00:00:00Z")
                    commit(d, f"src/{name}", "fn a() {\n    2\n}\n", "fix wrong value", "2025-01-02T00:00:00Z")
                    cli("catalog", "--repo", d, "--path", "src", "--out", d / "catalog.json")
                    bug = cli_json("szz", "--repo", d, "--catalog", d / "catalog.json")["bugs"][0]
                    self.assertEqual(bug["blamed_files"], [f"src/{name}"])
                    self.assertEqual([n["sha"] for n in bug["nominees"]], [intro])
                finally:
                    shutil.rmtree(d, ignore_errors=True)

    def test_a_removed_line_that_reads_like_a_file_header_is_content(self):
        """With -U0 a removed line '-- a/x' shows as '--- a/x'; it does not switch files."""
        diff = ("--- a/src/lib.rs\n+++ b/src/lib.rs\n@@ -1,2 +1,0 @@\n--- a/src/gone.rs\n-x\n"
                "@@ -9 +7 @@\n-y\n+z\n")
        self.assertEqual(removed_ranges(diff, "src"), [("src/lib.rs", 1, 2), ("src/lib.rs", 9, 1)])


class OptionLikeRevisions(unittest.TestCase):
    """A revision that starts with '-' would be read by git as an option."""

    def setUp(self):
        self.r = SyntheticRepo()
        self.target = self.r.dir / "written-by-git"

    def tearDown(self):
        self.r.cleanup()

    def test_catalog_refuses_an_option_as_head(self):
        out = cli("catalog", "--repo", self.r.dir, "--path", "core", "--head", f"--output={self.target}", check=False)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertFalse(self.target.exists())

    def test_szz_refuses_catalog_entries_that_are_not_commit_ids(self):
        cat = json.loads(cli("catalog", "--repo", self.r.dir, "--path", "core").stdout)
        cat["fixes"][0]["parents"] = [f"--output={self.target}"]
        path = self.r.dir / "catalog.json"
        path.write_text(json.dumps(cat), encoding="utf-8", newline="\n")
        out = cli("szz", "--repo", self.r.dir, "--catalog", path, check=False)
        self.assertEqual(out.returncode, 1, out.stderr)
        self.assertFalse(self.target.exists())

    def test_szz_refuses_an_option_as_release_tag_glob(self):
        cat = self.r.dir / "catalog.json"
        cli("catalog", "--repo", self.r.dir, "--path", "core", "--out", cat)
        out = cli("szz", "--repo", self.r.dir, "--catalog", cat, "--release-tags", "--points-at=HEAD", check=False)
        self.assertEqual(out.returncode, 1, out.stderr)


if __name__ == "__main__":
    unittest.main()


class ShallowClone(unittest.TestCase):
    """A shallow clone's cut history would make its boundary commit look like an introducer."""

    def test_catalog_and_szz_refuse_a_shallow_clone(self):
        r = SyntheticRepo()
        d = Path(tempfile.mkdtemp(prefix="bug-age-shallow-"))
        try:
            full = d / "catalog.json"
            cli("catalog", "--repo", r.dir, "--path", "core", "--out", full)
            run_git(d, ["clone", "-q", "--depth", "2", f"file://{r.dir}", "clone"], "2025-01-01T00:00:00Z")
            out = cli("catalog", "--repo", d / "clone", "--path", "core", check=False)
            self.assertEqual(out.returncode, 1, out.stderr)
            self.assertIn("shallow", out.stderr)
            out = cli("szz", "--repo", d / "clone", "--catalog", full, check=False)
            self.assertEqual(out.returncode, 1, out.stderr)
            self.assertIn("shallow", out.stderr)
        finally:
            r.cleanup()
            shutil.rmtree(d, ignore_errors=True)
