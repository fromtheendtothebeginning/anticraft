# campus/dekt.py — 校园数据 HTTP 客户端（第二课堂分 / 成绩 / 校园卡动态码）
# 移植自 SCHOOLALY（server/app/dekt.py），裁剪：移除电费(openservice/SM4)相关全部逻辑。
# 域名走 campus.config.Config（默认 SIT），便于迁移他校。

import base64
import random
import re
import threading
import time
from datetime import datetime

import requests

from campus import academic as acad

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 32 位十六进制 GUID：部分课程的 kcb_id 是内部 ID（如毛概），不能当课程代码展示
_GUID_RE = re.compile(r"^[0-9A-Fa-f]{32}$")

# 考试时间 kssj，如 2026-06-23(10:15-11:45)
_KSSJ_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\((\d{1,2}:\d{2})-(\d{1,2}:\d{2})\)")

# 正方学期码 → 先后顺序（第一学期 3 / 第二学期 12 / 短学期 16）
_XQM_ORDER = {"3": 1, "1": 1, "12": 2, "2": 2, "16": 3}


def _term_order(xqm):
    """学期码排序键：认得的码按约定顺序，认不得的数字码按数值（0 排最前）。"""
    v = _XQM_ORDER.get(str(xqm).strip())
    if v is not None:
        return v
    try:
        return int(str(xqm).strip())
    except (TypeError, ValueError):
        return 0


def readable_course_code(*candidates):
    """课程代码取人类可读的课程号：跳过 GUID 形态的 kcb_id，全部无效时返回空串"""
    for v in candidates:
        v = (v or "").strip()
        if v and not _GUID_RE.fullmatch(v):
            return v
    return ""


class DektError(Exception):
    pass


def is_captcha_error(message):
    """只有验证码本身被拒才值得换一张重试；账号/密码错误不能反复提交。"""
    text = str(message or "")
    return "验证码" in text and not any(w in text for w in ("密码", "账号", "用户名"))


class DektNetworkError(DektError):
    """连不上校园主机（连接被拒 / 代理错误 / TLS 失败）：与「登录态失效」区分开——
    前者要重建隧道，后者只要重新登录。上层据此选自愈动作（见 features/campus_open.py）。"""


def _net(what, fn):
    """跑一次校园主机的请求，把 requests 的异常统一成人话。

    原来这些异常会原样冒到接口层，被 `except Exception -> 400` 兜住，客户端拿到的是
    一长串 urllib3 文本、也分不清要不要重试。分开两档：
    * 连接层失败 → [DektNetworkError]：隧道看着在（tun0 有路由）但流量不通，
      上层会让会话管理器按同一套退避重建隧道；
    * 超时 → 普通 [DektError]：可能只是校内系统慢，不该据此重建隧道。
    """
    try:
        return fn()
    except requests.exceptions.Timeout as e:
        raise DektError("%s响应超时，请重试" % what) from e
    except requests.exceptions.ConnectionError as e:
        raise DektNetworkError("%s连接失败（校园网隧道可能已失效，正在自动重建）：%s"
                               % (what, type(e).__name__)) from e
    except requests.exceptions.RequestException as e:
        raise DektError("%s请求失败（%s），请重试" % (what, type(e).__name__)) from e


