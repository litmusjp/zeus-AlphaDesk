import pytest

from tests.unit.test_shadow_benchmark_live_path import URL, _setup


@pytest.mark.parametrize("role,agent", [("barometer", "5fb05d75"), ("yardstick", "b1823ad9")])
def test_enforced_receipt_binds_real_cold_benchmark_to_the_assessed_proposal(role, agent):
    client, proposal, _ = _setup(role)
    settings = client.app.state.settings
    settings.managed_quality_agent_ids_csv = agent
    setattr(settings, f"shadow_{role}_agent_id", agent)
    headers = {"X-AlphaDesk-Agent-ID": agent}
    put = client.put(
        URL + "/managed-benchmark-mode",
        json={"mode": "enforce", "expected_revision": 1},
        headers={**headers, "X-AlphaDesk-Control-Key": "operator-control"},
    )
    assert put.status_code == 200
    body = client.post(URL, headers=headers, json=proposal).json()
    check = body["benchmark_check"]
    assert check["status"] == "PASS"
    assert check["agent_id"] == agent
    assert check["assessment_id"] == body["assessment_id"]
    assert check["trade_fingerprint"] == body["trade_fingerprint"]
    assert check["observed_at"] == body["observed_at"]
    assert check["session_date"] < check["as_of_session"]
    assert body["benchmark_mode"] == "enforce"
    assert body["benchmark_revision"] == 2
