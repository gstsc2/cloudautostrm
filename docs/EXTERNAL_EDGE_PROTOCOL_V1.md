# External Edge Protocol v1 / v1.1 Specification

- **Protocol Identifier**: `edge-v1` (with backward-compatible `edge-v1.1` heartbeat & management extensions)
- **Status**: Open, vendor-agnostic HTTP + HMAC-SHA256 + Webhook specification
- **Audience**: Developers of any third-party Go, Rust, Python, Node.js, or Nginx/OpenResty edge gateway

`External Edge Protocol v1` defines a clean control-plane / data-plane separation between a `cloudautostrm` origin instance and one or more external edge gateways. Any independent edge gateway implementing this specification can pair with an origin instance, resolve direct cloud-storage links or authorized upstream stream headers over HMAC-authenticated HTTP, trigger multi-account/CAS failover, and receive signed cache invalidation webhooks.

Built-in playback endpoints (`/dl2/`, `/dl/`, `/dav/`, and `:8097` reverse proxy) remain completely independent and require zero external edge nodes.

---

## 1. Architecture Overview

```text
+------------------+     1. Playback / Range      +------------------------+
|  Media Player    | ---------------------------> |  External Edge Gateway |
+------------------+                              |  (Go / Rust / Nginx)   |
        |                                         +------------------------+
        |                                            |              ^
        | 3a. 307 Redirect (mode="redirect")         | 2. POST      | 4. Signed
        v     or Stream via Edge (mode="proxy")      | /api/dl2/    |    Invalidate
+------------------+                                 | edge/resolve |    Webhook
| Cloud CDN        | <-------------------------------+              |
+------------------+   3b. Direct CDN pull (stream_headers)         |
                                                     v              |
                                                  +------------------------+
                                                  |  cloudautostrm Origin  |
                                                  |  (/api/dl2/edge/*)     |
                                                  +------------------------+
```

### Design Principles
1. **Zero Lock-In**: Standard JSON over HTTP(S), standard SHA-256 + HMAC-SHA256 signatures, and standard Base64 pairing tokens.
2. **Least Privilege by Default**: Newly paired nodes default to `scope = "redirect_only"`. Sensitive upstream cookies/headers are never exposed unless explicitly authorized (`scope = "stream_headers"`).
3. **Replay & IDOR Resistance**: Every `resolve` request and outbound `invalidate` webhook is signed with timestamp (`±60s`) and nonce (`120s` replay window). Optional file anchors are verified server-side via HMAC before trust.

---

## 2. Endpoints Summary

| Endpoint | Method | Auth | Purpose |
| :--- | :--- | :--- | :--- |
| `/api/dl2/edge/pair` | `POST` | JWT (`TASK_WRITE`) | Generate 10-minute one-time pairing code & Base64 token |
| `/api/dl2/edge/register` | `POST` | One-time `pair_code` | Exchange pairing code for permanent `node_id` + `node_secret` |
| `/api/dl2/edge/nodes` | `GET` | JWT (`TASK_READ`) | List registered edge nodes (never returns secrets) |
| `/api/dl2/edge/nodes/{node_id}` | `GET` | JWT (`TASK_READ`) | Get metadata for a single node (returns `404` if missing) |
| `/api/dl2/edge/nodes` | `POST` | JWT (`TASK_WRITE`) | Manually create a node and receive one-time `node_secret` |
| `/api/dl2/edge/nodes/{node_id}` | `PATCH` | JWT (`TASK_WRITE`) | Partially update node name, scope, CIDRs, webhook URL, `group_name`, `admin_url`, `allowed_drives`, `max_resolve_qps`, or enabled state |
| `/api/dl2/edge/nodes/batch-toggle` | `POST` | JWT (`TASK_WRITE`) | *(v1.1)* Batch enable or disable multiple nodes (`node_ids`, `enabled`) |
| `/api/dl2/edge/nodes/{node_id}/rotate-secret` | `POST` | JWT (`TASK_WRITE`) | Rotate HMAC secret with optional `grace_seconds` (`0–3600`; `0` immediate revoke, `>0` dual-secret overlap window) |
| `/api/dl2/edge/nodes/{node_id}` | `DELETE` | JWT (`TASK_WRITE`) | Revoke and delete a node |
| `/api/dl2/edge/nodes/{node_id}/test-webhook` | `POST` | JWT (`TASK_WRITE`) | *(v1.1)* Send signed `event="ping"` webhook probe (non-destructive) and measure RTT |
| `/api/dl2/edge/invalidate-all` | `POST` | JWT (`TASK_WRITE`) | *(v1.1)* Push cache invalidation webhook to all or filtered (`group_name` / `node_ids`) enabled nodes |
| `/api/dl2/edge/heartbeat` | `POST` | HMAC-SHA256 (`X-Edge-*`) | *(v1.1)* Periodic 30–60s node heartbeat & runtime telemetry snapshot (offline threshold: 180s) |
| `/api/dl2/edge/resolve` | `POST` | HMAC-SHA256 (`X-Edge-*`) | Resolve cloud link / optional upstream headers for a media path |

