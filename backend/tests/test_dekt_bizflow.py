import unittest

import requests

from campus.dekt import DektClient, DektError

class FakeCfg:
    dekt_aes_key = "0" * 32
    xg_base = "https://xg.example.edu.cn"
    auth_base = "https://auth.example.edu.cn"
    jxw_base = "https://jw.example.edu.cn"
    ecard_base = "https://ecard.example.edu.cn"

class FakeResp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.text = ""

    def json(self):
        return self._payload

class FakeSession:
    """按顺序回放预设应答，并记下每次上送的请求体（断言上游参数是否改对了）。"""

    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append({"url": url, "data": dict(data or {})})
        if not self.pages:
            raise AssertionError("超出预设的应答数量：%s" % url)
        return self.pages.pop(0)

def make_client(pages):
    c = DektClient("u1", 1080, FakeCfg())
    c.session = FakeSession(pages)
    return c

class SignedActivitiesTest(unittest.TestCase):
    """「我的报名」必须走 bizFlow/result/group/list.zf groupCode=xshd（本人的报名记录）。

    hdgl/list.zf?all=0 是匿名公共活动池，不能当「我的报名」用（直连模式已踩过这个坑）。
    """

    def test_uses_bizflow_xshd_and_parses_rows(self):
        c = make_client([FakeResp({"code": 0, "data": {"totalCount": 1, "rows": [
            {"hdid": "a1", "hdmc": "运动会方阵加分", "dldm": "德育", "lbmc": "志愿公益",
             "hdkssj": "2026-11-03 00:00:00", "hdjssj": "2026-11-03 23:59:59",
             "hddd": "线下", "flowstatusmc": "通过", "INSTANCE_ID": "inst-1"},
        ]}})])
        rows = c.fetch_signed_activities()
        call = c.session.calls[0]
        self.assertIn("/bizFlow/result/group/list.zf", call["url"])
        self.assertEqual(call["data"]["groupCode"], "xshd")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["id"], "a1")
        self.assertEqual(r["name"], "运动会方阵加分")
        self.assertEqual(r["dlmc"], "德育")
        self.assertEqual(r["start"], "2026-11-03 00:00:00")
        self.assertEqual(r["place"], "线下")
        # 审批「通过」→ 页面语义「已报名」（绿色胶囊）
        self.assertEqual(r["status_text"], "已报名")
        self.assertTrue(r["signed"])

    def test_non_pass_status_stays_verbatim(self):
        c = make_client([FakeResp({"code": 0, "data": {"rows": [
            {"hdid": "a2", "hdmc": "读书会", "flowstatusmc": "待审核"},
        ]}})])
        rows = c.fetch_signed_activities()
        self.assertEqual(rows[0]["status_text"], "待审核")
        self.assertTrue(rows[0]["signed"])

    def test_dedupes_by_instance_id_across_pages(self):
        rows = [
            {"hdid": "a1", "hdmc": "同名活动", "INSTANCE_ID": "i1"},
            {"hdid": "a1", "hdmc": "同名活动", "INSTANCE_ID": "i1"},  # 跨页重复
            {"hdid": "a1", "hdmc": "同名活动", "INSTANCE_ID": "i2"},
        ]
        c = make_client([
            FakeResp({"code": 0, "data": {"rows": rows[:2], "totalCount": 2}}),
            FakeResp({"code": 0, "data": {"rows": rows[2:], "totalCount": 2}}),
        ])
        out = c.fetch_signed_activities()
        self.assertEqual(len(out), 2)

    def test_structural_anomaly_does_not_clear_session(self):
        # code 正确但 rows 缺失：不是登录问题，不该把会话判死（否则用户白重登一次）
        c = make_client([FakeResp({"code": 0, "data": {}})])
        with self.assertRaises(DektError):
            c.fetch_signed_activities()
        self.assertIsNotNone(c.session)

class CreditRecordsTest(unittest.TestCase):
    """加分明细必须走 xsrd（学分认定结果），学分在 rdxs。"""

    def test_uses_xsrd_and_reads_rdxs(self):
        c = make_client([FakeResp({"code": 0, "data": {"totalCount": 1, "rows": [
            {"hdmc": "宣讲会", "dldm": "德育", "lbdm": "科研创新", "rdxs": "0.10",
             "flowstatusmc": "通过", "INSTANCE_ID": "i1", "hdkssj": "2025-09-18 00:00:00",
             "CREATE_TIME": "2025-09-19 22:03:07"},
        ]}})])
        rows = c.fetch_credit_records()
        call = c.session.calls[0]
        self.assertIn("/bizFlow/result/group/list.zf", call["url"])
        self.assertEqual(call["data"]["groupCode"], "xsrd")
        self.assertEqual(rows[0]["credit"], "0.10")
        self.assertEqual(rows[0]["status"], "通过")
        self.assertEqual(rows[0]["dldm"], "德育")

    def test_credit_falls_back_to_legacy_fields(self):
        c = make_client([FakeResp({"code": 0, "data": {"rows": [
            {"hdmc": "旧数据", "hdxf": "0.05"},
        ]}})])
        rows = c.fetch_credit_records()
        self.assertEqual(rows[0]["credit"], "0.05")

