# Windows release signing

The [code signing policy](../README.md#code-signing-policy) covers Firo Market Maker. The repository contains a Windows signing workflow. Our application has been submitted. Windows signing remains disabled pending Foundation approval.

## Application record

1. Review the [Foundation conditions](https://signpath.org/terms), including project reputation, licensing, source availability, manual approval and multi-factor authentication. Check redistribution terms and notices for the bundled Qt, Python and other dependencies. Confirm MFA on both accounts.
2. Publish an initial release in the same portable Windows ZIP format that will be signed. With the repository variable `SIGNPATH_ENABLED` set to `false`, a version tag builds an explicitly unsigned draft. Review the exact archive, checksums, corresponding source and notices before publishing. Keep the **Code signing policy** link in the release notes. A CI artifact or unpublished draft does not establish a public release.
3. Use the public release URL, the matching successful workflow run and verifiable project history in the [Foundation application](https://signpath.org/apply). Do not claim a relationship with the exchanges or any release history that has not been established.

### Project description for the application

[Firo Market Maker](https://github.com/reubenyap/firomm) is a GPL-3.0-only desktop app for the FIRO/USDT spot market. It opens the Real trading screen offline with the vault locked. Orders require an explicit session confirmation. Users can replay recordings, connect public market data and request read-only account snapshots. An authorized session can submit and cancel real limit orders on MEXC or NonKYC. The app has no transfers or withdrawals. The maintainer is [@reubenyap](https://github.com/reubenyap).

The [desktop workflow](https://github.com/reubenyap/firomm/actions/workflows/desktop.yml) builds from source on GitHub-hosted runners with locked dependencies. It tests the application and starts a fresh extraction of the archive before upload. The requested signature is for the project's Windows executable inside the portable ZIP. The Mac app and bundled third-party libraries are outside the request.

## After approval

1. In SignPath, link the GitHub repository as a [trusted build system](https://docs.signpath.io/trusted-build-systems/github). Require origin verification, GitHub-hosted runners, release tags from this repository and manual approval by the named approver. Confirm support for this repository's SHA-256 Git commit IDs with SignPath.
2. Import [Windows.xml](../.github/signpath/Windows.xml) as the project's [artifact configuration](https://docs.signpath.io/artifact-configuration/syntax). Replace any earlier configuration that targets the old executable before enabling signing. The input is the raw ZIP, with no extra archive wrapper. Only `FiroMM/FiroMM.exe` may be signed. Its product name must be `Firo Market Maker`. The required `version` parameter is the tag without the leading `v`, matching `project.version` in `pyproject.toml`.
3. In the GitHub [signpath environment](https://github.com/reubenyap/firomm/settings/environments), retain the tag-only deployment rule. Add a submitter-only API token as the environment **secret** `SIGNPATH_API_TOKEN`. Never put this token in source, chat, logs or repository variables. Add the following environment **variables** using the approved values.

| Variable | Value from SignPath |
| --- | --- |
| `SIGNPATH_ORGANIZATION_ID` | Organization ID |
| `SIGNPATH_PROJECT_SLUG` | Project slug |
| `SIGNPATH_SIGNING_POLICY_SLUG` | Release policy slug with manual approval |
| `SIGNPATH_ARTIFACT_CONFIGURATION_SLUG` | Slug of the imported Windows configuration |

4. Set [the repository variable](https://github.com/reubenyap/firomm/settings/variables/actions) `SIGNPATH_ENABLED` to `true` last. Keep it at repository level so the workflow can decide whether to start the signing job before accessing the protected environment.

## Release checks

The Windows builder checks the product, version and original filename on the extracted executable before upload. It generates `THIRD-PARTY-NOTICES.txt` from the managed Windows Python distribution, locked wheels and project license. Review the list in `tools/release_notices.py` when dependencies change, including the notices for bundled native libraries. Check the draft before publication. Future releases lock assets and tags at publication.

The read-only checksum job compares the original and returned ZIP contents when signing succeeds. Only the executable may change. A missing, duplicate, added or altered library blocks the draft. The signing and publication jobs do not run code from the checkout.

Only version tag pushes request signing. Main, pull request and manual runs stay unsigned. The workflow keeps the signing input as `Unsigned-FiroMM-Windows-x64.zip`. Check the tag, commit, changes, artifact and workflow run in SignPath before approving. The action waits up to two hours for approval. A refusal, timeout, missing configuration or failed signature check blocks the draft. Investigate the failed step before retrying.

Download the final `FiroMM-Windows-x64.zip` and `SHA256SUMS` from the successful run. Compare the checksum and extract the ZIP into a fresh folder. From that folder run:

```powershell
$signature = Get-AuthenticodeSignature -LiteralPath .\FiroMM\FiroMM.exe
$signature | Format-List Status,SignatureType,SignerCertificate,TimeStamperCertificate
```

Check for a valid Authenticode signature from SignPath Foundation, a timestamp and the expected version. Launch the extracted app with a disposable profile. Publish only after reviewing the draft and matching the release files against the checksums. Update the project signing status when signing becomes active.
