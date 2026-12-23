# -*- coding: utf-8 -*-
"""使用已有的 Playwright 页面登录已获授权的 TikTok Partner 账号。"""
import email
import imaplib
import json
import os
import re
import ssl
import threading
import time
from email import policy
from email.utils import parseaddr
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pymysql
from pymysql.cursors import DictCursor

LOGIN_HOST = "partner-sso.tiktok.com"
PARTNER_HOST = "partner.tiktokshop.com"
TABLE_PLUGIN_SETTINGS = os.getenv("TABLE_PLUGIN_SETTINGS", "tiktok_shop_plugin_settings").strip() or "tiktok_shop_plugin_settings"
_REGION_MARKET = {
    "US": 1, "GB": 2, "TH": 5, "MY": 6, "VN": 7, "SG": 8, "ID": 9, "PH": 10,
}
_MARKET_TO_REGION = {value: key for key, value in _REGION_MARKET.items()}
_REGION_CURRENCY = {
    "MY": ("MYR", "RM"),
    "TH": ("THB", "฿"),
    "VN": ("VND", "₫"),
    "PH": ("PHP", "₱"),
    "SG": ("SGD", "S$"),
    "ID": ("IDR", "Rp"),
    "US": ("USD", "$"),
    "GB": ("GBP", "£"),
}
_COOKIE_KEYS = (
    "ttwid",
    "passport_csrf_token",
    "passport_csrf_token_default",
    "TTSPC_Side_Menu_Role_US",
    "TTSPC_Side_Menu_Role",
    "uid_tt_ss",
    "sessionid_ss",
    "msToken",
    "sid_ucp_v1",
    "ssid_ucp_v1",
    "tt_session_tlb_tag",
    "sessionid",
    "sid_tt",
)
# 根据提供的 HTML 选用固定选择器，避开动态生成的类名后缀。
USERNAME_SELECTOR = "#email input"
PASSWORD_SELECTOR = "#password_input"
LOGIN_BUTTON_SELECTOR = 'button[type="submit"]:has(span[starling-key="account_login_btn_loginform_login_text"])'
OTP_SELECTOR = "#code_input"
VERIFY_MODAL_SELECTOR = ".arco-modal:has(#code_input)"
VERIFY_EMAIL_NOTE_SELECTOR = '[starling-key="account_safe_verify_note"]'
OTP_ERROR_TEXT = "Verification code is expired or incorrect. Try again."
SUCCESS_TEXT = "登录成功"
_LOCK = threading.Lock()
_LAST_FAILURE = 0.0
_LAST_LOGIN_STATUS = None


def log(level, tag, msg):
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {level:<5} {tag:<8} {msg}", flush=True)


def log_info(tag, msg):
    log("INFO", tag, msg)


def log_ok(tag, msg):
    log("OK", tag, msg)


def log_warn(tag, msg):
    log("WARN", tag, msg)


def log_error(tag, msg):
    log("ERROR", tag, msg)


def _short_url(url, limit=160):
    text = str(url or "").strip() or "about:blank"
    cut = text.find("?")
    if cut > 0:
        text = text[:cut]
    if len(text) <= limit:
        return text
    return text[:limit] + "..."


def _page_url(page):
    try:
        return _short_url(page.url)
    except Exception:
        return "unknown"


class LoginError(RuntimeError):
    pass


class NetworkError(RuntimeError):
    """页面打不开 / Chrome 错误页，不是登录态失效。"""


class ManualVerificationRequired(LoginError):
    pass


def _is_browser_error_page(url):
    text = str(url or "").strip().lower()
    return (
        text.startswith("chrome-error:")
        or "chromewebdata" in text
        or text.startswith("about:neterror")
        or text.startswith("data:text/html,chromeerror")
    )


def _required(name):
    """读取必填环境变量并去除首尾空白，缺失或为空时抛出登录异常。"""
    value = os.getenv(name, "").strip()
    if not value:
        raise LoginError(f"缺少配置项: {name}")
    return value


def _positive_int(name, default):
    """读取正整数配置，未设置时使用默认值，格式错误或小于 1 时抛出登录异常。"""
    try:
        value = int(os.getenv(name, str(default)))
        if value <= 0:
            raise ValueError
        return value
    except ValueError:
        raise LoginError(f"配置项 {name} 必须为正整数") from None


def _origin(url):
    """返回 HTTPS URL 的主机名，含用户凭据或使用非默认 HTTPS 端口时返回 None。"""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return None
    if parsed.port not in (None, 443):
        return None
    return parsed.hostname


class _TextParser(HTMLParser):
    def __init__(self):
        """初始化 HTML 文本解析器，并创建用于收集文本片段的列表。"""
        super().__init__(convert_charrefs=True)
        self.chunks = []

    def handle_data(self, data):
        """收集 HTML 解析器回调传入的文本片段。"""
        self.chunks.append(data)