if __name__ == "__main__":
    unittest.main()

class _SeqSession:
    """既有 GET 也有 POST 的回放会话：signup 表单重试用它。"""

    def __init__(self, gets, posts=()):
        self.gets = list(gets)
        self.posts = list(posts)
        self.get_calls = 0
        self.post_calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.get_calls += 1
        item = self.gets.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, data=None, headers=None, timeout=None, allow_redirects=True):
        self.post_calls.append({"url": url, "data": dict(data or {})})
        return self.posts.pop(0)

def _form_response(fields, save_url="/hdgl/flow/apply/hdsq.zf"):
    return FakeResp({"code": 0, "data": {"saveUrl": save_url, "fields": fields}})

def _full_fields(**over):
    """39 项同款表单的等价最小值：10 个以上字段 + hdid + 复合时间字段。"""
    base = [
        {"fieldCode": "hdkssj|hdjssj", "defaultValue": "2026-11-03 00:00:00,2026-11-03 23:59:59"},
        {"fieldCode": "xm", "defaultValue": "张三"},
        {"fieldCode": "xh", "defaultValue": "2023001"},
        {"fieldCode": "xb", "defaultValue": "男"},
        {"fieldCode": "bj", "defaultValue": "1 班"},
        {"fieldCode": "zy", "defaultValue": "软件工程"},
        {"fieldCode": "nj", "defaultValue": "2023"},
        {"fieldCode": "lxfs", "defaultValue": "13800000000"},
        {"fieldCode": "hdid", "defaultValue": "a1"},
        {"fieldCode": "grjs", "defaultValue": ""},
        {"fieldCode": "bmyy", "defaultValue": ""},
        {"fieldCode": "bmfj", "defaultValue": ""},
    ]
    for k, v in over.items():
        base.append({"fieldCode": k, "defaultValue": v})
    return base

class SignupTest(unittest.TestCase):
    """报名：表单定义 GET 可重试一次（学校 WAF 偶发掐断），必填缺值先拒提交。"""

    def test_form_get_retries_once_after_connection_error(self):
        c = make_client([])
        err = requests.exceptions.ConnectionError("学校前置 WAF 掐断了连接")
        c.session = _SeqSession([err, _form_response(_full_fields())])
        save_url, form = c.fetch_signup_form("a1")
        self.assertEqual(c.session.get_calls, 2, "第一次失败后应当再试一次")
        self.assertEqual(save_url, "/hdgl/flow/apply/hdsq.zf")
        self.assertEqual(form["hdid"], "a1")

    def test_required_field_empty_blocks_submit(self):
        c = make_client([])
        c.session = _SeqSession([_form_response(_full_fields(**{
            "lxfs": ""}))])
        # 把 lxfs 标成必填、但默认值为空
        for fld in c.session.gets[0].json()["data"]["fields"]:
            if fld["fieldCode"] == "lxfs":
                fld["required"] = True
        with self.assertRaises(DektError) as cm:
            c.signup_activity("a1")
        self.assertIn("没填", str(cm.exception))
        self.assertEqual(c.session.post_calls, [], "缺必填项时不应该提交（会留下无效申请）")

class DektNetworkErrorForTest(Exception):
    pass

class ModuleIntegrityTest(unittest.TestCase):
    """dekt.py 里 DektManager 必须还在。

    2026-11 事故：改二课那两段时把文件尾部（DektManager 整个类）截掉了，单测全绿、
    import campus.dekt 也成功——但 campus_service.py 的 `from campus.dekt import
    DektManager` 直接 ImportError，线上所有校园接口 400、隧道心跳停摆。
    这条断言就是那种「测试都不覆盖、部署才炸」的守卫。
    """

    def test_dekt_manager_still_exported(self):
        import campus.dekt as m
        self.assertTrue(hasattr(m, "DektManager"), "campus.dekt 丢了 DektManager")
        self.assertTrue(callable(m.DektManager))

    def test_campus_service_import_still_works(self):
        """campus_service.py 在函数里 `from campus.dekt import DektManager`：
        直接用真实 import 走一遍（它依赖 sqlalchemy 等第三方，缺依赖就跳过）。"""
        try:
            import features.campus_service  # noqa: F401
        except ModuleNotFoundError as e:
            if e.name and e.name != "campus":
                self.skipTest("缺第三方依赖 %s（本机没装后端全量依赖）" % e.name)
            raise