---

## 3. Pairing & Node Registration Flow

### 3.1 Generate One-Time Pairing Token (`POST /api/dl2/edge/pair`)

Requires authenticated user with `TASK_WRITE` permission.

**Request Body (JSON)**:
```json
{
  "origin_url": "https://origin.example.com:5116",
  "scope": "redirect_only"
}
```
- `origin_url` *(optional, string | null)*: Must use `http` or `https` with a non-empty hostname and no control characters. Trailing `/` is stripped. If omitted, derived from the request base URL (honoring `X-Forwarded-Proto` / `X-Forwarded-Host` only from trusted proxies).
- `scope` *(optional, string)*: `"redirect_only"` (default) or `"stream_headers"`.

**Response (`200 OK`)**:
```json
{
  "ok": true,
  "protocol": "edge-v1",
  "pair_code": "cas_pair_xYz123...",
  "origin_url": "https://origin.example.com:5116",
  "scope": "redirect_only",
  "pairing_token": "eyJwcm90b2NvbCI6ImVkZ2UtdjEiLCJvcmlnaW5fdXJsIjoiaHR0cHM6Ly9vcmlnaW4uZXhhbXBsZS5jb206NTExNiIsInBhaXJfY29kZSI6ImNhc19wYWlyX3hZejEyMy4uLiJ9",
  "expires_in": 600,
  "expires_at": "2026-12-06T14:10:00Z"
}
```

#### Base64 Pairing Payload Format (`pairing_token`)
`pairing_token` is standard Base64 encoding of compact UTF-8 JSON (`separators=(",", ":")`):
```json
{"protocol":"edge-v1","origin_url":"https://origin.example.com:5116","pair_code":"cas_pair_xYz123..."}
```
An edge gateway accepts `pairing_token`, Base64-decodes it, verifies `protocol == "edge-v1"`, and sends `pair_code` to `{origin_url}/api/dl2/edge/register`.

### 3.2 Exchange Pairing Code (`POST /api/dl2/edge/register`)

Unauthenticated endpoint; consumes the one-time `pair_code` atomically.

**Request Body (JSON)**:
```json
{
  "pair_code": "cas_pair_xYz123...",
  "node_name": "edge-hk-01",
  "invalidate_webhook_url": "https://edge-hk.example.com:8098/api/edge/invalidate",
  "allowed_cidrs": "203.0.113.10/32"
}
```
- `pair_code` *(required)*: One-time code issued by `/pair` (TTL `600s`; rejected with `400 EDGE_PAIR_CODE_INVALID` if missing, expired, or already used).
- `node_name` *(required, 1–128 chars)*: Human-readable node label.
- `invalidate_webhook_url` *(optional, max 512 chars)*: Outbound SSRF-validated URL (`400 EDGE_INVALID_WEBHOOK_URL` on invalid/loopback/metadata/blocked-port targets; RFC1918 LAN targets are permitted by default when `OUTBOUND_ALLOW_PRIVATE_NETWORKS=true` for NAS/LAN deployments and blocked when `OUTBOUND_ALLOW_PRIVATE_NETWORKS=false`).
- `allowed_cidrs` *(optional, max 512 chars)*: Comma-separated IPv4/IPv6 CIDR list (`400 EDGE_INVALID_CIDRS` on invalid syntax).