def _message_text(message):
    """提取邮件正文，优先使用纯文本，HTML 正文则转换为纯文本。"""
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    content = part.get_content()
    if part.get_content_type() == "text/html":
        parser = _TextParser()
        parser.feed(content)
        return " ".join(parser.chunks)
    return content


class EmailService:
    def __init__(self):
        """读取 IMAP 连接与邮件筛选配置，并编译验证码匹配规则。"""
        self.client = None
        self.host = _required("MAIL_IMAP_HOST")
        self.port = _positive_int("MAIL_IMAP_PORT", 993)
        self.username = _required("MAIL_USERNAME")
        self.password = _required("MAIL_APP_PASSWORD")
        self.sender = _required("MAIL_EXPECTED_SENDER").lower()
        self.subject = _required("MAIL_SUBJECT_KEYWORD").casefold()
        try:
            self.pattern = re.compile(
                os.getenv("MAIL_CODE_PATTERN", r"(?<!\d)(\d{6})(?!\d)")
            )
        except re.error:
            raise LoginError("MAIL_CODE_PATTERN 不是有效的正则表达式") from None

    def __enter__(self):
        """建立 TLS 加密的 IMAP 连接，以只读模式打开收件箱并返回邮箱服务实例。"""
        try:
            log_info("mail", f"IMAP 连接 {self.host}:{self.port} 账号={self.username}")
            self.client = imaplib.IMAP4_SSL(
                self.host, self.port,
                ssl_context=ssl.create_default_context(),
                timeout=10
            )
            self.client.login(self.username, self.password)
            status, _ = self.client.select("INBOX", readonly=True)
            if status != "OK":
                raise LoginError("无法打开邮箱 INBOX")
            log_ok("mail", "IMAP 已登录，收件箱只读打开")
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise LoginError("IMAP 登录失败，请检查服务器及邮箱授权配置") from None

    def __exit__(self, *_):
        """退出 IMAP 会话并清除连接引用，忽略退出过程中发生的异常。"""
        if self.client is not None:
            try:
                self.client.logout()
            except Exception:
                pass
            self.client = None

    def latest_uid(self):
        """返回收件箱中最大的邮件 UID，收件箱为空时返回 0。"""
        status, data = self.client.uid("search", None, "ALL")
        if status != "OK":
            raise LoginError("读取邮箱 UID 失败")
        return max((int(uid) for uid in data[0].split()), default=0)

    def wait_for_code(self, last_uid, check_page, deadline):
        """在截止时间前检查页面状态并轮询新增邮件，按发件人和主题筛选后返回唯一匹配的验证码。"""
        seen = set()
        poll = _positive_int("MAIL_POLL_SECONDS", 3)
        log_info("mail", f"开始轮询验证码邮件 last_uid={last_uid} 间隔={poll}s")
        while time.monotonic() < deadline:
            remain = max(0, int(deadline - time.monotonic()))
            log_info("mail", f"检查新邮件 剩余 {remain}s")
            check_page()
            status, data = self.client.uid(
                "search", None, "UID", f"{last_uid + 1}:*"
            )
            if status != "OK":
                raise LoginError("查询新邮件失败")
            for uid in sorted(data[0].split(), key=int, reverse=True):
                if int(uid) <= last_uid or uid in seen:
                    continue
                status, parts = self.client.uid("fetch", uid, "(BODY.PEEK[])")
                if status != "OK":
                    continue
                raw = next((part[1] for part in parts if isinstance(part, tuple)), None)
                if raw is None:
                    continue
                message = email.message_from_bytes(raw, policy=policy.default)
                sender = parseaddr(str(message.get("From", "")))[1].lower()
                subject = str(message.get("Subject", ""))
                if sender != self.sender:
                    seen.add(uid)
                    continue
                if self.subject not in subject.casefold():
                    log_info("mail", f"新邮件主题不匹配 uid={int(uid)} subject={subject[:80]}")
                    seen.add(uid)
                    continue
                matches = list(self.pattern.finditer(_message_text(message)))
                codes = {m.group(1) if m.lastindex else m.group() for m in matches}
                if len(codes) == 1:
                    log_ok("mail", f"已匹配到验证码邮件 uid={int(uid)}")
                    return codes.pop()
                if len(codes) > 1:
                    raise LoginError("邮件包含多个候选验证码，请配置更精确的 MAIL_CODE_PATTERN")
                seen.add(uid)
            time.sleep(min(poll, max(0, deadline - time.monotonic())))
        raise LoginError("等待邮箱验证码超时")


