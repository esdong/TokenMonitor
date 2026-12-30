"""报表：按日聚合的写入与读取（与余额/账单分域）。"""
import csv
import datetime as dt
import io
import json
import sys

from sources import now_ms
from tm.store import MAX_RETENTION_DAYS
from tm.registry import ADAPTERS

# 报表按「天 × 单位」取值；LIMIT 必须按天，而不是按行（旧实现用 LIMIT days 会截掉多 unit 来源的半天）
REPORT_REFRESH_DAYS = 14
BALANCE_TYPES = ("deepseek", "volc_api", "minimax_provider")


def refresh_reports(store, cfg, days=REPORT_REFRESH_DAYS):
    """向各来源拉取官方按日报表并入库；单个来源失败不影响其它来源。"""
    now = now_ms()
    for inst in cfg["instances"]:
        if not inst.get("enabled", True):
            continue
        adapter = ADAPTERS.get(inst["type"])
        fetch_report = getattr(adapter, "fetch_report", None)
        if not callable(fetch_report):
            continue
        try:
            report = fetch_report(inst, days=days)
        except Exception as exc:  # noqa: BLE001 - 单源失败不拖累整轮
            print(f"[report:{inst['id']}] {exc}", file=sys.stderr)
            continue
        for date_str, models in (report or {}).items():
            total = sum(models.values())
            store.exec(
                """INSERT INTO report_daily(instance_id, date, unit, usage, est, models, updated)
                   VALUES(?,?,?,?,0,?,?)
                   ON CONFLICT(instance_id, date, unit)
                   DO UPDATE SET usage=excluded.usage, models=excluded.models,
                                 updated=excluded.updated""",
                (inst["id"], date_str, "Tokens", total,
                 json.dumps(models, ensure_ascii=False), now))


def _parse_date(value):
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def balance_spend(store, iid, days):
    """按日余额变化：正增量=消耗、负增量=充值；首日用当日 first。只用日聚合表，O(天数)。"""
    days = max(1, min(int(days), MAX_RETENTION_DAYS))
    cutoff = dt.date.today() - dt.timedelta(days=days - 1)
    prev_cutoff = cutoff - dt.timedelta(days=3)
    rows = store.query(
        "SELECT date, label, first_amount, last_amount FROM balance_daily "
        "WHERE instance_id=? AND date>=? ORDER BY date", (iid, prev_cutoff.isoformat()))
    by_label = {}
    for row in rows:
        by_label.setdefault(row["label"], []).append(row)
    entries = []
    for label, seq in by_label.items():
        for index, row in enumerate(seq):
            day = _parse_date(row["date"])
            if day is None or day < cutoff:
                continue
            base = seq[index - 1]["last_amount"] if index > 0 else row["first_amount"]
            if base is None or row["last_amount"] is None:
                continue
            delta = base - row["last_amount"]
            if abs(delta) <= 1e-6:
                continue
            if delta > 0:
                entries.append({"date": row["date"], "unit": f"{label}消耗",
                                "usage": round(delta, 2), "estimated": True,
                                "kind": "spend", "models": {}})
            else:
                # 充值/退款：显式展示，不再静默丢弃
                entries.append({"date": row["date"], "unit": f"{label}充值",
                                "usage": round(-delta, 2), "estimated": True,
                                "kind": "topup", "models": {}})
    return entries


def build_report(store, cfg, days=14):
    days = max(1, min(int(days), MAX_RETENTION_DAYS))
    cutoff = (dt.date.today() - dt.timedelta(days=days - 1)).isoformat()
    out = {}
    for inst in cfg["instances"]:
        iid, itype = inst["id"], inst["type"]
        entries = []
        if itype not in BALANCE_TYPES:
            # 按天过滤而不是 LIMIT 行数；同一天多 unit 各有自己的行
            rows = store.query(
                "SELECT date, unit, usage, est, models FROM report_daily "
                "WHERE instance_id=? AND date>=? ORDER BY date DESC, unit",
                (iid, cutoff))
            entries = [{"date": r["date"], "unit": r["unit"], "usage": r["usage"],
                        "estimated": bool(r["est"]),
                        "models": json.loads(r["models"] or "{}")} for r in rows]
        if itype in BALANCE_TYPES:
            entries += balance_spend(store, iid, days)
        if entries:
            out[iid] = {"name": inst["name"], "type": itype, "entries": entries}
    return out


def export_csv(store, cfg):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["instance_id", "instance_name", "date", "unit", "usage", "estimated"])
    for inst in cfg["instances"]:
        rows = store.query(
            "SELECT date, unit, usage, est FROM report_daily WHERE instance_id=? "
            "ORDER BY date", (inst["id"],))
        for row in rows:
            writer.writerow([inst["id"], inst["name"], row["date"], row["unit"],
                             row["usage"], bool(row["est"])])
        for entry in balance_spend(store, inst["id"], MAX_RETENTION_DAYS):
            writer.writerow([inst["id"], inst["name"], entry["date"], entry["unit"],
                             entry["usage"], True])
    return buf.getvalue()
