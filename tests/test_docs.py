"""Documentation hygiene: no broken relative links, and nothing pointing at media that is not published."""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ["README.md", "docs/TWILIO_RELAY.md"]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
# Recordings and screenshots inherited from the original project are not cleared for publication.
UNPUBLISHED = re.compile(r"docs/images/|docs/demo-assets/|\.(png|jpe?g|gif|m4a|mp3|wav)\b", re.IGNORECASE)


def _relative_targets(markdown_path: str):
    text = (ROOT / markdown_path).read_text(encoding="utf-8")
    base = (ROOT / markdown_path).parent
    for target in LINK.findall(text):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE) or target.startswith("#"):
            continue  # external URL or in-page anchor
        yield target, (base / target.split("#")[0]).resolve()


@pytest.mark.parametrize("document", DOCS)
def test_relative_links_resolve(document):
    missing = [t for t, path in _relative_targets(document) if not path.exists()]
    assert not missing, f"{document} links to files that do not exist: {missing}"


@pytest.mark.parametrize("document", DOCS)
def test_docs_do_not_reference_unpublished_media(document):
    text = (ROOT / document).read_text(encoding="utf-8")
    assert not UNPUBLISHED.search(text), f"{document} references recordings or screenshots that are not published"


def test_readme_describes_the_twilio_project_and_labels_unverified_work():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())  # tolerate line wrapping
    assert text.startswith("# GridGuard — Twilio Voice Incident Copilot")
    for label in ("**Tested**", "**Mock-tested**", "**Unverified**", "**Planned**"):
        assert label in text
    assert "no real Twilio call has been made" in flat
    assert "GridGuard AssemblyAI Voice Agent Integrated" in flat  # origin is disclosed, not hidden
    assert "[LICENSE](LICENSE)" in text


def test_license_is_present_and_unchanged_mit():
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License") and "Copyright (c) 2026 draculess99" in text
