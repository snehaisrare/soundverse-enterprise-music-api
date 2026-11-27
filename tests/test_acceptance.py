import asyncio
import json
import time
import uuid
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy import select
from app.main import app
from app.database import engine, Base, AsyncSessionLocal
from app.models import Account, ApiKey, User, WebhookDelivery, WebhookEndpoint
from app.security import generate_api_key, hash_secret
from app.webhooks import sign_webhook_payload, verify_webhook_signature, process_pending_webhooks

@pytest_asyncio.fixture(scope="module", autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield

async def create_test_account(plan: str = "starter", mode: str = "live", scopes: list[str] | None = None):
    scopes = scopes or ["generations:read", "generations:write"]
    raw_secret, prefix, key_hash = generate_api_key(mode)
    async with AsyncSessionLocal() as db:
        acc = Account(name=f"Org_{uuid.uuid4().hex[:6]}", plan=plan)
        db.add(acc)
        await db.flush()
        user = User(
            email=f"{uuid.uuid4().hex[:8]}@test.com",
            password_hash=hash_secret("pass"),
            is_verified=True,
            account_id=acc.id,
        )
        api_key = ApiKey(
            account_id=acc.id,
            name="Test Key",
            prefix=prefix,
            key_hash=key_hash,
            mode=mode,
            scopes=scopes,
        )
        db.add_all([user, api_key])
        await db.commit()
        return acc.id, api_key.id, raw_secret

@pytest.mark.asyncio
async def test_scenario_1_secret_never_retrievable_again():
    acc_id, key_id, raw_secret = await create_test_account()
    async with AsyncSessionLocal() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one()
        assert raw_secret not in key.prefix
        assert raw_secret != key.key_hash
        assert key.key_hash == hash_secret(raw_secret)

@pytest.mark.asyncio
async def test_scenario_2_revoked_key_fails_immediately():
    acc_id, key_id, raw_secret = await create_test_account(mode="test")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.get("/v1/usage", headers={"Authorization": f"Bearer {raw_secret}"})
        assert r1.status_code == 200

        # Revoke directly in DB (simulating dashboard revoke button)
        from datetime import datetime, timezone
        async with AsyncSessionLocal() as db:
            k = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one()
            k.revoked_at = datetime.now(timezone.utc)
            await db.commit()

        r2 = await client.get("/v1/usage", headers={"Authorization": f"Bearer {raw_secret}"})
        assert r2.status_code == 401
        assert r2.json()["error"]["code"] == "revoked_api_key"

@pytest.mark.asyncio
async def test_scenario_3_zero_downtime_key_rotation():
    acc_id, old_key_id, old_secret = await create_test_account(mode="test")
    from datetime import datetime, timedelta, timezone
    new_secret, prefix, key_hash = generate_api_key("test")
    async with AsyncSessionLocal() as db:
        old_k = (await db.execute(select(ApiKey).where(ApiKey.id == old_key_id))).scalar_one()
        old_k.expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
        db.add(ApiKey(account_id=acc_id, name="Rotated", prefix=prefix, key_hash=key_hash, mode="test"))
        await db.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_old = await client.get("/v1/usage", headers={"Authorization": f"Bearer {old_secret}"})
        r_new = await client.get("/v1/usage", headers={"Authorization": f"Bearer {new_secret}"})
        assert r_old.status_code == 200
        assert r_new.status_code == 200

@pytest.mark.asyncio
async def test_scenario_4_starter_20_concurrent_parallel_limit():
    # Starter has parallel_limit = 3
    acc_id, _, secret = await create_test_account(plan="starter", mode="live")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        tasks = [
            client.post(
                "/v1/generations",
                headers={"Authorization": f"Bearer {secret}"},
                json={"prompt": f"track {i}", "duration_sec": 10, "mock_config": {"delay_sec": 1.5}},
            )
            for i in range(20)
        ]
        responses = await asyncio.gather(*tasks)
        codes = [r.status_code for r in responses]
        assert codes.count(202) == 3
        assert codes.count(429) == 17

@pytest.mark.asyncio
async def test_scenario_5_starter_5_credits_10_concurrent_requests():
    # Give account 5 remaining credits by setting plan=starter (200) and inserting 195 debit
    acc_id, key_id, secret = await create_test_account(plan="starter", mode="live")
    from app.models import UsageLedger, GenerationJob
    async with AsyncSessionLocal() as db:
        acc = (await db.execute(select(Account).where(Account.id == acc_id))).scalar_one()
        dummy_job = GenerationJob(account_id=acc_id, api_key_id=key_id, status="succeeded", prompt="seed")
        db.add(dummy_job)
        await db.flush()
        db.add(UsageLedger(
            account_id=acc_id, api_key_id=key_id, job_id=dummy_job.id,
            entry_type="debit", credits_delta=195, period_start=acc.period_start
        ))
        await db.commit()

    # Growth-like parallel capacity isn't needed if jobs finish fast, so make delay 0s
    # and raise parallel_limit temporarily or fire in batches; here we test 10 concurrent
    # by setting account plan to starter and letting 3 run + finish, or setting parallel_limit=10 on a test plan.
    from app.config import PLANS
    orig_parallel = PLANS["starter"]["parallel_limit"]
    PLANS["starter"]["parallel_limit"] = 10
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            tasks = [
                client.post(
                    "/v1/generations",
                    headers={"Authorization": f"Bearer {secret}"},
                    json={"prompt": f"credit race {i}", "duration_sec": 30, "license": "royalty_free", "mock_config": {"delay_sec": 0.5}},
                )
                for i in range(10)
            ]
            responses = await asyncio.gather(*tasks)
            codes = [r.status_code for r in responses]
            assert codes.count(202) == 5
            assert codes.count(402) == 5
    finally:
        PLANS["starter"]["parallel_limit"] = orig_parallel

@pytest.mark.asyncio
async def test_scenario_6_idempotency_retries_and_payload_mismatch():
    acc_id, _, secret = await create_test_account(plan="starter", mode="live")
    idem_key = f"idem_{uuid.uuid4().hex}"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret}", "Idempotency-Key": idem_key},
            json={"prompt": "chill lofi beats", "duration_sec": 30},
        )
        assert r1.status_code == 202

        # Retry with same payload -> returns exact same job, billed once
        r2 = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret}", "Idempotency-Key": idem_key},
            json={"prompt": "chill lofi beats", "duration_sec": 30},
        )
        assert r2.status_code == 202
        assert r2.json()["id"] == r1.json()["id"]

        # Reuse same key with different body -> 422
        r3 = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret}", "Idempotency-Key": idem_key},
            json={"prompt": "completely different prompt", "duration_sec": 30},
        )
        assert r3.status_code == 422
        assert r3.json()["error"]["code"] == "idempotency_key_reused_with_different_payload"

        # Verify only 1 credit was billed
        usage = (await client.get("/v1/usage", headers={"Authorization": f"Bearer {secret}"})).json()
        assert usage["credits_used"] == 1

