"""Scratch-only rollback proof; run as seed before startup, verify after startup."""
import json
import os
import sys
from datetime import UTC, datetime
from uuid import UUID

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from packages.database.models import AppUserRecord, WorkspaceRecord, AgentAPIKeyRecord, ManagedReviewGateRecord
from packages.security.agent_keys import hash_agent_key

assert os.environ['ALPHADESK_DATABASE_URL'] == 'postgresql+psycopg://scratch:scratch@localhost:5432/scratch'
engine = create_engine(os.environ['ALPHADESK_DATABASE_URL'])
user, workspace, key = (UUID(int=i) for i in (1, 2, 3))
agent_key, control_key = 'scratch-agent-key', 'scratch-control-key'
override = {'agent-scratch': {'minimum_signal_score': '44'}}
shared = {'minimum_signal_score': '25', 'minimum_catalyst_confidence': '0.15', 'require_price_action_confirmation': False}

if sys.argv[1] == 'seed':
    now = datetime.now(UTC)
    with Session(engine) as session, session.begin():
        session.add(AppUserRecord(user_id=user, auth_subject='scratch', email='scratch@example.test', is_admin=False, created_at=now, last_seen_at=now))
        session.flush()
        session.add(WorkspaceRecord(workspace_id=workspace, owner_user_id=user, name='Scratch', workspace_type='CONNECTED_PAPER', status='ACTIVE', scanner_enabled=False, created_at=now, updated_at=now))
        session.flush()
        session.add(AgentAPIKeyRecord(key_id=key, workspace_id=workspace, key_hash=hash_agent_key(agent_key), key_prefix='scratch', name='scratch', created_at=now))
        session.flush()
        session.add(ManagedReviewGateRecord(workspace_id=workspace, assessment_key_id=key, enabled=False, revision=1, quality_settings=shared, quality_revision=2, control_key_hash=hash_agent_key(control_key), created_at=now, updated_at=now))
        session.flush()
        session.execute(text('UPDATE managed_review_gates SET agent_quality_settings = CAST(:value AS jsonb) WHERE workspace_id = :workspace AND assessment_key_id = :key'), {'value': json.dumps(override), 'workspace': workspace, 'key': key})
elif sys.argv[1] == 'verify':
    with engine.connect() as conn:
        assert conn.execute(text('SELECT version_num FROM alembic_version')).scalar_one() == '20261224_0025'
        assert conn.execute(text('SELECT agent_quality_settings FROM managed_review_gates WHERE workspace_id = :workspace AND assessment_key_id = :key'), {'workspace': workspace, 'key': key}).scalar_one() == override
    headers = {'X-AlphaDesk-API-Key': agent_key}
    with httpx.Client(base_url='http://127.0.0.1:8000', timeout=10) as client:
        policy = client.get('/api/v2/option-trade-assessments/policy', headers=headers)
        assert policy.status_code == 200, (policy.status_code, policy.text)
        assert policy.json()['managed_quality_settings']['effective'] == shared
        quality = client.get('/api/v2/option-trade-assessments/managed-quality-settings', headers=headers)
        assert quality.status_code == 200, (quality.status_code, quality.text)
        assert quality.json()['effective'] == shared
        replacement = {'minimum_signal_score': '30', 'minimum_catalyst_confidence': '0.2', 'require_price_action_confirmation': True}
        result = client.put('/api/v2/option-trade-assessments/managed-quality-settings', headers={**headers, 'X-AlphaDesk-Control-Key': control_key}, json={**replacement, 'expected_revision': 2})
        assert result.status_code == 200, (result.status_code, result.text)
        assert result.json()['effective'] == replacement
        reread = client.get('/api/v2/option-trade-assessments/managed-quality-settings', headers=headers)
        assert reread.status_code == 200 and reread.json()['effective'] == replacement
    with engine.connect() as conn:
        assert conn.execute(text('SELECT agent_quality_settings FROM managed_review_gates WHERE workspace_id = :workspace AND assessment_key_id = :key'), {'workspace': workspace, 'key': key}).scalar_one() == override
    print('PASS: 0025 startup, headerless agent-scope policy and shared settings, override preserved')
else:
    raise SystemExit('expected seed or verify')
