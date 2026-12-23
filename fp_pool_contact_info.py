# -*- coding: utf-8 -*-
import time
import os
import sys
import random
import io
import subprocess
import traceback
import socket
import shutil
from pathlib import Path
import ctypes
import psutil
import gc
import signal
import pymysql
import requests
from pymysql.cursors import DictCursor
from patchright.sync_api import sync_playwright
from PIL import Image
import numpy as np
from captcha_recognizer.slider import Slider
from session_login import LoginError, NetworkError, _is_browser_error_page, wait_for_manual_login


def _env(name, default=""):
    value = os.getenv(name)
    if value is None or not str(value).strip():
        return default
    return str(value).strip()


def _env_int(name, default):
    value = _env(name, "")
    if not value:
        return default
    return int(value)


def _env_bool(name, default=False):
    value = os.getenv(name)
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


TABLE_CACHE_FP = _env("TABLE_CACHE_FP", "cache_fp_pool")
HEADLESS = _env_bool("HEADLESS", True)
PROXY = _env("PROXY", "http://127.0.0.1:7890") or None
BROWSER_PORT = _env_int("BROWSER_PORT", _env_int("PORT", 9336))
HTTP_PROXIES = {"http": PROXY, "https": PROXY} if PROXY else None
ONLINE_DB = {
    "host": _env("DB_HOST", "rm-7xvni6y47225yc3q2go.mysql.rds.aliyuncs.com"),
    "port": _env_int("DB_PORT", 3306),
    "user": _env("DB_USER", "crm_user"),
    "password": _env("DB_PASSWORD", "EEsGVsCkWFhKa8S"),
    "charset": _env("DB_CHARSET", "utf8mb4"),
    "database": _env("DB_NAME", "python-data-crawl"),
}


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


_CONSOLE_NOISE = (
    "blocked by cors policy",
    "failed to load resource",
    "content security policy directive",
    "upgrade-insecure-requests",
    "mon-va.byteoversea.com",
    "mon.tiktokv.com",
    "monitor_browser/collect",
    "err_failed",
    "err_blocked_by_client",
    "err_blocked_by_response",
    "preflight request",
)


def _is_console_noise(text):
    lower = str(text or "").lower()
    return any(item in lower for item in _CONSOLE_NOISE)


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


def _cookie_value_log(cookie):
    value = str((cookie or {}).get("value") or "")
    domain = (cookie or {}).get("domain") or ""
    return f"domain={domain} len={len(value)} value={value}"


# ========== 路径处理 ==========
def get_base_dir() -> Path:
    if getattr(sys, 'frozen', False):
        base_dir = Path(sys.executable).parent.resolve()
    else:
        base_dir = Path(__file__).parent.resolve()
    return base_dir


def get_profile_dir() -> Path:
    return get_base_dir() / "chromium_profile"


def get_browsers_dir() -> Path:
    return get_base_dir() / "browsers"


os.environ["PATCHRIGHT_BROWSERS_PATH"] = str(get_browsers_dir())
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(get_browsers_dir())


def get_memory_usage():
    process = psutil.Process(os.getpid())
    return process.memory_info().rss / 1024 / 1024


def ensure_browser_installed():
    browsers_dir = get_browsers_dir()
    browsers_dir.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "patchright", "show-installation"],
            capture_output=True, text=True, timeout=30,
            env=os.environ.copy()
        )
        if result.returncode == 0 and "chromium" in result.stdout.lower():
            if _get_chromium_path() is not None:
                log_ok("browser", "Chromium 已就绪")
                return True
    except Exception:
        pass

    log_warn("browser", "未检测到 Chromium，开始安装（可能需要几分钟）")
    try:
        subprocess.run(
            [sys.executable, "-m", "patchright", "install", "chromium"],
            check=True, capture_output=False,
            env=os.environ.copy()
        )
        if _get_chromium_path() is not None:
            log_ok("browser", "Chromium 安装完成")
            return True
        else:
            log_error("browser", "安装完成但未找到 chrome.exe，请检查 browsers 目录")
            return False
    except subprocess.CalledProcessError as e:
        log_error("browser", f"Chromium 安装失败: {e}")
        return False


def _get_chromium_path():
    browsers_dir = get_browsers_dir()
    if browsers_dir.exists():
        for root, dirs, files in os.walk(browsers_dir):
            for f in files:
                if f == "chrome" or f == "chrome.exe":
                    path = Path(root) / f
                    if path.exists():
                        return str(path)

    try:
        result = subprocess.run(
            [sys.executable, "-m", "patchright", "show-installation"],
            capture_output=True, text=True, timeout=10,
            env=os.environ.copy()
        )
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if "chromium:" in line.lower():
                    parts = line.split(':', 1)
                    if len(parts) == 2:
                        path = parts[1].strip()
                        if path and Path(path).exists():
                            return path
    except Exception:
        pass
    return shutil.which('chromium') or shutil.which('chrome')


