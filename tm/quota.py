"""控制台抓取的 quota 余额缓存（火山等未开放 API 的资金类型）。"""
import json
import os
import threading

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUOTA_PATH = os.path.join(BASE_DIR, "data", "quota.json")
_WRITE_LOCK = threading.Lock()


def load_quota():
    """最后一次成功抓取的值 + 时间；失败返回 None。"""
    try:
        with open(QUOTA_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and data.get("amount") is not None:
            return data
    except (OSError, ValueError):
        pass
    return None


def save_quota(data):
    """原子写入：先写同目录临时文件再 os.replace，避免并发读到半截 JSON。"""
    os.makedirs(os.path.dirname(QUOTA_PATH), exist_ok=True)
    with _WRITE_LOCK:
        tmp = QUOTA_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, QUOTA_PATH)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return data
