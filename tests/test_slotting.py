"""墙板开槽排槽引擎单元测试：区间推算、录入校验、最优排槽、已锁槽与失败原因。"""

import unittest

from app.engine import ReadingIn, point_intervals
from app.slotting import (
    MAX_PIPES,
    PipeIn,
    Segment,
    SlotInputError,
    build_segments,
    parse_params,
    parse_pipes,
    plan_piece,
)


def R(code, a, b, direction, value, error):
    return ReadingIn(code=code, point_a=a, point_b=b, direction=direction,
                     value_mm=value, error_mm=error)


def seg(seq, low, high, name=None, clear=100.0):
    """直接构造扩出段 [low, high]（clear 仅用于展示）。"""
    half = clear / 2.0
    mid = (low + high) / 2.0
    return Segment(seq=seq, name=name or f"P{seq}", clear_width_mm=clear,
                   center_low_mm=mid - 0.0, center_high_mm=mid + 0.0,
                   seg_low_mm=low, seg_high_mm=high)


class PointIntervalsTest(unittest.TestCase):
    def test_intervals_from_order_version_readings(self):
        readings = [
            R("R1", "A", "B", "AB", 1000, 0.5),
            R("R2", "B", "C", "AB", 2000, 0.5),
            R("R3", "A", "C", "AB", 3001, 1),
        ]
        out = point_intervals(readings, "A", ["A", "B", "C", "D"])
        self.assertEqual(out["A"], (0.0, 0.0))
        self.assertAlmostEqual(out["B"][0], 999.5, places=3)
        self.assertAlmostEqual(out["B"][1], 1000.5, places=3)
        # 链式 [2999,3001] 与直接读数 [3000,3002] 取紧界
        self.assertAlmostEqual(out["C"][0], 3000.0, places=3)
        self.assertAlmostEqual(out["C"][1], 3001.0, places=3)
        # 未知点 -> 无界
        self.assertEqual(out["D"], (None, None))

    def test_conflict_readings_return_none(self):
        readings = [
            R("R1", "A", "B", "AB", 1000, 1),
            R("R2", "B", "C", "AB", 500, 1),
            R("R3", "A", "C", "AB", 1400, 1),
        ]
        self.assertIsNone(point_intervals(readings, "A", ["B"]))


class ParseTest(unittest.TestCase):
    def test_params_validation(self):
        self.assertEqual(parse_params("260", "80"), (260.0, 80.0))
        with self.assertRaises(SlotInputError):
            parse_params("0", "80")      # 单槽限宽必须 > 0
        with self.assertRaises(SlotInputError):
            parse_params("260", "-1")    # 留料不能为负
        with self.assertRaises(SlotInputError):
            parse_params("abc", "80")

    def test_pipes_limit_24_and_empty(self):
        rows = [{"name": "B", "clear_width_mm": 10}] * (MAX_PIPES + 1)
        with self.assertRaises(SlotInputError) as ctx:
            parse_pipes(rows)
        self.assertTrue(any("24" in e for e in ctx.exception.errors))
        with self.assertRaises(SlotInputError):
            parse_pipes([])
        with self.assertRaises(SlotInputError):
            parse_pipes([{"name": "", "clear_width_mm": ""}])

    def test_pipes_skip_blank_rows_and_renumber(self):
        pipes = parse_pipes([
            {"name": "", "clear_width_mm": ""},
            {"name": "B", "clear_width_mm": "120"},
            {"name": "C", "clear_width_mm": "150"},
        ])
        self.assertEqual([(p.seq, p.name) for p in pipes], [(1, "B"), (2, "C")])
        with self.assertRaises(SlotInputError):
            parse_pipes([{"name": "B", "clear_width_mm": "x"}])
        with self.assertRaises(SlotInputError):
            parse_pipes([{"name": "B", "clear_width_mm": "0"}])

    def test_build_segments_unknown_and_unbounded(self):
        pipes = [PipeIn(seq=1, name="ZZ", clear_width_mm=100)]
        with self.assertRaises(SlotInputError) as ctx:
            build_segments(pipes, {}, {"A", "B"}, "A")
        self.assertIn("不在领用版读数中", ctx.exception.errors[0])

        pipes = [PipeIn(seq=1, name="B", clear_width_mm=100)]
        with self.assertRaises(SlotInputError) as ctx:
            build_segments(pipes, {"B": (None, None)}, {"A", "B"}, "A")
        self.assertIn("无界", ctx.exception.errors[0])

    def test_build_segments_expands_half_clear_width(self):
        pipes = [PipeIn(seq=1, name="B", clear_width_mm=120)]
        segs = build_segments(pipes, {"B": (999.5, 1000.5)}, {"A", "B"}, "A")
        self.assertEqual(len(segs), 1)
        self.assertAlmostEqual(segs[0].seg_low_mm, 939.5, places=3)
        self.assertAlmostEqual(segs[0].seg_high_mm, 1060.5, places=3)


