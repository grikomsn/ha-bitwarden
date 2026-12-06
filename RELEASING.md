# Releasing

Home Assistant decides everything from `version` in
[`bitwarden_lite/config.yaml`](bitwarden_lite/config.yaml): the version users
see, the image tag the Supervisor pulls, and whether an update is offered.

## Version scheme

```text
<Bitwarden lite tag>[.<revision>]
2026.11.0      Bitwarden lite 2026.11.0
2026.11.0.1    same Bitwarden, first packaging change (scripts, Tailscale, cloudflared, options)
2026.12.0      next Bitwarden lite release (revision resets)
```

Don't use a suffix like `2026.11.0-1`: the Supervisor compares versions with
[AwesomeVersion](https://github.com/ludeeus/awesomeversion), which reads
`-1` as a pre-release, so `2026.11.0-1` sorts *below* `2026.11.0` and users
never see the update. The four-part form sorts correctly (checked with
awesomeversion 25.8.0, the version the Supervisor pins).

## What CI enforces

`Version and changelog` in [CI](.github/workflows/ci.yaml) runs
[`check_version.py`](.github/scripts/check_version.py) on every pull request:

- `version` is the Bitwarden lite tag from the Dockerfile, optionally plus
  `.<revision>`.
- `bitwarden_lite/CHANGELOG.md` has a `## <version>` section.
- If the Dockerfile instructions, `rootfs/`, or the options in `config.yaml`
  changed, `version` must be higher than on `main`. The error message names
  the version to use. Edits to comments, docs, translations and the `image`
  key don't need a bump.

## Bitwarden lite updates (Sync Bitwarden lite)

The [Sync Bitwarden lite workflow](.github/workflows/sync-bitwarden-lite.yaml)
runs every two hours (or from the Actions tab) and keeps one pull request,
`Bitwarden lite <version>`, on the `sync/bitwarden-lite` branch. Its
[script](.github/scripts/sync_bitwarden_lite.py):

1. Takes the newest numeric Bitwarden lite image tag on GHCR that is newer
   than the one in the Dockerfile, as long as the image is published for
   both `amd64` and `arm64`. Release notes come from `bitwarden/self-host`
   (the image's own repository), falling back to `bitwarden/server` for
   hotfix tags that only exist there.
2. Updates the Dockerfile `FROM` (tag and index digest), `version` in
   `config.yaml` (dropping the packaging revision), the version in
   `README.md`, and adds a CHANGELOG section linking each upstream release
   it covers.
3. Turns on auto-merge, so it merges once CI and the smoke test pass and the
   Release workflow publishes it. It labels the PR **needs-review** and
   leaves it for you instead when the upstream year changed, or the upstream
   image's entrypoint, CMD, environment, user, working directory, ports or
   volumes changed, or `bitwarden-lite/entrypoint.sh` or
   `bitwarden-lite/supervisord/` changed. The PR says which. Check those
   against `run.sh`, `follow-logs.sh` and the Dockerfile (see below), then
   merge.

If a newer release comes out while the PR is open, the next run moves the
same PR forward. A month can bring several releases; the Supervisor only
cares that the version goes up.

It needs the `BITWARDEN_SYNC_TOKEN` secret: a fine-grained token for this
repository with Contents and Pull requests set to read and write. A pull
request or merge made with the workflow's own `GITHUB_TOKEN` would start
neither CI nor the Release workflow. When the token expires, the workflow
fails at checkout; create a new one and replace the secret. Auto-merge
waits for the checks that the `main` ruleset requires (`lint`,
`Version and changelog` and both `build` jobs).

## Other dependency updates (Renovate)

[Renovate](renovate.json) opens PRs on Monday mornings (UTC). It no longer
updates Bitwarden lite itself; the sync workflow above does.

| PR | What it changes | What you do |
| --- | --- | --- |
| **GitHub Actions** | Action versions and commit SHAs | Nothing. It merges itself when CI passes. |
| **Tailscale and cloudflared** | Dockerfile tag and digest | Bump `version` to the next revision (CI names it), add a CHANGELOG section, then merge. |

The packaging leans on a few things in Bitwarden lite's image that a release
could change. The sync PR checks them; for a **needs-review** PR, look for
them in its release notes (and in `bitwarden-lite/entrypoint.sh`,
`bitwarden-lite/supervisord/` and the Dockerfile upstream):

- **The entrypoint's environment contract.** `run.sh` exports `BW_DOMAIN`,
  `BW_INSTALLATION_ID`, `BW_INSTALLATION_KEY`, `BW_DB_PROVIDER`,
  `BW_ENABLE_SSL`, `BW_PORT_HTTP`, `BACKUP_DB`, `BW_REAL_IPS` and the
  `globalSettings__*` settings, then execs `/entrypoint.sh`. If upstream
  stops reading one of them, the app's options stop working.
- **supervisord's include folder and logs.** The image includes
  `/etc/supervisor.d/*.ini`; `run.sh` drops `ha-cloudflared.ini` and
  `ha-tailscale.ini` there. `follow-logs.sh` tails the per-service logs
  under `/var/log/bitwarden`.
- **The data folder and port.** `/etc/bitwarden` is the app's data folder
  (`map` in `config.yaml`) and holds the SQLite database; nginx serves plain
  HTTP on 8080, and the watchdog checks `/alive`.

## Publishing

Merging to `main` runs the [Release workflow](.github/workflows/release.yaml)
when `version` has no `v<version>` tag yet. It:

1. Builds `amd64` and `aarch64` images natively with Home Assistant's
   [builder actions](https://github.com/home-assistant/builder) and pushes
   `ghcr.io/grikomsn/{amd64,aarch64}-ha-bitwarden-lite:<version>`.
2. Publishes the multi-arch image `ghcr.io/grikomsn/ha-bitwarden-lite:<version>`
   (and `latest`). Every image is signed with Cosign (keyless, GitHub OIDC).
3. Creates the `v<version>` tag and a GitHub release with the CHANGELOG section.

Tags are never overwritten: if a version is already published, the build is
skipped.

Once `image:` is set in `config.yaml`, there is a window of a few minutes
between the merge and the end of the build where a Supervisor may already
offer the update but can't download it yet. Merge only when CI is green, so
that the release build doesn't fail.

To check a published image's signature (needs Cosign 3 or later; the builder
signs with Cosign 3, and Cosign 2 reports "no signatures found"):

```sh
cosign verify ghcr.io/grikomsn/ha-bitwarden-lite:<version> \
  --certificate-identity-regexp '^https://github\.com/grikomsn/ha-bitwarden/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```
