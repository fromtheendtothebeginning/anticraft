# features/campus_open.py — 校园服务开放接口（/api/campus-open/*）：供 App 等站外客户端调用
# 鉴权与站内完全同源：anticraft 账号 POST /api/login 换 30 天 JWT（Bearer，/api/refresh 滑动续期），
# 校园数据一律取自该账号在「我的 → 校园服务」配置的凭据（campus_creds），API 本身不经手校园密码。
# 相比站内 /api/campus/* 的 App 友好差异：VPN 连接在请求内等待 ≤40s（未就绪回 202 让客户端稍后
# 重试），学工/教务验证码先 AI 自动识别（需账号开启 auto_captcha + 配置识图模型），走不通时
# 返回 need_captcha 让 App 弹手动输入框（提交 /api/campus-open/captcha，换一张 GET 同路径）。
# 复用 campus_service 的会话/客户端单例，会话 key=user_id 与站内完全一致（App 与网页共享同一条隧道）。
# 学校侧约束：同一出口 IP 同时只有一条 VPN 隧道，隧道类接口多账号并发会互踢；
# 校园码/电费走校付宝公网直连，不占隧道。

import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session as OrmSession

from campus import snapshot as snap
from campus.dekt import DektError, DektNetworkError, is_captcha_error
from campus.ecard import EcardClient
from database import get_db
from deps import _log, _mask_sid, get_current_user_obj
from models import CampusCred, User

import features.campus_service as cs
from campus import activities as act
from features.campus_ecard import _qr_png_base64
from features.campus_ecard import _secrets as _ecard_secrets
from features.electricity import (
    _cred_and_secrets, _is_network_error, _own_connected_session, _save_record,
)
from features.electricity import electricity_history as _web_electricity_history

router = APIRouter()

CONNECT_WAIT_SECONDS = 40        # 数据接口内等待 VPN 隧道建立的上限（nginx 60s 代理超时内留余量）
RETRY_AFTER = 5                  # vpn_connecting（202）时建议客户端的重试间隔（秒）

# 轮询器线程内可借用站长的识图模型：账号只开了 AI 识码、自己没配识图模型时，
# 由 CAMPUS_POLL_VISION_USER 指定的账号代识别验证码。只对轮询线程生效，不影响
# 普通 App 请求（live 请求仍用账号自己的模型，避免悄悄花别人的 AI 额度）。
_POLL_CTX = threading.local()


def poll_vision_user(default_user_id):
    return getattr(_POLL_CTX, "vision_user_id", None) or default_user_id


class _Connecting(Exception):
    """VPN 隧道在等待窗口内未就绪（连接是异步的）：各数据接口转成 202 让客户端稍后重试"""


def _need_captcha_payload(e):
    """need_captcha 的统一应答：取一张新验证码交回客户端弹手动输入框（与网站站内流程同款）"""
    body = {"need_captcha": True, "mode": e.mode,
            "captcha_base64": cs._b64(e.captcha)}
    if getattr(e, "captcha_for", None):
        body["captcha_for"] = e.captcha_for
    return JSONResponse(status_code=200,
                        content=body)


class _NeedCaptcha(Exception):
    """登录需要验证码但无法自动识别（未开 AI 识码 / 未配识图模型 / 识图失败）：
    各数据接口转成 need_captcha 让客户端手动输入，提交走 POST /api/campus-open/captcha"""

    def __init__(self, mode, captcha, captcha_for=None):
        self.mode = mode
        self.captcha = captcha  # 验证码图片 bytes
        # mode=jwxt 现在先完成统一认证再换票，提示语要说清楚是哪套系统的验证码。
        self.captcha_for = captcha_for


def _connecting():
    return JSONResponse(status_code=202,
                        content={"vpn_connecting": True, "retry_after": RETRY_AFTER})


# ============================================================
# 会话与自动登录（anticraft 用户维度，key=user_id 与站内一致，天然复用同一条隧道）
# ============================================================