def _visible(page, selector):
    """判断选择器是否匹配一个可见元素，有多个可见匹配时抛出登录异常。"""
    if not selector:
        return False
    # 只接受唯一的可见匹配项，匹配多个元素时需要修正选择器。
    matches = page.locator(selector)
    visible = [matches.nth(i) for i in range(matches.count()) if matches.nth(i).is_visible()]
    if len(visible) > 1:
        raise LoginError("登录页面元素定位不唯一，请重新录制定位器")
    return bool(visible)


def _element(page, selector):
    """返回选择器匹配的唯一可见元素，找不到或匹配多个时抛出登录异常。"""
    matches = page.locator(selector)
    visible = [matches.nth(i) for i in range(matches.count()) if matches.nth(i).is_visible()]
    if len(visible) != 1:
        raise LoginError("无法唯一定位登录页面元素")
    return visible[0]


# def _check_human_verification(page):
#     selectors = (
#         "#captcha-verify-image",
#         ".captcha_verify_container",
#         'text="Verify to continue:"',
#     )
#     for selector in selectors:
#         if selector:
#             locator = page.locator(selector)
#             if any(locator.nth(i).is_visible() for i in range(locator.count())):
#                 raise ManualVerificationRequired("检测到安全或人机验证，请在浏览器内人工完成；自动登录已暂停")
# def _check_human_verification(page):
#     selectors = (
#         "#captcha-verify-image",
#         ".captcha_verify_container",
#         'text="Verify to continue:"',
#     )
#     while any(
#         locator.nth(i).is_visible()
#         for locator in (page.locator(s) for s in selectors)
#         for i in range(locator.count())
#     ):
#         page.wait_for_timeout(1000)
def _check_human_verification(page, timeout=120):
    """检测页面上的人机验证，提示用户在浏览器中完成验证，等待超时则抛出异常。"""
    selectors = (
        "#captcha-verify-image",
        ".captcha_verify_container",
        'text="Verify to continue:"',
    )
    deadline = time.monotonic() + timeout
    notified = False
    while True:
        detected = any(
            locator.nth(i).is_visible()
            for locator in (page.locator(s) for s in selectors)
            for i in range(locator.count())
        )
        if not detected:
            return
        if not notified:
            log_warn("login", "请在浏览器中完成人机验证")
            notified = True
        if time.monotonic() >= deadline:
            raise ManualVerificationRequired("等待人工验证超时")
        page.wait_for_timeout(1000)


def _check_login_origin(page):
    """确认当前页面位于 TikTok 官方登录域名，域名或协议不符时抛出登录异常。"""
    page_url = page.url
    if _origin(page_url) != LOGIN_HOST:
        parsed = urlsplit(page_url)
        raise LoginError(
            "当前页面不在 TikTok 官方登录域名，停止填写敏感信息"
            f"（实际主机：{parsed.hostname or '无'}，"
            f"实际协议：{parsed.scheme or '无'}，"
            f"预期协议和主机：https://{LOGIN_HOST}）"
        )
    # _check_human_verification(page)


def _signed_in(page, target_url):
    """根据当前域名、目标路径或首页路径，以及密码框的可见性判断登录状态。"""
    # 单点登录完成后可能跳转到 /home，而非请求的业务页面。
    if _origin(page.url) != PARTNER_HOST:
        return False
    path = urlsplit(page.url).path.rstrip("/")
    target = urlsplit(target_url).path.rstrip("/")
    return path in (target, "/home") and not _visible(page, PASSWORD_SELECTOR)


def _has_text(page, text):
    """判断页面上是否有可见元素精确匹配指定文本。"""
    locator = page.get_by_text(text, exact=True)
    return any(locator.nth(i).is_visible() for i in range(locator.count()))


def _check_login_error(page):
    """检查验证码错误及通用登录错误提示，发现可见错误时抛出登录异常。"""
    if _has_text(page, OTP_ERROR_TEXT):
        raise LoginError("邮箱验证码已过期或不正确，本次登录已停止")
    errors = page.locator(".arco-message-wrapper-top .arco-message-error")
    if any(errors.nth(i).is_visible() for i in range(errors.count())):
        raise LoginError("登录页面显示错误提示，本次登录已停止")


