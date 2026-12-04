# features/campus_poll.py — 校园数据每小时轮询（08:00-20:00）+ App 只读快照接口
#
# 设计：
#   * 每个配置了校园凭据、且开了 AI 识码 / 配了识图模型的账号，每小时查一次；
#   * 学校侧同一出口 IP 只允许一条 VPN，所以账号严格串行，查完立刻拆会话；
#   * 某个账号最近 10 分钟有 App 实时请求时跳过本轮，避免把正在用的隧道踢掉；
#   * 结果写 campus_snapshots，App 通过 GET /api/campus-open/snapshot 读最新缓存；
#   * 校园码（55 秒过期）不缓存，仍由 App 实时请求。
#
# 启用：服务器 .env 加 CAMPUS_POLL=1（本地开发默认关闭，避免踢掉本机会话）。

import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session as OrmSession

from campus import snapshot as snap
from database import SessionLocal, get_db
from deps import _log, get_current_user_obj
from models import CampusCred, User

import features.campus_open as co
import features.campus_service as cs

router = APIRouter()

CN_TZ = timezone(timedelta(hours=8))
POLL_HOURS = tuple(range(8, 21))          # 08:00 - 20:00（含 20 点这一轮）


def _env_int(name, default, low, high):
    try:
        return max(low, min(high, int(os.getenv(name, str(default)))))
    except (TypeError, ValueError):
        return default


POLL_MINUTE = _env_int("CAMPUS_POLL_MINUTE", 5, 0, 59)
STARTUP_DELAY = 60                         # 服务启动后先让 DB / Docker 就绪
ACTIVE_GRACE = _env_int("CAMPUS_POLL_ACTIVE_GRACE", 600, 0, 86400)
ENABLED = os.getenv("CAMPUS_POLL", "0") == "1"
SHARED = os.getenv("CAMPUS_SHARED_TUNNEL", "0") == "1"
# 旧模式（按用户轮换）下心跳和轮询都要独占同一条学校 VPN：宁可轮询不启动，也别让两者互相踢。
# 共享隧道模式由 campus-tunnel supervisor 统一保活，不再有独立的 end 心跳。
if ENABLED and not SHARED and os.getenv("CAMPUS_HEARTBEAT") == "1":
    _log("[campus-poll] CAMPUS_HEARTBEAT=1 与轮询冲突，轮询不启动；请把服务器 .env 的 CAMPUS_HEARTBEAT 设为 0")
    ENABLED = False

_ROUND_LOCK = threading.Lock()

# kind -> 登录域：xg = 学工 CAS，jwxt = 教务，direct = 校付宝公网
_GROUP = {
    "score": "xg", "credits": "xg", "activities": "xg", "signed": "xg",
    "grades": "jwxt", "academic": "jwxt", "timetable": "jwxt", "exams": "jwxt",
    "electricity": "direct",
}


class _Skip(Exception):
    """本类型这轮拿不到（验证码、未配置等），不重试。"""


class _Retry(Exception):
    """VPN 还在建立（202），等几秒重试同一接口。"""


def infer_semester(now: datetime = None):
    """与 App 的 AppState.inferSemester 保持一致：xqm 3=第一学期，12=第二学期。"""
    now = now or datetime.now(CN_TZ)
    y, m = now.year, now.month
    if m >= 9:
        return str(y), "3"
    if 3 <= m <= 8:
        return str(y - 1), "12"
    return str(y - 1), "3"


def _as_payload(resp):
    """把接口返回值归一成可缓存的 dict；202 / need_captcha 转成控制异常。"""
    if isinstance(resp, JSONResponse):
        try:
            body = json.loads(resp.body)
        except Exception:
            body = {}
        if resp.status_code == 202 or body.get("vpn_connecting"):
            raise _Retry()
        if body.get("need_captcha"):
            raise _Skip("需要手动验证码")
        raise _Skip(body.get("detail") or ("HTTP %s" % resp.status_code))
    if isinstance(resp, dict) and resp.get("ok"):
        return resp
    raise _Skip("接口没有返回 ok")


