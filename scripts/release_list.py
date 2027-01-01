#!/usr/bin/env python3
"""Find and sign releases for the lists served by this repository."""

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

ISSUER = "https://token.actions.githubusercontent.com"
BRANCH = "published"


@dataclass(frozen=True)
class Product:
    name: str
    root: str
    started: str
    signer: tuple[str, ...]
    platforms: dict[str, tuple[str, ...] | None]
    require_signed_tag: bool = False

    @property
    def repo(self):
        return f"https://github.com/tbhb-dev/{self.name}"

    @property
    def bundle(self):
        return f"ghcr.io/tbhb-dev/{self.name}-bundle"

    @property
    def identity(self):
        return self.repo + "/.github/workflows/release.yml@refs/heads/main"

    def archive(self, platform):
        return f"{self.name}-{platform}.tar.gz"


AWERK_PROGRAMS = ("awerk", "awerk-server", "awerk-worker", "awerkup")
PRODUCTS = {
    "afakt": Product("afakt", "root", "published-started", ("release-list",), {
        # afakt verifies the signed archives as a whole.
        "linux_amd64": None,
        "linux_arm64": None,
        "darwin_arm64": None,
        "windows_amd64": None,
    }),
    "awerk": Product("awerk", "root/awerk", "published-started-awerk", ("awerk-release", "list"), {
        "darwin_arm64": AWERK_PROGRAMS,
        "linux_amd64": AWERK_PROGRAMS,
        "windows_amd64": ("awerk-worker",),
    }, require_signed_tag=True),
}

# Only the peeled line of an annotated tag, as a signed tag is, ends in ^{}.
TAG = re.compile(r"refs/tags/(v\d+\.\d+\.0-dev\.(\d+)\+([0-9a-f]{7,40}))\^\{\}")


def run(*command, **options):
    """Run a program, without the signing key, and return its output."""
    env = {k: v for k, v in os.environ.items() if k != "RELEASE_LIST_KEY"}
    options = {"env": env, "check": True, "text": True, **options}
    return subprocess.run(command, stdout=subprocess.PIPE, **options).stdout


def candidates(ls_remote):
    """Annotated release tags, newest first: (count, tag, commit)."""
    lines = (line.partition("\t") for line in ls_remote.splitlines())
    matches = ((TAG.fullmatch(ref), commit) for commit, _, ref in lines)
    return sorted(((int(m[2]), m[1], c) for m, c in matches if m and c.startswith(m[3])),
                  reverse=True)


def newest(product, temp):
    """Find a finished release. Cosign separately verifies its build identity."""
    found = candidates(run("git", "ls-remote", "--tags", product.repo))
    if product.require_signed_tag and found:
        tags = temp / "tags"
        run("git", "init", "-q", str(tags))
        for count, tag, commit in found:
            ref = f"refs/tags/{tag}"
            run("git", "fetch", "-q", "--depth=1", "--no-tags", product.repo,
                f"{ref}:{ref}", cwd=tags)
            if run("git", "rev-parse", f"{ref}^{{}}", cwd=tags).strip() != commit:
                sys.exit(f"{tag} moved while it was being checked")
            if run("git", "for-each-ref", "--format=%(contents:signature)", ref, cwd=tags).strip():
                return count, tag, commit
        return None
    return next(iter(found), None)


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
        sys.exit(f"reviewed roots skip a version after {last}")
    return [new[version] for version in later]


def decide(sequence, count, signed_at, rotate, now):
    if count > sequence:
        return "publish"
    if rotate or now - signed_at > dt.timedelta(hours=6):
        return "renew"
    return "nothing"


