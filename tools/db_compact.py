#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""低磁盘空间下的 match_stats.sqlite3 压缩：分箱合并 + VACUUM INTO。

适用场景：磁盘剩余空间 < 数据库大小，无法原地 VACUUM。

原理：
  anonymous_stat_distribution 以「未取整的浮点值」做主键的一部分，导致
  每个样本几乎都插入新行。把相近的值取整合并（count 相加）后，行数下降
  1~2 个数量级，样本一个不丢，只是精度降低。
  合并后原库的分布表变成很小的一张表，再用 VACUUM INTO 输出紧凑副本，
  临时空间只需要「最终库大小」，不需要「原库大小」。

用法（务必先停服务）：
  python3 db_compact.py --plan                 # 只统计，不改库
  python3 db_compact.py --yes                  # 分箱合并 + 输出紧凑副本
  python3 db_compact.py --yes --clear-seen     # 同时清空去重摘要表
  python3 db_compact.py --yes --precision coarse

执行后会在同目录生成 match_stats.sqlite3.compact，校验通过后自动替换原文件
（原文件改名为 .bak）。确认没问题后再删 .bak。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

DEFAULT_DB = "/www/wwwroot/Overstats-main/src/db/match_stats.sqlite3"

DIST_TABLE = "anonymous_stat_distribution"
SEEN_TABLE = "anonymous_seen"
SUMMARY_TABLE = "comp_data_summary"

QUANTILES: Tuple[int, ...] = (80, 90, 95, 98, 20, 10, 5, 2)

# 分箱精度：值越大，允许的绝对误差越大；0~1 的百分比单独处理。
PRECISION_SQL = {
    "fine": (
        "CASE WHEN abs(value) >= 10000 THEN round(value, -1)"
        " WHEN abs(value) >= 1000 THEN round(value, 0)"
        " WHEN abs(value) >= 100 THEN round(value, 1)"
        " WHEN abs(value) >= 10 THEN round(value, 2)"
        " WHEN abs(value) >= 1 THEN round(value, 3)"
        " ELSE round(value, 4) END"
    ),
    "normal": (
        "CASE WHEN abs(value) >= 10000 THEN round(value, -2)"
        " WHEN abs(value) >= 1000 THEN round(value, -1)"
        " WHEN abs(value) >= 100 THEN round(value, 0)"
        " WHEN abs(value) >= 10 THEN round(value, 1)"
        " WHEN abs(value) >= 1 THEN round(value, 2)"
        " ELSE round(value, 3) END"
    ),
    "coarse": (
        "CASE WHEN abs(value) >= 10000 THEN round(value, -3)"
        " WHEN abs(value) >= 1000 THEN round(value, -2)"
        " WHEN abs(value) >= 100 THEN round(value, -1)"
        " WHEN abs(value) >= 10 THEN round(value, 0)"
        " WHEN abs(value) >= 1 THEN round(value, 1)"
        " ELSE round(value, 2) END"
    ),
}


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(size) < 1024.0:
            return f"{size:.2f} {unit}"
        size /= 1024.0
    return f"{size:.2f} TB"


def db_size(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        f = path.with_name(path.name + suffix) if suffix else path
        if f.exists():
            total += f.stat().st_size
    return total


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    )


def count_rows(conn: sqlite3.Connection, table: str) -> int:
    if not table_exists(conn, table):
        return 0
    return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


def page_stats(conn: sqlite3.Connection) -> Tuple[int, int, int]:
    ps = int(conn.execute("PRAGMA page_size").fetchone()[0])
    pc = int(conn.execute("PRAGMA page_count").fetchone()[0])
    fl = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    return ps, pc, fl


def detect_service() -> str:
    if os.name == "nt":
        return ""
    try:
        import subprocess

        out = subprocess.run(
            ["pgrep", "-af", "overstats"], capture_output=True, text=True, timeout=5
        ).stdout
        return "\n".join(
            line for line in (out or "").splitlines() if "db_compact" not in line
        ).strip()
    except Exception:
        return ""


