#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Overstats 数据库维护：清理历史死表 + 裁剪匿名统计长尾 + VACUUM 回收空间。

只依赖 Python 标准库，Linux 服务器可直接执行。

做三件事：
  1) 删除已停用的历史明细表（当前代码只读不写，属于死数据）；
  2) 按「单个 (英雄, 属性, 段位) 组的行数上限」裁剪匿名分布表的长尾，
     并同步重算受影响的 comp_data_summary，保证汇总与明细一致；
  3) VACUUM 把删除后的空闲页真正还给操作系统。

典型用法：
  python3 db_maintenance.py --dry-run            # 只统计会删多少，不改库
  python3 db_maintenance.py                      # 执行（会二次确认）
  python3 db_maintenance.py --yes                # 执行且不确认，适合 cron
  python3 db_maintenance.py --yes --no-vacuum    # 服务运行中只裁剪，不 VACUUM
  python3 db_maintenance.py --vacuum-only        # 只回收空间

重要：VACUUM 需要独占写锁，执行期间服务会 database is locked。
     请在停服窗口执行，或用 --no-vacuum 只做裁剪。
"""
from __future__ import annotations

import argparse
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# ---------------------------------------------------------------- 常量

# 已停止写入、可安全删除的历史表。索引会随表一起删除。
# 依据：src/db/match_stats.py 中这些表的读写方法已移除（__getattr__ 兜底为 noop）。
RETIRED_TABLES: Tuple[str, ...] = (
    "match_meta",
    "match_player",
    "match_list_page_cache",
    "match_strength_cache",
    "player_competitive_rank",
    "player_competitive_rank_fetch",
)

DIST_TABLE = "anonymous_stat_distribution"
SUMMARY_TABLE = "comp_data_summary"

# 与 src/db/anonymous_stats.py 保持一致，裁剪后重算分位数要用同一套定义。
QUANTILES: Tuple[int, ...] = (80, 90, 95, 98, 20, 10, 5, 2)

DEFAULT_DB = "/www/wwwroot/Overstats-main/src/db/match_stats.sqlite3"
DEFAULT_RETAIN_PER_GROUP = 20000

Group = Tuple[str, str, int]


# ---------------------------------------------------------------- 工具函数

def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(size) < 1024.0:
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def db_size(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = path.with_name(path.name + suffix) if suffix else path
        if candidate.exists():
            total += candidate.stat().st_size
    return total


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return bool(row)


def table_rows(conn: sqlite3.Connection, table: str) -> Optional[int]:
    if not table_exists(conn, table):
        return None
    try:
        return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
    except sqlite3.Error:
        return None


def page_stats(conn: sqlite3.Connection) -> Tuple[int, int, int]:
    """(page_size, page_count, freelist_count)"""
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
    freelist = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return page_size, page_count, freelist


def detect_running_service() -> str:
    """尝试探测本机是否还有 overstats 进程在跑（仅 Linux）。"""
    if os.name == "nt":
        return ""
    try:
        result = subprocess.run(
            ["pgrep", "-af", "overstats"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        output = (result.stdout or "").strip()
        # 过滤掉本脚本自身
        lines = [line for line in output.splitlines() if "db_maintenance" not in line]
        return "\n".join(lines)
    except Exception:
        return ""


# ---------------------------------------------------------------- 1. 删除死表

def drop_retired_tables(conn: sqlite3.Connection, dry_run: bool) -> List[Tuple[str, int, str]]:
    """返回 [(表名, 行数, 动作)]"""
    report: List[Tuple[str, int, str]] = []
    present = [
        t for t in RETIRED_TABLES if table_exists(conn, t)
    ]
    if not present:
        return report

    # 这些旧表里含玩家 ID / 战网名称，删除时安全擦除内容，避免残留在空闲页里。
    try:
        conn.execute("PRAGMA secure_delete=ON")
    except sqlite3.Error:
        pass

    if dry_run:
        for table in present:
            report.append((table, table_rows(conn, table) or 0, "would drop"))
        return report

    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in present:
            rows = table_rows(conn, table) or 0
            conn.execute(f'DROP TABLE IF EXISTS "{table}"')
            report.append((table, rows, "dropped"))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return report


# ---------------------------------------------------------------- 2. 裁剪长尾

def _recompute_summary(conn: sqlite3.Connection, group: Group, now: int) -> None:
    """按当前分布重算单个组的 desc 统计，算法与 anonymous_stats.write 一致。"""
    hero, stat, bucket = group
    row = conn.execute(
        f'SELECT SUM("count"), SUM(value * "count") FROM "{DIST_TABLE}" '
        "WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=?",
        (hero, stat, bucket),
    ).fetchone()
    total, weighted = row if row else (None, None)
    if not total:
        conn.execute(
            f'DELETE FROM "{SUMMARY_TABLE}" WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=?',
            (hero, stat, bucket),
        )
        return
    count = int(total)
    positions = [(count + 1) // 2, (count + 2) // 2]
    positions.extend(max(1, math.ceil(count * q / 100)) for q in QUANTILES)
    targets = sorted(set(positions))
    selected: Dict[int, float] = {}
    running = 0
    cursor = conn.execute(
        f'SELECT value, "count" FROM "{DIST_TABLE}" '
        "WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=? ORDER BY value",
        (hero, stat, bucket),
    )
    try:
        index = 0
        for value, weight in cursor:
            running += int(weight or 0)
            while index < len(targets) and running >= targets[index]:
                selected[targets[index]] = float(value)
                index += 1
            if index == len(targets):
                break
    finally:
        cursor.close()

    median = (selected[positions[0]] + selected[positions[1]]) / 2
    values = [selected[p] for p in positions[2:]]
    avg = float(weighted or 0) / count
    conn.execute(
        f"""INSERT INTO "{SUMMARY_TABLE}"
            (hero_guid, statmap_name, rank_bucket_key, sample_count, avg_value, median_value,
             top20_value, top10_value, top5_value, top2_value,
             bottom20_value, bottom10_value, bottom5_value, bottom2_value, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(hero_guid, statmap_name, rank_bucket_key) DO UPDATE SET
             sample_count=excluded.sample_count, avg_value=excluded.avg_value,
             median_value=excluded.median_value,
             top20_value=excluded.top20_value, top10_value=excluded.top10_value,
             top5_value=excluded.top5_value, top2_value=excluded.top2_value,
             bottom20_value=excluded.bottom20_value, bottom10_value=excluded.bottom10_value,
             bottom5_value=excluded.bottom5_value, bottom2_value=excluded.bottom2_value,
             updated_at=excluded.updated_at""",
        (hero, stat, bucket, count, avg, median, *values, now),
    )


def prune_orphan_summaries(conn: sqlite3.Connection, dry_run: bool) -> int:
    """删除明细已不存在、只剩汇总壳子的行（历史迁移残留），避免返回无依据的统计。"""
    if not table_exists(conn, DIST_TABLE) or not table_exists(conn, SUMMARY_TABLE):
        return 0
    if not conn.execute(f'SELECT 1 FROM "{DIST_TABLE}" LIMIT 1').fetchone():
        return 0
    condition = (
        f'NOT EXISTS (SELECT 1 FROM "{DIST_TABLE}" d'
        f' WHERE d.hero_guid = "{SUMMARY_TABLE}".hero_guid'
        f'   AND d.statmap_name = "{SUMMARY_TABLE}".statmap_name'
        f'   AND d.rank_bucket_key = "{SUMMARY_TABLE}".rank_bucket_key)'
    )
    if dry_run:
        return int(
            conn.execute(f'SELECT COUNT(*) FROM "{SUMMARY_TABLE}" WHERE {condition}').fetchone()[0]
        )
    conn.execute("BEGIN IMMEDIATE")
    try:
        cursor = conn.execute(f'DELETE FROM "{SUMMARY_TABLE}" WHERE {condition}')
        deleted = int(cursor.rowcount or 0)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return deleted


def trim_distribution(
    conn: sqlite3.Connection,
    per_group: int,
    dry_run: bool,
) -> Dict[str, int]:
    """每个 (hero, stat, bucket) 组最多保留 per_group 行，按 count 降序保留。

    删除的是出现次数最少的尾部值（count=1 的长尾），中位数与主分位数基本不受影响。
    """
    result = {"groups": 0, "deleted": 0, "recomputed": 0}
    if per_group <= 0 or not table_exists(conn, DIST_TABLE):
        return result

    groups = conn.execute(
        f'SELECT hero_guid, statmap_name, rank_bucket_key, COUNT(*) AS n FROM "{DIST_TABLE}" '
        "GROUP BY 1,2,3 HAVING COUNT(*) > ? ORDER BY n DESC",
        (per_group,),
    ).fetchall()
    if not groups:
        return result

    result["groups"] = len(groups)
    result["deleted"] = sum(int(n) - per_group for _, _, _, n in groups)
    result["recomputed"] = len(groups)
    if dry_run:
        return result

    now = int(time.time())
    batch = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for hero, stat, bucket, n in groups:
            excess = int(n) - per_group
            conn.execute(
                f'DELETE FROM "{DIST_TABLE}" WHERE rowid IN ('
                f'  SELECT rowid FROM "{DIST_TABLE}"'
                "   WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=?"
                '   ORDER BY "count" ASC, value ASC LIMIT ?)',
                (hero, stat, bucket, excess),
            )
            _recompute_summary(conn, (hero, stat, int(bucket)), now)
            batch += 1
            if batch % 200 == 0:
                conn.execute("COMMIT")
                conn.execute("BEGIN IMMEDIATE")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return result


# ---------------------------------------------------------------- 3. VACUUM

def vacuum(conn: sqlite3.Connection, db_path: Path) -> None:
    free = shutil.disk_usage(db_path.parent).free
    need = db_path.stat().st_size * 2
    if free < need:
        raise RuntimeError(
            f"磁盘剩余 {human(free)}，VACUUM 临时需要约 {human(need)}，已跳过"
        )
    try:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass
    conn.execute("VACUUM")
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------- 主流程

def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Overstats match_stats.sqlite3 维护工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--db",
        default=os.environ.get("OVERSTATS_MATCH_STATS_DB", DEFAULT_DB),
        help=f"数据库路径，默认 {DEFAULT_DB}",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不修改数据库")
    parser.add_argument("--yes", action="store_true", help="跳过确认（cron 用）")
    parser.add_argument(
        "--drop-retired",
        dest="drop_retired",
        action="store_true",
        default=True,
        help="删除历史死表（默认开启）",
    )
    parser.add_argument(
        "--no-drop-retired", dest="drop_retired", action="store_false", help="不删历史死表"
    )
    parser.add_argument(
        "--trim", dest="trim", action="store_true", default=True, help="裁剪匿名分布长尾（默认开启）"
    )
    parser.add_argument("--no-trim", dest="trim", action="store_false", help="不裁剪")
    parser.add_argument(
        "--retain-per-group",
        type=int,
        default=DEFAULT_RETAIN_PER_GROUP,
        help=f"单个 (英雄,属性,段位) 组最多保留的行数，默认 {DEFAULT_RETAIN_PER_GROUP}；0 表示不限制",
    )
    parser.add_argument(
        "--vacuum", dest="vacuum", action="store_true", default=True, help="VACUUM 回收空间（默认开启）"
    )
    parser.add_argument("--no-vacuum", dest="vacuum", action="store_false", help="不 VACUUM")
    parser.add_argument("--vacuum-only", action="store_true", help="只做 VACUUM，跳过清理")
    parser.add_argument("--backup", metavar="PATH", help="执行前把数据库备份到 PATH")
    return parser.parse_args(argv)


def run(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    db_path = Path(args.db).expanduser().resolve()

    print(f"[overstats] 数据库: {db_path}")
    if not db_path.exists():
        print(f"[overstats] 文件不存在，退出", file=sys.stderr)
        return 2

    before = db_size(db_path)
    page_size, page_count, freelist = 0, 0, 0

    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        page_size, page_count, freelist = page_stats(conn)
        print(
            f"[overstats] 当前大小 {human(before)} | 页数 {page_count} | "
            f"空闲页 {freelist} ({human(freelist * page_size)}) | "
            f"journal_mode={conn.execute('PRAGMA journal_mode').fetchone()[0]}"
        )

        if args.vacuum_only:
            args.drop_retired = False
            args.trim = False

        if not args.dry_run:
            running = detect_running_service()
            if running and args.vacuum:
                print(
                    "[overstats] 警告：检测到 overstats 进程仍在运行，VACUUM 会阻塞服务：\n"
                    f"{running}\n"
                    "  建议先停服务，或加 --no-vacuum 只做裁剪。"
                )

        print(
            f"[overstats] 计划: drop_retired={args.drop_retired} trim={args.trim} "
            f"retain_per_group={args.retain_per_group} vacuum={args.vacuum} "
            f"dry_run={args.dry_run}"
        )

        if not args.dry_run and not args.yes:
            answer = input("确认执行? 输入 yes 继续: ").strip().lower()
            if answer not in {"yes", "y"}:
                print("[overstats] 已取消")
                return 1

        if args.backup and not args.dry_run:
            backup_path = Path(args.backup).expanduser().resolve()
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            if backup_path.exists():
                backup_path.unlink()
            with sqlite3.connect(str(backup_path)) as dest:
                conn.backup(dest)
            print(f"[overstats] 已备份到 {backup_path} ({human(backup_path.stat().st_size)})")

        # ---- 1) 死表
        if args.drop_retired:
            retired = drop_retired_tables(conn, args.dry_run)
            if not retired:
                print("[overstats] 历史死表: 无")
            for table, rows, action in retired:
                print(f"[overstats] 历史死表 {table}: {rows} 行 -> {action}")

        # ---- 2) 裁剪
        if args.trim:
            trim = trim_distribution(conn, args.retain_per_group, args.dry_run)
            if not trim["groups"]:
                print(
                    f"[overstats] 裁剪: 没有超过 {args.retain_per_group} 行的组，无需处理"
                )
            else:
                verb = "将删除" if args.dry_run else "已删除"
                print(
                    f"[overstats] 裁剪: {trim['groups']} 个组超限，"
                    f"{verb} {trim['deleted']} 行，重算 {trim['recomputed']} 个汇总"
                )

            orphans = prune_orphan_summaries(conn, args.dry_run)
            if orphans:
                verb = "将清理" if args.dry_run else "已清理"
                print(f"[overstats] 孤儿汇总: {verb} {orphans} 行（明细已不存在）")

        # ---- 3) VACUUM
        if args.vacuum and not args.dry_run:
            print("[overstats] VACUUM 中...")
            vacuum(conn, db_path)

            _, new_pages, new_free = page_stats(conn)
            print(
                f"[overstats] VACUUM 完成 | 页数 {page_count} -> {new_pages} | 空闲页 {new_free}"
            )
    finally:
        conn.close()

    after = db_size(db_path)
    print(f"[overstats] 完成: {human(before)} -> {human(after)} (回收 {human(before - after)})")
    return 0


if __name__ == "__main__":
    sys.exit(run())
