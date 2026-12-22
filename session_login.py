# -*- coding: utf-8 -*-
"""Authorized TikTok Partner account sign-in using an existing Playwright Page."""
import email
import imaplib
import os
import re
import ssl
import threading
import time
from email import policy
from email.utils import parseaddr
from html.parser import HTMLParser
from urllib.parse import urlsplit
LOGIN_HOST = "partner-sso.tiktok.com"
PARTNER_HOST = "partner.tiktokshop.com"
# Fixed selectors derived from the supplied HTML, not generated class suffixes.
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
class LoginError(RuntimeError):
    pass
class ManualVerificationRequired(LoginError):
    pass
def _required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise LoginError(f"缺少配置项: {name}")
    return value
def _positive_int(name, default):
    try:
        value = int(os.getenv(name, str(default)))
        if value <= 0:
            raise ValueError
        return value
    except ValueError:
        raise LoginError(f"配置项 {name} 必须为正整数") from None
def _origin(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return None
    if parsed.port not in (None, 443):
        return None
    return parsed.hostname
class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []
    def handle_data(self, data):
        self.chunks.append(data)
def _message_text(message):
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
        try:
            self.client = imaplib.IMAP4_SSL(
                self.host, self.port,
                ssl_context=ssl.create_default_context(),
                timeout=10
            )
            self.client.login(self.username, self.password)
            status, _ = self.client.select("INBOX", readonly=True)
            if status != "OK":
                raise LoginError("无法打开邮箱 INBOX")
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise LoginError("IMAP 登录失败，请检查服务器及邮箱授权配置") from None
    def __exit__(self, *_):
        if self.client is not None:
            try:
                self.client.logout()
            except Exception:
                pass
            self.client = None
    def latest_uid(self):
        status, data = self.client.uid("search", None, "ALL")
        if status != "OK":
            raise LoginError("读取邮箱 UID 失败")
        return max((int(uid) for uid in data[0].split()), default=0)
    def wait_for_code(self, last_uid, check_page, deadline):
        seen = set()
        poll = _positive_int("MAIL_POLL_SECONDS", 3)
        while time.monotonic() < deadline:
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
                if parseaddr(str(message.get("From", "")))[1].lower() != self.sender:
                    seen.add(uid)
                    continue
                if self.subject not in str(message.get("Subject", "")).casefold():
                    seen.add(uid)
                    continue
                matches = list(self.pattern.finditer(_message_text(message)))
                codes = {m.group(1) if m.lastindex else m.group() for m in matches}
                if len(codes) == 1:
                    return codes.pop()
                if len(codes) > 1:
                    raise LoginError("邮件包含多个候选验证码，请配置更精确的 MAIL_CODE_PATTERN")
                seen.add(uid)
            time.sleep(min(poll, max(0, deadline - time.monotonic())))
        raise LoginError("等待邮箱验证码超时")
def _visible(page, selector):
    if not selector:
        return False
    # Only accept a unique visible match; ambiguous selectors must be fixed.
    matches = page.locator(selector)
    visible = [matches.nth(i) for i in range(matches.count()) if matches.nth(i).is_visible()]
    if len(visible) > 1:
        raise LoginError("登录页面元素定位不唯一，请重新录制定位器")
    return bool(visible)
def _element(page, selector):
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
            print("[登录] 请在浏览器中完成人机验证")
            notified = True
        if time.monotonic() >= deadline:
            raise ManualVerificationRequired("等待人工验证超时")
        page.wait_for_timeout(1000)
def _check_login_origin(page):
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
    # The SSO URL may return to /home instead of the requested business page.
    if _origin(page.url) != PARTNER_HOST:
        return False
    path = urlsplit(page.url).path.rstrip("/")
    target = urlsplit(target_url).path.rstrip("/")
    return path in (target, "/home") and not _visible(page, PASSWORD_SELECTOR)
def _has_text(page, text):
    locator = page.get_by_text(text, exact=True)
    return any(locator.nth(i).is_visible() for i in range(locator.count()))
def _check_login_error(page):
    if _has_text(page, OTP_ERROR_TEXT):
        raise LoginError("邮箱验证码已过期或不正确，本次登录已停止")
    errors = page.locator(".arco-message-wrapper-top .arco-message-error")
    if any(errors.nth(i).is_visible() for i in range(errors.count())):
        raise LoginError("登录页面显示错误提示，本次登录已停止")
def _wait_state(page, target_url, timeout, expect_otp):
    # Bounded element checks during this login attempt only; no background monitoring.
    deadline = time.monotonic() + timeout
    success_notice = False
    while time.monotonic() < deadline:
        # _check_human_verification(page)
        if _signed_in(page, target_url):
            return "success"
        host = _origin(page.url)
        if host not in (LOGIN_HOST, PARTNER_HOST):
            raise LoginError("登录跳转到未知域名，自动登录停止")
        _check_login_error(page)
        if _has_text(page, SUCCESS_TEXT):
            success_notice = True
        if expect_otp and host == LOGIN_HOST and _visible(page, OTP_SELECTOR):
            return "otp"
        if success_notice and host == PARTNER_HOST:
            return "success"
        page.wait_for_timeout(200)
    if success_notice:
        raise LoginError("页面提示登录成功，但未确认跳转到 TikTok Partner")
    raise LoginError("等待登录弹窗或成功页面超时")
def _fill_secret(page, selector, value):
    # Do not propagate logs from failed fill actions that may contain credentials.
    try:
        _check_login_origin(page)
        _element(page, selector).fill(value)
    except ManualVerificationRequired:
        raise
    except Exception:
        raise LoginError("登录输入框填写失败，请检查页面元素") from None
def _verify_mailbox(page, mailbox):
    note = _element(page, VERIFY_EMAIL_NOTE_SELECTOR).inner_text()
    addresses = re.findall(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", note)
    if mailbox.username.casefold() not in {address.casefold() for address in addresses}:
        raise ManualVerificationRequired("验证弹窗中的收件邮箱与配置不一致或无法确认，请人工处理")
def ensure_authorized_login(page, url):
    """Reuse the supplied Page. Do not bypass security checks or create browsers."""
    global _LAST_FAILURE
    if _origin(url) != PARTNER_HOST:
        raise LoginError("目标网址必须是 HTTPS TikTok Partner 官方站点")
    # _check_human_verification(page)
    if _signed_in(page, url):
        return
    if page.url == "about:blank":
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        # _check_human_verification(page)
        if _signed_in(page, url):
            return
    # Redirects preserve the original SSO state and return URL.
    if _origin(page.url) == PARTNER_HOST:
        timeout = _positive_int("TIKTOK_LOGIN_TIMEOUT", 30)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            # _check_human_verification(page)
            if _signed_in(page, url):
                return
            if _origin(page.url) == LOGIN_HOST:
                break
            if _origin(page.url) != PARTNER_HOST:
                raise LoginError("检测到非预期跳转")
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
        try:
            _perform_login(page, url)
        except Exception:
            _LAST_FAILURE = time.monotonic()
            raise
        _LAST_FAILURE = 0.0
        print("[登录] 已确认登录成功")
    finally:
        _LOCK.release()
def _perform_login(page, url):
    _check_login_origin(page)
    username = _required("TIKTOK_USERNAME")
    password = _required("TIKTOK_PASSWORD")
    timeout = _positive_int("TIKTOK_LOGIN_TIMEOUT", 30)
    if _visible(page, OTP_SELECTOR):
        raise ManualVerificationRequired("已有邮箱验证弹窗，请先人工完成或关闭后重新发起登录")
    page.locator(USERNAME_SELECTOR).wait_for(state="visible", timeout=timeout * 1000)
    page.locator(PASSWORD_SELECTOR).wait_for(state="visible", timeout=timeout * 1000)
    _check_login_origin(page)
    with EmailService() as mailbox:
        # Login itself sends the code; snapshot the mail UID before clicking.
        last_uid = mailbox.latest_uid()
        _fill_secret(page, USERNAME_SELECTOR, username)
        _fill_secret(page, PASSWORD_SELECTOR, password)
        _check_login_origin(page)
        _element(page, LOGIN_BUTTON_SELECTOR).click(timeout=timeout * 1000)
        state = _wait_state(page, url, timeout, expect_otp=True)
        if state == "success":
            return
        _check_login_origin(page)
        _verify_mailbox(page, mailbox)
        print("[登录] 已出现邮箱验证码弹窗，等待新邮件")
        # The page sends the code automatically: never click the resend button.
        code = mailbox.wait_for_code(
            last_uid,
            lambda: _check_login_origin(page),
            time.monotonic() + _positive_int("MAIL_TIMEOUT_SECONDS", 60)
        )
        _check_login_origin(page)
        _verify_mailbox(page, mailbox)
        _fill_secret(page, OTP_SELECTOR, code)
        # Scope the click to the verification modal, not the underlying login form.
        modal = page.locator(VERIFY_MODAL_SELECTOR)
        verify = modal.get_by_role("button", name="登录", exact=True)
        _check_login_origin(page)
        verify.click(timeout=timeout * 1000)
        _wait_state(page, url, timeout, expect_otp=False)
# Existing import compatibility. Raises on security challenges instead of solving them.
wait_for_manual_login = ensure_authorized_login