def _ensure_connected(m, user_id, sid, vpn_pwd, db=None):
    """确保该用户 VPN 隧道已建立（站内同款会话），等待至多 CONNECT_WAIT_SECONDS。

    连接是异步的（数十秒）：等待窗口内未就绪抛 _Connecting（→202）；
    登录失败（密码错误等）按错误内容转 401/502。
    共享隧道模式下返回 SessionView（当前用户凭据 + 共享隧道端口）。
    """
    tunnel = m.get("tunnel")
    if tunnel is not None:
        sess = tunnel.ensure(db, wait_seconds=CONNECT_WAIT_SECONDS)
        if sess is None:
            from campus.tunnel import in_auto_window, outside_window_error
            cur = tunnel.current_session() if hasattr(tunnel, "current_session") else None
            if not in_auto_window() and not (cur and cur.status in ("creating", "connecting")):
                raise HTTPException(status_code=409, detail=outside_window_error())
            err = tunnel.last_error or "共享隧道正在建立"
            if "没有可用账号" in err or "凭据" in err:
                raise HTTPException(status_code=502, detail=err)
            raise _Connecting()
        return tunnel.view(user_id, sid, vpn_pwd)
    sess = m["sessions"].get(user_id)
    if not sess or sess.status == "failed":
        try:
            m["sessions"].create(user_id, sid, vpn_pwd)
        except (ValueError, RuntimeError) as e:
            raise HTTPException(status_code=502, detail="VPN 会话创建失败：" + str(e))
        sess = m["sessions"].get(user_id)
    if sess is not None:
        # 请求一进来就标记活跃：轮询器别在隧道正建立时把它拆掉
        sess.last_used_at = time.time()
    deadline = time.time() + CONNECT_WAIT_SECONDS
    while True:
        sess = m["sessions"].get(user_id)
        if sess and sess.status == "connected" and m["docker"].tun_routes(sess) > 0:
            return sess
        if sess and sess.status == "failed":
            err = sess.error or "VPN 登录失败"
            raise HTTPException(status_code=401 if ("密码" in err or "账号" in err) else 502, detail=err)
        if time.time() >= deadline:
            raise _Connecting()
        time.sleep(1.5)


def _auto_login(client, sess, cred, user_id, db, mode):
    """确保学工(CAS)/教务已登录：先尝试 AI 识码（需账号开启 auto_captcha + 配置识图模型），
    走不通（未开/未配/识图失败/3 轮识别全错）退回手动——抛 _NeedCaptcha 让客户端弹验证码框，
    与网站站内 need_captcha 流程一致，不再给死路 400。

    mode: "xg"=学工统一身份认证（分数/活动），"jwxt"=教务系统（成绩/课表/考试）。
    """
    same_cred = (getattr(client, "student_id", None) == sess.student_id
                 and getattr(client, "_password", "") == sess.password)
    if same_cred and (client.session if mode == "xg" else client.jwxt_session) is not None:
        return client
    prepare = client.prepare_login if mode == "xg" else client.prepare_jwxt_login
    complete = client.complete_login if mode == "xg" else client.complete_jwxt_login
    name = "统一身份认证" if mode == "xg" else "教务系统"
    captcha_for = ("unified_auth" if mode == "jwxt" and client.auth_base else None)
    if cred.auto_captcha:
        vision = cs._resolve_vision_model(poll_vision_user(user_id), db)
        if vision:
            for _ in range(3):
                try:
                    pending = prepare(sess.student_id, sess.password)
                except DektError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                if pending is None:
                    return client
                if not pending.captcha:
                    raise HTTPException(status_code=502, detail="登录验证码获取失败，请稍后重试")
                text = cs._ai_solve_captcha(cs._b64(pending.captcha), vision)
                if not text:
                    break  # 识图失败 → 降级手动
                try:
                    complete(sess.student_id, text, pending=pending)
                    return client
                except DektError as e:
                    _log(f"campus-open {name}登录重试: {str(e)[:120]}")
                    # 验证码错才换一张再试；密码/账号错或换票失败立即返回，避免重复失败登录。
                    if not is_captcha_error(str(e)):
                        raise HTTPException(status_code=400, detail=str(e))
    # 手动兜底：被登录尝试消耗过的验证码不能退回，取一张全新的交回客户端
    try:
        pending = prepare(sess.student_id, sess.password)
    except DektError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if pending is None:
        return client
    if not pending.captcha:
        raise HTTPException(status_code=502, detail="登录验证码获取失败，请稍后重试")
    raise _NeedCaptcha(mode, pending.captcha, captcha_for=captcha_for)