def _wait_state(page, target_url, timeout, expect_otp):
    """在指定时间内等待登录成功或预期的验证码输入框，同时检查域名和错误提示。"""
    # 仅在本次登录的等待时限内检查页面元素。
    deadline = time.monotonic() + timeout
    success_notice = False
    last_log = 0.0
    expect = "验证码或登录成功" if expect_otp else "登录成功"
    log_info("login", f"等待{expect} timeout={timeout}s | url={_page_url(page)}")
    while time.monotonic() < deadline:
        # _check_human_verification(page)
        if _signed_in(page, target_url):
            log_ok("login", f"已跳转到 Partner | url={_page_url(page)}")
            return "success"
        host = _origin(page.url)
        now = time.monotonic()
        if now - last_log >= 3:
            log_info(
                "login",
                f"等待中 host={host or '无'} url={_page_url(page)} "
                f"剩余 {max(0, int(deadline - now))}s"
            )
            last_log = now
        if host not in (LOGIN_HOST, PARTNER_HOST):
            raise LoginError(f"登录跳转到未知域名，自动登录停止 | url={_page_url(page)}")
        _check_login_error(page)
        if _has_text(page, SUCCESS_TEXT):
            if not success_notice:
                log_ok("login", "页面出现登录成功文案，等待跳转 Partner")
            success_notice = True
        if expect_otp and host == LOGIN_HOST and _visible(page, OTP_SELECTOR):
            log_ok("login", "已出现邮箱验证码输入框")
            return "otp"
        if success_notice and host == PARTNER_HOST:
            return "success"
        page.wait_for_timeout(200)
    if success_notice:
        raise LoginError("页面提示登录成功，但未确认跳转到 TikTok Partner")
    raise LoginError(f"等待登录弹窗或成功页面超时 | url={_page_url(page)}")


def _fill_secret(page, selector, value):
    """在确认官方登录域名后填写敏感信息，并隐藏可能包含敏感值的底层异常。"""
    # 填写失败时隐藏可能包含凭据的底层异常。
    try:
        _check_login_origin(page)
        field = "邮箱" if selector == USERNAME_SELECTOR else "密码" if selector == PASSWORD_SELECTOR else "验证码"
        log_info("login", f"填写{field} | url={_page_url(page)}")
        _element(page, selector).fill(value)
    except ManualVerificationRequired:
        raise
    except Exception:
        raise LoginError("登录输入框填写失败，请检查页面元素") from None