def _page_snippet(html):
    """给教务页面去噪并截一段可见文本，便于定位「页面改版 / 登录页」这类失败。"""
    text = re.sub(r"<!--.*?-->", " ", html or "", flags=re.S)
    text = re.sub(r"<script\b.*?</script>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<style\b.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "（学校返回了空页面）"
    at = -1
    for kw in ("错误", "不正确", "无效", "验证码", "失败"):
        at = text.find(kw)
        if at >= 0:
            break
    start = max(0, at - 60) if at >= 0 else 0
    end = min(len(text), start + 160)
    return ("…" if start > 0 else "") + text[start:end].strip() + ("…" if end < len(text) else "")


class PendingLogin:
    def __init__(self, http, login_url, fields, salt):
        self.http = http
        self.login_url = login_url
        self.fields = fields
        self.salt = salt
        self.captcha = None
        self.created_at = time.time()


class PendingJwxtLogin:
    def __init__(self, http, csrftoken, mm, captcha):
        self.http = http
        self.csrftoken = csrftoken
        self.mm = mm
        self.captcha = captcha
        self.created_at = time.time()


class DektClient:
    def __init__(self, user_id, socks_port, cfg, proxy_host="127.0.0.1"):
        self.user_id = user_id
        self.socks_port = socks_port
        self.proxy_host = proxy_host
        self.cfg = cfg
        self.aes_key = cfg.dekt_aes_key
        # 域名
        self.xg_base = cfg.xg_base
        self.xg_api = cfg.xg_base + "/zftal-xgxt-web"
        self.check_url = self.xg_api + "/teacher/xtgl/index/check.zf"
        self.current_user = self.xg_api + "/teacher/xtgl/login/getCurrentUser.zf"
        self.auth_base = cfg.auth_base
        self.score_url = self.xg_api + "/xsrdtjcx/getAllXslbTjcx.zf"
        self.jxw_base = cfg.jxw_base
        self.grades_url = self.jxw_base + "/jwglxt/cjcx/cjcx_cxXsgrcj.html"
        self.ecard_qr_url = cfg.ecard_base + "/epay/h5/v5qrcode"
        self.ecard_cas_service = cfg.ecard_base + "/epay/j_spring_cas_security_check"
        # 登录态（内存）
        self.session = None
        self.student_id = None
        self._password = ""
        self._hdms_cache = {}   # 活动说明缓存（详情接口写入，列表接口回填）
        self.pending = None
        self.jwxt_session = None
        self.jwxt_pending = None
        self.pending_kind = None
        # 登录流程会组合调用 prepare_jwxt_login → prepare_login → adopt_jwxt_via_cas，
        # 用可重入锁避免同一线程在嵌套调用里自锁。
        self.lock = threading.RLock()

    def _http(self):
        s = requests.Session()
        s.verify = False
        s.headers["User-Agent"] = UA
        s.proxies = {
            "http": "socks5h://%s:%d" % (self.proxy_host, self.socks_port),
            "https": "socks5h://%s:%d" % (self.proxy_host, self.socks_port),
        }
        return s

    @staticmethod
    def _hidden_fields(html):
        fields = {}
        for name in ["execution", "_eventId", "lt", "rmShown", "dllt", "geolocation"]:
            m = re.search(r'name="%s"[^>]*value="([^"]*)"' % re.escape(name), html)
            if m:
                fields[name] = m.group(1)
        return fields

    @staticmethod
    def _find_salt(html):
        m = re.search(r'id="pwdDefaultEncryptSalt"[^>]*value="([^"]+)"', html)
        if m:
            return m.group(1)
        m = re.search(r'pwdDefaultEncryptSalt\s*=\s*["\']([^"\']+)["\']', html)
        return m.group(1) if m else ""

    @staticmethod
    def _cas_error_text(html):
        """取 CAS 登录失败页上的具体文案（验证码错与账号密码错的后续处理不同）。"""
        for ident in ("msg", "errorMsg", "cpatchaError", "captchaError",
                      "passwordError", "usernameError", "loginError"):
            m = re.search(
                r'<[^>]*id="%s"[^>]*>(.*?)</(?:span|div)>' % re.escape(ident),
                html or "", re.S | re.I)
            if m:
                tip = re.sub(r'<[^>]+>', '', m.group(1)).strip()
                if tip:
                    return tip
        return ""

    @staticmethod
    def _wisedu_aes(text, salt):
        """金智 wisedu CAS 密码加密: AES-CBC-Pkcs7, key=salt, iv=随机16字符,
        明文=随机64字符前缀+密码, 输出 base64。"""
        from Crypto.Cipher import AES
        from Crypto.Util.Padding import pad

        chars = "ABCDEFGHJKMNPQRSTWXYZabcdefhijkmnprstwxyz2345678"
        rds = lambda n: "".join(random.choice(chars) for _ in range(n))
        key = salt.strip().encode()[:16]
        iv = rds(16).encode()
        data = (rds(64) + text).encode()
        cipher = AES.new(key, AES.MODE_CBC, iv)
        return base64.b64encode(cipher.encrypt(pad(data, 16))).decode()

    @staticmethod
    def _decrypt_data(value, aes_key):
        if not aes_key:
            return value
        try:
            from Crypto.Cipher import AES

            key = iv = aes_key.encode()[:16]
            raw = base64.b64decode(value)
            text = AES.new(key, AES.MODE_CBC, iv).decrypt(raw)
            return text.rstrip(b"\x00").decode("utf-8")
        except Exception:
            return value

    def _parse_response(self, resp):
        try:
            obj = resp.json()
        except Exception:
            return resp.text
        if isinstance(obj, dict) and obj.get("isEncrypt"):
            key = obj.get("key") or "data"
            if isinstance(obj.get(key), str):
                obj[key] = self._decrypt_data(obj[key], self.aes_key)
        return obj

    # ==================== 统一认证 CAS（学工/校园卡共用） ====================

    def _reset_sessions_on_credential_change(self, student_id, password):
        """换了学号或密码：旧 CAS / 教务会话和待验证码状态全部作废。"""
        if self.student_id == student_id and self._password == password:
            return False
        self.session = None
        self.pending = None
        self.jwxt_session = None
        self.jwxt_pending = None
        self.pending_kind = None
        return True

    def prepare_login(self, student_id, password):
        """开始 CAS 登录，返回待完成状态（含验证码图片 bytes）或 None(已登录)。"""
        with self.lock:
            # App 随抢课等请求带来的学号/密码可能变化：换人就先丢掉旧 CAS/教务会话，
            # 不能在别人的登录态上继续 prepare/complete。
            self._reset_sessions_on_credential_change(student_id, password)
            self.student_id = student_id
            self._password = password
            if self.session is not None:
                return None
            s = self._http()
            try:
                r = s.get(self.check_url, timeout=30, allow_redirects=False)
            except requests.exceptions.RequestException:
                r = None
            if r is None:
                return self._prepare_direct(s)
            loc = r.headers.get("Location")
            if not loc:
                cu = _net("统一身份认证", lambda: s.get(self.current_user, timeout=30))
                if '"code":0' in cu.text:
                    self.session = s
                    return None
                return self._prepare_direct(s)
            r = _net("统一身份认证", lambda: s.get(loc, timeout=30))
            html = r.text
            fields = self._hidden_fields(html)
            salt = self._find_salt(html)
            fields.setdefault("dllt", "userNamePasswordLogin")
            fields.setdefault("_eventId", "submit")
            pending = PendingLogin(s, loc, fields, salt)
            try:
                cap = s.get(self.auth_base + "/captcha.html?ts=%d" % int(time.time() * 1000), timeout=20)
                pending.captcha = cap.content
            except Exception:
                pending.captcha = None
            self.pending = pending
            return pending

    def _prepare_direct(self, s):
        """直连 authserver 登录（service 指向 ecard SSO）"""
        url = self.auth_base + "/login?service=" + requests.utils.quote(self.ecard_cas_service, safe="")
        r = _net("统一身份认证", lambda: s.get(url, timeout=30))
        fields = self._hidden_fields(r.text)
        salt = self._find_salt(r.text)
        fields.setdefault("dllt", "userNamePasswordLogin")
        fields.setdefault("_eventId", "submit")
        pending = PendingLogin(s, url, fields, salt)
        try:
            cap = s.get(self.auth_base + "/captcha.html?ts=%d" % int(time.time() * 1000), timeout=20)
            pending.captcha = cap.content
        except Exception:
            pending.captcha = None
        self.pending = pending
        return pending

    def complete_login(self, student_id, captcha, pending=None):
        """用验证码完成 CAS 登录。

        pending 可由并发调用方显式传入：AI 识码是 prepare→识图→complete 三段，
        中途另一个并发查询的 prepare 会覆盖 self.pending，导致拿别人的验证码/
        会话去提交（表现为「无效的验证码」「验证码错误」）。手动填码不传，仍走
        self.pending。
        """
        with self.lock:
            pending = pending or self.pending
            if pending is None:
                raise DektError("登录会话已过期，请重新查询")
            if time.time() - pending.created_at > 300:
                if self.pending is pending:
                    self.pending = None
                raise DektError("验证码已过期，请重新查询")
            s = pending.http
            pwd = self._wisedu_aes(self._password, pending.salt)
            data = {"username": student_id, "password": pwd, "captchaResponse": captcha or ""}
            data.update(pending.fields)
            post_url = pending.login_url.split("?")[0]
            resp = _net("统一身份认证", lambda: s.post(
                post_url, data=data, timeout=30, allow_redirects=True,
                headers={"Referer": pending.login_url}))
            if self.pending is pending:
                self.pending = None
            cu = _net("统一身份认证", lambda: s.get(self.current_user, timeout=30))
            if '"code":0' not in cu.text:
                err = self._cas_error_text(resp.text)
                raise DektError(err or "统一认证登录失败（验证码错误或账号密码错误）")
            self.session = s
            self.student_id = student_id

    # ==================== 第二课堂分 ====================

    def fetch_score(self, student_id):
        """查询第二课堂得分（德智体美劳细分），返回结构化视图"""
        if not self.session:
            raise DektError("未登录")
        body = {"currentPage": "1", "pageSize": "15", "showCount": "10", "xh": student_id}
        # 不跟随跳转：会话失效时学工 302 到统一认证登录页，跟下去只会拿到那页 HTML
        resp = _net("学工系统", lambda: self.session.post(
            self.score_url, data=body, timeout=30, allow_redirects=False,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": self.xg_base + "/dektxf/xfqktj",
            }))
        if resp.status_code in (301, 302, 303, 307, 308):
            self.session = None
            raise DektError("登录态失效，请重新查询")
        j = self._parse_response(resp)
        if not isinstance(j, dict):
            # 落到登录页等 HTML：会话已失效，清掉让下次查询重新登录，否则一直拿死会话重试
            self.session = None
            raise DektError("登录态失效，请重新查询")
        if j.get("code") != 0:
            raise DektError(j.get("msg") or "查询失败")
        return self._build_score_view(j)

    @staticmethod
    def _build_score_view(j):
        items = (j.get("queryModel") or {}).get("items") or []
        header = j.get("tableHeader") or []
        if not items:
            return {"student": {}, "total": None, "credit": None, "groups": []}
        it = items[0]
        groups = {}
        for h in header:
            fc = h.get("fieldCode") or ""
            name = h.get("fieldName") or fc
            grp = h.get("fieldTh") or "其他"
            if fc in ("xh", "xm", "nj", "bmmc", "zymc", "bjmc", "zxs", "sjxf", "sjxs"):
                continue
            g = groups.setdefault(grp, {"subtotal": None, "rows": []})
            if fc.startswith("dlxs"):
                g["subtotal"] = it.get(fc)
            elif fc.startswith("rdxs"):
                g["rows"].append({"name": name, "value": it.get(fc)})
        return {
            "student": {
                "xh": it.get("xh"), "xm": it.get("xm"), "nj": it.get("nj"),
                "bmmc": it.get("bmmc"), "zymc": it.get("zymc"), "bjmc": it.get("bjmc"),
            },
            "total": it.get("zxs"),
            "credit": it.get("sjxf"),
            "groups": [{"name": k, "subtotal": v["subtotal"], "rows": v["rows"]}
                       for k, v in groups.items()],
        }

    # ==================== 第二课堂活动（学工「活动报名」引导页） ====================
    # 适配自 Second_Class_Notification/sit_client.py：列表 + 详情(hdms 活动说明)

    def _xg_headers(self):
        return {
            "Origin": self.xg_base,
            "Referer": self.xg_base + "/hdgl/hdydlist",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
        }

    def fetch_activities(self):
        """拉取活动引导页全部活动，按 大类/类别 展开为扁平列表（补充 _dlmc/_lbmc）"""
        if not self.session:
            raise DektError("未登录")
        url = self.xg_api + "/hdgl/getHdgcHdList.zf"
        resp = _net("学工系统", lambda: self.session.post(
            url, json={}, timeout=30, headers=self._xg_headers()))
        j = self._parse_response(resp)
        if not isinstance(j, dict) or j.get("code") != 0:
            self.session = None
            raise DektError("登录态失效，请重新查询")
        result = []
        for group in (j.get("data") or {}).get("resultList") or []:
            for lb in group.get("lblist") or []:
                for hd in lb.get("hdlist") or []:
                    hd = dict(hd)
                    hd["_dlmc"] = group.get("dlmc")
                    hd["_lbmc"] = lb.get("lbmc")
                    cached = self._hdms_cache.get(hd.get("id"))
                    if cached and not hd.get("hdms"):
                        hd["hdms"] = cached
                    result.append(hd)
        return result

    def fetch_activity_detail(self, hd_id):
        """获取单个活动详情（含 hdms 活动说明全文），说明写入缓存供列表复用"""
        if not self.session:
            raise DektError("未登录")
        resp = _net("学工系统", lambda: self.session.get(
            self.xg_api + "/hdgl/details.zf", params={"id": hd_id},
            timeout=30, headers=self._xg_headers()))
        j = self._parse_response(resp)
        if not isinstance(j, dict) or j.get("code") != 0:
            self.session = None
            raise DektError("登录态失效，请重新查询")
        data = j.get("data") or {}
        hdms = str(data.get("hdms") or "")
        if hdms:
            self._hdms_cache[hd_id] = hdms
        return data

    # ---- 我的报名 / 加分明细（学生侧，2026-11 抓包）----
    HDBMZT_TEXT = {"1": "流程设置中", "2": "报名已截止", "3": "报名未开始",
                   "4": "报名已满", "5": "已报名", "6": "无需报名"}

    def fetch_signed_activities(self, max_pages=10):
        """已报名的第二课堂活动：POST /bizFlow/result/group/list.zf groupCode=xshd
        （学工菜单「第二课堂 → 活动管理 → 报名结果查询」，返回**本人**的报名记录）。

        不要用 hdgl/list.zf（all=0）：那个接口匿名可访问，返回的是公共活动池，
        与登录身份无关——当「我的报名」用会看到一堆全校活动、也看不到本人新报的
        （App 直连模式 2026-11 实测：400 条里没有一条本人已报名，本人的 49 条报名
        全在 bizFlow xshd 里）。这条修正与 App 侧 xg.dart 的 signedActivities 同源，
        返回字段保持页面契约（id/name/dlmc/lbmc/start/end/place/status_text/signed）。"""
        if not self.session:
            raise DektError("未登录")
        out = []
        seen = set()
        total = 0
        for page in range(1, max_pages + 1):
            resp = _net("学工系统", lambda: self.session.post(
                self.xg_api + "/bizFlow/result/group/list.zf",
                data={"groupCode": "xshd", "currentPage": page, "showCount": 100},
                timeout=30, headers=self._xg_headers()))
            j = self._parse_response(resp)
            if not isinstance(j, dict) or j.get("code") != 0:
                # 只有「解析不出 JSON / code 非 0」才判会话失效：结构异常不是登录问题，
                # 清会话会让用户白重登一次（App 侧同样是这个口径）。
                self.session = None
                raise DektError("登录态失效，请重新查询")
            data = j.get("data")
            rows = (data or {}).get("rows") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise DektError("我的报名查询失败（返回结构异常）")
            try:
                reported = int(str((data or {}).get("totalCount") or "").strip())
                if reported > 0:
                    total = reported
            except (TypeError, ValueError):
                pass
            for it in rows:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("hdmc") or "").strip()
                activity_id = str(it.get("hdid") or "").strip()
                if not name or not activity_id:
                    continue
                # 翻页期间同一报名实例可能跨页重复：按流程实例 ID 去重。
                instance_id = str(it.get("INSTANCE_ID") or it.get("ID") or "").strip()
                if instance_id and instance_id in seen:
                    continue
                if instance_id:
                    seen.add(instance_id)
                # 审批流状态 → 页面报名状态语义：通过 = 已报名（绿色胶囊），其余透传原文。
                flow = str(it.get("flowstatusmc") or it.get("FLOWSTATUS") or "").strip()
                out.append({
                    "id": activity_id,
                    "name": name,
                    # bizFlow 行里没有 lbmc 中文类别名，大类是 dldm；lbmc 留空由前端降级。
                    "dlmc": str(it.get("dldm") or ""),
                    "lbmc": str(it.get("lbmc") or ""),
                    "start": it.get("hdkssj"),
                    "end": it.get("hdjssj"),
                    "place": str(it.get("hddd") or ""),
                    "status_text": "已报名" if flow == "通过" else flow,
                    "signed": True,
                })
            if not rows:
                break
            if total > 0:
                if len(out) >= total:
                    break
            elif len(rows) < 100:
                break
        return out

    def fetch_credit_records(self, max_pages=10):
        """第二课堂加分明细：POST /bizFlow/result/group/list.zf groupCode=xsrd。

        groupCode 必须是 xsrd（学工「第二课堂 → 学分明细查询」的学分认定结果），
        每条 = 一次学分认定记录（活动 / 大类 / 认定学分 / 审批状态 / 认定时间）；
        学分在 rdxs 字段。用 xshd（报名结果查询）拿不到认定学分：那边是报名记录，
        hdxf 多为空，页面会出现「有活动没分数」——App 直连模式已改成 xsrd
        （2026-11 实测修复），服务器侧同步。"""
        if not self.session:
            raise DektError("未登录")
        out = []
        seen = set()
        total = 0
        for page in range(1, max_pages + 1):
            resp = _net("学工系统", lambda: self.session.post(
                self.xg_api + "/bizFlow/result/group/list.zf",
                data={"groupCode": "xsrd", "currentPage": page, "showCount": 100},
                timeout=30, headers=self._xg_headers()))
            j = self._parse_response(resp)
            if not isinstance(j, dict) or j.get("code") != 0:
                self.session = None
                raise DektError("登录态失效，请重新查询")
            data = j.get("data")
            rows = (data or {}).get("rows") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise DektError("加分明细查询失败（返回结构异常）")
            try:
                reported = int(str((data or {}).get("totalCount") or "").strip())
                if reported > 0:
                    total = reported
            except (TypeError, ValueError):
                pass
            for it in rows:
                if not isinstance(it, dict):
                    continue
                name = str(it.get("hdmc") or "").strip()
                if not name:
                    continue
                # 翻页期间学校数据变动可能让同一工作流实例出现在两页里：按实例 ID 去重。
                instance_id = str(it.get("INSTANCE_ID") or it.get("ID") or "").strip()
                if instance_id and instance_id in seen:
                    continue
                if instance_id:
                    seen.add(instance_id)
                out.append({
                    "id": str(it.get("INSTANCE_ID") or it.get("ID") or it.get("hdid") or name),
                    "name": name,
                    "dldm": str(it.get("dldm") or ""),
                    "lbdm": str(it.get("lbdm") or ""),
                    # 认定学分：xsrd 组在 rdxs（认定学分）/ xss；旧字段链兜底，取到为止。
                    "credit": str(it.get("rdxs") or it.get("xss") or it.get("hdxf")
                                  or it.get("jcxsxf") or ""),
                    "status": str(it.get("flowstatusmc") or it.get("FLOWSTATUS") or ""),
                    "start": it.get("hdkssj"),
                    "end": it.get("hdjssj"),
                    "date": it.get("CREATE_TIME"),
                })
            # 学校可能把 showCount 截到更小：有 totalCount 时按总数续页，
            # 没有时才用「本页不满一页即结束」的旧规则。
            if not rows:
                break
            if total > 0:
                if len(out) >= total:
                    break
            elif len(rows) < 100:
                break
        return out

    # ---- 活动报名（学工工作流 hdsq，2026-10 上线）----
    # 抓包+前端 JS 逆向（2026-10-25）：报名走正方动态表单工作流——
    # GET /dynamic/form/find/hdsq/default.zf?dataId=xsxx|&hdsq|<hdid> 返回 39 个字段定义，
    # 预填值在 fields[].defaultValue（学籍/身份证/内部学期码/当前学分等全部由学校生成），
    # 提交端点由响应 saveUrl 下发（= /hdgl/flow/apply/hdsq.zf）；
    # 浏览器把预填+自述字段平铺 urlencoded POST，成功返回 {"code":0,"data":{"instanceId"}}。
    # 字段取值只能来自 defaultValue，绝不自行拼装；复合字段 hdkssj|hdjssj 是
    # "开始,结束" 逗号拼接，提交时拆成 hdkssj/hdjssj 两个。
    SIGNUP_URL_PATH = "/hdgl/flow/apply/hdsq.zf"
    SIGNUP_FORM_URL_PATH = "/dynamic/form/find/hdsq/default.zf"
    # 用户可在表单里自述的可选字段（抓包里全空），报名时由调用方补充
    SIGNUP_EXTRA_FIELDS = ("grjs", "grgzjl", "hjry", "bmyy", "zyjn")

    def _fetch_signup_form_once(self, hd_id):
        """GET 动态表单定义（单次读）。"""
        return _net("学工系统", lambda: self.session.get(
            self.xg_api + self.SIGNUP_FORM_URL_PATH,
            params={"dataId": "xsxx|&hdsq|%s" % hd_id},
            timeout=30, headers=self._xg_headers()))

    def fetch_signup_form(self, hd_id):
        """GET 动态表单定义，返回 (save_url, {field: 预填值})。
        附件字段 bmfj 不参与；decisionSignature 前端固定附加空值，保持同款提交体。

        GET 是幂等读，可以安全重试：学校前置 WAF 偶发 Connection closed while
        receiving data（App issue #17 截图里那条），一次失败不代表报名不了。
        App 直连模式已加同款重试（2026-11），服务器侧同步。"""
        if not self.session:
            raise DektError("未登录")
        resp = None
        for attempt in range(2):
            try:
                resp = self._fetch_signup_form_once(hd_id)
                break
            except Exception as e:
                if attempt == 1:
                    raise DektError(
                        "%s 多半是学校学工系统临时断开了连接（与服务器无关）："
                        "过一会儿再试，或先用浏览器登录学工系统完成报名" % e)
                time.sleep(0.6)
        j = self._parse_response(resp)
        if not isinstance(j, dict):
            # 落到登录页等 HTML：会话已失效，清掉让下次查询重新登录
            self.session = None
            raise DektError("登录态失效，请重新查询")
        if j.get("code") != 0:
            raise DektError(j.get("msg") or "报名表单获取失败")
        d = j.get("data") or {}
        form = {}
        for f in d.get("fields") or []:
            code = f.get("fieldCode")
            if not code or code == "bmfj":
                continue
            val = f.get("defaultValue")
            if code == "hdkssj|hdjssj":
                parts = str(val or "").split(",")
                if len(parts) == 2:
                    form["hdkssj"], form["hdjssj"] = parts[0].strip(), parts[1].strip()
                continue
            form[code] = "" if val is None else val
        # 必填项为空就不提交：学校侧会把整张表单直接丢掉（现象是连接被 RST 或回一句
        # 表单错误），提交出去还可能留下一条无效申请。先把缺的项列给用户，让他回
        # 学工系统补资料。（与 App 侧 signupActivity 的预校验同一条口径。）
        missing = []
        for f in d.get("fields") or []:
            code = f.get("fieldCode")
            if not code or code == "bmfj" or code == "hdkssj|hdjssj":
                continue
            required = (f.get("required") is True or f.get("isRequired") is True
                        or str(f.get("required")) == "1")
            if required and not str(form.get(code) or "").strip():
                missing.append(str(f.get("fieldName") or f.get("title") or code))
        if missing:
            names = "、".join(missing[:3]) + ("…" if len(missing) > 3 else "")
            raise DektError("报名表还有 %d 项没填：%s。请先到学工系统补齐个人资料后再报名"
                            % (len(missing), names))
        if len(form) < 10 or not form.get("hdid"):
            raise DektError("报名表单解析失败（活动可能不存在、不在报名期或已报名）"
                            "(%s)" % resp.status_code)
        form["hdid"] = hd_id
        form.setdefault("decisionSignature", "")
        return d.get("saveUrl") or self.SIGNUP_URL_PATH, form

    def signup_activity(self, hd_id, extras=None):
        """第二课堂活动报名：动态表单预填 + 可选自述字段回传提交，成功返回工作流实例 ID。
        写操作：只提交一次、绝不重试（重复提交可能生成多条申请记录）。"""
        save_url, form = self.fetch_signup_form(hd_id)
        for k in self.SIGNUP_EXTRA_FIELDS:
            v = str((extras or {}).get(k) or "").strip()
            if v:
                form[k] = v
        url = self.xg_api + save_url
        resp = _net("学工系统", lambda: self.session.post(
            url, data=form, timeout=30, allow_redirects=False,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.xg_base,
                "Referer": self.xg_base + "/hdgl/hdydlist",
                "X-Requested-With": "XMLHttpRequest",
            }))
        j = self._parse_response(resp)
        if not isinstance(j, dict) or j.get("code") != 0:
            msg = j.get("msg") if isinstance(j, dict) else ""
            raise DektError(msg or "报名提交失败(%s)" % resp.status_code)
        instance_id = (j.get("data") or {}).get("instanceId") or ""
        print(f"[hdsq] signup ok: hdid={hd_id} instance={instance_id}", flush=True)
        return {"instance_id": instance_id}

    def sign_in_or_sign_out(self, hd_id, act_id):
        """扫码签到 / 签退：POST /hdgl/flow/signInOrSignOut.zf {hdId, hdActId}。
        参数来自活动详情页的签到二维码（…/hdgl/hdxq/qd/:hdId/:hdActId/:时间戳）；
        学校同一个接口按场次（actCode signIn / signOut）判定方向，msg 为判定原文。
        写操作：只提交一次、绝不重试。"""
        if not self.session:
            raise DektError("未登录")
        resp = _net("学工系统", lambda: self.session.post(
            self.xg_api + "/hdgl/flow/signInOrSignOut.zf",
            data={"hdId": str(hd_id), "hdActId": str(act_id)},
            timeout=30, allow_redirects=False,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.xg_base,
                "Referer": self.xg_base + "/hdgl/hdydlist",
                "X-Requested-With": "XMLHttpRequest",
            }))
        j = self._parse_response(resp)
        if not isinstance(j, dict):
            # 落到登录页等 HTML：会话已失效，清掉让下次查询重新登录
            self.session = None
            raise DektError("登录态失效，请重新查询")
        if j.get("code") != 0:
            raise DektError(j.get("msg") or "签到未成功(%s)" % resp.status_code)
        print(f"[hdqd] sign ok: hdid={hd_id} act={act_id}", flush=True)
        return {"msg": str(j.get("msg") or "")}

    def training_sign_in(self, hd_id, px_id):
        """报名（培训）二维码的扫码签到：POST /hdgl/shsj/qd.zf {hdid, pxid, qdsj}。
        参数来自报名管理页的报名二维码（…/hdgl/pxqd/:hdId/:pxId），与签到 / 签退的
        signInOrSignOut 是不同接口。msg 为学校判定原文。写操作：只提交一次、绝不重试。"""
        if not self.session:
            raise DektError("未登录")
        qdsj = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        resp = _net("学工系统", lambda: self.session.post(
            self.xg_api + "/hdgl/shsj/qd.zf",
            data={"hdid": str(hd_id), "pxid": str(px_id), "qdsj": qdsj},
            timeout=30, allow_redirects=False,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.xg_base,
                "Referer": self.xg_base + "/hdgl/hdydlist",
                "X-Requested-With": "XMLHttpRequest",
            }))
        j = self._parse_response(resp)
        if not isinstance(j, dict):
            # 落到登录页等 HTML：会话已失效，清掉让下次查询重新登录
            self.session = None
            raise DektError("登录态失效，请重新查询")
        if j.get("code") != 0:
            raise DektError(j.get("msg") or "签到未成功(%s)" % resp.status_code)
        print(f"[hdqd] train sign ok: hdid={hd_id} px={px_id}", flush=True)
        return {"msg": str(j.get("msg") or "")}

    # ==================== 校园卡动态码 ====================

    def fetch_ecard_qr(self, codetype="O5"):
        """通过统一认证 SSO 获取校园卡动态码；服务端解析 #myText 并生成二维码 PNG。"""
        if not self.session:
            raise DektError("未登录")
        url = self.ecard_qr_url + "?codetype=%s" % codetype
        # 第一次：SSO 握手，建立 ecard 的 JSESSIONID
        _net("校园卡系统", lambda: self.session.get(url, timeout=30, allow_redirects=True))
        # 第二次：获取动态码页面
        r = _net("校园卡系统", lambda: self.session.get(url, timeout=30, allow_redirects=True))
        ct = r.headers.get("Content-Type", "")
        if "image" in ct:
            return {"image": base64.b64encode(r.content).decode(), "type": ct, "refresh": 55}
        if r.url.startswith(self.auth_base.rstrip("/")):
            # SSO 握手停在统一认证登录页 = CAS 会话已失效，清掉让下次查询重新登录
            self.session = None
            raise DektError("登录态失效，请重新查询")
        m = re.search(r'id="myText"[^>]*value="([^"]+)"', r.text)
        if not m:
            raise DektError("未解析到动态码(%s %s)" % (r.status_code, ct))
        code = m.group(1)
        try:
            import io
            import qrcode as _qr
            img = _qr.make(code)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return {"image": base64.b64encode(buf.getvalue()).decode(),
                    "type": "image/png", "code": code, "refresh": 55}
        except Exception:
            # 无二维码库时退回返回码值文本
            return {"code": code, "refresh": 55}

    # ==================== 教务系统（成绩，独立登录） ====================

    # 正方分页每页条数：按页取全，否则只有第一页 15 门（server 模式成绩单一直缺课）。
    GRADES_PAGE_SIZE = 100
    GRADES_MAX_PAGES = 30

    def _grades_body(self, xnm="", xqm="", page=1):
        return {
            "xnm": str(xnm) if xnm else "",
            "xqm": str(xqm) if xqm else "",
            "sfzgcj": "",
            "kcbj": "",
            "pkey": "",
            "_search": "false",
            "nd": str(int(time.time() * 1000)),
            "queryModel.showCount": str(self.GRADES_PAGE_SIZE),
            "queryModel.currentPage": str(page),
            "queryModel.sortName": " ",
            "queryModel.sortOrder": "asc",
            "time": "0",
        }

    def _grades_headers(self):
        return {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Referer": self.jxw_base + "/jwglxt/cjcx/cjcx_cxDgXscj.html?gnmkdm=N305005&layout=default",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self.jxw_base,
        }

    def _prepare_jwxt_native_login(self, student_id, password):
        """无统一认证配置时兼容正方原生账号密码登录（SIT 不走这条路）。"""
        with self.lock:
            # 用户的学号 / 密码可能由 App 请求带入并变化：换了人就必须丢掉旧登录态，
            # 否则会复用上一个账号的教务会话去查/选课。
            self._reset_sessions_on_credential_change(student_id, password)
            self.student_id = student_id
            self._password = password
            if self.jwxt_session is not None:
                return None
            s = self._http()
            base = self.jxw_base + "/jwglxt"
            html = _net("教务系统登录页",
                        lambda: s.get(base + "/xtgl/login_slogin.html", timeout=30)).text
            m = re.search(r'name="csrftoken"[^>]*value="([^"]*)"', html)
            csrftoken = m.group(1) if m else ""
            r = _net("教务系统登录页", lambda: s.get(
                base + "/xtgl/login_getPublicKey.html?time=%d" % int(time.time() * 1000),
                timeout=30))
            try:
                kd = r.json()
            except ValueError as e:  # 校内返回登录页/报错页时不是 JSON
                raise DektError("教务系统登录公钥获取失败（返回内容不是 JSON），请稍后重试") from e
            n = int.from_bytes(base64.b64decode(kd["modulus"]), "big")
            e = int.from_bytes(base64.b64decode(kd["exponent"]), "big")
            from Crypto.Cipher import PKCS1_v1_5
            from Crypto.PublicKey import RSA
            mm = base64.b64encode(PKCS1_v1_5.new(RSA.construct((n, e))).encrypt(password.encode())).decode()
            pending = PendingJwxtLogin(s, csrftoken, mm, None)
            try:
                cap = s.get(base + "/kaptcha?time=%d" % int(time.time() * 1000), timeout=20)
                pending.captcha = cap.content
            except Exception:
                pending.captcha = None
            self.jwxt_pending = pending
            self.pending_kind = "jwxt"
            return pending

    def _complete_jwxt_native_login(self, student_id, captcha, pending=None):
        """完成无统一认证配置时的正方原生账号密码登录。"""
        with self.lock:
            p = pending or self.jwxt_pending
            if p is None:
                raise DektError("教务登录会话已过期，请重新查询")
            if time.time() - p.created_at > 300:
                if self.jwxt_pending is p:
                    self.jwxt_pending = None
                raise DektError("验证码已过期，请重新查询")
            base = self.jxw_base + "/jwglxt"
            data = {"yhm": student_id, "mm": p.mm, "yzm": captcha or "",
                    "csrftoken": p.csrftoken, "language": "zh_CN"}
            try:
                r = _net("教务系统", lambda: p.http.post(
                    base + "/xtgl/login_slogin.html?time=%d" % int(time.time() * 1000),
                    data=data, timeout=30, allow_redirects=False,
                    headers={"Content-Type": "application/x-www-form-urlencoded"}))
            except DektError:
                if self.jwxt_pending is p:
                    self.jwxt_pending = None
                    self.pending_kind = None
                raise
            if self.jwxt_pending is p:
                self.jwxt_pending = None
                self.pending_kind = None
            if r.status_code != 302:
                err = ""
                m = re.search(r'id="tips"[^>]*>(.*?)</', r.text, re.S)
                if m:
                    err = re.sub(r'<[^>]+>', '', m.group(1)).strip()
                if not err:
                    m2 = re.search(r'验证码[^<]{0,20}', r.text)
                    if m2:
                        err = m2.group(0).strip()
                raise DektError(err or "教务登录失败（验证码错误或账号密码错误）")
            self.jwxt_session = p.http

    def prepare_jwxt_login(self, student_id, password):
        """准备进入教务：先登录统一认证，再经 SSO 换教务会话。

        返回统一认证的待完成验证码（PendingLogin）；已登录则直接换票并返回 None。
        不把统一身份认证密码提交给正方教务的原生登录表单。
        """
        if not self.auth_base:
            return self._prepare_jwxt_native_login(student_id, password)
        with self.lock:
            if self.jwxt_session is not None and self.student_id == student_id \
                    and self._password == password:
                return None
            pending = self.prepare_login(student_id, password)
            if pending is not None:
                return pending
            self.adopt_jwxt_via_cas()
            return None

    def complete_jwxt_login(self, student_id, captcha, pending=None):
        """用统一认证验证码完成 CAS 登录，随后换票建立教务会话。

        pending 语义同 complete_login：AI 自动识码会显式传入，手动输入省略。
        """
        if not self.auth_base:
            return self._complete_jwxt_native_login(student_id, captcha, pending)
        with self.lock:
            self.complete_login(student_id, captcha, pending=pending)
            self.adopt_jwxt_via_cas()

    def adopt_jwxt_via_cas(self):
        """用已登录的统一认证会话，经学校门户→教务单点入口接管教务会话。

        SIT 2026 级等账号的正方教务密码与统一认证密码不同，服务器模式不能拿统一
        认证密码去提交教务账号密码表单；这里复用 prepare_login 建好的 CAS 会话，
        走 /sso/jziotlogin 拿 ticket 建立 jwxt_session（只登录，不提交选课）。
        """
        with self.lock:
            if self.session is None:
                raise DektError("统一身份认证尚未登录，无法进入教务系统")
            s = self.session
            _net("教务系统单点登录", lambda: s.get(
                self.jxw_base + "/sso/jziotlogin", timeout=30))
            check = _net("教务系统", lambda: s.get(
                self.jxw_base + "/jwglxt/xtgl/index_initMenu.html",
                timeout=30, allow_redirects=False))
            text = check.text or ""
            if (check.status_code not in (200, 204)
                    or "login_slogin" in text
                    or "login_getPublicKey" in text):
                # CAS 会话本身也过期了：清掉它让上层重新走统一认证（必要时弹验证码）。
                self.session = None
                self.pending = None
                self.pending_kind = None
                raise DektError("统一身份认证进入教务系统失败，登录已失效，请重新查询")
            self.jwxt_session = s

    def fetch_grades(self, student_id, xnm="", xqm=""):
        """查询成绩：返回课程列表 + 总绩点(成绩/10-5, 满绩点5.0)。
        不指定 xnm/xqm 时查全部学期，并从结果推导可选学期列表。
        """
        if not self.jwxt_session:
            raise DektError("未登录教务系统")
        url = self.grades_url + "?doType=query&gnmkdm=N305005"
        # 逐页取全：正方默认每页 15 条，只取第 1 页会让「全部学期」缺课、
        # 也会让绩点算少（App 的绩点计算器直接拿这份列表）。
        items = []
        for page in range(1, self.GRADES_MAX_PAGES + 1):
            body = self._grades_body(xnm, xqm, page=page)
            resp = _net("教务系统", lambda: self.jwxt_session.post(
                url, data=body, timeout=30,
                headers=self._grades_headers(), allow_redirects=False))
            if resp.status_code == 302:
                self.jwxt_session = None
                raise DektError("教务登录已失效，请重新查询")
            j = self._parse_response(resp)
            if not isinstance(j, dict) or not isinstance(j.get("items"), list):
                raise DektError("教务系统查询失败(%s): %s" %
                                (resp.status_code, resp.text[:200]))
            page_items = j.get("items") or []
            items.extend(page_items)
            # 学校给了 totalResult 就按总数收手；没给时按「短页」判结束（空页也结束）。
            try:
                total = int(str(j.get("totalResult") or j.get("totalCount") or "").strip())
            except (TypeError, ValueError):
                total = 0
            if total > 0:
                if len(items) >= total:
                    break
            elif len(page_items) < self.GRADES_PAGE_SIZE:
                break
        grades = []
        for it in items:
            grades.append({
                "kcmc": it.get("kcmc"),
                "cj": it.get("cj"),
                "xf": it.get("xf"),
                "jd": it.get("jd"),
                "xfjd": it.get("xfjd"),
                "kclbmc": it.get("kclbmc"),
                "kcxzmc": it.get("kcxzmc"),
                "khfsmc": it.get("khfsmc"),
                "xqmmc": it.get("xqmmc"),
                "xnmmc": it.get("xnmmc"),
                "sfxwkc": it.get("sfxwkc"),
                # 成绩详情弹层展示用：教师 / 课程号 / 班级号 / 开课学院。
                "jsxm": it.get("jsxm"),
                "kch": readable_course_code(
                    it.get("kch"), it.get("kch_id"), it.get("kcb_id")),
                "jxbmc": it.get("jxbmc"),
                "kkbmmc": it.get("kkbmmc"),
                # 成绩详情（平时/期中/期末）要用这四个内部字段：列表页带回来就不用再查一次
                "jxb_id": it.get("jxb_id"),
                "xh_id": it.get("xh_id"),
                "xnm": it.get("xnm"),
                "xqm": it.get("xqm"),
            })
        result = self._calc_gpa(grades)
        if not xnm and not xqm:
            terms = []
            seen = set()
            for it in items:
                key = (it.get("xnm"), it.get("xqm"), it.get("xnmmc"), it.get("xqmmc"))
                if key[0] and key[1] and key not in seen:
                    seen.add(key)
                    terms.append({"xnm": key[0], "xqm": key[1],
                                  "xnmmc": key[2] or "", "xqmmc": key[3] or ""})
            # 学期按「学年 → 学期」真实先后排（直接按字符串排会把 `12` 排在 `3` 前面，
            # 「第二学期」跑到「第一学期」上面）。
            result["terms"] = sorted(
                terms,
                key=lambda t: (str(t["xnmmc"]), _term_order(str(t["xqm"])))
            )
        return result

    # 成绩详情（平时 / 期中 / 期末的比例与得分）用的分项表解析。
    _SUBTAB_RE = re.compile(r'<table[^>]*id=["\']?subtab["\']?[^>]*>(.*?)</table>',
                            re.S | re.I)
    _TD_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)

    @staticmethod
    def _html_text(raw):
        """去标签、解几个常见实体、压空白（详情页单元格里常嵌 <font> 与 &nbsp;）。"""
        t = re.sub(r"<[^>]+>", " ", raw or "")
        for a, b in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
                     ("&gt;", ">"), ("&quot;", '"')):
            t = t.replace(a, b)
        return re.sub(r"[ \t\r\n]+", " ", t).strip()

    def parse_grade_detail(self, html):
        """解析正方成绩详情页的 #subtab：分项名 / 比例(%) / 得分 + 总评。

        分项名不固定（平时 / 期中 / 期末 / 实验 / 过程 / 加分 / 总评…），按行文本归类，
        不假设列序；比例列可能为空（总评行、等级制课程）。
        """
        m = self._SUBTAB_RE.search(html or "")
        if not m:
            return None
        items, total = [], None
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S | re.I):
            cells = [self._html_text(c) for c in self._TD_RE.findall(row)]
            if len(cells) < 3 or not cells[0]:
                continue
            name, ratio_raw, score = cells[0], cells[1], cells[2]
            if name == "成绩分项":
                continue
            if "总评" in name or "总成绩" in name:
                if score:
                    total = score
                continue
            r = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%", ratio_raw)
            items.append({"name": name,
                          "ratio": float(r.group(1)) if r else None,
                          "score": score})
        forced = re.search(r"期末强制打分(?:为|是)?\s*(是|否)", self._html_text(html))
        return {"items": items, "total": total,
                "forcedFinal": (forced.group(1) == "是") if forced else None}

    def fetch_grade_detail(self, grade):
        """拉一门课的分项成绩（正方成绩详情页 cjcx_cxCjxqGjh.html）。

        gnmkdm 与 layout 不能省：缺了会回 911 + 一段登录态 JSON，拿不到页面。
        拿不到分项时返回空 items（不是抛错）：分项只是锦上添花，总评还在列表里。
        """
        if not self.jwxt_session:
            raise DektError("未登录教务系统")
        jxb_id = str(grade.get("jxb_id") or "").strip()
        xh_id = str(grade.get("xh_id") or "").strip()
        if not jxb_id or not xh_id:
            return {"items": [], "total": grade.get("cj")}
        params = {
            "gnmkdm": "N305005", "layout": "default",
            "jxb_id": jxb_id,
            "xnm": str(grade.get("xnm") or ""),
            "xqm": str(grade.get("xqm") or ""),
            "xh_id": xh_id,
            "kcmc": str(grade.get("kcmc") or ""),
        }
        url = self.jxw_base + "/jwglxt/cjcx/cjcx_cxCjxqGjh.html"
        resp = _net("教务系统", lambda: self.jwxt_session.get(
            url, params=params, timeout=30,
            headers={
                "Referer": self.jxw_base + "/jwglxt/cjcx/cjcx_cxDgXscj.html?gnmkdm=N305005&layout=default",
            }, allow_redirects=False))
        if resp.status_code in (302, 901) or "login_slogin" in resp.text:
            self.jwxt_session = None
            raise DektError("教务登录已失效，请重新查询")
        detail = self.parse_grade_detail(resp.text)
        if detail is None:
            return {"items": [], "total": grade.get("cj")}
        detail["total"] = detail.get("total") or grade.get("cj")
        return detail

    def fetch_kbcx(self, student_id, xnm, xqm, zs):
        """查询某周课表（教务系统移动端接口，按周返回该周有课的记录与日期安排）"""
        if not self.jwxt_session:
            raise DektError("未登录教务系统")
        url = self.jxw_base + "/jwglxt/kbcx/xskbcxMobile_cxXsKb.html?gnmkdm=N2154"
        body = {
            "gnmkdm": "N2154",
            "xnm": str(xnm),
            "xqm": str(xqm),
            "zs": str(zs),
            "doType": "app",
            "kblx": "1",
            "xh": student_id,
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Referer": self.jxw_base + "/jwglxt/kbcx/xskbcxMobile_cxXsKb.html?gnmkdm=N2154&layout=default",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self.jxw_base,
        }
        resp = _net("教务系统", lambda: self.jwxt_session.post(
            url, data=body, timeout=30, headers=headers, allow_redirects=False))
        if resp.status_code in (302, 901):  # 901 = 教务移动端「未登录/会话失效」
            print(f"[kbcx] session invalid ({resp.status_code}), zs={zs}", flush=True)
            self.jwxt_session = None
            raise DektError("教务登录已失效，请重新导入")
        j = self._parse_response(resp)
        if not isinstance(j, dict) or not isinstance(j.get("rqazcList"), list) or not j.get("rqazcList"):
            # 超出学期范围等情况下日期安排为空，前端据此停止逐周遍历
            print(f"[kbcx] unexpected response (status={resp.status_code}, zs={zs}, xnm={xnm}, xqm={xqm}): {str(resp.text)[:300]}", flush=True)
            raise DektError("该周没有课表数据（可能已超出学期范围）")
        courses = []
        for it in j.get("kbList") or []:
            try:
                jcs = str(it.get("jcs") or "")
                if "-" in jcs:
                    a, b = jcs.split("-")[:2]
                    slot_start, slot_end = int(a) - 1, int(b) - 1
                else:
                    v = int(jcs) - 1
                    slot_start = slot_end = v
                day = max(0, min(6, int(it.get("xqj") or 1) - 1))
            except (ValueError, TypeError):
                continue
            if slot_start < 0 or slot_end < slot_start or slot_end >= 11:
                continue
            courses.append({
                "name": (it.get("kcmc") or "").strip(),
                "place": (it.get("cdmc") or "").strip(),
                "teachers": (it.get("xm") or "").strip(),
                # 课程代码 / 教学班：正方 kbList 标准字段为 kcb_id / jxbmc，多备一个候选兜底
                "code": readable_course_code(it.get("kcb_id"), it.get("kch_id"), it.get("kch")),
                "clazz": (it.get("jxbmc") or it.get("jxb_id") or "").strip(),
                "day": day,
                "slotStart": slot_start,
                "slotEnd": slot_end,
            })
        xsxx = j.get("xsxx") or {}
        print(f"[kbcx] week {zs} ok: {len(courses)} courses", flush=True)
        return {
            "courses": courses,
            "dates": [{"xqj": d.get("xqj"), "rq": d.get("rq")} for d in j["rqazcList"]],
            "xnmc": xsxx.get("XNMC") or "",
            "nj": xsxx.get("NJDM_ID") or "",  # 年级=入学学年，前端据此把「大一上~大四下」锚定到真实学年
        }

    def fetch_exams(self, xnm, xqm):
        """查询考试安排（教务系统考试查询，正方桌面接口）：返回结构化考试列表。
        xnm=学年（如 2025），xqm=学期码（正方桌面约定：上学期 3 / 下学期 12）。
        """
        if not self.jwxt_session:
            raise DektError("未登录教务系统")
        url = self.jxw_base + "/jwglxt/kwgl/kscx_cxXsksxxIndex.html?doType=query&gnmkdm=N358105"
        body = {
            "xnm": str(xnm),
            "xqm": str(xqm),
            "ksmcdmb_id": "",
            "kch": "",
            "kc": "",
            "ksrq": "",
            "kkbm_id": "",
            "_search": "false",
            "nd": str(int(time.time() * 1000)),
            "queryModel.showCount": "100",
            "queryModel.currentPage": "1",
            "queryModel.sortName": " ",
            "queryModel.sortOrder": "asc",
            "time": "1",
        }
        headers = {
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "Referer": self.jxw_base + "/jwglxt/kwgl/kscx_cxXsksxxIndex.html?gnmkdm=N358105&layout=default",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": self.jxw_base,
        }
        resp = _net("教务系统", lambda: self.jwxt_session.post(
            url, data=body, timeout=30, headers=headers, allow_redirects=False))
        if resp.status_code in (302, 901):
            self.jwxt_session = None
            raise DektError("教务登录已失效，请重新导入")
        j = self._parse_response(resp)
        items = j.get("items") if isinstance(j, dict) else None
        if not isinstance(items, list):
            raise DektError("教务系统查询失败(%s): %s" % (resp.status_code, resp.text[:200]))
        exams = []
        for it in items:
            m = _KSSJ_RE.match((it.get("kssj") or "").strip())
            if not m:
                print(f"[kscx] unparseable kssj: {it.get('kssj')!r} ({it.get('kcmc')})", flush=True)
                continue
            hm = lambda s: "%02d:%s" % (int(s.split(":")[0]), s.split(":")[1])
            exams.append({
                "name": (it.get("kcmc") or "").strip(),
                "ksmc": (it.get("ksmc") or "").strip(),
                "date": m.group(1),
                "start": hm(m.group(2)),
                "end": hm(m.group(3)),
                "place": (it.get("cdmc") or "").strip(),
                "seat": (it.get("zwh") or "").strip(),
                "ksfs": (it.get("ksfs") or "").strip(),
            })
        print(f"[kscx] ok: {len(exams)} exams (xnm={xnm}, xqm={xqm})", flush=True)
        return exams

    # ==================== 学业情况（学生学业情况查询） ====================

    @staticmethod
    def _jwxt_dead(resp):
        """会话失效：正方可能回 302，也可能 200 + 登录页 HTML。"""
        text = resp.text or ""
        return (resp.status_code in (302, 901) or "login_slogin" in text
                or "login_getPublicKey" in text)

    def fetch_academic_status(self, student_id):
        """学业情况：整体统计（GPA / 计划内外课程通过数）+ 各培养方案类别学分要求
        + 类别课程明细（教学计划课程 / 非课程信息，含通识类）。"""
        if not self.jwxt_session:
            raise DektError("未登录教务系统")
        base = self.jxw_base + "/jwglxt"
        resp = _net("教务系统", lambda: self.jwxt_session.get(
            base + acad.ACADEMIC_INDEX_PATH, timeout=30, allow_redirects=False,
            headers={"Referer": base + "/xtgl/index_initMenu.html"}))
        if self._jwxt_dead(resp):
            self.jwxt_session = None
            raise DektError("教务登录已失效，请重新查询")
        parsed = acad.parse_academic_index(resp.text)
        if parsed.get("login"):
            self.jwxt_session = None
            raise DektError("教务登录已失效，请重新查询")
        err = str(parsed.get("error") or "").strip()
        if err:
            raise DektError("学业情况查询失败：" + err)

        stats = parsed.get("statistics") or {}
        cats = parsed.get("categories") or []
        if not (str(parsed.get("sid") or "").strip() or stats.get("gpa") is not None
                or stats.get("planed") is not None or stats.get("unplaned") is not None
                or cats):
            raise DektError("学业情况页面解析失败（页面结构可能已改版）：%s"
                            % _page_snippet(resp.text))

        sid = str(parsed.get("sid") or "")
        # 只有叶子节点能取到课程明细；父节点集合从 parent 字段反推，避免白打一轮请求。
        parent_ids = {str(c.get("parent") or "").strip()
                      for c in cats if str(c.get("parent") or "").strip()}
        params = parsed.get("params") or {}
        for cat in cats:
            cid = str(cat.get("id") or "").strip()
            if not cid or cid in parent_ids:
                continue
            body = dict(params)
            body.update({"fromXh_id": "", "xfyqjd_id": cid})
            # 页面按节点属性 jdkcsx 选接口：'1' 走教学计划课程，其它走非课程信息；
            # 空结果再互补兜底一次（部分节点属性缺失）。
            is_plan = str(cat.get("jdkcsx") or "").strip() == "1"
            first_path = acad.ACADEMIC_COURSES_PATH if is_plan else acad.ACADEMIC_NON_COURSE_PATH
            try:
                ok = self._fetch_academic_courses(cat, body, sid, first_path)
                if ok and not cat.get("courses"):
                    self._fetch_academic_courses(
                        cat, body, sid,
                        acad.ACADEMIC_NON_COURSE_PATH if is_plan else acad.ACADEMIC_COURSES_PATH)
            except DektNetworkError:
                raise
            except DektError as e:
                if any(h in str(e) for h in ("未登录", "失效", "过期")):
                    raise
                cat["courses"] = []
                cat["coursesError"] = str(e)
        for cat in cats:
            cat.setdefault("courses", [])
        return {"sid": sid, "statistics": stats, "categories": cats}

    def _fetch_academic_courses(self, cat, body, sid, path):
        """拉一个节点的课程明细；返回 False 表示响应不是 JSON（接口改版）。"""
        resp = _net("教务系统", lambda: self.jwxt_session.post(
            self.jxw_base + "/jwglxt" + path, data=body, timeout=30,
            allow_redirects=False, headers={
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                "Referer": self.jxw_base
                           + "/jwglxt/kbcx/xskbcxMobile_cxXsKb.html?gnmkdm=N2154&layout=default",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": self.jxw_base,
            }))
        if self._jwxt_dead(resp):
            self.jwxt_session = None
            raise DektError("教务登录已失效，请重新查询")
        data = self._parse_response(resp)
        if not isinstance(data, (dict, list)):
            cat["courses"] = []
            cat["coursesError"] = "HTTP %s" % resp.status_code
            return False
        courses = acad.parse_academic_courses(data, sid=sid)
        cat["courses"] = courses
        if courses:
            cat.pop("coursesError", None)
        return True

    @staticmethod
    def _calc_gpa(grades):
        """绩点 = 成绩/10 - 5（满绩点5.0）；总绩点 = Σ(绩点×学分)/Σ学分"""
        total_xfjd = 0.0
        total_xf = 0.0
        for g in grades:
            cj = g.get("cj")
            xf = g.get("xf")
            try:
                cj_f = float(cj)
            except (TypeError, ValueError):
                # 等级制成绩，用系统绩点
                try:
                    jd = float(g.get("jd") or 0)
                except (TypeError, ValueError):
                    continue
                xf_f = float(xf) if xf is not None and xf != "" else 0.0
            else:
                jd = round(cj_f / 10.0 - 5.0, 4)
                xf_f = float(xf) if xf is not None and xf != "" else 0.0
            xfjd = round(jd * xf_f, 4)
            g["jd"] = jd
            g["xfjd"] = xfjd
            total_xfjd += xfjd
            total_xf += xf_f
        gpa = round(total_xfjd / total_xf, 4) if total_xf else 0
        return {"grades": grades, "gpa": gpa, "count": len(grades)}


class DektManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.clients = {}
        self.lock = threading.Lock()

    def get(self, user_id, sess):
        with self.lock:
            c = self.clients.get(user_id)
            if c is None or c.socks_port != sess.socks_port:
                c = DektClient(user_id, sess.socks_port, self.cfg, proxy_host=getattr(sess, "proxy_host", "127.0.0.1"))
                self.clients[user_id] = c
            return c

    def drop(self, user_id):
        with self.lock:
            self.clients.pop(user_id, None)

    def close_all_sockets(self):
        """共享隧道重建后调用：关掉旧 keep-alive 连接池，保留各客户端的 Cookie/登录态。"""
        with self.lock:
            clients = list(self.clients.values())
        for c in clients:
            for s in (c.session, c.jwxt_session):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