def _tunnel_client(current_user, db, mode):
    """隧道类接口公共前奏：加载凭据 → 确保隧道 → 确保登录，返回 (client, cred)。

    凭据缺失 400 先于 Docker 检查（未配置账号拿到的是引导信息而非基础设施报错）。
    """
    cred = cs._load_cred(current_user, db)
    vpn_pwd = cs._decrypt_or_400(cred.vpn_password_enc)
    m = cs._mgrs()
    sess = _ensure_connected(m, current_user.id, cred.student_id, vpn_pwd, db)
    sess.last_used_at = time.time()   # 轮询器据此避让：最近有 App 请求的账号本轮不踢
    client = m["dekt"].get(current_user.id, sess)
    return _auto_login(client, sess, cred, current_user.id, db, mode), cred


# 「登录态没了」这类错误：清掉登录会话、重登一次就能自愈。
# 以前这种情况得等隧道容器被重建——成绩 / 课表导入会一直 400，用户只能自己去断开重连。
_SESSION_LOST_HINTS = ("未登录", "登录态失效", "登录已失效", "会话已过期")


def _session_lost(e):
    msg = str(e)
    return any(h in msg for h in _SESSION_LOST_HINTS)


def _drop_login(client, mode):
    """丢掉已失效的登录会话：下一次 _tunnel_client 会重新准备登录（走 AI 识码或弹验证码）。"""
    if mode == "jwxt":
        client.jwxt_session = None
        client.jwxt_pending = None
    else:
        client.session = None
        client.pending = None


def _tunnel_data(current_user, db, mode, run):
    """共享隧道下给隧道 HTTP 工作加并发闸门；关闭共享时保持旧行为。"""
    m = cs._mgrs()
    tunnel = m.get("tunnel")
    if tunnel is not None and not tunnel.acquire_gate(30):
        raise _Connecting()
    try:
        return _tunnel_data_locked(current_user, db, mode, run)
    finally:
        if tunnel is not None:
            tunnel.release_gate()


def _tunnel_data_locked(current_user, db, mode, run):
    """跑一次隧道类查询，顺带做两种自愈。

    * 登录态失效（未登录 / 已失效 / 会话过期）→ 清掉登录会话，重登一次再跑；
      以前这条路只能等隧道容器重建，成绩 / 课表导入会一直 400。
    * 连不上校园主机（[DektNetworkError]）→ 隧道看着在（tun0 有路由）但流量不通，
      通知会话管理器按同一套退避重建隧道，本次回一句可重试的人话；原来会变成
      一长串 urllib3 文本的 400，客户端也分不清要不要重试。
    """
    client, cred = _tunnel_client(current_user, db, mode)
    try:
        return run(client, cred)
    except DektNetworkError as e:
        name = "教务系统" if mode == "jwxt" else "学工系统"
        if cs._mark_broken(cs._mgrs(), current_user.id,
                           f"{name}连不上，正在重建校园网隧道…"):
            _log("campus-open 隧道疑似失效，已触发重连")
        raise HTTPException(status_code=502, detail=str(e))
    except DektError as e:
        if not _session_lost(e):
            raise
        _log(f"campus-open {mode} 登录态失效，清掉重登一次：{str(e)[:120]}")
        _drop_login(client, mode)
        client, cred = _tunnel_client(current_user, db, mode)
        return run(client, cred)


def _manual_client(current_user, db, mode):
    """验证码提交/换一张用的前奏：确保隧道与客户端，但不触发 _auto_login（否则又弹 need_captcha）。"""
    if mode not in ("xg", "jwxt"):
        raise HTTPException(status_code=400, detail="mode 须为 xg（统一身份认证）或 jwxt（教务系统）")
    m = cs._get_managers()
    if "error" in m:
        raise HTTPException(status_code=503, detail="校园基础设施不可用：" + m["error"])
    cred = None
    try:
        cred = cs._load_cred(current_user, db)
    except HTTPException:
        cred = None
    # 抢课等接口可能用 App 随请求带来的学号 / 密码登录了统一认证或教务
    # （与站内配置不同）：验证码提交 / 换一张必须沿用同一个账号，否则会拿错账号
    # 去 complete_login / complete_jwxt_login。
    sid = ""
    pwd = ""
    client = m["dekt"].clients.get(current_user.id)
    if client is not None and client.student_id:
        sid = client.student_id
        pwd = client._password or ""
    if not sid and cred:
        sid = cred.student_id
    if not pwd and cred and cred.vpn_password_enc:
        pwd = cs._decrypt_or_400(cred.vpn_password_enc)
    if not sid or not pwd:
        raise HTTPException(status_code=400, detail="请先在「连接设置」填写学号和统一身份认证密码")
    sess = _ensure_connected(m, current_user.id, sid, pwd, db)
    return m["dekt"].get(current_user.id, sess), sess


