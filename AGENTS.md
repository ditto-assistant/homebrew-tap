# Tap maintenance

Keep formula updates tied to published npm artifacts verified via SHA-512,
SLSA provenance (or `gitHead`) matching the GitHub release tag, source
`package-lock.json` parity, and `dist/update-lock.json` integrity. Run the
generator, review its diff, then run actual `brew install`, `brew test`, and
`brew audit` against the candidate tap tree. CI covers macOS and Linux. Never
run connected/inference commands in tests. Keep Homebrew ownership markers
(`HEYDITTO_INSTALL_METHOD=homebrew`, `HEYDITTO_NO_UPDATE=1`,
`libexec/INSTALL_METHOD`) and check future CLI updaters honor them. Use PRs
and current-head review. Do not add publishing tokens or cross-repository app
grants as a workaround; automated release sync uses only the built-in
`GITHUB_TOKEN` and requires macOS/Linux validation plus exact-head Ditto
approval before merging.
