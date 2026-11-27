# Soundverse Enterprise Music API

A multi-tenant B2B music generation API and self-serve developer control plane built with FastAPI. It provides scoped API key lifecycle management, concurrency-safe credit metering backed by an append-only ledger, asynchronous generation workers, replay-safe webhooks, and a live developer dashboard.

* **Walkthrough Demo:** [https://www.loom.com/share/19cfc599e6d34ebf93496f96d4c45f17]

## Quickstart (Setup, Run & Test)

    git clone <https://github.com/snehaisrare/soundverse-enterprise-music-api.git>
    cd <soundverse-enterprise-music-api>
    python -m venv .venv
    source .venv/bin/activate        # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    cp .env.example .env
    uvicorn app.main:app --reload    # Dashboard: http://127.0.0.1:8000 | Docs: http://127.0.0.1:8000/docs

    # In a second terminal:
    python quickstart.py             # End-to-end integration flow
    pytest -v                        # Run all 14 acceptance & concurrency tests

## Core Features & Production Safeguards

* **Developer Control Plane (`/`, `/dashboard`):** Account registration with input and password validation (preserving form inputs on error), email verification, plan switching (`Starter` with 200 credits & 3 parallel slots, `Pro`, `Enterprise`), instant credit top-ups, and live daily/per-key usage reconciliation.
* **Scoped API Key Lifecycle (`sk_test_` / `sk_live_`):** Granular `read`/`write` scopes, one-time secret display stored purely as SHA-256 hashes + 14-char prefix, **zero-downtime key rotation** (24-hour grace period), and **immediate revocation** (`401 revoked_api_key`).
* **Concurrency-Safe Metering & Ledger:** Per-account `asyncio.Lock` prevents race conditions and enforces parallel slot limits; supports `Idempotency-Key` headers to prevent duplicate charges and issues automatic credit refunds on provider failures.
* **Async Generation & Signed Media URLs:** `POST /v1/generations` returns `202 Accepted` immediately while background workers synthesize audio served through expiring, HMAC-signed download URLs.
* **Replay-Safe, SSRF-Protected Webhooks:** Resolves DNS to block localhost and private IP ranges, signs payloads with `X-Signature` + `X-Timestamp`, and retries failures up to 5 times with exponential backoff.
* **Security Audit Log:** Records all sensitive account and key lifecycle events (`key.created`, `key.rotated`, `key.revoked`, plan changes).

## Key API Endpoints

| Method | Endpoint | Auth / Scope | Description |
| :--- | :--- | :--- | :--- |
| `GET / POST` | `/`, `/login`, `/logout` | Session | Developer sign-up, login, and session management |
| `GET` | `/dashboard` | Session | Control plane for credits, plans, keys, webhooks, and logs |
| `POST` | `/v1/generations` | Bearer (`write`) | Queue an async music generation job (`202 Accepted`) |
| `GET` | `/v1/generations/{job_id}` | Bearer (`read`) | Poll job status and retrieve signed `audio_url` |
| `GET` | `/v1/generations/{job_id}/audio` | HMAC Signature | Download generated audio via expiring signed URL |
| `GET` | `/v1/usage` | Bearer (`read`) | Query remaining credits and usage summary |

## Acceptance Test Coverage (`pytest -v`)

Validates 14 end-to-end and edge-case scenarios: registration and verification, plan upgrades and top-ups, `sk_test_` vs. `sk_live_` isolation, `read`/`write` scope enforcement, SHA-256 hashed key storage, 24h zero-downtime key rotation, instant revocation, parallel slot concurrency (20 concurrent Starter requests -> 3 succeed, 17 return `429`), credit exhaustion (`402`), automatic failure refunds, `Idempotency-Key` deduplication, HMAC-signed audio URLs, webhook replay protection, and SSRF IP blocking.

## Repository Structure & Documentation

* `app/` — `main.py` (routes/UI), `metering.py` (locks & ledger), `security.py` (hashing, HMAC, SSRF), `providers.py` (mock/live adapters), `webhooks.py` (retries)
* `tests/` — 14 acceptance and concurrency test scenarios
* `quickstart.py` — Single-command reference developer integration script
* [`DECISIONS.md`](./DECISIONS.md) — Architectural choices and multi-node scaling trade-offs
* [`SECURITY.md`](./SECURITY.md) — Threat model, cryptographic controls, and audit logging
* [`AI_USAGE.md`](./AI_USAGE.md) — Transparent disclosure of AI tooling used