"""配额快照导出线程：定期把 monitor.states 写成 data/quota_feed.json。

为什么要有这个线程
------------------
LiteLLM 网关的 `quota_manager.py --feed` 以**文件**为数据源（而不是 HTTP 调用），
原因有两条：

1. 网关侧不引入对 TokenMonitor 服务的运行时依赖 —— 网关必须在监控服务没起来时
   仍能正常路由（只是不做配额封禁）。
2. 避免"网关去拉监控 HTTP 接口"形成新的跨进程耦合与鉴权面。

因此由 TokenMonitor 侧主动写文件，网关侧只读。写文件是幂等的、原子替换的，
消费方随时可以安全读取。

节奏：每 60 秒一次。探测周期本身是 120~300 秒，导出更频繁没有意义；
但也不能太慢 —— 网关的封禁决策要尽快反映上游耗尽。
"""
import os
import sys
import threading

from tm.quota_feed import write_feed

EXPORT_INTERVAL_S = 60


class QuotaFeedExporter:
    """后台线程：定期导出配额快照。失败只记日志，永不影响主服务。"""

    def __init__(self, monitor, config=None, interval_s=EXPORT_INTERVAL_S, path=None):
        self.monitor = monitor
        self.config = config if config is not None else getattr(monitor, "cfg", {})
        self.interval_s = interval_s
        self.path = path
        self.stop_flag = threading.Event()
        self.thread = None
        self.last_error = None
        self.last_written_at = None

    def export_once(self):
        try:
            payload = write_feed(self.monitor, self.config, self.path)
            self.last_error = None
            self.last_written_at = payload.get("generatedAt")
            return payload
        except Exception as exc:  # noqa: BLE001 - 导出失败绝不能拖垮监控服务
            self.last_error = str(exc)
            print(f"[quota_feed] 导出失败: {exc}", file=sys.stderr)
            return None

    def _loop(self):
        while not self.stop_flag.is_set():
            self.export_once()
            self.stop_flag.wait(self.interval_s)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_flag.clear()
        self.thread = threading.Thread(target=self._loop, name="quota-feed", daemon=True)
        self.thread.start()
        print(f"[quota_feed] 配额导出已启动: {os.path.basename(self.path or 'data/quota_feed.json')}")

    def stop(self):
        self.stop_flag.set()
