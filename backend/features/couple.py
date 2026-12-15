# couple.py — 情侣课表配对：邀请码配对 + 双方课表互看（只读）
#
# 流程：一方 POST /api/couple/invite 出 6 位码（10 分钟有效），
# 另一方 POST /api/couple/join 输入码完成配对；双方用 PUT /api/couple/timetable
# 上传自己的课表，GET /api/couple 读到对方的课表。DELETE /api/couple 解除配对。
#
# 时间一律 UTC：MySQL 取回的 datetime 没有 tzinfo，比较/序列化前用 _aware() 补 UTC。

import json
import math
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import get_db
from deps import get_current_user_obj
from models import User, CoupleInvite, CouplePair, CoupleTimetable

router = APIRouter()

INVITE_TTL_SECONDS = 600          # 配对码有效期 10 分钟
INVITE_CODE_LEN = 6
# 去掉易混字符 0/O/1/I，剩 32 个字符
INVITE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
INVITE_CODE_RE = re.compile(r"^[23456789A-HJ-NP-Z]{6}$")
INVITE_RETRY = 5                  # 配对码冲突重试次数
MAX_DATA_BYTES = 512 * 1024       # 课表 JSON 大小上限，与 /api/timetable 一致


# ============================================================
# 工具
# ============================================================

