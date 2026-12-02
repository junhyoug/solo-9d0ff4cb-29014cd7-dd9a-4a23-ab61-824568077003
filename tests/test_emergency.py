"""换盘缺段应急：进入只读、缺失段清单、置信度查带、判断依据与放回恢复。"""

import json
import shutil
from pathlib import Path

import pytest

from tape_library.app import create_app
from tape_library.core import EmergencyReadOnlyError, TapeLibrary
from tape_library.seed import seed_demo_data


def _state(data: Path) -> dict:
    return json.loads((data / "state.json").read_text(encoding="utf-8"))


def _sealed_segments(state: dict) -> list[dict]:
    return [s for s in state["segments"] if s.get("status") != "active"]


def _build_based_emergency_dir(tmpdir: Path) -> tuple[Path, Path]:
    """播种 → 启动一次让恢复对账写入段级依据 → 备份并删除封存段（模拟换盘）。"""
    data = Path(tmpdir) / "data"
    seed_demo_data(data)
    TapeLibrary(data)  # 正常启动对账：为所有在盘段重建 basis 并保存 state.json
    state = _state(data)
    backup = Path(tmpdir) / "seg-backup"
    backup.mkdir()
    for seg in _sealed_segments(state):
        shutil.copy2(data / "segments" / seg["file"], backup / seg["file"])
        (data / "segments" / seg["file"]).unlink()
    return data, backup


def _build_basisless_emergency_dir(tmpdir: Path) -> Path:
    """种子 state 本身不带 basis，删段后直接构造应急库：缺失段没有判断依据。"""
    data = Path(tmpdir) / "data"
    seed_demo_data(data)
    state = _state(data)
    assert all("basis" not in s for s in state["segments"])
    for seg in _sealed_segments(state):
        (data / "segments" / seg["file"]).unlink()
    return data


