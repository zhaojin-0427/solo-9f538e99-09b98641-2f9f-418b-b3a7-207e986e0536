"""墙板开槽排槽引擎（纯 Python，不依赖 Flask / SQLite）。

业务模型
--------
一张领用单对应若干件墙板（件号 1..领用件数），所有件共用同一份「开槽单」：
木工录入最多 ``MAX_PIPES`` 根管的**管心点名**（核尺基准线上的点标签）与**所需净宽**，
再填**单槽限宽**与**最小留料宽**（单位均 mm）。

- 管心区间：用**领用时那版读数**推算管心点相对板起点的区间 ``[c_lo, c_hi]``；
  向左右各放半个净宽，扩出整段 ``[c_lo - w/2, c_hi + w/2]`` 必须由**同一个槽**容纳。
- 板长按**原单下限**算；板两端与相邻槽之间都至少留 ``min_leftover`` 的板料。
- 每件分别排槽：先求**新增槽数最少**，同数时取**新增总槽宽最小**的排法。
- 开锯前可锁定某件的槽位；改管位后已锁槽**起止刻度固定**、仍可容纳新管、
  并计入留料约束；排不下时给出中文原因，调用方保持原加工单不变。

排槽算法：已锁槽把板面切成若干自由区段；能落入已锁槽的管直接归入（新增槽为 0，
目标函数不变差）；其余管按扩出段左端点排序后，在每个自由区段内做
``(槽数, 总槽宽, 末槽右端)`` 的 Pareto 动态规划 —— 同一槽容纳的管在排序后必为
连续段（槽互不相交且槽间留料非负，交换论证可证），因此该 DP 是精确的。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Iterable

EPS = 1e-7
#: 一单最多录入的管数（需求约定）。
MAX_PIPES = 24
#: 展示 / 落库保留的小数位数。
MM_DIGITS = 3


def mm3(value: float | None, digits: int = MM_DIGITS) -> float | None:
    if value is None:
        return None
    return round(float(value) + 0.0, digits)


class SlotInputError(ValueError):
    """录入不合法；``errors`` 为面向用户的中文错误列表（HTTP 400）。"""

    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


class SlotPlanError(ValueError):
    """排不下；``reasons`` 为面向用户的中文原因列表（HTTP 422，原加工单照用）。"""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


@dataclass(frozen=True)
class PipeIn:
    seq: int
    name: str           # 管心点名（基准线点标签）
    clear_width_mm: float  # 所需净宽


@dataclass(frozen=True)
class Segment:
    """一根管的扩出段（槽必须整段容纳）。"""

    seq: int
    name: str
    clear_width_mm: float
    center_low_mm: float
    center_high_mm: float
    seg_low_mm: float
    seg_high_mm: float


# ---------------------------------------------------------------------------
# 录入解析
# ---------------------------------------------------------------------------

def _num(raw: Any, label: str, errors: list[str], *, positive: bool = False,
         non_negative: bool = False) -> float | None:
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        errors.append(f"{label}缺少数值")
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        errors.append(f"{label}的数值“{raw}”不是有效毫米数")
        return None
    if math.isnan(value) or math.isinf(value):
        errors.append(f"{label}的数值“{raw}”超出范围")
        return None
    if positive and value <= 0:
        errors.append(f"{label}必须大于 0")
        return None
    if non_negative and value < 0:
        errors.append(f"{label}不能为负")
        return None
    if value > 1_000_000:
        errors.append(f"{label}的数值过大（{value} mm），请确认单位")
        return None
    return value


def parse_params(max_slot_width: Any, min_leftover: Any) -> tuple[float, float]:
    """解析单槽限宽 / 最小留料宽。"""
    errors: list[str] = []
    w = _num(max_slot_width, "单槽限宽", errors, positive=True)
    m = _num(min_leftover, "最小留料宽", errors, non_negative=True)
    if errors:
        raise SlotInputError(errors)
    return float(w), float(m)


def parse_pipes(rows: Iterable[dict[str, Any]]) -> list[PipeIn]:
    """解析管位行；空行（点名与净宽都空）跳过，序号按顺序重排 1..n。"""
    errors: list[str] = []
    pipes: list[PipeIn] = []
    for i, row in enumerate(rows, start=1):
        name = str(row.get("name") or "").strip()
        raw_w = row.get("clear_width_mm")
        if not name and (raw_w is None or str(raw_w).strip() == ""):
            continue  # 完全空行跳过
        label = f"第 {len(pipes) + 1} 根管"
        if not name:
            errors.append(f"{label}：缺少管心点名")
            continue
        if len(name) > 40:
            errors.append(f"{label}：管心点名“{name}”过长（≤40 字）")
            continue
        w = _num(raw_w, f"{label}（点 {name}）的所需净宽", errors, positive=True)
        if w is None:
            continue
        pipes.append(PipeIn(seq=len(pipes) + 1, name=name, clear_width_mm=w))
    if len(pipes) > MAX_PIPES:
        errors.append(f"管数最多 {MAX_PIPES} 根，当前 {len(pipes)} 根")
    if not pipes and not errors:
        errors.append("至少录入 1 根管（管心点名 + 所需净宽）")
    if errors:
        raise SlotInputError(errors)
    return pipes


def build_segments(
    pipes: list[PipeIn],
    intervals: dict[str, tuple[float | None, float | None]],
    known_points: set[str],
    origin: str,
) -> list[Segment]:
    """把管位 + 管心区间合成扩出段；点不存在 / 推算无界时抛 SlotInputError。"""
    errors: list[str] = []
    segments: list[Segment] = []
    for p in pipes:
        if p.name != origin and p.name not in known_points:
            errors.append(f"管 {p.seq}（点 {p.name}）：该点不在领用版读数中，请核对点名")
            continue
        low, high = intervals.get(p.name, (None, None))
        if low is None or high is None:
            errors.append(
                f"管 {p.seq}（点 {p.name}）：相对板起点 {origin} 推算无界"
                "（读数链断开），无法用领用版读数定位"
            )
            continue
        half = p.clear_width_mm / 2.0
        segments.append(
            Segment(
                seq=p.seq,
                name=p.name,
                clear_width_mm=p.clear_width_mm,
                center_low_mm=low,
                center_high_mm=high,
                seg_low_mm=low - half,
                seg_high_mm=high + half,
            )
        )
    if errors:
        raise SlotInputError(errors)
    return segments


# ---------------------------------------------------------------------------
# 排槽
# ---------------------------------------------------------------------------

def _pareto(states: list[tuple]) -> list[tuple]:
    """按 (槽数, 总槽宽, 末槽右端) 三元组做 Pareto 裁剪（小者优）。"""
    keep: list[tuple] = []
    for s in states:
        dominated = False
        for t in states:
            if t is s:
                continue
            if (t[0] <= s[0] and t[1] <= s[1] + EPS and t[2] <= s[2] + EPS
                    and (t[0] < s[0] or t[1] < s[1] - EPS or t[2] < s[2] - EPS)):
                dominated = True
                break
        if not dominated and s not in keep:
            keep.append(s)
    return keep


def _solve_region(
    segs: list[Segment], max_slot_width: float, min_gap: float
) -> list[tuple[float, float, list[Segment]]] | None:
    """一个自由区段内的精确排槽。

    ``segs`` 已按扩出段左端点排序；同一槽容纳的管必为连续段。
    返回 ``[(槽起, 槽止, [管...]), ...]``；无可行排法返回 ``None``。
    目标：先槽数最少，再总槽宽最小。
    """
    m = len(segs)
    if m == 0:
        return []
    # dp[j] = 前 j 根管的 Pareto 状态列表；(槽数, 总宽, 末槽右端, 分组)
    dp: list[list[tuple]] = [[] for _ in range(m + 1)]
    dp[0] = [(0, 0.0, -math.inf, ())]
    for j in range(1, m + 1):
        cands: list[tuple] = []
        hi = -math.inf
        for k in range(j - 1, -1, -1):
            hi = max(hi, segs[k].seg_high_mm)
            lo = segs[k].seg_low_mm
            w_slot = hi - lo
            if w_slot > max_slot_width + EPS:
                break  # k 再左移跨度只会更大
            for count, width, end, groups in dp[k]:
                if k > 0 and lo - end < min_gap - EPS:
                    continue  # 与上一槽之间留料不足
                cands.append(
                    (count + 1, width + w_slot, hi, groups + ((lo, hi, k, j),))
                )
        dp[j] = _pareto(cands)
    if not dp[m]:
        return None
    best = min(dp[m], key=lambda s: (s[0], s[1]))
    return [(lo, hi, list(segs[k:j])) for lo, hi, k, j in best[3]]


def _free_regions(
    locked: list[tuple[float, float]], board_len: float, min_gap: float
) -> list[tuple[float, float]]:
    """已锁槽把 [min_gap, board_len - min_gap] 切成若干自由区段。"""
    regions: list[tuple[float, float]] = []
    cur = min_gap
    for s, e in sorted(locked):
        regions.append((cur, s - min_gap))
        cur = e + min_gap
    regions.append((cur, board_len - min_gap))
    return [(a, b) for a, b in regions if b - a >= -EPS]


def plan_piece(
    segments: list[Segment],
    locked_slots: list[tuple[float, float]],
    max_slot_width: float,
    min_leftover: float,
    board_len: float,
) -> dict[str, Any]:
    """排一件墙板。返回可直接序列化的排槽结果（ok=False 时带 reasons）。"""
    reasons: list[str] = []
    locked = sorted((mm3(s), mm3(e)) for s, e in locked_slots)

    # 1) 单管可排性：扩出段宽度 ≤ 单槽限宽；整段落在板端留料之内。
    for g in segments:
        w = g.seg_high_mm - g.seg_low_mm
        if w > max_slot_width + EPS:
            reasons.append(
                f"管 {g.seq}（点 {g.name}）：扩出段宽 {mm3(w)} mm"
                f"（区间 {mm3(g.center_low_mm)}~{mm3(g.center_high_mm)} ± 净宽一半）"
                f"超过单槽限宽 {mm3(max_slot_width)} mm，任何槽都容纳不下"
            )
        if g.seg_low_mm < min_leftover - EPS or g.seg_high_mm > board_len - min_leftover + EPS:
            reasons.append(
                f"管 {g.seq}（点 {g.name}）：扩出段 [{mm3(g.seg_low_mm)}, "
                f"{mm3(g.seg_high_mm)}] 超出板端最小留料 {mm3(min_leftover)} mm"
                f"（板长按原单下限 {mm3(board_len)} mm 计）"
            )
    if reasons:
        return _failed(reasons, board_len)

    # 2) 能落入已锁槽的管直接归入（新增槽为 0，目标函数不会更差）。
    remaining: list[Segment] = []
    locked_pipes: dict[int, list[Segment]] = {i: [] for i in range(len(locked))}
    for g in segments:
        placed = False
        for i, (s, e) in enumerate(locked):
            if g.seg_low_mm >= s - EPS and g.seg_high_mm <= e + EPS:
                locked_pipes[i].append(g)
                placed = True
                break
        if not placed:
            remaining.append(g)

    # 3) 其余管必须完整落在某个自由区段内。
    regions = _free_regions(locked, board_len, min_leftover)
    region_of: dict[int, int] = {}
    for g in remaining:
        home = None
        for ri, (a, b) in enumerate(regions):
            if g.seg_low_mm >= a - EPS and g.seg_high_mm <= b + EPS:
                home = ri
                break
        if home is None:
            reasons.append(_unplaceable_reason(g, locked, min_leftover, board_len))
        else:
            region_of[g.seq] = home
    if reasons:
        return _failed(reasons, board_len)

    # 4) 每个自由区段独立精确求解（槽不能跨已锁槽，目标可加，独立即全局最优）。
    new_slots: list[tuple[float, float, list[Segment]]] = []
    for ri, (a, b) in enumerate(regions):
        segs = sorted(
            (g for g in remaining if region_of.get(g.seq) == ri),
            key=lambda g: (g.seg_low_mm, g.seg_high_mm),
        )
        solved = _solve_region(segs, max_slot_width, min_leftover)
        if solved is None:
            total = mm3(sum(g.seg_high_mm - g.seg_low_mm for g in segs))
            reasons.append(
                f"自由区段 [{mm3(a)}, {mm3(b)}]（宽 {mm3(b - a)} mm）内的 "
                f"{len(segs)} 根管排不下：单槽限宽 {mm3(max_slot_width)} mm、"
                f"槽间留料 {mm3(min_leftover)} mm 约束下无可行排法"
                f"（这些管的扩出段合计 {total} mm，还需槽间留料）"
            )
        else:
            new_slots.extend(solved)
    if reasons:
        return _failed(reasons, board_len)

    # 5) 汇总：已锁槽（刻度固定）+ 新增槽，按起点排序输出。
    slots: list[dict[str, Any]] = []
    for (s, e), pipes in zip(locked, locked_pipes.values()):
        slots.append(_slot_dict(s, e, True, pipes))
    for lo, hi, pipes in new_slots:
        slots.append(_slot_dict(lo, hi, False, pipes))
    slots.sort(key=lambda s: (s["start_mm"], s["end_mm"]))

    leftover = [slots[0]["start_mm"]] if slots else [board_len]
    for prev, nxt in zip(slots, slots[1:]):
        leftover.append(mm3(nxt["start_mm"] - prev["end_mm"]))
    if slots:
        leftover.append(mm3(board_len - slots[-1]["end_mm"]))

    return {
        "ok": True,
        "reasons": [],
        "slots": slots,
        "new_slot_count": len(new_slots),
        "new_total_width_mm": mm3(sum(e - s for s, e, _ in new_slots)),
        "leftover_mm": leftover,
        "board_len_mm": mm3(board_len),
    }


def _slot_dict(start: float, end: float, locked: bool, pipes: list[Segment]) -> dict:
    return {
        "start_mm": mm3(start),
        "end_mm": mm3(end),
        "width_mm": mm3(end - start),
        "locked": locked,
        "pipes": [
            {
                "seq": g.seq,
                "name": g.name,
                "clear_width_mm": mm3(g.clear_width_mm),
                "center_low_mm": mm3(g.center_low_mm),
                "center_high_mm": mm3(g.center_high_mm),
                "seg_low_mm": mm3(g.seg_low_mm),
                "seg_high_mm": mm3(g.seg_high_mm),
            }
            for g in sorted(pipes, key=lambda x: x.seq)
        ],
    }


def _failed(reasons: list[str], board_len: float) -> dict[str, Any]:
    return {
        "ok": False,
        "reasons": reasons,
        "slots": [],
        "new_slot_count": 0,
        "new_total_width_mm": 0.0,
        "leftover_mm": [],
        "board_len_mm": mm3(board_len),
    }


def _unplaceable_reason(
    g: Segment, locked: list[tuple[float, float]], min_gap: float, board_len: float
) -> str:
    base = f"管 {g.seq}（点 {g.name}）：扩出段 [{mm3(g.seg_low_mm)}, {mm3(g.seg_high_mm)}]"
    for s, e in locked:
        if g.seg_low_mm < e - EPS and g.seg_high_mm > s + EPS:
            return (
                f"{base} 与已锁槽 [{mm3(s)}, {mm3(e)}] 相交但未被其容纳；"
                "已锁槽起止刻度固定，请调整管位或先解锁重排"
            )
    for s, e in locked:
        if g.seg_high_mm <= s + EPS and s - g.seg_high_mm < min_gap - EPS:
            return (
                f"{base} 与右侧已锁槽 [{mm3(s)}, {mm3(e)}] 之间的留料不足 "
                f"{mm3(min_gap)} mm"
            )
        if g.seg_low_mm >= e - EPS and g.seg_low_mm - e < min_gap - EPS:
            return (
                f"{base} 与左侧已锁槽 [{mm3(s)}, {mm3(e)}] 之间的留料不足 "
                f"{mm3(min_gap)} mm"
            )
    return f"{base} 在板长 {mm3(board_len)} mm 内找不到可放置的区段"
