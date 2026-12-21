"""正方教务 9.0「学生选课」（zzxk）服务端代理请求。

App 在服务器模式下把已填写的学号 / 统一身份认证密码随请求发来，本模块只在
请求内存里使用它们登录教务会话，不落库、不写日志；表单参数由 App 按
course_select.dart 的同一套规则构造后传上来，服务端只负责走校园网隧道请求教务。
"""

import logging
import time

from .dekt import DektError, _net, _page_snippet

_drop_log = logging.getLogger("uvicorn.error")

# 选课模块的 gnmkdm（正方 9.0 默认值），与 App 端 zfCourseGnmkdm 保持一致。
ZF_COURSE_GNMKDM = "N253512"

_ZF_COURSE_INDEX = "/jwglxt/xsxk/zzxkyzb_cxZzxkYzbIndex.html"
_ZF_COURSE_DISPLAY = "/jwglxt/xsxk/zzxkyzb_cxZzxkYzbDisplay.html"
_ZF_COURSE_LIST = "/jwglxt/xsxk/zzxkyzb_cxZzxkYzbPartDisplay.html"
_ZF_SELECTED = "/jwglxt/xsxk/zzxkyzb_cxZzxkYzbChoosedDisplay.html"
_ZF_SELECT = "/jwglxt/xsxk/zzxkyzbjk_xkBcZyZzxkYzb.html"
_ZF_DROP = "/jwglxt/xsxk/zzxkyzb_tuikBcZzxkYzb.html"
_ZF_SECTIONS = "/jwglxt/xsxk/zzxkyzbjk_cxJxbWithKchZzxkYzb.html"
_ZF_SUBCLASS_DIALOG = "/jwglxt/xsxk/zzxkyzb_xkZyZzxkYzbZjxb.html"
_ZF_SUBCLASS_DISPLAY = "/jwglxt/xsxk/zzxkyzb_xkZyDisplayZzxkYzbZjxb.html"
_ZF_SELECTED_SUBCLASSES = "/jwglxt/xsxk/zzxkyzb_cxZkcZzxkYzb.html"
_ZF_CLASS_TIMETABLE = "/jwglxt/kbdy/bjkbdy_cxBjKb.html"
_ZF_CLASS_TIMETABLE_GNMKDM = "N214505"
_ZF_SCREENED_OUT = "/jwglxt/xsxk/tjxkyzb_cxSxResultTjxkYzb.html"
ZF_SCREENED_OUT_GNMKDM = "N253513"


def _index_url(client):
    return "%s%s?doType=details&gnmkdm=%s&layout=default" % (
        client.jxw_base, _ZF_COURSE_INDEX, ZF_COURSE_GNMKDM)


def _details_url(client):
    return "%s%s?doType=details&_t=%d&gnmkdm=%s" % (
        client.jxw_base, _ZF_COURSE_INDEX, int(time.time() * 1000),
        ZF_COURSE_GNMKDM)


def _post_url(client, path):
    return "%s%s?gnmkdm=%s" % (client.jxw_base, path, ZF_COURSE_GNMKDM)


def _dialog_url(client):
    # 页面 openDjxbWin 用 jQuery dialog.load 发 POST，带时间戳与 gnmkdm。
    return "%s%s?time=%d&gnmkdm=%s" % (
        client.jxw_base, _ZF_SUBCLASS_DIALOG, int(time.time() * 1000),
        ZF_COURSE_GNMKDM)


def _course_headers(client):
    return {
        "Referer": _index_url(client),
        "X-Requested-With": "XMLHttpRequest",
        "Origin": client.jxw_base,
    }


def _require_session(client):
    if client.jwxt_session is None:
        raise DektError("未登录教务系统")


def _drop_dead_session(client):
    client.jwxt_session = None
    client.jwxt_pending = None


def _check_dead(client, resp):
    """教务会话失效（302 / 登录页 HTML）时丢掉本地登录态，让上层重登一次。"""
    text = resp.text or ""
    if (resp.status_code in (302, 901)
            or "login_slogin" in text
            or "login_getPublicKey" in text):
        _drop_dead_session(client)
        raise DektError("教务登录已失效，请重新查询")