class OpenCaptchaRequest(BaseModel):
    mode: str = Field(..., description="xg=统一身份认证，jwxt=教务系统")
    captcha: str = Field(..., min_length=1, max_length=10, description="用户输入的验证码")


@router.post("/api/campus-open/captcha", tags=["校园开放接口"])
def open_captcha_submit(req: OpenCaptchaRequest,
                        current_user: User = Depends(get_current_user_obj),
                        db: OrmSession = Depends(get_db)):
    """提交手动验证码完成登录（配合数据接口的 need_captcha 响应）。
    成功后重试原数据请求即可；验证码错误回 400 detail（含「验证码」→ 换一张重输，其他直接提示）。"""
    client, _sess = _manual_client(current_user, db, req.mode)
    name = "统一身份认证" if req.mode == "xg" else "教务系统"
    try:
        if req.mode == "jwxt":
            client.complete_jwxt_login(client.student_id, req.captcha.strip())
        else:
            client.complete_login(client.student_id, req.captcha.strip())
    except DektError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _log(f"campus-open {name} 手动验证码登录成功 user={current_user.id}")
    return {"ok": True}


@router.get("/api/campus-open/captcha", tags=["校园开放接口"])
def open_captcha_refresh(mode: str = "xg",
                         current_user: User = Depends(get_current_user_obj),
                         db: OrmSession = Depends(get_db)):
    """换一张验证码（need_captcha 之后用户点「换一张」）：重新 prepare 取新验证码图。
    会话期间已被其他途径登录成功时返回 logged_in=true，客户端直接重试原请求。"""
    client, sess = _manual_client(current_user, db, mode)
    prepare = client.prepare_jwxt_login if mode == "jwxt" else client.prepare_login
    try:
        pending = prepare(sess.student_id, sess.password)
    except DektError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if pending is None:
        return {"ok": True, "logged_in": True}
    if not pending.captcha:
        raise HTTPException(status_code=502, detail="登录验证码获取失败，请稍后重试")
    return {"ok": True, "logged_in": False, "captcha_base64": cs._b64(pending.captcha)}


# ============================================================
# 会话状态 / 断开
# ============================================================

@router.get("/api/campus-open/status", tags=["校园开放接口"])
def open_status(current_user: User = Depends(get_current_user_obj), db: OrmSession = Depends(get_db)):
    """当前账号的校园服务配置与 VPN 会话状态（App 据此引导用户去网站配置缺项）"""
    c = db.query(CampusCred).filter(CampusCred.user_id == current_user.id).first()
    configured = bool(c and c.student_id)
    m = cs._get_managers()
    if "error" in m:
        session = {"connected": False, "status": "unavailable", "error": m["error"]}
        client = None
    else:
        tunnel = m.get("tunnel")
        if tunnel is not None:
            sess = tunnel.view_for_user(current_user.id, db)
        else:
            sess = m["sessions"].get(current_user.id)
        session = cs._session_payload(sess, m["docker"])
        client = m["dekt"].clients.get(current_user.id)
    return {"ok": True, "configured": configured,
            "student_id_masked": _mask_sid(c.student_id) if configured else None,
            "has_pay_password": bool(c and c.pay_password_enc),
            "has_dorm": bool(c and (c.dorm or "").strip()),
            "auto_captcha": bool(c and c.auto_captcha),
            "session": session,
            "cas_ready": bool(client and client.session is not None),
            "jwxt_ready": bool(client and client.jwxt_session is not None)}


