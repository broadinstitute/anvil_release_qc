"""Guard: every WDL image tag tracks the package version.

The ``anvil-release-qc:<tag>`` image reference appears in the ``docker`` default in each ``wdl/*.wdl``
and in the ``*.inputs.example.json`` files. ``scripts/bump-version.sh`` updates them all; this test
fails if any is stale.

The production ``*.inputs.json`` must NOT set ``docker``: Terra then uses the WDL default, so a release
needs no method-config edit (Dockstore syncs the WDL on merge, and CI publishes the image).
"""

import json
import re
from pathlib import Path

from anvil_release_qc import __version__

WDL_DIR = Path(__file__).resolve().parent.parent / "wdl"
# Match only concrete version tags (start with a digit), so the parameter_meta doc placeholder
# ``.../anvil-release-qc:<tag>.`` is ignored while real ``...:0.3.2`` references are checked.
IMAGE_TAG = re.compile(r"anvil-release-qc:(\d[^\"'\s]*)")


def test_all_wdl_image_tags_match_package_version():
    references = []  # (file, tag)
    # All WDLs + all committed inputs JSON (example and production). Outputs JSON carry no image
    # reference, so globbing every *.json is harmless and future-proofs against new config files.
    for path in sorted(WDL_DIR.glob("*.wdl")) + sorted(WDL_DIR.glob("*.json")):
        references.extend((path.name, tag) for tag in IMAGE_TAG.findall(path.read_text()))

    # Sanity: we actually found the references (so a path/glob change can't make this vacuously pass).
    assert references, f"no anvil-release-qc image references found under {WDL_DIR}"

    stale = sorted({(name, tag) for name, tag in references if tag != __version__})
    assert not stale, f"image tags out of sync with __version__={__version__}: {stale}"


def test_production_inputs_do_not_pin_docker():
    production = [p for p in sorted(WDL_DIR.glob("*.inputs.json"))]
    assert production, f"no production *.inputs.json found under {WDL_DIR}"
    pinned = [p.name for p in production if any(k.endswith(".docker") for k in json.loads(p.read_text()))]
    assert not pinned, (
        f"{pinned} set `docker`; leave it out so Terra uses the WDL default (kept current by "
        "scripts/bump-version.sh)."
    )
