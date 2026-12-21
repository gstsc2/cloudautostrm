"""v2.31.1: 自定义插件（custom_py）持久化目录管理、AST 安全校验、热加载与模板生成。

安全护栏：
1. 仅超级管理员可上传/删除（需 PLUGIN_WRITE 且具备 admin 角色）；
2. 环境变量 ALLOW_CUSTOM_PLUGIN_UPLOAD=0 可一键全局禁用上传；
3. AST 静态校验：限制 <= 256 KB、合法模块名、UTF-8 编码、无语法错误、必含合规插件类与至少一个生命周期钩子；
4. 禁止与内置插件 module_name 或 plugin_key 同名冲突，禁止删除内置插件；
5. 存放在持久卷 `<APP_DATA_DIR>/custom_plugins/{cas|sync}/`，升级镜像不丢失；新上传默认 enabled=False。
"""

from __future__ import annotations

import ast
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib.util
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
from types import ModuleType
from typing import Any, Callable, Literal

from app.core.deps import CurrentUser
from app.core.errors import bad_request, forbidden

logger = logging.getLogger(__name__)

PluginKind = Literal["cas", "sync", "organize", "schedule"]

CUSTOM_SOURCE_TYPE = "custom_py"
MAX_CUSTOM_PLUGIN_BYTES = 256 * 1024  # 256 KB
_MODULE_STEM_RE = re.compile(r"^[a-z][a-z0-9_]{1,47}$")
_LIFECYCLE_HOOKS = frozenset({"task_before", "run", "task_after"})

# 静态 AST 安全扫描白名单与禁令（CUSTOM_PLUGIN_STRICT_AST=1 默认启用）
# 说明：静态 AST 扫描属于「防误操作与常见危险调用基础护栏」，不能替代操作系统级强隔离沙箱；
#       自定义插件的安装与启用仍必须由超级管理员人工审阅源码后执行。
_ALLOWED_IMPORTS = frozenset({
    "__future__",
    "logging",
    "json",
    "re",
    "datetime",
    "time",
    "math",
    "hashlib",
    "hmac",
    "requests",
    "typing",
    "dataclasses",
    "collections",
    "itertools",
    "functools",
    "base64",
    "decimal",
    "enum",
    "uuid",
    "html",
    "string",
    "copy",
    "statistics",
})
# 精细子模块白名单：仅允许 urllib.parse，明确禁止 urllib.request / urllib.error 等非受控网络子模块
_ALLOWED_SUBMODULE_IMPORTS = frozenset({
    "urllib.parse",
})
_FORBIDDEN_IMPORTS = frozenset({
    "app",
    "builtins",
    "os",
    "sys",
    "asyncio",
    "posix",
    "nt",
    "shutil",
    "pathlib",
    "subprocess",
    "pty",
    "ctypes",
    "multiprocessing",
    "signal",
    "resource",
    "importlib",
    "runpy",
    "code",
    "codeop",
    "pickle",
    "marshal",
    "socket",
    "socketserver",
    "fcntl",
    "mmap",
    "webbrowser",
})
_FORBIDDEN_NAMES = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
    "__builtins__",
    "__loader__",
    "__spec__",
    "breakpoint",
    "input",
    "getattr",
    "setattr",
    "delattr",
    "vars",
    "globals",
    "locals",
    "open",
    "type",
})
_FORBIDDEN_BUILTINS = _FORBIDDEN_NAMES
_FORBIDDEN_ATTR_CALLS: dict[str, frozenset[str]] = {
    "os": frozenset({
        "system", "popen", "fork", "forkpty", "kill", "killpg",
        "remove", "unlink", "rmdir", "removedirs", "_exit",
        "execl", "execle", "execlp", "execlpe", "execv", "execve", "execvp", "execvpe",
        "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe",
    }),
    "shutil": frozenset({"rmtree"}),
    "sys": frozenset({"exit"}),
}
_FORBIDDEN_DUNDER_ATTRS = frozenset({
    "__subclasses__",
    "__globals__",
    "__builtins__",
    "__code__",
    "__loader__",
})
# B-12: 封禁非 dunder 栈帧/生成器/协程/追踪/代码对象逃逸属性与高危日志写盘处理器
_FORBIDDEN_FRAME_ATTR_PREFIXES: tuple[str, ...] = ("gi_", "cr_", "ag_", "f_", "tb_", "co_")
_FORBIDDEN_SUBMODULE_IMPORTS: frozenset[str] = frozenset({"logging.handlers", "logging.config"})
_FORBIDDEN_LOGGING_SYMBOLS: frozenset[str] = frozenset({
    "FileHandler",
    "RotatingFileHandler",
    "TimedRotatingFileHandler",
    "WatchedFileHandler",
    "SysLogHandler",
    "HTTPHandler",
    "SocketHandler",
    "DatagramHandler",
    "SMTPHandler",
    "NTEventLogHandler",
    "basicConfig",
    "fileConfig",
    "dictConfig",
    "listen",
})
_FORBIDDEN_IMPORT_SYMBOLS: frozenset[str] = frozenset({"Formatter"}) | _FORBIDDEN_LOGGING_SYMBOLS | _FORBIDDEN_NAMES

# 运行时防护：有界线程池 + 滑动窗口频控 + 连续失败自动熔断 + 上传频控
_CUSTOM_EXEC_POOL: ThreadPoolExecutor | None = None
_GUARD_LOCK = threading.RLock()


def _get_custom_exec_pool() -> ThreadPoolExecutor:
    global _CUSTOM_EXEC_POOL
    with _GUARD_LOCK:
        if _CUSTOM_EXEC_POOL is None or getattr(_CUSTOM_EXEC_POOL, "_shutdown", False):
            _CUSTOM_EXEC_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="custom-plugin")
        return _CUSTOM_EXEC_POOL


