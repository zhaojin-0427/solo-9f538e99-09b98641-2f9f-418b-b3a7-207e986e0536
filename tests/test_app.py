"""Flask 端到端自测：页面渲染、演示数据、版本闸门、冲突退回、开单快照与换版追溯。"""

import json
import os
import tempfile
import unittest

from app import create_app


class DemoDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "demo.db")
        cls.app = create_app(db_path=cls.db, seed=True)
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_health_and_pages_render(self):
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        for path in ["/", "/measure", "/wood", "/wood/board/B-101",
                     "/orders", "/orders/new", "/orders/new?board_no=B-101"]:
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"{path} -> {resp.status_code}")

    def test_demo_current_interval_matches_engine(self):
        resp = self.client.get("/api/boards/B-101/current")
        self.assertEqual(resp.status_code, 200)
        b = resp.get_json()["board"]
        self.assertEqual((b["low_mm"], b["high_mm"]), (3000.0, 3001.0))
        self.assertEqual(b["version_no"], 1)

        wood = self.client.get("/wood").get_data(as_text=True)
        self.assertIn("B-101", wood)
        self.assertIn("3000.000 ~ 3001.000", wood)
        # v2 改单草稿存在 -> 木工页有校核中提示，但区间仍是 v1
        self.assertIn("改单 v2 校核中", wood)

    def test_seed_order_snapshot_and_detail(self):
        orders = self.client.get("/api/orders").get_json()["orders"]
        seed_order = next(o for o in orders if o["order_no"] == "LY-20261201-001")
        self.assertEqual((seed_order["snapshot_low_mm"], seed_order["snapshot_high_mm"]),
                         (3000.0, 3001.0))
        page = self.client.get(f"/orders/{seed_order['id']}")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("LY-20261201-001", text)
        self.assertIn("3000.000 ~ 3001.000", text)
        # 快照版本与现行 v1 一致 -> 一致提示
        self.assertIn("完全一致", text)

    def test_unknown_board_404_and_cannot_order(self):
        resp = self.client.get("/wood/board/NO-SUCH-BOARD")
        self.assertEqual(resp.status_code, 404)
        api = self.client.get("/api/boards/NO-SUCH-BOARD/current")
        self.assertEqual(api.status_code, 404)
        resp = self.client.post("/orders", data={
            "board_no": "NO-SUCH-BOARD", "qty": "1", "maker": "x"})
        self.assertEqual(resp.status_code, 400)


class WorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "flow.db")
        cls.app = create_app(db_path=cls.db, seed=False)
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _create_sheet(self, code="HC-TEST-01", name="测试基准线"):
        resp = self.client.post("/measure/sheets", data={
            "sheet_code": code, "baseline_name": name}, follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        loc = resp.headers["Location"]
        vid = int(loc.split("version_id=")[-1])
        return vid

    def _save(self, vid, readings, boards):
        return self.client.post(f"/api/versions/{vid}/save", json={
            "readings": readings, "boards": boards})

    def test_full_publish_order_revision_snapshot_flow(self):
        vid = self._create_sheet()

        readings = [
            {"code": "R1", "point_a": "A", "point_b": "B", "direction": "AB",
             "value_mm": 1000, "error_mm": 1},
            {"code": "R2", "point_a": "B", "point_b": "C", "direction": "AB",
             "value_mm": 2000, "error_mm": 1},
        ]
        boards = [{"board_no": "T-1", "start_point": "A", "end_point": "C",
                   "allowed_width_mm": 10}]
        saved = self._save(vid, readings, boards)
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))

        # 试算
        prev = self.client.post("/api/preview", json={"readings": readings, "boards": boards})
        self.assertEqual(prev.status_code, 200)
        self.assertTrue(prev.get_json()["analysis"]["ok"])
        self.assertEqual(prev.get_json()["analysis"]["boards"][0]["low_mm"], 2998.0)

        # 校核落痕
        chk = self.client.post(f"/api/versions/{vid}/check", json={})
        self.assertEqual(chk.status_code, 200)
        self.assertEqual(chk.get_json()["check_status"], "passed")

        # 发布
        pub = self.client.post(f"/api/versions/{vid}/publish", json={})
        self.assertEqual(pub.status_code, 200, pub.get_data(as_text=True))
        self.assertTrue(pub.get_json()["ok"])

        cur = self.client.get("/api/boards/T-1/current").get_json()["board"]
        self.assertEqual(cur["version_no"], 1)
        self.assertEqual((cur["low_mm"], cur["high_mm"]), (2998.0, 3002.0))

        # 木工页能查到
        wood = self.client.get("/wood?q=T-1").get_data(as_text=True)
        self.assertIn("T-1", wood)

        # 开单：服务端按现行区间快照
        order_resp = self.client.post("/orders", data={
            "board_no": "T-1", "qty": "3", "maker": "李木工", "note": "测试单"},
            follow_redirects=False)
        self.assertEqual(order_resp.status_code, 302)
        order_id = int(order_resp.headers["Location"].rstrip("/").split("/")[-1])
        order = self.client.get(f"/api/orders/{order_id}").get_json()["order"]
        self.assertEqual(order["qty"], 3)
        self.assertEqual((order["snapshot_low_mm"], order["snapshot_high_mm"]),
                         (2998.0, 3002.0))
        self.assertEqual(order["version_no"], 1)

        # 发起改单草稿：发布前木工仍查 v1
        rev = self.client.post(f"/measure/versions/{vid}/revision", follow_redirects=False)
        self.assertEqual(rev.status_code, 302)
        vid2 = int(rev.headers["Location"].split("version_id=")[-1])
        self.assertNotEqual(vid2, vid)
        cur_still = self.client.get("/api/boards/T-1/current").get_json()["board"]
        self.assertEqual(cur_still["version_no"], 1)
        self.assertEqual((cur_still["low_mm"], cur_still["high_mm"]), (2998.0, 3002.0))

        # 修改读数（收紧并改变中心）后发布 v2
        new_readings = [
            {"code": "R1", "point_a": "A", "point_b": "B", "direction": "AB",
             "value_mm": 1000, "error_mm": 0.2},
            {"code": "R2", "point_a": "B", "point_b": "C", "direction": "AB",
             "value_mm": 2005, "error_mm": 0.2},
        ]
        new_boards = [{"board_no": "T-1", "start_point": "A", "end_point": "C",
                       "allowed_width_mm": 2}]
        self.assertEqual(self._save(vid2, new_readings, new_boards).status_code, 200)
        pub2 = self.client.post(f"/api/versions/{vid2}/publish", json={})
        self.assertEqual(pub2.status_code, 200, pub2.get_data(as_text=True))

        cur2 = self.client.get("/api/boards/T-1/current").get_json()["board"]
        self.assertEqual(cur2["version_no"], 2)
        # 新区间中心 3005，半宽 0.4 -> [3004.6, 3005.4]
        self.assertAlmostEqual(cur2["low_mm"], 3004.6, places=3)
        self.assertAlmostEqual(cur2["high_mm"], 3005.4, places=3)

        # 旧单快照保持 v1 原尺寸
        order_after = self.client.get(f"/api/orders/{order_id}").get_json()["order"]
        self.assertEqual((order_after["snapshot_low_mm"], order_after["snapshot_high_mm"]),
                         (2998.0, 3002.0))
        self.assertEqual(order_after["version_no"], 1)

        # 订单详情页出现换版对照提示
        detail = self.client.get(f"/orders/{order_id}").get_data(as_text=True)
        self.assertIn("已换版", detail)
        self.assertIn("2998.000 ~ 3002.000", detail)
        # 板号历史包含两个版本
        history_page = self.client.get("/wood/board/T-1").get_data(as_text=True)
        self.assertIn("v1", history_page)
        self.assertIn("v2", history_page)

    def test_conflict_batch_rejected_and_no_interval(self):
        vid = self._create_sheet(code="HC-CONF-01", name="冲突单")
        readings = [
            {"code": "R01", "point_a": "A", "point_b": "B", "direction": "AB",
             "value_mm": 1000, "error_mm": 1},
            {"code": "R02", "point_a": "B", "point_b": "C", "direction": "AB",
             "value_mm": 500, "error_mm": 1},
            {"code": "R03", "point_a": "A", "point_b": "C", "direction": "AB",
             "value_mm": 1400, "error_mm": 1},
        ]
        boards = [{"board_no": "CF-1", "start_point": "A", "end_point": "C",
                   "allowed_width_mm": 10}]
        self._save(vid, readings, boards)

        chk = self.client.post(f"/api/versions/{vid}/check", json={})
        self.assertEqual(chk.status_code, 200)
        data = chk.get_json()
        self.assertEqual(data["check_status"], "conflict")
        self.assertEqual(set(data["analysis"]["conflict"]["codes"]),
                         {"R01", "R02", "R03"})

        pub = self.client.post(f"/api/versions/{vid}/publish", json={})
        self.assertEqual(pub.status_code, 409)
        self.assertEqual(pub.get_json()["check_status"], "conflict")

        # 没有现行区间 -> 木工查不到、不能开单
        self.assertEqual(self.client.get("/api/boards/CF-1/current").status_code, 404)
        order_resp = self.client.post("/orders", data={
            "board_no": "CF-1", "qty": "1", "maker": ""})
        self.assertEqual(order_resp.status_code, 400)

        # 核尺页仍可打开该草稿并看到冲突报告（落痕）
        page = self.client.get(f"/measure?version_id={vid}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("R01", page.get_data(as_text=True))

    def test_unbounded_and_too_wide_block_publish(self):
        vid = self._create_sheet(code="HC-WIDE-01", name="补测单")
        readings = [
            {"code": "R1", "point_a": "A", "point_b": "B", "direction": "AB",
             "value_mm": 1200, "error_mm": 0.5},
            {"code": "R2", "point_a": "C", "point_b": "D", "direction": "AB",
             "value_mm": 600, "error_mm": 50},
        ]
        boards = [
            {"board_no": "W-1", "start_point": "A", "end_point": "D", "allowed_width_mm": 20},
            {"board_no": "W-2", "start_point": "C", "end_point": "D", "allowed_width_mm": 10},
        ]
        self._save(vid, readings, boards)
        pub = self.client.post(f"/api/versions/{vid}/publish", json={})
        self.assertEqual(pub.status_code, 422)
        statuses = {b["board_no"]: b["status"] for b in pub.get_json()["analysis"]["boards"]}
        self.assertEqual(statuses, {"W-1": "unbounded", "W-2": "too_wide"})
        self.assertEqual(self.client.get("/api/boards/W-1/current").status_code, 404)

    def test_save_validation_errors(self):
        vid = self._create_sheet(code="HC-BAD-01", name="坏单")
        resp = self._save(vid, [
            {"code": "", "point_a": "A", "point_b": "A", "direction": "AB",
             "value_mm": "x", "error_mm": "-1"},
        ], [])
        self.assertEqual(resp.status_code, 400)
        errors = resp.get_json()["errors"]
        self.assertTrue(any("同一点" in e for e in errors))
        self.assertTrue(any("至少需要填写一块板" in e for e in errors))

    def test_publish_readonly_version_rejected(self):
        vid = self._create_sheet(code="HC-RO-01", name="只读单")
        readings = [{"code": "R1", "point_a": "A", "point_b": "B", "direction": "AB",
                     "value_mm": 100, "error_mm": 1}]
        boards = [{"board_no": "RO-1", "start_point": "A", "end_point": "B",
                   "allowed_width_mm": 5}]
        self._save(vid, readings, boards)
        self.assertEqual(self.client.post(f"/api/versions/{vid}/publish", json={}).status_code, 200)
        # 已发布版本不能再次通过保存接口改写
        resp = self.client.post(f"/api/versions/{vid}/save", json={
            "readings": readings, "boards": boards})
        self.assertEqual(resp.status_code, 409)


class SlotFlowTest(unittest.TestCase):
    """墙板开槽单端到端：排槽、锁槽、锁后改管失败、旧页面锁槽退回。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "slots.db")
        self.app = create_app(db_path=self.db, seed=True)
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def _demo_order(self, order_no):
        orders = self.client.get("/api/orders").get_json()["orders"]
        return next(o for o in orders if o["order_no"] == order_no)

    def _save(self, order_id, pipes, max_w=260, min_left=80):
        return self.client.post(f"/api/orders/{order_id}/slots/save", json={
            "max_slot_width_mm": max_w, "min_leftover_mm": min_left,
            "pipes": pipes})

    def test_seed_slot_sheet_present_and_pages_render(self):
        o2 = self._demo_order("LY-20261202-001")
        self.assertEqual(o2["board_no"], "B-103")
        data = self.client.get(f"/api/orders/{o2['id']}/slots").get_json()
        self.assertEqual([p["name"] for p in data["pipes"]], ["B", "C", "D"])
        p1, p2 = data["pieces"]
        # 件 1 已锁 3 槽、件 2 未锁；槽刻度一致
        self.assertEqual(p1["locked_slot_count"], 3)
        self.assertEqual(p1["new_slot_count"], 0)
        self.assertEqual(p2["locked_slot_count"], 0)
        self.assertEqual(p2["new_slot_count"], 3)
        self.assertEqual(
            [(s["start_mm"], s["end_mm"]) for s in p1["slots"]],
            [(939.5, 1060.5), (2925.0, 3076.0), (4449.0, 4551.5)],
        )
        # 板长按原单下限
        self.assertEqual(data["sheet"]["board_len_mm"], o2["snapshot_low_mm"])

        page = self.client.get(f"/orders/{o2['id']}/slots")
        self.assertEqual(page.status_code, 200)
        text = page.get_data(as_text=True)
        self.assertIn("墙板开槽单", text)
        self.assertIn("已锁定", text)
        self.assertIn("939.500", text)
        # 领用单详情页有开槽单入口与摘要
        detail = self.client.get(f"/orders/{o2['id']}").get_data(as_text=True)
        self.assertIn("墙板开槽单", detail)
        self.assertIn("已锁 1 件", detail)

    def test_replan_keeps_locked_slots_then_stale_lock_rejected(self):
        o2 = self._demo_order("LY-20261202-001")
        oid = o2["id"]
        token = self.client.get(f"/api/orders/{oid}/slots").get_json()["sheet"]["plan_token"]

        # 改管位（净宽 150->130）：仍落入已锁槽 -> 新增槽 0，起止刻度固定
        resp = self._save(oid, [
            {"name": "B", "clear_width_mm": 120},
            {"name": "C", "clear_width_mm": 130},
            {"name": "D", "clear_width_mm": 100},
        ])
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertEqual(data["pieces"][0]["new_slot_count"], 0)
        self.assertEqual(
            [(s["start_mm"], s["end_mm"]) for s in data["pieces"][0]["slots"]],
            [(939.5, 1060.5), (2925.0, 3076.0), (4449.0, 4551.5)],
        )
        new_token = data["sheet"]["plan_token"]
        self.assertNotEqual(new_token, token)

        # 旧页面锁槽：令牌已变 -> 409 提示刷新并退回
        stale = self.client.post(f"/api/orders/{oid}/slots/lock",
                                 json={"piece_no": 2, "plan_token": token})
        self.assertEqual(stale.status_code, 409)
        self.assertTrue(stale.get_json()["stale"])
        self.assertIn("刷新", stale.get_json()["error"])
        # 件 2 仍未锁
        data = self.client.get(f"/api/orders/{oid}/slots").get_json()
        self.assertEqual(data["pieces"][1]["locked_slot_count"], 0)

        # 表单路径的旧令牌锁槽同样 409，页面提示刷新
        stale_form = self.client.post(f"/orders/{oid}/slots/lock", data={
            "piece_no": "2", "plan_token": str(token)})
        self.assertEqual(stale_form.status_code, 409)
        self.assertIn("锁槽被退回", stale_form.get_data(as_text=True))

        # 用当前令牌锁件 2 -> 成功
        ok = self.client.post(f"/api/orders/{oid}/slots/lock",
                              json={"piece_no": 2, "plan_token": new_token})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.get_json()["pieces"][1]["locked_slot_count"], 3)

    def test_replan_failure_keeps_original_sheet(self):
        o2 = self._demo_order("LY-20261202-001")
        oid = o2["id"]
        # 锁槽后改管失败：管 2 改到点 B，扩出段与件 1 已锁槽相交但未被容纳
        resp = self._save(oid, [
            {"name": "B", "clear_width_mm": 120},
            {"name": "B", "clear_width_mm": 150},
            {"name": "D", "clear_width_mm": 100},
        ])
        self.assertEqual(resp.status_code, 422)
        reasons = resp.get_json()["reasons"]
        self.assertTrue(any("已锁槽" in r and "相交" in r for r in reasons), reasons)

        # 原加工单照用：管位、槽位、令牌均未变
        data = self.client.get(f"/api/orders/{oid}/slots").get_json()
        self.assertEqual([p["name"] for p in data["pipes"]], ["B", "C", "D"])
        self.assertEqual(data["pieces"][0]["locked_slot_count"], 3)

        # 板端留料失败：管心改到点 E（贴近板尾）
        resp = self._save(oid, [
            {"name": "B", "clear_width_mm": 120},
            {"name": "C", "clear_width_mm": 150},
            {"name": "E", "clear_width_mm": 100},
        ])
        self.assertEqual(resp.status_code, 422)
        self.assertIn("板端最小留料", resp.get_json()["reasons"][0])

        # 录入校验：未知点 400、超 24 根 400、限宽缺失 400
        bad = self._save(oid, [{"name": "ZZ", "clear_width_mm": 100}])
        self.assertEqual(bad.status_code, 400)
        self.assertIn("不在领用版读数中", bad.get_json()["errors"][0])
        too_many = self._save(oid, [{"name": "B", "clear_width_mm": 10}] * 25)
        self.assertEqual(too_many.status_code, 400)
        missing = self.client.post(f"/api/orders/{oid}/slots/save", json={
            "pipes": [{"name": "B", "clear_width_mm": 10}]})
        self.assertEqual(missing.status_code, 400)

    def test_create_slot_sheet_from_scratch_via_form(self):
        o1 = self._demo_order("LY-20261201-001")
        oid = o1["id"]
        # 初始无开槽单
        data = self.client.get(f"/api/orders/{oid}/slots").get_json()
        self.assertIsNone(data["sheet"])
        page = self.client.get(f"/orders/{oid}/slots")
        self.assertEqual(page.status_code, 200)
        self.assertIn("还没有开槽单", page.get_data(as_text=True))

        # 表单保存（B-101 板：管心点 B，区间 [999.5,1000.5]，净宽 120 -> 槽 [939.5,1060.5]）
        resp = self.client.post(f"/orders/{oid}/slots/save", data={
            "max_slot_width_mm": "300", "min_leftover_mm": "50",
            "pipe_name": ["B", ""], "pipe_width": ["120", ""]},
            follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        data = self.client.get(f"/api/orders/{oid}/slots").get_json()
        self.assertEqual(len(data["pieces"]), o1["qty"])
        slot = data["pieces"][0]["slots"][0]
        self.assertEqual((slot["start_mm"], slot["end_mm"]), (939.5, 1060.5))

        # 表单锁槽（件 1）
        token = data["sheet"]["plan_token"]
        lock = self.client.post(f"/orders/{oid}/slots/lock", data={
            "piece_no": "1", "plan_token": str(token)}, follow_redirects=False)
        self.assertEqual(lock.status_code, 302)
        data = self.client.get(f"/api/orders/{oid}/slots").get_json()
        self.assertEqual(data["pieces"][0]["locked_slot_count"], 1)

        # 表单排不下：管心点 A 贴板首 -> 422 页面说明原因、原单照用
        fail = self.client.post(f"/orders/{oid}/slots/save", data={
            "max_slot_width_mm": "300", "min_leftover_mm": "50",
            "pipe_name": ["A"], "pipe_width": ["120"]})
        self.assertEqual(fail.status_code, 422)
        text = fail.get_data(as_text=True)
        self.assertIn("原加工单照用", text)
        self.assertIn("板端最小留料", text)
        data = self.client.get(f"/api/orders/{oid}/slots").get_json()
        self.assertEqual([p["name"] for p in data["pipes"]], ["B"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
