import asyncio
import hashlib
import json
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from fastapi import FastAPI, Request, Depends, Form, HTTPException, Header, Query
from fastapi.responses import JSONResponse, HTMLResponse, RedirectResponse, FileResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeSerializer
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings, PLANS
from app.database import engine, Base, AsyncSessionLocal, get_db
from app.models import (
    User, Account, ApiKey, GenerationJob, UsageLedger,
    IdempotencyKey, WebhookEndpoint, AuditLog, new_id
)
from app.security import (
    ApiError, hash_secret, generate_api_key, sign_file_url,
    verify_file_signature, validate_webhook_url, require_scope, AuthContext
)
from app.metering import reserve_generation_resources, refund_failed_job, get_period_credits_used
from app.providers import generate_music, save_audio_file
from app.webhooks import enqueue_webhook_event, process_pending_webhooks

serializer = URLSafeSerializer(settings.SECRET_KEY)
templates = Jinja2Templates(directory="app/templates")

def format_job(job: GenerationJob) -> dict:
    output = None
    if job.status == "succeeded" and job.file_name:
        output = {
            "audio_url": sign_file_url(job.file_name, expires_in_sec=3600),
            "duration_sec": job.actual_duration_sec or float(job.duration_sec),
            "format": job.file_name.split(".")[-1],
        }
    return {
        "id": job.id,
        "status": job.status,
        "license": job.license,
        "credits_charged": job.credits_charged,
        "output": output,
        "model": job.model,
        "error": job.error_message,
        "created_at": job.created_at.isoformat(),
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }

async def record_audit(db: AsyncSession, account_id: str, actor_email: str, action: str, target_id: str, details: str = ""):
    db.add(AuditLog(
        account_id=account_id,
        actor_email=actor_email,
        action=action,
        target_id=target_id,
        details=details,
    ))

async def background_worker_loop():
    while True:
        try:
            async with AsyncSessionLocal() as db:
                res = await db.execute(
                    select(GenerationJob)
                    .where(GenerationJob.status == "queued")
                    .order_by(GenerationJob.created_at.asc())
                    .limit(1)
                )
                job = res.scalar_one_or_none()
                if job:
                    job.status = "running"
                    await db.commit()
                    await db.refresh(job)

                    try:
                        result = await generate_music(
                            prompt=job.prompt,
                            duration_sec=job.duration_sec,
                            instrumental=job.instrumental,
                            is_test=job.is_test,
                            mock_config=job.mock_config,
                        )
                        await db.refresh(job)
                        if job.status == "canceled":
                            continue

                        file_name = save_audio_file(job.id, result.ext, result.audio_bytes)
                        job.status = "succeeded"
                        job.file_name = file_name
                        job.actual_duration_sec = result.actual_duration_sec
                        job.model = result.model_name
                        job.completed_at = datetime.now(timezone.utc)
                        await db.commit()
                        await enqueue_webhook_event(db, job.account_id, "generation.succeeded", format_job(job))
                    except Exception as exc:
                        await db.refresh(job)
                        if job.status != "canceled":
                            job.status = "failed"
                            job.error_message = str(exc)
                            job.completed_at = datetime.now(timezone.utc)
                            await db.commit()
                            await refund_failed_job(db, job)
                            await enqueue_webhook_event(db, job.account_id, "generation.failed", format_job(job))

                await process_pending_webhooks(db)
        except Exception:
            pass
        await asyncio.sleep(0.1)

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    worker_task = asyncio.create_task(background_worker_loop())
    yield
    worker_task.cancel()

app = FastAPI(
    title="Soundverse Enterprise Music API",
    version="1.0.0",
    description="Self-serve enterprise AI music generation API with strict concurrency-safe metering.",
    lifespan=lifespan,
)

@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    req_id = f"req_{uuid.uuid4().hex[:12]}"
    return JSONResponse(
        status_code=exc.status_code,
        headers=exc.headers,
        content={
            "error": {
                "type": exc.error_type,
                "code": exc.code,
                "message": exc.message,
                "request_id": req_id,
            }
        },
    )

# --- Schemas ---
class CreateGenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=1000)
    duration_sec: int = Field(default=30, ge=1, le=300)
    license: str = Field(default="royalty_free")
    instrumental: bool = Field(default=True)
    metadata: dict = Field(default_factory=dict)
    mock_config: dict | None = Field(default=None)

