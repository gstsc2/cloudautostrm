#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CAS 哈希缓存一致性只读体检（对应缺陷 D-28 / D-29）。

用途：只读扫描 CAS 存储库里的 cas_hash_cache 表，找出「体积相同但哈希不同」的记录 ——
     这些正是 v2.36.4 跨账号复用判据可能张冠李戴的候选。

⚠️ 表在独立存储库 `data/dl302.db`（不是主库 `data/app.db`），用错库会报 no such table。
⚠️ WAL 库在只读挂载上无法原地打开（缺 -shm 写权限），脚本会自动把 db/-wal/-shm 复制到临时目录再读。

用法：
  # 容器内（推荐）
  python /app/backend/scripts/check-cas-hash-consistency.py --db /app/backend/data/dl302.db
  # 宿主上先拷一份再跑
  cp data/dl302.db* /tmp/ && python3 check-cas-hash-consistency.py --db /tmp/dl302.db
  # 要机器可读结果
  python3 check-cas-hash-consistency.py --db /tmp/dl302.db --json

只读保证：sqlite 以 mode=ro 打开，全程 SELECT，不建表、不写文件、不改任何数据。
退出码：0 = 未发现可疑记录；2 = 发现可疑记录（需人工判定）；1 = 运行错误。
"""
from __future__ import annotations
import argparse, json, sqlite3, sys
from pathlib import Path

def _connect_readonly(db: Path) -> sqlite3.Connection | None:
    """优先原地只读；WAL 库在只读挂载上会因 -shm 不可写而失败，此时复制到临时目录再读。"""
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
        return c
    except sqlite3.Error:
        pass
    import shutil, tempfile
    tmpdir = Path(tempfile.mkdtemp(prefix="caschk-"))
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(db) + suffix)
        if src.exists():
            try:
                shutil.copy2(src, tmpdir / (db.name + suffix))
            except OSError as exc:
                print(f"[warn] 复制 {src} 失败：{exc}", file=sys.stderr)
    copy = tmpdir / db.name
    if not copy.exists():
        return None
    c = sqlite3.connect(f"file:{copy}?mode=ro", uri=True, timeout=5)
    print(f"[info] 原库不可原地只读，已复制到 {tmpdir} 后读取（只读副本）")
    return c


def q(conn, sql, args=()):
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error as exc:
        print(f"[warn] 查询失败 {exc}: {sql}", file=sys.stderr)
        return []

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True, help="app.db 路径（只读打开）")
    ap.add_argument("--limit", type=int, default=10, help="每类最多展示多少组")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.exists():
        print(f"[error] 找不到数据库：{db}", file=sys.stderr)
        return 1
    conn = _connect_readonly(db)
    if conn is None:
        print(f"[error] 无法以只读方式打开：{db}", file=sys.stderr)
        return 1
    conn.row_factory = sqlite3.Row

    report: dict = {"db": str(db), "total_rows": 0, "findings": {}}

    rows = q(conn, "SELECT COUNT(*) AS n FROM cas_hash_cache")
    total = int(rows[0]["n"]) if rows else 0
    report["total_rows"] = total
    print(f"== cas_hash_cache 记录数：{total}")

    # ① 同一体积 → 多个不同 md5（跨账号复用的直接风险）
    same_size_diff_md5 = q(conn, """
        SELECT size, COUNT(DISTINCT md5) AS md5_kinds, COUNT(*) AS rows_cnt,
               GROUP_CONCAT(DISTINCT account_id) AS accounts
        FROM cas_hash_cache
        WHERE size > 0 AND md5 IS NOT NULL AND md5 <> ''
        GROUP BY size HAVING md5_kinds > 1
        ORDER BY rows_cnt DESC LIMIT ?
    """, (args.limit,))
    report["findings"]["same_size_diff_md5"] = [dict(r) for r in same_size_diff_md5]
    print(f"\n[①] 同体积但存在多种 md5 的体积组：{len(same_size_diff_md5)}")
    for r in same_size_diff_md5:
        print(f"    size={r['size']:>14,}  md5种类={r['md5_kinds']}  行数={r['rows_cnt']}  账号={r['accounts']}")

    # ② 同一 (file_path,size) → 多个不同 md5（同路径换版本，最危险）
    same_path_size_diff_md5 = q(conn, """
        SELECT file_path, size, COUNT(DISTINCT md5) AS md5_kinds, COUNT(*) AS rows_cnt,
               GROUP_CONCAT(DISTINCT account_id) AS accounts
        FROM cas_hash_cache
        WHERE size > 0 AND md5 IS NOT NULL AND md5 <> ''
        GROUP BY file_path, size HAVING md5_kinds > 1
        ORDER BY rows_cnt DESC LIMIT ?
    """, (args.limit,))
    report["findings"]["same_path_size_diff_md5"] = [dict(r) for r in same_path_size_diff_md5]
    print(f"\n[②] 同路径+同体积但 md5 不同：{len(same_path_size_diff_md5)} 组（→ 跨账号复用会拿错哈希）")
    for r in same_path_size_diff_md5:
        print(f"    {r['file_path']}  size={r['size']:,}  md5种类={r['md5_kinds']}  账号={r['accounts']}")

    # ③ 同末级文件名+同体积但 md5 不同（第二条跨账号判据的风险面）
    leaf = q(conn, """
        SELECT size, COUNT(*) AS rows_cnt FROM cas_hash_cache
        WHERE size > 0 AND md5 IS NOT NULL AND md5 <> ''
        GROUP BY size, REPLACE(file_path, RTRIM(file_path, REPLACE(file_path,'/','')), ''), file_path
        LIMIT 0
    """)
    # 用 Python 侧聚合同末级名，避免 SQLite 字符串函数坑
    allrows = q(conn, "SELECT file_path, size, md5, account_id FROM cas_hash_cache WHERE size > 0 AND md5 IS NOT NULL AND md5 <> ''")
    by_leaf: dict = {}
    for r in allrows:
        name = str(r["file_path"] or "").rsplit("/", 1)[-1]
        if not name:
            continue
        by_leaf.setdefault((name, int(r["size"])), set()).add(str(r["md5"]).lower())
    risky_leaf = [{"name": k[0], "size": k[1], "md5_kinds": len(v)} for k, v in by_leaf.items() if len(v) > 1]
    risky_leaf.sort(key=lambda x: -x["md5_kinds"])
    report["findings"]["same_leaf_size_diff_md5"] = risky_leaf[: args.limit]
    print(f"\n[③] 同末级文件名+同体积但 md5 不同：{len(risky_leaf)} 组")
    for r in risky_leaf[: args.limit]:
        print(f"    {r['name']}  size={r['size']:,}  md5种类={r['md5_kinds']}")

    # ④ 抽样：最近 5 条记录，方便人工核对侧车
    sample = q(conn, "SELECT account_id, file_path, size, substr(md5,1,12) AS md5_head FROM cas_hash_cache ORDER BY id DESC LIMIT 5")
    report["findings"]["recent_sample"] = [dict(r) for r in sample]
    print("\n[④] 最近 5 条（供人工对照 .cas 侧车）：")
    for r in sample:
        print(f"    acc={r['account_id']}  size={r['size']:>14,}  md5={r['md5_head']}…  {r['file_path']}")

    suspicious = len(same_size_diff_md5) + len(same_path_size_diff_md5) + len(risky_leaf)
    print(f"\n== 结论：可疑组 {suspicious} 个；" + ("**存在需要人判定的一致性风险**" if suspicious else "未发现同体积不同哈希的记录"))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    conn.close()
    return 2 if suspicious else 0

if __name__ == "__main__":
    sys.exit(main())
