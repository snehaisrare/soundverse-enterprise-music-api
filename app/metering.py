import asyncio
import math
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from app.config import PLANS, LICENSE_COSTS
from app.models import Account, ApiKey, GenerationJob, UsageLedger
from app.security import ApiError

_account_locks: dict[str, asyncio.Lock] = {}

def get_account_lock(account_id: str) -> asyncio.Lock:
    if account_id not in _account_locks:
        _account_locks[account_id] = asyncio.Lock()
    return _account_locks[account_id]

def compute_credit_cost(license_name: str, duration_sec: int) -> int:
    base_cost = LICENSE_COSTS[license_name]
    chunks = max(1, math.ceil(duration_sec / 60))
    return base_cost * chunks

async def get_period_credits_used(db: AsyncSession, account: Account) -> int:
    stmt = select(func.coalesce(func.sum(UsageLedger.credits_delta), 0)).where(
        UsageLedger.account_id == account.id,
        UsageLedger.period_start == account.period_start,
    )
    res = await db.execute(stmt)
    return int(res.scalar_one() or 0)

async def reserve_generation_resources(
    db: AsyncSession,
    account: Account,
    api_key: ApiKey,
    prompt: str,
    duration_sec: int,
    license_name: str,
    instrumental: bool,
    metadata: dict,
    mock_config: dict | None = None,
) -> GenerationJob:
    if license_name not in LICENSE_COSTS:
        raise ApiError(400, "invalid_request_error", "invalid_license", f"Unknown license: {license_name}")

    lock = get_account_lock(account.id)
    async with lock:
        acc_res = await db.execute(select(Account).where(Account.id == account.id))
        account = acc_res.scalar_one()
        plan_cfg = PLANS[account.plan]

        if license_name not in plan_cfg["licenses"]:
            raise ApiError(
                403,
                "permission_error",
                "license_not_available_on_plan",
                f"License '{license_name}' is not available on the {plan_cfg['name']} plan.",
            )

        is_test = api_key.mode == "test"
        if not is_test and plan_cfg["test_only"]:
            raise ApiError(
                403,
                "permission_error",
                "live_keys_not_allowed_on_sandbox",
                "Sandbox plan only allows test keys (sk_test_*). Upgrade to Starter or Growth for live generations.",
            )

        active_stmt = select(func.count(GenerationJob.id)).where(
            GenerationJob.account_id == account.id,
            GenerationJob.status.in_(["queued", "running"]),
        )
        active_count = int((await db.execute(active_stmt)).scalar_one() or 0)
        if active_count >= plan_cfg["parallel_limit"]:
            raise ApiError(
                429,
                "rate_limit_error",
                "parallel_limit_reached",
                f"Parallel generation limit ({plan_cfg['parallel_limit']}) reached for {plan_cfg['name']} plan.",
            )

        cost = 0 if is_test else compute_credit_cost(license_name, duration_sec)
        is_overage = False

        if not is_test:
            used = await get_period_credits_used(db, account)
            allowance = plan_cfg["monthly_allowance"]
            if used + cost > allowance:
                if not plan_cfg["allow_overage"]:
                    raise ApiError(
                        402,
                        "billing_error",
                        "insufficient_credits",
                        f"Insufficient credits: need {cost}, remaining {max(0, allowance - used)}.",
                    )
                is_overage = True

        job = GenerationJob(
            account_id=account.id,
            api_key_id=api_key.id,
            is_test=is_test,
            status="queued",
            prompt=prompt,
            duration_sec=duration_sec,
            license=license_name,
            instrumental=instrumental,
            job_metadata=metadata or {},
            credits_charged=cost,
            mock_config=mock_config,
        )
        db.add(job)
        await db.flush()

        ledger_entry = UsageLedger(
            account_id=account.id,
            api_key_id=api_key.id,
            job_id=job.id,
            entry_type="test_run" if is_test else "debit",
            credits_delta=cost,
            is_overage=is_overage,
            period_start=account.period_start,
        )
        db.add(ledger_entry)
        await db.commit()
        await db.refresh(job)
        return job

async def refund_failed_job(db: AsyncSession, job: GenerationJob) -> None:
    if job.is_test or job.credits_charged <= 0:
        return
    lock = get_account_lock(job.account_id)
    async with lock:
        existing = await db.execute(
            select(UsageLedger).where(UsageLedger.job_id == job.id, UsageLedger.entry_type == "refund")
        )
        if existing.scalar_one_or_none():
            return
        acc_res = await db.execute(select(Account).where(Account.id == job.account_id))
        account = acc_res.scalar_one()
        refund_entry = UsageLedger(
            account_id=job.account_id,
            api_key_id=job.api_key_id,
            job_id=job.id,
            entry_type="refund",
            credits_delta=-job.credits_charged,
            is_overage=False,
            period_start=account.period_start,
        )
        db.add(refund_entry)
        await db.commit()