"""校园开放接口：服务器模式代理抢课（正方教务 9.0）。

App 在服务器模式把连接设置里填写的学号 / 统一身份认证密码随请求发来，
这里用这一组凭据登录该用户自己的教务会话（复用校园网隧道），表单参数由 App
按直连同款规则构造，服务端只做隧道内的 HTTP 转发。凭据不落库、不写日志。
"""

import time
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session as OrmSession

from campus import course_select as zf
from campus.dekt import DektError, DektNetworkError
from database import get_db
from deps import _log, get_current_user_obj
from models import CampusCred, User

import features.campus_service as cs
from features.campus_open import (
    _auto_login,
    _Connecting,
    _connecting,
    _drop_login,
    _ensure_connected,
    _NeedCaptcha,
    _need_captcha_payload,
    _session_lost,
)

router = APIRouter()


class CourseSelectRequest(BaseModel):
    student_id: str = ""
    password: str = ""
    params: dict = Field(default_factory=dict)


def _params(req):
    raw = req.params or {}
    return {str(k): "" if v is None else str(v) for k, v in raw.items()}


def _course_tunnel_client(current_user, db, sid, pwd, *, ensure_login=True):
    """用请求携带的学号/密码确保隧道与教务登录态；不依赖站内 campus_creds。

    读接口（ensure_login=True）先用统一认证 CAS 登录，再经 /sso/jziotlogin 接管
    教务会话；写接口（ensure_login=False）只使用刷新教学班时已经建好的教务会话，
    绝不在这里登录、弹验证码或自动重试。
    """
    m = cs._mgrs()
    sess = _ensure_connected(m, current_user.id, sid, pwd, db)
    sess.last_used_at = time.time()
    client = m["dekt"].get(current_user.id, sess)
    # 换了账号或密码：必须丢掉旧的 DektClient 登录态，绝不能拿上一个账号的 Cookie 选课。
    if (client.student_id or client._password) and (
        client.student_id != sid
        or client._password != pwd
    ):
        m["dekt"].drop(current_user.id)
        client = m["dekt"].get(current_user.id, sess)
    if not ensure_login:
        if client.jwxt_session is None:
            raise DektError("选课会话尚未建立，请重新查询后再试")
        return client
    # 站内开启过 AI 识码就继续借用；没配置站内凭据时只走手动验证码。
    cred = db.query(CampusCred).filter(CampusCred.user_id == current_user.id).first()
    login_cred = cred if cred is not None else SimpleNamespace(auto_captcha=False)
    # 抢课页填的是统一身份认证密码；不能拿它去提交正方账号密码表单。
    client = _auto_login(client, sess, login_cred, current_user.id, db, "xg")
    if client.jwxt_session is None:
        client.adopt_jwxt_via_cas()
    return client


def _run_course(current_user, db, sid, pwd, run, retry_session,
                *, ensure_login=True):
    m = cs._mgrs()
    tunnel = m.get("tunnel")
    if tunnel is not None and not tunnel.acquire_gate(30):
        raise _Connecting()
    try:
        client = _course_tunnel_client(
            current_user, db, sid, pwd, ensure_login=ensure_login)
        def invoke(c):
            try:
                return run(c)
            except DektNetworkError as e:
                if cs._mark_broken(
                    cs._mgrs(), current_user.id,
                    "教务系统连不上，正在重建校园网隧道…",
                ):
                    _log("campus-open 抢课隧道疑似失效，已触发重连")
                raise HTTPException(status_code=502, detail=str(e))
        try:
            return invoke(client)
        except DektError as e:
            if not retry_session or not _session_lost(e):
                raise
            _log(f"campus-open 抢课登录态失效，清掉重登一次：{str(e)[:120]}")
            _drop_login(client, "jwxt")
            client = _course_tunnel_client(
                current_user, db, sid, pwd, ensure_login=ensure_login)
            # 重登后的第二次请求若隧道又断了（或本来就是写操作）同样按 502 / 原错误返回，
            # 写操作绝不能因为登录态重试而多提交一次。
            return invoke(client)
    finally:
        if tunnel is not None:
            tunnel.release_gate()


