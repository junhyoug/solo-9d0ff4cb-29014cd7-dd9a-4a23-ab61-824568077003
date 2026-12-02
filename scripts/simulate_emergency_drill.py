#!/usr/bin/env python3
"""换盘缺段应急演练：本地起真实 Flask 服务，走完整轮“缺段 → 应急只读 → 放回 → 恢复登记”。

与 README / /demo 里的 Docker Compose 步骤等价，供没有容器运行时的环境实测：
1. 用演示数据启动服务（首次查带即触发启动对账，为在盘段写入段级判断依据）；
2. 备份并删除全部封存段文件，模拟换盘（state.json 清单与写入段保留）；
3. 重启服务，断言 /api/emergency 与各条码裁决：
   - TAPE-0008 现存退役记录        → confirmed_retired
   - TAPE-0002/TAPE-0006/TAPE-0021 → confirmed_location
   - TAPE-9999（依据证明全无）      → confirmed_unregistered
   - TAPE-0001/TAPE-0013/TAPE-0012  → pending
   - 各类写接口                     → 409 emergency_read_only
4. 放回原段、重启，断言应急解除且登记成功。

用法：
    PYTHONPATH=/tmp/deps python3 scripts/simulate_emergency_drill.py [--port 5066] [--keep]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tape_library.seed import seed_demo_data  # noqa: E402


def http_json(base: str, path: str, method: str = "GET", payload: dict | None = None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {"raw": body}


def wait_health(base: str, proc: subprocess.Popen, deadline_s: float = 25.0) -> bool:
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            status, _ = http_json(base, "/api/health")
            if status == 200:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.3)
    return False


def start_server(data_dir: Path, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["TAPE_DATA_DIR"] = str(data_dir)
    env["PORT"] = str(port)
    env["TAPE_DEMO_MODE"] = "1"
    env["TAPE_SEED_DEMO"] = "1"
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "run.py")],
        cwd=str(ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    return proc


def stop_server(proc: subprocess.Popen) -> str:
    proc.terminate()
    try:
        out = proc.stdout.read().decode("utf-8", errors="replace") if proc.stdout else ""
    except Exception:  # noqa: BLE001
        out = ""
    try:
        proc.wait(timeout=6)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=6)
    return out


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.checks = 0

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        self.checks += 1
        mark = "PASS" if condition else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
        if not condition:
            self.failures.append(name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=5066)
    parser.add_argument("--keep", action="store_true", help="保留临时数据目录与备份")
    args = parser.parse_args()

    work = Path(tempfile.mkdtemp(prefix="tape-emergency-drill-"))
    data_dir = work / "data"
    backup_dir = work / "seg-backup"
    backup_dir.mkdir()
    base = f"http://127.0.0.1:{args.port}"
    report = Report()

    print(f"== 演练工作目录: {work}")
    seed_demo_data(data_dir)

    proc = start_server(data_dir, args.port)
    server_log = ""
    try:
        if not wait_health(base, proc):
            server_log = stop_server(proc)
            print(server_log[-4000:])
            print("服务未启动，演练中止")
            return 2

        print("== 阶段 0：正常模式基线查询（同时触发判断依据补齐）")
        status, body = http_json(base, "/api/tapes/TAPE-0002")
        report.check("正常查带 TAPE-0002=A-04-03",
                     status == 200 and body["tape"]["shelf"] == "A-04-03",
                     f"http={status} shelf={body.get('tape', {}).get('shelf')}")

        state = json.loads((data_dir / "state.json").read_text(encoding="utf-8"))
        basis_counts = {s["file"]: len(s.get("basis", {}).get("barcodes", {}))
                        for s in state["segments"] if isinstance(s.get("basis"), dict)}
        report.check("启动对账后每个在盘段都有判断依据",
                     len(basis_counts) == len(state["segments"]) and all(v > 0 for v in basis_counts.values()),
                     json.dumps(basis_counts, ensure_ascii=False))

        print("== 阶段 1：备份原封存段，删除封存段模拟换盘（保留 state.json 与写入段）")
        sealed = [s for s in state["segments"] if s["status"] != "active"]
        for seg in sealed:
            src = data_dir / "segments" / seg["file"]
            shutil.copy2(src, backup_dir / seg["file"])
            src.unlink()
        print(f"  已备份并移除 {len(sealed)} 个封存段: {[s['file'] for s in sealed]}")

        stop_server(proc)

        print("== 阶段 2：重启服务，应自动进入应急只读")
        proc = start_server(data_dir, args.port)
        if not wait_health(base, proc):
            server_log = stop_server(proc)
            print(server_log[-4000:])
            print("应急服务未启动，演练中止")
            return 2

        status, body = http_json(base, "/api/emergency")
        em = body.get("emergency", {})
        report.check("GET /api/emergency active=true 且缺失 3 段",
                     status == 200 and em.get("active") is True and em.get("missing_count") == 3,
                     f"http={status} missing={em.get('missing_count')}")
        report.check("缺失段均带判断依据",
                     all(m.get("has_basis") for m in em.get("missing_segments", [])),
                     json.dumps([(m["file"][:20], m["has_basis"], m["basis_barcode_count"])
                                 for m in em.get("missing_segments", [])], ensure_ascii=False))

        # 页面 HTML 核对（urllib 直接读）
        with urllib.request.urlopen(base + "/", timeout=10) as resp:
            html = resp.read().decode("utf-8")
        report.check("首页列出缺失段并显示应急横幅",
                     "应急只读" in html and 'id="missing-segments"' in html and "seg-demo1" in html,
                     f"html_bytes={len(html)}")
        report.check("应急页不渲染登记表单",
                     'id="place-form"' not in html and 'id="retire-form"' not in html)

        print("== 阶段 3：缺段查带裁决（可确认 / 只能待确认）")
        expectations = [
            ("TAPE-0008", "confirmed_retired", None),
            ("TAPE-0002", "confirmed_location", "A-04-03"),
            ("TAPE-0006", "confirmed_location", "E-01-01"),
            ("TAPE-0021", "confirmed_location", "B-11-01"),
            ("TAPE-9999", "confirmed_unregistered", None),
            ("TAPE-0001", "pending", None),
            ("TAPE-0013", "pending", None),
            ("TAPE-0012", "pending", None),
        ]
        for barcode, verdict, shelf in expectations:
            status, body = http_json(base, f"/api/tapes/{barcode}")
            tape = body.get("tape", {})
            ok = status == 200 and tape.get("verdict") == verdict
            if shelf is not None:
                ok = ok and tape.get("shelf") == shelf
            detail = f"verdict={tape.get('verdict')} label={tape.get('verdict_label')} shelf={tape.get('shelf')}"
            report.check(f"查询 {barcode} → {verdict}{(' / ' + shelf) if shelf else ''}", ok, detail)
            if barcode in ("TAPE-0013", "TAPE-0002", "TAPE-9999"):
                for why in tape.get("reasons", [])[:3]:
                    print(f"      依据: {why}")

        print("== 阶段 4：应急只读下所有写操作必须 409")
        write_calls = [
            ("/api/tapes/place", {"barcode": "TAPE-0006", "shelf": "E-02-01"}),
            ("/api/tapes/retire", {"barcode": "TAPE-0001"}),
            ("/api/segments/seal", {}),
            ("/api/segments/merge", {"left": "a", "right": "b"}),
            ("/api/inventories", {"operator": "值班员"}),
            ("/api/demo/reset", {}),
        ]
        for path, payload in write_calls:
            status, body = http_json(base, path, method="POST", payload=payload)
            report.check(f"POST {path} → 409",
                         status == 409 and body.get("emergency_read_only") is True,
                         f"http={status} error={body.get('error', '')[:60]}")

        print("== 阶段 5：放回原段并重启，恢复正常查带与登记")
        stop_server(proc)
        for p in backup_dir.glob("seg-*.jsonl"):
            shutil.copy2(p, data_dir / "segments" / p.name)
        restored = sorted(p.name for p in (data_dir / "segments").glob("seg-*.jsonl"))
        report.check("原段文件全部放回", len(restored) == len(state["segments"]),
                     f"{len(restored)}/{len(state['segments'])}")

        proc = start_server(data_dir, args.port)
        if not wait_health(base, proc):
            server_log = stop_server(proc)
            print(server_log[-4000:])
            print("恢复后服务未启动，演练中止")
            return 2

        status, body = http_json(base, "/api/emergency")
        report.check("重启后应急解除 active=false",
                     status == 200 and body["emergency"]["active"] is False,
                     f"http={status}")

        status, body = http_json(base, "/api/tapes/TAPE-0002")
        report.check("恢复后 TAPE-0002 正常解析 A-04-03",
                     status == 200 and body["tape"]["mode"] == "normal"
                     and body["tape"]["shelf"] == "A-04-03")

        status, body = http_json(base, "/api/tapes/place", method="POST",
                                 payload={"barcode": "TAPE-0006", "shelf": "E-02-01", "operator": "演练"})
        report.check("恢复后登记 TAPE-0006=E-02-01 成功",
                     status == 200 and body.get("ok") is True,
                     f"http={status} entry_seq={body.get('entry', {}).get('seq')}")
        status, body = http_json(base, "/api/tapes/TAPE-0006")
        report.check("登记可查回 E-02-01",
                     status == 200 and body["tape"]["shelf"] == "E-02-01",
                     f"shelf={body.get('tape', {}).get('shelf')}")

    finally:
        if proc is not None and proc.poll() is None:
            server_log = stop_server(proc)
        if args.keep:
            print(f"== 保留演练目录: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)

    print(f"\n== 演练结果：{report.checks - len(report.failures)}/{report.checks} 项通过")
    if report.failures:
        print("失败项:")
        for name in report.failures:
            print("  -", name)
        if server_log:
            print("\n服务日志末尾:\n", server_log[-2000:])
        return 1
    print("DRILL PASS：缺段可确认与待确认查询均符合预期，放回原段后登记恢复。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
