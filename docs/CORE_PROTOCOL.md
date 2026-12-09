# cloudautostrm Core Internal Protocol v1 (`CORE_PROTOCOL`)

- **Protocol Identifier**: `core-internal-v1`
- **Status**: Open, bidirectional internal HTTP/JSON contract between the open-source Control Plane (**Shell**, `:8000`) and the Playback / CAS Sidecar Engine (**Core**, `:8001` + `:8097`)
- **Introduced In**: `v2.61.0` (Batch A1 foundation; incrementally expanded in Batch A2 / A3)

---

## 1. Architecture & License Boundary

`cloudautostrm` separates its open-source Control Plane (**Shell**) from the high-performance Playback / Reverse Proxy / WebDAV / CAS Data Plane (**Core**) over a clean, stateless loopback HTTP/JSON boundary:

```text
+-------------------------------------------------------------------+
|  Nginx (:5115 / external :5116)                                   |
|  - External /api/*          -> Shell (:8000)                      |
|  - External /dl2/*, /dav/*  -> Core  (:8001)                      |
|  - External */internal/*    -> HTTP 404 (strictly blocked)        |
+-------------------------------------------------------------------+
        |                                       |
        v                                       v
+-----------------------+               +---------------------------+
|  Shell (:8000)        |  Loopback v1  |  Core (:8001 + :8097)     |
|  - Web UI / Auth / DB | <===========> |  - 302 Redirect / Proxy   |
|  - Scheduler / Tasks  |  X-Core-      |  - :8097 Emby/JF Proxy    |
|  - 10 Drive Adapters  |  Internal-    |  - WebDAV / Head Cache    |
|    (AGPL-3.0 Shell)   |  Token        |  - Native CAS Engine      |
+-----------------------+               +---------------------------+
```

### Key Architectural Invariants
1. **Zero Cross-Process Import Coupling**: Shell and Core communicate exclusively over `CORE_PROTOCOL` HTTP/JSON endpoints. Shared pure constants, exception types, HMAC URL anchor helpers, and strict config normalizers live in `app/core/playback_contract.py` with zero `app.services.*` / `app.models.*` / `app.extensions.*` dependencies.
2. **AGPL-3.0 Zero-Contagion Boundary**: Upstream-derived drive adapters (`app/extensions/adapters/*.py`) remain in the open-source Shell. When Core experiences a cold cache miss in a decoupled deployment, Core invokes Shell via `/api/internal/drive-provider/v1/*` (Batch A3) over HTTP rather than importing Shell adapter modules directly.
3. **Zero Regression in Single-Process & Dual-Process Modes**: Existing `APP_ROLE=all` (single process) and `APP_ROLE=control` + `APP_ROLE=playback` (`DUAL_PROCESS_PLAYBACK=1`) modes remain 100% compatible.

---

## 2. Transport & Security Boundary

### 2.1 Loopback-Only Enforcement
- Every internal endpoint MUST validate that the TCP peer (`request.client.host`) is a loopback address (`127.0.0.1`, `::1`, `localhost`; plus `testclient` in ASGI unit tests).
- Requests originating from any non-loopback address are rejected immediately with HTTP `403` and `code="AUTH_FORBIDDEN"`, regardless of whether a valid token header is present.
- All outbound loopback requests from Shell to Core MUST explicitly bypass system HTTP/HTTPS proxies (`proxies={"http": None, "https": None}`) and MUST NOT hold open database `Session` objects across network I/O.

### 2.2 Nginx External Lockdown
Nginx MUST return HTTP `404` (`{"code":"NOT_FOUND","message":"Not Found"}`) for all external requests matching any internal prefix:
- `location ^~ /api/dl2/internal/`
- `location ^~ /api/dl302/internal/`
- `location ^~ /api/notifications/internal/`
- `location ^~ /internal/`
- `location ^~ /api/internal/`

### 2.3 Shared Internal Token (`X-Core-Internal-Token`)
- **Environment Variable**: `CORE_INTERNAL_TOKEN`
- **HTTP Header**: `X-Core-Internal-Token: <token>`
- **Container Startup Generation**: When `CORE_INTERNAL_TOKEN` is unset at container boot, `docker-entrypoint.sh` generates a 32-byte cryptographically random hex string (`secrets.token_hex(32)`, 64 hex chars) and exports it before `exec /usr/bin/supervisord`, so both Shell (`:8000`) and Core (`:8001`) inherit the exact same ephemeral secret without writing it to disk.
- **Verification**:
  - When `CORE_INTERNAL_TOKEN` is non-empty, the receiver MUST compare `X-Core-Internal-Token` against `CORE_INTERNAL_TOKEN` using constant-time `hmac.compare_digest`. Missing or mismatched tokens return HTTP `403` (`code="AUTH_FORBIDDEN"`, message `"内部协同令牌无效"`).
  - When `CORE_INTERNAL_TOKEN` is empty (local development or legacy unit tests), loopback source verification still applies while header enforcement is relaxed for backward compatibility.
