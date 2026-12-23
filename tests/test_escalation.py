import importlib
import sys
from unittest.mock import patch

import pytest

import backend.call_e_integration as call_e
from backend.call_e_integration import LiveCallDisabledError, dispatch_escalation, retrieve_escalation


def test_dry_run_mode_wrong_person():
    res = dispatch_escalation(advisory={}, dry_run=True, scenario="Wrong person")
    assert res["status"] == "escalation_completed"
    assert res["final_status"] == "WRONG_RECIPIENT"


def test_dry_run_mode_authorized_but_not_reviewed():
    res = dispatch_escalation(advisory={}, dry_run=True, scenario="Authorized but not reviewed")
    assert res["status"] == "escalation_completed"
    assert res["final_status"] == "PENDING_REVIEW"


def test_dry_run_mode_reviewed_but_hold():
    res = dispatch_escalation(advisory={}, dry_run=True, scenario="Reviewed but hold")
    assert res["status"] == "escalation_completed"
    assert res["final_status"] == "REVIEWED_HOLD"


def test_dry_run_mode_reviewed_but_reject():
    res = dispatch_escalation(advisory={}, dry_run=True, scenario="Reviewed but reject")
    assert res["status"] == "escalation_completed"
    assert res["final_status"] == "REVIEWED_NOT_APPROVED"


def test_dry_run_mode_reviewed_and_approve():
    res = dispatch_escalation(advisory={}, dry_run=True, scenario="Reviewed and approve")
    assert res["status"] == "escalation_completed"
    assert res["final_status"] == "ESCALATION_APPROVED"


def test_dry_run_mode_unclear():
    res = dispatch_escalation(advisory={}, dry_run=True, scenario="Unclear response")
    assert res["status"] == "escalation_completed"
    assert res["final_status"] == "NEEDS_MANUAL_FOLLOW_UP"


# --- Live CALL-E is disabled in this fork -------------------------------------------------

@patch.dict("os.environ", {"CALLE_API_KEY": "fake_key", "CALLE_AUTHORIZED_TEST_NUMBER": "+15550199999"})
def test_live_dispatch_is_refused_even_with_full_configuration():
    with patch("requests.post") as post, patch("requests.get") as get:
        with pytest.raises(LiveCallDisabledError):
            dispatch_escalation(advisory={"advisory_id": "GG-1"}, dry_run=False)
    post.assert_not_called()
    get.assert_not_called()


@patch.dict("os.environ", {"CALLE_API_KEY": "fake_key"})
def test_live_result_retrieval_is_refused():
    with patch("requests.get") as get:
        with pytest.raises(LiveCallDisabledError):
            retrieve_escalation(call_id="call_789")
    get.assert_not_called()


def test_module_has_no_live_client_or_network_code():
    source = open(call_e.__file__, encoding="utf-8").read()
    for forbidden in ("import requests", "from calle", "CalleClient", "_poll_and_parse_result",
                      "check_positive", "api.heycall-e.com"):
        assert forbidden not in source, forbidden


def test_module_imports_without_calle_sdk(monkeypatch):
    monkeypatch.setitem(sys.modules, "calle", None)  # any `import calle` would now fail
    importlib.reload(call_e)
    assert call_e.dispatch_escalation({}, dry_run=True)["final_status"] == "ESCALATION_APPROVED"


def test_dashboard_has_no_live_call_toggle():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "streamlit_app.py").read_text(encoding="utf-8")
    assert 'st.toggle("Dry-run preview (Default)"' not in source
    assert "live_mode = False" in source
