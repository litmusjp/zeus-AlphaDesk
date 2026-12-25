import pytest

from tests.unit.test_managed_review_gate_v2 import _gate_client


BASE = "/api/v2/option-trade-assessments/managed-benchmark-mode"
AGENTS = ("5fb05d75", "b1823ad9")


def headers(agent, control=None):
    result = {"X-AlphaDesk-Agent-ID": agent}
    if control is not None:
        result["X-AlphaDesk-Control-Key"] = control
    return result


def configured_client(shadow=True):
    client, row, _, _ = _gate_client()
    client.app.state.settings.managed_quality_agent_ids_csv = ",".join(AGENTS)
    client.app.state.settings.shadow_barometer_agent_id = AGENTS[0] if shadow else ""
    client.app.state.settings.shadow_yardstick_agent_id = AGENTS[1] if shadow else ""
    return client, row


@pytest.mark.parametrize("shadow, expected", [(True, "shadow"), (False, "off")])
@pytest.mark.parametrize("agent", AGENTS)
def test_default_mode(agent, shadow, expected):
    client, _ = configured_client(shadow)
    response = client.get(BASE, headers=headers(agent))
    assert response.status_code == 200
    assert response.json() == {"agent_id": agent, "mode": expected, "revision": 1}


def test_mode_changes_are_isolated_cas_and_leave_quality_settings_unchanged():
    client, row = configured_client()
    row.quality_settings = {"minimum_signal_score": "55"}
    row.quality_revision = 4
    first = client.get(BASE, headers=headers(AGENTS[0])).json()
    second = client.get(BASE, headers=headers(AGENTS[1])).json()
    for mode in ("enforce", "off", "shadow"):
        response = client.put(BASE, headers=headers(AGENTS[0], "operator-control"),
                              json={"mode": mode, "expected_revision": first["revision"]})
        assert response.status_code == 200
        assert response.json() == {"agent_id": AGENTS[0], "mode": mode,
                                   "revision": first["revision"] + 1}
        first = response.json()
    stale = client.put(BASE, headers=headers(AGENTS[0], "operator-control"),
                       json={"mode": "off", "expected_revision": first["revision"] - 1})
    assert stale.status_code == 409
    assert client.get(BASE, headers=headers(AGENTS[0])).json() == first
    assert client.get(BASE, headers=headers(AGENTS[1])).json() == second
    assert row.quality_settings == {"minimum_signal_score": "55"}
    assert row.quality_revision == 4


@pytest.mark.parametrize("agent", ["", "unknown", "5fb05d75-extra"])
def test_rejects_unsupported_identity(agent):
    client, _ = configured_client()
    expected = 503 if not agent else 403
    assert client.get(BASE, headers=headers(agent)).status_code == expected
    assert client.put(BASE, headers=headers(agent, "operator-control"),
                      json={"mode": "off", "expected_revision": 1}).status_code == expected


@pytest.mark.parametrize("control", [None, "wrong-control"])
def test_write_requires_control_key(control):
    client, _ = configured_client()
    response = client.put(BASE, headers=headers(AGENTS[0], control),
                          json={"mode": "off", "expected_revision": 1})
    assert response.status_code == 403


@pytest.mark.parametrize("payload", [
    {"mode": "invalid", "expected_revision": 1},
    {"mode": "SHADOW", "expected_revision": 1},
    {"mode": "off", "expected_revision": True},
    {"mode": "off", "expected_revision": "1"},
    {"mode": "off", "expected_revision": 1, "extra": True},
])
def test_rejects_invalid_payload(payload):
    client, _ = configured_client()
    response = client.put(BASE, headers=headers(AGENTS[0], "operator-control"), json=payload)
    assert response.status_code == 422
