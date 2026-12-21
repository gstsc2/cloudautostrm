"""Bounded JSON reader for v1 snapshots (the exporter puts metadata *after* tables)."""
import json
import re

from app.db import memory_profile

CHUNK = 64 * 1024
MAX_HEADER = 512 * 1024
MAX_SNAPSHOT = 64 * 1024 * 1024
_SPECIAL = re.compile(r'["\\\x00-\x1f]')
_SCALAR = re.compile(r'[^,\]}\s]+')
_SPACE = re.compile(r'[ \t\r\n]*')


def restore_budget():
    sample = memory_profile.detect_memory_environment(force=True)
    limit = sample.get("effective_limit_bytes") or 0
    if not limit:
        return 4 * 1024 * 1024
    free = int(limit * (1 - sample["usage_pct"] / 100))
    # Keep headroom for the running service, JSON objects and shadow insert batches.
    return max(0, min(MAX_SNAPSHOT, (free - 128 * 1024 * 1024) // 32))


class _Reader:
    def __init__(self, stream):
        self.stream = stream
        self.chunk = ""
        self.index = 0
        self.remaining = MAX_HEADER

    def peek(self):
        if self.index == len(self.chunk):
            self.chunk = self.stream.readline(CHUNK)
            self.index = 0
        return self.chunk[self.index:self.index + 1]

    def skip_space(self):
        while self.peek() and self.peek() in " \t\r\n":
            self.index = _SPACE.match(self.chunk, self.index).end()
        return self.peek()

    def take(self, token):
        if self.skip_space() != token:
            raise ValueError("逻辑快照 JSON 结构无效")
        self.index += 1

    def charge(self, size):
        self.remaining -= size
        if self.remaining < 0:
            raise ValueError("逻辑快照元数据超出安全限制")

    def string(self, keep):
        self.take('"')
        parts = []
        while self.peek():
            match = _SPECIAL.search(self.chunk, self.index)
            end = match.start() if match else len(self.chunk)
            if keep:
                self.charge(end - self.index + 1)
                parts.append(self.chunk[self.index:end])
            self.index = end
            if not match:
                continue
            self.index += 1
            if match[0] == '"':
                return json.loads('"' + "".join(parts) + '"') if keep else None
            if match[0] != "\\" or not self.peek() or self.peek() not in '"\\/bfnrtu':
                raise ValueError("快照字符串无效")
            escape = self.peek()
            self.index += 1
            if keep:
                parts.append("\\" + escape)
            if escape == "u":
                for _ in range(4):
                    if not self.peek() or self.peek() not in "0123456789abcdefABCDEF":
                        raise ValueError("快照编码无效")
                    if keep:
                        parts.append(self.peek())
                    self.index += 1
        raise ValueError("快照字符串截断")

    def value(self, keep=True, depth=0):
        if depth > 48:
            raise ValueError("快照嵌套过深")
        if keep:
            self.charge(16)
        token = self.skip_space()
        if token == '"':
            return self.string(keep)
        if token in ("{", "["):
            obj = token == "{"
            close = "}" if obj else "]"
            self.index += 1
            result = ({} if obj else []) if keep else None
            if self.skip_space() != close:
                while True:
                    key = None
                    if obj:
                        key = self.string(keep)
                        self.take(":")
                        if keep and key in result:
                            raise ValueError("快照元数据重复")
                    tables = depth == 0 and key == "tables"
                    if tables and self.skip_space() != "{":
                        raise ValueError("快照缺少有效表数据")
                    item = self.value(keep and not tables, depth + 1)
                    if keep:
                        if obj:
                            result[key] = item
                        else:
                            result.append(item)
                    if self.skip_space() == close:
                        break
                    self.take(",")
            self.index += 1
            return result
        raw = ""
        while self.peek():
            match = _SCALAR.match(self.chunk, self.index)
            if not match:
                break
            raw += match[0]
            self.index = match.end()
            if len(raw) > 1024:
                raise ValueError("快照标量过长")
        return json.loads(raw)


def inspect_snapshot(path):
    with path.open("r", encoding="utf-8") as stream:
        reader = _Reader(stream)
        meta = reader.value()
        if reader.skip_space() or not isinstance(meta, dict) or "tables" not in meta:
            raise ValueError("逻辑数据库快照结构无效")
    counts = meta.get("table_counts", {})
    if not isinstance(counts, dict) or any(type(v) is not int or v < 0 for v in counts.values()):
        raise ValueError("快照表统计无效")
    size = path.stat().st_size
    valid = meta.get("format") == "cloudautostrm-logical-db-v1"
    return dict(integrity_ok=valid, integrity_message="ok" if valid else "invalid", size_bytes=size,
                tables=counts, dialect=meta.get("dialect", "mysql"), within_budget=size <= restore_budget())
