# -*- coding: utf-8 -*-
"""WebBridge 守护进程看护：daemon 或浏览器扩展掉线时自动恢复。

背景（2026-12-04 实测）：登录态采集依赖本机 Kimi WebBridge daemon
（127.0.0.1:10086）+ 浏览器扩展。daemon 进程可能退出（例如用户注销/重启后
未被拉起），扩展也会在浏览器休眠、升级、崩溃后断开 ws 连接。两种情况都会让
"同步登录态"失败——但日常取数已改为 Cookie 直连，不再依赖它们。

因此这里做一个独立的看护线程：
- 每 CHECK_S 秒探测 `GET /status`；
- daemon 端口不通 → 用 `kimi-webbridge start` 拉起（可执行文件位置固定）；
- daemon 在但 `extension_connected=false` → 不能自动点浏览器，只记录状态；
  等扩展自己重连（Chrome/Edge 每次唤醒都会重连），并在恢复后写回时间。
- `running=true` 但扩展长期不回来、且 start 反复无效时，升级为一次 `restart`
  （处理"进程假活/ws 槽位卡住"），restart 同样受冷却与退避限制。

设计约束：
- 只读探测 + `start`（必要时一次 `restart`），绝不 `uninstall`；
- 失败不重试风暴：连续失败时指数退避到 MAX_BACKOFF_S；
- 全部异常吞掉并写 stderr，不能影响主服务（规则：抓取类失败不能影响轮询）。
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

BRIDGE_STATUS = "http://127.0.0.1:10086/status"
CHECK_S = 60                    # 探测间隔
PROBE_TIMEOUT_S = 5
MAX_BACKOFF_S = 15 * 60         # 连续启动失败时的最大退避
START_COOLDOWN_S = 120          # 两次 `start` 之间的最小间隔（避免守护进程反复拉起）
EXT_ESCALATE_MS = 10 * 60_000   # 扩展持续未连超过此时长 → 升级为 restart

# 可执行文件候选（Kimi WebBridge 安装位置固定；PATH 里也尝试一次）
BINARY_CANDIDATES = (
    os.path.expanduser(r"~\.kimi-webbridge\bin\kimi-webbridge.exe"),
    os.path.expanduser(r"~\.kimi-webbridge\bin\kimi-webbridge"),
)


def bridge_status(timeout=PROBE_TIMEOUT_S):
    """读 daemon 状态；端口不通返回 None（区分"daemon 不在"与"扩展未连"）。"""
    try:
        with urllib.request.urlopen(BRIDGE_STATUS, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return payload if isinstance(payload, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _binary():
    for path in BINARY_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def _run_binary(command):
    """执行 kimi-webbridge <command>；返回 (ok, message)。"""
    binary = _binary()
    if not binary:
        return False, "未找到 kimi-webbridge 可执行文件（~/.kimi-webbridge/bin/）"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [binary, command], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30, check=False, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{command} 执行失败: {exc}"
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()
    if completed.returncode != 0:
        return False, f"{command} 返回 {completed.returncode}: {output[:200]}"
    return True, output[:200]


def _start_daemon():
    """执行 `kimi-webbridge start`；返回 (ok, message)。"""
    return _run_binary("start")


def _restart_daemon():
    """执行 `kimi-webbridge restart`（start 多次无效时升级为重启，处理进程假活）。"""
    return _run_binary("restart")


class BridgeSupervisor(threading.Thread):
    """每 CHECK_S 秒探测 WebBridge；daemon 掉线时自动 `start`。"""

    def __init__(self, monitor=None):
        super().__init__(name="bridge-supervisor", daemon=True)
        self.monitor = monitor
        self.stop_flag = threading.Event()
        self.last_start_ms = 0
        self.extension_since_ms = 0
        self.failures = 0
        self.last_state = None
        self.recoveries = 0

    def stop(self):
        self.stop_flag.set()

    def state(self):
        """看护状态快照（供诊断/运维查看，不参与卡片渲染）。"""
        return {"lastState": self.last_state, "recoveries": self.recoveries,
                "failures": self.failures}

    def _probe(self):
        status = bridge_status()
        if status is None:
            return "down", None
        if not status.get("running"):
            return "down", status
        if not status.get("extension_connected"):
            return "no_extension", status
        return "ok", status

    def check_once(self):
        """探测一次并按需拉起 daemon；返回 (state, action)。"""
        state, status = self._probe()
        previous = self.last_state
        self.last_state = state
        if state == "ok":
            if previous in ("down", "no_extension"):
                self.recoveries += 1
                print("[bridge] WebBridge 已恢复（daemon + 扩展均在线）", file=sys.stderr)
            self.failures = 0
            return state, None
        if state == "no_extension":
            # daemon 正常、只是扩展未连：多数情况等浏览器自己重连即可。
            # 但若长时间（EXT_ESCALATE_MS）都回不来，说明可能是 ws 槽位卡死或
            # 进程假活 —— 此时升级为一次 restart（受同一冷却窗口约束）。
            now = int(time.time() * 1000)
            if previous != "no_extension" or not self.extension_since_ms:
                self.extension_since_ms = now
            if (now - self.extension_since_ms >= EXT_ESCALATE_MS
                    and now - self.last_start_ms >= START_COOLDOWN_S * 1000):
                self.last_start_ms = now
                ok, message = _restart_daemon()
                self.extension_since_ms = now
                if ok:
                    print(f"[bridge] 扩展长时间未连，已重启 daemon: {message}",
                          file=sys.stderr)
                    return state, "restarted"
                self.failures += 1
                print(f"[bridge] 重启 daemon 失败: {message}", file=sys.stderr)
                return state, "restart_failed"
            return state, None
        # daemon 不在：限速拉起
        now = int(time.time() * 1000)
        if now - self.last_start_ms < START_COOLDOWN_S * 1000:
            return state, None
        self.last_start_ms = now
        self.extension_since_ms = 0
        ok, message = _start_daemon()
        if ok:
            print(f"[bridge] 已尝试拉起 WebBridge daemon: {message}", file=sys.stderr)
        else:
            self.failures += 1
            print(f"[bridge] {message}", file=sys.stderr)
        return state, ("started" if ok else "start_failed")

    def run(self):
        # 启动后先等主服务就绪，避免和首轮轮询抢资源
        if self.stop_flag.wait(90):
            return
        backoff_s = CHECK_S
        while not self.stop_flag.is_set():
            try:
                state, _action = self.check_once()
                backoff_s = CHECK_S if state == "ok" else min(
                    MAX_BACKOFF_S, max(CHECK_S, backoff_s * 2))
            except Exception as exc:  # noqa: BLE001 看护线程不能因异常退出
                print(f"[bridge] 检查异常: {exc}", file=sys.stderr)
                backoff_s = min(MAX_BACKOFF_S, max(CHECK_S, backoff_s * 2))
            self.stop_flag.wait(backoff_s)