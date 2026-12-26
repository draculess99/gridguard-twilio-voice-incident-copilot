"""Documentation hygiene: no broken relative links, and nothing pointing at media that is not published."""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ["README.md", "docs/TWILIO_RELAY.md", "docs/RAILWAY.md", "CHANGELOG.md", "VALIDATION.md"]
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


# ---------------------------------------------------------------- manifest and cross-document consistency

def _manifest():
    return json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))


def test_manifest_is_valid_json_and_key_files_exist():
    manifest = _manifest()
    assert "files" not in manifest, "the full file list was replaced by a short key_files list"
    key_files = manifest["key_files"]
    missing = [f for f in key_files if not (ROOT / f).is_file()]
    assert not missing, f"manifest.json lists files that do not exist: {missing}"
    assert len(key_files) == len(set(key_files)), "duplicate entries in manifest.json"
    assert len(key_files) < 60, "key_files is meant to be a short list; use `git ls-files` for everything"
    assert not [f for f in key_files if UNPUBLISHED.search(f)], "manifest lists unpublished media"
    for essential in ("README.md", "LICENSE", "CHANGELOG.md", "VALIDATION.md", "requirements-relay.txt",
                      "backend/voice/relay_server.py", "backend/voice/sync.py", "tests/test_docs.py"):
        assert essential in key_files, f"{essential} is missing from manifest.json"


def test_manifest_keeps_the_compatible_name_and_never_claims_live_verification():
    manifest = _manifest()
    assert manifest["name"] == "GridGuard AI"  # kept for the dashboard title and the /api/status payload
    assert "Twilio Voice Incident Copilot" in manifest["title"]
    validation = manifest["validation"]
    for key in ("live_twilio_call_verified", "live_groq_call_verified", "live_assemblyai_verified_in_this_fork",
                "deployed_with_live_twilio_or_groq", "railway_live_call_path_verified"):
        assert validation[key] is False, f"{key} must stay false until it has actually been verified"
    # The relay really is deployed on Railway, in mock mode only; the manifest says exactly that and no more.
    assert validation["mock_relay_deployed_to_railway"] is True and validation["mock_relay_deployed_on"] == "2026-12-26"
    status = " ".join(manifest["deployment"]["status"].split())
    assert "mock mode only" in status and "no Twilio or Groq credentials" in status and "cannot take calls" in status
    assert validation["automated_tests_failed"] == 0 and manifest["voice_line"]["outbound_calling"] is False
    assert validation["docker_image_built_and_smoke_tested_locally"] is True  # a local fact, recorded as such


def test_test_counts_and_dates_agree_across_documents():
    validation = _manifest()["validation"]
    count, date = validation["automated_tests_passed"], validation["date"]
    texts = {name: (ROOT / name).read_text(encoding="utf-8") for name in ("README.md", "CHANGELOG.md", "VALIDATION.md")}
    assert f"**{count} tests pass" in texts["README.md"]
    assert f"{count} tests passing on {date}" in texts["CHANGELOG.md"]
    assert f"**{count} passed, 0 failed**" in texts["VALIDATION.md"] and f"on {date}" in texts["VALIDATION.md"]
    assert f"What the {count} tests cover" in texts["VALIDATION.md"]
    assert "No real Twilio call has been made" in texts["CHANGELOG.md"]
    assert "No. No real Twilio call has ever been made" in texts["VALIDATION.md"]
    # The Docker result is stated as local only, never as a Railway result.
    for name, text in {**texts, "docs/RAILWAY.md": (ROOT / "docs" / "RAILWAY.md").read_text(encoding="utf-8")}.items():
        flat = " ".join(text.split())
        assert "smoke-tested locally" in flat or "smoke test" in flat, f"{name} does not record the local Docker smoke test"
    guide = " ".join((ROOT / "docs" / "RAILWAY.md").read_text(encoding="utf-8").split())
    assert "deployed to Railway in mock mode" in guide and "cannot take calls" in guide
    # No document may still describe the relay as undeployed now that the mock-mode relay exists.
    stale = ("nothing is deployed", "not deployed", "not been deployed", "Nothing has been deployed", "prepared but not deployed")
    for name in ("README.md", "VALIDATION.md", "CHANGELOG.md", "docs/RAILWAY.md", "docs/TWILIO_RELAY.md", "manifest.json"):
        flat = " ".join((ROOT / name).read_text(encoding="utf-8").split())
        for phrase in stale:
            assert phrase.lower() not in flat.lower(), f"{name} still says {phrase!r}"
    # The live paths stay unverified in the public README, in plain words.
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert "mock mode only" in readme and "no real twilio call has been made" in readme.lower()
    assert "never been exercised against the real services" in readme