# ---------------------------------------------------------------- 分布表合并

def list_groups(conn: sqlite3.Connection) -> List[Tuple[str, str, int]]:
    rows = conn.execute(
        f'SELECT hero_guid, statmap_name, rank_bucket_key, COUNT(*) AS n FROM "{DIST_TABLE}" '
        "GROUP BY hero_guid, statmap_name, rank_bucket_key"
    ).fetchall()
    return [(str(h), str(s), int(b)) for h, s, b, _ in rows]


def rebuild_distribution(
    conn: sqlite3.Connection,
    precision: str,
    *,
    cap: int = 0,
) -> Tuple[int, int]:
    """把分布表重建成取整后的紧凑表，返回 (合并前行数, 合并后行数)。"""
    expr = PRECISION_SQL[precision]
    before = count_rows(conn, DIST_TABLE)

    conn.execute(f'DROP TABLE IF EXISTS "{DIST_TABLE}_compact"')
    conn.execute(
        f"""CREATE TABLE "{DIST_TABLE}_compact" (
            hero_guid TEXT NOT NULL, statmap_name TEXT NOT NULL,
            rank_bucket_key INTEGER NOT NULL, value REAL NOT NULL, count INTEGER NOT NULL
        )"""
    )

    groups = list_groups(conn)
    total = len(groups)
    print(f"[compact] 共 {total} 个 (英雄,属性,段位) 组，开始合并...")

    started = time.time()
    for index, (hero, stat, bucket) in enumerate(groups, 1):
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                f"""INSERT INTO "{DIST_TABLE}_compact"
                    SELECT hero_guid, statmap_name, rank_bucket_key, {expr} AS v, SUM("count")
                    FROM "{DIST_TABLE}"
                    WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=?
                    GROUP BY v""",
                (hero, stat, bucket),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if index % 500 == 0 or index == total:
            elapsed = time.time() - started
            print(f"[compact]   {index}/{total} 组  已用 {elapsed:.0f}s")

    after = count_rows(conn, f"{DIST_TABLE}_compact")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(f'DROP TABLE "{DIST_TABLE}"')
        conn.execute(f'ALTER TABLE "{DIST_TABLE}_compact" RENAME TO "{DIST_TABLE}"')
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    # 覆盖索引与运行时保持一致
    conn.execute(
        """CREATE INDEX IF NOT EXISTS anonymous_distribution_summary_cover
           ON anonymous_stat_distribution(hero_guid,statmap_name,rank_bucket_key,value,count)"""
    )
    if cap > 0:
        _cap_groups(conn, cap)
    return before, after


def _cap_groups(conn: sqlite3.Connection, cap: int) -> None:
    excess = conn.execute(
        f'SELECT COUNT(*) FROM (SELECT COUNT(*) n FROM "{DIST_TABLE}" '
        "GROUP BY 1,2,3 HAVING n > ?)",
        (cap,),
    ).fetchone()[0]
    if not excess:
        return
    print(f"[compact] 按每组上限 {cap} 再裁剪 {excess} 个组...")
    groups = conn.execute(
        f'SELECT hero_guid, statmap_name, rank_bucket_key, COUNT(*) n FROM "{DIST_TABLE}" '
        "GROUP BY 1,2,3 HAVING COUNT(*) > ?",
        (cap,),
    ).fetchall()
    for hero, stat, bucket, n in groups:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                f'DELETE FROM "{DIST_TABLE}" WHERE rowid IN ('
                f'  SELECT rowid FROM "{DIST_TABLE}"'
                "   WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=?"
                '   ORDER BY "count" ASC, value ASC LIMIT ?)',
                (hero, stat, bucket, int(n) - cap),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


# ---------------------------------------------------------------- 汇总重算

