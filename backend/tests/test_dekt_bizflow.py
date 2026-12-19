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


class GradesPagingTest(unittest.TestCase):
    """成绩单必须逐页取全：只取第 1 页（15 条）会让「全部学期」缺课、绩点算少。

    这是服务器模式的真实缺口（直连模式早就分页了），绩点计算器直接拿这份列表，
    所以这里连页大小与总量判断一起锁住。
    """

    def _client(self, pages):
        c = DektClient("u1", 1080, FakeCfg())
        c.jwxt_session = FakeJwxtSession(pages)
        return c

    def test_collects_all_pages_and_orders_terms(self):
        page1 = {"totalResult": 3, "items": [
            {"kcmc": "高等数学", "cj": "92", "xf": "4.0", "jd": "4.2",
             "kclbmc": "学科专业基础课", "xnmmc": "2026-2027学年", "xqmmc": "第一学期",
             "xnm": "2026", "xqm": "3"},
            {"kcmc": "大学英语", "cj": "88", "xf": "3.0", "jd": "3.8",
             "kclbmc": "通识课", "xnmmc": "2026-2027学年", "xqmmc": "第二学期",
             "xnm": "2026", "xqm": "12"},
        ]}
        page2 = {"totalResult": 3, "items": [
            {"kcmc": "程序设计基础", "cj": "95", "xf": "4.0", "jd": "4.5",
             "kclbmc": "学科专业基础课", "xnmmc": "2025-2026学年", "xqmmc": "第一学期",
             "xnm": "2025", "xqm": "3"},
        ]}
        result = self._client([page1, page2]).fetch_grades("25110001")
        grades = result["grades"]
        self.assertEqual(len(grades), 3, "第 2 页的课也必须在结果里")
        # 学期列表要按学年 → 学期真实先后排，「第二学期」不能排到「第一学期」前面
        terms = [(t["xnmmc"], t["xqm"]) for t in result["terms"]]
        self.assertEqual(
            terms,
            [("2025-2026学年", "3"), ("2026-2027学年", "3"),
             ("2026-2027学年", "12")],
        )

    def test_stops_on_short_page_when_total_missing(self):
        short = {"items": [
            {"kcmc": "只有一门", "cj": "90", "xf": "2.0", "jd": "4.0"},
        ]}
        c = self._client([short])
        result = c.fetch_grades("25110001")
        self.assertEqual(len(result["grades"]), 1)
        self.assertEqual(c.jwxt_session.posts, 1, "短页就该收手，别继续空拉")


class FakeJwxtSession:
    def __init__(self, pages):
        self.pages = list(pages)
        self.posts = 0

    def post(self, url, data=None, headers=None, timeout=None, allow_redirects=True):
        self.posts += 1
        if not self.pages:
            raise AssertionError("超出预设的应答数量")
        return FakeResp({"code": 0, **self.pages.pop(0)})
