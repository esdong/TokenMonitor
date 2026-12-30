"""调度策略到期提醒：读取 litellm-deploy 写出的 JSON 快照。

`order_scheduler.py` 每次运行都会原子写出 `order_schedule_state.json`，
其中每个带 `expires_at` 的策略都有 `active` / `expired` 标记。这里只做两件事：

1. 把已经到期的策略转成 TokenMonitor 顶部通知栏能消费的告警条目；
2. 路径来自配置（`order_schedule_state`）或环境变量，默认定位同级的
   `litellm-deploy/order_schedule_state.json`。

不解析 YAML：TokenMonitor 的运行环境没有 PyYAML，而且调度器才是策略的
唯一权威，读取它产出的快照可以避免两边对时间/时区的理解出现偏差。
"""
import json
import os
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "..", "litellm-deploy", "order_schedule_state.json")
ENV_VAR = "LITELLM_ORDER_SCHEDULE_STATE"


def resolve_state_path(cfg=None, path=None):
    """确定状态文件路径：显式参数 > 配置 > 环境变量 > 默认同级路径。"""
    raw = path
    if raw in (None, ""):
        raw = (cfg or {}).get("order_schedule_state")
    if raw in (None, ""):
        raw = os.environ.get(ENV_VAR)
    if raw in (None, ""):
        raw = DEFAULT_STATE_PATH
    raw = os.path.expanduser(str(raw))
    if not os.path.isabs(raw):
        raw = os.path.join(BASE_DIR, raw)
    return os.path.normpath(raw)


def load_state(cfg=None, path=None):
    """读取快照；文件缺失/损坏时返回空字典（监控不能因此报错）。"""
    target = resolve_state_path(cfg, path)
    try:
        with open(target, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def expired_alerts(cfg=None, path=None, now_ms=None):
    """把已到期的调度策略转成告警条目（按截止时间从早到晚）。

    告警 `id` 稳定为 `order-schedule:<policy>:expired`，重复构建状态时前端
    不会反复弹桌面通知；策略续期或从 YAML 删除后，下一次快照就不再包含它，
    通知栏条目自然消失。
    """
    state = load_state(cfg, path)
    alerts = []
    for policy in state.get("policies") or []:
        if not isinstance(policy, dict):
            continue
        expired = policy.get("expired")
        if expired is None:
            expired = not policy.get("active", True)
        if not expired:
            continue
        pid = str(policy.get("id") or "").strip()
        if not pid:
            continue
        description = str(policy.get("description") or pid)
        expires_label = str(
            policy.get("expires_at_label")
            or policy.get("expires_at")
            or "未知时间"
        )
        try:
            ts = int(policy.get("expires_at_ms") or 0)
        except (TypeError, ValueError):
            ts = 0
        if ts <= 0:
            ts = int(now_ms or time.time() * 1000)
        alerts.append({
            "id": f"order-schedule:{pid}:expired",
            "instanceId": "order-schedule",
            "instanceName": "调度策略",
            "key": f"order-schedule:{pid}",
            "level": "warn",
            "label": "调度到期",
            "message": (
                f"调度策略「{description}」已于 {expires_label} 到期，"
                "已停止应用；请确认是否续期"
                "（修改 order_schedule.yaml 的 expires_at，或删除该策略）"
            ),
            "ts": ts,
        })
    alerts.sort(key=lambda item: item["ts"])
    return alerts