class PlanPieceTest(unittest.TestCase):
    def test_basic_slots_match_expanded_segments(self):
        segs = [seg(1, 939.5, 1060.5), seg(2, 2925, 3076), seg(3, 4449, 4551.5)]
        plan = plan_piece(segs, [], 260, 80, 5298.5)
        self.assertTrue(plan["ok"], plan["reasons"])
        self.assertEqual(plan["new_slot_count"], 3)
        got = [(s["start_mm"], s["end_mm"]) for s in plan["slots"]]
        self.assertEqual(got, [(939.5, 1060.5), (2925.0, 3076.0), (4449.0, 4551.5)])
        # 板首 / 槽间 / 板尾留料
        self.assertEqual(plan["leftover_mm"][0], 939.5)
        self.assertEqual(plan["leftover_mm"][-1], 747.0)
        self.assertTrue(all(g >= 80 for g in plan["leftover_mm"]))

    def test_close_pipes_merge_into_one_slot(self):
        segs = [seg(1, 100, 200), seg(2, 250, 350)]
        plan = plan_piece(segs, [], 300, 50, 2000)
        self.assertTrue(plan["ok"])
        self.assertEqual(plan["new_slot_count"], 1)
        self.assertEqual((plan["slots"][0]["start_mm"], plan["slots"][0]["end_mm"]),
                         (100.0, 350.0))
        self.assertEqual(len(plan["slots"][0]["pipes"]), 2)

    def test_min_count_then_min_total_width(self):
        # 两种 2 槽排法：{A,B}+{C} 总宽 23；{A}+{B,C} 总宽 22 -> 取后者
        segs = [seg(1, 100, 200), seg(2, 220, 230), seg(3, 240, 340)]
        plan = plan_piece(segs, [], 140, 0, 2000)
        self.assertTrue(plan["ok"], plan["reasons"])
        self.assertEqual(plan["new_slot_count"], 2)
        got = [(s["start_mm"], s["end_mm"]) for s in plan["slots"]]
        self.assertEqual(got, [(100.0, 200.0), (220.0, 340.0)])
        self.assertAlmostEqual(plan["new_total_width_mm"], 220.0, places=3)

    def test_gap_forces_regrouping(self):
        # 贪心向左装会得到 [10,28]+[29,39]（槽间 1 < 7 不可行）；
        # 最优可行为 {A}+{B,C}：槽间 7 恰好满足留料
        segs = [seg(1, 10, 20), seg(2, 27, 28), seg(3, 29, 39)]
        plan = plan_piece(segs, [], 18, 7, 2000)
        self.assertTrue(plan["ok"], plan["reasons"])
        got = [(s["start_mm"], s["end_mm"]) for s in plan["slots"]]
        self.assertEqual(got, [(10.0, 20.0), (27.0, 39.0)])

    def test_segment_wider_than_slot_limit_fails(self):
        plan = plan_piece([seg(1, 100, 500)], [], 300, 50, 2000)
        self.assertFalse(plan["ok"])
        self.assertIn("单槽限宽", plan["reasons"][0])

    def test_board_end_leftover_fails(self):
        plan = plan_piece([seg(1, 10, 60)], [], 300, 50, 2000)
        self.assertFalse(plan["ok"])
        self.assertIn("板端最小留料", plan["reasons"][0])
        plan2 = plan_piece([seg(1, 1900, 1960)], [], 300, 50, 2000)
        self.assertFalse(plan2["ok"])
        self.assertIn("板端最小留料", plan2["reasons"][0])

    def test_board_len_uses_order_low_bound(self):
        # 板长按原单下限：槽止不得超过 下限-留料
        plan = plan_piece([seg(1, 900, 950)], [], 300, 50, 1000)
        self.assertTrue(plan["ok"])
        self.assertLessEqual(plan["slots"][-1]["end_mm"], 950)

    def test_locked_slot_accepts_fitting_pipe_zero_new(self):
        locked = [(939.5, 1060.5)]
        segs = [seg(1, 949.5, 1050.5)]  # 收窄后仍落入已锁槽
        plan = plan_piece(segs, locked, 260, 80, 5298.5)
        self.assertTrue(plan["ok"], plan["reasons"])
        self.assertEqual(plan["new_slot_count"], 0)
        self.assertEqual(plan["new_total_width_mm"], 0.0)
        self.assertTrue(plan["slots"][0]["locked"])
        self.assertEqual(len(plan["slots"][0]["pipes"]), 1)

    def test_locked_slot_collision_fails_with_reason(self):
        locked = [(939.5, 1060.5)]
        segs = [seg(1, 924.5, 1075.5)]  # 与已锁槽相交但未被容纳
        plan = plan_piece(segs, locked, 260, 80, 5298.5)
        self.assertFalse(plan["ok"])
        self.assertIn("已锁槽", plan["reasons"][0])
        self.assertIn("相交", plan["reasons"][0])

    def test_locked_slot_counts_into_leftover(self):
        locked = [(500.0, 600.0)]
        segs = [seg(1, 700, 800)]
        plan = plan_piece(segs, locked, 300, 50, 2000)
        self.assertTrue(plan["ok"], plan["reasons"])
        self.assertEqual(plan["new_slot_count"], 1)
        # 留料序列含已锁槽两侧：板首 500、槽间 100、板尾 1200
        self.assertEqual(plan["leftover_mm"], [500.0, 100.0, 1200.0])
        # 新管距已锁槽不足留料 -> 失败
        plan2 = plan_piece([seg(1, 620, 700)], locked, 300, 50, 2000)
        self.assertFalse(plan2["ok"])
        self.assertIn("留料不足", plan2["reasons"][0])

    def test_new_slot_between_locked_slots(self):
        locked = [(100.0, 200.0), (600.0, 700.0)]
        segs = [seg(1, 300, 400)]
        plan = plan_piece(segs, locked, 300, 50, 2000)
        self.assertTrue(plan["ok"], plan["reasons"])
        self.assertEqual(plan["new_slot_count"], 1)
        self.assertEqual(
            [(s["start_mm"], s["end_mm"], s["locked"]) for s in plan["slots"]],
            [(100.0, 200.0, True), (300.0, 400.0, False), (600.0, 700.0, True)],
        )

    def test_region_packing_failure_reports_reason(self):
        # 自由区段 [50, 350] 内两根管各自需 200 宽槽，槽间还要 50 留料 -> 排不下
        locked = [(0.0, 0.0 + 0)]  # 占位无意义，改用空锁
        segs = [seg(1, 50, 250), seg(2, 260, 350)]
        plan = plan_piece(segs, [], 200, 50, 400)
        # 两管扩出段合并 300 > 200 须分两槽，但槽间留料 10 < 50 -> 不可行
        self.assertFalse(plan["ok"])
        self.assertTrue(any("排不下" in r for r in plan["reasons"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