def _course_call(current_user, db, req, run, *, retry_session=True,
                 ensure_login=True):
    sid = (req.student_id or "").strip()
    pwd = req.password or ""
    if not sid or not pwd:
        raise HTTPException(
            status_code=400,
            detail="请先在「连接设置」填写学号和统一身份认证密码",
        )
    try:
        return _run_course(
            current_user, db, sid, pwd, run, retry_session,
            ensure_login=ensure_login,
        )
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


def _payload_or_error(res, make_payload):
    if isinstance(res, JSONResponse):
        return res
    return make_payload(res)


@router.post("/api/campus-open/course-select/scopes/index", tags=["校园开放接口"])
def open_course_scopes_index(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：先 GET 页面壳再 POST 详情，返回详情 HTML（App 解析类别）。"""
    res = _course_call(
        current_user, db, req, lambda c: zf.course_index(c), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "html": r[0], "status": r[1]})


@router.post("/api/campus-open/course-select/scopes/display", tags=["校园开放接口"])
def open_course_scopes_display(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：请求某选课类别的展示页（参数由 App 构造）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.course_display(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "html": r[0], "status": r[1]})


@router.post("/api/campus-open/course-select/offers", tags=["校园开放接口"])
def open_course_offers(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：当前轮次的课程列表（原始教务 JSON）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.course_offers(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "data": r})


@router.post("/api/campus-open/course-select/sections", tags=["校园开放接口"])
def open_course_sections(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：某门课的教学班列表（原始教务 JSON）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.course_sections(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "data": r})


@router.post("/api/campus-open/course-select/class-timetable", tags=["校园开放接口"])
def open_course_class_timetable(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式：班级推荐课表（按行政班；原始教务 JSON，由 App 解析）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.class_recommended_timetable(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "data": r})


@router.post("/api/campus-open/course-select/sub-classes", tags=["校园开放接口"])
def open_course_sub_classes(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：父子教学班选择弹窗（原始 HTML）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.sub_class_dialog(c, params), retry_session=True,
    )
    return _payload_or_error(
        res, lambda r: {"ok": True, "body": r[0], "status": r[1]})


@router.post(
    "/api/campus-open/course-select/sub-class-display",
    tags=["校园开放接口"],
)
def open_course_sub_class_display(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：父子教学班可选子班列表（原始教务 JSON）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.sub_class_display(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "data": r})


@router.post(
    "/api/campus-open/course-select/selected-sub-classes",
    tags=["校园开放接口"],
)
def open_course_selected_sub_classes(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：已选父子教学班的子班行（原始教务 JSON）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.selected_sub_classes(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "data": r})


@router.post("/api/campus-open/course-select/selected", tags=["校园开放接口"])
def open_course_selected(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：当前已选课程（原始教务 JSON）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.selected_courses(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "data": r})


@router.post("/api/campus-open/course-select/screened-out", tags=["校园开放接口"])
def open_course_screened_out(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式：被筛课程（教务筛除结果专门查询的原始 JSON）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.screened_out_courses(c, params), retry_session=True,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "data": r})


@router.post("/api/campus-open/course-select/select", tags=["校园开放接口"])
def open_course_select(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：提交一次选课（写操作，不登录、不自动重试）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.select_course(c, params), retry_session=False,
        ensure_login=False,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "body": r[0], "status": r[1]})


@router.post("/api/campus-open/course-select/drop", tags=["校园开放接口"])
def open_course_drop(
    req: CourseSelectRequest,
    current_user: User = Depends(get_current_user_obj),
    db: OrmSession = Depends(get_db),
):
    """服务器模式抢课：提交一次退课（写操作，不登录、不自动重试）。"""
    params = _params(req)
    res = _course_call(
        current_user, db, req,
        lambda c: zf.drop_course(c, params), retry_session=False,
        ensure_login=False,
    )
    return _payload_or_error(res, lambda r: {"ok": True, "body": r[0], "status": r[1]})