> **Privilege Escalation Prevention**: Any `scope` field submitted to `/register` is ignored. The resulting node's `scope` is strictly inherited from the authenticated `/pair` record.

**Response (`200 OK`)**:
```json
{
  "ok": true,
  "protocol": "edge-v1",
  "node_id": "edge_9f8a7b6c5d4e3f2a1b0c9d8e",
  "node_secret": "64-hex-char-256-bit-secret...",
  "name": "edge-hk-01",
  "scope": "redirect_only",
  "enabled": true,
  "created_at": "2026-12-06T14:00:12Z"
}
```
`node_secret` is returned **only once** in plaintext here (or on manual node creation / secret rotation). Store it securely on the edge gateway.

---

## 4. Node Management CRUD (Origin Admin API)

All management endpoints require JWT authentication with `TASK_READ` or `TASK_WRITE`. Never expose `secret_encrypted` or plaintext `node_secret` in list/get/update responses.

- **`GET /api/dl2/edge/nodes`** (`TASK_READ`):
  Returns `{"items": [EdgeGatewayNode, ...], "total": N}` ordered by `id ASC`.
  Each item includes:
  `id`, `node_id`, `name`, `scope`, `invalidate_webhook_url`, `allowed_cidrs`, `enabled`, `has_secret` (`bool`), `secret_status` (`"encrypted_ok" | "plaintext" | "empty" | "corrupted"`), `group_name`, `admin_url`, `allowed_drives`, `max_resolve_qps`, `prev_secret_expires_at`, `last_seen_at`, `last_ip`, `last_heartbeat_at`, `last_heartbeat_meta`, `last_webhook_at`, `last_webhook_status`, `last_webhook_latency_ms`, `last_webhook_error`, `consecutive_webhook_failures`, `created_at`, `updated_at`.
- **`GET /api/dl2/edge/nodes/{node_id}`** (`TASK_READ`):
  Returns a single `EdgeGatewayNode`, or `404 EDGE_NODE_NOT_FOUND`.
- **`POST /api/dl2/edge/nodes`** (`TASK_WRITE`):
  Creates a node manually (`name`, `scope`, `invalidate_webhook_url`, `allowed_cidrs`, `enabled`, `group_name`, `admin_url`, `allowed_drives`, `max_resolve_qps`) and returns node metadata + `"ok": true` + one-time `"node_secret"`.
- **`PATCH /api/dl2/edge/nodes/{node_id}`** (`TASK_WRITE`):
  Partially updates supplied fields (`name`, `scope`, `invalidate_webhook_url`, `allowed_cidrs`, `enabled`, `group_name`, `admin_url`, `allowed_drives`, `max_resolve_qps`) while preserving omitted fields.
- **`POST /api/dl2/edge/nodes/{node_id}/rotate-secret`** (`TASK_WRITE`):
  Accepts an optional JSON body `{"grace_seconds": 0}` (`0..3600`, default `0`). Generates a fresh 256-bit hex secret; when `grace_seconds == 0` the previous secret is invalidated immediately, and when `grace_seconds > 0` the previous secret remains accepted for inbound HMAC verification until `prev_secret_expires_at` to allow zero-downtime dual-secret rollover. Returns:
  `{"ok": true, "node_id": "...", "node_secret": "...", "rotated_at": "...", "grace_seconds": 0, "prev_secret_expires_at": null}`.
- **`DELETE /api/dl2/edge/nodes/{node_id}`** (`TASK_WRITE`):
  Revokes and deletes the node; returns `{"ok": true, "node_id": "..."}` or `404 EDGE_NODE_NOT_FOUND`.

