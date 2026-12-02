"""磁带库目录存储与归并 / 盘点逻辑。

存储模型：
- 目录由若干不可变 JSONL 磁盘段组成，最后一段是“写入段”（只追加，不重写）。
- 位置登记、退役各追加一行；条码状态按 seq 解析，退役是终态。
- 盘点开始只记录段引用 + seq 栅栏，不复制目录条目。
- 归并两段时写出新段，原子替换清单后才回收旧段；盘点快照引用的旧段保留到盘点结束。
"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

TYPE_LOCATION = "location"
TYPE_RETIRE = "retire"

STATE_VERSION = 1
# 段级“判断依据”版本：封存/归并时从段正文提炼的紧凑条码索引，
# 只记录每个条码在该段内的最大库位/退役 seq，不保存段正文副本。
BASIS_VERSION = 1


class TapeError(Exception):
    """可直接展示给值班员的业务错误。"""


class MergeWriteError(TapeError):
    """归并写盘 / 提交失败，原段保持不变。"""


class EmergencyReadOnlyError(TapeError):
    """封存段缺失、服务处于应急只读时，任何登记/归并/盘点写操作都被拒绝。"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class TapeLibrary:
    def __init__(self, data_dir: str | os.PathLike[str], *, segment_max_entries: int | None = None):
        self.root = Path(data_dir)
        self.segments_dir = self.root / "segments"
        self.inventories_dir = self.root / "inventories"
        self.state_path = self.root / "state.json"
        self.lock = threading.RLock()
        self.segment_max_entries = segment_max_entries
        self.warnings: list[str] = []
        # 归并期间已写盘但尚未提交清单的新段，防止并发的旧段回收误删。
        self._pending_segments: set[str] = set()
        self._protecting_inv_id: str = ""
        # 换盘后清单仍在、部分段文件缺失时进入应急只读：只回答查带，拒绝一切写操作。
        self.emergency: bool = False
        self.emergency_reason: str = ""
        self.missing_segments: list[dict[str, Any]] = []
        self._ensure_storage()
        self._state = self._load_or_init_state()
        self._recover()

    # ------------------------------------------------------------------ 基础设施
    def _ensure_storage(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self.inventories_dir.mkdir(parents=True, exist_ok=True)

    def _segment_path(self, seg: dict[str, Any]) -> Path:
        return self.segments_dir / seg["file"]

    def _new_segment_dict(self, status: str) -> dict[str, Any]:
        seg_id = f"seg-{uuid.uuid4().hex}"
        return {
            "id": seg_id,
            "file": f"{seg_id}.jsonl",
            "status": status,
            "created_at": _now(),
            "sealed_at": None,
            "entry_count": 0,
        }

    def _create_segment_file(self, seg: dict[str, Any]) -> None:
        path = self._segment_path(seg)
        with open(path, "a", encoding="utf-8") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        _fsync_dir(self.segments_dir)

    def _write_json_atomic(self, path: Path, payload: Any) -> None:
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            _fsync_dir(path.parent)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _save_state(self, state: dict[str, Any] | None = None) -> None:
        self._write_json_atomic(self.state_path, state if state is not None else self._state)

    def _load_or_init_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            with open(self.state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
                raise TapeError("state.json 版本不兼容")
            return state
        seg = self._new_segment_dict("active")
        self._create_segment_file(seg)
        state = {
            "version": STATE_VERSION,
            "created_at": _now(),
            "last_seq": 0,
            "segments": [seg],
            "inventories": [],
        }
        self._save_state(state)
        return state

    def _recover(self) -> None:
        """启动恢复：段文件齐全走常规对账；清单引用了缺失段则进入应急只读。"""
        with self.lock:
            segs = list(self._state.get("segments") or [])
            if not segs:
                segs = []
            missing = [seg for seg in segs if not self._segment_path(seg).exists()]
            if missing:
                self._activate_emergency_locked(missing, segs)
                return
            self._recover_normal_locked(segs)

    def _activate_emergency_locked(
        self, missing: list[dict[str, Any]], segs: list[dict[str, Any]]
    ) -> None:
        """缺段应急：只读解析现存段，在内存重算计数/依据。

        应急期间不写 state.json、不补建写入段、不建盘点保护链接、不清理文件，
        保证换盘现场的磁盘状态不被服务改动。
        """
        self.emergency = True
        files = "、".join(str(s.get("file")) for s in missing[:5])
        more = f" 等 {len(missing)} 个" if len(missing) > 5 else ""
        self.emergency_reason = (
            f"目录清单引用的 {len(missing)} 个段文件不在磁盘上（{files}{more}）；"
            "服务已进入应急只读，仅接受查带操作。"
        )
        self.missing_segments = [self._emergency_segment_view(seg) for seg in missing]
        max_seq = int(self._state.get("last_seq", 0) or 0)
        for seg in segs:
            if not self._segment_path(seg).exists():
                continue
            entries = self._read_segment_entries(seg)
            seg["entry_count"] = len(entries)
            # 依据只在内存中补齐用于本次应急查询；不落盘，避免改动换盘现场的清单。
            seg["basis"] = self._basis_from_entries(entries)
            for entry in entries:
                max_seq = max(max_seq, int(entry.get("seq", 0)))
        self._state["last_seq"] = max(int(self._state.get("last_seq", 0) or 0), max_seq)

    def _emergency_segment_view(self, seg: dict[str, Any]) -> dict[str, Any]:
        basis = seg.get("basis")
        barcodes = basis.get("barcodes") if isinstance(basis, dict) else None
        return {
            "id": seg.get("id"),
            "file": seg.get("file"),
            "status": seg.get("status"),
            "created_at": seg.get("created_at"),
            "sealed_at": seg.get("sealed_at"),
            "entry_count": int(seg.get("entry_count", 0) or 0),
            "has_basis": isinstance(barcodes, dict),
            "basis_version": basis.get("v") if isinstance(basis, dict) else None,
            "basis_barcode_count": len(barcodes) if isinstance(barcodes, dict) else 0,
        }

    def emergency_view(self) -> dict[str, Any]:
        with self.lock:
            return {
                "active": self.emergency,
                "reason": self.emergency_reason,
                "missing_count": len(self.missing_segments),
                "missing_segments": [dict(m) for m in self.missing_segments],
                "segment_count": len(self._segments()),
                "present_segment_count": sum(
                    1 for seg in self._segments() if self._segment_path(seg).exists()
                ),
                "policy": (
                    "判断依据是封存/归并时写入 state.json 的紧凑条码索引"
                    "（每个条码在段内的最大库位/退役 seq），段正文不另存副本。"
                ),
                "recovery": "将缺失的原段文件放回 segments/ 后重启服务，即可恢复正常查带与登记。",
            }

    def _require_writable_locked(self) -> None:
        if self.emergency:
            missing_files = "、".join(str(m.get("file")) for m in self.missing_segments[:5])
            raise EmergencyReadOnlyError(
                f"应急只读模式：{len(self.missing_segments)} 个段文件缺失"
                f"（{missing_files}），只允许查带；请放回原段并重启服务后再执行登记。"
            )

    @staticmethod
    def _basis_from_entries(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
        """从段正文提炼判断依据：条码 → 段内最大库位/退役 seq。

        这是索引而非副本：不含时间、操作员、备注、库位文本与完整历史。
        """
        barcodes: dict[str, dict[str, int]] = {}
        for entry in entries:
            barcode = entry.get("barcode")
            if not barcode:
                continue
            seq = int(entry.get("seq", 0) or 0)
            node = barcodes.setdefault(barcode, {})
            if entry.get("type") == TYPE_RETIRE:
                node["r"] = max(int(node.get("r", 0)), seq)
            elif entry.get("type") == TYPE_LOCATION:
                node["l"] = max(int(node.get("l", 0)), seq)
        return {"v": BASIS_VERSION, "barcodes": barcodes}

    def _recover_normal_locked(self, segs: list[dict[str, Any]]) -> None:
        """校验段文件，补齐写入段，重算序号与条目计数。"""
        active = [s for s in segs if s.get("status") == "active"]
        if len(active) > 1:
            # 只允许一个写入段；保留最后一个，其余封存。
            for seg in active[:-1]:
                seg["status"] = "sealed"
                seg["sealed_at"] = seg.get("sealed_at") or _now()
        if not active:
            new_seg = self._new_segment_dict("active")
            self._create_segment_file(new_seg)
            segs.append(new_seg)
        elif active[-1] is not segs[-1]:
            # 写入段必须在末尾
            seg = active[-1]
            segs = [s for s in segs if s is not seg] + [seg]
        self._state["segments"] = segs

        max_seq = 0
        for seg in segs:
            entries = self._read_segment_entries(seg)
            seg["entry_count"] = len(entries)
            # 依据随段正文对账重建，与封存/归并时写入的依据保持同一口径。
            seg["basis"] = self._basis_from_entries(entries)
            for entry in entries:
                max_seq = max(max_seq, int(entry.get("seq", 0)))
        self._state["last_seq"] = max(int(self._state.get("last_seq", 0)), max_seq)

        # 为重启前仍在进行中的盘点补齐段保护（启动时若快照段仍存在）。
        for inv in self._state.get("inventories", []):
            if inv.get("status") != "open":
                continue
            pdir = self._protected_dir(inv["id"])
            if not pdir.exists():
                pdir.mkdir(parents=True, exist_ok=True)
            for seg_id in inv.get("snapshot", {}).get("segment_ids", []):
                dst = pdir / f"{seg_id}.jsonl"
                if dst.exists():
                    continue
                src = self.segments_dir / f"{seg_id}.jsonl"
                if src.exists():
                    self._protecting_inv_id = inv["id"]
                    try:
                        self._protect_segment_file({"id": seg_id, "file": src.name})
                    finally:
                        self._protecting_inv_id = ""

        # 清理归并中断留下的临时文件（正式段文件不在清单中时由 GC 处理）
        for tmp in self.segments_dir.glob("*.tmp"):
            try:
                tmp.unlink()
            except OSError:
                pass
        self._save_state()

    def _read_segment_entries(self, seg: dict[str, Any], path: Path | None = None) -> list[dict[str, Any]]:
        path = path or self._segment_path(seg)
        entries: list[dict[str, Any]] = []
        try:
            with open(path, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, 1):
                    raw = line.strip()
                    if not raw:
                        continue
                    try:
                        entry = json.loads(raw)
                    except json.JSONDecodeError:
                        self.warnings.append(f"{seg['id']}:{lineno} 存在不完整记录，已跳过")
                        continue
                    if not isinstance(entry, dict) or "seq" not in entry or "type" not in entry:
                        self.warnings.append(f"{seg['id']}:{lineno} 记录结构无效，已跳过")
                        continue
                    entries.append(entry)
        except FileNotFoundError:
            raise TapeError(f"段文件缺失：{path.name}")
        return entries

    # ------------------------------------------------------------------ 查询辅助
    def _segments(self) -> list[dict[str, Any]]:
        return list(self._state["segments"])

    def _active(self) -> dict[str, Any]:
        for seg in self._state["segments"]:
            if seg["status"] == "active":
                return seg
        raise TapeError("内部错误：缺少写入段")

    def _live_entries_locked(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for seg in self._state["segments"]:
            entries.extend(self._read_segment_entries(seg))
        entries.sort(key=lambda e: int(e.get("seq", 0)))
        return entries

    def _present_entries_locked(self) -> list[dict[str, Any]]:
        """只读当前磁盘上仍存在的段；缺失段跳过（应急查询用）。"""
        entries: list[dict[str, Any]] = []
        for seg in self._state["segments"]:
            if self._segment_path(seg).exists():
                entries.extend(self._read_segment_entries(seg))
        entries.sort(key=lambda e: int(e.get("seq", 0)))
        return entries

    def _protected_dir(self, inv_id: str) -> Path:
        return self.inventories_dir / inv_id / "protected"

    def _protect_segment_file(self, seg: dict[str, Any]) -> None:
        """开始盘点时只硬链接段文件进盘点目录：不复制内容，旧段被归并回收后快照仍可读。"""
        src = self._segment_path(seg)
        try:
            with open(src, "rb") as fh:
                os.fsync(fh.fileno())
        except OSError:
            pass
        dst = self._protected_dir(self._protecting_inv_id) / seg["file"]
        if dst.exists():
            return
        try:
            os.link(src, dst)
            return
        except OSError:
            pass
        # 跨文件系统 / 不支持硬链接时退化为链接式软链接（目标被删后不可读，由读取时回退原目录）。
        try:
            os.symlink(src, dst)
        except OSError as exc:
            raise TapeError(f"无法保护盘点快照段 {seg['id']}：{exc}") from exc

    def _release_protected_locked(self, inv: dict[str, Any]) -> list[str]:
        removed: list[str] = []
        pdir = self._protected_dir(inv["id"])
        if pdir.exists():
            for path in pdir.iterdir():
                try:
                    path.unlink()
                    removed.append(path.name)
                except OSError:
                    self.warnings.append(f"盘点保护段解除失败：{path.name}")
            try:
                pdir.rmdir()
            except OSError:
                pass
        return removed

    def _snapshot_entries_locked(self, inv: dict[str, Any]) -> list[dict[str, Any]]:
        seg_ids = set(inv["snapshot"]["segment_ids"])
        fence = int(inv["snapshot"]["max_seq"])
        pdir = self._protected_dir(inv["id"])
        entries: list[dict[str, Any]] = []
        for seg_id in sorted(seg_ids):
            candidates = []
            if pdir.exists():
                candidates.append(pdir / f"{seg_id}.jsonl")
            candidates.append(self.segments_dir / f"{seg_id}.jsonl")
            path = next((p for p in candidates if p.exists()), None)
            if path is None:
                raise TapeError(f"盘点快照引用的段文件已缺失：{seg_id}")
            entries.extend(self._read_segment_entries({"id": seg_id, "file": path.name}, path=path))
        entries = [e for e in entries if int(e.get("seq", 0)) <= fence]
        entries.sort(key=lambda e: int(e.get("seq", 0)))
        return entries

    @staticmethod
    def _effective(entries: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """退役为终态；未退役取 seq 最大的位置记录。"""
        retires: dict[str, dict[str, Any]] = {}
        locations: dict[str, dict[str, Any]] = {}
        for entry in entries:
            barcode = entry.get("barcode")
            if not barcode:
                continue
            etype = entry.get("type")
            seq = int(entry.get("seq", 0))
            if etype == TYPE_RETIRE:
                if barcode not in retires or seq > int(retires[barcode]["seq"]):
                    retires[barcode] = entry
            elif etype == TYPE_LOCATION:
                if barcode not in locations or seq > int(locations[barcode]["seq"]):
                    locations[barcode] = entry
        result: dict[str, dict[str, Any]] = {}
        for barcode in set(retires) | set(locations):
            loc = locations.get(barcode)
            retired = retires.get(barcode)
            if retired is not None:
                result[barcode] = {
                    "barcode": barcode,
                    "status": "retired",
                    "shelf": None,
                    "seq": int(retired["seq"]),
                    "ts": retired.get("ts"),
                    "event": retired,
                    "last_location": loc,
                }
            else:
                result[barcode] = {
                    "barcode": barcode,
                    "status": "placed",
                    "shelf": loc.get("shelf"),
                    "seq": int(loc["seq"]),
                    "ts": loc.get("ts"),
                    "event": loc,
                    "last_location": loc,
                }
        return result

    # ------------------------------------------------------------------ 对外查询
    def summary(self) -> dict[str, Any]:
        with self.lock:
            entries = self._present_entries_locked() if self.emergency else self._live_entries_locked()
            eff = self._effective(entries)
            segs = self._segments()
            emergency = self.emergency_view()
            return {
                "segment_count": len(segs),
                "present_segment_count": emergency["present_segment_count"],
                "missing_segment_count": emergency["missing_count"],
                "emergency_mode": self.emergency,
                "record_count": len(entries),
                "placed_count": sum(1 for v in eff.values() if v["status"] == "placed"),
                "retired_count": sum(1 for v in eff.values() if v["status"] == "retired"),
                "barcode_count": len(eff),
                "open_inventory_count": sum(1 for i in self._state["inventories"] if i["status"] == "open"),
                "last_seq": int(self._state.get("last_seq", 0)),
                "warnings": list(self.warnings),
                "emergency": emergency,
            }

    def list_segments(self) -> list[dict[str, Any]]:
        with self.lock:
            protected: set[str] = set()
            for inv in self._state["inventories"]:
                if inv["status"] == "open":
                    protected.update(inv["snapshot"]["segment_ids"])
            result = []
            for seg in self._segments():
                view = dict(seg)
                view["protected_by"] = sorted(
                    inv["id"]
                    for inv in self._state["inventories"]
                    if inv["status"] == "open" and seg["id"] in inv["snapshot"]["segment_ids"]
                )
                view["is_protected"] = seg["id"] in protected
                path = self._segment_path(seg)
                view["file_present"] = path.exists()
                basis = seg.get("basis")
                basis_barcodes = basis.get("barcodes") if isinstance(basis, dict) else None
                view["basis_present"] = isinstance(basis_barcodes, dict)
                view["basis_barcode_count"] = len(basis_barcodes) if isinstance(basis_barcodes, dict) else 0
                try:
                    view["size_bytes"] = path.stat().st_size
                except OSError:
                    view["size_bytes"] = 0
                result.append(view)
            return result

    def adjacent_pairs(self) -> list[dict[str, Any]]:
        with self.lock:
            segs = self._segments()
            pairs: list[dict[str, Any]] = []
            for left, right in zip(segs, segs[1:]):
                eligible = int(left.get("entry_count", 0)) > 0 and int(right.get("entry_count", 0)) > 0
                pairs.append({"left": left["id"], "right": right["id"], "eligible": eligible})
            return pairs

    def get_tape(self, barcode: str) -> dict[str, Any] | None:
        barcode = _clean_barcode(barcode)
        with self.lock:
            if self.emergency:
                # 应急模式下统一走证据裁决，避免 _live_entries 直接撞上缺失段文件。
                return self._emergency_lookup_locked(barcode)
            entries = self._live_entries_locked()
            eff = self._effective(entries)
            status = eff.get(barcode)
            if status is None:
                return None
            history = [e for e in entries if e.get("barcode") == barcode]
            status = dict(status)
            status["history"] = history
            return status

    def lookup_tape(self, barcode: str) -> dict[str, Any] | None:
        """查带统一入口：正常模式返回完整解析；应急模式返回带置信度的判断结果。"""
        barcode = _clean_barcode(barcode)
        with self.lock:
            if self.emergency:
                return self._emergency_lookup_locked(barcode)
            tape = self.get_tape(barcode)
            if tape is not None:
                tape["mode"] = "normal"
            return tape

    def _emergency_lookup_locked(self, barcode: str) -> dict[str, Any]:
        """缺段应急查带：以现存段正文 + 缺失段判断依据做证据裁决。

        裁决口径（与值班规程一致）：
        1. 现存段有该带退役记录 → confirmed_retired（退役终态，缺失段不能推翻）；
        2. 现存段有库位记录，且能借缺失段依据排除“缺失段有退役记录”或
           “缺失段有更晚库位 seq” → confirmed_location（显示现存段库位）；
        3. 现存段无此条码，且所有缺失段都有完整依据、依据中也无此条码
           → confirmed_unregistered；
        4. 其余情况（缺依据 / 依据显示条码在缺失段中 / 存在无法排除的相反记录）
           一律 pending（待确认）。
        """
        present_segs = [s for s in self._segments() if self._segment_path(s).exists()]
        missing_segs = [s for s in self._segments() if not self._segment_path(s).exists()]

        entries: list[dict[str, Any]] = []
        history: list[dict[str, Any]] = []
        seq_source: dict[int, dict[str, str]] = {}
        for seg in present_segs:
            seg_entries = self._read_segment_entries(seg)
            entries.extend(seg_entries)
            for entry in seg_entries:
                seq_source[int(entry.get("seq", 0))] = {
                    "segment_id": seg["id"],
                    "segment_file": seg["file"],
                }
                if entry.get("barcode") == barcode:
                    hit = dict(entry)
                    hit["segment_id"] = seg["id"]
                    hit["segment_file"] = seg["file"]
                    history.append(hit)
        entries.sort(key=lambda e: int(e.get("seq", 0)))
        history.sort(key=lambda e: int(e.get("seq", 0)))
        eff = self._effective(entries)
        view = eff.get(barcode)

        missing_info: list[dict[str, Any]] = []
        for seg in missing_segs:
            basis = seg.get("basis")
            barcodes = basis.get("barcodes") if isinstance(basis, dict) else None
            node = barcodes.get(barcode) if isinstance(barcodes, dict) else None
            missing_info.append(
                {
                    "id": seg["id"],
                    "file": seg.get("file"),
                    "status": seg.get("status"),
                    "entry_count": int(seg.get("entry_count", 0) or 0),
                    "sealed_at": seg.get("sealed_at"),
                    "has_basis": isinstance(barcodes, dict),
                    "basis_barcode_count": len(barcodes) if isinstance(barcodes, dict) else 0,
                    "hit": node if isinstance(node, dict) else None,
                }
            )
        missing_without_basis = [m for m in missing_info if not m["has_basis"]]
        basis_hits = [m for m in missing_info if m["hit"] is not None]

        result: dict[str, Any] = {
            "barcode": barcode,
            "mode": "emergency",
            "verdict": "pending",
            "status": "pending",
            "verdict_label": "待确认",
            "confidence": "pending",
            "shelf": None,
            "surviving_shelf": None,
            "seq": None,
            "ts": None,
            "source_segment": None,
            "retire": None,
            "history": history,
            "reasons": [],
            "clues": [],
            "missing_segments": missing_info,
            "present_segment_count": len(present_segs),
            "next_action": "请将缺失的原段文件放回 segments/ 并重启服务，再重新查带复核。",
        }
        reasons = result["reasons"]
        clues = result["clues"]

        def src_of(seq: int) -> dict[str, str] | None:
            src = seq_source.get(int(seq))
            return dict(src) if src else None

        if view is not None and view["status"] == "retired":
            # 规则 1：现存段正文里读得到退役记录，直接确认退役。
            retired_event = view["event"]
            rseq = int(retired_event["seq"])
            result.update(
                verdict="confirmed_retired",
                status="retired",
                verdict_label="已确认退役",
                confidence="confirmed",
                seq=rseq,
                ts=retired_event.get("ts"),
                source_segment=src_of(rseq),
                retire={
                    "seq": rseq,
                    "ts": retired_event.get("ts"),
                    "operator": retired_event.get("operator"),
                    "note": retired_event.get("note"),
                    "source_segment": src_of(rseq),
                },
            )
            src = src_of(rseq) or {}
            reasons.append(
                f"现存段 {src.get('segment_file', '?')} 中可读得该条码的退役记录"
                f"（seq {rseq}，{retired_event.get('ts') or '时间未知'}，"
                f"操作员 {retired_event.get('operator') or '值班员'}），按规程确认退役。"
            )
            if missing_info:
                reasons.append(
                    f"另有 {len(missing_info)} 个缺失段；退役为终态，缺失段中的任何记录都不能撤销该退役结论。"
                )
            for m in basis_hits:
                hit = m["hit"] or {}
                if hit.get("r"):
                    clues.append(
                        f"缺失段 {m['file']} 的依据亦含该条码退役索引（seq {hit['r']}），与现存退役记录一致或不冲突。"
                    )
            return result

        if view is not None and view["status"] == "placed":
            # 规则 2：以现存段最新库位为候选，用缺失段依据做排除。
            loc_event = view["event"]
            lseq = int(loc_event["seq"])
            shelf = loc_event.get("shelf")
            source = src_of(lseq)
            result["surviving_shelf"] = shelf
            blockers_retire: list[tuple[dict[str, Any], int]] = []
            blockers_newer_loc: list[tuple[dict[str, Any], int]] = []
            for m in missing_info:
                hit = m["hit"]
                if not hit:
                    continue
                if hit.get("r"):
                    blockers_retire.append((m, int(hit["r"])))
                if hit.get("l") and int(hit["l"]) > lseq:
                    blockers_newer_loc.append((m, int(hit["l"])))

            if missing_without_basis or blockers_retire or blockers_newer_loc:
                result["verdict"] = "pending"
                result["status"] = "pending"
                result["verdict_label"] = "待确认"
                result["confidence"] = "pending"
                reasons.append(
                    f"现存段中该条码的最新库位记录为 {shelf}（seq {lseq}，"
                    f"来源 {source.get('segment_file', '?') if source else '?'}），但缺失段带来了无法排除的风险。"
                )
                for m in missing_without_basis:
                    reasons.append(
                        f"缺失段 {m['file']} 没有留下判断依据，无法排除其中存在该条码的退役记录"
                        f"或 seq 晚于 {lseq} 的库位登记。"
                    )
                for m, r in blockers_retire:
                    reasons.append(
                        f"缺失段 {m['file']} 的封存/归并依据显示该条码存在退役索引（seq {r}）；"
                        "段正文已缺失，无法核验退役记录，不能确认当前库位。"
                    )
                    clues.append(f"线索：{m['file']} 依据 → 退役 seq {r}（正文缺失，未另存副本）。")
                for m, l in blockers_newer_loc:
                    reasons.append(
                        f"缺失段 {m['file']} 的依据显示该条码有更晚的库位登记（seq {l} > {lseq}），"
                        f"现存库位 {shelf} 可能已被覆盖。"
                    )
                    clues.append(f"线索：{m['file']} 依据 → 库位 seq {l}（晚于现存 seq {lseq}）。")
                return result

            result.update(
                verdict="confirmed_location",
                status="placed",
                verdict_label="已确认在架",
                confidence="confirmed",
                shelf=shelf,
                seq=lseq,
                ts=loc_event.get("ts"),
                source_segment=source,
            )
            reasons.append(
                f"现存段 {source.get('segment_file', '?') if source else '?'} 的最新库位记录为 "
                f"{shelf}（seq {lseq}，{loc_event.get('ts') or '时间未知'}）。"
            )
            if missing_info:
                reasons.append(
                    f"全部 {len(missing_info)} 个缺失段均留有完整判断依据，依据条码索引中没有该条码的退役记录，"
                    f"也没有 seq 大于 {lseq} 的库位登记，故排除缺失段风险，确认库位 {shelf}。"
                )
            else:
                reasons.append("没有缺失段，库位按全目录解析确认。")
            return result

        # 现存段完全没有该条码。
        if not missing_info:
            # 理论上应急模式至少有一个缺失段；防御性处理：无缺失即按正常未登记。
            result.update(
                verdict="confirmed_unregistered",
                status="unregistered",
                verdict_label="未登记",
                confidence="confirmed",
            )
            reasons.append("所有段文件均在磁盘上，全目录无该条码记录，确认未登记。")
            return result

        if not missing_without_basis and not basis_hits:
            # 规则 3：所有缺失段依据完整且都不含此条码 → 可确认缺失段也没有。
            result.update(
                verdict="confirmed_unregistered",
                status="unregistered",
                verdict_label="已确认未登记",
                confidence="confirmed",
            )
            reasons.append(
                f"全部 {len(present_segs)} 个现存段中没有该条码记录；"
                f"{len(missing_info)} 个缺失段的判断依据均完整，其条码索引中也没有 {barcode}，"
                "可确认现存段与缺失段都没有该条码，即未登记。"
            )
            return result

        # 规则 4：依据不足或依据显示条码曾在缺失段中 → 待确认。
        result["verdict"] = "pending"
        result["status"] = "pending"
        result["verdict_label"] = "待确认"
        result["confidence"] = "pending"
        reasons.append("现存段中没有该条码的任何记录。")
        for m in basis_hits:
            hit = m["hit"] or {}
            parts = []
            if hit.get("l"):
                parts.append(f"库位 seq {hit['l']}")
            if hit.get("r"):
                parts.append(f"退役 seq {hit['r']}")
            reasons.append(
                f"缺失段 {m['file']} 的判断依据包含该条码（{'、'.join(parts) or '有条码索引'}），"
                "但段正文缺失且不另存副本，无法解析当前库位或退役状态。"
            )
            clues.append(f"线索：{m['file']} 依据 → {'、'.join(parts)}。")
        for m in missing_without_basis:
            reasons.append(
                f"缺失段 {m['file']} 没有留下判断依据，不能确认其中是否存在该条码登记；"
                "按应急规程，除现存段可确认退役的条码外一律标为待确认。"
            )
        return result

    def place(self, barcode: str, shelf: str, operator: str = "") -> dict[str, Any]:
        barcode = _clean_barcode(barcode)
        shelf = _clean_text(shelf, "库位", 80)
        operator = _clean_optional(operator, 80)
        with self.lock:
            self._require_writable_locked()
            eff = self._effective(self._live_entries_locked())
            current = eff.get(barcode)
            if current and current["status"] == "retired":
                raise TapeError("该磁带已退役，退役为终态，不能重新登记库位。")
            entry = self._append_locked(
                {
                    "type": TYPE_LOCATION,
                    "barcode": barcode,
                    "shelf": shelf,
                    "operator": operator or "值班员",
                }
            )
            return entry

    def retire(self, barcode: str, operator: str = "", note: str = "") -> dict[str, Any]:
        barcode = _clean_barcode(barcode)
        operator = _clean_optional(operator, 80)
        note = _clean_optional(note, 240, required=False)
        with self.lock:
            self._require_writable_locked()
            eff = self._effective(self._live_entries_locked())
            current = eff.get(barcode)
            if current is None:
                raise TapeError("该条码在目录中没有任何登记，不能退役。")
            if current["status"] == "retired":
                raise TapeError("该磁带已经退役，无需重复登记。")
            entry = self._append_locked(
                {
                    "type": TYPE_RETIRE,
                    "barcode": barcode,
                    "operator": operator or "值班员",
                    "note": note,
                }
            )
            return entry

    def _append_locked(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._require_writable_locked()
        active = self._active()
        if self.segment_max_entries and int(active.get("entry_count", 0)) >= int(self.segment_max_entries):
            self._seal_active_locked()
            active = self._active()
        seq = int(self._state.get("last_seq", 0)) + 1
        entry = {
            "seq": seq,
            "ts": _now(),
            "type": payload["type"],
            "barcode": payload["barcode"],
            **{k: v for k, v in payload.items() if k not in ("type", "barcode")},
        }
        path = self._segment_path(active)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._state["last_seq"] = seq
        active["entry_count"] = int(active.get("entry_count", 0)) + 1
        self._save_state()
        return entry

    # ------------------------------------------------------------------ 段封存 / 归并
    def _seal_active_locked(self) -> dict[str, Any]:
        active = self._active()
        active_entries = self._read_segment_entries(active)
        active["entry_count"] = len(active_entries)
        # 判断依据随封存结果一起写入清单：后续段文件丢失时仍可用于应急排除。
        active["basis"] = self._basis_from_entries(active_entries)
        active["status"] = "sealed"
        active["sealed_at"] = _now()
        new_seg = self._new_segment_dict("active")
        self._create_segment_file(new_seg)
        self._state["segments"].append(new_seg)
        self._save_state()
        return active

    def seal_active(self) -> dict[str, Any]:
        with self.lock:
            self._require_writable_locked()
            if int(self._active().get("entry_count", 0)) == 0:
                raise TapeError("当前写入段为空，无需封存。")
            return self._seal_active_locked()

    def compact_entries(
        self,
        selected: list[dict[str, Any]],
        all_live: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """去掉段内被较新记录覆盖的条目。

        判断一律以整个目录的 seq 为准（不只局限所选两段）：
        - 退役是终态：该条码的所有库位记录都被退役覆盖，只保留最新一条退役记录；
        - 未退役条码：库位记录被更新的库位记录覆盖时删除旧记录；
        - 旧退役记录被更新退役记录覆盖时删除。
        """
        latest_retire: dict[str, int] = {}
        latest_location: dict[str, int] = {}
        for entry in all_live:
            barcode = entry.get("barcode")
            if not barcode:
                continue
            seq = int(entry.get("seq", 0))
            if entry.get("type") == TYPE_RETIRE:
                latest_retire[barcode] = max(latest_retire.get(barcode, -1), seq)
            elif entry.get("type") == TYPE_LOCATION:
                latest_location[barcode] = max(latest_location.get(barcode, -1), seq)
        kept: list[dict[str, Any]] = []
        for entry in selected:
            barcode = entry.get("barcode")
            seq = int(entry.get("seq", 0))
            etype = entry.get("type")
            if barcode in latest_retire:
                # 退役终态：旧库位不得留在目录里，否则可能被误读为“重新出现”。
                if etype == TYPE_RETIRE and seq == latest_retire[barcode]:
                    kept.append(entry)
            elif etype == TYPE_LOCATION and seq == latest_location.get(barcode, -1):
                kept.append(entry)
        kept.sort(key=lambda e: int(e.get("seq", 0)))
        return kept

    def merge_adjacent(
        self,
        left_id: str,
        right_id: str,
        *,
        simulate_failure: bool = False,
        delay_seconds: float = 0.0,
    ) -> dict[str, Any]:
        """归并相邻两段。写盘失败时原段与期间的登记都保持不变。"""
        with self.lock:
            self._require_writable_locked()
            segs = self._segments()
            live_ids = [seg["id"] for seg in segs]
            if left_id not in live_ids or right_id not in live_ids:
                raise TapeError("所选段不存在，可能已被其他操作归并。")
            if live_ids.index(right_id) != live_ids.index(left_id) + 1:
                raise TapeError("只能归并相邻的两段。")
            left_seg = next(s for s in segs if s["id"] == left_id)
            right_seg = next(s for s in segs if s["id"] == right_id)
            pair_statuses = {left_seg["status"], right_seg["status"]}
            if "active" in pair_statuses:
                active = self._active()
                if int(active.get("entry_count", 0)) == 0:
                    raise TapeError("写入段为空，无法归并；请选择两个已封存段。")
                self._seal_active_locked()
                segs = self._segments()
                live_ids = [seg["id"] for seg in segs]
                if left_id not in live_ids or right_id not in live_ids:
                    raise TapeError("封存写入段后所选段已失效。")
                if live_ids.index(right_id) != live_ids.index(left_id) + 1:
                    raise TapeError("封存写入段后两段不再相邻。")
                left_seg = next(s for s in segs if s["id"] == left_id)
                right_seg = next(s for s in segs if s["id"] == right_id)

            selected_entries = self._read_segment_entries(left_seg) + self._read_segment_entries(right_seg)
            all_live_entries = self._live_entries_locked()
            kept = self.compact_entries(selected_entries, all_live_entries)
            dropped = len(selected_entries) - len(kept)
            old_ids = [left_id, right_id]
            new_id = f"seg-{uuid.uuid4().hex}"
            merged_seg = {
                "id": new_id,
                "file": f"{new_id}.jsonl",
                "status": "sealed",
                "created_at": _now(),
                "sealed_at": _now(),
                "entry_count": len(kept),
                # 判断依据随归并结果生效：只覆盖归并后保留的条目，不复制段正文。
                "basis": self._basis_from_entries(kept),
            }

        self._pending_segments.add(new_id)
        tmp_path = self.segments_dir / f"{new_id}.jsonl.tmp"
        final_path = self.segments_dir / f"{new_id}.jsonl"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                for entry in kept:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            if delay_seconds:
                time.sleep(delay_seconds)
            if simulate_failure:
                raise MergeWriteError("模拟写盘失败（演示）：新段未提交，沿用原两段。")
            os.replace(tmp_path, final_path)
            _fsync_dir(self.segments_dir)
        except MergeWriteError:
            self._pending_segments.discard(new_id)
            self._safe_unlink(tmp_path)
            raise
        except Exception as exc:  # 真正的写盘异常
            self._pending_segments.discard(new_id)
            self._safe_unlink(tmp_path)
            raise MergeWriteError(f"归并写盘失败，沿用原两段：{exc}") from exc

        with self.lock:
            segs = self._segments()
            live_ids = [seg["id"] for seg in segs]
            if left_id not in live_ids or right_id not in live_ids:
                self._pending_segments.discard(new_id)
                self._safe_unlink(final_path)
                raise MergeWriteError("归并期间段结构发生变化，新段未提交，沿用原段。")
            idx_left = live_ids.index(left_id)
            idx_right = live_ids.index(right_id)
            if idx_right != idx_left + 1:
                self._pending_segments.discard(new_id)
                self._safe_unlink(final_path)
                raise MergeWriteError("归并期间两段已不再相邻，新段未提交，沿用原段。")

            new_state = copy.deepcopy(self._state)
            new_segs_state = new_state["segments"]
            new_segs_state[idx_left:idx_right + 1] = [merged_seg]
            try:
                self._save_state(new_state)
            except Exception as exc:
                self._pending_segments.discard(new_id)
                self._safe_unlink(final_path)
                raise MergeWriteError(f"归并清单提交失败，沿用原段：{exc}") from exc
            self._state = new_state
            self._pending_segments.discard(new_id)
            reclaimed = self._gc_locked()

        return {
            "merged_id": new_id,
            "kept_count": len(kept),
            "dropped_count": dropped,
            "old_ids": old_ids,
            "reclaimed": reclaimed,
        }

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _gc_locked(self) -> list[str]:
        """回收不在清单中的旧段。

        盘点快照通过 inventories/<id>/protected/ 下的硬链接仍然可读，
        因此开始盘点时的段文件本身可以在归并后立即回收。
        """
        live = {seg["id"] for seg in self._state["segments"]}
        # 只有“同 inode 的普通文件硬链接”才等价于不复制、可立即回收；
        # 若保护失败退化为软链接或缺失，则保留原段直到盘点结束，保证快照可读。
        keep_for_snapshot: set[str] = set()
        for inv in self._state["inventories"]:
            if inv["status"] != "open":
                continue
            pdir = self._protected_dir(inv["id"])
            for seg_id in inv.get("snapshot", {}).get("segment_ids", []):
                src = self.segments_dir / f"{seg_id}.jsonl"
                if not src.exists():
                    continue
                dst = pdir / f"{seg_id}.jsonl"
                try:
                    hard_linked = (
                        dst.exists()
                        and not dst.is_symlink()
                        and os.path.samefile(str(src), str(dst))
                    )
                except OSError:
                    hard_linked = False
                if not hard_linked:
                    keep_for_snapshot.add(seg_id)
        removed: list[str] = []
        for path in self.segments_dir.glob("seg-*.jsonl"):
            stem = path.stem
            if stem in live or stem in self._pending_segments or stem in keep_for_snapshot:
                continue
            try:
                path.unlink()
                removed.append(stem)
            except OSError:
                self.warnings.append(f"旧段回收失败：{path.name}")
        if removed:
            _fsync_dir(self.segments_dir)
        return removed

    def collect_garbage(self) -> list[str]:
        with self.lock:
            self._require_writable_locked()
            return self._gc_locked()

    # ------------------------------------------------------------------ 盘点
    def _expected_from_entries(self, entries: list[dict[str, Any]]) -> dict[str, str]:
        eff = self._effective(entries)
        return {
            barcode: view["shelf"]
            for barcode, view in eff.items()
            if view["status"] == "placed" and view["shelf"]
        }

    def start_inventory(self, operator: str = "") -> dict[str, Any]:
        """只记录段引用与 seq 栅栏，不复制目录。"""
        operator = _clean_optional(operator, 80)
        with self.lock:
            self._require_writable_locked()
            if int(self._active().get("entry_count", 0)) > 0:
                self._seal_active_locked()
            sealed_ids = [seg["id"] for seg in self._segments() if seg["status"] == "sealed"]
            fence = int(self._state.get("last_seq", 0))
            inv_id = f"inv-{uuid.uuid4().hex}"
            snapshot = {"segment_ids": sealed_ids, "max_seq": fence}
            inv_dir = self.inventories_dir / inv_id
            inv_dir.mkdir(parents=True, exist_ok=False)
            self._protecting_inv_id = inv_id
            try:
                self._protected_dir(inv_id).mkdir(parents=True, exist_ok=False)
                for seg in self._segments():
                    if seg["id"] in sealed_ids:
                        self._protect_segment_file(seg)
            finally:
                self._protecting_inv_id = ""
            snapshot_entries = self._snapshot_entries_locked({"snapshot": snapshot, "id": inv_id})
            expected = self._expected_from_entries(snapshot_entries)
            snapshot_file = {
                "inventory_id": inv_id,
                "created_at": _now(),
                "operator": operator,
                "segment_ids": sealed_ids,
                "max_seq": fence,
                "expected_count": len(expected),
                "note": "只记录开始时的段引用与序号；段文件以硬链接保护，不复制目录条目。",
            }
            self._write_json_atomic(inv_dir / "snapshot.json", snapshot_file)
            inv = {
                "id": inv_id,
                "status": "open",
                "created_at": _now(),
                "closed_at": None,
                "operator": operator,
                "path": f"inventories/{inv_id}",
                "snapshot": snapshot,
                "expected_count": len(expected),
            }
            self._state["inventories"].append(inv)
            self._save_state()
            return inv

    def list_inventories(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(inv) for inv in self._state["inventories"]]

    def get_inventory(self, inv_id: str) -> dict[str, Any]:
        with self.lock:
            for inv in self._state["inventories"]:
                if inv["id"] == inv_id:
                    return dict(inv)
        raise TapeError("盘点会话不存在。")

    def _snapshot_expected_locked(self, inv: dict[str, Any]) -> tuple[dict[str, str], set[str]]:
        entries = self._snapshot_entries_locked(inv)
        expected = self._expected_from_entries(entries)
        eff = self._effective(entries)
        retired_at_start = {b for b, v in eff.items() if v["status"] == "retired"}
        return expected, retired_at_start

    def snapshot_lookup(self, inv_id: str, barcode: str) -> dict[str, Any]:
        """按盘点开始时的目录查带。"""
        barcode = _clean_barcode(barcode)
        with self.lock:
            inv = self.get_inventory(inv_id)
            if inv["status"] != "open":
                raise TapeError("盘点已结束，不再提供开始目录查询。")
            expected, retired_at_start = self._snapshot_expected_locked(inv)
            current = self._effective(self._live_entries_locked()).get(barcode)
            return {
                "barcode": barcode,
                "snapshot_shelf": expected.get(barcode),
                "retired_at_start": barcode in retired_at_start,
                "current": current,
            }

    def check_inventory(
        self,
        inv_id: str,
        barcode: str,
        found: bool,
        operator: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        barcode = _clean_barcode(barcode)
        operator = _clean_optional(operator, 80)
        note = _clean_optional(note, 240)
        with self.lock:
            self._require_writable_locked()
            inv = self.get_inventory(inv_id)
            if inv["status"] != "open":
                raise TapeError("盘点已结束，不能继续登记扫描。")
            expected, retired_at_start = self._snapshot_expected_locked(inv)
            current = self._effective(self._live_entries_locked()).get(barcode)
            current_shelf = current["shelf"] if current and current["status"] == "placed" else None
            current_status = current["status"] if current else None

            if found:
                if barcode in retired_at_start:
                    result = "retired_at_start"
                elif barcode not in expected:
                    result = "unexpected"
                elif current is None or current["status"] == "retired":
                    result = "retired_since"
                elif current_shelf == expected[barcode]:
                    result = "found"
                else:
                    result = "relocated"
            else:
                if barcode not in expected:
                    raise TapeError("该条码不在开始盘点时的目录中，无需登记“未见”。")
                result = "missing"

            record = {
                "ts": _now(),
                "barcode": barcode,
                "found": bool(found),
                "expected_shelf": expected.get(barcode),
                "current_shelf": current_shelf,
                "current_status": current_status,
                "retired_at_start": barcode in retired_at_start,
                "result": result,
                "operator": operator or "值班员",
                "note": note,
            }
            checks_path = self.inventories_dir / inv_id / "checks.jsonl"
            with open(checks_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            return record

    def _read_checks(self, inv_id: str) -> list[dict[str, Any]]:
        path = self.inventories_dir / inv_id / "checks.jsonl"
        if not path.exists():
            return []
        checks: list[dict[str, Any]] = []
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    checks.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
        return checks

    def inventory_progress(self, inv_id: str) -> dict[str, Any]:
        with self.lock:
            inv = self.get_inventory(inv_id)
            checks = self._read_checks(inv_id)
            status = inv["status"]
            if status == "open":
                expected, retired_at_start = self._snapshot_expected_locked(inv)
            else:
                expected, retired_at_start = {}, set()

            latest_by_expected: dict[str, dict[str, Any]] = {}
            extras: dict[str, dict[str, Any]] = {}
            for check in checks:
                barcode = check.get("barcode", "")
                if barcode in expected:
                    latest_by_expected[barcode] = check
                else:
                    extras[barcode] = check

            rows = []
            counts = {"pending": 0, "found": 0, "relocated": 0, "missing": 0, "retired_since": 0}
            for barcode, shelf in sorted(expected.items(), key=lambda kv: (kv[1], kv[0])):
                check = latest_by_expected.get(barcode)
                if check is None:
                    row_status = "pending"
                else:
                    row_status = check.get("result", "unknown")
                if row_status in counts:
                    counts[row_status] += 1
                else:
                    counts.setdefault(row_status, 0)
                    counts[row_status] += 1
                rows.append(
                    {
                        "barcode": barcode,
                        "shelf": shelf,
                        "status": row_status,
                        "check": check,
                    }
                )
            extras_rows = [extras[b] for b in sorted(extras)]
            total_checked = len(expected) - counts["pending"]
            return {
                "inventory": inv,
                "expected": rows,
                "expected_count": len(expected),
                "stats": {
                    **counts,
                    "total": len(expected),
                    "checked": total_checked,
                    "extra": len(extras_rows),
                },
                "extras": extras_rows,
                "closed": status != "open",
            }

    def close_inventory(self, inv_id: str) -> dict[str, Any]:
        with self.lock:
            self._require_writable_locked()
            inv = None
            for candidate in self._state["inventories"]:
                if candidate["id"] == inv_id:
                    inv = candidate
                    break
            if inv is None:
                raise TapeError("盘点会话不存在。")
            if inv["status"] != "open":
                raise TapeError("该盘点已经结束。")
            inv["status"] = "closed"
            inv["closed_at"] = _now()
            self._release_protected_locked(inv)
            self._save_state()
            # 正在归并（写盘阶段不持锁）时先不回收，归并提交后会自行回收。
            if self._pending_segments:
                return {"inventory": dict(inv), "reclaimed": []}
            reclaimed = self._gc_locked()
            return {"inventory": dict(inv), "reclaimed": reclaimed}


def _clean_text(value: str | None, label: str, max_len: int) -> str:
    text = (value or "").strip()
    if not text:
        raise TapeError(f"{label}不能为空。")
    if len(text) > max_len:
        raise TapeError(f"{label}过长（最多 {max_len} 个字符）。")
    if any(ch in text for ch in "\r\n\t"):
        raise TapeError(f"{label}不能包含换行或制表符。")
    return text


def _clean_optional(value: str | None, max_len: int, *, required: bool = False) -> str:
    text = (value or "").strip()
    if len(text) > max_len:
        raise TapeError(f"输入过长（最多 {max_len} 个字符）。")
    if any(ch in text for ch in "\r\n\t"):
        raise TapeError("输入不能包含换行或制表符。")
    return text


def _clean_barcode(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        raise TapeError("条码不能为空。")
    if len(text) > 64:
        raise TapeError("条码过长（最多 64 个字符）。")
    if any(ch in text for ch in "/\\\r\n\t"):
        raise TapeError("条码不能包含斜杠、反斜杠或控制字符。")
    return text
