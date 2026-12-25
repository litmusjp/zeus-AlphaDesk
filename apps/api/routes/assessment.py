# FastAPI dependencies are deliberately declared in defaults.
# ruff: noqa: B008
import asyncio
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy import select

from apps.api.routes.agent import AgentKeyContext, require_agent_key
from packages.connected.assessment_policy import AssessmentPolicy
from packages.connected.benchmark_rules import enforce_benchmark, evaluate_benchmark
from packages.connected.direct_evidence import DirectEvidenceProvider, EvidenceUnavailable
from packages.connected.managed_review_gate import (
    ManagedQualitySettings,
    ManagedReviewGate,
    managed_assessment,
    managed_quality_payload,
)
from packages.connected.trade_assessment import (
    TradeRequest,
    evaluate,
    policy_metadata,
    unavailable,
)
from packages.connected.trade_structure import gate_structure
from packages.database.models import ManagedReviewGateRecord, WorkspaceRecord
from packages.security.agent_keys import hash_agent_key
from packages.security.store import CredentialStore

_ASSESSMENT_TIMEOUT = 5.0
_SHADOW_WAIT_SECONDS = 0.35

router = APIRouter(tags=["standalone-assessment"])


_AGENT_HEADER = "X-AlphaDesk-Agent-ID"
_BENCHMARK_AGENTS = {"5fb05d75", "b1823ad9"}
_MODES = ("off", "shadow", "enforce")
# Not a valid agent ID. Older builds ignore this entry and still read the unmodified quality rows.
_MODE_KEY = ":benchmark_modes"


def _benchmark_mode(
    request: Request, row: ManagedReviewGateRecord, agent_id: str | None
) -> tuple[str | None, int]:
    if agent_id not in _BENCHMARK_AGENTS:
        return None, 1
    entries = (getattr(row, "agent_quality_settings", None) or {}).get(_MODE_KEY, {})
    if not isinstance(entries, dict):
        raise ValueError("Invalid benchmark modes")
    if agent_id not in entries:
        return ("shadow" if _shadow_role(request, agent_id) else "off"), 1
    entry = entries[agent_id]
    if (
        not isinstance(entry, dict)
        or set(entry) != {"mode", "revision"}
        or entry["mode"] not in _MODES
    ):
        raise ValueError("Invalid benchmark mode")
    if type(entry["revision"]) is not int or entry["revision"] < 1:
        raise ValueError("Invalid benchmark revision")
    return entry["mode"], entry["revision"]