# ---------------------------------------------------------------- 核心：模式与清单
def test_missing_sealed_segments_enters_emergency(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    assert lib.emergency is True
    assert "应急只读" in lib.emergency_reason or "缺失" in lib.emergency_reason
    assert len(lib.missing_segments) == 3
    assert all(m["has_basis"] for m in lib.missing_segments)
    assert {m["status"] for m in lib.missing_segments} == {"sealed"}

    summary = lib.summary()
    assert summary["emergency_mode"] is True
    assert summary["missing_segment_count"] == 3
    assert summary["present_segment_count"] == 1

    rows = lib.list_segments()
    missing_rows = [s for s in rows if not s["file_present"]]
    assert len(missing_rows) == 3
    assert all(s["basis_present"] and s["basis_barcode_count"] > 0 for s in missing_rows)
    present = [s for s in rows if s["file_present"]]
    assert len(present) == 1 and present[0]["status"] == "active"

    view = lib.emergency_view()
    assert view["active"] is True and view["missing_count"] == 3
    assert "不另存副本" in view["policy"]


def test_emergency_summary_counts_only_present_records(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    summary = lib.summary()
    # 仅写入段 seg-demo4 的 6 条记录仍可读
    assert summary["record_count"] == 6
    assert summary["retired_count"] == 1  # TAPE-0008
    assert summary["placed_count"] == 3   # TAPE-0002 / TAPE-0021 / TAPE-0006


# ---------------------------------------------------------------- 裁决：可确认
def test_get_tape_also_returns_emergency_verdict(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    # 低层 get_tape 在应急下不应抛“段文件缺失”，而应返回同一裁决结构
    tape = lib.get_tape("TAPE-0002")
    assert tape["mode"] == "emergency"
    assert tape["verdict"] == "confirmed_location"
    assert tape["shelf"] == "A-04-03"
    assert lib.get_tape("TAPE-0013")["verdict"] == "pending"


def test_confirmed_retired_from_surviving_retire_record(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    r = lib.lookup_tape("TAPE-0008")
    assert r["mode"] == "emergency"
    assert r["verdict"] == "confirmed_retired"
    assert r["status"] == "retired"
    assert r["confidence"] == "confirmed"
    assert r["seq"] == 37
    assert r["retire"]["note"] == "磁带断裂"
    assert r["source_segment"]["segment_file"].startswith("seg-demo4")
    assert any("现存段" in why and "退役记录" in why for why in r["reasons"])


def test_confirmed_location_after_basis_exclusion(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)

    r2 = lib.lookup_tape("TAPE-0002")
    assert r2["verdict"] == "confirmed_location"
    assert r2["status"] == "placed"
    assert r2["shelf"] == "A-04-03"
    assert r2["seq"] == 36
    assert r2["source_segment"]["segment_file"].startswith("seg-demo4")
    assert any("完整判断依据" in why for why in r2["reasons"])

    # 现存写入段的 seq35 晚于缺失段 1 里的旧库位 seq6
    r6 = lib.lookup_tape("TAPE-0006")
    assert r6["verdict"] == "confirmed_location"
    assert r6["shelf"] == "E-01-01"

    r21 = lib.lookup_tape("TAPE-0021")
    assert r21["verdict"] == "confirmed_location"
    assert r21["shelf"] == "B-11-01"


def test_confirmed_unregistered_when_all_bases_prove_absence(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    r = lib.lookup_tape("TAPE-9999")
    assert r["verdict"] == "confirmed_unregistered"
    assert r["status"] == "unregistered"
    assert r["confidence"] == "confirmed"
    assert r["shelf"] is None
    assert any("条码索引中也没有" in why for why in r["reasons"])


# ---------------------------------------------------------------- 裁决：待确认
def test_pending_when_barcode_exists_only_in_missing_basis(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)

    r1 = lib.lookup_tape("TAPE-0001")
    assert r1["verdict"] == "pending"
    assert r1["confidence"] == "pending"
    assert r1["shelf"] is None
    assert r1["history"] == []
    assert any("判断依据包含该条码" in why for why in r1["reasons"])
    assert r1["clues"] and "seq 1" in r1["clues"][0]

    # TAPE-0013 的退役记录只在缺失段 1 正文中，依据仅留 r=14 索引 → 不能确认退役
    r13 = lib.lookup_tape("TAPE-0013")
    assert r13["verdict"] == "pending"
    assert any("退役 seq 14" in c for c in r13["clues"])

    # TAPE-0012 的依据同时出现在缺失段 1（旧库位）与段 2（更新库位+退役）
    r12 = lib.lookup_tape("TAPE-0012")
    assert r12["verdict"] == "pending"
    files_mentioned = " ".join(r12["reasons"])
    assert "seg-demo1" in files_mentioned and "seg-demo2" in files_mentioned

    # TAPE-0014 依据里甚至有退役后更晚库位 seq，顺序异常也必须保守待确认
    r14 = lib.lookup_tape("TAPE-0014")
    assert r14["verdict"] == "pending"


def test_basisless_missing_segments_everything_pending_except_retire(tmpdir):
    data = _build_basisless_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    assert lib.emergency is True
    assert all(not m["has_basis"] for m in lib.missing_segments)

    # 唯一可确认的是现存写入段里读得到的退役
    assert lib.lookup_tape("TAPE-0008")["verdict"] == "confirmed_retired"

    for barcode in ("TAPE-0002", "TAPE-0006", "TAPE-9999", "TAPE-0001", "TAPE-0013"):
        r = lib.lookup_tape(barcode)
        assert r["verdict"] == "pending", barcode
        assert any("没有留下判断依据" in why for why in r["reasons"]), barcode


# ---------------------------------------------------------------- 只读拦截
def test_emergency_blocks_all_mutations(tmpdir):
    data, _ = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    assert lib._state["last_seq"] == 38

    with pytest.raises(EmergencyReadOnlyError):
        lib.place("TAPE-0001", "A-99-99", "值班员")
    with pytest.raises(EmergencyReadOnlyError):
        lib.retire("TAPE-0008", "值班员")
    with pytest.raises(EmergencyReadOnlyError):
        lib.seal_active()
    with pytest.raises(EmergencyReadOnlyError):
        lib.merge_adjacent(lib._segments()[0]["id"], lib._segments()[1]["id"])
    with pytest.raises(EmergencyReadOnlyError):
        lib.start_inventory("值班员")
    with pytest.raises(EmergencyReadOnlyError):
        lib.check_inventory("inv-x", "TAPE-0001", True)
    with pytest.raises(EmergencyReadOnlyError):
        lib.close_inventory("inv-x")
    with pytest.raises(EmergencyReadOnlyError):
        lib.collect_garbage()

    # 被拒后没有任何追加，序号不变，也没有新段文件
    assert lib._state["last_seq"] == 38
    assert len(list((data / "segments").glob("seg-*.jsonl"))) == 1


# ---------------------------------------------------------------- 依据随归并生效
def test_basis_follows_merge_result_into_emergency(tmpdir):
    data = Path(tmpdir) / "data"
    seed_demo_data(data)
    lib = TapeLibrary(data)
    segs = lib._segments()
    result = lib.merge_adjacent(segs[0]["id"], segs[1]["id"])
    merged = next(s for s in lib._segments() if s["id"] == result["merged_id"])
    assert merged["basis"]["v"] == 1
    # TAPE-0007 仅有的一条库位记录被归并保留，依据随之进入新段
    assert merged["basis"]["barcodes"]["TAPE-0007"] == {"l": 16}
    # TAPE-0002 在段 1 的旧 seq2 已被段 4 的 seq36 覆盖，归并结果不含它
    assert "TAPE-0002" not in merged["basis"]["barcodes"]

    state = _state(data)
    for seg in _sealed_segments(state):
        (data / "segments" / seg["file"]).unlink()

    em = TapeLibrary(data)
    assert em.emergency is True
    assert em.lookup_tape("TAPE-0007")["verdict"] == "pending"
    r2 = em.lookup_tape("TAPE-0002")
    assert r2["verdict"] == "confirmed_location" and r2["shelf"] == "A-04-03"


# ---------------------------------------------------------------- 放回恢复
def test_restore_original_segments_and_restart_resumes(tmpdir):
    data, backup = _build_based_emergency_dir(tmpdir)
    lib = TapeLibrary(data)
    assert lib.emergency is True

    for p in backup.glob("seg-*.jsonl"):
        shutil.copy2(p, data / "segments" / p.name)

    reopened = TapeLibrary(data)  # 模拟放回原段后重启
    assert reopened.emergency is False
    tape = reopened.lookup_tape("TAPE-0002")
    assert tape["mode"] == "normal"
    assert tape["shelf"] == "A-04-03"

    entry = reopened.place("TAPE-0006", "E-02-01", "值班员")
    assert entry["seq"] == 39
    assert reopened.get_tape("TAPE-0006")["shelf"] == "E-02-01"

    again = TapeLibrary(data)  # 再次重启，登记仍在且序号连续
    assert again.emergency is False
    assert again.get_tape("TAPE-0006")["shelf"] == "E-02-01"
    assert again.place("TAPE-0005", "A-12-09", "值班员")["seq"] == 40


# ---------------------------------------------------------------- Flask 页面 / API
@pytest.fixture()
def emergency_client(tmpdir):
    data, backup = _build_based_emergency_dir(tmpdir)
    app = create_app(data)
    app.config.update(TESTING=True, DEMO_MODE=True)
    client = app.test_client()
    return client, app, data, backup


def test_emergency_pages_render_missing_list_and_verdicts(emergency_client):
    c, _, _, _ = emergency_client
    page = c.get("/")
    assert page.status_code == 200
    body = page.data.decode("utf-8")
    assert "应急只读" in body
    assert 'id="missing-segments"' in body
    assert "seg-demo1" in body
    assert "有依据" in body
    # 首页查询框现在直接出结果
    home = c.get("/?barcode=TAPE-0002")
    assert home.status_code == 200
    assert "A-04-03" in home.data.decode("utf-8")

    p8 = c.get("/tapes/TAPE-0008")
    assert p8.status_code == 200
    b8 = p8.data.decode("utf-8")
    assert "已确认退役" in b8 and "磁带断裂" in b8

    p2 = c.get("/tapes/TAPE-0002")
    assert p2.status_code == 200
    b2 = p2.data.decode("utf-8")
    assert "已确认在架" in b2 and "A-04-03" in b2
    # 应急页不渲染登记表单
    assert 'id="place-form"' not in b2 and 'id="retire-form"' not in b2

    p9 = c.get("/tapes/TAPE-9999")
    assert "已确认未登记" in p9.data.decode("utf-8")

    p13 = c.get("/tapes/TAPE-0013")
    assert "待确认" in p13.data.decode("utf-8")


def test_emergency_api_verdicts_and_write_409(emergency_client):
    c, _, _, _ = emergency_client
    em = c.get("/api/emergency")
    assert em.status_code == 200
    assert em.json["emergency"]["active"] is True
    assert em.json["emergency"]["missing_count"] == 3

    summary = c.get("/api/summary")
    assert summary.json["summary"]["emergency_mode"] is True

    t8 = c.get("/api/tapes/TAPE-0008")
    assert t8.status_code == 200
    assert t8.json["tape"]["verdict"] == "confirmed_retired"

    t13 = c.get("/api/tapes/TAPE-0013")
    assert t13.json["tape"]["verdict"] == "pending"

    write_calls = [
        ("/api/tapes/place", {"barcode": "TAPE-0006", "shelf": "E-02-01"}),
        ("/api/tapes/retire", {"barcode": "TAPE-0001"}),
        ("/api/segments/seal", {}),
        ("/api/segments/merge", {"left": "x", "right": "y"}),
        ("/api/inventories", {"operator": "值班员"}),
        ("/api/demo/reset", {}),
    ]
    for url, payload in write_calls:
        resp = c.post(url, json=payload)
        assert resp.status_code == 409, (url, resp.status_code, resp.data)
        assert resp.json.get("emergency_read_only") is True, url

    # 盘点扫描/结束也拦截（会话不存在也应先被应急守卫挡住）
    resp = c.post("/api/inventories/inv-bogus/check", json={"barcode": "TAPE-0001", "found": True})
    assert resp.status_code == 409
    resp = c.post("/api/inventories/inv-bogus/close", json={})
    assert resp.status_code == 409


def test_restore_then_new_app_resumes_registration(emergency_client):
    c, app, data, backup = emergency_client
    assert c.get("/api/emergency").json["emergency"]["active"] is True

    for p in backup.glob("seg-*.jsonl"):
        shutil.copy2(p, data / "segments" / p.name)

    app2 = create_app(data)
    app2.config.update(TESTING=True, DEMO_MODE=True)
    c2 = app2.test_client()
    em = c2.get("/api/emergency")
    assert em.status_code == 200 and em.json["emergency"]["active"] is False

    resp = c2.post("/api/tapes/place", json={"barcode": "TAPE-0006", "shelf": "E-02-01"})
    assert resp.status_code == 200, resp.data
    tape = c2.get("/api/tapes/TAPE-0006").json["tape"]
    assert tape["mode"] == "normal"
    assert tape["shelf"] == "E-02-01"

    page = c2.get("/tapes/TAPE-0006")
    assert page.status_code == 200
    assert 'id="place-form"' in page.data.decode("utf-8")
