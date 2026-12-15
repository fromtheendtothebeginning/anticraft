# tests/test_shared_tunnel.py — 共享隧道：账号选择、SessionView 凭据隔离、换号冷却（全部 mock）
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base
from models import CampusCred, User
from campus.tunnel import AccountSelector, SharedTunnel, TUNNEL_KEY, in_auto_window


class _Db:
    def __init__(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def session(self):
        return self.Session()


class _Cfg:
    shared_tunnel = True
    tunnel_socks_port = 19080
    tunnel_http_port = 19081
    tunnel_concurrency = 2
    tunnel_account_ids = ""
    tunnel_connect_timeout = 1
    tunnel_bad_seconds = 60
    tunnel_kick_cooldown = 600
    proxy_host = "127.0.0.1"


class _FakeSession:
    def __init__(self, sid, pwd, socks, http):
        self.student_id = sid
        self.password = pwd
        self.socks_port = socks
        self.http_port = http
        self.container_name = "ec-c%d" % TUNNEL_KEY
        self.status = "connected"
        self.error = None
        self.created_at = time.time()


class _FakeSessions:
    def __init__(self):
        self.sessions = {}
        self.created = []

    def get(self, key):
        return self.sessions.get(key)

    def create(self, key, sid, pwd, ports=None):
        self.created.append((key, sid, pwd))
        self.sessions[key] = _FakeSession(sid, pwd, *(ports or (19080, 19081)))
        return key

    def disconnect(self, key):
        self.sessions.pop(key, None)


class _FakeDocker:
    def __init__(self):
        self.routes = 1

    def tun_routes(self, sess):
        return self.routes


class _Selector:
    def __init__(self, accounts):
        self.accounts = list(accounts)
        self.calls = []

    def pick(self, db, exclude=None):
        self.calls.append(set(exclude or ()))
        for acc in self.accounts:
            if acc.user_id not in (exclude or ()):
                return acc
        return None


class AccountSelectorTest(unittest.TestCase):
    def setUp(self):
        self.db = _Db().session()
        self.db.add_all([
            User(id=1, username="u1", hashed_password="x", is_active=True),
            User(id=2, username="u2", hashed_password="x", is_active=True),
            User(id=3, username="u3", hashed_password="x", is_active=False),
            CampusCred(user_id=1, student_id="s1", vpn_password_enc="e1"),
            CampusCred(user_id=2, student_id="s2", vpn_password_enc="e2"),
            CampusCred(user_id=3, student_id="s3", vpn_password_enc="e3"),
        ])
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def test_pick_all_active_with_credentials(self):
        cfg = _Cfg()
        with patch("campus.tunnel.aisettings.decrypt_secret", return_value="pwd"):
            sel = AccountSelector(cfg)
            got = {sel.pick(self.db).user_id for _ in range(30)}
        self.assertEqual(got, {1, 2}, "停用用户不应进入池子")

    def test_allowlist_and_exclude(self):
        cfg = _Cfg()
        cfg.tunnel_account_ids = "2"
        sel = AccountSelector(cfg)
        with patch("campus.tunnel.aisettings.decrypt_secret", return_value="pwd"):
            self.assertEqual(sel.pick(self.db).user_id, 2)
            self.assertIsNone(sel.pick(self.db, exclude={2}))

    def test_decrypt_failure_skips(self):
        cfg = _Cfg()
        sel = AccountSelector(cfg)

        def fail(blob):
            raise ValueError("bad")

        with patch("campus.tunnel.aisettings.decrypt_secret", side_effect=fail):
            self.assertIsNone(sel.pick(self.db))


class SharedTunnelTest(unittest.TestCase):
    def _account(self, uid):
        from campus.tunnel import TunnelAccount
        return TunnelAccount(uid, "sid%d" % uid, "pwd%d" % uid)

    def test_ensure_creates_and_view_keeps_user_credentials(self):
        cfg = _Cfg()
        sessions = _FakeSessions()
        docker = _FakeDocker()
        selector = _Selector([self._account(1)])
        tunnel = SharedTunnel(cfg, docker, sessions, selector)
        db = _Db().session()
        try:
            with patch("campus.tunnel.in_auto_window", return_value=True):
                sess = tunnel.ensure(db, wait_seconds=0)
            self.assertIsNotNone(sess)
            self.assertEqual(sessions.created[0][0], TUNNEL_KEY)
            view = tunnel.view(2, "student-2", "pwd-2")
            self.assertEqual(view.student_id, "student-2")
            self.assertEqual(view.password, "pwd-2")
            self.assertEqual(view.socks_port, 19080)
            self.assertEqual(view.status, "connected")
            view.last_used_at = time.time()
            self.assertGreater(tunnel.last_used(2), 0)
        finally:
            db.close()

    def test_mark_broken_cools_down_and_reconnects_with_another_account(self):
        cfg = _Cfg()
        sessions = _FakeSessions()
        docker = _FakeDocker()
        selector = _Selector([self._account(1), self._account(2)])
        tunnel = SharedTunnel(cfg, docker, sessions, selector)
        db = _Db().session()
        try:
            with patch("campus.tunnel.in_auto_window", return_value=True):
                tunnel.ensure(db, wait_seconds=0)
            self.assertEqual(selector.calls[-1], set())
            self.assertTrue(tunnel.mark_broken("被踢"))
            self.assertIsNone(sessions.get(TUNNEL_KEY))
            with patch("campus.tunnel.in_auto_window", return_value=True):
                tunnel.ensure(db, wait_seconds=0)
            self.assertEqual(selector.calls[-1], {1}, "刚被踢的账号应进入冷却，换下一位")
            self.assertEqual(tunnel.account.user_id, 2)
        finally:
            db.close()

    def test_auto_window_boundaries_are_beijing_time(self):
        tz = timezone(timedelta(hours=8))
        def ts(h, m=0):
            return datetime(2026, 12, 15, h, m, tzinfo=tz).timestamp()
        self.assertFalse(in_auto_window(ts(5, 59)))
        self.assertTrue(in_auto_window(ts(6, 0)))
        self.assertTrue(in_auto_window(ts(22, 59)))
        self.assertFalse(in_auto_window(ts(23, 0)))

    def test_outside_window_blocks_auto_but_manual_connects(self):
        cfg = _Cfg()
        sessions = _FakeSessions()
        tunnel = SharedTunnel(cfg, _FakeDocker(), sessions, _Selector([self._account(1)]))
        db = _Db().session()
        try:
            with patch("campus.tunnel.in_auto_window", return_value=False):
                self.assertIsNone(tunnel.ensure(db, wait_seconds=0))
            self.assertEqual(sessions.created, [], "非自动时段不应自动建隧道")
            self.assertIn("23:00", tunnel.last_error)
            with patch("campus.tunnel.in_auto_window", return_value=False):
                sess = tunnel.ensure(db, wait_seconds=0, manual=True)
            self.assertIsNotNone(sess)
            self.assertEqual(len(sessions.created), 1)
            # 手动连上后在非自动时段仍然可用
            with patch("campus.tunnel.in_auto_window", return_value=False):
                self.assertIs(tunnel.ensure(db, wait_seconds=0), sess)
        finally:
            db.close()

    def test_manual_clears_bad_and_cooldown(self):
        cfg = _Cfg()
        sessions = _FakeSessions()
        tunnel = SharedTunnel(cfg, _FakeDocker(), sessions, _Selector([self._account(1)]))
        tunnel._bad[1] = time.time() + 3600
        tunnel._cooldown[1] = time.time() + 3600
        db = _Db().session()
        try:
            with patch("campus.tunnel.in_auto_window", return_value=False):
                sess = tunnel.ensure(db, wait_seconds=0, manual=True)
            self.assertIsNotNone(sess, "管理员手动连接应清掉失败/冷却缓存重试")
            self.assertEqual(tunnel.account.user_id, 1)
        finally:
            db.close()

    def test_status_exposes_window_and_fixed_port_fields(self):
        cfg = _Cfg()
        tunnel = SharedTunnel(cfg, _FakeDocker(), _FakeSessions(), _Selector([]))
        with patch("campus.tunnel.in_auto_window", return_value=False):
            st = tunnel.status()
        self.assertFalse(st["connected"])
        self.assertEqual(st["status"], "none")
        self.assertEqual(st["socks_port"], 19080)
        self.assertFalse(st["auto_window"])
        self.assertEqual(st["auto_window_start"], "06:00")
        self.assertEqual(st["auto_window_end"], "23:00")
        self.assertTrue(st["manual_required"])
        with patch("campus.tunnel.in_auto_window", return_value=False):
            view = tunnel.view(7, "student-7", "pwd-7")
            self.assertEqual(view.status, "none")


class _ViewOwner:
    cfg = _Cfg()
    cfg.display_host = "example.com"
    cfg.proxy_bind = "0.0.0.0"
    last_error = None

    def current_session(self):
        return _FakeSession("tunnel-sid", "tunnel-pwd", 19080, 19081)

    def last_used(self, user_id):
        return 0

    def touch(self, user_id, ts=None):
        pass


class _FakeTunnel:
    cfg = _Cfg()
    cfg.display_host = "example.com"
    cfg.proxy_bind = "0.0.0.0"
    last_error = None

    def ensure(self, db=None, wait_seconds=0):
        return _ViewOwner().current_session()

    def view(self, user_id, student_id, password):
        from campus.tunnel import SessionView
        return SessionView(_ViewOwner(), user_id, student_id, password)


class _FakeDekt:
    def __init__(self):
        self.dropped = []

    def drop(self, user_id):
        self.dropped.append(user_id)


class _FakeSessionStore:
    def __init__(self):
        self.disconnected = []

    def disconnect(self, user_id):
        self.disconnected.append(user_id)


class _FakeDocker:
    def tun_routes(self, sess):
        return 1


class FeatureWiringTest(unittest.TestCase):
    def test_open_ensure_connected_uses_current_user_credentials(self):
        from features import campus_open
        m = {"tunnel": _FakeTunnel()}
        sess = campus_open._ensure_connected(m, 7, "student-7", "pwd-7", db=None)
        self.assertEqual(sess.student_id, "student-7")
        self.assertEqual(sess.password, "pwd-7")
        self.assertEqual(sess.socks_port, 19080)

    def test_session_payload_marks_shared_and_masks_current_user(self):
        from features import campus_service
        view = _FakeTunnel().view(7, "20230001", "pwd")
        m = {"cfg": _Cfg(), "docker": _FakeDocker(), "tunnel": _FakeTunnel()}
        with patch.object(campus_service, "_get_managers", return_value=m):
            payload = campus_service._session_payload(view, m["docker"])
        self.assertTrue(payload["shared"])
        self.assertTrue(payload["connected"])
        self.assertEqual(payload["student_id_masked"], "20****01")

    def test_disconnect_does_not_tear_down_shared_tunnel(self):
        from features import campus_open, campus_service
        from types import SimpleNamespace
        dekt = _FakeDekt()
        sessions = _FakeSessionStore()
        m = {"tunnel": _FakeTunnel(), "dekt": dekt, "sessions": sessions}
        user = SimpleNamespace(id=7)
        with patch.object(campus_service, "_get_managers", return_value=m):
            campus_open.open_disconnect(user)
            campus_service.campus_disconnect(user)
        self.assertEqual(dekt.dropped, [7, 7])
        self.assertEqual(sessions.disconnected, [])


if __name__ == "__main__":
    unittest.main()