class CaptchaHandler:
    def __init__(self):
        self.last_image_width_ratio = 1.0
        self.recognizer = Slider()

    def wait_for_captcha_ready(self, page, timeout=15):
        try:
            log_info("captcha", f"等待验证码图片出现 | url={_page_url(page)}")
            page.wait_for_selector('#captcha-verify-image', timeout=timeout * 1000)
            loading = '.captcha_verify_message .msg:has-text("Loading")'
            if page.query_selector(loading):
                log_info("captcha", "验证码仍在 Loading，继续等待")
                page.wait_for_selector(loading, state='hidden', timeout=timeout * 1000)
            log_ok("captcha", "验证码图片已就绪")
            return True
        except Exception as e:
            log_error("captcha", f"等待验证码就绪失败: {e} | url={_page_url(page)}")
            return False

    def get_slider_distance(self, page):
        try:
            # 等待验证码加载完成
            if not self.wait_for_captcha_ready(page):
                return None
            # 获取验证码背景图片
            captcha_img = page.query_selector('#captcha-verify-image')
            if not captcha_img:
                log_warn("captcha", "未找到 #captcha-verify-image")
                return None
            # 获取背景图片的位置及尺寸
            box = captcha_img.bounding_box()
            if not box:
                log_warn("captcha", "验证码图片没有可点击区域")
                return None
            log_info("captcha", f"截取验证码图 {box['width']:.0f}x{box['height']:.0f}")
            # 截图并计算图片缩放比例
            img_bytes = captcha_img.screenshot()
            original_img = Image.open(io.BytesIO(img_bytes))
            original_width = original_img.size[0]
            self.last_image_width_ratio = box['width'] / original_width
            # 获取滑块拼图元素
            slide_img = page.query_selector('.captcha_verify_img_slide')
            if not slide_img:
                log_warn("captcha", "未找到滑块拼图 .captcha_verify_img_slide")
                return None
            slide_box = slide_img.bounding_box()
            if not slide_box:
                log_warn("captcha", "滑块拼图没有可点击区域")
                return None
            # 计算滑块所在的纵向区域
            # 计算滑块拼图距离背景图片顶部的相对距离。
            offset_top = slide_box['y'] - box['y']
            slide_height = slide_box['height']
            track_height = int(slide_height) if slide_height > 0 else 68
            # 计算图片裁剪范围
            top = max(0, int(offset_top))
            bottom = min(original_img.size[1], top + track_height)
            if bottom <= top:
                log_warn("captcha", f"滑块轨道裁剪无效 top={top} bottom={bottom}")
                return None
            # crop((左边界, 上边界, 右边界, 下边界))
            track_region = (0, top, original_width, bottom)
            track_img = original_img.crop(track_region)
            # 理解成黑盒子，通过图像识别器可以识别出目标位置以及识别置信度
            track_array = np.array(track_img)
            box_rect, confidence = self.recognizer.identify(source=track_array, show=False)

            del original_img, track_img, track_array
            gc.collect()
            if box_rect and len(box_rect) == 4:
                log_ok(
                    "captcha",
                    f"缺口识别成功 x={box_rect[0]} 置信度={confidence} "
                    f"缩放={self.last_image_width_ratio:.3f}"
                )
                return box_rect[0]
            log_warn("captcha", f"缺口识别无结果 置信度={confidence}")
            return None
        except Exception as e:
            log_error("captcha", f"识别滑块缺口失败: {e}")
            return None