@router.post("/api/campus-open/disconnect", tags=["校园开放接口"])
def open_disconnect(current_user: User = Depends(get_current_user_obj)):
    """旧模式释放当前账号的隧道；共享模式只清本人登录态，不拆全体共用的隧道。"""
    m = cs._get_managers()
    if "error" not in m:
        if m.get("tunnel") is not None:
            # 共享隧道是全体用户的出口，单用户断开只清自己的登录态。
            m["dekt"].drop(current_user.id)
        else:
            m["sessions"].disconnect(current_user.id)
            m["dekt"].drop(current_user.id)
    return {"ok": True}


# ============================================================
# 隧道类数据接口（学工/教务，依赖 VPN；未就绪返回 202）
# ============================================================

@router.get("/api/campus-open/score", tags=["校园开放接口"])
def open_score(current_user: User = Depends(get_current_user_obj), db: OrmSession = Depends(get_db)):
    """第二课堂达标分数（德智体美劳细分）"""
    try:
        return {"ok": True, "data": _tunnel_data(
            current_user, db, "xg", lambda c, cr: c.fetch_score(cr.student_id))}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/score/credits", tags=["校园开放接口"])
def open_score_credits(current_user: User = Depends(get_current_user_obj),
                       db: OrmSession = Depends(get_db)):
    """第二课堂加分明细（每次活动参与记录 + 学分）"""
    try:
        return {"ok": True, "records": _tunnel_data(
            current_user, db, "xg", lambda c, cr: c.fetch_credit_records())}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/grades", tags=["校园开放接口"])
def open_grades(request: Request, xnm: str = "", xqm: str = "",
                current_user: User = Depends(get_current_user_obj),
                db: OrmSession = Depends(get_db)):
    """成绩单（含绩点）。xnm=学年（如 2025），xqm=学期码（第一学期 3 / 第二学期 12）；
    都不传=全部学期，并在 data.terms 里返回可选学期列表。"""
    try:
        return {"ok": True, "data": _tunnel_data(
            current_user, db, "jwxt",
            lambda c, cr: c.fetch_grades(cr.student_id, xnm=xnm, xqm=xqm))}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/grades/detail", tags=["校园开放接口"])
def open_grade_detail(jxb_id: str = "", xh_id: str = "", xnm: str = "",
                      xqm: str = "", kcmc: str = "",
                      current_user: User = Depends(get_current_user_obj),
                      db: OrmSession = Depends(get_db)):
    """一门课的成绩分项（平时 / 期中 / 期末各自的比例与得分）。

    列表接口只给总评，分项只在正方的成绩详情页里，所以这里另开一次请求。
    参数取成绩行上带回来的 jxb_id / xh_id / xnm / xqm / kcmc。
    分项拿不到时返回空 items（total 仍是总评）：分项只是锦上添花，不该整页报错。
    """
    grade = {"jxb_id": jxb_id, "xh_id": xh_id, "xnm": xnm, "xqm": xqm,
             "kcmc": kcmc}
    try:
        return {"ok": True, "data": _tunnel_data(
            current_user, db, "jwxt",
            lambda c, cr: c.fetch_grade_detail(grade))}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/jwxt/web", tags=["校园开放接口"])
def open_jwxt_web(current_user: User = Depends(get_current_user_obj),
                  db: OrmSession = Depends(get_db)):
    """内嵌教务网页（评教助手）用：服务器已登录的教务 Cookie + 教务域名。

    服务器模式下手机在外网打不开教务页：客户端把 WebView 代理指向该账号隧道容器的
    HTTP 代理端口（/api/campus-open/status 里的 session.host + session.http_port），
    再带上这里下发的 Cookie，网页打开就是登录态，不用在内嵌网页里再登一次。
    """
    def run(client, cred):
        sess = client.jwxt_session
        if sess is None:
            raise DektError("未登录教务系统")
        return {"cookies": dict(sess.cookies), "jwxt_base": client.jxw_base}
    try:
        return {"ok": True, "data": _tunnel_data(current_user, db, "jwxt", run)}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/academic", tags=["校园开放接口"])
