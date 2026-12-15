# features/campus_tunnel.py — 共享 VPN 隧道 supervisor（启动/心跳/换号重连）
#
# 这是「恢复 VPN 心跳」的实现：不再让 campus_heartbeat.py 去守 end 的会话，
# 而是统一由这里 ensure 共享隧道。共享隧道自己会随机选账号、被踢换号、失败退避。
#
# 服务器 .env：CAMPUS_SHARED_TUNNEL=1 时启用；CAMPUS_HEARTBEAT 设为 0。
# 本地开发默认关闭（CAMPUS_SHARED_TUNNEL 不设），不会碰真实隧道。

import os
import sys
import threading
import time

from deps import _log

STARTUP_DELAY = 90  # 等 Docker / 数据库就绪，也覆盖部署重启后的首次拉起


def _loop():
    import features.campus_service as cs
    from campus.tunnel import AUTO_WINDOW_TEXT, in_auto_window

    time.sleep(STARTUP_DELAY)
    last_state = None
    while True:
        delay = 60
        try:
            if not in_auto_window():
                # 非自动时段（北京时间 23:00–06:00）不自动发起/重连；
                # 管理员可以在后台手动连接，已连上的隧道保持可用。
                if last_state != "outside":
                    _log("[campus-tunnel] 非自动连接时段（%s），仅支持管理员手动连接" % AUTO_WINDOW_TEXT)
                    last_state = "outside"
                time.sleep(delay)
                continue
            m = cs._get_managers()
            if "error" in m:
                _log("[campus-tunnel] 跳过：校园服务未就绪 %s" % str(m["error"])[:160])
            else:
                tunnel = m.get("tunnel")
                if tunnel is None:
                    _log("[campus-tunnel] CAMPUS_SHARED_TUNNEL 未启用，supervisor 退出")
                    return
                delay = max(15, int(getattr(tunnel.cfg, "tunnel_check_seconds", 60)))
                sess = tunnel.ensure(wait_seconds=tunnel.cfg.tunnel_connect_timeout)
                state = "connected" if sess is not None else "down"
                if state != last_state:
                    _log("[campus-tunnel] %s（%s）" % (
                        "隧道可用" if state == "connected" else "隧道不可用",
                        tunnel.last_error or "ok"))
                    last_state = state
        except Exception as e:
            _log("[campus-tunnel] 检查异常：%s" % str(e)[:200])
        time.sleep(delay)


if (os.getenv("CAMPUS_SHARED_TUNNEL") == "1"
        and "pytest" not in sys.modules
        and not os.getenv("PYTEST_CURRENT_TEST")):
    threading.Thread(target=_loop, daemon=True, name="campus-tunnel").start()
    _log("[campus-tunnel] 已启用：单条常驻隧道，重连时随机复用一位用户的 VPN 账号")
