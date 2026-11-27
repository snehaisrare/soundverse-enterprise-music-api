```markdown
# Architectural Decisions & Trade-Offs

## 1. Concurrency Control & Rate Limiting (`app/metering.py`)
* **Decision:** Implemented per-account `asyncio.Lock` primitives paired with in-memory sliding-window rate-limit buckets and an append-only SQLite ledger.
* **Why:** Guarantees strict enforcement of parallel generation slots (e.g., 3 concurrent jobs on `Starter`) and prevents race conditions or negative credit balances under burst traffic without requiring external infrastructure to run locally.
* **Production Trade-Off:** In-process locks and memory buckets only coordinate requests within a single worker process. For horizontal scaling across multiple nodes, I would migrate account locks to PostgreSQL row-level locking (`SELECT ... FOR UPDATE`) and move rate-limit counters to Redis.

## 2. Password Hashing (`app/security.py`)
* **Decision:** Used SHA-256 for dashboard user authentication and API key storage.
* **Why:** Keeps the project lightweight and portable with zero native C-extension build dependencies across Windows, macOS, and Linux environments.
* **Production Trade-Off:** While SHA-256 is cryptographically sound for high-entropy random API keys (`sk_live_...`), human-chosen dashboard passwords in production should use a memory-hard, salted password hashing algorithm such as **Argon2id** or **bcrypt**.

## 3. Webhook Delivery & Dead-Letter Handling (`app/webhooks.py`)
* **Decision:** Built an asynchronous retry worker using exponential backoff (up to 5 delivery attempts) with HMAC-SHA256 signatures and timestamp headers.
* **Why:** Absorbs transient downstream receiver outages while preventing replay attacks.
* **Production Trade-Off:** After 5 failed attempts, deliveries are marked `failed` in the database. In production, I would back this with a persistent message queue (e.g., Celery/Redis or SQS) and expose a manual "Retry Delivery" button in the dashboard UI for dead-letter events.

## 4. Test vs. Live Key Isolation (`app/providers.py`)
* **Decision:** Routed `sk_test_` keys to a deterministic mock provider that charges `0` credits while executing the full authentication, scope, rate-limit, and async polling pipeline.
* **Why:** Lets enterprise developers validate their integration and webhook handlers safely in CI/CD without burning paid credits.