def open_academic(current_user: User = Depends(get_current_user_obj),
                  db: OrmSession = Depends(get_db)):
    """学业情况（学生学业情况查询 N105515）：整体统计 + 培养方案类别学分要求与课程明细。"""
    try:
        return {"ok": True, "data": _tunnel_data(
            current_user, db, "jwxt", lambda c, cr: c.fetch_academic_status(cr.student_id))}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/activities", tags=["校园开放接口"])
def open_activities(current_user: User = Depends(get_current_user_obj), db: OrmSession = Depends(get_db)):
    """第二课堂活动列表（结构化看板视图）"""
    try:
        return {"ok": True, "data": _tunnel_data(
            current_user, db, "xg", lambda c, cr: act.activities_payload(c))}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/activities/signed", tags=["校园开放接口"])
def open_signed_activities(current_user: User = Depends(get_current_user_obj),
                           db: OrmSession = Depends(get_db)):
    """已报名的第二课堂活动（学工「我的活动」）"""
    try:
        return {"ok": True, "activities": _tunnel_data(
            current_user, db, "xg", lambda c, cr: c.fetch_signed_activities())}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/campus-open/activities/{aid}", tags=["校园开放接口"])
def open_activity_detail(aid: str, current_user: User = Depends(get_current_user_obj),
                         db: OrmSession = Depends(get_db)):
    """单个活动详情（hdms 活动说明全文 + 名额/报名线索）"""
    try:
        data = _tunnel_data(current_user, db, "xg",
                            lambda c, cr: c.fetch_activity_detail(aid))
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    hdms = str(data.get("hdms") or "")
    detail = {"id": aid, "signed": str(data.get("bm")) == "1"}
    # 元信息（名称 / 起止 / 报名窗口 / 地点 / 主办方 / 校区）：学校详情接口其实都
    # 返回了，之前只透传说明——扫码直接进详情页时没有列表项，就会开天窗。
    for src, dst in (("hdmc", "name"), ("hdkssj", "start"), ("hdjssj", "end"),
                     ("hdbmkssj", "bm_start"), ("hdbmjssj", "bm_end"),
                     ("hddd", "place"), ("zbfmc", "host"), ("xqmc", "campus")):
        v = data.get(src)
        if v is not None and str(v).strip():
            detail[dst] = v
    # 详情只覆盖它确实有的字段：客户端是 {...列表项, ...详情} 合并，
    # 空值会把列表项里的名额 / 满员信息盖掉，导致点报名前判断不出「已人满」。
    if hdms:
        detail["hdms"] = hdms
    quota = act.extract_quota(hdms)
    if quota:
        detail["quota"] = quota
    signup = act.extract_signup(hdms)
    if signup:
        detail["signup"] = signup
    enrolled = act.enrolled_of(data)
    if enrolled is not None:
        detail["enrolled"] = enrolled
    status_code = str(data.get("hdbmzt") or "").strip()
    if status_code:
        detail["status_code"] = status_code
    status_text = act.status_text_of(data)
    if status_text:
        detail["status_text"] = status_text
    return {"ok": True, "data": detail}


class OpenActivitySignupRequest(BaseModel):
    grjs: str = Field("", max_length=200, description="个人角色（可选）")
    grgzjl: str = Field("", max_length=500, description="个人工作经历（可选）")
    hjry: str = Field("", max_length=200, description="合影人员（可选）")
    bmyy: str = Field("", max_length=500, description="报名原因（可选）")
    zyjn: str = Field("", max_length=200, description="专业技能（可选）")


@router.post("/api/campus-open/activities/{aid}/signup", tags=["校园开放接口"])
def open_activity_signup(aid: str, req: OpenActivitySignupRequest,
                         current_user: User = Depends(get_current_user_obj),
                         db: OrmSession = Depends(get_db)):
    """第二课堂活动报名（学工工作流 hdsq.zf）：预填字段（学籍/活动/学分）由服务端
    从学校表单页解析回传，客户端只传自述字段。写操作：服务端只提交一次、绝不重试，
    客户端同样必须禁止自动重试"""
    extras = {"grjs": req.grjs, "grgzjl": req.grgzjl, "hjry": req.hjry,
              "bmyy": req.bmyy, "zyjn": req.zyjn}
    try:
        data = _tunnel_data(
            current_user, db, "xg", lambda c, cr: c.signup_activity(aid, extras))
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 报名成功后活动列表 / 我的报名立刻过期；App 下次读缓存会回退到实时接口
    snap.invalidate_safe(db, current_user.id, ("activities", "signed"))
    return {"ok": True, "data": data}