class TikTokShopCreatorExtractor:
    failed = 0

    def __init__(self, headless=False, max_retry=20, distance_offset=-6, proxy=None, browser_port=9337):
        self.headless = headless
        self.max_retry = max_retry
        self.distance_offset = distance_offset
        self.proxy = proxy
        self.browser_port = browser_port
        self.captcha = CaptchaHandler()
        self.profile_dir = get_profile_dir()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.mysql_fish = MysqlUtil(ONLINE_DB)

        self.browser = None
        self.playwright = None
        self._context = None
        self._page = None
        self.browser_process = None
        self._watched_pages = set()
        log_info(
            "browser",
            f"采集器已创建 | headless={self.headless} port={self.browser_port} "
            f"proxy={self.proxy or '无'} profile={self.profile_dir}"
        )

    # ---------- 强制清理占用端口的进程 ----------
    def _kill_process_on_port(self, port):
        """使用系统命令杀死占用指定端口的进程（跨平台）"""
        try:
            if sys.platform == 'win32':
                # Windows: netstat -ano | findstr :port
                result = subprocess.run(
                    ['netstat', '-ano'],
                    capture_output=True, text=True
                )
                lines = result.stdout.splitlines()
                pids = set()
                for line in lines:
                    if f':{port}' in line and 'LISTENING' in line:
                        parts = line.split()
                        # 最后一项是 PID
                        pid = parts[-1]
                        if pid.isdigit():
                            pids.add(int(pid))
                for pid in pids:
                    try:
                        subprocess.run(['taskkill', '/F', '/PID', str(pid)], check=False)
                        log_info("port", f"已释放端口 {port}，结束进程 PID={pid}")
                    except:
                        pass
            else:
                # Linux/Mac: lsof -i :port -t
                result = subprocess.run(
                    ['lsof', '-i', f':{port}', '-t'],
                    capture_output=True, text=True
                )
                pids = result.stdout.strip().split()
                for pid in pids:
                    try:
                        os.kill(int(pid), signal.SIGKILL)
                        log_info("port", f"已释放端口 {port}，结束进程 PID={pid}")
                    except:
                        pass
        except Exception as e:
            log_error("port", f"清理端口失败: {e}")

    def _attach_page_watchers(self, page):
        page_id = id(page)
        if page_id in self._watched_pages:
            return
        self._watched_pages.add(page_id)

        def on_nav(frame):
            try:
                if frame != page.main_frame:
                    return
                log_info("nav", f"页面跳转 {_page_url(page)}")
            except Exception:
                pass

        def on_load(*_args):
            log_info("page", f"load 完成 {_page_url(page)}")

        def on_crash(*_args):
            log_error("page", "页面崩溃")

        def on_pageerror(exc):
            text = str(exc)
            if _is_console_noise(text):
                return
            log_error("js", text[:300])

        def on_console(msg):
            try:
                if msg.type != "error":
                    return
                text = str(msg.text)
                if _is_console_noise(text):
                    return
                log_warn("console", f"{msg.type}: {text[:220]}")
            except Exception:
                pass

        def on_request_failed(request):
            try:
                if request.resource_type != "document":
                    return
                failure = ""
                try:
                    failure = request.failure or ""
                except Exception:
                    pass
                log_warn("net", f"失败 {request.method} {_short_url(request.url)} {failure}")
            except Exception:
                pass

        page.on("framenavigated", on_nav)
        page.on("load", on_load)
        page.on("crash", on_crash)
        page.on("pageerror", on_pageerror)
        page.on("console", on_console)
        page.on("requestfailed", on_request_failed)
        log_info("browser", f"已挂载页面监听 | url={_page_url(page)}")

    # ---------- 启动浏览器（先清理端口） ----------
    def _launch_browser(self):
        # 确保端口空闲
        log_info(
            "browser",
            f"准备启动 Chromium | headless={self.headless} port={self.browser_port} "
            f"proxy={self.proxy or '无'}"
        )
        self._kill_process_on_port(self.browser_port)
        time.sleep(1)  # 等待进程完全终止

        chrome_path = _get_chromium_path()
        if not chrome_path:
            if not ensure_browser_installed():
                raise RuntimeError("找不到 Chromium 可执行文件")
            chrome_path = _get_chromium_path()
            if not chrome_path:
                raise RuntimeError("安装后仍无法定位 Chromium")
        log_info("browser", f"chrome={chrome_path}")
        log_info("browser", f"user-data-dir={self.profile_dir}")

        cmd = [
            chrome_path,
            f'--remote-debugging-port={self.browser_port}',
            f'--user-data-dir={str(self.profile_dir)}',
            '--no-first-run',
            '--no-default-browser-check',
            '--disable-blink-features=AutomationControlled',
            '--disable-setuid-sandbox',
            '--disable-gpu-sandbox',
            '--disable-gpu',
            '--disable-dev-shm-usage',
            '--js-flags=--max-old-space-size=1024',
            '--memory-pressure-off',
            '--disable-background-timer-throttling',
            '--disable-backgrounding-occluded-windows',
            '--disable-renderer-backgrounding',
            '--disable-features=TranslateUI,BlinkGenPropertyTrees',
            '--disable-ipc-flooding-protection',
            '--disable-hang-monitor',
            '--disable-prompt-on-repost',
            '--disable-client-side-phishing-detection',
            '--disable-component-extensions-with-background-pages',
            '--disable-default-apps',
            '--disable-extensions',
            '--disable-plugins',
            '--disable-translate',
            '--disable-sync',
            '--disable-background-networking',
        ]
        # ===== 添加代理支持 =====
        if self.proxy:
            # proxy 应为字符串，如 'http://192.168.110.54:9962'
            cmd.append(f'--proxy-server={self.proxy}')

        if self.headless:
            cmd.append('--headless=new')
            log_info("browser", "HEADLESS=1，不弹窗口，动作只打日志")
        else:
            cmd.append('--new-window')
            cmd.append('--start-maximized')
            log_info("browser", "有界面模式，将弹出 Chromium 窗口")
        creationflags = 0
        if sys.platform == 'win32':
            # DETACHED_PROCESS 在有界面模式下经常不弹窗口，看起来像没启动
            if self.headless:
                creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                creationflags = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            creationflags = 0

        self.browser_process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags
        )
        log_info("browser", f"Chromium 进程已拉起 PID={self.browser_process.pid}，等待端口 {self.browser_port}")
        # 等待端口可用
        timeout = 30
        start = time.time()
        while time.time() - start < timeout:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            result = sock.connect_ex(('127.0.0.1', self.browser_port))
            if result == 0:
                sock.close()
                log_ok("browser", f"调试端口 {self.browser_port} 已就绪")
                return True
            sock.close()
            time.sleep(0.5)
        log_error("browser", f"等待端口 {self.browser_port} 超时 {timeout}s")
        return False

    def _connect_to_browser(self, quiet=False):
        if self.playwright is None:
            self.playwright = sync_playwright().start()
        try:
            self.browser = self.playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{self.browser_port}')
            log_ok("browser", f"CDP 已连接 127.0.0.1:{self.browser_port}")
            return True
        except Exception as e:
            if not quiet:
                log_error("browser", f"CDP 连接失败 {self.browser_port}: {e}")
            return False

    def _ensure_browser_and_page(self):
        if self.browser and self.browser.is_connected():
            contexts = self.browser.contexts
            if contexts:
                context = contexts[0]
            else:
                log_info("browser", "当前没有 context，正在新建")
                context = self.browser.new_context()
            if context.pages:
                page = context.pages[0]
            else:
                log_info("browser", "当前没有 page，正在新建")
                page = context.new_page()
            self._context = context
            self._page = page
            self._attach_page_watchers(page)
            return page

        if not self._connect_to_browser(quiet=True):
            log_info("browser", f"端口 {self.browser_port} 空闲，正在启动 Chromium")
            if not self._launch_browser():
                raise RuntimeError("无法启动浏览器")
            time.sleep(2)
            if not self._connect_to_browser():
                raise RuntimeError("无法连接浏览器")
        return self._ensure_browser_and_page()

    def get_target_cookies(self, page):
        try:
            cookies = page.context.cookies() or []
        except Exception as e:
            log_warn("cookie", f"读取 Cookie 失败: {e}")
            return []
        found = [c for c in cookies if c.get("name") == "s_v_web_id" and c.get("value")]
        found.sort(key=lambda c: ("tiktokshop" not in str(c.get("domain") or ""), str(c.get("domain") or "")))
        return found

    def get_target_cookie(self, page):
        found = self.get_target_cookies(page)
        return found[0] if found else None

    def get_fp(self, target_cookie):
        fp = target_cookie.get('value')
        log_ok("cookie", f"已获取 s_v_web_id = {fp}")
        return fp

    def delete_fp(self, page, target_cookie=None):
        cookies = [target_cookie] if target_cookie else self.get_target_cookies(page)
        cookies = [c for c in cookies if c]
        if not cookies:
            log_warn("cookie", "未找到 s_v_web_id")
            return False
        domains = ",".join(sorted({str(c.get("domain") or "") for c in cookies}))
        try:
            page.context.clear_cookies(name="s_v_web_id")
        except Exception as e:
            log_warn("cookie", f"clear_cookies 失败，改用过期写入: {e}")
            for item in cookies:
                page.context.add_cookies([{
                    "name": "s_v_web_id",
                    "value": "",
                    "domain": item.get("domain") or ".tiktok.com",
                    "path": item.get("path") or "/",
                    "expires": 0,
                }])
        left = self.get_target_cookies(page)
        if left:
            log_warn(
                "cookie",
                f"清除后仍有 s_v_web_id {_cookie_value_log(left[0])}"
            )
            return False
        log_ok("cookie", f"已清除 s_v_web_id（{len(cookies)} 条，domain={domains}）")
        return True

    def _save_fp_to_db(self, fp):
        if not fp:
            return
        sql = f"""
            INSERT INTO {TABLE_CACHE_FP} (fp, region, status)
            VALUES (%s, 'TH', 1)
            ON DUPLICATE KEY UPDATE region = 'TH', status = 1, update_time = NOW()
        """
        try:
            self.mysql_fish.execute(sql, (fp,))
            log_ok("fp", f"已直接写入表 {TABLE_CACHE_FP}  fp={fp}")
        except Exception as e:
            log_error("fp",f"写入表 {TABLE_CACHE_FP}失败  fp={fp}")
            # try:
            #     requests.post(
            #         "https://datacrawl.domehappy.com/plugin_search_keyword/save_fp_active",
            #         json={'fp': fp, 'region': 'TH'},
            #         proxies=HTTP_PROXIES,
            #         timeout=60,
            #     )
            #     log_ok("fp", f"已通过接口兜底的方式写入表 {TABLE_CACHE_FP}  fp={fp}")
            # except Exception as e:
            #     log_error("fp", f"接口兜底写入失败: {e}")

    @staticmethod
    def generate_human_track(distance, target_duration=1.6):
        # 处理特殊距离
        if distance <= 0:
            return []
        if distance < 5:
            return [(distance, 0, 0.02)]
        # 计算计划移动多少步
        steps = max(25, min(60, int(distance / random.uniform(2.2, 3.5))))
        # 计算时间间隔
        total_time = target_duration + random.uniform(-0.2, 0.6)
        base_interval = total_time / steps
        # 划分移动阶段
        accel_ratio = random.uniform(0.25, 0.4)
        decel_ratio = random.uniform(0.3, 0.45)
        accel_end = int(steps * accel_ratio)
        decel_start = int(steps * (1 - decel_ratio))
        if decel_start <= accel_end:
            decel_start = accel_end + 1
        # 初始化轨迹
        track = []
        current = 0
        # 循环生成每一步数据
        for i in range(1, steps + 1):
            if i <= accel_end:
                progress = i / accel_end
                step = 1.5 + 6.0 * (progress ** 1.2)
            elif i >= decel_start:
                progress = (i - decel_start) / (steps - decel_start)
                step = 6.5 * (1 - progress ** 1.5) + 0.8
            else:
                step = random.uniform(4.0, 6.2)
            step = max(0.8, min(8.0, step))
            if random.random() < 0.08 and i > 5 and i < steps - 5:
                back = random.uniform(3.0, 7.0)
                track.append((-round(back, 2), round(random.uniform(-2, 2), 2),
                              base_interval * random.uniform(0.8, 1.3)))
                current -= back
                continue
            current += step
            if current > distance:
                step -= (current - distance)
                current = distance
            y_jitter = random.uniform(-3.5 * min(1.0, step / 7.0), 3.5 * min(1.0, step / 7.0))
            interval = base_interval * random.uniform(0.7, 1.5)
            # 将本次移动加入列表
            track.append((round(step, 2), round(y_jitter, 2), interval))
            # 判断是否已经到达了目标
            if current >= distance:
                break
        # 检查累计距离
        total_x = sum(s[0] for s in track)
        if abs(total_x - distance) > 0.8:
            track.append((round(distance - total_x, 2), 0, base_interval * 0.4))
        return track

    def drag_slider(self, page, distance):
        drag_el = None
        # 查找滑块拖动按钮
        for sel in [".secsdk-captcha-drag-icon", "#secsdk-captcha-drag-wrapper", ".react-draggable"]:
            el = page.query_selector(sel)
            if el and el.bounding_box() and el.bounding_box()['width'] > 0:
                drag_el = el
                break
        if not drag_el:
            log_warn("captcha", f"未找到滑块拖动按钮 | url={_page_url(page)}")
            return False
        # 计算按钮的中心位置
        box = drag_el.bounding_box()
        start_x = box['x'] + box['width'] / 2
        start_y = box['y'] + box['height'] / 2
        # 生成移动轨迹
        track = self.generate_human_track(distance)
        if not track:
            track = [(distance, 0, 0.02)]
        log_info(
            "captcha",
            f"开始拖滑块 {distance:.1f}px 起点=({start_x:.0f},{start_y:.0f}) 轨迹{len(track)}步"
        )
        # 将鼠标移动到按钮位置
        page.mouse.move(start_x, start_y)
        time.sleep(random.uniform(0.1, 0.3))
        # 鼠标在起始位置附近进行几次小范围移动。
        for _ in range(random.randint(2, 4)):
            page.mouse.move(start_x + random.uniform(-2, 2), start_y + random.uniform(-2, 2))
            time.sleep(0.01)
        # 重新回到按钮中心
        page.mouse.move(start_x, start_y)
        time.sleep(0.1)
        # 按下鼠标
        page.mouse.down()
        time.sleep(0.05)
        # 按照轨迹执行拖动
        cur_x, cur_y = start_x, start_y
        for dx, dy, interval in track:
            cur_x += dx
            cur_y += dy
            page.mouse.move(cur_x, cur_y, steps=1)
            time.sleep(interval)
        time.sleep(0.1)
        # 松开鼠标
        page.mouse.up()
        log_ok("captcha", f"滑块已松开 | url={_page_url(page)}")
        return True

    @staticmethod
    def _captcha_state(page):
        try:
            return page.evaluate('''() => {
                const img = document.getElementById('captcha-verify-image');
                const box = document.querySelector('.captcha_verify_container');
                const text = (document.body && document.body.innerText) || '';
                const hasText = text.includes('Verify to continue:')
                    || text.includes('验证后继续')
                    || text.includes('验证以继续');
                return {
                    hasImg: !!(img),
                    imgReady: !!(img && img.complete && img.naturalWidth > 0),
                    hasBox: !!(box),
                    hasText: hasText,
                    title: document.title || ''
                };
            }''') or {}
        except Exception as e:
            log_warn("captcha", f"读取验证码状态失败: {e}")
            return {}

    @staticmethod
    def is_captcha_success(page):
        try:
            if page.query_selector('.captcha_verify_message-success') and page.query_selector(
                    '.captcha_verify_message-success').is_visible():
                return True
            if not page.query_selector('.captcha_verify_container'):
                return True
        except:
            pass
        return False

    @classmethod
    def refresh_captcha(cls, page):
        try:
            has_image = page.query_selector('#captcha-verify-image')
            has_box = page.query_selector('.captcha_verify_container')
            if not has_image and not has_box:
                log_warn("captcha", "当前没有滑块验证码，跳过刷新")
                return False
            refresh_btn = page.query_selector('a.secsdk_captcha_refresh')
            if refresh_btn:
                log_info("captcha", "点击验证码刷新按钮")
                refresh_btn.click(force=True)
            else:
                clicked = page.evaluate('''() => {
                    const el = document.querySelector(".secsdk_captcha_refresh");
                    if (!el) return false;
                    el.click();
                    return true;
                }''')
                if not clicked:
                    log_warn("captcha", "未找到验证码刷新按钮")
                    cls.failed += 1
                    return False
            page.wait_for_selector('#captcha-verify-image', state='visible', timeout=10000)
            page.wait_for_function('''() => {
                   const img = document.getElementById('captcha-verify-image');
                   return img && img.complete && img.naturalWidth > 0;
               }''', timeout=10000)
            log_ok("captcha", "验证码图片已加载")
            time.sleep(0.5)
            cls.failed = 0
            return True
        except Exception as e:
            log_error("captcha", f"刷新验证码失败: {e}")
            cls.failed += 1
            return False

    @staticmethod
    def _open_business_page_if_blank(page, url):
        current_url = (page.url or "").rstrip("/")
        if current_url in ("", "about:blank", "chrome://new-tab-page") or _is_browser_error_page(current_url):
            log_info("nav", f"空白/错误页，打开 {_short_url(url)}")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=16000)
                log_info("nav", f"已打开 {_page_url(page)}")
            except Exception as e:
                log_warn("nav", f"打开目标页失败: {e} | url={_page_url(page)}")

    def _ensure_login(self, page, url):
        try:
            wait_for_manual_login(page, url)
            return True
        except NetworkError as e:
            log_warn("nav", f"网络中断，跳过登录: {e}")
            return False
        except LoginError as e:
            log_warn("login", f"登录未完成，稍后重试: {e}")
            return False

    def _recover_network(self, failed, reason):
        log_warn("recover", f"{reason} | 连续 {failed} 次")
        time.sleep(3)
        if failed % 2 == 0:
            log_warn("recover", "网络连续失败，重启浏览器")
            self.restart_browser()

    def _logout_partner_account(self, page):
        logout = page.locator('[starling-key="menu_user_log_out"]').first
        try:
            def logout_visible():
                return logout.count() > 0 and logout.is_visible()

            if not logout_visible():
                for sel in (
                        'button[data-tid="m4b_dropdown_button"]',
                        'button[data-uid^="headeruserinfo:dropdown.button"]',
                        '[class*="userInfoDropdownButton"]',
                        '[starling-key="profile_userinfo_partner_name"]',
                        ".arco-avatar",
                        "header .arco-avatar",
                        'header [class*="avatar"]',
                        "header img",
                        '[class*="userAvatar"]',
                        '[class*="UserAvatar"]',
                        '[class*="headerRight"] [class*="user"]',
                        '[class*="userInfo"]:not([class*="MenuItem"]):not([class*="userInfoMenu"])',
                ):
                    trigger = page.locator(sel).first
                    if trigger.count() == 0 or not trigger.is_visible():
                        continue
                    log_info("login", f"尝试展开用户菜单 {sel}")
                    trigger.click(timeout=3000)
                    page.wait_for_timeout(500)
                    if logout_visible():
                        log_ok("login", "用户菜单已展开，看到登出")
                        break

            if logout_visible():
                log_info("login", "点击登出")
                logout.click()
                log_ok("login", f"已点击登出 | url={_page_url(page)}")
                page.wait_for_timeout(2000)
                return

            text_logout = page.get_by_text("登出", exact=True).first
            if text_logout.count() > 0 and text_logout.is_visible():
                text_logout.click()
                log_ok("login", "已点击登出")
                page.wait_for_timeout(2000)
                return

            clicked = page.evaluate('''() => {
                const el = document.querySelector('[starling-key="menu_user_log_out"]');
                if (!el) return false;
                el.click();
                return true;
            }''')
            if clicked:
                log_ok("login", "已通过脚本点击登出")
                page.wait_for_timeout(2000)
                return

            log_error("login", "未找到可见的登出入口，请确认右上角用户菜单是否展开")
        except Exception as e:
            log_error("login", f"退出登录失败: {e}")

    def _recover_wait_page_load(self, page, failed, reason):
        # 先判 5 的倍数再判 3，避免 15、30 次只删 Cookie 不重启
        if failed % 5 == 0:
            log_warn("recover", f"{reason} | 连续 {failed} 次，准备重启浏览器")
            self.restart_browser()
            return
        if failed % 3 == 0:
            cookie = self.get_target_cookie(page)
            if cookie:
                log_warn("recover", f"{reason} | 连续 {failed} 次，清除 Cookie s_v_web_id")
                self.delete_fp(page, target_cookie=cookie)
            else:
                log_warn("recover", f"{reason} | 连续 {failed} 次，未找到 Cookie s_v_web_id")

    def wait_page_load(self, url):
        failed = 0
        while True:

            # 每次循环都获取最新的有效页面
            page = self._ensure_browser_and_page()
            self._open_business_page_if_blank(page, url)
            if _is_browser_error_page(page.url):
                failed += 1
                self._recover_network(failed, "仍在浏览器错误页")
                continue
            if not self._ensure_login(page, url):
                failed += 1
                self._recover_network(failed, "登录检查失败")
                continue
            try:
                state = self._captcha_state(page)
                has_captcha = bool(state.get("hasImg") or state.get("hasBox") or state.get("hasText"))
                if has_captcha:
                    log_info(
                        "captcha",
                        f"已检测到滑块 img={state.get('hasImg')} ready={state.get('imgReady')} "
                        f"box={state.get('hasBox')} text={state.get('hasText')} | url={_page_url(page)}"
                    )
                    try:
                        if state.get("imgReady"):
                            log_ok("captcha", "验证码图片已加载，开始识别")
                            return page  # 成功返回
                        else:
                            log_warn("captcha", "滑块已出现，但验证码图片还没加载完")
                            if not self.refresh_captcha(page):
                                failed += 1
                                self._recover_wait_page_load(
                                    page, failed, "滑块验证码已出现，但验证码图片加载失败"
                                )
                            time.sleep(2)
                    except Exception as e:
                        log_error("captcha", str(e))
                        failed += 1
                        self._recover_wait_page_load(
                            page, failed, "滑块验证码已出现，但验证码图片加载失败"
                        )
                        continue
                else:
                    try:
                        cookie = self.get_target_cookie(page)
                        if cookie:
                            log_info(
                                "cookie",
                                f"未见滑块，先删 s_v_web_id {_cookie_value_log(cookie)}"
                            )
                            self.delete_fp(page, cookie)
                        else:
                            log_info("cookie", "未见滑块，当前没有 s_v_web_id")
                        log_info(
                            "nav",
                            f"未见滑块 title={state.get('title') or '-'} | url={_page_url(page)}，刷新创作者页"
                        )
                        page.goto(url, wait_until="domcontentloaded", timeout=16000)
                        log_info("nav", f"刷新完成 {_page_url(page)}")
                    except Exception as e:
                        failed += 1
                        log_warn("nav", f"刷新创作者页失败: {e}")
                        err = str(e)
                        if "ERR_CONNECTION" in err or "Timeout" in err or _is_browser_error_page(page.url):
                            self._recover_network(failed, "刷新创作者页网络失败")
                        else:
                            self._recover_wait_page_load(
                                page, failed, "页面仍未出现滑块验证码"
                            )
                        continue
            except Exception as e:
                log_error("page", f"wait_page_load 异常: {e} | url={_page_url(page)}")
                time.sleep(2)
                self.restart_browser()
                # 继续循环，重新获取 page
                continue

    # -------------- 核心提取（含错误检测与稳健恢复） --------------
    #     库存不足
    #        → extract_from_url(创作者页)
    #        → 确保浏览器和页面存在
    #        → 循环：
    #             处理 5005 错误
    #             清掉旧 fp
    #             等到验证码图出来
    #             识别缺口 → 拖滑块
    #             成功则把s_v_web_id写入数据库
    #             满 10+ 个就停
    #        → 关掉这一轮page / context
    # -------------- 核心提取（含错误检测与稳健恢复） --------------
    def _extract_single_url(self, page, url):
        need_clear_fp = True
        success = 0
        error_5005_hits = 0
        log_info("task", f"开始采集 | headless={self.headless} url={_short_url(url)}")
        self._open_business_page_if_blank(page, url)
        # 如果登录过期自动登录自动验证码进行验证
        self._ensure_login(page, url)
        try:
            log_info("nav", f"打开创作者页 {_short_url(url)}")
            page.goto(url, wait_until="domcontentloaded", timeout=16000)
            log_info("nav", f"创作者页已打开 {_page_url(page)}")
        except Exception as e:
            log_warn("nav", f"打开创作者页超时或失败: {e} | url={_page_url(page)}")
        while True:
            page = self._ensure_browser_and_page()
            self._open_business_page_if_blank(page, url)
            if _is_browser_error_page(page.url):
                log_warn("nav", f"循环中遇到浏览器错误页，等待重试 | url={_page_url(page)}")
                time.sleep(3)
                continue
            # 如果登录过期自动登录自动验证码进行验证
            if not self._ensure_login(page, url):
                time.sleep(3)
                continue
            # 检测页面错误
            try:
                error_locator = page.locator('text="An unexpected error occurred. Please try again.[5005]"')
                if error_locator.count() > 0:
                    error_5005_hits += 1
                    log_warn("page", f"检测到站点错误 [5005] ({error_5005_hits}/10)")
                    if error_5005_hits >= 10:
                        log_warn("page", "[5005] 连续 10 次仍未消除，准备退出登录")
                        self._logout_partner_account(page)
                        error_5005_hits = 0
                        time.sleep(10)
                        continue
                    for attempt in range(3):
                        try:
                            log_info("page", f"[5005] 重启浏览器 ({attempt + 1}/3)")
                            self.restart_browser()
                            page = self._ensure_browser_and_page()
                            self._open_business_page_if_blank(page, url)
                            # 等待几秒后检查错误是否消失
                            time.sleep(3)
                            if page.locator(
                                    'text="An unexpected error occurred. Please try again.[5005]"').count() == 0:
                                log_ok("page", "重启完成，[5005] 已消失")
                                error_5005_hits = 0
                                break
                            else:
                                log_warn("page", f"[5005] 仍在，继续重启 ({attempt + 1}/3)")
                        except Exception as e:
                            log_error("page", f"第 {attempt + 1} 次重启失败: {e}")
                            time.sleep(2)
                    else:
                        log_warn("page", "[5005] 连续重启 3 次仍未消除，准备退出登录")
                        time.sleep(10)
                        continue
                    # 重置状态
                    need_clear_fp = True
                    continue
                error_5005_hits = 0
            except Exception as e:
                # 若检查出错，可能页面崩溃，也尝试重启
                log_error("page", f"检测 [5005] 时异常，准备重启: {e}")
                try:
                    self.restart_browser()
                    page = self._ensure_browser_and_page()
                    self._open_business_page_if_blank(page, url)
                except:
                    pass
                need_clear_fp = True
                continue

            if need_clear_fp:
                need_clear_fp = False
                cookie = self.get_target_cookie(page)
                if cookie:
                    log_info(
                        "cookie",
                        f"采集前清除旧 fp {_cookie_value_log(cookie)}"
                    )
                    self.delete_fp(page, target_cookie=cookie)
                else:
                    log_info("cookie", "采集前未找到 s_v_web_id")
            log_info("task", f"等待滑块验证码 | 已采集 {success} 条")
            page = self.wait_page_load(url)
            distance_raw = self.captcha.get_slider_distance(page)
            if distance_raw is None:
                if not self.refresh_captcha(page):
                    log_warn("captcha", "刷新失败，重启浏览器")
                    self.restart_browser()
                    page = self._ensure_browser_and_page()
                need_clear_fp = True
                log_warn("captcha", "未识别到缺口距离，刷新验证码")
            else:
                css_distance = distance_raw * self.captcha.last_image_width_ratio
                final_distance = css_distance + self.distance_offset
                log_info("captcha",
                         f"滑动距离 {final_distance:.2f}px (识别={distance_raw} 偏移={self.distance_offset})")
                time.sleep(1.2)
                dragged = self.drag_slider(page, final_distance)
                if not dragged:
                    log_warn("captcha", "滑块拖动未执行")
                log_info("captcha", "等待滑块验证结果")
                for check_i in range(8):
                    time.sleep(0.5)
                    if self.is_captcha_success(page):
                        log_ok("captcha", "滑块验证通过")
                        cookie = self.get_target_cookie(page)
                        if cookie:
                            fp = self.get_fp(cookie)
                            self._save_fp_to_db(fp)

                            success += 1
                            log_ok("task", f"本轮已采集 {success} 条")
                            need_clear_fp = True
                            break
                        log_warn("captcha", "验证通过但没拿到 s_v_web_id")
                    elif check_i == 7:
                        log_warn("captcha", "滑块验证未通过，准备刷新")
                        if not self.refresh_captcha(page):
                            self.restart_browser()
                            page = self._ensure_browser_and_page()

            if success > 10:
                log_info("task", "本轮已采集超过 10 条，暂停提取")
                break

            gc.collect()

    def extract_from_url(self, url):
        log_info("task", f"提取入口 | url={_short_url(url)}")
        page = self._ensure_browser_and_page()
        try:
            self._extract_single_url(page, url)
        except Exception as e:
            log_error("task", f"提取中断: {e} | url={_page_url(page)}")
            traceback.print_exc()
        finally:
            try:
                if self._page:
                    log_info("browser", "本轮结束，关闭 page（Chrome 进程保留）")
                    self._page.close()
                    self._page = None
                if self._context:
                    self._context.close()
                    self._context = None
            except Exception as e:
                log_warn("browser", f"关闭 page/context 失败: {e}")
            gc.collect()
            gc.collect()

    # ---------- 重启浏览器（先杀端口，再启动） ----------
    def restart_browser(self):
        log_info("browser", "开始重启 Chromium")
        if self.browser:
            try:
                self.browser.close()
            except Exception:
                pass
            self.browser = None
        if self.playwright:
            try:
                self.playwright.stop()
            except Exception:
                pass
            self.playwright = None
        self._context = None
        self._page = None
        self._watched_pages.clear()

        if self.browser_process:
            pid = self.browser_process.pid
            try:
                if sys.platform == 'win32':
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)], check=False)
                else:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                self.browser_process.wait(timeout=3)
            except Exception:
                try:
                    self.browser_process.kill()
                except:
                    pass
            self.browser_process = None

        # 额外强制清理端口
        self._kill_process_on_port(self.browser_port)
        time.sleep(1)

        gc.collect()

        # 启动新浏览器
        if not self._launch_browser():
            raise RuntimeError("重启失败：无法启动浏览器进程")
        time.sleep(2)
        if not self._connect_to_browser():
            raise RuntimeError("重启失败：无法通过 CDP 连接浏览器")
        self._ensure_browser_and_page()
        log_ok("browser", "Chromium 重启完成")

    def __del__(self):
        self.browser = None
        self._context = None
        self._page = None
        if self.playwright:
            try:
                self.playwright.stop()
            except:
                pass
        if self.browser_process:
            try:
                if sys.platform == 'win32':
                    subprocess.run(['taskkill', '/F', '/T', '/PID', str(self.browser_process.pid)], check=False)
                else:
                    os.killpg(os.getpgid(self.browser_process.pid), signal.SIGTERM)
            except:
                pass
        gc.collect()


