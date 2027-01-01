"""Tests with recorded data and local repositories, without network."""

import datetime as dt
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import release_list as lists

AFAKT, AWERK = lists.PRODUCTS["afakt"], lists.PRODUCTS["awerk"]
DATA = Path(__file__).parent / "testdata"
TAGS = (DATA / "ls-remote.txt").read_text()
NEWEST = "4fea927a49f37b1909e469ab873ca54fb9494718"
SIGNED = dt.datetime(2026, 12, 23, 16, 39, 51, tzinfo=dt.timezone.utc)
HOUR = dt.timedelta(hours=1)
# A stand-in for release-list, which records what it was asked to sign.
FAKE = '#!/bin/sh\n[ "$RELEASE_LIST_KEY" = good ] || exit 1\n[ "$1" != list ] || shift\necho "$@" >> "$3/metadata/timestamp.json"\n'


def setUpModule():
    # Hooks export repository paths that would redirect even git init and push.
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env = mock.patch.dict(os.environ, clean, clear=True)
    env.start()
    unittest.addModuleCleanup(env.stop)


class Decisions(unittest.TestCase):
    def test_newest_finished_release_by_commit_count(self):
        self.assertEqual(lists.candidates(TAGS)[0], (1898, "v0.1.0-dev.1898+4fea927", NEWEST))
        unsigned = "a" * 40 + "\trefs/tags/v0.1.0-dev.2000+aaaaaaa\n"
        wrong = "b" * 40 + "\trefs/tags/v0.1.0-dev.2001+ccccccc^{}\n"
        self.assertEqual(lists.candidates(TAGS + unsigned + wrong)[0][0], 1898)
        self.assertEqual(lists.candidates(unsigned), [])

    def test_recorded_list(self):
        self.assertEqual(lists.listed(DATA / "list"), (1898, SIGNED))

    def test_what_is_due(self):
        for count, age, rotate, want in (
            (1899, 0, [], "publish"), (1898, 6, [], "nothing"), (1898, 7, [], "renew"),
            (1817, 1, [], "nothing"), (1898, 1, ["2.root.json"], "renew"),
        ):
            got = lists.decide(1898, count, SIGNED, rotate, SIGNED + age * HOUR)
            self.assertEqual(got, want, (count, age, rotate))

    def test_awerk_verifies_each_archive_without_unpacking_it(self):
        platforms = ("darwin_arm64", "linux_amd64", "windows_amd64")
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(lists, "run") as run:
            run.return_value = "sha256:abc"
            archives = [Path(folder, AWERK.archive(platform)) for platform in platforms]
            for archive in archives:
                archive.write_bytes(b"opaque bytes")
            found = lists.fetch(AWERK, "v0.1.0-dev.1898+4fea927", NEWEST, 1898, Path(folder))
        self.assertEqual(set(found["platforms"]), set(platforms))
        verified = [call.args[-1] for call in run.call_args_list if call.args[:2] == ("cosign", "verify-blob")]
        self.assertCountEqual(verified, [str(archive) for archive in archives])

    def test_release_describes_the_pulled_files(self):
        with tempfile.TemporaryDirectory() as temp:
            for platform in AFAKT.platforms:
                Path(temp, f"afakt-{platform}.tar.gz").write_bytes(b"abc")
            found = lists.release(AFAKT, "v1", NEWEST, 7, "sha256:f00", Path(temp))
        self.assertEqual(set(found["platforms"]), set(AFAKT.platforms))
        self.assertEqual((found["commit"], found["sequence"]), (NEWEST, 7))
        self.assertEqual(found["platforms"]["linux_amd64"], {
            "address": "ghcr.io/tbhb-dev/afakt-bundle@sha256:f00", "size": 3,
            "digest": "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"})