---

## 5. HMAC-SHA256 Signing & Replay Protection

Both **inbound `POST /api/dl2/edge/resolve`** requests and **outbound Cache Invalidation Webhooks** share the exact same signature algorithm.

### 5.1 Required Headers
| Header | Format / Constraints |
| :--- | :--- |
| `X-Edge-Node` | Node ID (`edge_<24-hex>`) |
| `X-Edge-Ts` | Unix integer timestamp in seconds (e.g. `1796560000`). Must satisfy `abs(now - ts) <= 60`. |
| `X-Edge-Nonce` | Random string, 16–64 characters matching `^[A-Za-z0-9._-]{16,64}$`. Deduplicated per `(node_id, nonce)` over a `120s` replay window. |
| `X-Edge-Sig` | Lowercase/uppercase 64-char hex HMAC-SHA256 digest of the canonical string using UTF-8 `node_secret`. |

### 5.2 Canonical Signing String
```text
{HTTP_METHOD}\n{URL_PATH}\n{X-Edge-Ts}\n{X-Edge-Nonce}\n{SHA256_HEX(raw_body)}
```
Rules:
1. `HTTP_METHOD`: Uppercase HTTP method (e.g. `POST`).
2. `URL_PATH`: Request URL path **without** query string (e.g. `/api/dl2/edge/resolve`, or `urlsplit(webhook_url).path or "/"`).
3. `X-Edge-Ts`: Exact string value of the `X-Edge-Ts` header.
4. `X-Edge-Nonce`: Exact string value of the `X-Edge-Nonce` header.
5. `SHA256_HEX(raw_body)`: Lowercase hex SHA-256 of the exact raw HTTP request body bytes (use SHA-256 of empty bytes `e3b0c442...` if body is empty).
6. Compute `HMAC-SHA256(key = UTF8(node_secret), msg = UTF8(canonical_string))`, hex-encode (64 hex chars), and compare with constant-time equality (`hmac.compare_digest`).

### 5.3 Verification Order (Fail-Closed & Nonce-Flood Safe)
1. Validate header syntax (`X-Edge-Node`, `X-Edge-Ts` within `±60s`, `X-Edge-Nonce` regex).
2. Pre-check `(node_id, nonce)` against the `120s` replay cache; reject duplicates with `401 EDGE_AUTH_INVALID`.
3. Look up node by `node_id` (`401 EDGE_AUTH_INVALID` if missing), check `enabled == true` (`403 EDGE_NODE_DISABLED`), and enforce `allowed_cidrs` if configured (unwrapping IPv4-mapped IPv6 `::ffff:a.b.c.d`; mismatch returns `403 EDGE_IP_FORBIDDEN`).
4. Decrypt stored secret fail-closed (`500 EDGE_SECRET_UNAVAILABLE` if corrupted/empty) and verify `X-Edge-Sig` before mutating the nonce cache (prevents unauthenticated nonce-table flooding).
5. Atomically re-check and commit `(node_id, nonce)` to the bounded replay cache under lock (`TTL = 120s`).

---

## 6. Link Resolution (`POST /api/dl2/edge/resolve`)

