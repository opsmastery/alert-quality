#!/usr/bin/env bash
# Build the release files into dist/: the sdist and wheel, one SPDX SBOM per
# archive, and checksums.txt over all of them. Signing is the workflow's job.
# With a tag argument (v0.1.0-rc.2) the build fails unless the package version
# in pyproject.toml is the same version.
# Usage: scripts/release_build.sh [tag]
set -euo pipefail
cd "$(dirname "$0")/.."
need() { command -v "$1" >/dev/null 2>&1 || { echo "missing tool: $1 ($2)" >&2; exit 1; }; }
need uv "brew install uv"
need syft "brew install syft"

# The archives must not depend on the build time.
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct)}"

rm -rf dist
uv build -q --out-dir dist

if [ "${1:-}" != "" ]; then
  uv run -q --no-project --with packaging python - "$1" dist/*.whl <<'PY'
import sys
from pathlib import Path
from packaging.utils import parse_wheel_filename
from packaging.version import Version

tag, wheel = sys.argv[1], Path(sys.argv[2]).name
built = parse_wheel_filename(wheel)[1]
want = Version(tag.removeprefix("v"))
if built != want:
    sys.exit(f"tag {tag} is version {want}, but pyproject.toml builds {built}")
PY
fi

cd dist
for f in *.tar.gz *.whl; do
  syft scan -q "file:$f" -o "spdx-json=$f.sbom.json"
done
# Sorted by name, so the file is the same on every machine.
if command -v sha256sum >/dev/null 2>&1; then sum="sha256sum"; else sum="shasum -a 256"; fi
# The list is taken before checksums.txt exists, so the file never lists itself.
rm -f checksums.txt
files="$(LC_ALL=C ls | LC_ALL=C sort)"
echo "$files" | xargs $sum > checksums.txt
cat checksums.txt