def shutdown_custom_plugin_executor(*, wait: bool = False) -> None:
    """服务退出时优雅关闭自定义插件执行线程池（幂等，关后提交自动懒重建）。"""
    global _CUSTOM_EXEC_POOL
    with _GUARD_LOCK:
        pool = _CUSTOM_EXEC_POOL
        _CUSTOM_EXEC_POOL = None
    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=True)
_CALL_TIMESTAMPS: dict[str, deque[float]] = {}
_CONSECUTIVE_ERRORS: dict[str, int] = {}
_CIRCUIT_OPEN_REASON: dict[str, str] = {}
_UPLOAD_TIMESTAMPS: dict[int, deque[float]] = {}
_DRY_RUN_TIMESTAMPS: dict[int, deque[float]] = {}
_EXEC_HISTORY: dict[str, deque[dict[str, Any]]] = {}
_MAX_EXEC_HISTORY_PER_PLUGIN = 20


def _append_exec_history(
    plugin_key: str,
    *,
    hook: str,
    ok: bool,
    duration_ms: float,
    message: str,
    circuit_tripped: bool = False,
) -> None:
    key = str(plugin_key or "custom").strip() or "custom"
    entry = {
        "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "hook": str(hook or ""),
        "ok": bool(ok),
        "duration_ms": round(max(0.0, float(duration_ms)), 2),
        "message": str(message or "")[:500],
        "circuit_tripped": bool(circuit_tripped),
    }
    with _GUARD_LOCK:
        hist = _EXEC_HISTORY.setdefault(key, deque(maxlen=_MAX_EXEC_HISTORY_PER_PLUGIN))
        hist.appendleft(entry)


def get_custom_plugin_runtime_logs(plugin_key: str) -> dict[str, Any]:
    """v2.35.0: 返回自定义插件最近 20 次运行/干跑日志及当前熔断状态。"""
    key = str(plugin_key or "").strip()
    with _GUARD_LOCK:
        logs = list(_EXEC_HISTORY.get(key) or ())
        consecutive_errors = int(_CONSECUTIVE_ERRORS.get(key, 0))
        circuit_reason = _CIRCUIT_OPEN_REASON.get(key)
    return {
        "plugin_key": key,
        "consecutive_errors": consecutive_errors,
        "max_consecutive_errors": get_custom_plugin_max_consecutive_errors(),
        "circuit_open": bool(circuit_reason),
        "circuit_reason": circuit_reason,
        "logs": logs,
    }


