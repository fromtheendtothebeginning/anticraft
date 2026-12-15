# campus/tunnel.py — 共享 VPN 隧道：一条常驻 EasyConnect，重连时随机复用一位用户的账号。
#
# 背景：学校侧同一出口 IP 只允许一条 VPN 隧道，按用户建容器会互踢。这里改成：
#   * 服务器只维护一个 Session（key=TUNNEL_KEY），作为所有服务器模式用户的网络出口；
#   * 每次建立/重连从 campus_creds 里随机选一位「有学号+密码」的活跃用户，
#     用他的 VPN 账号建隧道；轮询一轮内不换；
#   * 每个用户仍用自己的学号/密码登录学工/教务，SessionView 把「用户的校园凭据」
#     与「共享隧道的连接信息」拼在一起，避免所有人登录成隧道账号；
#   * 被同账号的其他设备踢掉时，把该账号冷却一段时间，换下一位。
#
# 开关：CAMPUS_SHARED_TUNNEL=1。关闭时本模块不被调用，行为与旧版一致。

import random
import threading
import time
from datetime import datetime, timedelta, timezone

import aisettings
from database import SessionLocal
from models import CampusCred, User


TUNNEL_KEY = 900000  # 保留段：避开真实 user_id；旧共享池也用过 900000+

# 自动保持隧道的时段（北京时间，含 06:00、不含 23:00）。
AUTO_START_HOUR = 6
AUTO_END_HOUR = 23
AUTO_WINDOW_TEXT = "%02d:00–%02d:00" % (AUTO_START_HOUR, AUTO_END_HOUR)
_BEIJING_TZ = timezone(timedelta(hours=8))  # 中国无夏令时，避免依赖 tzdata


def in_auto_window(now=None):
    """当前是否处于自动保活时段（北京时间 06:00–23:00）。"""
    dt = datetime.fromtimestamp(now, tz=_BEIJING_TZ) if now is not None else datetime.now(_BEIJING_TZ)
    return AUTO_START_HOUR <= dt.hour < AUTO_END_HOUR


def outside_window_error():
    return "当前不在自动连接时段（%s），请联系管理员在管理后台「校园网」手动连接校园网" % AUTO_WINDOW_TEXT


def _mask_sid(sid):
    sid = sid or ""
    if len(sid) <= 4:
        return "*" * len(sid)
    return sid[:2] + "*" * (len(sid) - 4) + sid[-2:]


class TunnelAccount:
    def __init__(self, user_id, student_id, password):
        self.user_id = user_id
        self.student_id = student_id
        self.password = password


class AccountSelector:
    """从 campus_creds 里挑一个可以建隧道的账号。

    - CAMPUS_TUNNEL_ACCOUNT_IDS 为空：所有活跃、已填学号+密码的用户都可被选中
      （按当前产品口径：填写凭据即默认允许；如需限制请在服务器 .env 配白名单）。
    - 白名单非空：只从这些 user_id 里选。
    """

    def __init__(self, cfg, log=None):
        self.cfg = cfg
        self.log = log or (lambda msg: None)
        self.allow_ids = self._parse_ids(getattr(cfg, "tunnel_account_ids", ""))
        if not self.allow_ids:
            self.log("[campus-tunnel] 未配置 CAMPUS_TUNNEL_ACCOUNT_IDS，账号池 = 所有已配置凭据的活跃用户")

    @staticmethod
    def _parse_ids(raw):
        ids = set()
        for part in (raw or "").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                ids.add(int(part))
            except ValueError:
                pass
        return ids

    def pick(self, db, exclude=None):
        exclude = set(exclude or ())
        q = (db.query(CampusCred)
             .join(User, CampusCred.user_id == User.id)
             .filter(User.is_active.is_(True),
                     CampusCred.student_id != "",
                     CampusCred.vpn_password_enc.isnot(None),
                     CampusCred.vpn_password_enc != ""))
        if self.allow_ids:
            q = q.filter(CampusCred.user_id.in_(self.allow_ids))
        candidates = [c for c in q.all() if c.user_id not in exclude]
        if not candidates:
            return None
        random.shuffle(candidates)
        for c in candidates:
            try:
                pwd = aisettings.decrypt_secret(c.vpn_password_enc)
            except Exception as e:
                self.log("[campus-tunnel] user=%s 密码解密失败：%s" % (c.user_id, str(e)[:120]))
                continue
            if pwd:
                return TunnelAccount(c.user_id, c.student_id, pwd)
        return None