def _verify_mailbox(page, mailbox):
    """核对验证弹窗显示的收件地址与配置邮箱，无法确认匹配时要求人工处理。"""
    note = _element(page, VERIFY_EMAIL_NOTE_SELECTOR).inner_text()
    addresses = re.findall(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", note)
    if mailbox.username.casefold() not in {address.casefold() for address in addresses}:
        raise ManualVerificationRequired("验证弹窗中的收件邮箱与配置不一致或无法确认，请人工处理")


def _env_text(name, default=""):
    value = os.getenv(name)
    if value is None or not str(value).strip():
        return default
    return str(value).strip()


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _as_str(value, default=""):
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _json_text(value, default=""):
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _pick(data, *keys, default=None):
    for key in keys:
        if isinstance(data, dict) and data.get(key) not in (None, ""):
            return data.get(key)
    return default


def _plugin_db_config():
    return {
        "host": _env_text("DB_HOST", "rm-7xvni6y47225yc3q2go.mysql.rds.aliyuncs.com"),
        "port": int(_env_text("DB_PORT", "3306") or "3306"),
        "user": _env_text("DB_USER", "crm_user"),
        "password": _env_text("DB_PASSWORD", "EEsGVsCkWFhKa8S"),
        "charset": _env_text("DB_CHARSET", "utf8mb4"),
        "database": _env_text("CRM_DB_NAME", "domi-crm-system"),
        "cursorclass": DictCursor,
    }


def _collect_cookie_map(page):
    cookies = []
    try:
        cookies = page.context.cookies() or []
    except Exception as e:
        log_warn("plugin", f"读取浏览器 Cookie 失败: {e}")
    cookie_map = {}
    for item in cookies:
        domain = str(item.get("domain") or "").lower()
        name = item.get("name")
        value = item.get("value")
        if not name or value is None:
            continue
        if "tiktok" not in domain and "byteoversea" not in domain:
            continue
        if name in cookie_map and not domain.endswith("tiktokshop.com"):
            continue
        cookie_map[name] = value
    return {key: cookie_map[key] for key in _COOKIE_KEYS if key in cookie_map}


def _capture_partner_info(page, url, timeout_ms=20000):
    captured = {"url": None, "data": None}

    def on_response(response):
        try:
            response_url = response.url or ""
            if "affiliate/partner/info" not in response_url and "/partner/info" not in response_url:
                return
            if response.status != 200:
                return
            body = response.json()
            if isinstance(body, dict):
                captured["url"] = response_url
                captured["data"] = body
        except Exception:
            pass

    page.on("response", on_response)
    try:
        target = url or page.url
        if not target or target in ("about:blank", "chrome://new-tab-page"):
            target = "https://partner.tiktokshop.com/affiliate-cmp/creator"
        log_info("plugin", f"打开页面拦截 partner/info | {_short_url(target)}")
        page.goto(target, wait_until="domcontentloaded", timeout=timeout_ms)
        deadline = time.monotonic() + timeout_ms / 1000.0
        while time.monotonic() < deadline and captured["data"] is None:
            page.wait_for_timeout(250)
        if captured["data"]:
            log_ok("plugin", f"已捕获 partner/info | {_short_url(captured.get('url'))}")
        else:
            log_warn("plugin", f"超时未捕获 partner/info | url={_page_url(page)}")
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass
    return captured


def _current_market(page, url, market_list):
    query = parse_qs(urlsplit(page.url or url or "").query)
    raw = (query.get("market") or [None])[0]
    try:
        market = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        market = None
    current = None
    if isinstance(market_list, list):
        for item in market_list:
            if not isinstance(item, dict):
                continue
            if market is not None and item.get("market_country") == market:
                current = item
                break
            if market is not None and item.get("market_region") == market:
                current = item
                break
        if current is None and market_list:
            first = market_list[0]
            current = first if isinstance(first, dict) else None
    return market, current


def _partner_id_by_type(market_item, type_id):
    if not isinstance(market_item, dict):
        return ""
    for item in market_item.get("type_list") or []:
        if isinstance(item, dict) and item.get("type") == type_id and item.get("partner_id"):
            return str(item.get("partner_id"))
    return ""


def _region_from_market(market_item):
    if not isinstance(market_item, dict):
        return ""
    raw = market_item.get("market_country")
    if raw is None:
        raw = market_item.get("market_region")
    try:
        return _MARKET_TO_REGION.get(int(raw), "")
    except (TypeError, ValueError):
        return ""


def _build_plugin_row(page, url, cookie_map, captured):
    root = captured.get("data") if isinstance(captured, dict) else {}
    data = root.get("data") if isinstance(root.get("data"), dict) else root
    partner_info = _as_dict(_pick(data, "partner_info", default={}))
    role_info = _as_dict(_pick(data, "partner_biz_role_info", default={}))
    market_list = _pick(role_info, "market_list", default=_pick(data, "market_list", default=[]))
    if not isinstance(market_list, list):
        market_list = []

    region = _as_str(_pick(
        partner_info, "region", "country", "market_region",
        default=_pick(role_info, "region", "country", default=_env_text("PLUGIN_REGION", ""))
    )).upper()
    market_from_url, current_market = _current_market(page, url, market_list)
    if not region:
        for code, market_id in _REGION_MARKET.items():
            if market_from_url == market_id:
                region = code
                break
    currency = _as_str(_pick(partner_info, "currency", default=_pick(data, "currency", default="")))
    symbol = _as_str(_pick(partner_info, "symbol", default=_pick(data, "symbol", default="")))
    if not currency or not symbol:
        mapped = _REGION_CURRENCY.get(region, ("", ""))
        currency = currency or mapped[0]
        symbol = symbol or mapped[1]

    partner_id_type_4 = _partner_id_by_type(current_market, 4) or _as_str(_pick(
        partner_info, "partner_id", default=_pick(role_info, "partner_id", default=_pick(data, "partner_id", default=""))
    ))
    partner_id_type_1 = _partner_id_by_type(current_market, 1)
    partner_id = partner_id_type_4 or _as_str(_pick(partner_info, "partner_id", default=""))
    partner_user_id = _as_str(_pick(
        role_info, "partner_user_id", "main_account_id", "user_id",
        default=_pick(partner_info, "partner_user_id", "user_id", default=_pick(data, "partner_user_id", "user_id", default=""))
    ))
    main_account_id = _as_str(_pick(
        role_info, "main_account_id", "partner_user_id",
        default=_pick(data, "main_account_id", default=partner_user_id)
    ))
    user_id = _as_str(_pick(
        partner_info, "user_id", "uid",
        default=_pick(data, "user_id", default=cookie_map.get("uid_tt") or cookie_map.get("uid_tt_ss") or "")
    ))
    company_name = _as_str(_pick(
        partner_info, "company_name", "name", "partner_name",
        default=_pick(data, "company_name", default=_env_text("PLUGIN_ORGANIZATION", "DOMI"))
    ))
    organization = _env_text("PLUGIN_ORGANIZATION", company_name or "DOMI")
    tenant_name = _env_text("PLUGIN_TENANT_NAME", "") or _as_str(_pick(
        partner_info, "tenant_name", "legal_name", "company_full_name", "registered_name",
        default=_pick(data, "tenant_name", default="")
    )) or "福建多米时代科技有限公司"
    permission = _pick(role_info, "permission", "role_type", "partner_type", default=_pick(data, "permission", default=4))
    try:
        permission = int(permission)
    except (TypeError, ValueError):
        permission = 4
    permission_list = _pick(role_info, "permission_list", default=_pick(data, "permission_list", default=[permission]))
    if not isinstance(permission_list, list):
        permission_list = [permission]
    market_region = _pick(current_market or {}, "market_region", "market_country", default=market_from_url)
    if market_region is None:
        market_region = _REGION_MARKET.get(region)
    sid_tt = cookie_map.get("sid_tt") or cookie_map.get("sessionid") or cookie_map.get("sessionid_ss") or ""
    try:
        user_agent = page.evaluate("() => navigator.userAgent")
    except Exception:
        user_agent = ""
    headers = {
        "userAgent": user_agent,
        "origin": "https://partner.tiktokshop.com",
        "referer": page.url or url or "https://partner.tiktokshop.com",
    }
    row_id = _as_str(_pick(partner_info, "id", "uid", default=user_id or partner_user_id or sid_tt))
    return {
        "id": row_id,
        "main_account_id": main_account_id,
        "company_name": company_name,
        "partner_id": partner_id,
        "currency": currency,
        "symbol": symbol,
        "cookies": json.dumps(cookie_map, ensure_ascii=False),
        "sid_tt": sid_tt,
        "organization": organization,
        "region": region,
        "valid": 1,
        "permission": permission,
        "permission_list": _json_text(permission_list, "[4]"),
        "partner_id_type_1": partner_id_type_1,
        "partner_id_type_4": partner_id_type_4 or partner_id,
        "partner_user_id": partner_user_id or main_account_id,
        "market_list": _json_text(market_list, "[]"),
        "market_region": market_region,
        "tenant_name": tenant_name,
        "url": captured.get("url") or "",
        "headers": json.dumps(headers, ensure_ascii=False),
        "user_id": user_id,
    }


def _parse_market_list(row):
    raw = row.get("market_list")
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            return []
    return []


def _find_plugin_row_id(cursor, organization, region, partner_id_type_4="", partner_user_id=""):
    lookups = []
    if organization and region:
        lookups.append(("organization=%s AND region=%s", [organization, region]))
    if partner_id_type_4:
        lookups.append(("partner_id_type_4=%s", [partner_id_type_4]))
    if partner_user_id and region:
        lookups.append(("partner_user_id=%s AND region=%s", [partner_user_id, region]))
    for where, params in lookups:
        cursor.execute(
            f"SELECT id FROM `{TABLE_PLUGIN_SETTINGS}` WHERE {where} ORDER BY update_time DESC LIMIT 1",
            params,
        )
        found = cursor.fetchone()
        if found:
            return found.get("id")
    return None


def _insert_plugin_market_row(cursor, row, market_item):
    region = _region_from_market(market_item)
    if not region:
        return None
    partner_id_type_4 = _partner_id_by_type(market_item, 4)
    partner_id_type_1 = _partner_id_by_type(market_item, 1)
    partner_id = partner_id_type_4 or partner_id_type_1
    currency, symbol = _REGION_CURRENCY.get(region, ("", ""))
    market_region = market_item.get("market_region")
    if market_region is None:
        market_region = market_item.get("market_country")
    if market_region is None:
        market_region = _REGION_MARKET.get(region)
    row_id = partner_id or f"{row.get('partner_user_id') or row.get('sid_tt')}_{region}"
    sql = f"""
        INSERT INTO `{TABLE_PLUGIN_SETTINGS}` (
            id, main_account_id, company_name, partner_id, currency, symbol, cookies, sid_tt,
            organization, region, create_time, update_time, upload_time, valid, permission,
            permission_list, partner_id_type_1, partner_id_type_4, partner_user_id, market_list,
            market_region, tenant_name, url, headers, user_id
        ) VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, NOW(), NOW(), NOW(), 1, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s
        )
    """
    cursor.execute(sql, (
        row_id, row["main_account_id"], row["company_name"], partner_id, currency,
        symbol, row["cookies"], row["sid_tt"], row["organization"], region,
        row["permission"], row["permission_list"], partner_id_type_1, partner_id_type_4,
        row["partner_user_id"], row["market_list"], market_region, row["tenant_name"],
        row["url"], row["headers"], row["user_id"],
    ))
    return region


def _upsert_plugin_settings(row):
    if not row.get("sid_tt"):
        raise LoginError("登录成功但未拿到 sid_tt，跳过写入插件表")
    organization = row.get("organization") or ""
    partner_user_id = row.get("partner_user_id") or ""
    conn = pymysql.connect(**_plugin_db_config())
    try:
        with conn.cursor() as cursor:
            updated = 0
            if organization:
                cursor.execute(
                    f"""
                    UPDATE `{TABLE_PLUGIN_SETTINGS}`
                    SET cookies=%s, sid_tt=%s, valid=1, upload_time=NOW()
                    WHERE organization=%s
                    """,
                    (row["cookies"], row["sid_tt"], organization),
                )
                updated = cursor.rowcount or 0
            elif partner_user_id:
                cursor.execute(
                    f"""
                    UPDATE `{TABLE_PLUGIN_SETTINGS}`
                    SET cookies=%s, sid_tt=%s, valid=1, upload_time=NOW()
                    WHERE partner_user_id=%s
                    """,
                    (row["cookies"], row["sid_tt"], partner_user_id),
                )
                updated = cursor.rowcount or 0

            inserted = []
            for market_item in _parse_market_list(row):
                region = _region_from_market(market_item)
                partner_id_type_4 = _partner_id_by_type(market_item, 4)
                existing_id = _find_plugin_row_id(
                    cursor, organization, region, partner_id_type_4, partner_user_id
                )
                if existing_id:
                    continue
                new_region = _insert_plugin_market_row(cursor, row, market_item)
                if new_region:
                    inserted.append(new_region)
            conn.commit()
            return updated, inserted
    finally:
        conn.close()


def save_plugin_settings_after_login(page, url):
    """自动登录成功后，把当前账号 Cookie 写入该机构下每个国家的插件配置行。"""
    log_info("plugin", f"登录后开始写入插件表 | url={_page_url(page)}")
    captured = {"url": None, "data": None}
    try:
        captured = _capture_partner_info(page, url)
    except Exception as e:
        log_warn("plugin", f"拦截 partner/info 失败: {e}")
    cookie_map = _collect_cookie_map(page)
    if not cookie_map.get("sid_tt") and not cookie_map.get("sessionid"):
        log_warn("plugin", "登录成功但浏览器中没有 sid_tt/sessionid，跳过写入插件表")
        return
    if not captured.get("data"):
        log_warn("plugin", "未捕获到 affiliate/partner/info，仍会尽量更新 Cookie")
    row = _build_plugin_row(page, url, cookie_map, captured)
    updated, inserted = _upsert_plugin_settings(row)
    extra = f"，新增 {','.join(inserted)}" if inserted else ""
    log_ok(
        "plugin",
        f"已更新 {TABLE_PLUGIN_SETTINGS} org={row.get('organization')} "
        f"{updated} 个国家 cookies sid_tt={row.get('sid_tt')}{extra}"
    )


def ensure_authorized_login(page, url):
    """复用传入的页面确认登录状态，在启用自动登录时串行执行登录并限制失败后的重试频率。"""
    global _LAST_FAILURE, _LAST_LOGIN_STATUS
    if _origin(url) != PARTNER_HOST:
        raise LoginError("目标网址必须是 HTTPS TikTok Partner 官方站点")
    # _check_human_verification(page)
    if _signed_in(page, url):
        if _LAST_LOGIN_STATUS != "signed_in":
            log_ok("login", f"已处于登录状态 | url={_page_url(page)}")
            _LAST_LOGIN_STATUS = "signed_in"
        return
    if _is_browser_error_page(page.url):
        log_warn("nav", f"浏览器错误页，不填登录，先重开目标页 | url={_page_url(page)}")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            raise NetworkError(f"错误页重开失败: {e}") from e
        if _signed_in(page, url):
            log_ok("login", f"错误页恢复后已登录 | url={_page_url(page)}")
            _LAST_LOGIN_STATUS = "signed_in"
            return
        if _is_browser_error_page(page.url):
            raise NetworkError(f"重开后仍是浏览器错误页 | url={_page_url(page)}")
    log_warn("login", f"未登录，准备自动登录 | url={_page_url(page)}")
    _LAST_LOGIN_STATUS = "need_login"
    if page.url == "about:blank":
        log_info("nav", f"空白页，打开登录目标 {_short_url(url)}")
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        log_info("nav", f"已打开 {_page_url(page)}")
        # _check_human_verification(page)
        if _signed_in(page, url):
            log_ok("login", f"打开目标页后已登录 | url={_page_url(page)}")
            _LAST_LOGIN_STATUS = "signed_in"
            return
    # 页面跳转会保留原有的单点登录状态和返回地址。
    if _origin(page.url) == PARTNER_HOST:
        timeout = _positive_int("TIKTOK_LOGIN_TIMEOUT", 30)
        end = time.monotonic() + timeout
        log_info("login", f"当前在 Partner，等待确认登录 timeout={timeout}s | url={_page_url(page)}")
        last_log = 0.0
        while time.monotonic() < end:
            # _check_human_verification(page)
            if _signed_in(page, url):
                log_ok("login", f"已确认登录 | url={_page_url(page)}")
                _LAST_LOGIN_STATUS = "signed_in"
                return
            if _origin(page.url) == LOGIN_HOST:
                log_info("login", f"已跳到 SSO 登录页 | url={_page_url(page)}")
                break
            if _origin(page.url) != PARTNER_HOST:
                raise LoginError(f"检测到非预期跳转 | url={_page_url(page)}")
            now = time.monotonic()
            if now - last_log >= 3:
                log_info("login", f"仍在 Partner 未确认登录 | url={_page_url(page)}")
                last_log = now
            page.wait_for_timeout(250)
        else:
            raise LoginError("没有确认已登录，请检查页面跳转或登录状态")
    # _check_login_origin(page)
    if os.getenv("TIKTOK_AUTO_LOGIN_ENABLED") != "1":
        raise ManualVerificationRequired("自动登录未启用，请手动登录或设置 TIKTOK_AUTO_LOGIN_ENABLED=1")
    if not _LOCK.acquire(blocking=False):
        raise LoginError("已有登录任务正在执行")
    try:
        if _LAST_FAILURE and time.monotonic() - _LAST_FAILURE < 300:
            raise LoginError("上次登录失败，暂时停止重复尝试，请检查账号状态")
        log_info("login", f"开始自动填写登录 | url={_page_url(page)}")
        try:
            _perform_login(page, url)
        except Exception as e:
            _LAST_FAILURE = time.monotonic()
            log_error("login", f"自动登录失败: {e} | url={_page_url(page)}")
            raise
        _LAST_FAILURE = 0.0
        _LAST_LOGIN_STATUS = "signed_in"
        log_ok("login", f"已确认登录成功 | url={_page_url(page)}")
        try:
            save_plugin_settings_after_login(page, url)
        except Exception as e:
            log_warn("plugin", f"登录成功但写入插件表失败: {e}")
    finally:
        _LOCK.release()


def _perform_login(page, url):
    """提交账号凭据，按页面状态完成邮件验证码验证，并确认登录结果。"""
    _check_login_origin(page)
    username = _required("TIKTOK_USERNAME")
    password = _required("TIKTOK_PASSWORD")
    timeout = _positive_int("TIKTOK_LOGIN_TIMEOUT", 30)
    log_info("login", f"当前在 SSO 登录页 账号={username} | url={_page_url(page)}")
    if _visible(page, OTP_SELECTOR):
        raise ManualVerificationRequired("已有邮箱验证弹窗，请先人工完成或关闭后重新发起登录")
    log_info("login", "等待账号密码输入框出现")
    page.locator(USERNAME_SELECTOR).wait_for(state="visible", timeout=timeout * 1000)
    page.locator(PASSWORD_SELECTOR).wait_for(state="visible", timeout=timeout * 1000)
    log_ok("login", "账号密码输入框已出现")
    _check_login_origin(page)
    with EmailService() as mailbox:
        # 点击登录会触发验证码邮件，点击前先记录收件箱中的最大 UID。
        last_uid = mailbox.latest_uid()
        log_info("mail", f"点击登录前收件箱最大 UID={last_uid}")
        _fill_secret(page, USERNAME_SELECTOR, username)
        _fill_secret(page, PASSWORD_SELECTOR, password)
        _check_login_origin(page)
        log_info("login", "点击登录按钮")
        _element(page, LOGIN_BUTTON_SELECTOR).click(timeout=timeout * 1000)
        state = _wait_state(page, url, timeout, expect_otp=True)
        log_info("login", f"点击登录后状态={state} | url={_page_url(page)}")
        if state == "success":
            return
        _check_login_origin(page)
        _verify_mailbox(page, mailbox)
        log_info("login", "已出现邮箱验证码弹窗，等待新邮件")
        # 页面会自动发送验证码，无需点击重新发送按钮。
        code = mailbox.wait_for_code(
            last_uid,
            lambda: _check_login_origin(page),
            time.monotonic() + _positive_int("MAIL_TIMEOUT_SECONDS", 60)
        )
        log_ok("login", "已从邮箱取到验证码，准备填写")
        _check_login_origin(page)
        _verify_mailbox(page, mailbox)
        _fill_secret(page, OTP_SELECTOR, code)
        # 将点击范围限定在验证弹窗内，避免误点底层登录表单。
        modal = page.locator(VERIFY_MODAL_SELECTOR)
        verify = modal.get_by_role("button", name="登录", exact=True)
        _check_login_origin(page)
        log_info("login", "点击验证弹窗登录")
        verify.click(timeout=timeout * 1000)
        _wait_state(page, url, timeout, expect_otp=False)


# 保留旧的导入名称，遇到需要人工处理的安全验证时抛出异常。
wait_for_manual_login = ensure_authorized_login
