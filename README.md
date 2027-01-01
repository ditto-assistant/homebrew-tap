# Ditto Homebrew tap

Install the `heyditto` command from Ditto's company tap:

```sh
brew tap ditto-assistant/tap
brew install ditto-assistant/tap/heyditto
heyditto --version
heyditto --help
heyditto review local --preview
```

The preview inspects your current Git checkout without login, upload or inference.
Actual reviews and other connected commands require your own Ditto login and may
incur usage charges. This is a company tap, with no Homebrew core submission or
acceptance implied. macOS and Linux are validation targets; see Actions for the
specific runner architectures actually tested.

The formula installs the published `@heyditto/cli` npm tarball, checks SHA256,
uses its exact source commit's checksummed dependency lock and runs `npm ci`
with production dependencies and lifecycle scripts disabled. npm verifies each
locked dependency's integrity. Optional platform dependencies remain optional.
Only `heyditto` is linked, avoiding the macOS `/usr/bin/ditto` command.
Node is provided by Homebrew `node@24`, with the CLI's supported minimum checked
at install time. The wrapper uses that Node explicitly, regardless of shell PATH.

## Upgrades, collisions and removal

```sh
brew update
brew upgrade ditto-assistant/tap/heyditto
brew test ditto-assistant/tap/heyditto
brew uninstall ditto-assistant/tap/heyditto
brew untap ditto-assistant/tap
```

If an npm installation already owns `heyditto`, inspect `command -v heyditto`
and `npm list --global @heyditto/cli` first. Choose one owner; remove the npm
installation with its own package manager before linking Homebrew. Do not use
`brew link --overwrite` to hide the collision. Uninstall leaves your account
configuration and Homebrew dependencies alone.

Homebrew owns the installed files and upgrades. The launcher invokes
`dist/entry.js` with `HEYDITTO_INSTALL_METHOD=homebrew` and
`HEYDITTO_NO_UPDATE=1`; `libexec/INSTALL_METHOD` also contains `homebrew`.
The CLI updater honors this contract and detects the Homebrew Cellar, keeping
self-updates ineligible and directing upgrades to
`brew upgrade ditto-assistant/tap/heyditto`.

## Release maintenance

Owner: Ditto CLI maintainers (Peyton Spencer); tracked by DITTO-1546.

### Automated npm release sync

The `Sync HeyDitto CLI release` workflow (`.github/workflows/heyditto-release.yml`)
polls the public npm registry hourly (and supports manual `workflow_dispatch`
with `dry_run`). When a newer stable `@heyditto/cli` version is live on npm, it:

1. Verifies npm SHA-512 integrity, SLSA provenance (or `gitHead`) matching the
   published `vX.Y.Z` Git tag, source `package-lock.json` parity, and embedded
   `dist/update-lock.json` integrity match.
2. Opens one PR per version using only the built-in `GITHUB_TOKEN` (no
   cross-repository PAT, GitHub App grant, or npm token).
3. Runs the full `Formula validation` workflow (`generator`, `macos-15`, and
   `ubuntu-24.04` `brew install`, `brew test`, `brew audit`, `brew uninstall`)
   against the PR's exact head SHA.
4. Waits up to 15 minutes for exact-head `ditto-code[bot]` `APPROVED` and zero
   unresolved review threads, then squash-merges. A PR with requested changes
   stays open for review, and a closed PR stays closed.

### Manual formula updates

1. Finish the CLI semantic-release workflow and confirm the exact version is
   approved and live on npm. Never update from an unmerged branch, anticipated
   version, or tag alone.
2. In a fresh tap branch run `python3 scripts/update-formula.py X.Y.Z`. It
   checks npm SHA-512, SLSA provenance / `gitHead`, matching release tag,
   source `package-lock.json`, and `dist/update-lock.json`, then pins source
   SHA-256, lockfile SHA-256, source commit, and supported Node minimum. Its
   checks remain active under Python optimization. It refuses changed
   executable layout, license, or unsupported Node conventions.
3. Review the actual package changes, including updater ownership and any
   native dependency requirements. Install and run `brew test` and `brew audit`.
4. Push a PR, wait for macOS/Linux install tests and Ditto Review, then merge
   at the validated head. Publication to npm must precede promotion in the tap.

The `Prepare published release update` workflow also remains available to
export a reviewable patch artifact for an exact published version.

CI installs the candidate tap from its checked-out PR tree and exercises the
installed command, including a disposable Git preview with Node networking
blocked, without login or paid inference. It also uninstalls the package and
checks that the linked executable disappeared. No Depot workflow exists here.

## Rollback

Before upgrading, `brew pin heyditto` can hold the current version (unpin before
an intended upgrade). To restore an earlier release, revert the formula update
in a PR, preserving that release's artifact and lock checksums; validate and merge
it, then run `brew update && brew reinstall ditto-assistant/tap/heyditto`.
`brew upgrade` alone will not downgrade. Homebrew's cached old keg is not a
reliable rollback plan after cleanup. Never change npm's published artifact or
force-push tap history. Emergency local rollback can install a reviewed historical
formula through a separate local tap, keeping its dependency pins together.

## Local validation in an isolated prefix

A secondary Homebrew checkout under ignored `.tmp/` keeps this task's keg,
symlinks and tap away from the workstation's main Homebrew installation.
Nonstandard prefixes may build dependencies from source. The implementation
validation used a checksum-verified official Node 24.22.1 archive in that prefix,
then `brew install --ignore-dependencies --build-from-source` for the formula;
this checks the real formula and command but does not prove normal Homebrew
Node dependency installation. CI uses normal dependency resolution in standard
prefixes to cover that separate path. No account configuration is copied.