class SessionView:
    """把「当前用户的校园凭据」和「共享隧道的连接信息」放在一起。

    campus_open/campus_service/timetable 里大量代码用 sess.student_id / sess.password
    登录学工/教务；共享隧道下不能再用隧道账号的凭据，所以这些属性必须来自当前用户。
    status/端口/容器名等传输属性则全部委托给共享 Session。
    """

    def __init__(self, owner, user_id, student_id, password):
        self.owner = owner
        self.user_id = user_id
        self.student_id = student_id or ""
        self.password = password or ""

    def _sess(self):
        return self.owner.current_session()

    @property
    def status(self):
        sess = self._sess()
        return sess.status if sess is not None else "none"

    @property
    def error(self):
        sess = self._sess()
        return sess.error if sess is not None else self.owner.last_error

    @property
    def socks_port(self):
        sess = self._sess()
        return sess.socks_port if sess is not None else self.owner.cfg.tunnel_socks_port

    @property
    def http_port(self):
        sess = self._sess()
        return sess.http_port if sess is not None else self.owner.cfg.tunnel_http_port

    @property
    def proxy_host(self):
        return self.owner.cfg.proxy_host

    @property
    def container_name(self):
        sess = self._sess()
        return sess.container_name if sess is not None else "ec-c%d" % TUNNEL_KEY

    @property
    def created_at(self):
        sess = self._sess()
        return sess.created_at if sess is not None else time.time()

    @property
    def student_id_masked(self):
        return _mask_sid(self.student_id)

    @property
    def last_used_at(self):
        return self.owner.last_used(self.user_id)

    @last_used_at.setter
    def last_used_at(self, ts):
        self.owner.touch(self.user_id, ts)


