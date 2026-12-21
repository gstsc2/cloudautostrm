from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import re
from typing import Any, Callable


_PASSCODE_KEYS = ("pwd", "password", "share_pwd", "passcode", "access_code", "share_code",
                  "提取码", "分享密码", "密码", "访问码", "口令")
_LOG_SECRET = re.compile(
    r"""magnet:\?[^\s<>"']+|"""
    rf"""(?:{'|'.join(_PASSCODE_KEYS)})["']?"""
    r"""(?:\s*[为是]\s*[:：=]?|\s*[:：=]|\s+(?=["']?[a-z0-9]))\s*["']?[^\s&"',}，。；]+""", re.I,
)
# 旧消息中的 safe_log 可能只替换了“提取码为：”。先清洗有标签的字段，避免把下一个键名当作短码。
_LEGACY_PASSCODE = re.compile(r"""\[已隐藏\][ \t]+(?:[:：=][ \t]*)?["']?[a-z0-9_-]{4,8}(?![a-z0-9_-])""", re.I)


def safe_event_data(value: Any) -> Any:
    """在序列化前清洗日志、异常和嵌套执行结果，保留事件字段与数值类型。"""
    if isinstance(value, str):
        from app.services.drama_candidate_log import safe_log
        # 异常消息可能包含序列化后的提取码字段或“提取码为 …”。
        text = safe_log(_LOG_SECRET.sub("[已隐藏]", value))
        if "[已隐藏]" in value:
            text = _LEGACY_PASSCODE.sub("[已隐藏]", text)
        return text
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if str(key).lower() in _PASSCODE_KEYS and item:
                result[key] = "[已隐藏]"
            else:
                # 部分执行快照按分享地址索引。
                label = safe_event_data(key) if isinstance(key, str) and (
                    ":" in key or "[已隐藏]" in key or _LOG_SECRET.search(key)
                ) else key
                result[label] = safe_event_data(item)
        return result
    if isinstance(value, (list, tuple)):
        return [safe_event_data(item) for item in value]
    return value


@dataclass
class ExecutionLog:
    lines: list[str] = field(default_factory=list)
    stage: str | None = None
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    emit_line: Callable[[str], None] | None = field(default=None, repr=False)
    emit_stage: Callable[[str], None] | None = field(default=None, repr=False)
    emit_progress: Callable[[dict[str, Any]], None] | None = field(default=None, repr=False)
    # 日志行数上限：超过后保留头部 head_keep 行 + 尾部，其余截断（0 表示不限制，保持旧行为）
    max_lines: int = 0
    head_keep: int = 200
    # 每追加一行自增，用于持久化侧判断日志是否有变化，避免无变化时重复写库
    version: int = 0
    truncated_lines: int = 0

    def _append(self, line: str) -> None:
        self.version += 1
        self.lines.append(line)
        limit = int(self.max_lines or 0)
        if limit > 0 and len(self.lines) > limit:
            head = max(0, min(int(self.head_keep or 0), limit - 1))
            overflow = len(self.lines) - limit
            del self.lines[head : head + overflow]
            self.truncated_lines += overflow

    def set_stage(self, stage: str | None) -> None:
        self.stage = safe_event_data(stage)
        if self.emit_stage and self.stage:
            self.emit_stage(self.stage)

    def section(self, title: str) -> None:
        title = str(title or "").strip() or "阶段"
        self.line(f"==============={title}===============")

    def line(self, text: str = "") -> None:
        line = safe_event_data(str(text))
        self._append(line)
        if self.emit_line:
            self.emit_line(line)

    def progress(self, payload: dict[str, Any]) -> None:
        if self.emit_progress:
            self.emit_progress(safe_event_data(dict(payload or {})))

    def render(self) -> str:
        if self.truncated_lines > 0:
            head = max(0, min(int(self.head_keep or 0), len(self.lines)))
            marker = f"...（日志过长，中间已省略 {self.truncated_lines} 行）..."
            merged = self.lines[:head] + [marker] + self.lines[head:]
            return "\n".join(merged).rstrip() + "\n"
        return "\n".join(self.lines).rstrip() + "\n"