def recompute_summaries(conn: sqlite3.Connection) -> int:
    """分布精度变了，所有汇总都要按新分布重算。"""
    if not table_exists(conn, DIST_TABLE) or not table_exists(conn, SUMMARY_TABLE):
        return 0
    groups = conn.execute(
        f'SELECT DISTINCT hero_guid, statmap_name, rank_bucket_key FROM "{DIST_TABLE}"'
    ).fetchall()
    total = len(groups)
    print(f"[compact] 重算 {total} 个汇总组...")
    now = int(time.time())
    started = time.time()
    done = 0

    # 明细已不存在的汇总先清掉
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f'DELETE FROM "{SUMMARY_TABLE}" WHERE NOT EXISTS ('
            f'  SELECT 1 FROM "{DIST_TABLE}" d'
            f'  WHERE d.hero_guid="{SUMMARY_TABLE}".hero_guid'
            f'    AND d.statmap_name="{SUMMARY_TABLE}".statmap_name'
            f'    AND d.rank_bucket_key="{SUMMARY_TABLE}".rank_bucket_key)'
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    for hero, stat, bucket in groups:
        bucket = int(bucket)
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                f'SELECT SUM("count"), SUM(value * "count") FROM "{DIST_TABLE}" '
                "WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=?",
                (hero, stat, bucket),
            ).fetchone()
            total_weight, weighted = row if row else (None, None)
            if not total_weight:
                conn.execute("COMMIT")
                continue
            count = int(total_weight)
            positions = [(count + 1) // 2, (count + 2) // 2]
            positions.extend(max(1, -(-count * q // 100)) for q in QUANTILES)
            targets = sorted(set(positions))
            selected = {}
            running = 0
            cursor = conn.execute(
                f'SELECT value, "count" FROM "{DIST_TABLE}" '
                "WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=? ORDER BY value",
                (hero, stat, bucket),
            )
            try:
                i = 0
                for value, weight in cursor:
                    running += int(weight or 0)
                    while i < len(targets) and running >= targets[i]:
                        selected[targets[i]] = float(value)
                        i += 1
                    if i == len(targets):
                        break
            finally:
                cursor.close()
            median = (selected[positions[0]] + selected[positions[1]]) / 2
            values = [selected[p] for p in positions[2:]]
            avg = float(weighted or 0) / count
            conn.execute(
                f"""INSERT INTO "{SUMMARY_TABLE}"
                    (hero_guid, statmap_name, rank_bucket_key, sample_count, avg_value,
                     median_value, top20_value, top10_value, top5_value, top2_value,
                     bottom20_value, bottom10_value, bottom5_value, bottom2_value, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(hero_guid, statmap_name, rank_bucket_key) DO UPDATE SET
                     sample_count=excluded.sample_count, avg_value=excluded.avg_value,
                     median_value=excluded.median_value,
                     top20_value=excluded.top20_value, top10_value=excluded.top10_value,
                     top5_value=excluded.top5_value, top2_value=excluded.top2_value,
                     bottom20_value=excluded.bottom20_value,
                     bottom10_value=excluded.bottom10_value,
                     bottom5_value=excluded.bottom5_value,
                     bottom2_value=excluded.bottom2_value, updated_at=excluded.updated_at""",
                (hero, stat, bucket, count, avg, median, *values, now),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        done += 1
        if done % 1000 == 0:
            print(
                f"[compact]   汇总 {done}/{total}  已用 {time.time()-started:.0f}s"
            )
    return done


# ---------------------------------------------------------------- 输出紧凑副本

def vacuum_into(conn: sqlite3.Connection, out_path: Path) -> None:
    if out_path.exists():
        out_path.unlink()
    try:
        # VACUUM INTO 只写目标文件，不需要原库大小的临时空间
        conn.execute("VACUUM INTO ?", (str(out_path),))
    except sqlite3.OperationalError:
        # 低版本 SQLite 不接受绑定参数
        literal = str(out_path).replace("'", "''")
        conn.execute(f"VACUUM INTO '{literal}'")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Overstats 低空间数据库压缩")
    parser.add_argument(
        "--db",
        default=os.environ.get("OVERSTATS_MATCH_STATS_DB", DEFAULT_DB),
        help=f"数据库路径，默认 {DEFAULT_DB}",
    )
    parser.add_argument("--out", help="紧凑副本输出路径，默认 <db>.compact")
    parser.add_argument("--plan", action="store_true", help="只统计，不修改数据库")
    parser.add_argument("--yes", action="store_true", help="跳过确认")
    parser.add_argument(
        "--precision",
        choices=sorted(PRECISION_SQL),
        default="normal",
        help="分箱精度，默认 normal",
    )
    parser.add_argument(
        "--cap", type=int, default=0, help="合并后每组再限制最大行数，0 = 不限制"
    )
    parser.add_argument(
        "--clear-seen", action="store_true", help="清空 anonymous_seen 去重摘要（会失去历史去重）"
    )
    parser.add_argument(
        "--replace",
        action="store_true",
        help="校验通过后自动替换原库（原库改名 .bak，占空间，需自行删除）",
    )
    args = parser.parse_args(argv)

    db_path = Path(args.db).expanduser().resolve()
    out_path = Path(args.out).expanduser().resolve() if args.out else db_path.with_name(
        db_path.name + ".compact"
    )
    if not db_path.exists():
        print(f"[compact] 数据库不存在: {db_path}", file=sys.stderr)
        return 2

    print(f"[compact] 数据库: {db_path}")
    print(f"[compact] 输出:   {out_path}")
    print(f"[compact] 当前大小: {human(db_size(db_path))}")
    free = shutil.disk_usage(db_path.parent).free
    print(f"[compact] 磁盘剩余: {human(free)}")

    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        # --plan 只读：不要切换 journal_mode，那会持久化修改数据库
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]

        ps, pc, fl = page_stats(conn)
        print(
            f"[compact] 页数 {pc:,} | 空闲页 {fl:,} | "
            f"有效数据 {human((pc-fl)*ps)}"
        )

        dist_rows = count_rows(conn, DIST_TABLE)
        seen_rows = count_rows(conn, SEEN_TABLE)
        print(f"[compact] {DIST_TABLE}: {dist_rows:,} 行")
        print(f"[compact] {SEEN_TABLE}: {seen_rows:,} 行 (~{human(seen_rows * 40)})")

        if args.plan:
            print("[compact] 统计中（大库可能需要 1~2 分钟）...")
            started = time.time()
            groups = conn.execute(
                f'SELECT COUNT(*) FROM (SELECT 1 FROM "{DIST_TABLE}" '
                "GROUP BY hero_guid, statmap_name, rank_bucket_key)"
            ).fetchone()[0]
            print(f"[compact] 分布组数: {groups:,}  ({time.time()-started:.0f}s)")

            expr = PRECISION_SQL[args.precision]
            top = conn.execute(
                f'SELECT hero_guid, statmap_name, rank_bucket_key, COUNT(*) n FROM "{DIST_TABLE}" '
                "GROUP BY 1,2,3 ORDER BY n DESC LIMIT 30"
            ).fetchall()
            before_sum = sum(int(row[3]) for row in top) or 1
            after_sum = 0
            for hero, stat, bucket, _ in top:
                after_sum += conn.execute(
                    f'SELECT COUNT(DISTINCT {expr}) FROM "{DIST_TABLE}" '
                    "WHERE hero_guid=? AND statmap_name=? AND rank_bucket_key=?",
                    (hero, stat, int(bucket)),
                ).fetchone()[0]
            ratio = before_sum / max(after_sum, 1)
            est_rows = int(dist_rows / ratio)
            est_bytes = (
                est_rows * 110
                + seen_rows * 48
                + count_rows(conn, SUMMARY_TABLE) * 160
            )
            print(f"[compact] 最大 30 组压缩比: {ratio:.1f}x")
            print(
                f"[compact] 预计合并后 dist ≈ {est_rows:,} 行，"
                f"最终库约 {human(est_bytes)}（含 seen）"
            )
            print("[compact] --plan 结束，未修改数据库")
            return 0

        if not args.yes:
            answer = input("确认执行? 输入 yes 继续: ").strip().lower()
            if answer not in {"yes", "y"}:
                print("[compact] 已取消")
                return 1

        service = detect_service()
        if service:
            print(
                "[compact] 警告：检测到 overstats 进程，压缩期间会锁库：\n"
                f"{service}\n  建议先停服务再执行。"
            )

        # 关闭 WAL：删除阶段不写满 WAL，合并排序放内存避免临时文件吃磁盘
        try:
            conn.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.OperationalError as exc:
            print(
                f"[compact] 无法切换到 delete 日志模式（{exc}），请先停止服务再执行。",
                file=sys.stderr,
            )
            return 4
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-65536")
        print(f"[compact] journal_mode {mode} -> delete，temp_store=memory")

        before, after = rebuild_distribution(conn, args.precision, cap=args.cap)
        print(
            f"[compact] 分布合并完成: {before:,} -> {after:,} 行 "
            f"(压缩 {before/max(after,1):.1f}x)"
        )

        if args.clear_seen:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(f'DELETE FROM "{SEEN_TABLE}"')
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            print(f"[compact] 已清空 {SEEN_TABLE}")

        recompute_summaries(conn)

        # 预估最终大小，空间不足时提前告知，避免 VACUUM INTO 写一半失败
        new_dist = count_rows(conn, DIST_TABLE)
        new_seen = count_rows(conn, SEEN_TABLE)
        estimate = new_seen * 48 + new_dist * 96 + count_rows(conn, SUMMARY_TABLE) * 160
        free_now = shutil.disk_usage(db_path.parent).free
        print(
            f"[compact] 合并后 dist={new_dist:,} seen={new_seen:,} "
            f"| 预估最终约 {human(estimate)}，磁盘剩余 {human(free_now)}"
        )
        if free_now < estimate * 1.2:
            print(
                "[compact] 空间不足：请加 --clear-seen 或调小 --cap 后重试。",
                file=sys.stderr,
            )
            return 5

        # VACUUM INTO 只需要「最终库大小」的空间
        print(f"[compact] 输出紧凑副本到 {out_path} ...")
        started = time.time()
        vacuum_into(conn, out_path)
        print(
            f"[compact] 输出完成 {human(out_path.stat().st_size)} "
            f"({time.time()-started:.0f}s)"
        )

        # 校验副本
        check = sqlite3.connect(str(out_path))
        try:
            ok = check.execute("PRAGMA integrity_check").fetchone()[0]
            new_dist = check.execute(f'SELECT COUNT(*) FROM "{DIST_TABLE}"').fetchone()[0]
            new_seen = check.execute(f'SELECT COUNT(*) FROM "{SEEN_TABLE}"').fetchone()[0]
        finally:
            check.close()
        print(f"[compact] 副本校验: {ok} | dist={new_dist:,} seen={new_seen:,}")
        if ok != "ok":
            print("[compact] 校验失败，保留原库不动", file=sys.stderr)
            return 3
    finally:
        conn.close()

    if not args.replace:
        print(f"[compact] 紧凑副本已生成: {out_path} ({human(db_size(out_path))})")
        print("[compact] 原库未修改。确认副本数据无误后，停服执行:")
        print(f"  mv {db_path} {db_path}.bak")
        print(f"  mv {out_path} {db_path}")
        print(f"  # 重启服务确认正常后: rm -f {db_path}.bak")
        return 0

    # 替换原库：先备份原文件，再原子替换
    backup = db_path.with_name(db_path.name + ".bak")
    if backup.exists():
        backup.unlink()
    os.replace(db_path, backup)
    for suffix in ("-wal", "-shm"):
        stale = db_path.with_name(db_path.name + suffix)
        if stale.exists():
            stale.unlink()
    os.replace(out_path, db_path)

    final = sqlite3.connect(str(db_path))
    try:
        final.execute("PRAGMA journal_mode=WAL")
        final.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        final.close()

    print(f"[compact] 完成: {human(db_size(backup))} -> {human(db_size(db_path))}")
    print(f"[compact] 原库已保留为 {backup}")
    print("[compact] 确认服务正常后可执行: rm -f " + str(backup))
    return 0


if __name__ == "__main__":
    sys.exit(main())
