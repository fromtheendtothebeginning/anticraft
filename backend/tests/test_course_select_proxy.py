# tests/test_course_select_proxy.py — 服务器模式代理抢课（全部 mock，不连教务 / 不连数据库）
import json
import unittest
import threading
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from campus import course_select as zf
from campus.dekt import DektClient, DektError, is_captcha_error


class _Resp:
    def __init__(self, text="", status_code=200, data=None):
        self.text = text
        self.status_code = status_code
        self._data = data

    def json(self):
        return self._data


class _Session:
    def __init__(self):
        self.calls = []
        self.next = _Resp()
        self.queue = []

    def _reply(self):
        return self.queue.pop(0) if self.queue else self.next

    def get(self, url, **kw):
        self.calls.append(("GET", url, {}, kw))
        return self._reply()

    def post(self, url, **kw):
        self.calls.append(("POST", url, kw.get("data"), kw))
        return self._reply()


class _Client:
    def __init__(self):
        self.jxw_base = "https://jwxt.test"
        self.jwxt_session = _Session()
        self.jwxt_pending = object()
        self.aes_key = ""

    def _parse_response(self, resp):
        return resp.json() if resp._data is not None else resp.text


class _DeadClient(_Client):
    pass


class CourseSelectRequestTest(unittest.TestCase):
    def test_index_fetches_shell_then_posts_details(self):
        c = _Client()
        c.jwxt_session.queue = [
            _Resp("<html>shell</html>", 200),
            _Resp("<html>details</html>", 200),
        ]
        html, status = zf.course_index(c)
        self.assertEqual((html, status), ("<html>details</html>", 200))
        self.assertEqual(len(c.jwxt_session.calls), 2)
        method, url, _, kw = c.jwxt_session.calls[0]
        self.assertEqual(method, "GET")
        self.assertIn(
            "/jwglxt/xsxk/zzxkyzb_cxZzxkYzbIndex.html?doType=details&gnmkdm=N253512&layout=default",
            url,
        )
        self.assertEqual(kw["allow_redirects"], False)
        self.assertIn("/jwglxt/xtgl/index_initMenu.html", kw["headers"]["Referer"])

        method, url, posted, kw = c.jwxt_session.calls[1]
        self.assertEqual(method, "POST")
        self.assertIn(
            "/jwglxt/xsxk/zzxkyzb_cxZzxkYzbIndex.html?doType=details&_t=",
            url,
        )
        self.assertIn("gnmkdm=N253512", url)
        self.assertEqual(
            posted,
            {"offDetails": "1", "gnmkdm": "N253512", "czdmKey": "00"},
        )
        self.assertEqual(kw["allow_redirects"], False)
        self.assertEqual(kw["headers"]["X-Requested-With"], "XMLHttpRequest")
        self.assertIn(
            "doType=details&gnmkdm=N253512&layout=default",
            kw["headers"]["Referer"],
        )

    def test_dead_session_clears_session_and_raises(self):
        c = _Client()
        c.jwxt_session.next = _Resp("<script>login_slogin</script>", 200)
        with self.assertRaises(DektError) as ctx:
            zf.course_index(c)
        self.assertIn("教务登录已失效", str(ctx.exception))
        self.assertIsNone(c.jwxt_session)
        self.assertIsNone(c.jwxt_pending)

    def test_detail_dead_session_clears_session_and_raises(self):
        c = _Client()
        c.jwxt_session.queue = [
            _Resp("<html>shell</html>", 200),
            _Resp("<html>login_slogin</html>", 200),
        ]
        with self.assertRaises(DektError):
            zf.course_index(c)
        self.assertIsNone(c.jwxt_session)
        self.assertIsNone(c.jwxt_pending)

    def test_index_http_error_stops_before_detail_post(self):
        c = _Client()
        c.jwxt_session.queue = [_Resp("maintenance", 500)]
        with self.assertRaises(DektError) as ctx:
            zf.course_index(c)
        self.assertIn("选课首页加载失败（HTTP 500）", str(ctx.exception))
        self.assertEqual(len(c.jwxt_session.calls), 1)

    def test_detail_http_error_raises(self):
        c = _Client()
        c.jwxt_session.queue = [
            _Resp("<html>shell</html>", 200),
            _Resp("maintenance", 502),
        ]
        with self.assertRaises(DektError) as ctx:
            zf.course_index(c)
        self.assertIn("选课详情加载失败（HTTP 502）", str(ctx.exception))
        self.assertEqual(len(c.jwxt_session.calls), 2)

    def test_offers_post_params_and_parse_json(self):
        c = _Client()
        c.jwxt_session.next = _Resp(data={"tmpList": [{"kch_id": "K1"}]})
        params = {"kch_id": "K1", "xkkz_id": "KZ", "kspage": "1"}
        data = zf.course_offers(c, params)
        self.assertEqual(data["tmpList"][0]["kch_id"], "K1")
        method, url, posted, kw = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("/jwglxt/xsxk/zzxkyzb_cxZzxkYzbPartDisplay.html?gnmkdm=N253512", url)
        self.assertEqual(posted, params)
        self.assertEqual(kw["headers"]["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual(kw["headers"]["Origin"], "https://jwxt.test")

    def test_class_recommended_timetable_posts_actual_endpoint_and_returns_json(self):
        c = _Client()
        c.jwxt_session.next = _Resp(data={"kbList": [{"kcmc": "JAVA程序设计", "jxbmc": "2650889"}]})
        params = {
            "xnm": "2026", "xqm": "12", "njdm_id": "2025",
            "zyh_id": "ZY", "bh_id": "BH",
            "tjkbzdm": "1", "tjkbzxsdm": "0",
        }
        data = zf.class_recommended_timetable(c, params)
        self.assertEqual(data["kbList"][0]["jxbmc"], "2650889")
        method, url, posted, kw = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(
            url,
            "https://jwxt.test/jwglxt/kbdy/bjkbdy_cxBjKb.html?gnmkdm=N214505",
        )
        self.assertEqual(posted, params)
        self.assertEqual(kw["headers"]["Referer"], url)
        self.assertEqual(kw["headers"]["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual(kw["headers"]["Origin"], "https://jwxt.test")
        self.assertFalse(kw["allow_redirects"])

    def test_class_recommended_timetable_dead_session_clears(self):
        c = _Client()
        c.jwxt_session.next = _Resp("<script>login_slogin</script>", 200)
        with self.assertRaises(DektError):
            zf.class_recommended_timetable(c, {"bh_id": "BH"})
        self.assertIsNone(c.jwxt_session)

    def test_non_json_response_raises_parse_error(self):
        c = _Client()
        c.jwxt_session.next = _Resp("<html>系统维护</html>", 200)
        with self.assertRaises(DektError) as ctx:
            zf.course_offers(c, {})
        self.assertIn("课程列表解析失败", str(ctx.exception))

    def test_display_http_error_raises(self):
        c = _Client()
        c.jwxt_session.next = _Resp("maintenance", 503)
        with self.assertRaises(DektError) as ctx:
            zf.course_display(c, {"kklxdm": "1"})
        self.assertIn("选课轮次加载失败（HTTP 503）", str(ctx.exception))

    def test_read_json_endpoints_reject_http_error_before_parse(self):
        for fn, what in (
            (zf.course_offers, "课程列表"),
            (zf.course_sections, "教学班列表"),
            (zf.selected_courses, "已选课程"),
            (zf.screened_out_courses, "筛除结果查询"),
            (zf.selected_sub_classes, "已选子教学班"),
            (zf.sub_class_display, "子教学班选项"),
            (zf.class_recommended_timetable, "班级推荐课表"),
        ):
            with self.subTest(what=what):
                c = _Client()
                c.jwxt_session.next = _Resp(data={"tmpList": []}, status_code=502)
                with self.assertRaises(DektError) as ctx:
                    fn(c, {})
                self.assertIn("%s加载失败（HTTP 502）" % what, str(ctx.exception))

    def test_screened_out_uses_dedicated_page_and_ignores_zero_totals(self):
        c = _Client()
        c.jwxt_session.next = _Resp(data={
            "totalCount": 0, "totalPage": 0, "currentResult": 0,
            "items": [{"kch": "K009", "kcmc": "大学体育", "jxbmc": "大学体育02班"}],
        })
        params = {
            "_search": "false", "nd": "1", "page": "1", "rows": "1500",
            "sidx": "", "sord": "asc",
        }
        data = zf.screened_out_courses(c, params)
        self.assertEqual(data["totalCount"], 0)
        self.assertEqual(data["items"][0]["kch"], "K009")
        method, url, posted, kw = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn(
            "/jwglxt/xsxk/tjxkyzb_cxSxResultTjxkYzb.html?doType=query&gnmkdm=N253513&_",
            url,
        )
        self.assertEqual(posted, params)
        self.assertEqual(
            kw["headers"]["Referer"],
            "https://jwxt.test/jwglxt/xsxk/tjxkyzb_cxSxResultTjxkYzb.html?gnmkdm=N253513",
        )
        self.assertEqual(kw["headers"]["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual(kw["headers"]["Origin"], "https://jwxt.test")
        self.assertFalse(kw["allow_redirects"])

    def test_sub_class_dialog_posts_form_with_timestamp_query(self):
        c = _Client()
        c.jwxt_session.next = _Resp("<form id='ajaxForm'>...</form>", 200)
        body, status = zf.sub_class_dialog(c, {"jxb_id": "J1", "do_jxb_id": "D1"})
        self.assertEqual(status, 200)
        self.assertIn("ajaxForm", body)
        method, url, posted, kw = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("/jwglxt/xsxk/zzxkyzb_xkZyZzxkYzbZjxb.html?time=", url)
        self.assertIn("gnmkdm=N253512", url)
        self.assertEqual(posted, {"jxb_id": "J1", "do_jxb_id": "D1"})
        self.assertEqual(kw["headers"]["X-Requested-With"], "XMLHttpRequest")
        self.assertFalse(kw["allow_redirects"])

    def test_sub_class_dialog_http_error_raises_and_dead_session_clears(self):
        c = _Client()
        c.jwxt_session.next = _Resp("maintenance", 500)
        with self.assertRaises(DektError) as ctx:
            zf.sub_class_dialog(c, {})
        self.assertIn("子教学班选择页加载失败（HTTP 500）", str(ctx.exception))
        c = _Client()
        c.jwxt_session.next = _Resp("<script>login_slogin</script>", 200)
        with self.assertRaises(DektError):
            zf.sub_class_dialog(c, {})
        self.assertIsNone(c.jwxt_session)

    def test_sub_class_display_posts_and_returns_raw_json(self):
        c = _Client()
        c.jwxt_session.next = _Resp(
            data=[
                {"rwn1": "1", "xsdm": "01", "jxb_id": "P1", "do_jxb_id": "DP"},
                {"rwn1": "2", "xsdm": "02", "xsmc": "实验", "jxb_id": "C1", "do_jxb_id": "DC"},
            ]
        )
        rows = zf.sub_class_display(c, {"jxb_id": "DP", "jxbzls": "2"})
        self.assertEqual([r["jxb_id"] for r in rows], ["P1", "C1"])
        method, url, posted, kw = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn(
            "/jwglxt/xsxk/zzxkyzb_xkZyDisplayZzxkYzbZjxb.html?gnmkdm=N253512",
            url,
        )
        self.assertEqual(posted, {"jxb_id": "DP", "jxbzls": "2"})
        self.assertEqual(kw["headers"]["Origin"], "https://jwxt.test")

    def test_selected_sub_classes_posts_and_returns_raw_json(self):
        c = _Client()
        c.jwxt_session.next = _Resp(
            data=[{"fjxb_id": "P1", "do_jxb_id": "TOKEN", "xsdm": "01"}]
        )
        rows = zf.selected_sub_classes(c, {"jxb_ids": "P1"})
        self.assertEqual(rows[0]["do_jxb_id"], "TOKEN")
        method, url, posted, kw = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn(
            "/jwglxt/xsxk/zzxkyzb_cxZkcZzxkYzb.html?gnmkdm=N253512", url
        )
        self.assertEqual(posted, {"jxb_ids": "P1"})
        self.assertEqual(kw["headers"]["Origin"], "https://jwxt.test")

    def test_select_returns_raw_body_and_status(self):
        c = _Client()
        c.jwxt_session.next = _Resp("1", 200)
        body, status = zf.select_course(c, {"jxb_ids": "TOKEN1"})
        self.assertEqual((body, status), ("1", 200))
        method, url, posted, _ = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn("/jwglxt/xsxk/zzxkyzbjk_xkBcZyZzxkYzb.html?gnmkdm=N253512", url)
        self.assertEqual(posted, {"jxb_ids": "TOKEN1"})

    def test_select_keeps_raw_non_2xx_result(self):
        c = _Client()
        c.jwxt_session.next = _Resp("flag=-1", 500)
        body, status = zf.select_course(c, {"jxb_ids": "TOKEN1"})
        self.assertEqual((body, status), ("flag=-1", 500))
        self.assertEqual(len(c.jwxt_session.calls), 1, "写操作不能自动重试")

    def test_drop_returns_raw_body_and_status(self):
        c = _Client()
        c.jwxt_session.next = _Resp("1", 200)
        params = {
            "kch_id": "K001",
            "jxb_ids": "DROP-TOKEN",
            "xkxnm": "2025",
            "xkxqm": "12",
            "txbsfrl": "0",
        }
        body, status = zf.drop_course(c, params)
        self.assertEqual((body, status), ("1", 200))
        method, url, posted, _ = c.jwxt_session.calls[0]
        self.assertEqual(method, "POST")
        self.assertIn(
            "/jwglxt/xsxk/zzxkyzb_tuikBcZzxkYzb.html?gnmkdm=N253512", url
        )
        self.assertEqual(posted, params)

    def test_drop_keeps_raw_non_2xx_result_without_retry(self):
        c = _Client()
        c.jwxt_session.next = _Resp("flag=-1", 500)
        body, status = zf.drop_course(c, {"jxb_ids": "DROP-TOKEN"})
        self.assertEqual((body, status), ("flag=-1", 500))
        self.assertEqual(len(c.jwxt_session.calls), 1, "写操作不能自动重试")

    def test_drop_defaults_missing_txbsfrl(self):
        c = _Client()
        c.jwxt_session.next = _Resp("1", 200)
        body, status = zf.drop_course(c, {"kch_id": "K001", "jxb_ids": "DROP-TOKEN"})
        self.assertEqual((body, status), ("1", 200))
        _, _, posted, _ = c.jwxt_session.calls[0]
        self.assertEqual(posted["txbsfrl"], "0")

    def test_drop_dead_session_clears_session_and_stops(self):
        c = _Client()
        session = c.jwxt_session
        c.jwxt_session.next = _Resp("<script>login_slogin</script>", 200)
        with self.assertRaises(DektError) as ctx:
            zf.drop_course(c, {"jxb_ids": "DROP-TOKEN"})
        self.assertIn("教务登录已失效", str(ctx.exception))
        self.assertIsNone(c.jwxt_session)
        self.assertEqual(len(session.calls), 1, "写操作失败后不能重试")


class _FakeClient:
    def __init__(self, sid="old", pwd="old"):
        self.student_id = sid
        self._password = pwd
        self.jwxt_session = object()
        self.jwxt_pending = object()
        self.socks_port = 1


class _FakeDekt:
    def __init__(self, cached=None):
        self.clients = {}
        if cached is not None:
            self.clients[9] = cached
        self.dropped = []

    def get(self, user_id, sess):
        c = self.clients.get(user_id)
        if c is None or c.socks_port != sess.socks_port:
            c = _FakeClient("", "")
            c.socks_port = sess.socks_port
            self.clients[user_id] = c
        return c

    def drop(self, user_id):
        self.dropped.append(user_id)
        self.clients.pop(user_id, None)


class _FakeSess:
    def __init__(self, sid, pwd):
        self.student_id = sid
        self.password = pwd
        self.socks_port = 1
        self.last_used_at = 0


class _FakeQuery:
    def filter(self, *a, **kw):
        return self

    def first(self):
        return None


class _FakeDb:
    def query(self, *a, **kw):
        return _FakeQuery()


class _FakeUser:
    id = 9


class CourseProxyHelperTest(unittest.TestCase):
    def test_provided_credentials_mismatch_drops_old_jwxt_session(self):
        import features.campus_open_course_select as mod
        dekt = _FakeDekt(_FakeClient("20190001", "old-pw"))
        mgrs = {"dekt": dekt}
        seen = {}
        with patch.object(mod.cs, "_mgrs", return_value=mgrs), \
                patch.object(mod, "_ensure_connected", side_effect=lambda m, uid, sid, pwd, db: _FakeSess(sid, pwd)), \
                patch.object(mod, "_auto_login", side_effect=lambda client, sess, cred, uid, db, mode: (seen.update(sid=sess.student_id, pwd=sess.password), client)[1]):
            client = mod._course_tunnel_client(_FakeUser(), _FakeDb(), "25110001", "new-pw")
        self.assertEqual(seen, {"sid": "25110001", "pwd": "new-pw"})
        self.assertEqual(dekt.dropped, [9])
        self.assertEqual(client.student_id, "")

    def test_missing_credentials_rejected_before_any_tunnel(self):
        import features.campus_open_course_select as mod
        req = mod.CourseSelectRequest(student_id="", password="")
        with self.assertRaises(HTTPException) as ctx:
            mod._course_call(_FakeUser(), _FakeDb(), req, lambda c: None)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("统一身份认证密码", ctx.exception.detail)

    def test_write_call_does_not_retry_session_lost(self):
        import features.campus_open_course_select as mod
        calls = []

        def tunnel_client(*a, **kw):
            calls.append(1)
            c = _FakeClient("25110001", "pw")
            c.jwxt_session = object()
            return c

        with patch.object(mod.cs, "_mgrs", return_value={"dekt": _FakeDekt()}), \
                patch.object(mod, "_course_tunnel_client", side_effect=tunnel_client):
            with self.assertRaises(DektError):
                mod._run_course(_FakeUser(), _FakeDb(), "25110001", "pw",
                                lambda c: (_ for _ in ()).throw(DektError("未登录")), False)
        self.assertEqual(len(calls), 1, "写操作失败后不能自动重登重试")

    def test_read_call_can_retry_session_lost_once(self):
        import features.campus_open_course_select as mod
        calls = []

        def tunnel_client(*a, **kw):
            calls.append(1)
            c = _FakeClient("25110001", "pw")
            c.jwxt_session = object()
            return c

        def run(c):
            if len(calls) == 1:
                raise DektError("未登录")
            return "ok"

        with patch.object(mod.cs, "_mgrs", return_value={"dekt": _FakeDekt()}), \
                patch.object(mod, "_course_tunnel_client", side_effect=tunnel_client):
            out = mod._run_course(_FakeUser(), _FakeDb(), "25110001", "pw", run, True)
        self.assertEqual(out, "ok")
        self.assertEqual(len(calls), 2)

    def test_read_course_client_logs_in_with_cas_then_adopts_jwxt(self):
        import features.campus_open_course_select as mod

        class _AdoptClient(_FakeClient):
            def __init__(self):
                super().__init__("25110001", "pw")
                self.jwxt_session = None
                self.adopted = 0

            def adopt_jwxt_via_cas(self):
                self.adopted += 1
                self.jwxt_session = object()

        cached = _AdoptClient()
        modes = []

        def fake_auto(client, sess, cred, uid, db, mode):
            modes.append(mode)
            return client

        with patch.object(mod.cs, "_mgrs", return_value={"dekt": _FakeDekt(cached)}), \
                patch.object(mod, "_ensure_connected", side_effect=lambda m, uid, sid, pwd, db: _FakeSess(sid, pwd)), \
                patch.object(mod, "_auto_login", side_effect=fake_auto):
            got = mod._course_tunnel_client(_FakeUser(), _FakeDb(), "25110001", "pw")
        self.assertIs(got, cached)
        self.assertEqual(modes, ["xg"])
        self.assertEqual(got.adopted, 1)
        self.assertIsNotNone(got.jwxt_session)

    def test_write_course_client_uses_existing_session_without_login(self):
        import features.campus_open_course_select as mod

        cached = _FakeClient("25110001", "pw")
        cached.jwxt_session = None
        with patch.object(mod.cs, "_mgrs", return_value={"dekt": _FakeDekt(cached)}), \
                patch.object(mod, "_ensure_connected", side_effect=lambda m, uid, sid, pwd, db: _FakeSess(sid, pwd)), \
                patch.object(mod, "_auto_login") as auto:
            with self.assertRaises(DektError) as ctx:
                mod._course_tunnel_client(
                    _FakeUser(), _FakeDb(), "25110001", "pw", ensure_login=False)
            self.assertIn("选课会话尚未建立", str(ctx.exception))
            auto.assert_not_called()

            cached.jwxt_session = object()
            got = mod._course_tunnel_client(
                _FakeUser(), _FakeDb(), "25110001", "pw", ensure_login=False)
            self.assertIs(got, cached)
            auto.assert_not_called()

    def test_manual_captcha_for_xg_uses_request_bound_credentials(self):
        import features.campus_open as open_mod

        cached = _FakeClient("25110001", "request-pw")
        seen = {}

        def ensure(m, uid, sid, pwd, db):
            seen.update(sid=sid, pwd=pwd)
            return _FakeSess(sid, pwd)

        with patch.object(open_mod.cs, "_get_managers", return_value={"dekt": _FakeDekt(cached)}), \
                patch.object(open_mod.cs, "_load_cred", side_effect=HTTPException(status_code=400, detail="no cred")), \
                patch.object(open_mod, "_ensure_connected", side_effect=ensure):
            got, sess = open_mod._manual_client(_FakeUser(), _FakeDb(), "xg")
        self.assertIs(got, cached)
        self.assertEqual(seen, {"sid": "25110001", "pwd": "request-pw"})
        self.assertEqual(sess.student_id, "25110001")

    def test_course_call_forwards_write_no_login_flag(self):
        import features.campus_open_course_select as mod

        got = {}

        def fake_run(current_user, db, sid, pwd, run, retry_session, **kw):
            got.update(sid=sid, pwd=pwd, retry=retry_session, **kw)
            return "ok"

        req = mod.CourseSelectRequest(student_id=" 25110001 ", password="pw")
        with patch.object(mod, "_run_course", side_effect=fake_run):
            out = mod._course_call(
                _FakeUser(), _FakeDb(), req, lambda c: None,
                retry_session=False, ensure_login=False)
        self.assertEqual(out, "ok")
        self.assertEqual(got["sid"], "25110001")
        self.assertFalse(got["retry"])
        self.assertFalse(got["ensure_login"])


class BackendLoginConsistencyTest(unittest.TestCase):
    def test_prepare_jwxt_login_logs_in_cas_then_adopts_without_native_form(self):
        c = object.__new__(DektClient)
        c.lock = threading.RLock()
        c.auth_base = "https://auth.test/authserver"
        c.jwxt_session = None
        c.student_id = None
        c._password = ""
        calls = []
        pending = object()
        c.prepare_login = lambda sid, pwd: calls.append(("cas", sid, pwd)) or pending
        c.adopt_jwxt_via_cas = lambda: calls.append(("adopt",))
        c._prepare_jwxt_native_login = lambda *a: self.fail("不能提交教务原生登录表单")

        out = c.prepare_jwxt_login("20260001", "unified-pw")

        self.assertIs(out, pending)
        self.assertEqual(calls, [("cas", "20260001", "unified-pw")])

        # CAS 已经登录（无验证码）时，直接换教务票，不再走原生登录。
        calls.clear()
        c.prepare_login = lambda sid, pwd: calls.append(("cas", sid, pwd)) or None
        out = c.prepare_jwxt_login("20260001", "unified-pw")
        self.assertIsNone(out)
        self.assertEqual(calls, [
            ("cas", "20260001", "unified-pw"),
            ("adopt",),
        ])

    def test_complete_jwxt_login_finishes_cas_before_adopting(self):
        c = object.__new__(DektClient)
        c.lock = threading.RLock()
        c.auth_base = "https://auth.test/authserver"
        calls = []
        pending = object()
        c.complete_login = lambda sid, captcha, pending=None: calls.append(
            ("cas", sid, captcha, pending))
        c.adopt_jwxt_via_cas = lambda: calls.append(("adopt",))
        c._complete_jwxt_native_login = lambda *a: self.fail("不能提交教务原生登录表单")

        c.complete_jwxt_login("20260001", "1234", pending=pending)

        self.assertEqual(calls, [
            ("cas", "20260001", "1234", pending),
            ("adopt",),
        ])

    def test_jwxt_captcha_payload_identifies_unified_auth(self):
        import features.campus_open as mod

        resp = mod._need_captcha_payload(mod._NeedCaptcha(
            "jwxt", b"img", captcha_for="unified_auth"))
        body = json.loads(resp.body)
        self.assertEqual(body["mode"], "jwxt")
        self.assertEqual(body["captcha_for"], "unified_auth")

        legacy = json.loads(mod._need_captcha_payload(mod._NeedCaptcha("jwxt", b"img")).body)
        self.assertNotIn("captcha_for", legacy)

    def test_auto_login_does_not_repeat_wrong_password(self):
        import features.campus_open as mod

        class _Client:
            auth_base = "https://auth.test/authserver"
            student_id = None
            _password = ""
            jwxt_session = None

            def __init__(self):
                self.prepares = 0

            def prepare_jwxt_login(self, sid, pwd):
                self.prepares += 1
                return SimpleNamespace(captcha=b"img")

            def complete_jwxt_login(self, sid, captcha, pending=None):
                raise DektError("用户名或密码错误")

        c = _Client()
        sess = SimpleNamespace(student_id="20260001", password="unified-pw")
        cred = SimpleNamespace(auto_captcha=True)
        with patch.object(mod.cs, "_resolve_vision_model", return_value=object()), \
                patch.object(mod.cs, "_ai_solve_captcha", return_value="1234"):
            with self.assertRaises(HTTPException) as ctx:
                mod._auto_login(c, sess, cred, 1, None, "jwxt")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("用户名或密码错误", ctx.exception.detail)
        self.assertEqual(c.prepares, 1)

    def test_only_captcha_error_is_retryable(self):
        self.assertTrue(is_captcha_error("无效的验证码"))
        self.assertFalse(is_captcha_error("用户名或密码错误"))
        self.assertFalse(is_captcha_error("统一认证登录失败（验证码错误或账号密码错误）"))

    def test_cas_error_text_reads_specific_fields(self):
        self.assertEqual(DektClient._cas_error_text(
            '<span id="errorMsg" style="display:none">无效的验证码</span>'), "无效的验证码")
        self.assertEqual(DektClient._cas_error_text(
            '<div><span id="usernameError">用户名或密码错误</span></div>'), "用户名或密码错误")
        self.assertEqual(DektClient._cas_error_text("<html>no error</html>"), "")

    def test_legacy_auto_captcha_does_not_retry_wrong_password(self):
        import features.campus_service as cs

        class _Client:
            student_id = None
            _password = ""

            def __init__(self):
                self.completes = 0

            def complete_jwxt_login(self, sid, captcha, pending=None):
                self.completes += 1
                raise DektError("用户名或密码错误")

        c = _Client()
        sess = SimpleNamespace(student_id="20260001")
        req = SimpleNamespace(xnm="", xqm="", codetype="O5")
        with patch.object(cs, "_resolve_vision_model", return_value=object()), \
                patch.object(cs, "_ai_solve_captcha", return_value="1234"):
            with self.assertRaises(HTTPException) as ctx:
                cs._auto_captcha_flow(
                    c, sess, 1, None, "grades",
                    lambda: SimpleNamespace(captcha=b"img"), req)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(c.completes, 1)

    def test_credential_change_resets_all_login_states(self):
        c = object.__new__(DektClient)
        c.student_id = "old"
        c._password = "old-pw"
        c.session = object()
        c.pending = object()
        c.jwxt_session = object()
        c.jwxt_pending = object()
        c.pending_kind = "jwxt"

        self.assertTrue(c._reset_sessions_on_credential_change("new", "old-pw"))
        for attr in ("session", "pending", "jwxt_session", "jwxt_pending"):
            self.assertIsNone(getattr(c, attr), attr)
        self.assertIsNone(c.pending_kind)

        c.student_id = "new"
        c._password = "old-pw"
        c.session = object()
        self.assertFalse(c._reset_sessions_on_credential_change("new", "old-pw"))
        self.assertIsNotNone(c.session)

    def test_adopt_jwxt_via_cas_uses_sso_entry_and_verifies_session(self):
        class _SsoSession:
            def __init__(self, responses):
                self.responses = list(responses)
                self.calls = []

            def get(self, url, **kw):
                self.calls.append(url)
                return self.responses.pop(0)

        c = object.__new__(DektClient)
        c.lock = threading.Lock()
        c.jxw_base = "https://jwxt.test"
        c.jwxt_session = None
        c.pending = object()
        c.pending_kind = "xg"
        s = _SsoSession([_Resp(""), _Resp("<html>ok</html>", 200)])
        c.session = s

        c.adopt_jwxt_via_cas()
        self.assertIs(c.jwxt_session, s)
        self.assertEqual(s.calls, [
            "https://jwxt.test/sso/jziotlogin",
            "https://jwxt.test/jwglxt/xtgl/index_initMenu.html",
        ])

        s = _SsoSession([_Resp(""), _Resp("<html>login_slogin</html>", 200)])
        c.session = s
        c.jwxt_session = None
        c.pending = object()
        c.pending_kind = "xg"
        with self.assertRaises(DektError) as ctx:
            c.adopt_jwxt_via_cas()
        self.assertIn("登录已失效", str(ctx.exception))
        self.assertIsNone(c.session)
        self.assertIsNone(c.pending)
        self.assertIsNone(c.pending_kind)
        self.assertIsNone(c.jwxt_session)


if __name__ == "__main__":
    unittest.main()
