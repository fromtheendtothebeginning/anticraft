# features/campus_admin.py — 管理后台「校园网」面板接口：查看共享隧道状态 + 手动连接
#
# 共享隧道固定 SOCKS5 端口 10000；06:00–23:00 由 features/campus_tunnel.py 自动保活，
# 非自动时段只能由管理员在这里手动点击连接（manual=True 跳过时段门控并重试全部账号）。

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session as OrmSession

from database import get_db
from deps import require_admin
from models import User

router = APIRouter()

_BEIJING_TZ = timezone(timedelta(hours=8))


def _beijing_now_text():
    return datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _payload(m):
    cfg = m.get("cfg")
    tunnel = m.get("tunnel")
    now_text = _beijing_now_text()
    base = {
        "ok": True,
        "available": True,
        "server_time": now_text,
        "socks_port": getattr(cfg, "tunnel_socks_port", 10000),
        "http_port": getattr(cfg, "tunnel_http_port", 10001),
        "proxy_bind": getattr(cfg, "proxy_bind", "0.0.0.0"),
        "display_host": getattr(cfg, "display_host", ""),
    }
    if tunnel is None:
        base.update({
            "enabled": False,
            "error": "共享隧道未启用（服务器 .env 需设置 CAMPUS_SHARED_TUNNEL=1）",
        })
        return base
    base.update(tunnel.status())
    return base


@router.get("/api/admin/campus-tunnel/status", tags=["管理后台"])
def admin_campus_tunnel_status(_admin: User = Depends(require_admin)):
    import features.campus_service as cs
    m = cs._get_managers()
    if "error" in m:
        return {
            "ok": False,
            "available": False,
            "enabled": False,
            "error": m["error"],
            "server_time": _beijing_now_text(),
        }
    return _payload(m)


@router.post("/api/admin/campus-tunnel/connect", tags=["管理后台"])
def admin_campus_tunnel_connect(_admin: User = Depends(require_admin),
                                db: OrmSession = Depends(get_db)):
    import features.campus_service as cs
    m = cs._get_managers()
    if "error" in m:
        raise HTTPException(status_code=503, detail="校园服务未就绪：" + str(m["error"])[:200])
    tunnel = m.get("tunnel")
    if tunnel is None:
        raise HTTPException(status_code=400, detail="共享隧道未启用（服务器 .env 需设置 CAMPUS_SHARED_TUNNEL=1）")
    tunnel.ensure(db, wait_seconds=0, manual=True)
    return _payload(m)