# ========== 以下 MysqlUtil, TikTokShopCreatorTransfer, main_loop, ensure_single_instance 保持不变 ==========
class MysqlUtil:
    def __init__(self, database_config):
        self.database_config = database_config
        self.database_config.setdefault('charset', 'utf8mb4')
        self.database_config.setdefault('cursorclass', DictCursor)

    def _get_connection(self):
        try:
            return pymysql.connect(**self.database_config)
        except Exception as e:
            log_error("db", f"连接失败: {e}")
            raise

    def fetch_all(self, query, params=None, return_dict=True):
        conn = None
        cursor = None
        try:
            conn = self._get_connection()
            cursor = conn.cursor(DictCursor) if return_dict else conn.cursor()
            cursor.execute(query, params or ())
            return cursor.fetchall()
        except Exception as e:
            log_error("db", f"查询失败: {e}")
            return None
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    def execute(self, query, params=None):
        conn = None
        cursor = None
        try:
            conn = self._get_connection()
            cursor = conn.cursor()
            affected_rows = cursor.execute(query, params or ())
            conn.commit()
            return affected_rows
        except Exception as e:
            log_error("db", f"执行失败: {e}")
            if conn:
                conn.rollback()
            return None
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()

    def check_table_exists_and_create(self, table_name, create_table_query):
        conn = None
        cursor = None
        try:
            conn = self._get_connection()
            cursor = conn.cursor()
            check_query = f"SHOW TABLES LIKE '{table_name}'"
            cursor.execute(check_query)
            result = cursor.fetchone()
            if result:
                return True
            else:
                cursor.execute(create_table_query)
                conn.commit()
                log_ok("db", f"数据表已创建: {table_name}")
                return True
        except pymysql.MySQLError as e:
            log_error("db", f"建表失败: {e}")
            return False
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()


