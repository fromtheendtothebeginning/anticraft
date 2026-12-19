# tests/test_campus_poll.py — 校园数据轮询：调度时间、快照合并、单账号采集（全部 mock，不碰 Docker / 学校）
import copy
import unittest
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from unittest.mock import patch

from database import Base
from models import CampusCred, CampusSnapshot, User
from campus import snapshot as snap
from features import campus_poll as poll

CN = timezone(timedelta(hours=8))


class _Db:
    def __init__(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def session(self):
        return self.Session()


class PollScheduleTest(unittest.TestCase):
    def test_infer_semester(self):
        self.assertEqual(poll.infer_semester(datetime(2026, 9, 1, tzinfo=CN)), ("2026", "3"))
        self.assertEqual(poll.infer_semester(datetime(2027, 3, 1, tzinfo=CN)), ("2026", "12"))
        self.assertEqual(poll.infer_semester(datetime(2027, 2, 1, tzinfo=CN)), ("2026", "3"))
        self.assertEqual(poll.infer_semester(datetime(2027, 1, 1, tzinfo=CN)), ("2026", "3"))

    def test_next_slot_only_in_window(self):
        # 晚上 -> 第二天 08:05
        self.assertEqual(poll._next_slot(datetime(2026, 12, 3, 21, 40, tzinfo=CN)),
                         datetime(2026, 12, 4, 8, 5, tzinfo=CN))
        # 早上 -> 当天 08:05
        self.assertEqual(poll._next_slot(datetime(2026, 12, 4, 7, 40, tzinfo=CN)),
                         datetime(2026, 12, 4, 8, 5, tzinfo=CN))
        # 刚过 08:05 -> 09:05
        self.assertEqual(poll._next_slot(datetime(2026, 12, 4, 8, 6, tzinfo=CN)),
                         datetime(2026, 12, 4, 9, 5, tzinfo=CN))
        # 20 点这一轮之后 -> 次日 08:05
        self.assertEqual(poll._next_slot(datetime(2026, 12, 4, 20, 6, tzinfo=CN)),
                         datetime(2026, 12, 5, 8, 5, tzinfo=CN))


class SnapshotStoreTest(unittest.TestCase):
    def test_put_merge_and_invalidate(self):
        db = _Db().session()
        self.assertEqual(snap.payload(db, 1)["items"], {})
        snap.put_items(db, 1, {
            "score": {"ok": True, "data": {"a": 1}},
            "grades": {"ok": True, "data": {"b": 2}},
        })
        got = snap.payload(db, 1)
        self.assertEqual(set(got["items"]), {"score", "grades"})
        self.assertIsNotNone(got["fetched_at"])
        self.assertEqual(got["items"]["grades"]["schema"], 2)

        # 只更新 score，grades 保留旧值
        snap.put_items(db, 1, {"score": {"ok": True, "data": {"a": 2}}})
        got = snap.payload(db, 1)
        self.assertEqual(got["items"]["score"]["payload"]["data"]["a"], 2)
        self.assertEqual(got["items"]["grades"]["payload"]["data"]["b"], 2)

        snap.invalidate(db, 1, ("score",))
        self.assertEqual(set(snap.payload(db, 1)["items"]), {"grades"})
        snap.invalidate(db, 1)
        self.assertEqual(snap.payload(db, 1)["items"], {})

    def test_unversioned_grades_snapshot_is_hidden_until_refreshed(self):
        db = _Db().session()
        snap.put_items(db, 1, {
            "score": {"ok": True, "data": {"a": 1}},
            "grades": {"ok": True, "data": {"grades": [{"kcmc": "旧"}]}},
        })
        row = db.query(CampusSnapshot).filter(CampusSnapshot.user_id == 1).first()
        items = copy.deepcopy(row.items or {})
        items["grades"].pop("schema", None)
        row.items = items
        db.commit()
        got = snap.payload(db, 1)["items"]
        self.assertNotIn("grades", got)
        self.assertIn("score", got, "其他 kind 不受成绩快照升版影响")

        snap.put_items(db, 1, {
            "grades": {"ok": True, "data": {"grades": [{"kcmc": "新"}]}},
        })
        got = snap.payload(db, 1)["items"]
        self.assertEqual(got["grades"]["schema"], 2)
        self.assertEqual(
            got["grades"]["payload"]["data"]["grades"][0]["kcmc"], "新")


class PayloadNormalizeTest(unittest.TestCase):
    def test_dict_with_ok_passes(self):
        self.assertEqual(poll._as_payload({"ok": True, "data": {}}),
                         {"ok": True, "data": {}})

    def test_202_raises_retry(self):
        resp = JSONResponse(status_code=202, content={"vpn_connecting": True, "retry_after": 5})
        with self.assertRaises(poll._Retry):
            poll._as_payload(resp)

    def test_need_captcha_raises_skip(self):
        resp = JSONResponse(status_code=200, content={"need_captcha": True, "mode": "xg"})
        with self.assertRaises(poll._Skip):
            poll._as_payload(resp)


class PollRoundTest(unittest.TestCase):
    def test_round_serial_skips_ineligible_saves_and_releases(self):
        holder = _Db()
        Session = holder.Session
        db = Session()
        db.add_all([
            User(id=1, username="u1", hashed_password="x"),
            User(id=2, username="u2", hashed_password="x"),
            CampusCred(user_id=1, student_id="s1", vpn_password_enc="x", auto_captcha=True),
            CampusCred(user_id=2, student_id="s2", vpn_password_enc="x", auto_captcha=False),
        ])
        db.commit()
        db.close()

        released = []

        def fake_eligible(cred, _db, _vision_uid=None):
            return (cred.user_id == 1, "" if cred.user_id == 1 else "未开启 AI 识码")

        with patch.object(poll, "SessionLocal", Session), \
                patch.object(poll, "_eligible", fake_eligible), \
                patch.object(poll, "_recently_active", lambda uid: False), \
                patch.object(poll, "_poll_user",
                             lambda uid, _db: ({"score": {"ok": True, "data": {}}}, {})), \
                patch.object(poll, "_release", released.append):
            poll._run_round()

        self.assertEqual(released, [1], "只查可轮询账号，并逐个释放会话")
        check = Session()
        try:
            got = snap.payload(check, 1)
            self.assertEqual(set(got["items"]), {"score"})
            self.assertEqual(snap.payload(check, 2)["items"], {})
        finally:
            check.close()


class PollUserTest(unittest.TestCase):
    def setUp(self):
        self.db = _Db().session()
        self.db.add(User(id=7, username="u7", hashed_password="x"))
        self.db.commit()

    def _fake_endpoints(self, xg_captcha=False):
        calls = {"xg": 0, "jwxt": 0, "timetable": 0}

        def xg(payload):
            def f(*a, **k):
                calls["xg"] += 1
                if xg_captcha:
                    return JSONResponse(status_code=200, content={
                        "need_captcha": True, "mode": "xg", "captcha_base64": ""})
                return payload
            return f

        def jwxt(payload):
            def f(*a, **k):
                calls["jwxt"] += 1
                return payload
            return f

        def week(req, current_user=None, db=None):
            calls["timetable"] += 1
            if req.zs >= 3:
                raise HTTPException(status_code=400, detail="该周没有课表数据（可能已超出学期范围）")
            return {"ok": True, "zs": req.zs, "courses": [], "dates": []}

        patches = [
            patch.object(poll.co, "open_electricity_query",
                         lambda **k: {"ok": True, "data": {}}),
            patch.object(poll.co, "open_score", xg({"ok": True, "data": {}})),
            patch.object(poll.co, "open_score_credits", xg({"ok": True, "records": []})),
            patch.object(poll.co, "open_activities", xg({"ok": True, "data": []})),
            patch.object(poll.co, "open_signed_activities", xg({"ok": True, "activities": []})),
            patch.object(poll.co, "open_grades", jwxt({"ok": True, "data": {}})),
            patch.object(poll.co, "open_academic", jwxt({"ok": True, "data": {}})),
            patch.object(poll.co, "open_timetable_week", week),
            patch.object(poll.co, "open_timetable_exams", jwxt({"ok": True, "exams": []})),
        ]
        return patches, calls

    def test_collect_all_kinds(self):
        patches, calls = self._fake_endpoints()
        for p in patches:
            p.start()
        try:
            items, errors = poll._poll_user(7, self.db)
        finally:
            for p in patches:
                p.stop()

        self.assertEqual(set(items), {
            "electricity", "score", "credits", "activities", "signed",
            "grades", "academic", "timetable", "exams",
        })
        self.assertEqual(errors, {})
        self.assertEqual(set(items["timetable"]["weeks"]), {"1", "2"})
        self.assertIn("xnm", items["exams"])
        self.assertIn("xqm", items["exams"])
        self.assertEqual(calls["timetable"], 3)  # 第 3 周 400 后停止

    def test_xg_captcha_blocks_rest_of_xg_but_keeps_jwxt(self):
        patches, calls = self._fake_endpoints(xg_captcha=True)
        for p in patches:
            p.start()
        try:
            items, errors = poll._poll_user(7, self.db)
        finally:
            for p in patches:
                p.stop()

        # 学工只试一次（score），其余 xg 不再浪费验证码；教务照常
        self.assertEqual(calls["xg"], 1)
        self.assertIn("grades", items)
        self.assertIn("timetable", items)
        self.assertEqual(errors.get("credits"), "本域已跳过")
        self.assertIn("验证码", errors.get("score", ""))


class SharedReleaseTest(unittest.TestCase):
    def test_release_is_noop_in_shared_mode(self):
        with patch.object(poll, "SHARED", True),                 patch.object(poll.cs, "_get_managers") as managers:
            poll._release(1)
        managers.assert_not_called()


if __name__ == "__main__":
    unittest.main()