def _call_endpoint(fn, retries=2, wait=5):
    """跑一个开放接口；202（建隧道中）按 retry_after 节奏重试。"""
    last = None
    for i in range(max(1, retries)):
        try:
            return _as_payload(fn())
        except _Retry as e:
            last = e
            if i < retries - 1:
                time.sleep(wait)
    raise last or _Retry()


def _collect_timetable(user, db, xnm, xqm, errors):
    """整学期逐周抓：与 App 的导入循环同口径，遇到「没有课表」就停。"""
    weeks = {}
    for w in range(1, 41):                 # 与插件配置 maxSemesterWeeks 一致
        try:
            payload = _call_endpoint(
                lambda w=w: co.open_timetable_week(
                    co.OpenWeekRequest(xnm=xnm, xqm=xqm, zs=w),
                    current_user=user, db=db))
        except HTTPException as e:
            detail = str(e.detail or "")
            if "没有课表" in detail or "超出学期" in detail:
                break
            errors["timetable"] = detail[:160]
            return None
        except _Skip as e:
            errors["timetable"] = str(e)
            return None
        except _Retry:
            errors["timetable"] = "VPN 隧道未就绪"
            return None
        except Exception as e:
            errors["timetable"] = str(e)[:160]
            return None
        weeks[str(w)] = payload
    if not weeks:
        return None
    return {"ok": True, "xnm": xnm, "xqm": xqm, "weeks": weeks}


def _poll_user(user_id, db):
    """串行查一个账号的全部可缓存数据；返回 (成功项, 失败项)。"""
    user = db.query(User).filter(User.id == user_id).first()
    if user is None:
        return {}, {"_": "用户不存在"}

    items, errors = {}, {}
    blocked = set()

    def attempt(kind, fn):
        group = _GROUP.get(kind)
        if group in blocked:
            errors[kind] = "本域已跳过"
            return
        try:
            payload = _call_endpoint(fn)
            items[kind] = payload
        except HTTPException as e:
            errors[kind] = str(e.detail or "")[:160]
            if "验证码" in errors[kind]:
                blocked.add(group)
        except _Skip as e:
            errors[kind] = str(e)[:160]
            if "验证码" in errors[kind]:
                blocked.add(group)
        except _Retry:
            errors[kind] = "VPN 隧道未就绪"
            # 隧道没起来时整个隧道域都别反复等，直连类（电费）不受影响
            blocked.update(("xg", "jwxt"))
        except Exception as e:
            errors[kind] = str(e)[:160]

    # 校付宝直连先查：不依赖 VPN，隧道挂了也能拿到电费
    attempt("electricity", lambda: co.open_electricity_query(
        current_user=user, db=db, record=False))

    # 学工（xg）：分数 / 加分明细 / 活动列表 / 我的报名
    attempt("score", lambda: co.open_score(current_user=user, db=db))
    attempt("credits", lambda: co.open_score_credits(current_user=user, db=db))
    attempt("activities", lambda: co.open_activities(current_user=user, db=db))
    attempt("signed", lambda: co.open_signed_activities(current_user=user, db=db))

    # 教务（jwxt）：成绩 / 学业情况 / 课表 / 考试
    attempt("grades", lambda: co.open_grades(
        request=None, current_user=user, db=db))
    attempt("academic", lambda: co.open_academic(current_user=user, db=db))

    xnm, xqm = infer_semester()
    if "jwxt" not in blocked:
        timetable = _collect_timetable(user, db, xnm, xqm, errors)
        if timetable:
            items["timetable"] = timetable
        else:
            errors.setdefault("timetable", "没有课表数据")
            if errors.get("timetable") == "VPN 隧道未就绪":
                blocked.add("jwxt")
    else:
        errors["timetable"] = "本域已跳过"

    def _exams():
        payload = _call_endpoint(lambda: co.open_timetable_exams(
            co.OpenExamRequest(xnm=xnm, xqm=xqm), current_user=user, db=db))
        return {"ok": True, "xnm": xnm, "xqm": xqm,
                "exams": payload.get("exams") or []}

    attempt("exams", _exams)

    return items, errors


