import hashlib
import hmac
import ipaddress
import secrets
import socket
import time
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import urlparse
from fastapi import Request, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.config import settings, PLANS
from app.database import get_db
from app.models import ApiKey, Account

bearer_scheme = HTTPBearer(auto_error=False)

class ApiError(Exception):
    def __init__(self, status_code: int, error_type: str, code: str, message: str, headers: dict | None = None):
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.message = message
        self.headers = headers or {}

def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()

def generate_api_key(mode: str) -> tuple[str, str, str]:
    prefix_tag = "sk_test_" if mode == "test" else "sk_live_"
    raw = prefix_tag + secrets.token_hex(24)
    return raw, raw[:14], hash_secret(raw)

def sign_file_url(file_name: str, expires_in_sec: int = 3600) -> str:
    expires = int(time.time()) + expires_in_sec
    msg = f"{file_name}:{expires}".encode("utf-8")
    sig = hmac.new(settings.SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"{settings.BASE_URL}/v1/files/{file_name}?expires={expires}&sig={sig}"

def verify_file_signature(file_name: str, expires: int, sig: str) -> bool:
    if int(time.time()) > expires:
        return False
    msg = f"{file_name}:{expires}".encode("utf-8")
    expected = hmac.new(settings.SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)

def validate_webhook_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ApiError(400, "invalid_request_error", "invalid_webhook_url", "Webhook URL must be a valid http or https URL.")
    hostname = parsed.hostname.lower()
    if hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise ApiError(400, "invalid_request_error", "ssrf_blocked", "Private or loopback webhook hosts are not allowed.")
    try:
        infos = socket.getaddrinfo(hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror:
        raise ApiError(400, "invalid_request_error", "unresolvable_webhook_host", "Could not resolve webhook hostname.")
    for info in infos:
        ip_str = info[4][0]
        ip = ipaddress.ip_address(ip_str)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ApiError(400, "invalid_request_error", "ssrf_blocked", f"Blocked private/link-local IP address: {ip_str}")

_rate_buckets: dict[str, list[float]] = defaultdict(list)

def check_rate_limit(account: Account) -> dict[str, str]:
    plan_cfg = PLANS[account.plan]
    now = time.time()

    hour_key = f"{account.id}:hour"
    day_key = f"{account.id}:day"

    _rate_buckets[hour_key] = [t for t in _rate_buckets[hour_key] if now - t < 3600]
    _rate_buckets[day_key] = [t for t in _rate_buckets[day_key] if now - t < 86400]

    hour_limit = plan_cfg["req_per_hour"]
    day_limit = plan_cfg["req_per_day"]

    hour_remaining = max(0, hour_limit - len(_rate_buckets[hour_key]))

    headers = {
        "X-RateLimit-Limit": str(hour_limit),
        "X-RateLimit-Remaining": str(max(0, hour_remaining - 1)),
        "X-RateLimit-Reset": str(int(now) + 3600),
    }

    if len(_rate_buckets[hour_key]) >= hour_limit:
        raise ApiError(429, "rate_limit_error", "hourly_rate_limit_exceeded", "Hourly request limit exceeded.", headers=headers)
    if len(_rate_buckets[day_key]) >= day_limit:
        raise ApiError(429, "rate_limit_error", "daily_rate_limit_exceeded", "Daily request limit exceeded.", headers=headers)

    _rate_buckets[hour_key].append(now)
    _rate_buckets[day_key].append(now)
    return headers

class AuthContext:
    def __init__(self, account: Account, api_key: ApiKey, rate_headers: dict[str, str]):
        self.account = account
        self.api_key = api_key
        self.rate_headers = rate_headers

def require_scope(required_scope: str):
    async def dependency(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        db: AsyncSession = Depends(get_db),
    ) -> AuthContext:
        if not credentials or credentials.scheme.lower() != "bearer":
            raise ApiError(401, "authentication_error", "missing_api_key", "Missing or malformed Authorization: Bearer <key> header.")
        raw_key = credentials.credentials.strip()
        key_hash = hash_secret(raw_key)

        result = await db.execute(select(ApiKey).where(ApiKey.key_hash == key_hash))
        api_key = result.scalar_one_or_none()
        now = datetime.now(timezone.utc)

        if not api_key:
            raise ApiError(401, "authentication_error", "invalid_api_key", "Invalid API key.")
        if api_key.revoked_at is not None:
            raise ApiError(401, "authentication_error", "revoked_api_key", "This API key has been revoked.")
        if api_key.expires_at is not None:
            exp = api_key.expires_at if api_key.expires_at.tzinfo else api_key.expires_at.replace(tzinfo=timezone.utc)
            if now >= exp:
                raise ApiError(401, "authentication_error", "expired_api_key", "This rotated API key has expired.")
        if required_scope not in (api_key.scopes or []):
            raise ApiError(403, "permission_error", "insufficient_scope", f"API key lacks required scope: {required_scope}")

        acc_res = await db.execute(select(Account).where(Account.id == api_key.account_id))
        account = acc_res.scalar_one()

        rate_headers = check_rate_limit(account)

        api_key.last_used_at = now
        await db.commit()

        return AuthContext(account=account, api_key=api_key, rate_headers=rate_headers)
    return dependency