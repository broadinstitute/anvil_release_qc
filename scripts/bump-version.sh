#!/usr/bin/env bash
# Bump the anvil-release-qc version everywhere it appears, in one step.
#
# Usage:
#   scripts/bump-version.sh patch    # 0.3.7 -> 0.3.8   (bug fixes)
#   scripts/bump-version.sh minor    # 0.3.7 -> 0.4.0   (new backwards-compatible functionality)
#   scripts/bump-version.sh major    # 0.3.7 -> 1.0.0   (breaking changes)
#
# Reads the current version from pyproject.toml (the single source of truth; the package's
# __version__ is read from the installed metadata) and writes the new one to:
#   - pyproject.toml                       ([project] version)
#   - wdl/*.wdl                            (the `docker` input default -- what Terra runs)
#   - wdl/*.json                           (any anvil-release-qc:<version> image reference, e.g. the
#                                          *.inputs.example.json files)
# Run it in your pull request; tests/test_wdl_versions.py and the PR version check confirm the result.
# On merge to dev, .github/workflows/publish-image.yml builds and pushes the image for the new version.
set -euo pipefail

usage() {
  echo "usage: $0 major|minor|patch" >&2
  exit 2
}

[[ $# -eq 1 ]] || usage
part="$1"
case "$part" in major | minor | patch) ;; *) usage ;; esac

# Always run from the repo root (this script lives in scripts/).
cd "$(dirname "$0")/.."

# Refuse to mix the bump into unrelated uncommitted edits to the files it touches.
if ! git diff --quiet HEAD -- pyproject.toml wdl/; then
  echo "error: pyproject.toml or wdl/ has uncommitted changes; commit or stash them first." >&2
  exit 1
fi

current="$(sed -n 's/^version = "\([0-9][0-9]*\.[0-9][0-9]*\.[0-9][0-9]*\)"$/\1/p' pyproject.toml | head -1)"
if [[ -z "$current" ]]; then
  echo 'error: could not find a `version = "X.Y.Z"` line in pyproject.toml.' >&2
  exit 1
fi

IFS=. read -r major minor patch <<<"$current"
case "$part" in
  major) major=$((major + 1)) minor=0 patch=0 ;;
  minor) minor=$((minor + 1)) patch=0 ;;
  patch) patch=$((patch + 1)) ;;
esac
new="${major}.${minor}.${patch}"

# Portable in-place edit (GNU and BSD/macOS sed differ on -i).
replace() { # replace <sed-expression> <file>...
  local expr="$1" file
  shift
  for file in "$@"; do
    sed "$expr" "$file" >"$file.tmp" && mv "$file.tmp" "$file"
  done
}

# Escape the dots so the old version matches literally.
old_re="${current//./\\.}"

replace "s/^version = \"${old_re}\"\$/version = \"${new}\"/" pyproject.toml
# Only exact anvil-release-qc:<old version> references (a test tag such as 0.3.7-test1 is left alone).
replace "s/anvil-release-qc:${old_re}\([\"']\)/anvil-release-qc:${new}\1/g" wdl/*.wdl wdl/*.json

echo "Bumped ${current} -> ${new} (${part})."
echo "Changed files:"
git diff --name-only -- pyproject.toml wdl/ | sed 's/^/  /'
echo
echo "Next: commit these changes in your pull request. The image ${new} is built and pushed on merge to dev."