class CreateWebhookRequest(BaseModel):
    url: str
    events: list[str] = Field(default=["generation.succeeded", "generation.failed"])

# --- Public API Endpoints ---
@app.post("/v1/generations", status_code=202)
async def create_generation(
    payload: CreateGenerationRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    auth: AuthContext = Depends(require_scope("generations:write")),
    db: AsyncSession = Depends(get_db),
):
    body_dict = payload.model_dump()
    req_hash = hashlib.sha256(json.dumps(body_dict, sort_keys=True).encode("utf-8")).hexdigest()
    idem_record = None
    account_id = auth.account.id

    if idempotency_key:
        idem_record = IdempotencyKey(
            account_id=account_id,
            idem_key=idempotency_key,
            request_hash=req_hash,
            state="IN_PROGRESS",
        )
        db.add(idem_record)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            existing_res = await db.execute(
                select(IdempotencyKey).where(
                    IdempotencyKey.account_id == account_id,
                    IdempotencyKey.idem_key == idempotency_key,
                )
            )
            existing = existing_res.scalar_one()
            if existing.request_hash != req_hash:
                raise ApiError(
                    422,
                    "idempotency_error",
                    "idempotency_key_reused_with_different_payload",
                    "Idempotency-Key was already used with a different request payload.",
                    headers=auth.rate_headers,
                )
            if existing.state == "IN_PROGRESS":
                raise ApiError(
                    409,
                    "idempotency_error",
                    "idempotency_conflict_in_progress",
                    "A request with this Idempotency-Key is currently being processed.",
                    headers=auth.rate_headers,
                )
            return JSONResponse(
                status_code=existing.response_status or 202,
                content=existing.response_body,
                headers=auth.rate_headers,
            )

    try:
        job = await reserve_generation_resources(
            db=db,
            account=auth.account,
            api_key=auth.api_key,
            prompt=payload.prompt,
            duration_sec=payload.duration_sec,
            license_name=payload.license,
            instrumental=payload.instrumental,
            metadata=payload.metadata,
            mock_config=payload.mock_config,
        )
        resp_body = format_job(job)
        if idem_record:
            idem_record.state = "COMPLETED"
            idem_record.response_status = 202
            idem_record.response_body = resp_body
            await db.commit()
        return JSONResponse(status_code=202, content=resp_body, headers=auth.rate_headers)
    except ApiError as exc:
        if idem_record:
            await db.delete(idem_record)
            await db.commit()
        exc.headers.update(auth.rate_headers)
        raise

@app.get("/v1/generations/{job_id}")
async def get_generation(
    job_id: str,
    auth: AuthContext = Depends(require_scope("generations:read")),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(GenerationJob).where(
            GenerationJob.id == job_id,
            GenerationJob.account_id == auth.account.id,
        )
    )
    job = res.scalar_one_or_none()
    if not job:
        raise ApiError(404, "not_found_error", "generation_not_found", "Generation job not found.", headers=auth.rate_headers)
    return JSONResponse(status_code=200, content=format_job(job), headers=auth.rate_headers)