- **OpenAPI Exclusion**: All internal routes MUST set `include_in_schema=False` so they are never exposed in public OpenAPI specifications.

---

## 3. Core Discovery & Runtime Modes (`core_client`)

The Shell facade (`app/services/core_client.py`) determines the active Core mode dynamically:

| Mode | Condition | Behavior |
| :--- | :--- | :--- |
| `external` | `CORE_BASE_URL` is non-empty **OR** (`APP_ROLE=control` and `DUAL_PROCESS_PLAYBACK=1`) | Invokes Core over loopback HTTP (`CORE_BASE_URL`, falling back to `PLAYBACK_INTERNAL_URL` / `http://127.0.0.1:8001`) with `X-Core-Internal-Token` and `proxies={"http": None, "https": None}`. |
| `inprocess` | Not `external`, `CORE_FORCE_ABSENT` is not truthy (`1/true/yes/on`), and `app.services.dl2_redirect` is importable | Executes directly in the current Python process (zero HTTP overhead). |
| `absent` | Not `external`, and local Core engine is missing (or `CORE_FORCE_ABSENT=1`) | Graceful degradation mode (see Section 5). |

---

## 4. Bidirectional Endpoints Summary

### 4.1 Shell → Core (Active in Batch A1)

| Endpoint | Method | Purpose |
| :--- | :--- | :--- |
| `/api/dl2/internal/health` | `GET` | Probes Core liveness, `:8097` reverse-proxy listener health, probe shield, watcher status, and edge gateway telemetry. |
| `/api/dl2/internal/stats` | `GET` | Fetches Core runtime telemetry (`dl2_stats`, multi-account router overlay, `:8097` reverse-proxy metrics, Tier-2 head cache stats, edge gateway telemetry). |
| `/api/dl2/internal/sync` | `POST` | Pushes config/account/cache invalidation events (`reload_reverse_proxy`, `clear_dl2_cache`, `clear_head_cache`, `accel_only`, per-account evictions) to Core. |

#### `GET /api/dl2/internal/health` Response (`200 OK`)
```json
{
  "ok": true,
  "role": "playback",
  "dl2_enabled": true,
  "drive_count": 8,
  "reverse_proxy": { "enabled": true, "running": true, "listeners": [] },
  "probe_shield": {},
  "watcher": { "running": true, "initialized": true },
  "edge_gateway": {}
}
```

#### `POST /api/dl2/internal/sync` Request Body (JSON)
```json
{
  "reload_reverse_proxy": false,
  "clear_dl2_cache": false,
  "clear_head_cache": false,
  "accel_only": false,
  "account_id": null,
  "drive_type": null,
  "account_name": null,
  "old_account_name": null,
  "account_deleted": false,
  "invalidate_accounts": false,
  "accounts": null
}
```

### 4.2 Shell → Core (Active in Batch A2 / A3)

