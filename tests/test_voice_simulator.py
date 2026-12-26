"""End-to-end: the offline simulator drives the real relay server over a localhost socket."""
import pytest

from backend.voice.simulator import SCENARIOS, private_relay_server, run_script

EXPECTED = {
    "full": ("completed", "Feeder 12", True),
    "negated": ("completed", "North Grid", True),
    "interruption": ("completed", "Substation Alpha", True),
    "missing_info": ("completed", "Unknown (caller unsure)", True),
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_scenarios_run_end_to_end_offline(tmp_path, name):
    lines: list[str] = []
    with private_relay_server(tmp_path) as (url, store):
        assert url.startswith("ws://127.0.0.1:")
        handoff = run_script(url, SCENARIOS[name], out=lines.append)
    status, location, confirmed = EXPECTED[name]
    assert handoff and handoff["reason"] == "completed"
    records = store.list_incidents("simulator")
    assert len(records) == 1 and store.list_incidents("live") == []
    record = records[0]
    assert record["status"] == status
    assert record["versions"][-1]["details"]["location"] == location
    assert record["versions"][-1]["caller_confirmed"] is confirmed
    assert record["authority"]["authorization_status"] == "Unconfirmed"
    assert any(line.startswith("AGENT : You've reached the GridGuard") for line in lines)


def test_negated_scenario_never_confirms_on_negation(tmp_path):
    with private_relay_server(tmp_path) as (url, store):
        run_script(url, SCENARIOS["negated"], out=lambda _: None)
    versions = store.list_incidents("simulator")[0]["versions"]
    # High was read back and kept (unconfirmed); the caller negated it and gave Medium, which was read back and
    # then confirmed. Only one version is confirmed, and it is the corrected one.
    assert [v["details"]["severity"] for v in versions] == ["High", "Medium", "Medium"]
    assert [v["caller_confirmed"] for v in versions] == [False, False, True]