@app.get("/v1/generations")
async def list_generations(
    status: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(require_scope("generations:read")),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(GenerationJob).where(GenerationJob.account_id == auth.account.id)
    if status:
        stmt = stmt.where(GenerationJob.status == status)
    stmt = stmt.order_by(GenerationJob.created_at.desc()).limit(limit).offset(offset)
    jobs = (await db.execute(stmt)).scalars().all()
    return JSONResponse(
        status_code=200,
        content={"data": [format_job(j) for j in jobs], "limit": limit, "offset": offset},
        headers=auth.rate_headers,
    )

@app.post("/v1/generations/{job_id}/cancel")
async def cancel_generation(
    job_id: str,
    auth: AuthContext = Depends(require_scope("generations:write")),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(GenerationJob).where(
            GenerationJob.id == job_id,
            GenerationJob.account_id == auth.account.id,
        )
    )
    job = res.scalar_one_or_none()
    if not job:
        raise ApiError(404, "not_found_error", "generation_not_found", "Generation job not found.", headers=auth.rate_headers)
    if job.status in ("succeeded", "failed", "canceled"):
        raise ApiError(400, "invalid_request_error", "job_not_cancelable", f"Cannot cancel job in '{job.status}' state.", headers=auth.rate_headers)

    job.status = "canceled"
    job.completed_at = datetime.now(timezone.utc)
    await db.commit()
    await refund_failed_job(db, job)
    return JSONResponse(status_code=200, content=format_job(job), headers=auth.rate_headers)

@app.get("/v1/usage")
async def get_usage(
    auth: AuthContext = Depends(require_scope("generations:read")),
    db: AsyncSession = Depends(get_db),
):
    plan_cfg = PLANS[auth.account.plan]
    used = await get_period_credits_used(db, auth.account)
    allowance = plan_cfg["monthly_allowance"]
    remaining = max(0, allowance - used)
    overage = max(0, used - allowance) if plan_cfg["allow_overage"] else 0

    return JSONResponse(
        status_code=200,
        content={
            "account_id": auth.account.id,
            "plan": auth.account.plan,
            "period_start": auth.account.period_start.isoformat(),
            "monthly_allowance": allowance,
            "credits_used": used,
            "credits_remaining": remaining,
            "overage_credits": overage,
        },
        headers=auth.rate_headers,
    )

@app.post("/v1/webhook_endpoints", status_code=201)
async def create_webhook_endpoint(
    payload: CreateWebhookRequest,
    auth: AuthContext = Depends(require_scope("generations:write")),
    db: AsyncSession = Depends(get_db),
):
    validate_webhook_url(payload.url)
    ep = WebhookEndpoint(
        account_id=auth.account.id,
        url=payload.url,
        events=payload.events,
    )
    db.add(ep)
    await db.commit()
    await db.refresh(ep)
    return JSONResponse(
        status_code=201,
        content={
            "id": ep.id,
            "url": ep.url,
            "secret": ep.secret,
            "events": ep.events,
            "created_at": ep.created_at.isoformat(),
        },
        headers=auth.rate_headers,
    )

@app.get("/v1/webhook_endpoints")
async def list_webhook_endpoints(
    auth: AuthContext = Depends(require_scope("generations:read")),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(select(WebhookEndpoint).where(WebhookEndpoint.account_id == auth.account.id))
    eps = res.scalars().all()
    return JSONResponse(
        status_code=200,
        content={
            "data": [
                {"id": ep.id, "url": ep.url, "events": ep.events, "created_at": ep.created_at.isoformat()}
                for ep in eps
            ]
        },
        headers=auth.rate_headers,
    )

@app.delete("/v1/webhook_endpoints/{endpoint_id}")
async def delete_webhook_endpoint(
    endpoint_id: str,
    auth: AuthContext = Depends(require_scope("generations:write")),
    db: AsyncSession = Depends(get_db),
):
    res = await db.execute(
        select(WebhookEndpoint).where(
            WebhookEndpoint.id == endpoint_id,
            WebhookEndpoint.account_id == auth.account.id,
        )
    )
    ep = res.scalar_one_or_none()
    if not ep:
        raise ApiError(404, "not_found_error", "webhook_not_found", "Webhook endpoint not found.", headers=auth.rate_headers)
    await db.delete(ep)
    await db.commit()
    return JSONResponse(status_code=200, content={"deleted": True, "id": endpoint_id}, headers=auth.rate_headers)

@app.get("/v1/files/{file_name}")
async def download_signed_file(file_name: str, expires: int = Query(...), sig: str = Query(...)):
    if not verify_file_signature(file_name, expires, sig):
        raise ApiError(403, "authentication_error", "expired_or_invalid_signature", "Audio download URL has expired or is invalid.")
    safe_name = os.path.basename(file_name)
    full_path = os.path.join(settings.STORAGE_DIR, safe_name)
    if not os.path.exists(full_path):
        raise ApiError(404, "not_found_error", "file_not_found", "Audio file not found.")
    return FileResponse(full_path)

# --- Dashboard & Account Web Routes ---
def get_current_user_id(request: Request) -> str | None:
    cookie = request.cookies.get("session")
    if not cookie:
        return None
    try:
        return serializer.loads(cookie)
    except Exception:
        return None

def render_index(request: Request, error: str | None = None, org_name: str = "", email: str = "", plan: str = "starter"):
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "error": error,
            "org_name": org_name,
            "email": email,
            "plan": plan,
        },
    )