class TikTokShopCreatorTransfer:
    first_check_table = True

    def __init__(self, extractor):
        self.extractor = extractor
        self.mysql_fish = MysqlUtil(ONLINE_DB)
        self.check_table()

    def check_table(self):
        if self.first_check_table:
            self.first_check_table = False
            sql = f"""
                  CREATE TABLE IF NOT EXISTS `{TABLE_CACHE_FP}` (
                  `fp` varchar(200) NOT NULL COMMENT '指纹ID',
                  `region` varchar(8) DEFAULT NULL COMMENT '地区',
                  `company` varchar(255) DEFAULT NULL,
                  `json_data` JSON DEFAULT NULL,
                  `status` int DEFAULT 0,
                  `create_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP,
                  `update_time` datetime NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                  PRIMARY KEY (`fp`) USING BTREE,
                  KEY `idx_region` (`region`) USING BTREE
              ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci COMMENT='fp池';
                  """
            self.mysql_fish.check_table_exists_and_create(TABLE_CACHE_FP, sql)

    def run(self):
        log_info("task", f"库存检查  内存 {get_memory_usage():.1f} MB")
        sql_delete = f"DELETE FROM {TABLE_CACHE_FP} WHERE create_time < NOW() - INTERVAL 6 MINUTE"
        if n := self.mysql_fish.execute(sql_delete):
            log_info("db", f"已清理过期记录 {n} 条")

        sql_count = f"SELECT COUNT(*) as cnt FROM {TABLE_CACHE_FP}"
        result = self.mysql_fish.fetch_all(sql_count)
        if result and result[0]['cnt'] > 40:
            log_ok("fp", f"{TABLE_CACHE_FP} 库存充足 (≥40)")
            return

        log_warn("fp", f"{TABLE_CACHE_FP} 库存不足，开始提取")
        try:
            url = "https://partner.tiktokshop.com/affiliate-cmp/creator?market=5"
            self.extractor.extract_from_url(url)
        except Exception as e:
            log_error("task", f"浏览器运行异常: {e}")
            traceback.print_exc()
        finally:
            gc.collect()
            log_info("task", f"本轮提取结束  内存 {get_memory_usage():.1f} MB")


