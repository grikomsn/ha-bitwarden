"""Move the app to the newest Bitwarden lite release it can safely take.

Run by .github/workflows/sync-bitwarden-lite.yaml (see RELEASING.md). Standard
library only. It:

  1. lists the numeric image tags on GHCR and keeps those newer than the tag
     in the Dockerfile whose multi-arch image (amd64 + arm64) is actually
     published, and that have a release to link to in bitwarden/self-host
     (the image's own repository) or, for hotfix tags that only exist there,
     bitwarden/server;
  2. rewrites the Dockerfile `FROM` (tag and index digest), `version` in
     config.yaml (dropping the packaging revision), the version in README.md
     and a new CHANGELOG section;
  3. decides whether a person has to look first: when the upstream year
     changed, or anything the packaging leans on changed upstream (the
     image's entrypoint, CMD, environment, user, working directory, ports or
     volumes, `bitwarden-lite/entrypoint.sh`, or
     `bitwarden-lite/supervisord/`).

Outputs (to $GITHUB_OUTPUT when set): `version` (empty when already
current), `review` (true/false). The pull request body goes to --body-file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

UPSTREAM = "bitwarden/self-host"
NOTES_FALLBACK = "bitwarden/server"
IMAGE = "ghcr.io/bitwarden/lite"
IMAGE_REPO = "bitwarden/lite"
APP = "bitwarden_lite"
DOCKERFILE = Path(f"{APP}/Dockerfile")
CONFIG = Path(f"{APP}/config.yaml")
CHANGELOG = Path(f"{APP}/CHANGELOG.md")
README = Path("README.md")

FROM_RE = re.compile(
    r"^FROM ghcr\.io/bitwarden/lite:(?P<tag>\d+\.\d+\.\d+)@(?P<digest>sha256:[0-9a-f]{64})$",
    re.M,
)
VERSION_RE = re.compile(r'^version: "[^"]*"$', re.M)
README_RE = re.compile(
    r"(\| \[Bitwarden lite\]\(bitwarden_lite/\) \| Bitwarden lite )\d+\.\d+\.\d+( with built-in)"
)
TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
IMAGE_TAG_RE = re.compile(r"^\d+\.\d+\.\d+$")

INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json"
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)
# What run.sh, the Dockerfile and the smoke test depend on in the upstream
# image's configuration (RELEASING.md, "The packaging leans on ...").
CONFIG_KEYS = ("Entrypoint", "Cmd", "Env", "User", "WorkingDir", "ExposedPorts", "Volumes")
# The base image bumps these on almost every release; the smoke test covers
# them, so they alone are no reason to hold the pull request for a person.
IGNORED_ENV = ("DOTNET_VERSION=", "ASPNET_VERSION=")


def key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def env_changes(old: list[str] | None, new: list[str] | None) -> list[str]:
    """Only the environment variables that differ, as readable pairs."""
    old_map = dict(item.split("=", 1) for item in old or [] if "=" in item)
    new_map = dict(item.split("=", 1) for item in new or [] if "=" in item)
    return [
        f"`{name}`: `{old_map.get(name, 'unset')}` → `{new_map.get(name, 'unset')}`"
        for name in sorted(set(old_map) | set(new_map))
        if old_map.get(name) != new_map.get(name)
    ]


def http(url: str, headers: dict[str, str] | None = None) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "ha-bitwarden-sync", **(headers or {})})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def github(path: str) -> object:
    headers = {"Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = http(f"https://api.github.com/{path}", headers)
    return json.loads(body)


class Registry:
    def __init__(self) -> None:
        body = http(f"https://ghcr.io/token?scope=repository:{IMAGE_REPO}:pull")
        self.auth = {"Authorization": f"Bearer {json.loads(body)['token']}"}

    def get(self, path: str, accept: str | None = None) -> tuple[dict, str]:
        """The JSON at `path` and the sha256 digest of its exact bytes."""
        headers = dict(self.auth)
        if accept:
            headers["Accept"] = accept
        body = http(f"https://ghcr.io/v2/{IMAGE_REPO}/{path}", headers)
        return json.loads(body), f"sha256:{hashlib.sha256(body).hexdigest()}"

    def tags(self) -> list[str]:
        """Every tag on the image, following the registry's Link header."""
        tags: list[str] = []
        last = None
        while True:
            path = "tags/list?n=1000" + (f"&last={last}" if last else "")
            headers = dict(self.auth)
            request = urllib.request.Request(f"https://ghcr.io/v2/{IMAGE_REPO}/{path}", headers=headers)
            with urllib.request.urlopen(request, timeout=60) as response:
                batch = json.loads(response.read()).get("tags") or []
                link = response.headers.get("Link")
            tags += batch
            match = re.search(r"[?&]last=([^&>]+)", link or "")
            if not batch or match is None:
                return tags
            last = match.group(1)

    def index(self, tag: str) -> tuple[str, dict] | None:
        """(digest, index) of a multi-arch tag with amd64 and arm64, else None."""
        try:
            index, digest = self.get(f"manifests/{tag}", INDEX_TYPES)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise
        arches = {m.get("platform", {}).get("architecture") for m in index.get("manifests", [])}
        if not {"amd64", "arm64"} <= arches:
            return None
        return digest, index

    def runtime(self, index: dict) -> tuple[dict, str | None]:
        """The amd64 image's runtime configuration and the commit it was built from."""
        amd64 = next(m for m in index["manifests"] if m["platform"]["architecture"] == "amd64")
        manifest, _ = self.get(f"manifests/{amd64['digest']}", MANIFEST_TYPES)
        blob, _ = self.get(f"blobs/{manifest['config']['digest']}")
        config = blob.get("config", {})
        labels = config.get("Labels") or {}
        return (
            {k: config.get(k) for k in CONFIG_KEYS},
            labels.get("org.opencontainers.image.revision"),
        )


