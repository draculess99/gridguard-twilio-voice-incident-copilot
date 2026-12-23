"""CALL-E escalation: DRY-RUN ONLY in this fork.

Live CALL-E calling and result retrieval are disabled here. The live client,
network polling, and the transcript reply parser were removed, because that parser
could read "I do not approve" as approval (see the 2026-12-04 audit). The original
project keeps the live implementation untouched. This module makes no network
calls and imports no CALL-E SDK.
"""
from datetime import datetime, timezone

LIVE_CALLE_DISABLED_MESSAGE = (
    "Live CALL-E calling is disabled in this fork. Only dry-run simulations are available; "
    "no call can be placed or retrieved."
)


class LiveCallDisabledError(RuntimeError):
    """Raised for any attempt to place or retrieve a live CALL-E call."""


DRY_RUN_BRANCHES = [
    "Not authorized / wrong person",
    "Authorized, not reviewed",
    "Authorized, reviewed, hold",
    "Authorized, reviewed, reject",
    "Authorized, reviewed, approve",
    "Unclear response"
]

def build_dry_run_result(selected_branch: str) -> dict:
    scenario_clean = selected_branch.lower().replace(",", "").replace("  ", " ").strip()
    
    base_response = {
        "status": "escalation_completed",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dry_run_scenario": selected_branch,
    }
    
    if scenario_clean in ["not authorized / wrong person", "wrong person"]:
        base_response.update({
            "final_status": "WRONG_RECIPIENT",
            "auth_confirmed": False,
            "review_confirmed": None,
            "approval_decision": None,
            "recipient_response": "I am not the shift supervisor.",
            "response_understood": "Recipient was not authorized",
            "create_escalation_package": False,
            "workflow_result_text": "Recipient is not authorized. Escalation blocked.",
            "transcript_summary": "Bot: Are you the authorized Grid Operations Shift Supervisor or duty operations manager?\\nUser: I am not the shift supervisor.",
            "transcript_turns": [
                {"speaker": "bot", "text": "Are you the authorized Grid Operations Shift Supervisor or duty operations manager?"},
                {"speaker": "user", "text": "I am not the shift supervisor."}
            ]
        })
    elif scenario_clean in ["authorized not reviewed", "authorized but not reviewed"]:
        base_response.update({
            "final_status": "PENDING_REVIEW",
            "auth_confirmed": True,
            "review_confirmed": False,
            "approval_decision": None,
            "recipient_response": "I am authorized, but I have not reviewed it yet.",
            "response_understood": "Authorized recipient has not reviewed the evidence",
            "create_escalation_package": False,
            "workflow_result_text": "Right person, but evidence has not been reviewed. Escalation blocked.",
            "transcript_summary": "Bot: Are you the authorized Grid Operations Shift Supervisor or duty operations manager?\\nUser: Yes, I am.\\nBot: Have you had a chance to review the GridGuard advisory and the supporting dashboard evidence?\\nUser: I am authorized, but I have not reviewed it yet.",
            "transcript_turns": [
                {"speaker": "bot", "text": "Are you the authorized Grid Operations Shift Supervisor or duty operations manager?"},
                {"speaker": "user", "text": "Yes, I am."},
                {"speaker": "bot", "text": "Have you had a chance to review the GridGuard advisory and the supporting dashboard evidence?"},
                {"speaker": "user", "text": "I am authorized, but I have not reviewed it yet."}
            ]
        })
    elif scenario_clean in ["authorized reviewed hold", "reviewed but hold"]:
        base_response.update({
            "final_status": "REVIEWED_HOLD",
            "auth_confirmed": True,
            "review_confirmed": True,
            "approval_decision": "hold",
            "recipient_response": "I have reviewed it, but hold escalation for now.",
            "response_understood": "Authorized reviewer placed escalation on hold",
            "create_escalation_package": False,
            "workflow_result_text": "Authorized reviewer reviewed the advisory but wants to wait. Escalation blocked/pending.",
            "transcript_summary": "Bot: Are you the authorized Grid Operations Shift Supervisor?\\nUser: Yes.\\nBot: Have you reviewed the evidence?\\nUser: Yes.\\nBot: Do you approve escalation?\\nUser: I have reviewed it, but hold escalation for now.",
            "transcript_turns": [
                {"speaker": "bot", "text": "Are you the authorized Grid Operations Shift Supervisor?"},
                {"speaker": "user", "text": "Yes."},
                {"speaker": "bot", "text": "Have you reviewed the evidence?"},
                {"speaker": "user", "text": "Yes."},
                {"speaker": "bot", "text": "Do you approve escalation?"},
                {"speaker": "user", "text": "I have reviewed it, but hold escalation for now."}
            ]
        })
    elif scenario_clean in ["authorized reviewed reject", "reviewed but reject"]:
        base_response.update({
            "final_status": "REVIEWED_NOT_APPROVED",
            "auth_confirmed": True,
            "review_confirmed": True,
            "approval_decision": "reject",
            "recipient_response": "I reviewed it and do not approve escalation.",
            "response_understood": "Authorized reviewer rejected escalation",
            "create_escalation_package": False,
            "workflow_result_text": "Authorized reviewer reviewed and rejects escalation. Escalation blocked.",
            "transcript_summary": "Bot: Are you the authorized Grid Operations Shift Supervisor?\\nUser: Yes.\\nBot: Have you reviewed the evidence?\\nUser: Yes.\\nBot: Do you approve escalation?\\nUser: I reviewed it and do not approve escalation.",
            "transcript_turns": [
                {"speaker": "bot", "text": "Are you the authorized Grid Operations Shift Supervisor?"},
                {"speaker": "user", "text": "Yes."},
                {"speaker": "bot", "text": "Have you reviewed the evidence?"},
                {"speaker": "user", "text": "Yes."},
                {"speaker": "bot", "text": "Do you approve escalation?"},
                {"speaker": "user", "text": "I reviewed it and do not approve escalation."}
            ]
        })
    elif scenario_clean in ["authorized reviewed approve", "reviewed and approve", "approved", "approve"]:
        base_response.update({
            "final_status": "ESCALATION_APPROVED",
            "auth_confirmed": True,
            "review_confirmed": True,
            "approval_decision": "approve",
            "recipient_response": "I have reviewed it and approve escalation.",
            "response_understood": "Authorized reviewer approved escalation",
            "create_escalation_package": True,
            "workflow_result_text": "Authorized reviewer approved escalation. Escalation package created.",
            "transcript_summary": "Bot: Are you the authorized Grid Operations Shift Supervisor or duty operations manager?\\nUser: I am the authorized grid operations shift supervisor.\\nBot: Have you had a chance to review the GridGuard advisory and the supporting dashboard evidence?\\nUser: I have.\\nBot: Do you approve escalation to the operations response workflow?\\nUser: I have reviewed it and approve escalation.",
            "transcript_turns": [
                {"speaker": "bot", "text": "Are you the authorized Grid Operations Shift Supervisor or duty operations manager?"},
                {"speaker": "user", "text": "I am the authorized grid operations shift supervisor."},
                {"speaker": "bot", "text": "Have you had a chance to review the GridGuard advisory and the supporting dashboard evidence?"},
                {"speaker": "user", "text": "I have."},
                {"speaker": "bot", "text": "Do you approve escalation to the operations response workflow?"},
                {"speaker": "user", "text": "I have reviewed it and approve escalation."}
            ]
        })
    else: # "Unclear response"
        base_response.update({
            "final_status": "NEEDS_MANUAL_FOLLOW_UP",
            "auth_confirmed": None,
            "review_confirmed": None,
            "approval_decision": "unclear",
            "recipient_response": "What is this about?",
            "response_understood": "Response unclear. Manual follow-up needed",
            "create_escalation_package": False,
            "workflow_result_text": "Response cannot be safely interpreted. Escalation blocked.",
            "transcript_summary": "Bot: Are you the authorized Grid Operations Shift Supervisor?\\nUser: What is this about?",
            "transcript_turns": [
                {"speaker": "bot", "text": "Are you the authorized Grid Operations Shift Supervisor?"},
                {"speaker": "user", "text": "What is this about?"}
            ]
        })
    return base_response

def dispatch_escalation(advisory: dict, dry_run: bool = True, idempotency_key: str | None = None,
                        scenario: str = "Authorized, reviewed, approve") -> dict:
    """Run a dry-run escalation branch. Live mode is disabled and raises before touching anything."""
    if not dry_run:
        raise LiveCallDisabledError(LIVE_CALLE_DISABLED_MESSAGE)
    return build_dry_run_result(scenario)


def retrieve_escalation(call_id: str) -> dict:
    """Live result retrieval is disabled in this fork."""
    raise LiveCallDisabledError(LIVE_CALLE_DISABLED_MESSAGE)