def release(product, tag, commit, count, artifact, pulled):
    """The release in the form that release-list publish reads."""
    platforms = {}
    for platform in product.platforms:
        data = (pulled / product.archive(platform)).read_bytes()
        platforms[platform] = {
            "address": f"{product.bundle}@{artifact}",
            "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
    return {"version": tag, "commit": commit, "sequence": count,
            "identity": product.identity, "platforms": platforms}


def fetch(product, tag, commit, count, pulled):
    """Pull the tag's bundles by digest, check each one and describe them."""
    artifact = run("oras", "resolve", f"{product.bundle}:{tag.replace('+', '_')}").strip()
    run("oras", "pull", "--output", str(pulled), f"{product.bundle}@{artifact}")
    for platform, programs in product.platforms.items():
        bundle = str(pulled / product.archive(platform))
        # The workflow's commit ties the bundle to this tag, not to an older one.
        run("cosign", "verify-blob", "--bundle", bundle + ".sigstore.json",
            "--certificate-identity", product.identity, "--certificate-oidc-issuer", ISSUER,
            "--certificate-github-workflow-sha", commit, bundle)
        if programs is not None:
            suffix = ".exe" if platform.startswith("windows_") else ""
            expected = sorted(["LICENSE", *(name + suffix for name in programs)])
            with tarfile.open(bundle, "r:gz") as archive:
                members = archive.getmembers()
            if not all(member.isfile() for member in members) or sorted(
                    member.name for member in members) != expected:
                sys.exit(f"{product.archive(platform)} must carry {', '.join(expected)}")
    return release(product, tag, commit, count, artifact, pulled)


def checkout(product, remote, directory):
    """Return whether this list exists and which branch head we started from."""
    names = [f"refs/tags/{item.started}" for item in PRODUCTS.values()]
    branch = f"refs/heads/{BRANCH}"
    refs = {ref: sha for sha, ref in
            (line.split() for line in run("git", "ls-remote", remote, branch, *names).splitlines())}
    if branch in refs:
        run("git", "clone", "-q", "--depth=1", f"--branch={BRANCH}", remote, str(directory))
        folder = directory / product.name
        metadata = folder / "metadata"
        started = (metadata / "timestamp.json").is_file() and bool(roots(metadata))
        if not started and (folder.exists() or f"refs/tags/{product.started}" in refs
                            or not any((directory / item.name).is_dir() for item in PRODUCTS.values())):
            sys.exit(f"the {BRANCH} branch has no {product.name} list: restore it from its history")
        return started, run("git", "rev-parse", "HEAD", cwd=directory).strip()
    if refs:
        sys.exit(f"the {BRANCH} branch is gone: restore it")
    run("git", "init", "-q", f"--initial-branch={BRANCH}", str(directory))
    run("git", "remote", "add", "origin", remote, cwd=directory)
    return False, ""


def find(product, remote, reviewed, output, now):
    """Return what to do and whether there is a list to deploy."""
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp, "list")
        started, _ = checkout(product, remote, directory)
        if (not started or product.require_signed_tag) and not (reviewed / "1.root.json").is_file():
            print(f"::notice::nothing to do until {product.root}/1.root.json is on main")
            return "nothing", False
        found = newest(product, Path(temp))
        if found is None:
            if not product.require_signed_tag:
                sys.exit(f"{product.name} has no finished release")
            print(f"::notice::{product.name} has no signed release")
            return "nothing", False
        count, tag, commit = found
        action = "publish"
        if started:
            metadata = directory / product.name / "metadata"
            sequence, signed_at = listed(metadata)
            action = decide(sequence, count, signed_at, pending(metadata, reviewed), now)
        if action == "publish":
            found = fetch(product, tag, commit, count, Path(temp, "pulled"))
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(found))
        print(f"{action}: newest release is {tag}")
        return action, started or action != "nothing"


def commit(product, directory, message):
    run("git", "add", "--all", cwd=directory)
    if run("git", "status", "--porcelain", cwd=directory):
        run("git", "-c", f"user.name={product.name} list", "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-q", "-m", message, cwd=directory)


def sign(product, remote, reviewed, new_release, program):
    """Take new roots, then publish or renew, and push only if all succeeded."""
    for _ in range(3):
        if sign_once(product, remote, reviewed, new_release, program):
            return
    sys.exit(f"the {BRANCH} branch kept moving while signing")


def sign_once(product, remote, reviewed, new_release, program):
    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp, "list")
        started, head = checkout(product, remote, directory)
        folder = directory / product.name
        metadata = folder / "metadata"

        def release_list(command, *flags):
            key = {"RELEASE_LIST_KEY": os.environ["RELEASE_LIST_KEY"]}
            root = roots(metadata)
            run(program, *product.signer[1:], command, "--dir", str(folder),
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
            commit(product, directory, f"chore: take {root.name}")
        if new_release.is_file():
            release_list("publish", "--release", str(new_release.resolve()))
            commit(product, directory, "chore: publish a release")
        elif not rotate:
            release_list("renew")
            commit(product, directory, "chore: renew the list")
        refs = [BRANCH]
        if not started:
            # The tag outlives the branch, so a lost branch never restarts the list.
            run("git", "tag", product.started, cwd=directory)
            refs.append(f"refs/tags/{product.started}")
        helper = '!f() { echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
        try:
            run("git", "-c", "credential.helper=", "-c", "credential.helper=" + helper,
                "push", "-q", "--atomic", "origin", *refs, cwd=directory)
        except subprocess.CalledProcessError:
            current = run("git", "ls-remote", remote, f"refs/heads/{BRANCH}").partition("\t")[0]
            if current == head:
                raise
            print(f"{BRANCH} moved while signing; retrying on its new head")
            return False
        return True


def main(name, step):
    product = PRODUCTS[name]
    remote, reviewed = os.environ["LIST_REMOTE"], Path(product.root).resolve()
    new_release = Path("out/release/release.json")
    if step == "find":
        action, deploy = find(product, remote, reviewed, new_release, dt.datetime.now(dt.timezone.utc))
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write(f"action={action}\ndeploy={str(deploy).lower()}\n")
    elif step == "sign":
        program = Path("out/program", product.signer[0]).resolve()
        sign(product, remote, reviewed, new_release, str(program))
    else:
        sys.exit("usage: release_list.py afakt|awerk find|sign")


if __name__ == "__main__":
    main(*sys.argv[1:])