### 6.1 Request Body
```json
{
  "drive": "quark",
  "path": "/Movies/Dune.Part.Two.2024.2160p.mkv",
  "user_agent": "Infuse/7.8",
  "client_ip": "203.0.113.42",
  "nocache": false,
  "want_stream_headers": true,
  "quality": "",
  "exclude_account_ids": [],
  "anchor": {
    "fid": "29384712938",
    "aid": 2,
    "pc": "abc123",
    "sz": 18432981234,
    "sig": "hmac_anchor_sig"
  }
}
```
| Field | Type | Description |
| :--- | :--- | :--- |
| `drive` | `string` (`1..32`) | Drive route key (`115`, `189`, `139`, `123`, `aliyun`, `quark`, `uc`, `guangya`, `baidu`, `cas`, `auto`, etc.). |
| `path` | `string` (`1..2048`) | Media path (normalized once server-side). |
| `user_agent` | `string` (optional) | End-player `User-Agent`, forwarded for UA-bound drives (e.g. `115`). |
| `client_ip` | `string` (optional) | End-player IP used for LAN/WAN quality & transport policy evaluation (falls back to caller IP). |
| `nocache` | `boolean` (default `false`) | Bypass & evict server-side cached link (and stale excluded-account cache entries). |
| `want_stream_headers` | `boolean` (default `false`) | Requests `upstream_headers` when `mode == "proxy"`. Ignored unless node `scope == "stream_headers"`. |
| `quality` | `string` (optional) | Explicit transcoding quality override (e.g. `4k`, `super`, `high`, `low`) when supported. |
| `exclude_account_ids` | `int[]` (optional, max 32) | Account IDs to skip during failover resolution. |
| `anchor` | `object` (optional) | Optional `.strm` anchor hint (`fid`, `aid`, `pc`, `sz`, `sig`). |

### 6.2 `anchor` IDOR Verification
If `anchor` is supplied, the origin validates `sig` with `verify_dl2_anchor(drive_key, clean_path, fid, pick_code, account_id, file_size, sig, url_token)`.
- **Valid `sig`**: Uses the fast `fid` / `account_id` lookup path (`hint_trusted = true`).
- **Missing or tampered `sig`**: Silently discards all anchor hints (`hint_trusted = false`) and falls back to authenticated DB path lookup, preventing IDOR across files.

### 6.3 `scope` Security Model & Response Body

#### Case A: `scope == "stream_headers"` AND `want_stream_headers == true` AND `mode == "proxy"`
Returns the upstream CDN URL plus short-lived upstream request headers:
```json
{
  "ok": true,
  "protocol": "edge-v1",
  "drive": "quark",
  "mode": "proxy",
  "url": "https://dl-pc-zb.quark.cn/download/...",
  "proxy_fallback_url": "/dl2/quark/%2FMovies%2FDune.Part.Two.2024.2160p.mkv?token=...",
  "upstream_headers": {
    "User-Agent": "Mozilla/5.0 ...",
    "Referer": "https://pan.quark.cn/",
    "Cookie": "..."
  },
  "headers_ttl": 180,
  "expires_in": 600,
  "expires_at": "2026-12-06T14:10:00Z",
  "content_length": 18432981234,
  "fid": "abc123",
  "account_id": 3,
  "failover_available": true,
  "cache_key_hint": "quark:3:abc123",
  "cache_state": "miss",
  "resolve_ms": 142,
  "hop_ms": 12
}
```
**Mandatory Client Security Rules for `stream_headers`**:
1. **Volatile RAM Only**: Edge gateways **MUST NOT** persist `upstream_headers` to SQLite, local files, Redis, or application logs.
2. **Bounded TTL**: Cache `upstream_headers` in memory for at most `min(headers_ttl, expires_in)` seconds.
3. **Transport Protection**: Use `stream_headers` only over HTTPS, WireGuard/VPN, or isolated private LAN links, paired with `allowed_cidrs`.

#### Case B: `scope == "redirect_only"` OR `want_stream_headers == false` OR `mode == "redirect"`
- `upstream_headers` and `headers_ttl` keys are **completely omitted** from the JSON response.
- If `mode == "redirect"`, `url` is the direct CDN URL (`307` target for the media player).
- If `mode == "proxy"` (without authorized headers), `url` equals `proxy_fallback_url` (`/dl2/{drive}/{encoded_path}` with `?token=...` if configured), allowing the edge gateway to fall back seamlessly to the origin streaming proxy without ever handling drive cookies.

> Note: Neither `account_name` nor encrypted/plaintext drive credentials are ever included in responses.

### 6.4 Authenticated Handshake / Heartbeat Probe (`drive == "__ping__"`)