class Branch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = mock.patch.dict(os.environ, {"RELEASE_LIST_KEY": "good"})
        env.start()
        self.addCleanup(env.stop)
        self.temp = Path(temp.name)
        self.remote, self.reviewed = str(self.temp / "remote"), self.temp / "root"
        self.new, self.program = self.temp / "release.json", self.temp / "release-list"
        self.reviewed.mkdir()
        self.program.write_text(FAKE)
        self.program.chmod(0o755)
        lists.run("git", "init", "-q", "--bare", self.remote)

    def git(self, *command, **options):
        return lists.run("git", f"--git-dir={self.remote}", *command, **options)

    def sign(self, product=AFAKT):
        lists.sign(product, self.remote, self.reviewed, self.new, str(self.program))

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
        with self.assertRaises(lists.subprocess.CalledProcessError):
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
        self.assertEqual(lists.pending(self.reviewed, self.reviewed), [])
        self.root(2)
        self.sign()
        self.assertEqual(self.git("log", "--format=%s", f"{before.strip()}..published"),
                         "chore: take 2.root.json\n")

    def test_find(self):
        output, run = self.temp / "out/release.json", lists.run

        def recorded(*command, **options):
            return TAGS if AFAKT.repo in command else run(*command, **options)

        with mock.patch.object(lists, "run", recorded), \
                mock.patch.object(lists, "fetch", return_value={"sequence": 1898}):
            find = lambda hours: lists.find(AFAKT, self.remote, self.reviewed, output, SIGNED + hours * HOUR)
            self.assertEqual(find(0), ("nothing", False))
            self.root(1)
            self.assertEqual(find(0), ("publish", True))
            self.assertEqual(output.read_text(), '{"sequence": 1898}')
            # Put the recorded list on the branch, as a first run would.
            seed = self.temp / "seed"
            lists.shutil.copytree(DATA / "list", seed / "afakt/metadata")
            (seed / "afakt/metadata/1.root.json").write_text("{}")
            run("git", "init", "-q", "--initial-branch=published", str(seed))
            run("git", "remote", "add", "origin", self.remote, cwd=seed)
            lists.commit(AFAKT, seed, "seed")
            run("git", "push", "-q", "origin", "published", cwd=seed)
            self.assertEqual(find(1), ("nothing", True))
            self.assertEqual(find(7), ("renew", True))

    def test_awerk_starts_alongside_afakt_and_cannot_restart_after_loss(self):
        self.first()
        old = self.git("rev-parse", "published").strip()
        self.new.write_text("{}")
        self.sign(AWERK)
        self.assertEqual(self.git("rev-parse", "published^"), old + "\n")
        self.assertEqual(self.git("diff", old, "published", "--", "afakt/"), "")
        self.assertEqual(self.git("tag").splitlines(), ["published-started", "published-started-awerk"])
        self.assertIn("publish --dir", self.git("show", "published:awerk/metadata/timestamp.json"))
        self.git("update-ref", "refs/heads/published", old)
        with self.assertRaisesRegex(SystemExit, "no awerk list"):
            self.sign(AWERK)

    def test_awerk_retries_a_rejected_push_from_the_winners_head(self):
        self.first()
        old = self.git("rev-parse", "published")
        winner = []
        run = lists.run

        def race(*command, **options):
            if "push" in command and not winner:
                winner.append(None)
                lists.sign(AFAKT, self.remote, self.reviewed, self.temp / "absent", str(self.program))
                winner[0] = self.git("rev-parse", "published")
            return run(*command, **options)

        self.new.write_text("{}")
        with mock.patch.object(lists, "run", race):
            self.sign(AWERK)
        self.assertNotEqual(winner[0], old)
        self.assertEqual(self.git("rev-parse", "published^"), winner[0])
        self.assertEqual(self.git("diff", winner[0].strip(), "published", "--", "afakt/"), "")
        self.git("cat-file", "-e", "published:awerk/metadata/timestamp.json")

    def test_awerk_find_waits_for_first_root_and_signed_tag(self):
        output = self.temp / "descriptor"
        run = lists.run

        def unsigned(*command, **options):
            if AWERK.repo in command:
                return f"{NEWEST}\trefs/tags/v0.1.0-dev.1898+4fea927^{{}}\n" if "ls-remote" in command else ""
            if "rev-parse" in command:
                return NEWEST
            return run(*command, **options)

        with mock.patch.object(lists, "newest") as newest:
            self.assertEqual(lists.find(AWERK, self.remote, self.reviewed, output, SIGNED), ("nothing", False))
            newest.assert_not_called()
        self.root(1)
        with mock.patch.object(lists, "run", unsigned):
            self.assertEqual(lists.find(AWERK, self.remote, self.reviewed, output, SIGNED), ("nothing", False))
        self.assertFalse(output.exists())

    def test_pages_checkout_is_inside_one_shared_deploy_lock(self):
        for product in (AFAKT, AWERK):
            workflow = DATA.parents[1] / ".github/workflows" / f"{product.name}.yml"
            deploy = workflow.read_text().split("\n  deploy:\n")[1]
            self.assertRegex(deploy, r"(?s)concurrency:\s+group: releases-pages\s+"
                                    r"cancel-in-progress: false\s+steps:.*ref: published.*upload-pages-artifact")


if __name__ == "__main__":
    unittest.main()