def course_index(client):
    """选课详情：先 GET 页面壳，再 POST 详情片段，返回 (HTML, HTTP 状态码)。"""
    _require_session(client)
    page = _net("选课首页", lambda: client.jwxt_session.get(
        _index_url(client),
        headers={"Referer": client.jxw_base + "/jwglxt/xtgl/index_initMenu.html"},
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, page)
    if not 200 <= page.status_code < 300:
        raise DektError("选课首页加载失败（HTTP %s）" % page.status_code)
    details = _net("选课详情", lambda: client.jwxt_session.post(
        _details_url(client),
        data={"offDetails": "1", "gnmkdm": ZF_COURSE_GNMKDM, "czdmKey": "00"},
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, details)
    if not 200 <= details.status_code < 300:
        raise DektError("选课详情加载失败（HTTP %s）" % details.status_code)
    return details.text, details.status_code


def course_display(client, params):
    """选课类别展示页（拿该轮次最新的 xkkz_id / xkkz_xh）：返回 (HTML, 状态码)。"""
    _require_session(client)
    resp = _net("选课轮次", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_COURSE_DISPLAY),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    if not 200 <= resp.status_code < 300:
        raise DektError("选课轮次加载失败（HTTP %s）" % resp.status_code)
    return resp.text, resp.status_code


def _json_response(client, resp, what):
    if not 200 <= resp.status_code < 300:
        raise DektError("%s加载失败（HTTP %s）" % (what, resp.status_code))
    j = client._parse_response(resp)
    if not isinstance(j, (dict, list)):
        raise DektError("%s解析失败：%s" % (what, _page_snippet(resp.text)))
    return j


def course_offers(client, params):
    """某轮次的可选课程列表（原始教务 JSON，由 App 解析）。"""
    _require_session(client)
    resp = _net("课程列表", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_COURSE_LIST),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    return _json_response(client, resp, "课程列表")


def course_sections(client, params):
    """某门课的教学班列表（原始教务 JSON，由 App 解析）。"""
    _require_session(client)
    resp = _net("教学班列表", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_SECTIONS),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    return _json_response(client, resp, "教学班列表")


def class_recommended_timetable(client, params):
    """行政班推荐课表（原始教务 JSON，由 App 解析；不是个人已选课表）。"""
    _require_session(client)
    path = "%s?gnmkdm=%s" % (_ZF_CLASS_TIMETABLE, _ZF_CLASS_TIMETABLE_GNMKDM)
    url = "%s%s" % (client.jxw_base, path)
    def request():
        return client.jwxt_session.post(
            url,
            data=params,
            headers={
                "Referer": url,
                "X-Requested-With": "XMLHttpRequest",
                "Origin": client.jxw_base,
            },
            timeout=30,
            allow_redirects=False,
        )
    resp = _net("班级推荐课表", request)
    _check_dead(client, resp)
    return _json_response(client, resp, "班级推荐课表")


def selected_courses(client, params):
    """当前已选课程（原始教务 JSON，由 App 解析）。"""
    _require_session(client)
    resp = _net("已选课程", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_SELECTED),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    return _json_response(client, resp, "已选课程")


def screened_out_courses(client, params):
    """被筛课程（教务「筛除结果查询」专门页面，原始 JSON，由 App 解析）。"""
    _require_session(client)
    ms = int(time.time() * 1000)
    path_url = "%s%s" % (client.jxw_base, _ZF_SCREENED_OUT)
    page_url = "%s?gnmkdm=%s" % (path_url, ZF_SCREENED_OUT_GNMKDM)
    url = "%s?doType=query&gnmkdm=%s&_=%d" % (
        path_url, ZF_SCREENED_OUT_GNMKDM, ms)
    resp = _net("筛除结果查询", lambda: client.jwxt_session.post(
        url,
        data=params,
        headers={
            "Referer": page_url,
            "X-Requested-With": "XMLHttpRequest",
            "Origin": client.jxw_base,
        },
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    return _json_response(client, resp, "筛除结果查询")


def sub_class_dialog(client, params):
    """父子教学班选择弹窗（读请求）：返回原始 HTML，由 App 解析。"""
    _require_session(client)
    resp = _net("子教学班选择", lambda: client.jwxt_session.post(
        _dialog_url(client),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    if not 200 <= resp.status_code < 300:
        raise DektError("子教学班选择页加载失败（HTTP %s）" % resp.status_code)
    return resp.text or "", resp.status_code


def sub_class_display(client, params):
    """父子教学班可选子班列表（读请求）：返回原始教务 JSON，由 App 解析。"""
    _require_session(client)
    resp = _net("子教学班选项", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_SUBCLASS_DISPLAY),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    return _json_response(client, resp, "子教学班选项")


def selected_sub_classes(client, params):
    """已选父子教学班的子班行（读请求）：返回原始教务 JSON，由 App 解析。"""
    _require_session(client)
    resp = _net("已选子教学班", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_SELECTED_SUBCLASSES),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    return _json_response(client, resp, "已选子教学班")


def select_course(client, params):
    """提交一次选课（写操作）：返回 (教务原文, HTTP 状态码)。

    绝不在这里自动重试；网络异常 / 超时由调用方按「结果不确定」交给 App 停止。
    """
    _require_session(client)
    resp = _net("选课提交", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_SELECT),
        data=params,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    _check_dead(client, resp)
    return resp.text, resp.status_code


def drop_course(client, params):
    """提交一次退课（写操作）：返回 (教务原文, HTTP 状态码)。

    成功正文通常为纯文本 1；绝不在这里自动重试或重新登录。
    """
    _require_session(client)
    data = dict(params)
    if not str(data.get("txbsfrl") or "").strip():
        # 页面退课固定传 0；旧版 App 取不到该字段时会发空串，这里兜底避免教务拒绝。
        data["txbsfrl"] = "0"
    resp = _net("退课提交", lambda: client.jwxt_session.post(
        _post_url(client, _ZF_DROP),
        data=data,
        headers=_course_headers(client),
        timeout=30,
        allow_redirects=False,
    ))
    body = resp.text or ""
    headers = getattr(resp, "headers", None) or {}
    _drop_log.info(
        "[course-select-drop] upstream status=%s ctype=%s len=%s body=%r",
        resp.status_code,
        headers.get("Content-Type", "") if hasattr(headers, "get") else "",
        len(body),
        body[:300],
    )
    _check_dead(client, resp)
    return resp.text, resp.status_code