Edge gateways may verify HMAC credentials and update `last_seen_at` / `last_ip` immediately after registration (or periodically as a lightweight heartbeat) by sending a signed `POST /api/dl2/edge/resolve` with:
```json
{
  "drive": "__ping__",
  "path": "/__handshake__",
  "nocache": true
}
```
After full `X-Edge-*` HMAC, replay-nonce, `enabled`, and `allowed_cidrs` verification succeeds (and `last_seen_at` / `last_ip` are updated), the origin returns `200 OK` without hitting upstream cloud drives or incrementing `resolves_failed`:
```json
{
  "ok": true,
  "protocol": "edge-v1",
  "drive": "__ping__",
  "mode": "ping",
  "pong": true,
  "node_id": "edge_9f8a7b6c5d4e3f2a1b0c9d8e",
  "scope": "redirect_only",
  "ts": 1796560000
}
```

### 6.5 Periodic Heartbeat & Telemetry (`POST /api/dl2/edge/heartbeat`, `edge-v1.1`)

To support live online/offline status indicators (`> 180s` silent → `offline`) and fleet telemetry without perturbing `/resolve` counters, `edge-v1.1` gateways SHOULD send an HMAC-signed `POST /api/dl2/edge/heartbeat` every 30–60 seconds (recommended: `45s`). Gateways encountering `HTTP 404` on legacy `edge-v1` origins SHOULD gracefully fall back to Section 6.4 (`drive == "__ping__"`).

**Request Body (JSON, all fields optional; unknown fields ignored)**:
```json
{
  "agent_version": "1.1.0",
  "active_sessions": 12,
  "active_302_sessions": 9,
  "active_proxy_sessions": 3,
  "proxy_mbps": 48.25,
  "redirect_estimated_mbps": 180.5,
  "l1_hit_rate": 0.875,
  "l2_hit_rate": 0.625,
  "failovers_total": 1,
  "uptime_sec": 3600
}
```

**Response (`200 OK`)**:
```json
{
  "ok": true,
  "protocol": "edge-v1.1",
  "node_id": "edge_9f8a7b6c5d4e3f2a1b0c9d8e",
  "server_ts": 1796560045,
  "node_enabled": true,
  "scope": "redirect_only",
  "key_rotation_grace_active": false,
  "heartbeat_interval_sec": 45
}
```

---

## 7. Multi-Account & CAS Failover Flow

When the edge gateway attempts to redirect or pull from `url` and encounters an upstream failure (`HTTP 403`, `410`, `429`, or `5xx`):
1. Check `failover_available` in the previous `/resolve` response.
2. If `true` (and `account_id > 0`), append `account_id` to `exclude_account_ids` and retry `POST /api/dl2/edge/resolve` with:
   ```json
   {
     "drive": "quark",
     "path": "/Movies/Dune.Part.Two.2024.2160p.mkv",
     "nocache": true,
     "exclude_account_ids": [3]
   }
   ```
3. On the origin:
   - Setting `nocache: true` evicts stale link cache entries for all accounts (including excluded ones) before selecting the next healthy account or CAS backup source.
   - `failover_available` in the new response reflects whether additional non-excluded enabled accounts or CAS sources still remain.
4. Repeat up to a bounded retry count (e.g. `2–3` attempts) before falling back to `proxy_fallback_url` or returning an error to the player.

---

## 8. Cache Invalidation Webhook

When media paths mutate, drive account credentials fail/change, or 302 playback policies are updated on the origin, `cloudautostrm` asynchronously dispatches an HMAC-signed `POST` webhook to every enabled edge node with a configured `invalidate_webhook_url`.