def releases() -> dict[str, dict]:
    """The image repository's stable releases, keyed by version."""
    found = {}
    for page in range(1, 11):
        batch = github(f"repos/{UPSTREAM}/releases?per_page=100&page={page}")
        for release in batch:
            match = TAG_RE.match(release["tag_name"])
            if match and not release["draft"] and not release["prerelease"]:
                found[match.group(1)] = release
        if len(batch) < 100:
            break
    return found


def release_url(version: str, image_releases: dict[str, dict]) -> str | None:
    """Where the release notes for `version` are, or None when there are none."""
    if version in image_releases:
        return f"https://github.com/{UPSTREAM}/releases/tag/v{version}"
    try:
        github(f"repos/{NOTES_FALLBACK}/releases/tags/v{version}")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise
    return f"https://github.com/{NOTES_FALLBACK}/releases/tag/v{version}"


def source_file(revision: str | None, path: str) -> str | None:
    """A file from the image's source at the commit it was built from."""
    if revision is None:
        return None
    try:
        return http(f"https://raw.githubusercontent.com/{UPSTREAM}/{revision}/{path}").decode()
    except urllib.error.HTTPError:
        return None


def supervisord_files(revision: str | None) -> dict[str, str] | None:
    """`bitwarden-lite/supervisord/` as name -> blob sha, to spot any change."""
    if revision is None:
        return None
    try:
        entries = github(f"repos/{UPSTREAM}/contents/bitwarden-lite/supervisord?ref={revision}")
    except urllib.error.HTTPError:
        return None
    return {entry["name"]: entry["sha"] for entry in entries}


