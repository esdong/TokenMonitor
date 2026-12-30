"""SQLite 存储：快照 / 心跳 / 活动 / 派生日聚合。单连接 + 互斥锁。

保留期统一在这里定义，README 与代码同源（最长不超过 30 天，更久的历史没有消费方）。
"""
import datetime as dt
import os
import sqlite3
import sys
import threading

from sources import now_ms

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "monitor.db")

MAX_RETENTION_DAYS = 30
# 原始快照只服务「近 3 小时燃速」与「活动检测」，7 天足够；派生表服务报表，保留 30 天
RETENTION_DAYS = {
    "snapshots": 7,
    "heartbeats": 7,
    "activity": 30,
    "report_daily": 30,
    "balance_daily": 30,
}

# 入库瘦身：快照表只保留会被读回的字段（趋势/燃速/活动检测/lastActivityAt），
# raw/rawText 等只写字段禁止落库。内存 states 不受影响。
SNAPSHOT_KEEP = ("windows", "balances", "usages", "status", "ok", "fetchedAt")


def slim_payload(payload):
    slim = {k: payload.get(k) for k in SNAPSHOT_KEEP if k in payload}
    la = (payload.get("extras") or {}).get("lastActivityAt")
    if la:
        slim["extras"] = {"lastActivityAt": la}
    return slim


class Store:
    """SQLite 封装：单连接 + 互斥锁（所有读写都走同一把锁，避免调度与状态构建互相踩）。"""

    db_path = DB_PATH

    def __init__(self, path=None, *, autovacuum=True):
        self.path = path or self.db_path
        if self.path != ":memory:":
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA wal_autocheckpoint=1000")
        self._conn.execute("PRAGMA journal_size_limit=67108864")
        if autovacuum:
            av = self._conn.execute("PRAGMA auto_vacuum").fetchone()[0]
            if av != 2:
                self._conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                self._conn.execute("VACUUM")
        self._lock = threading.RLock()
        self._last_cleanup = 0
        self._init_schema()

    def _init_schema(self):
        with self._lock, self._conn:
            c = self._conn
            c.execute("""CREATE TABLE IF NOT EXISTS snapshots(
                         instance_id TEXT, ts INTEGER, payload TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS heartbeats(
                         instance_id TEXT, ts INTEGER, ok INTEGER,
                         latency_ms INTEGER, error TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS activity(
                         id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER,
                         instance_id TEXT, kind TEXT, detail TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS report_daily(
                         instance_id TEXT, date TEXT, unit TEXT, usage REAL,
                         est INTEGER, models TEXT, updated INTEGER,
                         PRIMARY KEY(instance_id, date, unit))""")
            c.execute("""CREATE TABLE IF NOT EXISTS exhaustions(
                         instance_id TEXT PRIMARY KEY, ts INTEGER, day TEXT,
                         day_tokens REAL, peak_tokens REAL, peak_day TEXT, source TEXT)""")
            c.execute("""CREATE TABLE IF NOT EXISTS balance_daily(
                         instance_id TEXT, date TEXT, label TEXT,
                         first_amount REAL, last_amount REAL,
                         first_ts INTEGER, last_ts INTEGER,
                         PRIMARY KEY(instance_id, date, label))""")
            for table in ("snapshots", "heartbeats", "activity"):
                c.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_ts ON {table}(ts)")
                c.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_instance_ts ON {table}(instance_id, ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_report_daily_instance_date ON report_daily(instance_id, date)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_balance_daily_instance_date ON balance_daily(instance_id, date)")
            # official_bills 从未写入（死表），存在且为空时直接删掉
            c.execute("DROP TABLE IF EXISTS official_bills")
        self._last_cleanup = 0

    def exec(self, sql, args=()):
        with self._lock, self._conn:
            return self._conn.execute(sql, args)

    def query(self, sql, args=()):
        with self._lock:
            cur = self._conn.execute(sql, args)
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]

    def cleanup(self, force=False):
        """按 RETENTION_DAYS 清理并截断 WAL。一小时最多执行一次。"""
        now = now_ms()
        if not force and now - self._last_cleanup < 3600_000:
            return
        self._last_cleanup = now
        day = 86_400_000
        today = dt.date.today()
        with self._lock:
            # 删除必须在事务里；VACUUM/checkpoint 必须在事务外，否则报 "database table is locked"
            with self._conn:
                for table in ("snapshots", "heartbeats", "activity"):
                    days = RETENTION_DAYS[table]
                    self._conn.execute(f"DELETE FROM {table} WHERE ts < ?", (now - days * day,))
                for table in ("report_daily", "balance_daily"):
                    cutoff = (today - dt.timedelta(days=RETENTION_DAYS[table] - 1)).isoformat()
                    self._conn.execute(f"DELETE FROM {table} WHERE date < ?", (cutoff,))
            for pragma in ("PRAGMA incremental_vacuum(400)", "PRAGMA wal_checkpoint(TRUNCATE)"):
                try:
                    self._conn.execute(pragma)
                except sqlite3.Error as exc:   # 其它进程正在读写时跳过，下一轮再试
                    print(f"[store] {pragma}: {exc}", file=sys.stderr)
