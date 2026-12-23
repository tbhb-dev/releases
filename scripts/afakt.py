#!/usr/bin/env python3
"""The steps of the afakt list workflow that decide something."""

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

AFAKT = "https://github.com/tbhb-dev/afakt"
BUNDLE = "ghcr.io/tbhb-dev/afakt-bundle"
IDENTITY = AFAKT + "/.github/workflows/release.yml@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"
PLATFORMS = ("linux_amd64", "linux_arm64", "darwin_arm64", "windows_amd64")
BRANCH, STARTED = "published", "published-started"
# Only the peeled line of an annotated tag, as a signed tag is, ends in ^{}.
TAG = re.compile(r"refs/tags/(v\d+\.\d+\.0-dev\.(\d+)\+([0-9a-f]{7,40}))\^\{\}")


def run(*command, **options):
    """Run a program, without the signing key, and return its output."""
    env = {k: v for k, v in os.environ.items() if k != "RELEASE_LIST_KEY"}
    options = {"env": env, "check": True, "text": True, **options}
    return subprocess.run(command, stdout=subprocess.PIPE, **options).stdout


def newest(ls_remote):
    """The finished release with the most commits: (count, tag, commit)."""
    lines = (line.partition("\t") for line in ls_remote.splitlines())
    matches = ((TAG.fullmatch(ref), commit) for commit, _, ref in lines)
    found = [(int(m[2]), m[1], c) for m, c in matches if m and c.startswith(m[3])]
    if not found:
        sys.exit("afakt has no finished release")
    return max(found)


def signed(folder, name):
    return json.loads((folder / name).read_text())["signed"]


def listed(folder):
    """The newest listed sequence, and when the timestamp was signed."""
    stamp = signed(folder, "timestamp.json")
    version = stamp["meta"]["snapshot.json"]["version"]
    version = signed(folder, f"{version}.snapshot.json")["meta"]["dev.json"]["version"]
    latest = signed(folder, f"{version}.dev.json")["targets"]["dev/latest.json"]
    expires = dt.datetime.strptime(stamp["expires"], "%Y-%m-%dT%H:%M:%S%z")
    # release-list gives a timestamp one day.
    return latest["custom"]["release"]["sequence"], expires - dt.timedelta(days=1)


def roots(folder):
    """The files named <number>.root.json, by number."""
    found = ((re.fullmatch(r"([1-9][0-9]*)\.root\.json", path.name), path)
             for path in folder.glob("*.root.json"))
    return {int(match[1]): path for match, path in found if match}


def pending(published, reviewed):
    """The reviewed roots that follow the newest published one, in order."""
    new, last = roots(reviewed), max(roots(published))
    later = sorted(version for version in new if version > last)
    if later != list(range(last + 1, last + 1 + len(later))):
        sys.exit(f"root/ skips a version after {last}")
    return [new[version] for version in later]


def decide(sequence, count, signed_at, rotate, now):
    if count > sequence:
        return "publish"
    if rotate or now - signed_at > dt.timedelta(hours=6):
        return "renew"
    return "nothing"