### 8.1 Webhook Payload
```json
{
  "event": "path_mutated",
  "drive": "115",
  "account_id": 2,
  "paths": ["/Movies/Dune (2024)"],
  "clear_all": false,
  "ts": 1796560000
}
```
| `event` Value | Trigger Condition | Typical Edge Action |
| :--- | :--- | :--- |
| `path_mutated` | File/directory moved, renamed, deleted, or cache-healed | Evict L1 link cache entries matching `paths` (prefix or exact) for `(drive, account_id)` |
| `account_changed` | Drive account disabled, cookie/token invalidated, or auth failure alert | Evict all cached entries for `(drive, account_id)` (or clear all when `clear_all=true`) |
| `policy_changed` | Global 302 / Quark / proxy policy reloaded or manual `/invalidate-all` | Flush edge L1 link cache (`clear_all=true`) |
| `ping` | *(v1.1)* Admin UI `POST /api/dl2/edge/nodes/{node_id}/test-webhook` probe | Verify HMAC/timestamp/nonce, return `{"ok": true, "pong": true, "evicted": 0}` **without** evicting cache |

### 8.2 Verification & Outbound SSRF Guarantees
- **Headers**: Same `X-Edge-Node`, `X-Edge-Ts`, `X-Edge-Nonce`, `X-Edge-Sig` headers defined in Section 5, where `URL_PATH` is `urlsplit(invalidate_webhook_url).path or "/"`.
- **Gateway Verification**: Edge gateways SHOULD verify `X-Edge-Node`, `abs(now - X-Edge-Ts) <= 60`, `(node_id, nonce)` uniqueness over `120s`, and `X-Edge-Sig` against their stored `node_secret`, returning `2xx` on acceptance.
- **Origin SSRF Protection**:
  - `invalidate_webhook_url` is validated both on save (`/register`, `POST /nodes`, `PATCH /nodes/{node_id}`) and on every HTTP hop before dispatch.
  - Dispatched with `allow_redirects=False` and at most 3 manually verified redirect hops; redirects to loopback, link-local/metadata IPs (`127.0.0.1`, `169.254.169.254`, `100.100.100.200`, `::ffff:127.0.0.1`), blocked ports, or (when `OUTBOUND_ALLOW_PRIVATE_NETWORKS=false`) RFC1918/CGNAT private networks are rejected.
  - Sensitive headers (`X-Edge-*`, `Cookie`, `Authorization`, `Referer`) are stripped on cross-origin redirects.
  - Enforces a strict `3.0s` monotonic deadline; webhook failures never block origin playback or library operations.

---

## 9. Error Codes

Errors use standard `cloudautostrm` JSON envelope:
```json
{
  "code": "EDGE_AUTH_INVALID",
  "message": "...",
  "hint": "...",
  "retryable": false
}
```

| Code | HTTP | Meaning |
| :--- | :---: | :--- |
| `EDGE_PAIR_CODE_INVALID` | `400` | Pairing code is missing, malformed, expired (`>600s`), or already consumed |
| `EDGE_INVALID_WEBHOOK_URL` | `400` | `invalidate_webhook_url` failed outbound URL / SSRF validation |
| `EDGE_INVALID_CIDRS` | `400` | `allowed_cidrs` contains an invalid IP or CIDR expression |
| `EDGE_INVALID_SCOPE` | `400` | `scope` is not one of `redirect_only` / `stream_headers` |
| `EDGE_INVALID_ORIGIN_URL` | `400` | `origin_url` does not use `http`/`https` or contains invalid host/control chars |
| `EDGE_NODE_NOT_FOUND` | `404` | Referenced `node_id` does not exist |
| `EDGE_AUTH_INVALID` | `401` | Missing/malformed `X-Edge-*` headers, timestamp outside `±60s`, replayed nonce, unknown `node_id`, or invalid HMAC signature |
| `EDGE_NODE_DISABLED` | `403` | Node exists but `enabled` is `false` |
| `EDGE_IP_FORBIDDEN` | `403` | Caller IP does not match `node.allowed_cidrs` |
| `EDGE_SECRET_UNAVAILABLE` | `500` | Stored `secret_encrypted` is empty or corrupted (fail-closed) |
| `EDGE_INVALID_ADMIN_URL` | `400` | `admin_url` does not use `http`/`https` or contains whitespace/control chars/userinfo |
| `EDGE_WEBHOOK_NOT_CONFIGURED` | `400` | Node has no `invalidate_webhook_url` configured when calling `/test-webhook` |
| `EDGE_INVALID_ALLOWED_DRIVES` | `400` | `allowed_drives` contains unsupported drive keys or exceeds length limit |
| `EDGE_DRIVE_FORBIDDEN` | `403` | Requested `drive` is not in the node's configured `allowed_drives` whitelist |
| `EDGE_RATE_LIMITED` | `429` | Node exceeded its configured `max_resolve_qps` token-bucket limit (retryable; excludes `__ping__` & `/heartbeat`) |
| `DL2_DISABLED` | `503` | Origin `/dl2/` engine is disabled |
| `DL2_CONFIG_UNAVAILABLE` | `503` | Origin playback configuration could not be decrypted/loaded |

