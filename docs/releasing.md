# Releasing

For maintainers. Releases are built by `.github/workflows/release.yml`. It is the only workflow in this repo: the checks still run on your machine with `scripts/ci.sh`. There is no PyPI package. A release is a set of files on the GitHub release page.

`v0.1.0-rc.1` was tagged before this workflow existed, so its release has no files. `v0.1.0-rc.2` is the first release built by it.

## What a release holds

| File | What it is |
|---|---|
| `alert_quality_analyzer-<version>.tar.gz` | source archive (sdist) |
| `alert_quality_analyzer-<version>-py3-none-any.whl` | wheel |
| `<archive>.sbom.json` | one SPDX SBOM per archive, written by syft |
| `checksums.txt` | SHA-256 of every file above |
| `checksums.txt.sigstore.json` | one Sigstore bundle for `checksums.txt`: signature, certificate and transparency log entry, from keyless cosign |

`scripts/release_build.sh` builds everything but the signature, on a laptop or in the workflow. The archives do not depend on the build time: the script sets `SOURCE_DATE_EPOCH` to the commit time, so two builds of one commit give the same checksums.

## Steps

1. Make sure `main` is green (`scripts/ci.sh`). Set `version` in `pyproject.toml` and `__version__` in `src/aqa/__init__.py` to the release version, point the install line in `README.md` at the new tag, and move the `Unreleased` section of `CHANGELOG.md` under it. Merge that.
2. Tag and push: `git tag -s v0.1.0-rc.2 -m "aqa v0.1.0-rc.2" && git push origin v0.1.0-rc.2`. A tag with a suffix makes a pre-release. The tag `v0.1.0-rc.2` is package version `0.1.0rc2`. The build fails if the tag and `pyproject.toml` disagree.
3. The workflow runs the tests and the demo, builds the files, signs `checksums.txt` and creates a draft release.
4. Read the draft. Download the files and check them:

   ```bash
   shasum -a 256 -c checksums.txt    # on Linux: sha256sum -c checksums.txt
   cosign verify-blob checksums.txt \
     --bundle checksums.txt.sigstore.json \
     --certificate-identity-regexp 'https://github.com/opsmastery/alert-quality/' \
     --certificate-oidc-issuer https://token.actions.githubusercontent.com
   ```

   A good signature prints `Verified OK`. Install the wheel in a clean environment and run `aqa version`.
5. Paste the changelog section into the notes and publish.

## Before a tag

- A pull request that changes the workflow, `scripts/release_build.sh` or `pyproject.toml` builds the files without signing.
- A manual run (`gh workflow run release.yml --ref main`) builds, signs and verifies the bundle. It creates no release and uploads nothing. The signing leaves an entry in the public Rekor transparency log, as every keyless signature does.

If a tag's run fails, fix it in a pull request and cut a new tag. Never move or reuse a tag.