class OpenActivitySignRequest(BaseModel):
    hdId: str = Field(..., min_length=1, max_length=64, description="活动 ID（签到二维码路径段）")
    hdActId: str = Field(..., min_length=1, max_length=64,
                         description="签到场次 ID（签到二维码路径段）")


@router.post("/api/campus-open/activities/sign", tags=["校园开放接口"])
def open_activity_sign(req: OpenActivitySignRequest,
                       current_user: User = Depends(get_current_user_obj),
                       db: OrmSession = Depends(get_db)):
    """第二课堂扫码签到 / 签退（学工 signInOrSignOut.zf）：学校按场次判定方向，
    返回 msg 为学校判定原文。写操作：服务端只提交一次、绝不重试，客户端同样必须
    禁止自动重试"""
    try:
        data = _tunnel_data(
            current_user, db, "xg",
            lambda c, cr: c.sign_in_or_sign_out(req.hdId, req.hdActId))
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    snap.invalidate_safe(db, current_user.id, ("activities", "signed"))
    return {"ok": True, "data": data}


class OpenActivityTrainSignRequest(BaseModel):
    hdId: str = Field(..., min_length=1, max_length=64, description="活动 ID（报名二维码路径段）")
    pxId: str = Field(..., min_length=1, max_length=64,
                      description="培训 / 报名场次 ID（报名二维码路径段）")


@router.post("/api/campus-open/activities/train-sign", tags=["校园开放接口"])
def open_activity_train_sign(req: OpenActivityTrainSignRequest,
                             current_user: User = Depends(get_current_user_obj),
                             db: OrmSession = Depends(get_db)):
    """第二课堂报名（培训）二维码的扫码签到（学工 shsj/qd.zf）：返回 msg 为学校
    判定原文。写操作：服务端只提交一次、绝不重试，客户端同样必须禁止自动重试"""
    try:
        data = _tunnel_data(
            current_user, db, "xg",
            lambda c, cr: c.training_sign_in(req.hdId, req.pxId))
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    snap.invalidate_safe(db, current_user.id, ("activities", "signed"))
    return {"ok": True, "data": data}


class OpenWeekRequest(BaseModel):
    xnm: str = ""
    xqm: str = ""
    zs: int = Field(1, ge=1, le=40, description="周次（第几周，1 起）")


@router.post("/api/campus-open/timetable/week", tags=["校园开放接口"])
def open_timetable_week(req: OpenWeekRequest, current_user: User = Depends(get_current_user_obj),
                        db: OrmSession = Depends(get_db)):
    """课表单周查询（教务移动端接口）：courses + 该周日期安排 + 学期名/年级"""
    try:
        data = _tunnel_data(
            current_user, db, "jwxt",
            lambda c, cr: c.fetch_kbcx(cr.student_id, xnm=req.xnm, xqm=req.xqm, zs=req.zs))
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "zs": req.zs, **data}


class OpenExamRequest(BaseModel):
    xnm: str = ""
    xqm: str = ""


@router.post("/api/campus-open/timetable/exams", tags=["校园开放接口"])
def open_timetable_exams(req: OpenExamRequest, current_user: User = Depends(get_current_user_obj),
                         db: OrmSession = Depends(get_db)):
    """考试安排查询（教务考试查询）：结构化考试列表"""
    try:
        return {"ok": True, "exams": _tunnel_data(
            current_user, db, "jwxt",
            lambda c, cr: c.fetch_exams(xnm=req.xnm, xqm=req.xqm))}
    except _Connecting:
        return _connecting()
    except _NeedCaptcha as e:
        return _need_captcha_payload(e)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


# ============================================================
# 校付宝直连接口（校园码/电费，不占 VPN 隧道；凭据取网站配置）
# ============================================================