def release(tag, commit, count, artifact, pulled):
    """The release in the form that release-list publish reads."""
    platforms = {}
    for platform in PLATFORMS:
        data = (pulled / f"afakt-{platform}.tar.gz").read_bytes()
        platforms[platform] = {
            "address": f"{BUNDLE}@{artifact}",
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
    return {"version": tag, "commit": commit, "sequence": count,
            "identity": IDENTITY, "platforms": platforms}


def fetch(tag, commit, count, pulled):
    """Pull the tag's bundles by digest, check each one and describe them."""
    artifact = run("oras", "resolve", f"{BUNDLE}:{tag.replace('+', '_')}").strip()
    run("oras", "pull", "--output", str(pulled), f"{BUNDLE}@{artifact}")
    for platform in PLATFORMS:
        bundle = str(pulled / f"afakt-{platform}.tar.gz")
        # The workflow's commit ties the bundle to this tag, not to an older one.
        run("cosign", "verify-blob", "--bundle", bundle + ".sigstore.json",
            "--certificate-identity", IDENTITY, "--certificate-oidc-issuer", ISSUER,
            "--certificate-github-workflow-sha", commit, bundle)
    return release(tag, commit, count, artifact, pulled)


def checkout(remote, directory):
    """A fresh checkout of the list; False before the first one was published."""
    refs = run("git", "ls-remote", remote, f"refs/heads/{BRANCH}", f"refs/tags/{STARTED}")
    if f"refs/heads/{BRANCH}" in refs:
        run("git", "clone", "-q", "--depth=1", f"--branch={BRANCH}", remote, str(directory))
        metadata = directory / "afakt/metadata"
        if not (metadata / "timestamp.json").is_file() or not roots(metadata):
            sys.exit(f"the {BRANCH} branch has no list: restore it from its history")
        return True
    if refs:
        sys.exit(f"the {BRANCH} branch is gone: restore it")
    run("git", "init", "-q", f"--initial-branch={BRANCH}", str(directory))
    run("git", "remote", "add", "origin", remote, cwd=directory)
    return False


def find(remote, reviewed, output, now):
    """Return what to do and whether there is a list to deploy."""
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp, "list")
        started = checkout(remote, directory)
        if not started and not (reviewed / "1.root.json").is_file():
            print("::notice::nothing to do until root/1.root.json is on main")
            return "nothing", False
        count, tag, commit = newest(run("git", "ls-remote", "--tags", AFAKT))
        action = "publish"
        if started:
            metadata = directory / "afakt/metadata"
            sequence, signed_at = listed(metadata)
            action = decide(sequence, count, signed_at, pending(metadata, reviewed), now)
        if action == "publish":
            found = fetch(tag, commit, count, Path(temp, "pulled"))
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(found))
        print(f"{action}: newest release is {tag}")
        return action, started or action != "nothing"


def commit(directory, message):
    run("git", "add", "--all", cwd=directory)
    if run("git", "status", "--porcelain", cwd=directory):
        run("git", "-c", "user.name=afakt list", "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-q", "-m", message, cwd=directory)


def sign(remote, reviewed, new_release, program):
    """Take new roots, then publish or renew, and push only if all succeeded."""
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp, "list")
        metadata = directory / "afakt/metadata"
        started = checkout(remote, directory)

        def release_list(command, *flags):
            key = {"RELEASE_LIST_KEY": os.environ["RELEASE_LIST_KEY"]}
            root = roots(metadata)
            run(program, command, "--dir", str(directory / "afakt"),
                "--root", str(root[max(root)]), *flags, env=key)

        if not started:
            metadata.mkdir(parents=True)
            shutil.copy(reviewed / "1.root.json", metadata)
        rotate = pending(metadata, reviewed) if started else []
        for root in rotate:
            previous = roots(metadata)
            shutil.copy(root, metadata)
            # One commit, so a new root and its list are never apart.
            release_list("renew", "--previous-root", str(previous[max(previous)]))
            commit(directory, f"chore: take {root.name}")
        if new_release.is_file():
            release_list("publish", "--release", str(new_release.resolve()))
            commit(directory, "chore: publish a release")
        elif not rotate:
            release_list("renew")
            commit(directory, "chore: renew the list")
        refs = [BRANCH]
        if not started:
            # The tag outlives the branch, so a lost branch never restarts the list.
            run("git", "tag", STARTED, cwd=directory)
            refs.append(f"refs/tags/{STARTED}")
        helper = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
        run("git", "-c", "credential.helper=", "-c", "credential.helper=" + helper,
            "push", "-q", "--atomic", "origin", *refs, cwd=directory)


def main(step):
    remote, reviewed = os.environ["LIST_REMOTE"], Path("root").resolve()
    new_release = Path("out/release/release.json")
    if step == "find":
        action, deploy = find(remote, reviewed, new_release, dt.datetime.now(dt.timezone.utc))
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write(f"action={action}\ndeploy={str(deploy).lower()}\n")
    elif step == "sign":
        sign(remote, reviewed, new_release, str(Path("out/program/release-list").resolve()))
    else:
        sys.exit("usage: afakt.py find|sign")


if __name__ == "__main__":
    main(*sys.argv[1:])