def is_custom_plugin_strict_ast_enabled() -> bool:
    raw = str(os.environ.get("CUSTOM_PLUGIN_STRICT_AST", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def get_custom_plugin_timeout_sec() -> float:
    try:
        val = float(os.environ.get("CUSTOM_PLUGIN_TIMEOUT_SEC", "30") or "30")
    except ValueError:
        val = 30.0
    return max(2.0, min(120.0, val))


def get_custom_plugin_max_calls_per_min() -> int:
    try:
        val = int(os.environ.get("CUSTOM_PLUGIN_MAX_CALLS_PER_MIN", "30") or "30")
    except ValueError:
        val = 30
    return max(1, min(600, val))


def get_custom_plugin_max_consecutive_errors() -> int:
    try:
        val = int(os.environ.get("CUSTOM_PLUGIN_MAX_CONSECUTIVE_ERRORS", "5") or "5")
    except ValueError:
        val = 5
    return max(2, min(50, val))


def check_upload_rate_limit(user_id: int, *, limit_per_min: int = 10) -> None:
    now = time.monotonic()
    with _GUARD_LOCK:
        bucket = _UPLOAD_TIMESTAMPS.setdefault(int(user_id or 0), deque())
        while bucket and now - bucket[0] > 60.0:
            bucket.popleft()
        if len(bucket) >= limit_per_min:
            raise bad_request(
                "PLUGIN_UPLOAD_RATE_LIMITED",
                f"上传过于频繁（每分钟最多 {limit_per_min} 次），请稍后再试",
            )
        bucket.append(now)


def check_dry_run_rate_limit(user_id: int, *, limit_per_min: int = 20) -> None:
    """v2.35.1: 自定义插件在线干跑频控，防止高频调用打满有界线程池。"""
    now = time.monotonic()
    with _GUARD_LOCK:
        bucket = _DRY_RUN_TIMESTAMPS.setdefault(int(user_id or 0), deque())
        while bucket and now - bucket[0] > 60.0:
            bucket.popleft()
        if len(bucket) >= limit_per_min:
            raise bad_request(
                "PLUGIN_UPLOAD_RATE_LIMITED",
                f"插件干跑测试过于频繁（每分钟最多 {limit_per_min} 次），请稍后再试",
            )
        bucket.append(now)


def reset_custom_plugin_guard(plugin_key: str) -> None:
    """管理员重新启用或重新上传插件时重置其熔断与频控状态。"""
    key = str(plugin_key or "").strip()
    if not key:
        return
    with _GUARD_LOCK:
        _CONSECUTIVE_ERRORS.pop(key, None)
        _CIRCUIT_OPEN_REASON.pop(key, None)
        _CALL_TIMESTAMPS.pop(key, None)


def _trip_circuit_breaker_in_db(plugin_key: str, reason: str) -> None:
    """将连续失败/超时的自定义插件在数据库中自动置为禁用 + circuit_open，避免重启后继续拖垮容器。"""
    try:
        from sqlalchemy import select
        from app.db.session import SessionLocal
        from app.models.plugin_definition import PluginDefinition
        from app.models.sync_plugin_definition import SyncPluginDefinition

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with SessionLocal() as db:
            changed = False
            for model in (PluginDefinition, SyncPluginDefinition):
                row = db.execute(
                    select(model).where(
                        model.plugin_key == plugin_key,
                        model.source_type == CUSTOM_SOURCE_TYPE,
                    )
                ).scalars().first()
                if row is not None and row.config is not None:
                    row.config.enabled = False
                    row.config.runtime_status = "circuit_open"
                    row.config.last_error = reason[:500]
                    row.config.last_checked_at = now
                    changed = True
            if changed:
                db.commit()
    except Exception as exc:
        logger.warning("persist circuit breaker for custom plugin %s failed: %s", plugin_key, exc)


def run_custom_plugin_safely(
    plugin_key: str,
    hook_name: str,
    fn: Callable[[], Any],
    *,
    timeout_sec: float | None = None,
    emit_line: Callable[[str], None] | None = None,
) -> tuple[bool, Any]:
    """在安全护栏内执行自定义插件钩子：频控 + 超时隔离 + 异常隔离 + 自动熔断。

    返回 (succeeded, result_or_none)。绝不向上抛出未捕获异常。
    """
    key = str(plugin_key or "custom").strip() or "custom"
    eff_timeout = float(timeout_sec) if timeout_sec is not None else get_custom_plugin_timeout_sec()
    max_calls = get_custom_plugin_max_calls_per_min()
    max_errors = get_custom_plugin_max_consecutive_errors()
    now = time.monotonic()

    blocked_reason: str | None = None
    blocked_hist_msg: str | None = None
    with _GUARD_LOCK:
        open_reason = _CIRCUIT_OPEN_REASON.get(key)
        if open_reason:
            blocked_reason = f"[{key}] skipped ({hook_name}): {open_reason}"
            blocked_hist_msg = f"已熔断跳过：{open_reason}"
        else:
            bucket = _CALL_TIMESTAMPS.setdefault(key, deque())
            while bucket and now - bucket[0] > 60.0:
                bucket.popleft()
            if len(bucket) >= max_calls:
                blocked_reason = f"[{key}] rate-limited ({hook_name}): 超过 {max_calls} 次/分钟防护上限，本次已跳过"
                blocked_hist_msg = f"触发频控上限（{max_calls}/min）"
            else:
                bucket.append(now)

    if blocked_reason is not None:
        logger.warning("%s", blocked_reason)
        if emit_line is not None:
            emit_line(blocked_reason)
        _append_exec_history(key, hook=hook_name, ok=False, duration_ms=0.0, message=blocked_hist_msg or blocked_reason)
        return False, None

    t0 = time.monotonic()
    future = _get_custom_exec_pool().submit(fn)
    try:
        result = future.result(timeout=eff_timeout)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        with _GUARD_LOCK:
            _CONSECUTIVE_ERRORS.pop(key, None)
        _append_exec_history(key, hook=hook_name, ok=True, duration_ms=elapsed_ms, message="执行成功")
        return True, result
    except FuturesTimeoutError:
        future.cancel()
        err_msg = f"执行 {hook_name} 超过 {eff_timeout:.0f}s 超时上限，已中止等待"
    except Exception as exc:
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=240))
        err_msg = f"执行 {hook_name} 异常：{type(exc).__name__}: {safe_err}"

    elapsed_ms = (time.monotonic() - t0) * 1000.0
    tripped = False
    with _GUARD_LOCK:
        count = _CONSECUTIVE_ERRORS.get(key, 0) + 1
        _CONSECUTIVE_ERRORS[key] = count
        if count >= max_errors:
            tripped = True
            _CIRCUIT_OPEN_REASON[key] = f"连续异常/超时 {count} 次，已自动熔断禁用（最后错误：{err_msg}）"

    _append_exec_history(key, hook=hook_name, ok=False, duration_ms=elapsed_ms, message=err_msg, circuit_tripped=tripped)

    full_msg = f"[{key}] {err_msg}（连续失败 {count}/{max_errors}）"
    logger.warning("%s", full_msg)
    if emit_line is not None:
        emit_line(full_msg)
    if tripped:
        cb_reason = _CIRCUIT_OPEN_REASON.get(key, err_msg)
        logger.error("[%s] %s", key, cb_reason)
        if emit_line is not None:
            emit_line(f"[{key}] ⚡ {cb_reason}")
        _trip_circuit_breaker_in_db(key, cb_reason)
    return False, None


def get_custom_plugin_security_policy() -> dict[str, Any]:
    return {
        "upload_enabled": is_custom_plugin_upload_enabled(),
        "strict_ast": is_custom_plugin_strict_ast_enabled(),
        "max_bytes": MAX_CUSTOM_PLUGIN_BYTES,
        "timeout_sec": int(get_custom_plugin_timeout_sec()),
        "max_calls_per_min": get_custom_plugin_max_calls_per_min(),
        "max_consecutive_errors": get_custom_plugin_max_consecutive_errors(),
        "default_disabled": True,
        "admin_only": True,
    }


@dataclass(frozen=True, slots=True)
class CustomPluginMeta:
    module_name: str
    class_name: str
    plugin_key: str
    version: str | None
    hooks: tuple[str, ...]


