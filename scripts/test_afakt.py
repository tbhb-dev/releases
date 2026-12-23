"""Tests with recorded data and local repositories, without network."""

import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import afakt

DATA = Path(__file__).parent / "testdata"
TAGS = (DATA / "ls-remote.txt").read_text()
NEWEST = "4fea927a49f37b1909e469ab873ca54fb9494718"
SIGNED = dt.datetime(2026, 12, 23, 16, 39, 51, tzinfo=dt.timezone.utc)
HOUR = dt.timedelta(hours=1)
# A stand-in for release-list, which records what it was asked to sign.
FAKE = '#!/bin/sh\n[ "$RELEASE_LIST_KEY" = good ] || exit 1\necho "$@" >> "$3/metadata/timestamp.json"\n'


class Decisions(unittest.TestCase):
    def test_newest_finished_release_by_commit_count(self):
        self.assertEqual(afakt.newest(TAGS), (1898, "v0.1.0-dev.1898+4fea927", NEWEST))
        unsigned = "a" * 40 + "\trefs/tags/v0.1.0-dev.2000+aaaaaaa\n"
        wrong = "b" * 40 + "\trefs/tags/v0.1.0-dev.2001+ccccccc^{}\n"
        self.assertEqual(afakt.newest(TAGS + unsigned + wrong)[0], 1898)
        with self.assertRaises(SystemExit):
            afakt.newest(unsigned)

    def test_recorded_list(self):
        self.assertEqual(afakt.listed(DATA / "list"), (1898, SIGNED))

    def test_what_is_due(self):
        for count, age, rotate, want in (
            (1899, 0, [], "publish"), (1898, 6, [], "nothing"), (1898, 7, [], "renew"),
            (1817, 1, [], "nothing"), (1898, 1, ["2.root.json"], "renew"),
        ):
            got = afakt.decide(1898, count, SIGNED, rotate, SIGNED + age * HOUR)
            self.assertEqual(got, want, (count, age, rotate))

    def test_release_describes_the_pulled_files(self):
        with tempfile.TemporaryDirectory() as temp:
            for platform in afakt.PLATFORMS:
                Path(temp, f"afakt-{platform}.tar.gz").write_bytes(b"abc")
            found = afakt.release("v1", NEWEST, 7, "sha256:f00", Path(temp))
        self.assertEqual(set(found["platforms"]), set(afakt.PLATFORMS))
        self.assertEqual((found["commit"], found["sequence"]), (NEWEST, 7))
        self.assertEqual(found["platforms"]["linux_amd64"], {
            "address": "ghcr.io/tbhb-dev/afakt-bundle@sha256:f00", "size": 3,
            "digest": "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"})


class Branch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull,
                              "GIT_CONFIG_NOSYSTEM": "1", "RELEASE_LIST_KEY": "good"})
        env.start()
        self.addCleanup(env.stop)
        self.temp = Path(temp.name)
        self.remote, self.reviewed = str(self.temp / "remote"), self.temp / "root"
        self.new, self.program = self.temp / "release.json", self.temp / "release-list"
        self.reviewed.mkdir()
        self.program.write_text(FAKE)
        self.program.chmod(0o755)
        afakt.run("git", "init", "-q", "--bare", self.remote)

    def git(self, *command, **options):
        return afakt.run("git", f"--git-dir={self.remote}", *command, **options)

    def sign(self):
        afakt.sign(self.remote, self.reviewed, self.new, str(self.program))

    def root(self, version):
        (self.reviewed / f"{version}.root.json").write_text("{}")

    def first(self):
        self.root(1)
        self.new.write_text("{}")
        self.sign()
        self.new.unlink()

    def test_first_run_creates_the_branch_and_the_tag(self):
        self.first()
        files = self.git("ls-tree", "-r", "--name-only", "published").split()
        self.assertEqual(files, ["afakt/metadata/1.root.json", "afakt/metadata/timestamp.json"])
        self.assertIn("published-started", self.git("tag"))

    def test_lost_or_empty_branch_never_starts_again(self):
        self.first()
        tree = self.git("mktree", input="").strip()
        empty = self.git("-c", "user.name=t", "-c", "user.email=t@t",
                         "commit-tree", "-m", "empty", tree).strip()
        for change in (("update-ref", "refs/heads/published", empty),
                       ("update-ref", "-d", "refs/heads/published")):
            self.git(*change)
            with self.assertRaises(SystemExit):
                self.sign()

    def test_new_roots_are_taken_one_commit_each(self):
        self.first()
        self.root(2)
        self.root(3)
        self.sign()
        log = self.git("log", "--format=%s", "published").splitlines()
        self.assertEqual(log[:2], ["chore: take 3.root.json", "chore: take 2.root.json"])
        calls = self.git("show", "published:afakt/metadata/timestamp.json").splitlines()
        self.assertEqual([("renew" in c, "3.root" in c, "--previous-root" in c)
                          for c in calls[1:]], [(True, False, True), (True, True, True)])

    def test_failure_pushes_nothing(self):
        self.first()
        before = self.git("rev-parse", "published")
        self.root(2)
        os.environ["RELEASE_LIST_KEY"] = "another"
        with self.assertRaises(afakt.subprocess.CalledProcessError):
            self.sign()
        self.assertEqual(self.git("rev-parse", "published"), before)

    def test_skipped_root_version(self):
        self.first()
        self.root(3)
        with self.assertRaises(SystemExit):
            self.sign()

    def test_other_names_in_root_are_ignored(self):
        self.first()
        before = self.git("rev-parse", "published")
        for name in ("old", "2.bak", "02"):
            self.root(name)
        self.assertEqual(afakt.pending(self.reviewed, self.reviewed), [])
        self.root(2)
        self.sign()
        self.assertEqual(self.git("log", "--format=%s", f"{before.strip()}..published"),
                         "chore: take 2.root.json\n")

    def test_find(self):
        output, run = self.temp / "out/release.json", afakt.run

        def recorded(*command, **options):
            return TAGS if afakt.AFAKT in command else run(*command, **options)

        with mock.patch.object(afakt, "run", recorded), \
                mock.patch.object(afakt, "fetch", return_value={"sequence": 1898}):
            find = lambda hours: afakt.find(self.remote, self.reviewed, output, SIGNED + hours * HOUR)
            self.assertEqual(find(0), ("nothing", False))
            self.root(1)
            self.assertEqual(find(0), ("publish", True))
            self.assertEqual(output.read_text(), '{"sequence": 1898}')
            # Put the recorded list on the branch, as a first run would.
            seed = self.temp / "seed"
            afakt.shutil.copytree(DATA / "list", seed / "afakt/metadata")
            (seed / "afakt/metadata/1.root.json").write_text("{}")
            run("git", "init", "-q", "--initial-branch=published", str(seed))
            run("git", "remote", "add", "origin", self.remote, cwd=seed)
            afakt.commit(seed, "seed")
            run("git", "push", "-q", "origin", "published", cwd=seed)
            self.assertEqual(find(1), ("nothing", True))
            self.assertEqual(find(7), ("renew", True))


if __name__ == "__main__":
    unittest.main()