def main_loop():
    if not ensure_browser_installed():
        log_error("browser", "Chromium 安装失败，程序退出")
        sys.exit(1)
    MAX_RETRY = 3  # 重试次数（暂时没用）
    DISTANCE_OFFSET = -6  # 滑块距离微调，单位像素识别出缺口距离后会再减6
    extractor = TikTokShopCreatorExtractor(
        headless=HEADLESS,
        max_retry=MAX_RETRY,
        distance_offset=DISTANCE_OFFSET,
        proxy=PROXY,
        browser_port=BROWSER_PORT
    )

    transfer = TikTokShopCreatorTransfer(extractor)

    log_info(
        "task",
        f"调度已启动 | HEADLESS={HEADLESS} PORT={BROWSER_PORT} "
        f"PROXY={PROXY or '无'} | 库存检查 60s | 浏览器重启 1h"
    )
    if HEADLESS:
        log_info("task", "无头模式：看不到窗口，浏览器跳转/点击/滑块都会打在这条控制台")
    last_restart = time.time()
    while True:
        try:
            if time.time() - last_restart >= 3600:
                try:
                    extractor.restart_browser()
                except Exception as e:
                    log_error("browser", f"定时重启失败，继续运行: {e}")
                last_restart = time.time()

            transfer.run()
        except Exception as e:
            log_error("task", f"主循环异常: {e}")
        time.sleep(60)


