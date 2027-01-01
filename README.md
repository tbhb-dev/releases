# releases

The signed lists of tbhb-dev releases, which programs read to find and check their newest version.

Nothing is published here yet. [`afakt`](https://github.com/tbhb-dev/afakt) comes first, at `https://releases.tbhb.dev/afakt`, in the format of [The Update Framework](https://theupdateframework.io/) (TUF).

## What is signed by what

| Files | Signed by |
| --- | --- |
| `root/N.root.json` on `main`, copied to `afakt/metadata/` on `published` | The root key, which never enters this repository or its workflows. It names the online key. |
| `timestamp.json`, `N.snapshot.json`, `N.targets.json` and `N.dev.json` in `afakt/metadata/` | The online key, `RELEASE_LIST_KEY` in the environment `afakt-list` |
| `afakt/targets/dev/` | Nothing itself: `N.dev.json` records the length and digest of each file |
| The bundles that the list points to, on `ghcr.io` | cosign, as `release.yml` of `tbhb-dev/afakt` on `main`. The workflow checks all four before it lists them. |
| The Git tags of afakt | That workflow's tag key. Their signature isn't checked here. |

## The workflow

`.github/workflows/afakt.yml` runs every 15 minutes, and by hand. It publishes a newer finished release, or renews a list whose timestamp is more than six hours old, or does nothing. [`scripts/release_list.py`](scripts/release_list.py) makes those decisions.

| Job | Permissions | What it does |
| --- | --- | --- |
| `find` | `contents: read` | Decides, and checks a new release. Runs cosign and ORAS on what it downloads. No key. |
| `build` | `contents: read` | Builds `release-list` from the commit in `afakt-commit`, only when there is something to sign. No key. |
| `sign` | `contents: write`, environment `afakt-list` | Runs `release-list` and `git`, and pushes one commit per change to `published`, never with force. Has the key. |
| `deploy` | `contents: read`, `pages: write`, `id-token: write` | Deploys `published` to GitHub Pages. No key. |

A run that fails shows as failed. A `sign` job that fails pushes nothing. A newest release that fails a check also stops renewals, so the list expires a day after its last signature.

## When was the list last renewed?

```sh
git fetch origin published
git log -1 --format='%cI %s' origin/published
```

A timestamp expires a day after it was signed. `expires` in `https://releases.tbhb.dev/afakt/metadata/timestamp.json` shows what is deployed.

## Changes by hand

- **A new root file** goes to `root/N.root.json` on `main` through a reviewed pull request. The next run signs the list again and commits both together. When it replaces the online key, change `RELEASE_LIST_KEY` too: runs fail until both are in place.
- **New afakt code** reaches the key only through a reviewed change of `afakt-commit`.
- **`published` is the only record of the list.** Never fill it from the website: an old copy rewinds the list. The first run also tags `published-started`, so a lost branch is an error until someone restores it.

Run the tests with `python3 -m unittest discover -s scripts`.
