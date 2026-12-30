#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TokenMonitor — 多来源 token 消耗/额度监控服务（入口）。

放在这里的只有：命令行、进程启动、把各层接起来。
- 配置与迁移 → tm/config.py
- SQLite 存储与保留期 → tm/store.py
- 轮询调度与状态构建 → tm/scheduler.py
- 预警引擎（异步推送） → tm/alerts.py
- 报表聚合 → tm/report.py
- HTTP 路由与静态文件 → tm/web.py

启动：python server.py 后访问 http://127.0.0.1:8788
"""
import argparse
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from http.server import ThreadingHTTPServer  # noqa: E402

from tm import config as cfgmod  # noqa: E402
from tm import browser_cookies  # noqa: E402
from tm.bridge_supervisor import BridgeSupervisor  # noqa: E402
from tm.quota_feed_exporter import QuotaFeedExporter  # noqa: E402
from tm.quota_scrape import DailyQuotaScraper  # noqa: E402
from tm.qianwen_scrape import QianwenPlanScraper  # noqa: E402
from tm.scnet_scrape import ScnetConsoleScraper  # noqa: E402
from tm.scheduler import Monitor  # noqa: E402
from tm.store import Store  # noqa: E402
from tm.web import Handler, run_test  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="TokenMonitor 服务")
    parser.add_argument("--test", nargs="?", const="all", default=None,
                        help="测试来源: all 或实例 id，打印原始响应后退出")
    parser.add_argument("--probe", metavar="INSTANCE",
                        help="对支持真实推理的来源执行一次手动探测后退出")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args()

    config = cfgmod.load_config()
    store = Store()
    monitor = Monitor(config, store)

    if args.probe:
        inst = next((item for item in config["instances"]
                     if item["id"] == args.probe), None)
        if inst is None:
            print(f"找不到实例: {args.probe}", file=sys.stderr)
            return 1
        result = monitor.poll_instance(inst, probe=True)
        out = {key: value for key, value in result.to_dict().items() if key != "raw"}
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if result.ok else 1

    if args.test:
        ids = [inst["id"] for inst in config["instances"]]
        if args.test != "all":
            ids = [args.test]
        for iid in ids:
            inst = next((item for item in config["instances"] if item["id"] == iid), None)
            if inst is None:
                print(f"== {iid}: 找不到该实例 ==")
                continue
            print(f"== {inst['name']} ({inst['type']}) ==")
            result = run_test(config, instance_id=iid)
            out = {key: value for key, value in result.items() if key != "raw"}
            print(json.dumps(out, ensure_ascii=False, indent=2))
            if result.get("raw"):
                print("raw:", json.dumps(result["raw"], ensure_ascii=False)[:1200])
        return

    bind = str(config.get("bind") or "127.0.0.1")
    port = args.port or int(config.get("port", 8788))
    Handler.monitor = monitor
    Handler.config = config
    monitor.start()
    scraper = None
    if (config.get("quota_scrape") or {}).get("enabled", True):
        scraper = DailyQuotaScraper(monitor)
        scraper.start()
    qianwen_scraper = None
    if (config.get("qianwen_scrape") or {}).get("enabled", True):
        qianwen_scraper = QianwenPlanScraper(monitor)
        qianwen_scraper.start()
    scnet_scraper = None
    if (config.get("scnet_scrape") or {}).get("enabled", True):
        scnet_scraper = ScnetConsoleScraper(monitor)
        scnet_scraper.start()
    # WebBridge 看护：daemon 掉线自动拉起，扩展掉线只记录（不能替用户点浏览器）
    bridge_supervisor = None
    if (config.get("bridge_supervisor") or {}).get("enabled", True):
        bridge_supervisor = BridgeSupervisor(monitor)
        bridge_supervisor.start()
    # 启动后扫一遍历次采集遗留的后台标签（火山/千问/SCNet 控制台页），只关非 active
    browser_cookies.start_orphan_sweeper()
    # 配额快照导出：给 LiteLLM 网关的 quota_manager --feed 消费（只读，不改网关）
    quota_feed_exporter = None
    if (config.get("quota_feed") or {}).get("enabled", True):
        quota_feed_exporter = QuotaFeedExporter(
            monitor, config,
            interval_s=int((config.get("quota_feed") or {}).get("interval_s") or 60),
            path=(config.get("quota_feed") or {}).get("path") or None,
        )
        quota_feed_exporter.start()
    server = ThreadingHTTPServer((bind, port), Handler)
    local = "127.0.0.1" if bind in ("0.0.0.0", "::") else bind
    print(f"TokenMonitor 已启动: http://{local}:{port}  (监听 {bind}，Ctrl+C 停止)")
    if bind not in ("127.0.0.1", "::1"):
        print("局域网可访问；当前为本地单人使用设计，未启用鉴权。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        monitor.stop()
        if scraper is not None:
            scraper.stop()
        if qianwen_scraper is not None:
            qianwen_scraper.stop()
        if scnet_scraper is not None:
            scnet_scraper.stop()
        if bridge_supervisor is not None:
            bridge_supervisor.stop()
        if quota_feed_exporter is not None:
            quota_feed_exporter.stop()
        print("已停止")


if __name__ == "__main__":
    main()
