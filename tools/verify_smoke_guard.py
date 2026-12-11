# verify_smoke_guard.py - 烟感降频守夜人自动化校验（Python/JS 语法 + pytest + 可选公网 HTTPS 验活）

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def check_python():
    files = []
    for d in ("micropython/smoke_guard", "tests"):
        full = os.path.join(ROOT_DIR, d)
        for fn in sorted(os.listdir(full)):
            if fn.endswith(".py"):
                files.append(os.path.join(full, fn))
    for fn in (
        "server/smoke_guard_engine.py",
        "server/smoke_guard_server.py",
        "server/simulate_smoke_guard.py",
        "tools/deploy_smoke_guard.py",
        "tools/verify_smoke_guard.py",
    ):
        files.append(os.path.join(ROOT_DIR, fn))
    subprocess.run([sys.executable, "-m", "py_compile", *files], check=True)
    print(f"[OK] Python 静态编译通过（{len(files)} 个文件）")


def check_web_js():
    html = open(os.path.join(ROOT_DIR, "web", "smoke_guard.html"), encoding="utf-8").read()
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S | re.I)
    js = "\n".join(s for s in scripts if s.strip())
    p = subprocess.run(["node", "--check"], input=js, text=True, capture_output=True)
    if p.returncode != 0:
        sys.stderr.write(p.stderr)
        raise SystemExit(p.returncode)
    print("[OK] web/smoke_guard.html 内联 JavaScript 语法校验通过")


def check_shell():
    sh_dir = os.path.join(ROOT_DIR, "scripts")
    scripts = [os.path.join(sh_dir, fn) for fn in sorted(os.listdir(sh_dir)) if fn.endswith(".sh")]
    if scripts:
        subprocess.run(["bash", "-n", *scripts], check=True)
        print(f"[OK] Shell 脚本语法校验通过（{len(scripts)} 个文件）")


def run_pytest():
    subprocess.run([sys.executable, "-m", "pytest", "-v", os.path.join(ROOT_DIR, "tests")], check=True)


def check_remote(url):
    base = url.rstrip("/") + "/"
    health = json.loads(urllib.request.urlopen(base + "api/health", timeout=15).read().decode("utf-8"))
    snap = json.loads(urllib.request.urlopen(base + "api/snapshot", timeout=15).read().decode("utf-8"))
    assert health.get("ok") is True, health
    assert snap.get("ok") is True, snap
    print(f"[OK] 公网 HTTPS 验活通过: {base} | mqtt={health.get('mqtt_connected')} | devices={health.get('devices_total')} | evidences={health.get('evidence_count')}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="", help="可选公网 HTTPS URL 验活")
    args = parser.parse_args()

    check_python()
    check_shell()
    check_web_js()
    run_pytest()
    if args.url:
        check_remote(args.url)
    print("=== SmokeGuard Nightwatch 全部校验 PASS ===")


if __name__ == "__main__":
    main()