def _poll_vision_id(db):
    """CAMPUS_POLL_VISION_USER：轮询时可借用谁的识图模型（用户 ID 或用户名）。"""
    raw = os.getenv("CAMPUS_POLL_VISION_USER", "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        u = db.query(User).filter(User.username == raw).first()
        if u is None:
            _log("[campus-poll] CAMPUS_POLL_VISION_USER=%s 找不到对应用户，改用账号自己的识图模型" % raw)
            return None
        return u.id


def _eligible(cred, db, vision_uid=None):
    """无人值守条件：自己/借用的识图模型能过验证码，或还有可复用的登录 Cookie。"""
    if not cred.student_id or not cred.vpn_password_enc:
        return False, "未配置学号 / VPN 密码"
    if cred.auto_captcha:
        try:
            vision = cs._resolve_vision_model(vision_uid or cred.user_id, db)
        except Exception as e:
            _log("[campus-poll] user=%s 识图模型读取失败：%s" % (cred.user_id, str(e)[:100]))
            vision = None
        if vision:
            return True, ""
    # 没开 AI 识码 / 没配模型时，若上一次登录的 Cookie 还在（轮询不主动 drop client），
    # 可以继续复用；过期后本域会退化成 need_captcha，保留旧缓存。
    try:
        m = cs._get_managers()
        if "error" not in m:
            client = getattr(m["dekt"], "clients", {}).get(cred.user_id)
            if client and (client.session is not None or client.jwxt_session is not None):
                return True, ""
    except Exception:
        pass
    if not cred.auto_captcha:
        return False, "未开启 AI 识码且没有可复用登录态"
    return False, "未配置识图模型且没有可复用登录态"


def _recently_active(user_id):
    """最近有 App 实时请求就跳过：别把用户正用着的隧道踢掉。"""
    try:
        m = cs._get_managers()
        if "error" in m:
            return False
        tunnel = m.get("tunnel")
        if tunnel is not None:
            return time.time() - tunnel.last_used(user_id) < ACTIVE_GRACE
        sess = m["sessions"].get(user_id)
        return bool(sess and time.time() - getattr(sess, "last_used_at", 0) < ACTIVE_GRACE)
    except Exception:
        return False


def _release(user_id):
    """查完立刻拆 VPN 容器：学校侧同一出口 IP 只允许一条隧道。

    共享隧道模式不拆：所有用户共用一条常驻隧道，拆了就等于把所有人的出口断掉。
    故意不 drop DektClient：Cookie / 登录态留着，下一轮没开 AI 识码的账号
    也可能直接复用，不用再让用户手填验证码。
    """
    if SHARED:
        return
    try:
        m = cs._get_managers()
        if "error" in m:
            return
        m["sessions"].disconnect(user_id)
        # 容器换了，旧 keep-alive 连接不能再用；只关连接池，Cookie 仍留在 Session 里
        client = getattr(m["dekt"], "clients", {}).get(user_id)
        if client:
            for s in (client.session, client.jwxt_session):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
    except Exception as e:
        _log("[campus-poll] 释放会话失败 user=%s: %s" % (user_id, str(e)[:120]))


def _run_round(now: datetime = None):
    """跑一轮：所有可无人值守账号串行查一次。"""
    if not _ROUND_LOCK.acquire(blocking=False):
        _log("[campus-poll] 上一轮尚未结束，跳过本轮")
        return
    started = time.time()
    done = 0
    skipped = 0
    db = None
    try:
        db = SessionLocal()
        db.expire_on_commit = False   # 轮询中多个接口会各自 commit，别让 cred 对象过期后重查
        vision_uid = _poll_vision_id(db)
        co._POLL_CTX.vision_user_id = vision_uid
        if SHARED:
            m = cs._get_managers()
            if "error" in m:
                _log("[campus-poll] 共享隧道不可用：%s" % str(m["error"])[:160])
                return
            tunnel = m.get("tunnel")
            if tunnel is None:
                _log("[campus-poll] SHARED 模式未初始化 tunnel，本轮跳过")
                return
            if tunnel.ensure(db, wait_seconds=tunnel.cfg.tunnel_connect_timeout) is None:
                _log("[campus-poll] 共享隧道未就绪，本轮跳过：%s" % (tunnel.last_error or "unknown"))
                return
        creds = (db.query(CampusCred)
                 .join(User, CampusCred.user_id == User.id)
                 .filter(User.is_active.is_(True))
                 .order_by(CampusCred.user_id)
                 .all())
        _log("[campus-poll] 开始本轮：%d 个账号" % len(creds))
        for cred in creds:
            uid = cred.user_id
            ok, reason = _eligible(cred, db, vision_uid)
            if not ok:
                skipped += 1
                _log("[campus-poll] user=%s 跳过：%s" % (uid, reason))
                continue
            if _recently_active(uid):
                skipped += 1
                _log("[campus-poll] user=%s 跳过：10 分钟内有 App 请求" % uid)
                continue
            t0 = time.time()
            try:
                items, errors = _poll_user(uid, db)
                if items:
                    snap.put_items(db, uid, items)
                    done += 1
                    _log("[campus-poll] user=%s ok=%s fail=%s %.1fs"
                         % (uid, ",".join(sorted(items)), ",".join(sorted(errors)) or "-",
                            time.time() - t0))
                else:
                    skipped += 1
                    _log("[campus-poll] user=%s 本轮无数据，保留旧缓存：%s"
                         % (uid, ",".join("%s=%s" % (k, v) for k, v in errors.items())[:300]))
            except Exception as e:
                skipped += 1
                _log("[campus-poll] user=%s 异常：%s" % (uid, str(e)[:200]))
            finally:
                _release(uid)
    finally:
        co._POLL_CTX.vision_user_id = None
        if db is not None:
            db.close()
        _ROUND_LOCK.release()
        _log("[campus-poll] 本轮结束：成功 %d，跳过 %d，用时 %.1fs"
             % (done, skipped, time.time() - started))


def _next_slot(now: datetime):
    """下一个执行时刻：每小时第 POLL_MINUTE 分钟，且只在 08:00-20:00。"""
    candidate = now.replace(minute=POLL_MINUTE, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(hours=1)
    while candidate.hour not in POLL_HOURS:
        candidate += timedelta(hours=1)
    return candidate


def _loop():
    time.sleep(STARTUP_DELAY)
    while True:
        now = datetime.now(CN_TZ)
        if now.hour in POLL_HOURS:
            _run_round(now)
        nxt = _next_slot(datetime.now(CN_TZ))
        wait = max(5.0, (nxt - datetime.now(CN_TZ)).total_seconds())
        _log("[campus-poll] 下次执行 %s（%.1f 分钟后）"
             % (nxt.strftime("%Y-%m-%d %H:%M"), wait / 60))
        time.sleep(wait)


@router.get("/api/campus-open/snapshot", tags=["校园开放接口"])
def open_snapshot(current_user: User = Depends(get_current_user_obj),
                  db: OrmSession = Depends(get_db)):
    """App 读取本账号最新一次轮询缓存；没有缓存时 items 为空，客户端回退实时接口。"""
    return snap.payload(db, current_user.id)


if ENABLED and "pytest" not in sys.modules and not os.getenv("PYTEST_CURRENT_TEST"):
    threading.Thread(target=_loop, daemon=True, name="campus-poller").start()
    _log("[campus-poll] 已启用：每账号每小时轮询一次（08:00-20:00，第 %d 分钟）" % POLL_MINUTE)