def _requested_agent(request: Request) -> str | None:
    values = request.headers.getlist(_AGENT_HEADER)
    if values and (len(values) != 1 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", values[0])):
        raise HTTPException(status_code=503, detail="Invalid managed agent ID")
    configured = request.app.state.settings.managed_quality_agent_ids_csv
    return values[0] if values and values[0] in configured.split(",") else None


def _agent_field(request: Request, agent_id: str | None) -> dict[str, str | None]:
    return {"agent_id": agent_id} if _AGENT_HEADER in request.headers else {}


def _stored_quality(
    row: ManagedReviewGateRecord, agent_id: str | None
) -> tuple[ManagedQualitySettings | None, int]:
    overrides = getattr(row, "agent_quality_settings", None) if agent_id else None
    if overrides is not None and not isinstance(overrides, dict):
        raise ValueError("Invalid per-agent settings")
    if agent_id is not None and overrides is not None and agent_id in overrides:
        entry = overrides[agent_id]
        if not isinstance(entry, dict) or set(entry) != {"settings", "revision"}:
            raise ValueError("Invalid per-agent settings")
        settings = ManagedQualitySettings.model_validate(entry["settings"])
        revision = entry["revision"]
    else:
        raw_settings = getattr(row, "quality_settings", None)
        settings = ManagedQualitySettings.model_validate(raw_settings) if raw_settings else None
        revision = getattr(row, "quality_revision", 1) or 1
    if type(revision) is not int or revision < 1:
        raise ValueError("Invalid managed quality revision")
    return settings, revision


async def _managed_gate(request: Request, key: AgentKeyContext) -> ManagedReviewGate | None:
    gate, _quality, _revision = await _managed_control(request, key)
    return gate


async def _managed_control(
    request: Request, key: AgentKeyContext, agent_id: str | None = None
) -> tuple[ManagedReviewGate | None, ManagedQualitySettings | None, int]:
    async with request.app.state.database.sessions() as session:
        row = await session.get(ManagedReviewGateRecord, (key.workspace_id, key.key_id))
    if row is None or not all(
        hasattr(row, name) for name in ("workspace_id", "assessment_key_id", "enabled", "revision")
    ):
        return None, None, 1
    try:
        settings, revision = _stored_quality(row, agent_id)
        mode, mode_revision = _benchmark_mode(request, row, agent_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=503, detail="Managed quality policy is invalid") from None
    gate = ManagedReviewGate(
        row.workspace_id, row.assessment_key_id, row.enabled, row.revision, mode, mode_revision
    )
    return gate, settings, revision


async def workspace_policy(request: Request, key: AgentKeyContext) -> AssessmentPolicy:
    async with request.app.state.database.sessions() as session:
        workspace = await session.get(WorkspaceRecord, key.workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return AssessmentPolicy.from_payload(workspace.assessment_policy)


async def standalone_policy(
    request: Request,
    key: AgentKeyContext,
    quality_settings: ManagedQualitySettings | None = None,
) -> AssessmentPolicy:
    policy = await workspace_policy(request, key)
    if quality_settings is not None:
        return policy.model_copy(
            update={
                "minimum_signal_score": quality_settings.minimum_signal_score,
                "minimum_catalyst_confidence": quality_settings.minimum_catalyst_confidence,
                "require_price_action_confirmation": (
                    quality_settings.require_price_action_confirmation
                ),
            }
        )
    override = request.app.state.settings.standalone_minimum_signal_score
    if override is not None:
        return policy.model_copy(update={"minimum_signal_score": Decimal(override)})
    return policy


@router.get("/option-trade-assessments/policy")
async def assessment_policy(
    request: Request, response: Response, key: AgentKeyContext = Depends(require_agent_key)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    agent_id = _requested_agent(request)
    gate, quality, quality_revision = await _managed_control(request, key, agent_id)
    result = policy_metadata(await standalone_policy(request, key, quality))
    if gate:
        result.pop("execution_allowed", None)
        result.pop("human_approval_required", None)
        result.update(
            contract_version="managed-assessment-v1",
            assessment_authority="assessment_only",
            approval_gate={
                "required": gate.enabled,
                "revision": gate.revision,
                "scope": {
                    "workspace_id": str(gate.workspace_id),
                    "assessment_key_id": str(gate.assessment_key_id),
                },
            },
        )
        result["policy_version"] += f":managed:{gate.revision}:{gate.enabled}"
        result["policy_version"] += f":quality:{quality_revision}"
        result["managed_quality_settings"] = _quality_view(
            result["policy_snapshot"], quality, quality_revision
        )
        if gate.benchmark_mode is not None:
            result.update(
                benchmark_mode=gate.benchmark_mode, benchmark_revision=gate.benchmark_revision
            )
    result.update(_agent_field(request, agent_id if gate else None))
    return result


def _quality_view(
    policy_snapshot: dict[str, Any], quality: ManagedQualitySettings | None, revision: int
) -> dict[str, Any]:
    defaults = managed_quality_payload(ManagedQualitySettings())
    effective = (
        managed_quality_payload(quality)
        if quality is not None
        else {
            "minimum_signal_score": str(policy_snapshot["minimum_signal_score"]),
            "minimum_catalyst_confidence": str(policy_snapshot["minimum_catalyst_confidence"]),
            "require_price_action_confirmation": True,
        }
    )
    return {"defaults": defaults, "effective": effective, "revision": revision}


@router.get("/option-trade-assessments/managed-benchmark-mode")
async def read_benchmark_mode(
    request: Request, response: Response, key: AgentKeyContext = Depends(require_agent_key)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store, max-age=0"
    agent_id = _requested_agent(request)
    if agent_id not in _BENCHMARK_AGENTS:
        raise HTTPException(status_code=403, detail="Benchmark agent required")
    gate, _, _ = await _managed_control(request, key, agent_id)
    if gate is None:
        raise HTTPException(status_code=503, detail="Managed policy unavailable")
    return {"agent_id": agent_id, "mode": gate.benchmark_mode, "revision": gate.benchmark_revision}


@router.put("/option-trade-assessments/managed-benchmark-mode")
async def write_benchmark_mode(
    payload: dict[str, Any],
    request: Request,
    key: AgentKeyContext = Depends(require_agent_key),
    control_key: str | None = Header(default=None, alias="X-AlphaDesk-Control-Key"),
) -> dict[str, Any]:
    agent_id = _requested_agent(request)
    if agent_id not in _BENCHMARK_AGENTS or not control_key:
        raise HTTPException(status_code=403, detail="Scoped benchmark operator required")
    if (
        set(payload) != {"mode", "expected_revision"}
        or payload["mode"] not in _MODES
        or type(payload["expected_revision"]) is not int
        or payload["expected_revision"] < 1
    ):
        raise HTTPException(status_code=422, detail="Invalid benchmark mode or revision")
    async with request.app.state.database.sessions.begin() as session:
        row = await session.scalar(
            select(ManagedReviewGateRecord)
            .where(
                ManagedReviewGateRecord.workspace_id == key.workspace_id,
                ManagedReviewGateRecord.assessment_key_id == key.key_id,
            )
            .with_for_update()
        )
        if row is None or row.control_key_hash != hash_agent_key(control_key):
            raise HTTPException(
                status_code=403, detail="Control credential is not bound to this managed connection"
            )
        try:
            _stored_quality(row, agent_id)
            mode, revision = _benchmark_mode(request, row, agent_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=503, detail="Invalid managed policy") from None
        if revision != payload["expected_revision"]:
            raise HTTPException(status_code=409, detail="Stale benchmark revision")
        if mode != payload["mode"]:
            revision += 1
            overrides = getattr(row, "agent_quality_settings", None) or {}
            row.agent_quality_settings = {
                **overrides,
                _MODE_KEY: {
                    **overrides.get(_MODE_KEY, {}),
                    agent_id: {"mode": payload["mode"], "revision": revision},
                },
            }
            row.updated_at = datetime.now(UTC)
    return {"agent_id": agent_id, "mode": payload["mode"], "revision": revision}


@router.get("/option-trade-assessments/managed-quality-settings")
async def read_managed_quality_settings(
    request: Request,
    response: Response,
    key: AgentKeyContext = Depends(require_agent_key),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    agent_id = _requested_agent(request)
    gate, quality, revision = await _managed_control(request, key, agent_id)
    if gate is None:
        raise HTTPException(status_code=503, detail="Managed quality policy is not provisioned")
    policy = await standalone_policy(request, key, quality)
    return {
        "contract_version": "managed-assessment-v1",
        "scope": {
            "workspace_id": str(gate.workspace_id),
            "assessment_key_id": str(gate.assessment_key_id),
        },
        **_agent_field(request, agent_id),
        **_quality_view(policy.model_dump(mode="json"), quality, revision),
    }


@router.put("/option-trade-assessments/managed-quality-settings")
async def write_managed_quality_settings(
    payload: dict[str, Any],
    request: Request,
    key: AgentKeyContext = Depends(require_agent_key),
    control_key: str | None = Header(default=None, alias="X-AlphaDesk-Control-Key"),
) -> dict[str, Any]:
    agent_id = _requested_agent(request)
    if agent_id is None and _AGENT_HEADER in request.headers:
        raise HTTPException(status_code=503, detail="Unknown managed agent ID")
    if (
        set(payload)
        != {
            "minimum_signal_score",
            "minimum_catalyst_confidence",
            "require_price_action_confirmation",
            "expected_revision",
        }
        or type(payload.get("expected_revision")) is not int
        or payload["expected_revision"] < 1
    ):
        raise HTTPException(
            status_code=422, detail="Complete quality settings and expected_revision are required"
        )
    try:
        settings = ManagedQualitySettings.model_validate(
            {
                name: payload[name]
                for name in (
                    "minimum_signal_score",
                    "minimum_catalyst_confidence",
                    "require_price_action_confirmation",
                )
            }
        )
    except ValidationError:
        raise HTTPException(status_code=422, detail="Invalid managed quality settings") from None
    if not control_key:
        raise HTTPException(status_code=403, detail="Scoped operator control credential required")
    async with request.app.state.database.sessions.begin() as session:
        row = await session.scalar(
            select(ManagedReviewGateRecord)
            .where(
                ManagedReviewGateRecord.workspace_id == key.workspace_id,
                ManagedReviewGateRecord.assessment_key_id == key.key_id,
            )
            .with_for_update()
        )
        if row is None or row.control_key_hash != hash_agent_key(control_key):
            raise HTTPException(
                status_code=403, detail="Control credential is not bound to this managed connection"
            )
        try:
            _current, revision = _stored_quality(row, agent_id)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=503, detail="Managed quality policy is invalid"
            ) from None
        if revision != payload["expected_revision"]:
            raise HTTPException(status_code=409, detail="Stale managed quality policy revision")
        new_settings = managed_quality_payload(settings)
        if agent_id:
            overrides = getattr(row, "agent_quality_settings", None) or {}
            previous = overrides.get(agent_id)
            if previous is None or previous["settings"] != new_settings:
                revision += 1
                row.agent_quality_settings = {
                    **overrides,
                    agent_id: {"settings": new_settings, "revision": revision},
                }
                row.updated_at = datetime.now(UTC)
        elif getattr(row, "quality_settings", None) != new_settings:
            revision += 1
            row.quality_settings = new_settings
            row.quality_revision = revision
            row.updated_at = datetime.now(UTC)
        result = {
            "contract_version": "managed-assessment-v1",
            "scope": {
                "workspace_id": str(row.workspace_id),
                "assessment_key_id": str(row.assessment_key_id),
            },
            "defaults": managed_quality_payload(ManagedQualitySettings()),
            "effective": new_settings,
            "revision": revision,
            **_agent_field(request, agent_id),
        }
    return result


@router.get("/option-trade-assessments/managed-review-gate")
async def read_managed_review_gate(
    request: Request, response: Response, key: AgentKeyContext = Depends(require_agent_key)
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    gate = await _managed_gate(request, key)
    if gate is None:
        raise HTTPException(status_code=503, detail="Managed review policy is not provisioned")
    return {
        "contract_version": "managed-assessment-v1",
        "approval_gate": {
            "required": gate.enabled,
            "revision": gate.revision,
            "scope": {
                "workspace_id": str(gate.workspace_id),
                "assessment_key_id": str(gate.assessment_key_id),
            },
        },
    }


@router.put("/option-trade-assessments/managed-review-gate")
async def write_managed_review_gate(
    payload: dict[str, Any],
    request: Request,
    key: AgentKeyContext = Depends(require_agent_key),
    control_key: str | None = Header(default=None, alias="X-AlphaDesk-Control-Key"),
) -> dict[str, Any]:
    if (
        set(payload) != {"required", "expected_revision"}
        or type(payload.get("required")) is not bool
        or type(payload.get("expected_revision")) is not int
        or payload.get("expected_revision", 0) < 1
    ):
        raise HTTPException(
            status_code=422, detail="required boolean and expected_revision integer are required"
        )
    if not control_key:
        raise HTTPException(status_code=403, detail="Scoped operator control credential required")
    async with request.app.state.database.sessions.begin() as session:
        row = await session.scalar(
            select(ManagedReviewGateRecord)
            .where(
                ManagedReviewGateRecord.workspace_id == key.workspace_id,
                ManagedReviewGateRecord.assessment_key_id == key.key_id,
            )
            .with_for_update()
        )
        if row is None or row.control_key_hash != hash_agent_key(control_key):
            raise HTTPException(
                status_code=403, detail="Control credential is not bound to this managed connection"
            )
        if row.revision != payload["expected_revision"]:
            raise HTTPException(status_code=409, detail="Stale managed review policy revision")
        if row.enabled != payload["required"]:
            row.enabled = payload["required"]
            row.revision += 1
            row.updated_at = datetime.now(UTC)
        result = {
            "contract_version": "managed-assessment-v1",
            "approval_gate": {
                "required": row.enabled,
                "revision": row.revision,
                "scope": {
                    "workspace_id": str(row.workspace_id),
                    "assessment_key_id": str(row.assessment_key_id),
                },
            },
        }
    return result


def _shadow_role(request: Request, agent_id: str | None) -> str | None:
    if agent_id is None:
        return None
    settings = request.app.state.settings
    matches = [
        role
        for role, assigned in (
            ("barometer", settings.shadow_barometer_agent_id),
            ("yardstick", settings.shadow_yardstick_agent_id),
        )
        if assigned == agent_id
    ]
    return matches[0] if len(matches) == 1 else None


def _shadow_receipt(role: str, trade: TradeRequest, snapshot: Any, evidence: Any) -> dict[str, Any]:
    default = {
        "status": "DATA_BLOCK",
        "rule_version": "shadow-benchmark-v1",
        "session_date": None,
        "inputs": {},
        "sources": {},
        "reason": "shadow_input_unavailable",
    }
    try:
        if snapshot is None:
            return default
        delta = None
        sources = snapshot.provenance.copy()
        if role == "yardstick" and evidence is not None and len(trade.legs) == 1:
            now = datetime.now(UTC)
            exact = [item for item in evidence.contracts if item.symbol == trade.legs[0].symbol]
            if len(exact) == 1 and exact[0].tradable and exact[0].quote.greeks:
                quoted_at = exact[0].quote.quoted_at
                greeks_at = evidence.greeks_at
                if 0 <= (now - quoted_at).total_seconds() <= 120:
                    delta = exact[0].quote.greeks.delta
                    sources["delta"] = evidence.greeks_source or "alpaca_option_snapshot"
                    sources["greeks_at"] = greeks_at.isoformat() if greeks_at else "unknown"
        receipt = evaluate_benchmark(
            agent_id=role,
            session_dates=snapshot.session_dates,
            spy_bars=snapshot.spy_bars,
            vix_bars=snapshot.vix_bars,
            proposal=trade,
            delta=delta,
            sources=sources,
            as_of=snapshot.session,
        )
        receipt["as_of_session"] = snapshot.session
        return receipt
    except Exception:
        # Shadow telemetry cannot withhold or rewrite the authoritative assessment.
        return default


@router.post("/option-trade-assessments")
async def assess_option_trade(
    trade: TradeRequest,
    request: Request,
    response: Response,
    key: AgentKeyContext = Depends(require_agent_key),
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store, max-age=0"
    response.headers["Pragma"] = "no-cache"
    try:
        agent_id = _requested_agent(request)
        gate, quality, quality_revision = await _managed_control(request, key, agent_id)
    except HTTPException as exc:
        if exc.status_code != 503 or _AGENT_HEADER not in request.headers:
            raise
        result = unavailable(
            trade, await standalone_policy(request, key), "managed_quality_policy_unavailable"
        )
        result["agent_id"] = None
        return result
    policy = await standalone_policy(request, key, quality)
    shadow_role = _shadow_role(request, agent_id) if gate is not None else None
    if gate and gate.benchmark_mode == "off":
        shadow_role = None
    if gate and gate.benchmark_mode in ("shadow", "enforce"):
        shadow_role = "barometer" if agent_id == "5fb05d75" else "yardstick"
    shadow_provider: Any = None
    shadow_evidence: Any = None
    shadow_snapshot: Any = None

    def scoped(
        result: dict[str, Any],
        used_policy: AssessmentPolicy = policy,
        used_quality: ManagedQualitySettings | None = quality,
        used_revision: int = quality_revision,
        used_gate: ManagedReviewGate | None = gate,
    ) -> dict[str, Any]:
        if _AGENT_HEADER in request.headers:
            result.update(_agent_field(request, agent_id if gate else None))
            if gate is not None:
                result["managed_quality_settings"] = _quality_view(
                    used_policy.model_dump(mode="json"), used_quality, used_revision
                )
        if used_gate and used_gate.benchmark_mode is not None:
            result["benchmark_mode"] = used_gate.benchmark_mode
            result["benchmark_revision"] = used_gate.benchmark_revision
            result["replaced_checks"] = []
        if shadow_role is not None and used_gate == gate:
            check = _shadow_receipt(shadow_role, trade, shadow_snapshot, shadow_evidence)
            if gate and gate.benchmark_mode == "enforce":
                check.update(
                    agent_id=agent_id,
                    assessment_id=result["assessment_id"],
                    trade_fingerprint=result["trade_fingerprint"],
                    observed_at=result["observed_at"],
                )
                enforce_benchmark(result, check)
            result["benchmark_check"] = check
        return result

    if gate and gate.enabled:
        result = managed_assessment(
            unavailable(trade, policy, "human_approval_required"), gate, evaluated=False
        )
        result["policy_version"] += f":quality:{quality_revision}"
        return scoped(result)

    async def finalize(result: dict[str, Any], *, evaluated: bool = True) -> dict[str, Any]:
        if gate is None:
            return scoped(result)
        try:
            current_gate, current_quality, current_quality_revision = await _managed_control(
                request, key, agent_id
            )
        except HTTPException as exc:
            if exc.status_code != 503 or _AGENT_HEADER not in request.headers:
                raise
            value = scoped(
                managed_assessment(
                    unavailable(trade, policy, "managed_quality_policy_unavailable"),
                    gate,
                    evaluated=False,
                )
            )
            value["agent_id"] = None
            value.pop("managed_quality_settings", None)
            return value
        if current_gate is None:
            value = managed_assessment(
                unavailable(trade, policy, "managed_policy_unavailable"),
                gate,
                evaluated=False,
            )
            value["approval_gate"]["required"] = None
            value["approval_gate"]["status"] = "unknown"
            base_policy_version = result.get("policy_version", "")
            value["policy_version"] = f"{base_policy_version}:managed:{gate.revision}:unknown"
            return scoped(value)
        if current_gate.enabled:
            return scoped(managed_assessment(result, current_gate, evaluated=evaluated))
        if (
            current_quality_revision != quality_revision
            or current_quality != quality
            or current_gate.benchmark_mode != gate.benchmark_mode
            or current_gate.benchmark_revision != gate.benchmark_revision
        ):
            current_policy = await standalone_policy(request, key, current_quality)
            changed = unavailable(trade, current_policy, "managed_quality_policy_changed")
            changed["blocking_reasons"] = ["managed_quality_policy_changed"]
            changed["remediation"] = [
                "The managed quality policy changed during evaluation; submit a new assessment."
            ]
            value = managed_assessment(changed, current_gate, evaluated=False)
            value["policy_version"] += f":quality:{current_quality_revision}"
            return scoped(
                value, current_policy, current_quality, current_quality_revision, current_gate
            )
        value = managed_assessment(result, current_gate, evaluated=evaluated)
        value["policy_version"] += f":quality:{quality_revision}"
        return scoped(value)

    # One gate, shared with the evaluator, BEFORE any provider access: a shape that is unknown or
    # not enabled for this workspace never loads evidence (today's unsupported_strategy receipt).
    if gate_structure(trade, policy) is None:
        result = evaluate(trade, policy, None)
        return await finalize(result)
    factory = getattr(request.app.state, "trade_assessment_provider_factory", None)

    async def run() -> dict[str, Any]:
        nonlocal shadow_provider, shadow_evidence, shadow_snapshot
        if factory is not None:
            provider = factory(key)
        else:
            cipher = request.app.state.credential_cipher
            if cipher is None:
                return unavailable(trade, policy)
            store = CredentialStore(request.app.state.database.sessions, cipher)
            record = await store.get(key.workspace_id, "ALPACA_PAPER")
            if record is None or not record.enabled or record.validation_status != "VERIFIED":
                return unavailable(trade, policy, "market_data_not_configured")
            # Decrypt the exact verified, enabled record; no cross-workspace fallback.
            credentials = cipher.decrypt(
                key.workspace_id,
                "ALPACA_PAPER",
                record.key_version,
                record.nonce,
                record.ciphertext,
            )
            if (
                not isinstance(credentials, dict)
                or not isinstance(credentials.get("api_key_id"), str)
                or not credentials["api_key_id"].strip()
                or not isinstance(credentials.get("secret_key"), str)
                or not credentials["secret_key"].strip()
            ):
                return unavailable(trade, policy, "market_data_not_configured")
            cache = getattr(request.app.state, "trade_assessment_providers", None)
            if cache is None:
                cache = request.app.state.trade_assessment_providers = {}
            cache_key = (key.workspace_id, record.fingerprint)
            provider = cache.get(cache_key)
            if provider is None:
                provider = DirectEvidenceProvider(
                    credentials["api_key_id"], credentials["secret_key"]
                )
                if len(cache) >= 128:
                    cache.pop(next(iter(cache)))
                cache[cache_key] = provider
        if shadow_role is not None:
            try:
                shadow_snapshot = provider.get_benchmark_inputs()
                shadow_provider = provider
            except Exception:
                pass
        evidence = await provider.get_evidence(trade)
        if shadow_role is not None:
            shadow_evidence = evidence
        return evaluate(trade, policy, evidence)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + _ASSESSMENT_TIMEOUT
    try:
        result = await asyncio.wait_for(run(), timeout=_ASSESSMENT_TIMEOUT)
    except TimeoutError:
        result = unavailable(trade, policy, "assessment_deadline_exceeded")
        evaluated = False
    except EvidenceUnavailable as exc:
        result = unavailable(trade, policy, exc.code)
        evaluated = False
    except (ValueError, KeyError, TypeError, ArithmeticError):
        result = unavailable(trade, policy, "invalid_market_evidence")
        evaluated = False
    else:
        evaluated = True
    if shadow_provider is not None and (
        shadow_snapshot is None
        or (shadow_role == "barometer" and len(getattr(shadow_snapshot, "vix_bars", ()) or ()) < 11)
        or not getattr(shadow_snapshot, "spy_bars", None)
    ):
        budget = min(
            3.0 if gate and gate.benchmark_mode == "enforce" else _SHADOW_WAIT_SECONDS,
            deadline - loop.time(),
        )
        if budget > 0:
            try:
                shadow_snapshot = await asyncio.wait_for(
                    shadow_provider.wait_benchmark_inputs(require_vix=shadow_role == "barometer"),
                    timeout=budget,
                )
            except Exception:
                # Return any independent SPY snapshot published while Cboe was still pending.
                try:
                    shadow_snapshot = shadow_provider.get_benchmark_inputs()
                except Exception:
                    pass
    if gate and gate.benchmark_mode == "enforce" and shadow_provider is not None:
        # The provider validates the calendar and session again, including a close
        # that occurred while market evidence was being gathered.
        try:
            shadow_snapshot = shadow_provider.get_benchmark_inputs()
        except Exception:
            shadow_snapshot = None
    return await finalize(result, evaluated=evaluated)