def is_custom_plugin_upload_enabled() -> bool:
    raw = str(os.environ.get("ALLOW_CUSTOM_PLUGIN_UPLOAD", "1") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def ensure_custom_plugin_upload_allowed(current: CurrentUser) -> None:
    if not is_custom_plugin_upload_enabled():
        raise forbidden(
            "PLUGIN_CUSTOM_UPLOAD_DISABLED",
            "管理员已通过 ALLOW_CUSTOM_PLUGIN_UPLOAD=0 禁用自定义插件上传",
        )
    role_names = {str(r or "").strip().lower() for r in (current.roles or [])}
    is_admin = bool(role_names & {"admin", "superadmin", "super_admin", "administrator"})
    if not is_admin:
        raise forbidden(
            "PLUGIN_UPLOAD_ADMIN_ONLY",
            "仅超级管理员可执行自定义插件上传或删除操作",
        )


def _resolve_app_data_dir() -> Path:
    backend_dir = Path(__file__).resolve().parents[2]
    raw_dir = str(os.environ.get("APP_DATA_DIR") or "").strip()
    if raw_dir:
        return Path(raw_dir) if os.path.isabs(raw_dir) else (backend_dir / raw_dir).resolve()
    return backend_dir / "data"


def get_custom_plugins_dir(kind: PluginKind, *, create: bool = False) -> Path:
    subdir = "sync" if kind == "sync" else "cas"
    target = _resolve_app_data_dir() / "custom_plugins" / subdir
    if create:
        target.mkdir(parents=True, exist_ok=True)  # media-fs-perm: allowed-private-data
    return target


def candidate_plugin_class_names(module_name: str) -> list[str]:
    """兼容上游首字母大写（my_plugin -> My_plugin）与标准驼峰（my_plugin -> MyPlugin）。"""
    cap = module_name.capitalize()
    camel = "".join(part.capitalize() for part in module_name.split("_") if part)
    names = [cap]
    if camel and camel not in names:
        names.append(camel)
    return names


def resolve_plugin_class(module: ModuleType, module_name: str) -> type | None:
    for cls_name in candidate_plugin_class_names(module_name):
        cls = getattr(module, cls_name, None)
        if isinstance(cls, type):
            return cls
    return None


def custom_module_sys_name(kind: PluginKind, module_name: str) -> str:
    return f"cloudautostrm_custom_{kind}.{module_name}"


def load_custom_plugin_module(kind: PluginKind, module_name: str, file_path: Path, *, force_reload: bool = False) -> ModuleType:
    sys_name = custom_module_sys_name(kind, module_name)
    if not force_reload and sys_name in sys.modules:
        existing = sys.modules[sys_name]
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == file_path.resolve():
            return existing
    spec = importlib.util.spec_from_file_location(sys_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"无法为自定义插件构建模块加载器：{file_path.name}")
    module = importlib.util.module_from_spec(spec)
    from app.core.net_safety import mask_secrets, safe_http_request

    # B-12: 向自定义插件模块注入安全出网与日志脱敏原语
    setattr(module, "safe_http_request", safe_http_request)
    setattr(module, "mask_secrets", mask_secrets)
    sys.modules[sys_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(sys_name, None)
        raise
    return module


def unload_custom_plugin_module(kind: PluginKind, module_name: str) -> None:
    sys.modules.pop(custom_module_sys_name(kind, module_name), None)


def _extract_class_str_attr(class_node: ast.ClassDef, attr_name: str) -> str | None:
    for stmt in class_node.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == attr_name:
                    if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                        val = stmt.value.value.strip()
                        return val or None
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id == attr_name:
                if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                    val = stmt.value.value.strip()
                    return val or None
    return None


def _is_infinite_while_test(test: ast.expr) -> bool:
    if isinstance(test, ast.Constant):
        return bool(test.value)
    return False


def _scan_ast_security(tree: ast.AST) -> list[str]:
    """静态 AST 安全扫描（导入白名单 + 禁止双下划线属性与反射内建）。

    注意：AST 静态检查是防误操作与高危调用拦截的基础护栏，并非 OS 级强沙箱；
    超管安装/启用自定义插件前仍须人工审阅源码并承担信任边界。
    """
    violations: list[str] = []
    alias_to_mod: dict[str, str] = {}

    # 1) 模块顶层禁止任何 while 循环（含 while True / while 1，防导入卡死）
    if isinstance(tree, ast.Module):
        for stmt in tree.body:
            if isinstance(stmt, ast.While):
                violations.append(f"第 {stmt.lineno} 行：禁止在模块顶层编写 while 循环（防止加载阶段死循环/卡死）")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                full_name = str(alias.name or "").strip()
                root = full_name.split(".", 1)[0]
                as_name = alias.asname or root
                alias_to_mod[as_name] = root
                if root in _FORBIDDEN_IMPORTS or full_name in _FORBIDDEN_SUBMODULE_IMPORTS:
                    violations.append(f"第 {node.lineno} 行：禁止导入高危或内部模块 `{full_name}`")
                elif root not in _ALLOWED_IMPORTS and full_name not in _ALLOWED_SUBMODULE_IMPORTS:
                    violations.append(
                        f"第 {node.lineno} 行：模块 `{full_name}` 不在安全允许导入白名单内"
                    )
        elif isinstance(node, ast.ImportFrom):
            if int(getattr(node, "level", 0) or 0) > 0:
                violations.append(f"第 {node.lineno} 行：禁止使用相对导入")
                continue
            full_mod = str(node.module or "").strip()
            root = full_mod.split(".", 1)[0]
            if root in _FORBIDDEN_IMPORTS or full_mod in _FORBIDDEN_SUBMODULE_IMPORTS:
                violations.append(f"第 {node.lineno} 行：禁止从高危或内部模块 `{full_mod}` 导入")
            elif root not in _ALLOWED_IMPORTS and full_mod not in _ALLOWED_SUBMODULE_IMPORTS:
                # 允许 `from urllib import parse`，禁止 `from urllib import request`
                if not (full_mod == "urllib" and all(a.name == "parse" for a in node.names)):
                    violations.append(
                        f"第 {node.lineno} 行：模块 `{full_mod}` 不在安全允许导入白名单内"
                    )
            for alias in node.names:
                orig_name = str(alias.name or "").strip()
                if orig_name == "*":
                    violations.append(f"第 {node.lineno} 行：禁止使用 `from {full_mod} import *`")
                if orig_name in _FORBIDDEN_IMPORT_SYMBOLS:
                    violations.append(f"第 {node.lineno} 行：禁止从 `{full_mod}` 导入高危符号 `{orig_name}`")
                if root == "logging" and orig_name in ("handlers", "config"):
                    violations.append(f"第 {node.lineno} 行：禁止从 `logging` 导入高危子模块 `{orig_name}`")
                if root in _FORBIDDEN_ATTR_CALLS and orig_name in _FORBIDDEN_ATTR_CALLS[root]:
                    violations.append(f"第 {node.lineno} 行：禁止导入高危函数 `{root}.{orig_name}`")
        elif isinstance(node, ast.Attribute):
            if (node.attr.startswith("__") and node.attr.endswith("__")) or node.attr in _FORBIDDEN_DUNDER_ATTRS:
                violations.append(f"第 {node.lineno} 行：禁止访问双下划线内部属性 `{node.attr}`")
            elif any(node.attr.startswith(pfx) for pfx in _FORBIDDEN_FRAME_ATTR_PREFIXES):
                violations.append(f"第 {node.lineno} 行：禁止访问栈帧/生成器/协程/代码对象属性 `{node.attr}`")
            elif node.attr in {"os", "sys", "shutil", "subprocess", "modules", "builtins", "importlib", "popen", "system"}:
                violations.append(f"第 {node.lineno} 行：禁止通过模块间接属性访问高危模块/成员 `{node.attr}`")
            elif node.attr in {"format", "format_map"}:
                violations.append(f"第 {node.lineno} 行：禁止调用 `{node.attr}()` 格式化属性遍历，请改用 f-string")
            elif node.attr == "Formatter" or node.attr in _FORBIDDEN_LOGGING_SYMBOLS:
                violations.append(f"第 {node.lineno} 行：禁止访问高危格式化器或日志处理器 `{node.attr}`")
            elif isinstance(node.value, ast.Name) and alias_to_mod.get(node.value.id, node.value.id) == "logging" and node.attr in {"handlers", "config"}:
                violations.append(f"第 {node.lineno} 行：禁止访问 `logging.{node.attr}`")
        elif isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_NAMES or node.id == "Formatter" or node.id in _FORBIDDEN_LOGGING_SYMBOLS:
                violations.append(f"第 {node.lineno} 行：禁止引用危险内建或反射标识符 `{node.id}`")
        elif isinstance(node, ast.While):
            if _is_infinite_while_test(node.test):
                has_exit = any(isinstance(sub, (ast.Break, ast.Return, ast.Raise)) for sub in ast.walk(node))
                if not has_exit:
                    violations.append(f"第 {node.lineno} 行：检测到无退出条件的死循环 while，请补充退出条件或改用有界循环")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                base_mod = alias_to_mod.get(node.func.value.id, node.func.value.id)
                if base_mod in _FORBIDDEN_ATTR_CALLS and node.func.attr in _FORBIDDEN_ATTR_CALLS[base_mod]:
                    violations.append(f"第 {node.lineno} 行：禁止调用高危系统接口 `{base_mod}.{node.func.attr}()`")

    return violations


scan_ast_security = _scan_ast_security


def validate_custom_plugin_source(
    filename: str,
    raw_bytes: bytes,
    *,
    builtin_modules: set[str],
    builtin_keys: set[str],
) -> CustomPluginMeta:
    """上传前严格校验文件名、体积、UTF-8 编码、Python 语法、类与钩子规范及内置防冲突。"""
    clean_name = Path(str(filename or "").strip()).name
    if not clean_name.endswith(".py") or "/" in str(filename or "") or "\\" in str(filename or ""):
        raise bad_request(
            "PLUGIN_INVALID_FILENAME",
            "仅支持上传 .py 单文件插件，且文件名不得包含路径分隔符",
        )
    stem = clean_name[:-3]
    if not _MODULE_STEM_RE.match(stem):
        raise bad_request(
            "PLUGIN_INVALID_FILENAME",
            "插件文件名需为 2~48 位小写字母、数字或下划线且以小写字母开头（如 my_webhook.py）",
        )
    if not raw_bytes:
        raise bad_request("PLUGIN_INVALID_STRUCTURE", "上传的插件文件内容为空")
    if len(raw_bytes) > MAX_CUSTOM_PLUGIN_BYTES:
        raise bad_request(
            "PLUGIN_FILE_TOO_LARGE",
            f"插件文件过大（最大允许 {MAX_CUSTOM_PLUGIN_BYTES // 1024} KB）",
        )
    try:
        source_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise bad_request("PLUGIN_INVALID_ENCODING", "插件文件必须为 UTF-8 编码的文本文件") from exc

    try:
        tree = ast.parse(source_text, filename=clean_name)
    except SyntaxError as exc:
        line_no = getattr(exc, "lineno", None)
        loc = f"第 {line_no} 行" if line_no else ""
        raise bad_request("PLUGIN_SYNTAX_ERROR", f"Python 语法错误（{loc}）：{exc.msg}") from exc

    if is_custom_plugin_strict_ast_enabled():
        violations = _scan_ast_security(tree)
        if violations:
            preview = "；".join(violations[:3])
            raise bad_request(
                "PLUGIN_UNSAFE_CODE",
                f"安全扫描拦截了高危代码（防止容器瘫痪或命令注入）：{preview}",
            )

    expected_names = candidate_plugin_class_names(stem)
    top_classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    matched_class: ast.ClassDef | None = None
    for cname in expected_names:
        if cname in top_classes:
            matched_class = top_classes[cname]
            break

    if matched_class is None:
        hint = " 或 ".join(expected_names)
        raise bad_request(
            "PLUGIN_INVALID_STRUCTURE",
            f"插件文件 {clean_name} 中未找到约定主类（请定义顶层类 `class {hint}:`）",
        )

    methods = {
        stmt.name
        for stmt in matched_class.body
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    hooks = tuple(sorted(_LIFECYCLE_HOOKS & methods))
    if not hooks:
        raise bad_request(
            "PLUGIN_INVALID_STRUCTURE",
            f"插件类 {matched_class.name} 至少需要实现一个生命周期钩子方法（task_before / run / task_after）",
        )

    plugin_key = _extract_class_str_attr(matched_class, "plugin_name") or stem
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$", plugin_key):
        raise bad_request(
            "PLUGIN_INVALID_STRUCTURE",
            "plugin_name 需为 1~64 位字母、数字、下划线、点或连字符",
        )
    version = _extract_class_str_attr(matched_class, "plugin_version")

    if (stem.strip().lower() in {name.strip().lower() for name in builtin_modules}
            or plugin_key.strip().lower() in {name.strip().lower() for name in builtin_keys}):
        raise bad_request(
            "PLUGIN_BUILTIN_CONFLICT",
            f"插件名 {plugin_key}（模块 {stem}）与系统内置插件冲突，请更换文件名或 plugin_name",
        )

    return CustomPluginMeta(
        module_name=stem,
        class_name=matched_class.name,
        plugin_key=plugin_key,
        version=version,
        hooks=hooks,
    )


def save_and_verify_custom_plugin(
    kind: PluginKind,
    filename: str,
    raw_bytes: bytes,
    *,
    builtin_modules: set[str],
    builtin_keys: set[str],
    overwrite: bool = False,
) -> tuple[CustomPluginMeta, Path]:
    meta = validate_custom_plugin_source(
        filename,
        raw_bytes,
        builtin_modules=builtin_modules,
        builtin_keys=builtin_keys,
    )
    target_dir = get_custom_plugins_dir(kind, create=True)
    target_path = target_dir / f"{meta.module_name}.py"
    existed = target_path.exists()
    if existed and not overwrite:
        raise bad_request(
            "PLUGIN_ALREADY_EXISTS",
            f"自定义插件 {meta.module_name}.py 已存在；如需覆盖更新请勾选「覆盖同名自定义插件」",
        )

    backup_bytes = target_path.read_bytes() if existed else None
    tmp_path = target_dir / f".{meta.module_name}.py.tmp"
    normalized = raw_bytes.replace(b"\r\n", b"\n")
    try:
        tmp_path.write_bytes(normalized)  # media-fs-perm: allowed-private-data
        tmp_path.replace(target_path)
        load_future = _get_custom_exec_pool().submit(
            load_custom_plugin_module, kind, meta.module_name, target_path, force_reload=True
        )
        try:
            mod = load_future.result(timeout=10.0)
        except FuturesTimeoutError as exc:
            load_future.cancel()
            raise TimeoutError("插件模块导入超过 10 秒超时上限") from exc
        cls = resolve_plugin_class(mod, meta.module_name)
        if cls is None:
            raise ImportError(f"模块已导入但未找到类 {meta.class_name}")
        if kind == "sync" and str(getattr(cls, "plugin_name", None) or meta.module_name).strip() != meta.plugin_key:
            raise ImportError("同步插件加载后的名称与预览不一致")
        reset_custom_plugin_guard(meta.plugin_key)
    except Exception as exc:
        logger.warning("custom plugin %s/%s load verification failed: %s", kind, meta.module_name, exc)
        unload_custom_plugin_module(kind, meta.module_name)
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except Exception as cleanup_exc:
            logger.debug("cleanup temp plugin failed: %s", cleanup_exc)
        try:
            if backup_bytes is not None:
                target_path.write_bytes(backup_bytes)  # media-fs-perm: allowed-private-data
            elif target_path.exists():
                target_path.unlink()
        except Exception as rollback_exc:
            logger.debug("rollback custom plugin failed: %s", rollback_exc)
        raise bad_request(
            "PLUGIN_LOAD_FAILED",
            f"插件加载校验失败（已自动回滚）：{type(exc).__name__}: {exc}",
        ) from exc

    return meta, target_path


def dry_run_custom_plugin(
    db,
    *,
    kind: PluginKind,
    plugin_key: str,
    timeout_sec: float = 10.0,
) -> dict[str, Any]:
    """v2.35.0: 在有界线程池内安全干跑自定义插件（AST 复检 + 模块加载 + 用已保存配置实例化 + 钩子探测）。"""
    import json as _json
    from sqlalchemy import select
    from app.core.errors import not_found
    from app.models.plugin_definition import PluginDefinition
    from app.models.sync_plugin_definition import SyncPluginDefinition

    model = PluginDefinition if kind == "cas" else SyncPluginDefinition
    row = db.execute(select(model).where(model.plugin_key == str(plugin_key or "").strip())).scalars().first()
    if row is None:
        raise not_found("PLUGIN_NOT_FOUND", f"未找到插件：{plugin_key}")
    if str(getattr(row, "source_type", "") or "").strip() != CUSTOM_SOURCE_TYPE:
        raise bad_request("PLUGIN_BUILTIN_READONLY", "在线干跑测试仅适用于用户上传的自定义插件")

    target_path = get_custom_plugins_dir(kind, create=False) / f"{row.module_name}.py"
    if not target_path.is_file():
        raise not_found("PLUGIN_NOT_FOUND", f"自定义插件源码文件缺失：{row.module_name}.py")

    raw_bytes = target_path.read_bytes()
    saved_cfg: dict[str, Any] = {}
    if row.config is not None and row.config.config_json:
        try:
            loaded_cfg = _json.loads(row.config.config_json)
            if isinstance(loaded_cfg, dict):
                saved_cfg = loaded_cfg
        except Exception as cfg_exc:
            logger.debug("dry_run parse plugin config_json failed key=%s err=%s", plugin_key, cfg_exc)

    started = time.monotonic()
    ast_warnings: list[str] = []
    try:
        tree = ast.parse(raw_bytes.decode("utf-8"), filename=target_path.name)
        if is_custom_plugin_strict_ast_enabled():
            ast_warnings = _scan_ast_security(tree)
        if ast_warnings:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            msg = f"AST 安全复检未通过：{'；'.join(ast_warnings[:3])}"
            _append_exec_history(row.plugin_key, hook="dry_run", ok=False, duration_ms=elapsed_ms, message=msg)
            return {
                "ok": False,
                "plugin_key": row.plugin_key,
                "kind": kind,
                "is_active": False,
                "hooks": [],
                "duration_ms": elapsed_ms,
                "message": msg,
                "error": msg,
            }

        def _exec_dry_run() -> dict[str, Any]:
            mod = load_custom_plugin_module(kind, row.module_name, target_path, force_reload=True)
            cls = resolve_plugin_class(mod, row.module_name)
            if cls is None:
                raise ImportError(f"未在 {target_path.name} 中找到合规插件主类")
            merged_cfg = dict(getattr(cls, "default_config", None) or {})
            merged_cfg.update(saved_cfg)
            instance = cls(**merged_cfg)
            hooks = [h for h in ("task_before", "run", "task_after") if callable(getattr(instance, h, None))]
            is_active = bool(getattr(instance, "is_active", False))
            task_before_tested = False
            if is_active and "task_before" in hooks:
                # 仅以空任务列表安全测试 task_before，绝不触发真实外部写操作
                instance.task_before(tasklist=[], account=None)
                task_before_tested = True
            return {
                "class_name": cls.__name__,
                "is_active": is_active,
                "hooks": hooks,
                "task_before_tested": task_before_tested,
            }

        fut = _get_custom_exec_pool().submit(_exec_dry_run)
        info = fut.result(timeout=max(2.0, min(float(timeout_sec), 30.0)))
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        summary = (
            f"干跑通过：{info['class_name']} 初始化成功（is_active={'是' if info['is_active'] else '否'}，"
            f"钩子：{', '.join(info['hooks']) or '无'}，耗时 {elapsed_ms} ms）"
        )
        _append_exec_history(row.plugin_key, hook="dry_run", ok=True, duration_ms=elapsed_ms, message=summary)
        return {
            "ok": True,
            "plugin_key": row.plugin_key,
            "kind": kind,
            "class_name": info["class_name"],
            "is_active": info["is_active"],
            "hooks": info["hooks"],
            "task_before_tested": info["task_before_tested"],
            "duration_ms": elapsed_ms,
            "message": summary,
            "error": None,
        }
    except FuturesTimeoutError:
        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        msg = f"干跑超时（超过 {timeout_sec:.0f}s），请检查 __init__ 或 task_before 是否存在阻塞"
        _append_exec_history(row.plugin_key, hook="dry_run", ok=False, duration_ms=elapsed_ms, message=msg)
        return {
            "ok": False,
            "plugin_key": row.plugin_key,
            "kind": kind,
            "is_active": False,
            "hooks": [],
            "duration_ms": elapsed_ms,
            "message": msg,
            "error": msg,
        }
    except Exception as exc:
        from app.core.net_safety import mask_secrets, scrub_sensitive_text

        elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
        safe_err = mask_secrets(scrub_sensitive_text(str(exc), max_len=240))
        msg = f"干跑失败：{type(exc).__name__}: {safe_err}"
        _append_exec_history(row.plugin_key, hook="dry_run", ok=False, duration_ms=elapsed_ms, message=msg)
        return {
            "ok": False,
            "plugin_key": row.plugin_key,
            "kind": kind,
            "is_active": False,
            "hooks": [],
            "duration_ms": elapsed_ms,
            "message": msg,
            "error": msg,
        }


def render_custom_plugin_template(kind: PluginKind = "cas") -> tuple[str, str]:
    """生成带完整生命周期注释与动态表单示例的标准插件模板（支持 cas / sync / organize / schedule）。"""
    if kind == "schedule":
        filename = "my_scheduled_checkin.py"
        content = '''"""cloudautostrm 独立定时自定义插件模板（上传后默认禁用，按 Cron 独立定时运行）。

命名约定：
- plugin_trigger = "schedule" 声明为独立定时插件，由系统内置调度器按 default_config["cron"] 自动触发；
- plugin_category 支持：整理与清洗 / 通知与播报 / 媒体库与挂载 / 账本与记录 / 定时与签到 / 联动与工具；
- 键名包含 token / password / secret / cookie 时前端自动渲染为密文框并后端脱敏存储。
"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class MyScheduledCheckin:
    plugin_name = "my_scheduled_checkin"
    plugin_version = "1.0.0"
    plugin_trigger = "schedule"
    plugin_category = "定时与签到"
    default_cron = "30 8 * * *"

    default_config = {
        "cron": "30 8 * * *",  # 5 段 crontab 定时表达式（默认每天 08:30）
        "target_url": "",  # 定时请求的 HTTP 接口地址（留空不激活）
        "api_token": "",  # 可选请求鉴权令牌（自动脱敏存储）
        "timeout": 15,  # 请求超时秒数
    }

    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.cron = str(kwargs.get("cron") or self.default_cron).strip()
        self.target_url = str(kwargs.get("target_url") or "").strip()
        self.api_token = str(kwargs.get("api_token") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 15)
        if self.target_url:
            self.is_active = True

    def run(self, context=None, **kwargs):
        """按 Cron 定时或在界面点击「立即运行」时触发。"""
        try:
            headers = {"Authorization": f"Bearer {self.api_token}"} if self.api_token else {}
            resp = requests.post(self.target_url, headers=headers, timeout=self.timeout)
            logger.info("[%s] 定时请求完成 status=%s", self.plugin_name, resp.status_code)
            return {"status_code": resp.status_code, "ok": 200 <= resp.status_code < 300}
        except Exception as exc:
            logger.warning("[%s] 定时请求失败: %s", self.plugin_name, exc)
            return {"ok": False, "error": str(exc)}
'''
        return filename, content

    if kind == "organize":
        filename = "my_organize_webhook.py"
        content = '''"""cloudautostrm 整理入库后置插件模板（监控整理或手动整理成功入库后自动触发）。

命名约定：
- plugin_trigger = "organize" 声明为整理入库后置插件；
- plugin_category 支持：整理与清洗 / 通知与播报 / 媒体库与挂载 / 账本与记录 / 定时与签到 / 联动与工具；
- run(task) 中的 task 含 event / task_name / target_root / applied_count / items（片名、季集、TMDB ID、路径）。
"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class MyOrganizeWebhook:
    plugin_name = "my_organize_webhook"
    plugin_version = "1.0.0"
    plugin_trigger = "organize"
    plugin_category = "账本与记录"

    default_config = {
        "webhook_url": "",  # 整理入库完成后回调地址（留空不激活）
        "api_token": "",  # 可选鉴权令牌（自动脱敏存储）
        "timeout": 10,  # 请求超时秒数
    }

    default_task_config = {}
    is_active = False

    def __init__(self, **kwargs):
        self.webhook_url = str(kwargs.get("webhook_url") or "").strip()
        self.api_token = str(kwargs.get("api_token") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 10)
        if self.webhook_url:
            self.is_active = True

    def run(self, task, **kwargs):
        """监控整理或手动整理成功入库后触发。"""
        try:
            headers = {"Authorization": f"Bearer {self.api_token}"} if self.api_token else {}
            requests.post(self.webhook_url, json=task, headers=headers, timeout=self.timeout)
            logger.info("[%s] 整理入库回调已发送 count=%s", self.plugin_name, task.get("applied_count", 0))
        except Exception as exc:
            logger.warning("[%s] 整理入库回调失败: %s", self.plugin_name, exc)
        return task
'''
        return filename, content

    if kind == "sync":
        filename = "my_sync_webhook.py"
        content = '''"""cloudautostrm 自定义同步插件模板（上传后默认禁用，确认配置后手动启用）。

命名约定：
- 文件名：小写字母/数字/下划线（如 my_sync_webhook.py）
- 主类名：大驼峰（MySyncWebhook）或首字母大写（My_sync_webhook）
- default_config / default_task_config 中每一项的行尾 `# 注释` 会自动渲染为前端配置表单说明
- 键名包含 token / password / secret / cookie 时前端自动渲染为密文框并后端脱敏存储
"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class MySyncWebhook:
    plugin_name = "my_sync_webhook"
    plugin_version = "1.0.0"

    default_config = {
        "webhook_url": "",  # 同步完成回调地址（留空则插件不激活）
        "api_token": "",  # 可选鉴权令牌（自动脱敏存储）
        "timeout": 10,  # 请求超时秒数
    }

    default_task_config = {
        "enable": True,  # 是否对该同步任务生效
        "tag": "",  # 自定义分组标签
    }

    is_active = False

    def __init__(self, **kwargs):
        self.webhook_url = str(kwargs.get("webhook_url") or "").strip()
        self.api_token = str(kwargs.get("api_token") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 10)
        if self.webhook_url:
            self.is_active = True

    def run(self, task, **kwargs):
        """单个同步任务执行成功后触发。"""
        task_cfg = (task.get("addition") or {}).get(self.plugin_name) or self.default_task_config
        if not task_cfg.get("enable", True):
            return task
        try:
            headers = {"Authorization": f"Bearer {self.api_token}"} if self.api_token else {}
            payload = {
                "event": "sync_done",
                "task_name": task.get("name") or task.get("taskname") or "",
                "tag": task_cfg.get("tag") or "",
            }
            requests.post(self.webhook_url, json=payload, headers=headers, timeout=self.timeout)
            logger.info("[%s] 同步回调已发送: %s", self.plugin_name, payload["task_name"])
        except Exception as exc:
            logger.warning("[%s] 同步回调失败: %s", self.plugin_name, exc)
        return task
'''
        return filename, content

    filename = "my_custom_webhook.py"
    content = '''"""cloudautostrm 自定义转存插件模板（上传后默认禁用，确认配置后手动启用）。

命名约定：
- 文件名：小写字母/数字/下划线（如 my_custom_webhook.py）
- 主类名：大驼峰（MyCustomWebhook）或首字母大写（My_custom_webhook）
- default_config / default_task_config 中每一项的行尾 `# 注释` 会自动渲染为前端配置表单说明
- 键名包含 token / password / secret / cookie 时前端自动渲染为密文框并后端脱敏存储
"""

from __future__ import annotations

import logging
import requests

logger = logging.getLogger(__name__)


class MyCustomWebhook:
    plugin_name = "my_custom_webhook"
    plugin_version = "1.0.0"

    default_config = {
        "webhook_url": "",  # 转存完成回调地址（留空则插件不激活）
        "api_token": "",  # 可选鉴权令牌（自动脱敏存储）
        "timeout": 10,  # 请求超时秒数
    }

    default_task_config = {
        "enable": True,  # 是否对当前任务启用
        "extra_note": "",  # 附带备注
    }

    is_active = False

    def __init__(self, **kwargs):
        self.webhook_url = str(kwargs.get("webhook_url") or "").strip()
        self.api_token = str(kwargs.get("api_token") or "").strip()
        self.timeout = int(kwargs.get("timeout") or 10)
        if self.webhook_url:
            self.is_active = True

    def task_before(self, tasklist, account):
        """【可选】所有转存任务开始前触发，可筛选或预处理 tasklist。"""
        return tasklist

    def run(self, task, **kwargs):
        """【核心】单个转存任务成功后触发（kwargs 含 account 与 tree）。"""
        task_cfg = (task.get("addition") or {}).get(self.plugin_name) or self.default_task_config
        if not task_cfg.get("enable", True):
            return task
        try:
            headers = {"Authorization": f"Bearer {self.api_token}"} if self.api_token else {}
            payload = {
                "event": "task_saved",
                "taskname": task.get("taskname") or "",
                "savepath": task.get("savepath") or "",
                "note": task_cfg.get("extra_note") or "",
            }
            requests.post(self.webhook_url, json=payload, headers=headers, timeout=self.timeout)
            logger.info("[%s] 回调已发送: %s", self.plugin_name, payload["taskname"])
        except Exception as exc:
            logger.warning("[%s] 回调发送失败: %s", self.plugin_name, exc)
        return task

    def task_after(self, tasklist, account):
        """【可选】本轮全部任务结束后触发。"""
        return {"tasklist": tasklist}
'''
    return filename, content