def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """MySQL 取回的 datetime 无 tzinfo，按 UTC 解释；有 tzinfo 的统一换算到 UTC"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = _aware(dt)
    return dt.isoformat() if dt is not None else None


def _gen_code() -> str:
    return "".join(secrets.choice(INVITE_ALPHABET) for _ in range(INVITE_CODE_LEN))


def _get_pair(db: Session, user_id: int) -> Optional[CouplePair]:
    """取该用户所在配对（小 ID 在前，所以两边都要查）"""
    return (
        db.query(CouplePair)
        .filter(or_(CouplePair.user_low_id == user_id, CouplePair.user_high_id == user_id))
        .first()
    )


def _partner_id(pair: CouplePair, user_id: int) -> int:
    return pair.user_high_id if pair.user_low_id == user_id else pair.user_low_id


def _is_expired(invite: CoupleInvite, now: datetime) -> bool:
    exp = _aware(invite.expires_at)
    return exp is None or exp <= now


def _deep_link(code: str) -> str:
    return f"antisit://couple?code={code}"


def _invite_payload(invite: CoupleInvite, now: datetime) -> dict:
    """邀请码对外表示：剩余秒数向上取整（刚创建时正好 600），过期不返回"""
    exp = _aware(invite.expires_at)
    remain = 0
    if exp is not None:
        remain = max(0, min(INVITE_TTL_SECONDS, math.ceil((exp - now).total_seconds())))
    return {"code": invite.code, "expires_at": _iso(exp), "expires_in": remain}


def _invite_response(invite: CoupleInvite, now: datetime) -> dict:
    """POST /api/couple/invite 的返回：邀请码 + App 深链（二维码/一键跳转用）"""
    return {**_invite_payload(invite, now), "deep_link": _deep_link(invite.code)}


def _build_state(db: Session, user: User) -> dict:
    """GET /api/couple 的完整结构；join 成功后也返回同一结构"""
    now = datetime.now(timezone.utc)
    pair = _get_pair(db, user.id)
    if pair is not None:
        partner = db.query(User).filter(User.id == _partner_id(pair, user.id)).first()
        nickname = ((partner.nickname or "").strip() if partner else "") or "对方"
        partner_timetable = None
        if partner is not None:
            row = db.query(CoupleTimetable).filter(CoupleTimetable.user_id == partner.id).first()
            if row is not None:
                partner_timetable = {
                    "updated_at": _iso(row.updated_at),
                    "data": row.data if row.data is not None else {},
                }
        return {
            "paired": True,
            "partner": {"nickname": nickname},
            "paired_at": _iso(pair.created_at),
            "invite": None,
            "partner_timetable": partner_timetable,
        }

    # 未配对：附带自己未过期的邀请码（过期的不展示）
    invite = db.query(CoupleInvite).filter(CoupleInvite.user_id == user.id).first()
    if invite is not None and _is_expired(invite, now):
        invite = None
    return {
        "paired": False,
        "partner": None,
        "paired_at": None,
        "invite": _invite_payload(invite, now) if invite is not None else None,
        "partner_timetable": None,
    }


# ============================================================
# 接口
# ============================================================

class JoinPayload(BaseModel):
    code: str = Field("", description="6 位配对码")


class CoupleTimetablePayload(BaseModel):
    data: dict = Field(..., description="课表数据对象（与 /api/timetable 同结构）")


@router.post("/api/couple/invite", tags=["情侣课表"])
def create_invite(current_user: User = Depends(get_current_user_obj), db: Session = Depends(get_db)):
    """生成配对码；已有未过期的码原样返回（幂等，避免重复点击让二维码失效）"""
    if _get_pair(db, current_user.id) is not None:
        raise HTTPException(status_code=400, detail="已经和对方配对，先解除配对")

    now = datetime.now(timezone.utc)
    existing = db.query(CoupleInvite).filter(CoupleInvite.user_id == current_user.id).first()
    if existing is not None and not _is_expired(existing, now):
        return _invite_response(existing, now)

    # user_id 唯一：重建前先清掉旧行（含已过期的）
    if existing is not None:
        db.delete(existing)
        db.commit()

    invite = None
    for _ in range(INVITE_RETRY):
        code = _gen_code()
        if db.query(CoupleInvite).filter(CoupleInvite.code == code).first() is not None:
            continue  # 撞码，换一个
        row = CoupleInvite(
            user_id=current_user.id,
            code=code,
            expires_at=now + timedelta(seconds=INVITE_TTL_SECONDS),
        )
        db.add(row)
        try:
            db.commit()
            invite = row
            break
        except IntegrityError:
            db.rollback()  # 并发撞码 / user_id 唯一约束冲突：先看是否已有可用邀请码
            concurrent = db.query(CoupleInvite).filter(CoupleInvite.user_id == current_user.id).first()
            if concurrent is not None:
                if not _is_expired(concurrent, now):
                    return _invite_response(concurrent, datetime.now(timezone.utc))
                db.delete(concurrent)
                db.commit()
            continue
    if invite is None:
        raise HTTPException(status_code=500, detail="配对码生成失败，请稍后重试")

    return _invite_response(invite, datetime.now(timezone.utc))


@router.post("/api/couple/join", tags=["情侣课表"])
def join_couple(payload: JoinPayload, current_user: User = Depends(get_current_user_obj),
                db: Session = Depends(get_db)):
    """输入对方的配对码完成配对，返回与 GET /api/couple 相同的结构"""
    code = re.sub(r"[\s\-]", "", payload.code or "").upper()
    if not INVITE_CODE_RE.match(code):
        raise HTTPException(status_code=400, detail="配对码格式不对")

    now = datetime.now(timezone.utc)
    invite = db.query(CoupleInvite).filter(CoupleInvite.code == code).first()
    if invite is None:
        raise HTTPException(status_code=400, detail="配对码无效或已过期")
    if invite.user_id == current_user.id:
        raise HTTPException(status_code=400, detail="不能和自己配对")
    if _is_expired(invite, now):
        raise HTTPException(status_code=400, detail="配对码无效或已过期")
    if _get_pair(db, current_user.id) is not None:
        raise HTTPException(status_code=400, detail="你已经和对方配对，先解除配对")
    if _get_pair(db, invite.user_id) is not None:
        raise HTTPException(status_code=400, detail="对方已经和别人配对")

    other_id = invite.user_id
    low_id, high_id = (current_user.id, other_id) if current_user.id < other_id else (other_id, current_user.id)
    try:
        db.add(CouplePair(user_low_id=low_id, user_high_id=high_id))
        db.flush()  # 唯一约束冲突（并发重复配对）在这里暴露，而不是拖到 commit
        # 双方未用的邀请码一并作废，避免配对后旧码还能被第三人使用
        db.query(CoupleInvite).filter(
            CoupleInvite.user_id.in_([current_user.id, other_id])
        ).delete(synchronize_session=False)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=400, detail="你已经和对方配对，先解除配对")

    return _build_state(db, current_user)


@router.get("/api/couple", tags=["情侣课表"])
def get_couple(current_user: User = Depends(get_current_user_obj), db: Session = Depends(get_db)):
    """配对状态 + 对方昵称/课表（不返回 username、学号等隐私字段）"""
    return _build_state(db, current_user)


@router.put("/api/couple/timetable", tags=["情侣课表"])
def put_couple_timetable(payload: CoupleTimetablePayload,
                         current_user: User = Depends(get_current_user_obj),
                         db: Session = Depends(get_db)):
    """上传/覆盖自己的共享课表（配对后对方可见）"""
    raw = json.dumps(payload.data, ensure_ascii=False)
    if len(raw.encode("utf-8")) > MAX_DATA_BYTES:
        raise HTTPException(status_code=413, detail="课表数据过大")

    row = db.query(CoupleTimetable).filter(CoupleTimetable.user_id == current_user.id).first()
    if row is None:
        row = CoupleTimetable(user_id=current_user.id, data=payload.data)
        db.add(row)
    else:
        row.data = payload.data
    db.commit()
    db.refresh(row)
    return {"ok": True, "updated_at": _iso(row.updated_at)}


@router.delete("/api/couple", tags=["情侣课表"])
def delete_couple(current_user: User = Depends(get_current_user_obj), db: Session = Depends(get_db)):
    """解除配对：删双方的配对关系、邀请码与共享课表"""
    user_ids = [current_user.id]
    pair = _get_pair(db, current_user.id)
    if pair is not None:
        user_ids.append(_partner_id(pair, current_user.id))
        db.delete(pair)
    db.query(CoupleInvite).filter(CoupleInvite.user_id.in_(user_ids)).delete(synchronize_session=False)
    db.query(CoupleTimetable).filter(CoupleTimetable.user_id.in_(user_ids)).delete(synchronize_session=False)
    db.commit()
    return {"ok": True}
