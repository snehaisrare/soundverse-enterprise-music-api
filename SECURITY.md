# Security Architecture & Controls

## 1. API Key Storage & Lifecycle
* **One-Time Secret Exposure:** Full API keys (`sk_test_...` / `sk_live_...`) are returned only at creation or rotation time.
* **Hashed Persistence:** Only the SHA-256 digest and a 14-character prefix are persisted in the database, preventing credential exposure if database snapshots are compromised.
* **Zero-Downtime Rotation & Revocation:** Rotating a key immediately activates the new secret while granting the previous key a 24-hour grace window. Revoking a key invalidates it instantaneously (`401 revoked_api_key`).
* **Scope Enforcement:** Keys enforce granular `read` and `write` scopes per endpoint.

## 2. Webhook SSRF & Replay Protection
* **SSRF Prevention:** Before saving or dispatching to a webhook URL, the server validates the URL scheme and resolves DNS to block loopback (`127.0.0.0/8`, `::1`), link-local/cloud metadata (`169.254.169.254`), and private RFC-1918 IP ranges.
* **Replay Protection:** Every webhook request includes an `X-Timestamp` header and an HMAC-SHA256 `X-Signature` computed over `timestamp.payload`, allowing receivers to reject stale or tampered deliveries.

## 3. Signed Expiring Media URLs
* Generated audio files are not served from unauthenticated static directories. Download endpoints verify an HMAC signature and expiration timestamp before streaming audio bytes.

## 4. Auditability & Ledger Integrity
* **Append-Only Ledger:** All credit grants, top-ups, generation debits, and automatic failure refunds are recorded as immutable ledger entries.
* **Security Audit Log:** Captures account verification, plan changes, webhook updates, and API key creation, rotation, and revocation events.