#  Windows 单实例锁：启动时先检查有没有另一份同样的程序在跑。已经在跑就退出，避免两个进程抢同一个浏览器、同一套登录态。
_ERROR_ALREADY_EXISTS = 183
_ERROR_ACCESS_DENIED = 5
_INSTANCE_MUTEX_NAME = "Global\\TikTokShopFpContactInfoTest"
_instance_mutex_handle = None


def ensure_single_instance():
    """已有实例返回 False；成功独占或检查失败则返回 True（失败时放行，避免卡死启动）。"""
    global _instance_mutex_handle
    # os.name == "nt" 覆盖 32/64 位 Windows。Python 在 Win64 上 sys.platform 仍是 "win32"，没有 "win64"。
    if os.name != "nt":
        return True

    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.SetLastError(0)
        handle = kernel32.CreateMutexW(None, False, _INSTANCE_MUTEX_NAME)
        last_error = kernel32.GetLastError()

        already_running = last_error in (_ERROR_ALREADY_EXISTS, _ERROR_ACCESS_DENIED)
        if not handle or already_running:
            if handle:
                kernel32.CloseHandle(handle)
            if already_running:
                log_warn("mutex", f"已有实例在运行，当前进程退出  ({_INSTANCE_MUTEX_NAME})")
                return False
            log_warn("mutex", f"CreateMutexW 失败 err={last_error}，放行启动")
            return True

        _instance_mutex_handle = handle
        return True
    except Exception as e:
        log_warn("mutex", f"单实例检查异常，放行启动: {e}")
        return False


if __name__ == '__main__':
    if not ensure_single_instance():
        sys.exit(0)
    main_loop()