---

## 10. Minimal Client Examples

### 10.1 Go Signing & Resolve Helper
```go
package edgev1

import (
	"bytes"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"
)

func SignRequest(method, urlPath, nodeID, nodeSecret string, rawBody []byte) (ts, nonce, sig string, err error) {
	buf := make([]byte, 16)
	if _, err = rand.Read(buf); err != nil {
		return "", "", "", err
	}
	nonce = hex.EncodeToString(buf) // 32 chars, satisfies ^[A-Za-z0-9._-]{16,64}$
	ts = strconv.FormatInt(time.Now().Unix(), 10)

	bodySum := sha256.Sum256(rawBody)
	canonical := fmt.Sprintf("%s\n%s\n%s\n%s\n%s",
		strings.ToUpper(method),
		urlPath,
		ts,
		nonce,
		hex.EncodeToString(bodySum[:]),
	)

	mac := hmac.New(sha256.New, []byte(nodeSecret))
	mac.Write([]byte(canonical))
	sig = hex.EncodeToString(mac.Sum(nil))
	return ts, nonce, sig, nil
}

func Resolve(client *http.Client, originURL, nodeID, nodeSecret string, payload map[string]any) (*http.Response, error) {
	rawBody, err := json.Marshal(payload)
	if err != nil {
		return nil, err
	}
	const apiPath = "/api/dl2/edge/resolve"
	ts, nonce, sig, err := SignRequest(http.MethodPost, apiPath, nodeID, nodeSecret, rawBody)
	if err != nil {
		return nil, err
	}

	req, err := http.NewRequest(http.MethodPost, strings.TrimRight(originURL, "/")+apiPath, bytes.NewReader(rawBody))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Edge-Node", nodeID)
	req.Header.Set("X-Edge-Ts", ts)
	req.Header.Set("X-Edge-Nonce", nonce)
	req.Header.Set("X-Edge-Sig", sig)
	return client.Do(req)
}
```

### 10.2 `curl` + `openssl` Verification Example
```bash
ORIGIN="https://origin.example.com:5116"
NODE_ID="edge_9f8a7b6c5d4e3f2a1b0c9d8e"
NODE_SECRET="your_64_hex_secret"
BODY='{"drive":"115","path":"/Movies/Sample.mkv","nocache":false,"want_stream_headers":false}'

TS=$(date +%s)
NONCE=$(openssl rand -hex 16)
BODY_HASH=$(printf '%s' "$BODY" | openssl dgst -sha256 -hex | awk '{print $NF}')
CANONICAL=$(printf 'POST\n/api/dl2/edge/resolve\n%s\n%s\n%s' "$TS" "$NONCE" "$BODY_HASH")
SIG=$(printf '%s' "$CANONICAL" | openssl dgst -sha256 -hmac "$NODE_SECRET" -hex | awk '{print $NF}')

curl -sS -X POST "${ORIGIN}/api/dl2/edge/resolve" \
  -H "Content-Type: application/json" \
  -H "X-Edge-Node: ${NODE_ID}" \
  -H "X-Edge-Ts: ${TS}" \
  -H "X-Edge-Nonce: ${NONCE}" \
  -H "X-Edge-Sig: ${SIG}" \
  -d "${BODY}"
```