@pytest.mark.asyncio
async def test_scenario_7_model_failure_refunds_credits():
    acc_id, _, secret = await create_test_account(plan="starter", mode="live")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret}"},
            json={"prompt": "failing track", "duration_sec": 30, "mock_config": {"delay_sec": 0.1, "should_fail": True}},
        )
        assert r.status_code == 202
        job_id = r.json()["id"]

        # Run worker step manually
        from app.providers import generate_music
        from app.models import GenerationJob
        from app.metering import refund_failed_job
        async with AsyncSessionLocal() as db:
            job = (await db.execute(select(GenerationJob).where(GenerationJob.id == job_id))).scalar_one()
            try:
                await generate_music(job.prompt, job.duration_sec, True, False, job.mock_config)
            except Exception as exc:
                job.status = "failed"
                job.error_message = str(exc)
                await db.commit()
                await refund_failed_job(db, job)

        usage = (await client.get("/v1/usage", headers={"Authorization": f"Bearer {secret}"})).json()
        assert usage["credits_used"] == 0

@pytest.mark.asyncio
async def test_scenario_8_tenant_isolation():
    _, _, secret_a = await create_test_account(mode="test")
    _, _, secret_b = await create_test_account(mode="test")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        job_a = (await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret_a}"},
            json={"prompt": "secret song"},
        )).json()

        r_b = await client.get(f"/v1/generations/{job_a['id']}", headers={"Authorization": f"Bearer {secret_b}"})
        assert r_b.status_code == 404

