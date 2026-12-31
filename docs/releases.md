# Desktop release checklist

## Prepare the draft

1. Update the project version in `pyproject.toml` and `uv.lock`. Review the changes since the previous release, including any changes to bundled dependencies and their licenses. The Windows job generates `THIRD-PARTY-NOTICES.txt` from the managed Python distribution, locked wheels and project license. Review [the notices generator](../tools/release_notices.py) when dependencies change.
2. Check the [Desktop builds run](https://github.com/reubenyap/firomm/actions/workflows/desktop.yml) for the intended commit on `main`. Both platforms must pass the tests and launch a fresh extraction of the packaged app. The Windows job also checks the product name, version and original filename.
3. Confirm the commit and version before pushing the matching `vX.Y.Z` tag. Team members must use multi-factor authentication on GitHub. Only the maintainer can create version tags. They cannot be moved or deleted. Both packaging jobs reject a tag that differs from the project version.

A version tag starts a new build. The workflow verifies the checksums and confirms that the tag still points to the tested commit before creating a [draft release](https://github.com/reubenyap/firomm/releases). Draft jobs for the same tag run one at a time. The job checks all pages of releases, including drafts, and leaves an existing release for the tag unchanged. A failed lookup stops the job. Branch, pull request and manual runs produce workflow artifacts only.

## Review and publish

1. Check the draft title, tag and source commit against the successful tag run. Describe the changes, upgrade steps and any trading risks in the release notes.
2. Download both ZIPs, `THIRD-PARTY-NOTICES.txt` and `SHA256SUMS` from the draft. Check all three files against the checksum list. The [desktop build instructions](../README.md#desktop-builds) give the commands for each platform.
3. Extract each ZIP into a fresh folder on its target platform. Launch the app with a disposable [profile](operator.md#files-and-recovery). Verify that it starts offline and review the dependency notices.
4. On Apple silicon, also download the draft ZIP through a browser in a fresh macOS user account. Extract it and open the app in Finder with normal system protections enabled. The build job tests a local archive and does not exercise Gatekeeper on a browser download. If macOS blocks the launch, hold publication and record the alert, macOS version and output of `syspolicy_check distribution FiroMM.app` from the extraction folder. Consult [Apple’s guidance](https://support.apple.com/en-us/102445) before treating a pre-launch denial as an app crash.
5. Publish the reviewed draft manually. Confirm that the [latest release](https://github.com/reubenyap/firomm/releases/latest) offers all four downloads. Published releases are immutable. If a binary needs a correction, release a new version.