@app.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    if get_current_user_id(request):
        return RedirectResponse("/dashboard", status_code=302)
    return render_index(request)

@app.post("/signup")
async def signup(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    org_name: str = Form(...),
    plan: str = Form("starter"),
    db: AsyncSession = Depends(get_db),
):
    org_name = org_name.strip()
    email = email.strip().lower()

    if not re.fullmatch(r"[A-Za-z0-9 ]{2,60}", org_name):
        return render_index(
            request,
            error="Organization name must be 2–60 characters (letters, numbers, and spaces only).",
            org_name=org_name,
            email=email,
            plan=plan,
        )
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        return render_index(
            request,
            error="Please enter a valid work email address (e.g. dev@acme.com).",
            org_name=org_name,
            email=email,
            plan=plan,
        )
    if len(password) < 8 or not re.search(r"[^A-Za-z0-9]", password):
        return render_index(
            request,
            error="Password must be at least 8 characters total and include at least 1 special character (e.g. Acme@123).",
            org_name=org_name,
            email=email,
            plan=plan,
        )

    existing = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if existing:
        return render_index(
            request,
            error="Email already registered.",
            org_name=org_name,
            email=email,
            plan=plan,
        )
    if plan not in PLANS:
        plan = "starter"
    account = Account(name=org_name, plan=plan)
    db.add(account)
    await db.flush()

    user = User(
        email=email,
        password_hash=hash_secret(password),
        account_id=account.id,
        is_verified=False,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)

    verify_link = f"{settings.BASE_URL}/verify?token={user.verification_token}"
    print(f"\n[EMAIL VERIFICATION] Click to verify {email}: {verify_link}\n", flush=True)

    resp = RedirectResponse("/dashboard", status_code=302)
    resp.set_cookie("session", serializer.dumps(user.id), httponly=True)
    return resp

@app.get("/verify")
async def verify_email(token: str, db: AsyncSession = Depends(get_db)):
    user = (await db.execute(select(User).where(User.verification_token == token))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=400, detail="Invalid verification token")
    user.is_verified = True
    await db.commit()
    return RedirectResponse("/dashboard", status_code=302)

@app.post("/login")
async def login(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    email = email.strip().lower()
    user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()
    if not user or user.password_hash != hash_secret(password):
        return render_index(request, error="Invalid email or password.")
    resp = RedirectResponse("/dashboard", status_code=302)
    resp.set_cookie("session", serializer.dumps(user.id), httponly=True)
    return resp

@app.post("/logout")
async def logout():
    resp = RedirectResponse("/", status_code=302)
    resp.delete_cookie("session")
    return resp

@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request, new_secret: str | None = None, db: AsyncSession = Depends(get_db)):
    user_id = get_current_user_id(request)
    if not user_id:
        return RedirectResponse("/", status_code=302)
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        return RedirectResponse("/", status_code=302)
    account = (await db.execute(select(Account).where(Account.id == user.account_id))).scalar_one()
    keys = (await db.execute(select(ApiKey).where(ApiKey.account_id == account.id).order_by(ApiKey.created_at.desc()))).scalars().all()
    jobs = (await db.execute(select(GenerationJob).where(GenerationJob.account_id == account.id).order_by(GenerationJob.created_at.desc()).limit(15))).scalars().all()
    audits = (await db.execute(select(AuditLog).where(AuditLog.account_id == account.id).order_by(AuditLog.created_at.desc()).limit(15))).scalars().all()
    used = await get_period_credits_used(db, account)
    allowance = PLANS[account.plan]["monthly_allowance"]

    key_usage_rows = (await db.execute(
        select(
            UsageLedger.api_key_id,
            func.coalesce(func.sum(UsageLedger.credits_delta), 0).label("credits"),
            func.count(UsageLedger.id).label("events"),
        )
        .where(UsageLedger.account_id == account.id, UsageLedger.period_start == account.period_start)
        .group_by(UsageLedger.api_key_id)
    )).all()
    key_map = {k.id: k for k in keys}
    usage_by_key = [
        {
            "prefix": key_map[r.api_key_id].prefix if r.api_key_id in key_map else r.api_key_id,
            "name": key_map[r.api_key_id].name if r.api_key_id in key_map else "Deleted Key",
            "credits": int(r.credits),
            "events": int(r.events),
        }
        for r in key_usage_rows
    ]

    day_usage_rows = (await db.execute(
        select(
            func.date(UsageLedger.created_at).label("day"),
            func.coalesce(func.sum(UsageLedger.credits_delta), 0).label("credits"),
            func.count(UsageLedger.id).label("events"),
        )
        .where(UsageLedger.account_id == account.id)
        .group_by(func.date(UsageLedger.created_at))
        .order_by(func.date(UsageLedger.created_at).desc())
        .limit(7)
    )).all()
    usage_by_day = [{"day": str(r.day), "credits": int(r.credits), "events": int(r.events)} for r in day_usage_rows]

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "account": account,
            "plans": PLANS,
            "keys": keys,
            "jobs": jobs,
            "audits": audits,
            "usage_by_key": usage_by_key,
            "usage_by_day": usage_by_day,
            "used": used,
            "allowance": allowance,
            "remaining": max(0, allowance - used),
            "new_secret": new_secret,
            "verify_link": f"{settings.BASE_URL}/verify?token={user.verification_token}",
        },
    )