def write_output(**values: str) -> None:
    for name, value in values.items():
        print(f"{name}={value}")
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as out:
            for name, value in values.items():
                out.write(f"{name}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--body-file", default="sync-body.md")
    args = parser.parse_args()

    dockerfile = DOCKERFILE.read_text()
    current = FROM_RE.search(dockerfile)
    if current is None:
        print(f"::error file={DOCKERFILE}::No pinned `FROM {IMAGE}:<x.y.z>@sha256:...` line.")
        return 1
    tag = current.group("tag")

    registry = Registry()
    image_releases = releases()
    notes: dict[str, str | None] = {}

    def notes_for(version: str) -> str | None:
        if version not in notes:
            notes[version] = release_url(version, image_releases)
        return notes[version]

    newer = sorted(
        (t for t in registry.tags() if IMAGE_TAG_RE.match(t) and key(t) > key(tag)),
        key=key,
    )
    if not newer:
        print(f"Bitwarden lite {tag} is the newest published image.")
        write_output(version="", review="false")
        return 0

    target = digest = target_index = None
    skipped = []
    for version in reversed(newer):
        if notes_for(version) is None:
            skipped.append((version, "no release notes"))
            print(f"{version}: no release on {UPSTREAM} or {NOTES_FALLBACK}, skipped.")
            continue
        found = registry.index(version)
        if found is None:
            skipped.append((version, "no multi-arch image"))
            print(f"{version}: no multi-arch image on GHCR yet, skipped.")
            continue
        target, (digest, target_index) = version, found
        break
    if target is None:
        print(f"No release newer than {tag} can be taken yet.")
        write_output(version="", review="false")
        return 0

    # Does a person have to look before it ships?
    reasons = []
    if key(target)[0] != key(tag)[0]:
        reasons.append(
            f"The upstream year changed from {key(tag)[0]} to {key(target)[0]}: "
            "read the release notes for what it migrates."
        )
    old_index = registry.index(tag)
    old_revision = new_revision = None
    if old_index is None:
        reasons.append(f"The image for {tag} is gone, so its configuration could not be compared.")
    else:
        old_config, old_revision = registry.runtime(old_index[1])
        new_config, new_revision = registry.runtime(target_index)
        for name in CONFIG_KEYS:
            if name == "Env":
                changes = env_changes(
                    [e for e in old_config["Env"] or [] if not e.startswith(IGNORED_ENV)],
                    [e for e in new_config["Env"] or [] if not e.startswith(IGNORED_ENV)],
                )
                if changes:
                    reasons.append("The image's `Env` changed: " + "; ".join(changes) + ".")
            elif old_config[name] != new_config[name]:
                reasons.append(
                    f"The image's `{name}` changed: `{json.dumps(old_config[name])}` → "
                    f"`{json.dumps(new_config[name])}`."
                )

    if old_index is not None:
        if old_revision is None or new_revision is None:
            reasons.append(
                "The image does not say which commit it was built from, so its "
                "entrypoint and supervisord could not be compared."
            )
        elif old_revision != new_revision:
            diff = f"https://github.com/{UPSTREAM}/compare/{old_revision}...{new_revision}"
            old_entry = source_file(old_revision, "bitwarden-lite/entrypoint.sh")
            new_entry = source_file(new_revision, "bitwarden-lite/entrypoint.sh")
            if old_entry is None or new_entry is None:
                reasons.append("`bitwarden-lite/entrypoint.sh` could not be read at both revisions.")
            elif old_entry != new_entry:
                reasons.append(
                    "`bitwarden-lite/entrypoint.sh` changed "
                    f"([diff]({diff})): check that run.sh still sets the variables it reads "
                    "and does the steps it needs."
                )
            old_supervisord = supervisord_files(old_revision)
            new_supervisord = supervisord_files(new_revision)
            if old_supervisord is None or new_supervisord is None:
                reasons.append("`bitwarden-lite/supervisord/` could not be read at both revisions.")
            elif old_supervisord != new_supervisord:
                reasons.append(
                    "`bitwarden-lite/supervisord/` changed "
                    f"([diff]({diff})): check that run.sh's `ha-*.ini` programs still load "
                    "and follow-logs.sh still tails every log."
                )

    # Rewrite the files.
    DOCKERFILE.write_text(
        FROM_RE.sub(f"FROM {IMAGE}:{target}@{digest}", dockerfile, count=1)
    )
    CONFIG.write_text(VERSION_RE.sub(f'version: "{target}"', CONFIG.read_text(), count=1))
    README.write_text(README_RE.sub(rf"\g<1>{target}\g<2>", README.read_text(), count=1))

    shipped = [v for v in newer if key(v) <= key(target)]
    links = ", ".join(f"[{v}]({notes_for(v)})" for v in shipped if notes_for(v))
    section = f"## {target}\n\n- Bitwarden lite {target}. Release notes: {links}.\n"
    changelog = CHANGELOG.read_text()
    if not re.search(rf"^## {re.escape(target)}\s*$", changelog, re.M):
        head, sep, rest = changelog.partition("\n## ")
        changelog = f"{head.rstrip()}\n\n{section}\n{sep.lstrip()}{rest}" if sep else f"{changelog.rstrip()}\n\n{section}"
        CHANGELOG.write_text(changelog)

    body = [
        f"Bitwarden lite {tag} → **{target}** ({IMAGE}@`{digest}`).",
        "",
        "Release notes: " + links,
        "",
    ]
    if reasons:
        body += ["### Needs a look before merging", ""] + [f"- {r}" for r in reasons]
        body += ["", "See RELEASING.md for what the packaging depends on. Merge by hand once checked."]
    else:
        body += [
            "The image's entrypoint, CMD, environment, user, working directory, ports and "
            "volumes, `bitwarden-lite/entrypoint.sh` and `bitwarden-lite/supervisord/` are "
            "unchanged, so this merges itself once CI (including the smoke test) passes."
        ]
    if skipped:
        names = [f"{v} ({why})" for v, why in skipped[:3]]
        if len(skipped) > 3:
            names.append(f"{len(skipped) - 3} older")
        body += ["", "Not taken yet: " + ", ".join(names) + "."]
    run = os.environ.get("GITHUB_RUN_ID")
    if run:
        repo = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}"
        body += ["", f"_Opened by the [Sync Bitwarden lite]({repo}/actions/runs/{run}) workflow._"]
    Path(args.body_file).write_text("\n".join(body) + "\n")

    write_output(version=target, review="true" if reasons else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())