| Endpoint | Method | Batch | Purpose |
| :--- | :--- | :--- | :--- |
| `/internal/v1/prewarm` | `POST` | A2 | Execute sync or Core-local background direct-link prewarming (zero reverse `post_ingest_pipeline` coupling). |
| `/internal/v1/resolve` | `POST` | A2 | Resolve a direct cloud link and upstream headers for a drive path (short DB session, honors `drive_op_priority`). |
| `/internal/v1/webdav/top-dirs` | `GET` | A2 | List top-level media library directories for built-in WebDAV. |
| `/internal/v1/webdav/self-test` | `POST` | A2 | Run built-in WebDAV end-to-end self-test. |
| `/internal/v1/reverse-proxy/status` | `GET` | A2 | Query `:8097` Emby/Jellyfin reverse-proxy listener status. |
| `/internal/v1/reverse-proxy/reload` | `POST` | A2 | Hot-reload `:8097` reverse-proxy listeners in Core. |
| `/internal/v1/cas/stats` | `GET` | A3 | Query native CAS engine status, rapid-upload drives, and hash-cache telemetry. |
| `/internal/v1/cas/manifest/exists` | `POST` | A3 | Check whether a playable local `.cas` manifest exists for a relative media path. |
| `/internal/v1/cas/hashes/lookup` | `POST` | A3 | Look up cached `FileHashes` (MD5/SHA1/SHA256/pre-hashes) for zero-traffic rapid upload. |
| `/internal/v1/cas/tasks/submit` | `POST` | A3 | Submit a full or delta native CAS generation task. |
| `/internal/v1/cas/tasks` | `GET` | A3 | List recent native CAS tasks for a drive/account. |
| `/internal/v1/cas/tasks/{task_id}` | `GET` | A3 | Get a single native CAS task status snapshot. |
| `/internal/v1/cas/tasks/{task_id}/items` | `GET` | A3 | List per-file items of a native CAS task. |
| `/internal/v1/cas/tasks/{task_id}/{pause,resume,cancel}` | `POST` | A3 | Pause, resume, or cancel a running native CAS task. |
| `/internal/v1/cas/rapid-dry-run` | `POST` | A3 | Read-only rapid-upload feasibility probe for a single file. |
| `/internal/v1/cas/assets` | `GET` | A3 | Inspect multi-source CAS asset coverage and orphan manifests. |
| `/internal/v1/cas/assets/cleanup` | `POST` | A3 | Preview or remove orphaned `.cas` manifests. |
| `/internal/v1/cas/migrate-legacy` | `POST` | A3 | Scan or convert unmanaged legacy CASX `.cas` sidecars. |

### 4.3 Core → Shell Drive-Provider Contract (Active in Batch A3)

Mounted on Shell (`APP_ROLE != "playback"`) under `/api/internal/drive-provider/v1/*` (all `include_in_schema=False`, loopback + `X-Core-Internal-Token` required, blocked externally by Nginx `location ^~ /api/internal/ { return 404; }`). Runs in a dedicated high-priority bounded thread pool with strict short DB sessions (DB released before adapter network I/O) and never returns raw cookies, refresh tokens, or proxy credentials.

| Endpoint | Method | Purpose |
| :--- | :--- | :--- |
| `/api/internal/drive-provider/v1/download-by-fid` | `POST` | Resolve direct download URL / stream headers by `fid` (`mode="info"` or `"url"`). |
| `/api/internal/drive-provider/v1/resolve-by-path` | `POST` | Resolve direct download URL, `fid`, headers, and size by cloud path. |
| `/api/internal/drive-provider/v1/ensure-dir` | `POST` | Locate (and optionally create) a cloud directory and return its `fid`; fails explicitly if a non-root directory cannot be located. |
| `/api/internal/drive-provider/v1/list-dir` | `POST` | List normalized directory entries (`fid`, `name`, `size`, `is_dir`, `mtime`, `pick_code`, `md5`, `sha1`). |

---

## 5. Graceful Degradation When Core Is Absent (`state="absent"`)

When running the standalone open-source Shell without an attached Core sidecar (`get_core_mode() == "absent"`):

1. **Control Plane Boot**: Shell starts normally; task scheduling, cloud transfer, monitor organize, TMDB/AI identification, STRM generation, notifications, and admin UI remain fully operational.
2. **Health Probe**: `probe_core_health()` returns:
   ```json
   {
     "mode": "absent",
     "available": false,
     "ok": false,
     "reachable": false,
     "state": "absent",
     "error": "CORE_ENGINE_UNAVAILABLE"
   }
   ```
3. **Stats Snapshot**: `fetch_core_stats()` returns `{"source": "absent", "available": false}`.
4. **Non-Critical Sync / Prewarm**: `notify_core_sync(...)` does **not** raise; it returns `{"ok": false, "mode": "absent", "skipped": true, "reason": "CORE_ENGINE_UNAVAILABLE"}` (or `False` when `return_detail=False`).
5. **Active Playback / CAS / WebDAV Operations**: Endpoints that require Core call `require_core_available(feature)` (or `raise_core_unavailable(feature)`), returning:
   - **HTTP Status**: `503 Service Unavailable`
   - **Error Code**: `CORE_ENGINE_UNAVAILABLE` (registered in `app/core/error_catalog.py`, `retryable=true`)
   - **Message**: `"<feature>不可用：未检测到 cloudautostrm-core 核心边车服务"`
