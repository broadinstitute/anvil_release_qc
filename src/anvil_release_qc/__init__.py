"""anvil-release-qc: processes and tools for AnVIL Data Release quality control."""

from importlib.metadata import PackageNotFoundError, version

# The version lives only in pyproject.toml (bumped by scripts/bump-version.sh); read it from the
# installed package so there is nothing else to keep in sync.
try:
    __version__ = version("anvil-release-qc")
except PackageNotFoundError:  # running from a source tree without installing the package
    __version__ = "0.0.0+unknown"