@app.post("/dashboard/keys")
async def create_key_ui(
    request: Request,
    name: str = Form("API Key"),
    mode: str = Form("test"),
    scopes: list[str] = Form(["generations:read", "generations:write"]),
    db: AsyncSession = Depends(get_db),
):
    user_id = get_current_user_id(request)
    if not user_id:
        return RedirectResponse("/", status_code=302)
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
    raw_secret, prefix, key_hash = generate_api_key(mode)
    api_key = ApiKey(
        account_id=user.account_id,
        name=name,
        prefix=prefix,
        key_hash=key_hash,
        mode=mode,
        scopes=scopes,
    )
    db.add(api_key)
    await db.flush()
    await record_audit(db, user.account_id, user.email, "key.created", api_key.id, f"Created {mode} key '{name}' ({prefix}...)")
    await db.commit()
    return RedirectResponse(f"/dashboard?new_secret={raw_secret}", status_code=302)

@app.post("/dashboard/keys/{key_id}/revoke")
async def revoke_key_ui(key_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user_id = get_current_user_id(request)
    if not user_id:
        return RedirectResponse("/", status_code=302)
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
    key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.account_id == user.account_id))).scalar_one_or_none()
    if key:
        key.revoked_at = datetime.now(timezone.utc)
        await record_audit(db, user.account_id, user.email, "key.revoked", key.id, f"Revoked key {key.prefix}...")
        await db.commit()
    return RedirectResponse("/dashboard", status_code=302)

@app.post("/dashboard/keys/{key_id}/rotate")
async def rotate_key_ui(key_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    user_id = get_current_user_id(request)
    if not user_id:
        return RedirectResponse("/", status_code=302)
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
    old_key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id, ApiKey.account_id == user.account_id))).scalar_one_or_none()
    if not old_key:
        return RedirectResponse("/dashboard", status_code=302)

    old_key.expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
    raw_secret, prefix, key_hash = generate_api_key(old_key.mode)
    new_key = ApiKey(
        account_id=user.account_id,
        name=f"{old_key.name} (rotated)",
        prefix=prefix,
        key_hash=key_hash,
        mode=old_key.mode,
        scopes=old_key.scopes,
    )
    db.add(new_key)
    await db.flush()
    await record_audit(db, user.account_id, user.email, "key.rotated", old_key.id, f"Rotated {old_key.prefix}... -> {prefix}... (24h grace)")
    await db.commit()
    return RedirectResponse(f"/dashboard?new_secret={raw_secret}", status_code=302)

@app.post("/dashboard/plan")
async def change_plan_ui(request: Request, plan: str = Form(...), db: AsyncSession = Depends(get_db)):
    user_id = get_current_user_id(request)
    if not user_id:
        return RedirectResponse("/", status_code=302)
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
    account = (await db.execute(select(Account).where(Account.id == user.account_id))).scalar_one()
    if plan in PLANS and plan != account.plan:
        old_plan = account.plan
        account.plan = plan
        await record_audit(db, user.account_id, user.email, "plan.changed", account.id, f"Switched plan {old_plan} -> {plan}")
        await db.commit()
    return RedirectResponse("/dashboard", status_code=302)