class SharedTunnel:
    """单条常驻隧道 + 随机账号选择 + 换号重连。

    ensure() 是唯一入口：健康就直接用；没有/失败了就选一个账号 create，
    然后按 wait_seconds 等它连上。真正的 supervisor 在 features/campus_tunnel.py。
    """

    def __init__(self, cfg, docker, sessions, selector, log=None):
        self.cfg = cfg
        self.docker = docker
        self.sessions = sessions
        self.selector = selector
        self.log = log or (lambda msg: None)
        self.enabled = bool(getattr(cfg, "shared_tunnel", False))
        self._last_used = {}
        self._cooldown = {}      # user_id -> 冷却到期时间（被同账号设备踢掉）
        self._bad = {}           # user_id -> 失败缓存到期时间（密码/建容器失败）
        self._account = None
        self._last_error = None
        self._reconnects = 0
        self._state_lock = threading.Lock()
        self._reconnect_lock = threading.Lock()
        self._gate = threading.BoundedSemaphore(max(1, getattr(cfg, "tunnel_concurrency", 2)))
        self.on_reconnect = None
        self._needs_socket_reset = False
        self._probe_miss = 0

    # ------------------------------------------------------------------ 状态
    def current_session(self):
        return self.sessions.get(TUNNEL_KEY)

    def healthy(self):
        sess = self.current_session()
        if sess is None or sess.status != "connected":
            return False
        try:
            routes = self.docker.tun_routes(sess)
        except Exception:
            routes = -1
        if routes > 0:
            self._probe_miss = 0
            return True
        if routes == 0:
            self._probe_miss = 0
            return False
        # -1 = Docker 探测抖动；连续 4 次才判失效，避免一次 exec 失败就换号。
        self._probe_miss += 1
        return self._probe_miss < 4

    @property
    def last_error(self):
        return self._last_error

    @property
    def account(self):
        return self._account

    def status(self):
        sess = self.current_session()
        auto_win = in_auto_window()
        connected = bool(sess and sess.status == "connected" and self.healthy())
        inflight = bool(sess and sess.status in ("creating", "connecting"))
        return {
            "enabled": self.enabled,
            "connected": connected,
            "status": sess.status if sess is not None else "none",
            "error": (sess.error if sess is not None else self._last_error),
            "account_user_id": self._account.user_id if self._account else None,
            "account_student_masked": _mask_sid(self._account.student_id) if self._account else None,
            "reconnects": self._reconnects,
            "socks_port": self.cfg.tunnel_socks_port,
            "http_port": self.cfg.tunnel_http_port,
            "auto_window": auto_win,
            "auto_window_start": "%02d:00" % AUTO_START_HOUR,
            "auto_window_end": "%02d:00" % AUTO_END_HOUR,
            "manual_required": (not connected and not inflight and not auto_win),
        }

    # ------------------------------------------------------------------ 账号活跃度
    def touch(self, user_id, ts=None):
        self._last_used[user_id] = ts or time.time()

    def last_used(self, user_id):
        return self._last_used.get(user_id, 0.0)

    # ------------------------------------------------------------------ 视图
    def view(self, user_id, student_id, password):
        return SessionView(self, user_id, student_id, password)

    def view_for_user(self, user_id, db):
        c = db.query(CampusCred).filter(CampusCred.user_id == user_id).first()
        if not c or not c.student_id or not c.vpn_password_enc:
            return None
        try:
            pwd = aisettings.decrypt_secret(c.vpn_password_enc)
        except Exception:
            return None
        if not pwd:
            return None
        return self.view(user_id, c.student_id, pwd)

    # ------------------------------------------------------------------ 连接
    def _cleanup_expired(self, now):
        for d in (self._cooldown, self._bad):
            for uid in [k for k, until in d.items() if until <= now]:
                d.pop(uid, None)

    def _mark_current_bad(self):
        acc = self._account
        if acc is not None:
            self._bad[acc.user_id] = time.time() + self.cfg.tunnel_bad_seconds
            self.log("[campus-tunnel] user=%s 建隧道失败，缓存 %ss" % (acc.user_id, self.cfg.tunnel_bad_seconds))
        self._account = None

    def _mark_current_kicked(self, reason=None):
        acc = self._account
        if acc is not None:
            self._cooldown[acc.user_id] = time.time() + self.cfg.tunnel_kick_cooldown
            self.log("[campus-tunnel] user=%s 隧道失效，冷却 %ss（%s）" % (
                acc.user_id, self.cfg.tunnel_kick_cooldown, (reason or "")[:120]))
        self._account = None

    def _start_reconnect_locked(self, db):
        now = time.time()
        self._cleanup_expired(now)
        old = self.current_session()
        if old is not None:
            # 旧会话还在但已经不可用：它对应的账号先冷却，避免立刻又选到它。
            if self._account is not None:
                self._cooldown[self._account.user_id] = now + self.cfg.tunnel_kick_cooldown
            self.sessions.disconnect(TUNNEL_KEY)
            self._account = None
        exclude = set(self._cooldown) | set(self._bad)
        for _ in range(3):
            acc = self.selector.pick(db, exclude=exclude)
            if acc is None:
                break
            try:
                self.sessions.create(TUNNEL_KEY, acc.student_id, acc.password,
                                     ports=(self.cfg.tunnel_socks_port, self.cfg.tunnel_http_port))
            except Exception as e:
                self._bad[acc.user_id] = now + self.cfg.tunnel_bad_seconds
                exclude.add(acc.user_id)
                self._last_error = "创建隧道失败：%s" % str(e)[:160]
                self.log("[campus-tunnel] user=%s 创建失败：%s" % (acc.user_id, str(e)[:160]))
                continue
            self._account = acc
            self._last_error = None
            self._needs_socket_reset = True
            self._probe_miss = 0
            self.log("[campus-tunnel] 使用 user=%s 学号=%s 建立共享隧道" % (
                acc.user_id, _mask_sid(acc.student_id)))
            return
        self._last_error = self._last_error or "没有可用账号（白名单为空 / 凭据失效 / 全部冷却）"

    def _wait(self, seconds):
        deadline = time.time() + max(0.0, float(seconds or 0))
        while True:
            sess = self.current_session()
            if sess is not None:
                if sess.status == "connected":
                    if self.healthy():
                        self._reset_sockets_once()
                        return sess
                    if sess is self.current_session():
                        self._mark_current_kicked("tun0 路由为 0")
                    return None
                if sess.status == "failed":
                    # 等锁/等待期间可能已经有新会话顶上；只处理自己看到的那个。
                    if sess is self.current_session():
                        self._mark_current_bad()
                    return None
            if time.time() >= deadline:
                return None
            time.sleep(1)

    def _reset_sockets_once(self):
        if not self._needs_socket_reset:
            return
        self._needs_socket_reset = False
        try:
            if self.on_reconnect is not None:
                self.on_reconnect()
        except Exception as e:
            self.log("[campus-tunnel] 清理旧连接失败：%s" % str(e)[:120])

    def ensure(self, db=None, wait_seconds=0, manual=False):
        """确保隧道可用。返回 Session 或 None；None 表示还在建/失败/非自动时段。

        自动调用方（supervisor / 查询 / 状态轮询）走 manual=False：非自动时段
        （北京时间 23:00–06:00）不发起新连接也不重连，已经健康的隧道照常复用。
        管理员手动连接走 manual=True：任何时段都可发起，并清掉失败/冷却缓存重试。
        """
        if not self.enabled:
            return None
        if self.healthy():
            self._reset_sockets_once()
            return self.current_session()

        if not manual and not in_auto_window():
            sess = self.current_session()
            if sess is not None and sess.status in ("creating", "connecting"):
                return self._wait(wait_seconds)
            self._last_error = outside_window_error()
            return None
        if manual:
            self._bad.clear()
            self._cooldown.clear()

        own_db = False
        if db is None:
            db = SessionLocal()
            own_db = True
        try:
            if not self._reconnect_lock.acquire(blocking=False):
                return self._wait(wait_seconds)
            try:
                # 双检：等锁期间可能已经被别的线程连好了
                if self.healthy():
                    return self.current_session()
                sess = self.current_session()
                if not (sess is not None and sess.status in ("creating", "connecting")):
                    self._start_reconnect_locked(db)
            finally:
                self._reconnect_lock.release()
            return self._wait(wait_seconds)
        finally:
            if own_db:
                db.close()

    def mark_broken(self, reason):
        """调用方发现隧道看着在、实际连不上：冷却当前账号并断开，下一次 ensure 换号。"""
        # 正在换号时不要抢：否则可能把刚建好的新隧道又拆掉。
        if not self._reconnect_lock.acquire(blocking=False):
            return False
        try:
            sess = self.current_session()
            if sess is None or sess.status != "connected":
                return False
            self._last_error = reason
            self._mark_current_kicked(reason)
            try:
                self.sessions.disconnect(TUNNEL_KEY)
            except Exception:
                pass
            return True
        finally:
            self._reconnect_lock.release()

    # ------------------------------------------------------------------ 并发闸门
    def acquire_gate(self, timeout):
        return self._gate.acquire(timeout=max(0.0, float(timeout or 0)))

    def release_gate(self):
        try:
            self._gate.release()
        except ValueError:
            pass
