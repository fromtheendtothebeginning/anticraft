# campus/snapshot.py — 校园数据快照缓存（服务端轮询写入，App 读缓存）
#
# 一行一个用户：items[kind] = {"payload": <原接口响应>, "fetched_at": <ISO 时间>}。
# 保留每类数据最后一次成功结果：某类这轮失败不会把上一次的好数据覆盖掉。
# 校园码（ecard）是 55 秒过期的动态二维码，不进快照；需要实时数据时 App 仍走原接口。

from datetime import datetime, timedelta, timezone

from models import CampusSnapshot

CN_TZ = timezone(timedelta(hours=8))
# 每类数据的结构版本：成绩行新增展示字段后升到 v2；无版本/旧版本快照不再返回，
# 客户端自动回退实时接口，等下一轮轮询写入新版后再恢复命中。
SCHEMA_VERSIONS = {"grades": 2}


def now_iso() -> str:
    return datetime.now(CN_TZ).isoformat(timespec="seconds")


def _row(db, user_id):
    return db.query(CampusSnapshot).filter(CampusSnapshot.user_id == user_id).first()


def load_items(db, user_id) -> dict:
    row = _row(db, user_id)
    return dict(row.items or {}) if row else {}


def put_items(db, user_id, items: dict, fetched_at: str = None) -> dict:
    """写入本轮成功的数据（按 kind 覆盖），其余 kind 保留旧值。

    items: {kind: payload_dict}，payload 是原接口的完整响应（含 ok/data/...）。
    返回合并后的完整快照。
    """
    if not items:
        return load_items(db, user_id)
    stamp = fetched_at or now_iso()
    fresh = {}
    for kind, payload in items.items():
        if payload is None:
            continue
        entry = {"payload": payload, "fetched_at": stamp}
        schema = SCHEMA_VERSIONS.get(kind)
        if schema is not None:
            entry["schema"] = schema
        fresh[kind] = entry
    row = (db.query(CampusSnapshot)
           .filter(CampusSnapshot.user_id == user_id)
           .with_for_update()
           .first())
    if row is None:
        row = CampusSnapshot(user_id=user_id, items={})
        db.add(row)
        merged = {}
    else:
        merged = dict(row.items or {})
    merged.update(fresh)
    row.items = merged
    # fetched_at 交给数据库 onupdate 写，避免 MySQL DATETIME 与时区 aware 对象混用
    db.commit()
    return merged


def invalidate(db, user_id, kinds=None) -> None:
    """清掉指定类型的缓存；kinds=None 表示整份快照作废（换账号 / 换凭据时）。"""
    row = _row(db, user_id)
    if row is None:
        return
    if kinds is None:
        db.delete(row)
    else:
        keep = {k: v for k, v in (row.items or {}).items() if k not in set(kinds)}
        row.items = keep
    db.commit()


def invalidate_safe(db, user_id, kinds=None) -> None:
    """写操作成功后清缓存：缓存是旁路，DB 抖动不能把已成功的报名/充值变成 500。"""
    try:
        invalidate(db, user_id, kinds)
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def payload(db, user_id) -> dict:
    """给 App 的只读快照：items 原样返回，fetched_at 取所有条目里最新的一个。"""
    row = _row(db, user_id)
    items = dict(row.items or {}) if row else {}
    # 结构版本不符（含旧版无 schema）的条目对客户端不可见。
    items = {
        kind: item for kind, item in items.items()
        if kind not in SCHEMA_VERSIONS
        or (isinstance(item, dict)
            and item.get("schema") == SCHEMA_VERSIONS[kind])
    }
    stamps = [v.get("fetched_at") for v in items.values() if isinstance(v, dict)]
    stamps = [s for s in stamps if s]
    return {"ok": True, "fetched_at": max(stamps) if stamps else None, "items": items}
