import asyncio
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

import apps.api.routes.assessment as route
from tests.api.test_standalone_assessment import _passing_evidence, trade
from tests.unit.test_managed_review_gate_v2 import _gate_client

URL = "/api/v2/option-trade-assessments"
MODE = URL + "/managed-benchmark-mode"
AGENT = "5fb05d75"
OTHER = "b1823ad9"
REPLACED = [
    "minimum_signal_score",
    "minimum_catalyst_confidence",
    "require_price_action_confirmation",
]


def _client(monkeypatch, status="PASS", mutate=None, started=None, release=None):
    client, row, _, _ = _gate_client()
    client.app.state.settings.managed_quality_agent_ids_csv = f"{AGENT},{OTHER}"
    client.app.state.settings.shadow_barometer_agent_id = AGENT
    client.app.state.settings.shadow_yardstick_agent_id = OTHER
    row.quality_settings = {
        "minimum_signal_score": "95",
        "minimum_catalyst_confidence": "0.95",
        "require_price_action_confirmation": True,
    }
    today = datetime.now(ZoneInfo("America/New_York")).date()
    session = (today - timedelta(days=1)).isoformat()
    receipt = {
        "status": status,
        "inputs": {"proposal_shape": "long_call"},
        "session_date": session,
        "as_of_session": today.isoformat(),
        "reason": None if status == "PASS" else "fixture",
        "rule": "A",
        "rule_version": "shadow-benchmark-v1",
        "sources": {},
    }
    monkeypatch.setattr(route, "_shadow_receipt", lambda *args: receipt.copy())

    class Provider:
        def get_benchmark_inputs(self):
            return None

        async def get_evidence(self, proposal):
            if started:
                started.set()
                await asyncio.to_thread(release.wait, 3)
            evidence = _passing_evidence(proposal, catalyst_confidence=".1")
            evidence.contracts = (
                evidence.contracts[0].model_copy(update={"underlying_symbol": "SPY"}),
            )
            evidence.features = evidence.features.model_copy(
                update={"price_momentum": Decimal("-0.8")}
            )
            if mutate:
                mutate(evidence)
            return evidence

    client.app.state.trade_assessment_provider_factory = lambda _: Provider()
    return client


def _headers(agent=AGENT):
    return {"X-AlphaDesk-Agent-ID": agent}


def _set_mode(client, mode, agent=AGENT):
    revision = client.get(MODE, headers=_headers(agent)).json()["revision"]
    response = client.put(
        MODE,
        headers={**_headers(agent), "X-AlphaDesk-Control-Key": "operator-control"},
        json={"mode": mode, "expected_revision": revision},
    )
    assert response.status_code == 200, response.text


def _post(client, agent=AGENT):
    proposal = trade()
    proposal["legs"][0]["symbol"] = proposal["legs"][0]["symbol"].replace("AAPL", "SPY")
    response = client.post(URL, json=proposal, headers=_headers(agent))
    assert response.status_code == 200, response.text
    return response.json()


def test_pass_replaces_only_quality_checks(monkeypatch):
    client = _client(monkeypatch)
    baseline = _post(client)
    assert baseline["decision"] == "FAIL", baseline["blocking_reasons"]
    assert baseline["signal_score"] < 95
    _set_mode(client, "enforce")
    body = _post(client)
    assert body["decision"] == "PASS", body
    assert body["signal_score"] == baseline["signal_score"]
    assert body["benchmark_mode"] == "enforce"
    assert body["replaced_checks"] == REPLACED
    assert body["benchmark_check"]["status"] == "PASS"
    assert body["benchmark_check"]["inputs"] == {"proposal_shape": "long_call"}
    assert body["benchmark_check"]["session_date"]


@pytest.mark.parametrize("status", ["FAIL", "DATA_BLOCK"])
def test_nonpassing_benchmark_cannot_pass(monkeypatch, status):
    client = _client(monkeypatch, status=status)
    _set_mode(client, "enforce")
    body = _post(client)
    assert body["decision"] == ("FAIL" if status == "FAIL" else "UNAVAILABLE"), body
    assert body["benchmark_check"]["status"] == status
    assert body["replaced_checks"] == []


def _mutate_safety(evidence, case):
    contract = evidence.contracts[0]
    quote = contract.quote
    if case == "gap":
        evidence.features = evidence.features.model_copy(update={"gap_percent": 99})
    elif case == "contract":
        contract = contract.model_copy(update={"tradable": False})
    elif case == "quote":
        quote = quote.model_copy(update={"quoted_at": datetime.now(UTC) - timedelta(days=1)})
    elif case == "spread":
        quote = quote.model_copy(update={"bid": Decimal("0.1"), "ask": Decimal("5")})
    elif case == "oi":
        quote = quote.model_copy(update={"open_interest": 0})
    elif case == "dte":
        contract = contract.model_copy(
            update={"expiration": datetime.now(UTC).date() + timedelta(days=1)}
        )
    elif case == "size":
        quote = quote.model_copy(update={"bid_size": 0, "ask_size": 0})
    evidence.contracts = (contract.model_copy(update={"quote": quote}),)


@pytest.mark.parametrize("case", ["gap", "contract", "quote", "spread", "oi", "dte", "size"])
def test_benchmark_pass_preserves_safety_blocks(monkeypatch, case):
    client = _client(monkeypatch, mutate=lambda evidence: _mutate_safety(evidence, case))
    _set_mode(client, "enforce")
    body = _post(client)
    assert body["decision"] != "PASS", (case, body)
    assert body["benchmark_check"]["status"] == "PASS"


@pytest.mark.parametrize("updated_agent", [AGENT, OTHER])
def test_mode_change_during_evaluation_is_agent_scoped(monkeypatch, updated_agent):
    started, release = threading.Event(), threading.Event()
    client = _client(monkeypatch, started=started, release=release)
    _set_mode(client, "enforce")
    result = {}
    worker = threading.Thread(target=lambda: result.update(body=_post(client)))
    worker.start()
    try:
        assert started.wait(2)
        _set_mode(client, "off", updated_agent)
    finally:
        release.set()
        worker.join(4)
    assert not worker.is_alive()
    body = result["body"]
    if updated_agent == AGENT:
        assert body["decision"] == "UNAVAILABLE"
        assert body["blocking_reasons"] == ["managed_quality_policy_changed"]
    else:
        assert body["decision"] == "PASS", body


def test_other_agent_and_off_mode_remain_unchanged(monkeypatch):
    client = _client(monkeypatch)
    other_before = _post(client, OTHER)
    _set_mode(client, "enforce")
    assert _post(client, OTHER)["decision"] == other_before["decision"]
    _set_mode(client, "off")
    off = _post(client)
    assert off["benchmark_mode"] == "off"
    assert off["decision"] == "FAIL"
    assert "benchmark_check" not in off