@pytest.mark.asyncio
async def test_scenario_9_test_key_consumes_zero_credits():
    _, _, test_secret = await create_test_account(plan="sandbox", mode="test")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {test_secret}"},
            json={"prompt": "sandbox test"},
        )
        assert r.status_code == 202
        assert r.json()["credits_charged"] == 0

@pytest.mark.asyncio
async def test_scenario_10_webhook_signing_and_replay_rejection():
    secret = "whsec_testsecret123"
    body = json.dumps({"type": "generation.succeeded", "data": {"id": "gen_123"}})
    now_ts = int(time.time())
    valid_sig = sign_webhook_payload(secret, now_ts, body)
    assert verify_webhook_signature(secret, valid_sig, body) is True

    # Replay captured payload 1 day later (86400s old) -> rejected
    old_ts = now_ts - 86400
    replayed_sig = sign_webhook_payload(secret, old_ts, body)
    assert verify_webhook_signature(secret, replayed_sig, body) is False

@pytest.mark.asyncio
async def test_scenario_11_ssrf_metadata_url_blocked():
    _, _, secret = await create_test_account(mode="test")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/v1/webhook_endpoints",
            headers={"Authorization": f"Bearer {secret}"},
            json={"url": "http://169.254.169.254/latest/meta-data/"},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "ssrf_blocked"

@pytest.mark.asyncio
async def test_scenario_12_mid_month_downgrade_growth_to_starter():
    acc_id, key_id, secret = await create_test_account(plan="growth", mode="live")
    from app.models import UsageLedger, GenerationJob
    async with AsyncSessionLocal() as db:
        acc = (await db.execute(select(Account).where(Account.id == acc_id))).scalar_one()
        j = GenerationJob(account_id=acc_id, api_key_id=key_id, status="succeeded", prompt="big usage")
        db.add(j)
        await db.flush()
        db.add(UsageLedger(
            account_id=acc_id, api_key_id=key_id, job_id=j.id,
            entry_type="debit", credits_delta=1500, period_start=acc.period_start
        ))
        # Downgrade mid-month to Starter (allowance = 200)
        acc.plan = "starter"
        await db.commit()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        usage = (await client.get("/v1/usage", headers={"Authorization": f"Bearer {secret}"})).json()
        assert usage["credits_remaining"] == 0

        r = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret}"},
            json={"prompt": "after downgrade"},
        )
        assert r.status_code == 402
        assert r.json()["error"]["code"] == "insufficient_credits"

@pytest.mark.asyncio
async def test_scenario_13_starter_full_ownership_forbidden():
    _, _, secret = await create_test_account(plan="starter", mode="live")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret}"},
            json={"prompt": "ownership check", "license": "full_ownership"},
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "license_not_available_on_plan"

@pytest.mark.asyncio
async def test_scenario_14_polling_while_at_parallel_limit():
    _, _, secret = await create_test_account(plan="sandbox", mode="test")
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Sandbox parallel limit = 1
        r1 = await client.post(
            "/v1/generations",
            headers={"Authorization": f"Bearer {secret}"},
            json={"prompt": "holding slot", "mock_config": {"delay_sec": 2.0}},
        )
        assert r1.status_code == 202
        job_id = r1.json()["id"]

        # Polling GET works freely while slot is full
        for _ in range(5):
            poll = await client.get(f"/v1/generations/{job_id}", headers={"Authorization": f"Bearer {secret}"})
            assert poll.status_code == 200