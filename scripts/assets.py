"""前端资源版本与 legacy 构建的唯一入口。

规则：
- 版本号 = sha256(app.js + style.css + boot.js) 的前 12 位十六进制；
- 同步写入 web/index.html 的 style.css?v= 与 boot.js?v=；
- 用 esbuild 重建 web/app.legacy.js，并在 banner 里写入 app.js 的 sha256，
  测试据此判断 legacy 是否与 app.js 同步（避免 iPad 上继续跑旧逻辑）。

用法：
    python scripts/assets.py          # 写入版本并重建 legacy
    python scripts/assets.py --check  # 只检查，不一致时退出码 1
"""
import argparse
import hashlib
import pathlib
import re
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
WEB = ROOT / "web"
INDEX = WEB / "index.html"
LEGACY = WEB / "app.legacy.js"
SOURCES = ("app.js", "style.css", "boot.js")
VERSION_RE = re.compile(r"\?v=[0-9a-f]+")


def source_hash() -> str:
    digest = hashlib.sha256()
    for name in SOURCES:
        digest.update((WEB / name).read_bytes())
    return digest.hexdigest()[:12]


def app_hash() -> str:
    return hashlib.sha256((WEB / "app.js").read_bytes()).hexdigest()


def index_version() -> str | None:
    match = re.search(r"(?:style\.css|boot\.js)\?v=([0-9a-f]+)", INDEX.read_text(encoding="utf-8"))
    return match.group(1) if match else None


def write_version(version: str) -> bool:
    text = INDEX.read_text(encoding="utf-8")
    updated = VERSION_RE.sub(f"?v={version}", text)
    if updated == text:
        return False
    INDEX.write_text(updated, encoding="utf-8")
    return True


def build_legacy(version: str) -> None:
    banner = f"/*! TokenMonitor legacy build v={version} appSha256={app_hash()} */"
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    if not npx:
        raise RuntimeError("找不到 npx，无法重建 app.legacy.js")
    subprocess.run(
        [npx, "--yes", "esbuild@0.21.5", "web/app.js",
         "--target=safari12", "--format=iife", "--banner:js=" + banner,
         "--outfile=web/app.legacy.js"],
        cwd=ROOT, check=True)


def legacy_matches() -> bool:
    try:
        head = LEGACY.read_text(encoding="utf-8")[:300]
    except OSError:
        return False
    return f"appSha256={app_hash()}" in head


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    version = source_hash()
    stale = index_version() != version
    if args.check:
        problems = []
        if stale:
            problems.append(f"index.html version {index_version()} != {version}")
        if not legacy_matches():
            problems.append("app.legacy.js 与 app.js 不同步")
        for problem in problems:
            print(problem, file=sys.stderr)
        return 1 if problems else 0
    if stale:
        write_version(version)
        print(f"index.html -> ?v={version}")
    if not legacy_matches():
        build_legacy(version)
        print("app.legacy.js rebuilt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
