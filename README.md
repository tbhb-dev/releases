# releases

The signed lists of tbhb-dev releases use [The Update Framework](https://theupdateframework.io/) (TUF). Programs read the lists to find and check their newest version.

| Product | List | Reviewed roots | Signing environment | Signer pin | First publication tag |
| --- | --- | --- | --- | --- | --- |
| [afakt](https://github.com/tbhb-dev/afakt) | [releases.tbhb.dev/afakt](https://releases.tbhb.dev/afakt) | `root/N.root.json` | `afakt-list` | `afakt-commit` | `published-started` |
| [awerk](https://github.com/tbhb-dev/awerk) | [releases.tbhb.dev/awerk](https://releases.tbhb.dev/awerk) | `root/awerk/N.root.json` | `awerk-list` | `awerk-commit` | `published-started-awerk` |

## What is signed by what

| Files | Signed by |
| --- | --- |
| Reviewed roots on `main`, copied to each product's `metadata/` on `published` | The product's offline root key, which names its online key. |
| `timestamp.json`, `N.snapshot.json`, `N.targets.json` and `N.dev.json` in `metadata/` | `RELEASE_LIST_KEY` in the product's signing environment. |
| Release descriptors under `targets/dev/` | `N.dev.json` authenticates each descriptor's length and digest. |
| The bundles the list points to in GHCR | Keyless cosign from the product's `release.yml` on `main`. The workflow checks the bundle for every listed platform against the release commit. |
| Git release tags | The product's release workflow. For awerk, a tag must carry a signature. The bundle checks establish build identity. |

## The workflows

The afakt workflow runs every 15 minutes and the awerk workflow runs every five minutes. Both can also run by hand. They publish a newer finished release, renew a list whose timestamp is more than six hours old, or do nothing. [`scripts/release_list.py`](scripts/release_list.py) makes those decisions. Awerk publishes the `dev` channel and waits for both a reviewed first root and a signed release tag before it signs or deploys. Its list covers `darwin_arm64`, `linux_amd64` and `windows_amd64`. The publisher verifies each archive's signature without unpacking it. Awerk's packer and updater decide which programs it contains.

| Job | Permissions | What it does |
| --- | --- | --- |
| `find` | `contents: read` | Checks the tags and verifies a new release with cosign and ORAS. |
| `build` | `contents: read` | Builds the pinned signer when there is something to sign. |
| `sign` | `contents: write` | Runs `release-list` for afakt or `awerk-release list` for awerk with that product's key, and pushes to `published`. |
| `deploy` | `contents: read`, `pages: write`, `id-token: write` | Holds a lock shared by both workflows from checkout of the current `published` head through GitHub Pages deployment. |

Each signer updates its own directory on `published`. A rejected push retries from the new head when another publication moved the branch. Signing failures leave the branch unchanged. A release that fails verification also stops renewals, so the list expires a day after its last signature.

## When was a list last renewed?

```sh
git fetch origin published
git log -1 --format='%cI %s' origin/published -- awerk/metadata/timestamp.json
```

Use `afakt/metadata/timestamp.json` for afakt. A timestamp expires a day after it was signed. The timestamp at the product's list URL under `metadata/timestamp.json` shows the deployed expiry in `signed.expires`.

## Changes by hand

- Add a new root in the product's reviewed root directory on `main` through a pull request. The next signing run commits the new root and metadata together. When the root replaces the online key, update the product's `RELEASE_LIST_KEY` too.
- Change a signer's commit pin through a reviewed pull request. The signer is the only program that receives the online key.
- Restore a lost list from the history of `published`. Its first publication tag records that the list already exists. A copy from the website may rewind metadata that readers have already seen.

Run the tests with `python3 -m unittest discover -s scripts`.
