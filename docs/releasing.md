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

1. Make sure `main` is green (`scripts/ci.sh`). Set `version` in `pyproject.toml` and `__version__` in `src/aqa/__init__.py` to the release version, point the install lines in `README.md` at the new release's files (the tag in the URL and the version in the wheel's name), and move the `Unreleased` section of `CHANGELOG.md` under it. Merge that. Then run the [clean install check](#clean-install-check) on a local build.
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

   A good signature prints `Verified OK`.
5. Run the [clean install check](#clean-install-check) on the draft's files and paste its output into the release pull request. Do not publish a draft that failed the check: fix it in a pull request and cut a new tag.
6. Paste the changelog section into the notes and publish.

## Before a tag

- A pull request that changes the workflow, `scripts/release_build.sh` or `pyproject.toml` builds the files without signing.
- A manual run (`gh workflow run release.yml --ref main`) builds, signs and verifies the bundle. It creates no release and uploads nothing. The signing leaves an entry in the public Rekor transparency log, as every keyless signature does.

If a tag's run fails, fix it in a pull request and cut a new tag. Never move or reuse a tag.

## Clean install check

The check answers one question: can a person install this release and run it with the release files and these docs, and nothing else? It is run by someone, or by a run, that did not write the release. It has two stages.

1. **Download, with the network on.** Fetch the wheel, the sdist, `checksums.txt` and `checksums.txt.sigstore.json` from the release (`gh release download <tag>` reads a draft too). Verify the signature and the checksums as in step 4. A release with no signature fails here. Fetch what the wheel declares, and pytest for the tests, into a folder, for the Python and platform of the container: `pip download -d deps <wheel> 'pytest>=8'`.
2. **Run, with no network.** Start a new container from a plain Python image pinned by digest, one that has `git`, with `--network none` and only the downloaded files mounted read-only. Mount no clone of this repository. In it:

   ```bash
   docker run --rm --network none -v "$PWD/files":/dl:ro -w /tmp python@sha256:<digest> sh -ec '
     pip install --no-index --find-links /dl/deps /dl/alert_quality_analyzer-<version>-py3-none-any.whl
     aqa version
     aqa demo --out /tmp/aqa-demo
     test -s /tmp/aqa-demo/report.html && test -s /tmp/aqa-demo/proposals/PR.md
     pip install --no-index --find-links /dl/deps pytest
     mkdir sdist && tar -xzf /dl/alert_quality_analyzer-<version>.tar.gz -C sdist --strip-components 1 && cd sdist
     python -m pytest -q -o pythonpath= -p no:cacheprovider'
   ```

   `-o pythonpath=` makes the tests import the installed wheel, not the `src/` folder inside the sdist.

The check passes only when every command exits 0, `aqa version` prints the release version and pytest ran at least one test. If it needs a file or a tool these docs do not name, it fails: fix the docs or the release, never the check.

Release files exist only once the tag is pushed, so run it twice. Before the tag, on the files `scripts/release_build.sh` writes to `dist/`, with the signature step left out and said so. After the tag, on the draft release, before you publish it.

Limits:

- A container checks Linux only. For macOS, follow the README's install steps by hand on a Mac.
- The dependencies come from PyPI when the check runs. They are not release files, so two runs can install different versions of `duckdb` and `ruamel.yaml`.
- On an Apple Silicon Mac, linux/amd64 runs under emulation, and `import duckdb` crashes there with aqa absent. Check amd64 on an amd64 machine.

Checked on `v0.1.0-rc.2` on 2026-12-28, for linux/arm64 on Python 3.12: the wheel installs from the downloaded files, `aqa version` prints `0.1.0rc2`, the demo writes its report, and the sdist's tests give 188 passed against the installed wheel. Two gaps showed. The README installed from the git tag, not from the release files, and it did not name `git`. On an image without `git` the same run gives 1 failed, 185 passed, 2 skipped: `tests/test_propose_e2e.py::test_apply_refuses_a_dirty_tree` calls `git` and has no skip mark, unlike the two tests next to it. linux/amd64 was not checked, for the reason above.