class GradeRowFieldsTest(unittest.TestCase):
    """成绩行必须带 jxb_id / xh_id / xnm / xqm。

    App 点一门课取「分项成绩」是用这四个编号去查的；忘了映射（服务器模式老毛病）
    客户端就永远只能看总评，而且不报错——这种缺字段最难被发现。
    """

    def test_rows_carry_detail_ids(self):
        page = {"totalResult": 1, "items": [
            {"kcmc": "高等数学", "cj": "92", "xf": "4.0", "jd": "4.2",
             "xnm": "2026", "xqm": "3", "jxb_id": "JXB1", "xh_id": "XH1"},
        ]}
        c = DektClient("u1", 1080, FakeCfg())
        c.jwxt_session = FakeJwxtSession([page])
        g = c.fetch_grades("25110001")["grades"][0]
        self.assertEqual(g["jxb_id"], "JXB1")
        self.assertEqual(g["xh_id"], "XH1")
        self.assertEqual(g["xnm"], "2026")
        self.assertEqual(g["xqm"], "3")

    def test_rows_carry_course_info(self):
        page = {"totalResult": 1, "items": [
            {"kcmc": "高等数学", "cj": "92", "xf": "4.0", "jd": "4.2",
             "xnm": "2026", "xqm": "3", "jxb_id": "JXB1", "xh_id": "XH1",
             "jsxm": "张三;李四", "kch": "B1221031", "jxbmc": "2501387",
             "kkbmmc": "数学学院"},
        ]}
        c = DektClient("u1", 1080, FakeCfg())
        c.jwxt_session = FakeJwxtSession([page])
        g = c.fetch_grades("25110001")["grades"][0]
        self.assertEqual(g["jsxm"], "张三;李四")
        self.assertEqual(g["kch"], "B1221031")
        self.assertEqual(g["jxbmc"], "2501387")
        self.assertEqual(g["kkbmmc"], "数学学院")

    def test_course_code_skips_guid_and_falls_back(self):
        page = {"totalResult": 1, "items": [
            {"kcmc": "毛概", "cj": "88",
             "kch": "385F94B64B058BEFE065E2219BB20201",
             "kch_id": "B1221004"},
        ]}
        c = DektClient("u1", 1080, FakeCfg())
        c.jwxt_session = FakeJwxtSession([page])
        g = c.fetch_grades("25110001")["grades"][0]
        self.assertEqual(g["kch"], "B1221004")

    def test_detail_returns_total_when_ids_missing(self):
        c = DektClient("u1", 1080, FakeCfg())
        c.jwxt_session = FakeJwxtSession([])
        out = c.fetch_grade_detail({"kcmc": "体育", "cj": "合格"})
        self.assertEqual(out["items"], [], "没编号就别去请求，直接退回总评")
        self.assertEqual(out["total"], "合格")


class GradeDetailParseTest(unittest.TestCase):
    """成绩详情页 #subtab 解析：分项名不固定、比例可能为空、关掉分项时只剩总评。"""

    def setUp(self):
        self.client = DektClient("u1", 1080, FakeCfg())

    def _parse(self, rows, tail=""):
        html = (
            '<html><body><table id="subtab"><thead><tr><td>成绩分项</td>'
            '<td>成绩分项比例</td><td>成绩</td></tr></thead><tbody>'
            + rows + '</tbody></table>' + tail + '</body></html>'
        )
        return self.client.parse_grade_detail(html)

    def test_three_columns(self):
        d = self._parse(
            '<tr><td>平时</td><td>30%</td><td>100</td></tr>'
            '<tr><td>期中</td><td>20%</td><td>100</td></tr>'
            '<tr><td>期末</td><td>50%</td><td>98</td></tr>'
            '<tr><td>总评</td><td></td><td>99</td></tr>',
            tail='<span>本课程期末强制打分为 否</span>')
        self.assertEqual(len(d["items"]), 3, "总评行不算分项")
        self.assertEqual(d["items"][0],
                         {"name": "平时", "ratio": 30.0, "score": "100"})
        self.assertEqual(d["total"], "99")
        self.assertFalse(d["forcedFinal"])

    def test_names_not_fixed(self):
        d = self._parse(
            '<tr><td>过程</td><td>40%</td><td>85</td></tr>'
            '<tr><td>实验</td><td>20%</td><td>90</td></tr>'
            '<tr><td>加分</td><td>10%</td><td>5</td></tr>')
        self.assertEqual([i["name"] for i in d["items"]],
                         ["过程", "实验", "加分"])

    def test_ratio_optional(self):
        d = self._parse('<tr><td>考核</td><td></td><td>合格</td></tr>')
        self.assertIsNone(d["items"][0]["ratio"])
        self.assertEqual(d["items"][0]["score"], "合格")

    def test_only_total(self):
        d = self._parse('<tr><td>总评</td><td></td><td>92</td></tr>')
        self.assertIsNotNone(d, "只剩总评也要能解析出来，别当坏数据")
        self.assertEqual(d["items"], [])
        self.assertEqual(d["total"], "92")

    def test_no_subtab(self):
        self.assertIsNone(self.client.parse_grade_detail(
            '<html><body>用户登录</body></html>'))

    def test_entities_and_nested_tags(self):
        d = self._parse(
            '<tr><td><font>平时</font>&nbsp;</td><td>30%</td>'
            '<td>&nbsp;95</td></tr>')
        self.assertEqual(d["items"][0]["name"], "平时")
        self.assertEqual(d["items"][0]["score"], "95")