@router.get("/api/campus-open/ecard", tags=["校园开放接口"])
def open_ecard(current_user: User = Depends(get_current_user_obj), db: OrmSession = Depends(get_db)):
    """校园码（付款码）+ 校园卡余额（校付宝公网直连）；code 55 秒刷新"""
    student_id, real_name, pay_pwd = _ecard_secrets(current_user, db)
    try:
        result = EcardClient().qrcode_and_balance(student_id, real_name, pay_pwd)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"校园码获取失败：{e}")
    code = result["code"]
    return {"ok": True, "data": {"image": _qr_png_base64(code), "type": "image/png",
                                 "code": code, "card_balance": result.get("balance"),
                                 "refresh": 55}}


@router.post("/api/campus-open/electricity/query", tags=["校园开放接口"])
def open_electricity_query(current_user: User = Depends(get_current_user_obj),
                           db: OrmSession = Depends(get_db),
                           record: bool = True):
    """宿舍电费余额（校付宝直连；网络类失败且本人 VPN 已连接时借道本人隧道重试一次）。

    record=True 时结果写入站内电费历史（与网站折线图同口径）；轮询器传 False，
    避免每小时多一条几乎一样的余额记录把折线图挤爆。"""
    from campus.electricity import ElectricityClient

    cred, dorm, real_name, pay_pwd = _cred_and_secrets(current_user, db)
    try:
        result = ElectricityClient().query(cred.student_id, real_name, pay_pwd, dorm)
    except Exception as e:
        sess = _own_connected_session(current_user.id) if _is_network_error(e) else None
        if sess is None:
            raise HTTPException(status_code=400, detail=f"电费查询失败：{e}")
        try:
            result = ElectricityClient(proxy_host="127.0.0.1", socks_port=sess.socks_port).query(
                cred.student_id, real_name, pay_pwd, dorm)
        except Exception as e2:
            raise HTTPException(status_code=400, detail=f"电费查询失败：{e2}")
    if record:
        _save_record(db, current_user.id, dorm, result.get("balance"),
                     result.get("remain"), result.get("raw"))
    return {"ok": True, "data": {"balance": result.get("balance"),
                                 "card_balance": result.get("card_balance"),
                                 "remain": result.get("remain"), "dorm": dorm}}


@router.get("/api/campus-open/electricity/history", tags=["校园开放接口"])
def open_electricity_history(days: int = 90, current_user: User = Depends(get_current_user_obj),
                             db: OrmSession = Depends(get_db)):
    """电费历史记录（最近 N 天 1~365，时间升序）——网站折线图同源数据"""
    return _web_electricity_history(days=days, current_user=current_user, db=db)


class OpenRechargeRequest(BaseModel):
    amount: float = Field(..., description="充值金额（元），0.01 - 500")


@router.post("/api/campus-open/electricity/recharge", tags=["校园开放接口"])
def open_electricity_recharge(req: OpenRechargeRequest,
                              current_user: User = Depends(get_current_user_obj),
                              db: OrmSession = Depends(get_db)):
    """缴纳电费（直连，只调用一次、绝不重试——避免重复扣款，客户端勿自行重试本接口）"""
    if not (0 < req.amount <= 500):
        raise HTTPException(status_code=400, detail="金额须在 0.01 - 500 元之间")
    from campus.electricity import ElectricityClient

    cred, dorm, real_name, pay_pwd = _cred_and_secrets(current_user, db)
    try:
        result = ElectricityClient().recharge(cred.student_id, real_name, pay_pwd, dorm, req.amount)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"充值失败：{e}")
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("message") or "充值失败")

    # 支付成功：无论复查是否成功都必须落一条记录（否则充值金额丢失）
    new_balance = new_remain = query_raw = None
    try:
        q = ElectricityClient().query(cred.student_id, real_name, pay_pwd, dorm)
        new_balance, new_remain, query_raw = q.get("balance"), q.get("remain"), q.get("raw")
    except Exception:
        pass
    _save_record(db, current_user.id, dorm, new_balance, new_remain,
                 {"recharge": result.get("raw"), "query_after": query_raw},
                 recharge_amount=result.get("amount"))
    # 余额已经变了，别让 App 再读充值前的快照
    snap.invalidate_safe(db, current_user.id, ("electricity",))
    return {"ok": True, "message": result.get("message") or "充值成功",
            "data": {"balance": new_balance, "card_balance": result.get("balance"),
                     "amount": result.get("amount")}}
