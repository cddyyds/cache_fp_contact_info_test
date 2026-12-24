# -*- coding: utf-8 -*-
import multiprocessing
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

import asyncio
import psutil
import gc
import signal
import re

import pymysql
import requests
from pymysql.cursors import DictCursor
from patchright.sync_api import sync_playwright
from PIL import Image
import numpy as np
from captcha_recognizer.slider import Slider
from datetime import datetime, timedelta


TABLE_CACHE_FP = "cache_fp_pool_contact_info"
TABLE_CACHE_FP2 = "cache_fp_pool"
ONLINE_DB = {
    "host": "rm-7xvni6y47225yc3q2go.mysql.rds.aliyuncs.com",
    "port": 3306,
    "user": "crm_user",
    "password": "EEsGVsCkWFhKa8S",
    "charset": "utf8mb4",
    "database": "python-data-crawl",
}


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
                print("✅ Chromium 浏览器已安装")
                return True
    except Exception:
        pass

    print("⚠️ 未检测到 Chromium 浏览器，开始自动安装（可能需要几分钟）...")
    try:
        subprocess.run(
            [sys.executable, "-m", "patchright", "install", "chromium"],
            check=True, capture_output=False,
            env=os.environ.copy()
        )
        if _get_chromium_path() is not None:
            print("✅ Chromium 浏览器安装完成")
            return True
        else:
            print("❌ 安装完成但未能找到可执行文件，请检查环境")
            return False
    except subprocess.CalledProcessError as e:
        print(f"❌ 浏览器安装失败: {e}")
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
            page.wait_for_selector('#captcha-verify-image', timeout=timeout * 1000)
            loading = '.captcha_verify_message .msg:has-text("Loading")'
            if page.query_selector(loading):
                page.wait_for_selector(loading, state='hidden', timeout=timeout * 1000)
            return True
        except Exception as e:
            print(f"Err wait_for_captcha_ready {e}")
            return False

    def get_slider_distance(self, page):
        try:
            if not self.wait_for_captcha_ready(page):
                return None
            captcha_img = page.query_selector('#captcha-verify-image')
            if not captcha_img:
                return None
            box = captcha_img.bounding_box()
            if not box:
                return None
            img_bytes = captcha_img.screenshot()
            original_img = Image.open(io.BytesIO(img_bytes))
            original_width = original_img.size[0]
            self.last_image_width_ratio = box['width'] / original_width

            slide_img = page.query_selector('.captcha_verify_img_slide')
            if not slide_img:
                return None
            slide_box = slide_img.bounding_box()
            if not slide_box:
                return None
            offset_top = slide_box['y'] - box['y']
            slide_height = slide_box['height']
            track_height = int(slide_height) if slide_height > 0 else 68
            top = max(0, int(offset_top))
            bottom = min(original_img.size[1], top + track_height)
            if bottom <= top:
                return None
            track_region = (0, top, original_width, bottom)
            track_img = original_img.crop(track_region)
            track_array = np.array(track_img)

            box_rect, confidence = self.recognizer.identify(source=track_array, show=False)

            del original_img, track_img, track_array
            gc.collect()
            if box_rect and len(box_rect) == 4:
                return box_rect[0]
            return None
        except Exception as e:
            print(f"Err get_slider_distance {e}")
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
                        print(f"已杀死占用端口 {port} 的进程 PID: {pid}")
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
                        print(f"已杀死占用端口 {port} 的进程 PID: {pid}")
                    except:
                        pass
        except Exception as e:
            print(f"清理端口失败: {e}")

    # ---------- 启动浏览器（先清理端口） ----------
    def _launch_browser(self):
        # 确保端口空闲
        self._kill_process_on_port(self.browser_port)
        time.sleep(1)  # 等待进程完全终止

        chrome_path = _get_chromium_path()
        if not chrome_path:
            if not ensure_browser_installed():
                raise RuntimeError("找不到 Chromium 可执行文件")
            chrome_path = _get_chromium_path()
            if not chrome_path:
                raise RuntimeError("安装后仍无法定位 Chromium")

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
        creationflags = 0
        if sys.platform == 'win32':
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        else:
            creationflags = subprocess.DETACHED_PROCESS

        self.browser_process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags
        )
        # 等待端口可用
        timeout = 30
        start = time.time()
        while time.time() - start < timeout:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            result = sock.connect_ex(('127.0.0.1', self.browser_port))
            if result == 0:
                sock.close()
                return True
            sock.close()
            time.sleep(0.5)
        return False

    def _connect_to_browser(self):
        if self.playwright is None:
            self.playwright = sync_playwright().start()
        try:
            self.browser = self.playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{self.browser_port}')
            return True
        except Exception as e:
            print(f"连接浏览器失败: {e}")
            return False

    def _ensure_browser_and_page(self):
        if self.browser and self.browser.is_connected():
            contexts = self.browser.contexts
            if contexts:
                context = contexts[0]
            else:
                context = self.browser.new_context()
            if context.pages:
                page = context.pages[0]
            else:
                page = context.new_page()
            self._context = context
            self._page = page
            return page

        if not self._connect_to_browser():
            if not self._launch_browser():
                raise RuntimeError("无法启动浏览器")
            time.sleep(2)
            if not self._connect_to_browser():
                raise RuntimeError("无法连接浏览器")
        return self._ensure_browser_and_page()

    def get_target_cookie(self, page):
        cookies = page.context.cookies(["https://partner.tiktokshop.com"])
        for c in cookies:
            if c.get('name') == 's_v_web_id':
                return c
        return None

    def get_fp(self, target_cookie):
        fp = target_cookie.get('value')
        print(f"[Cookie] 已获取 s_v_web_id = {fp}")
        return fp

    def delete_fp(self, page, target_cookie):
        if target_cookie:
            page.context.add_cookies([{
                'name': 's_v_web_id',
                'value': '',
                'domain': target_cookie.get('domain', '.tiktok.com'),
                'path': target_cookie.get('path', '/'),
                'expires': 0
            }])
            print("[Cookie] s_v_web_id 已删除")
        else:
            print("[Cookie] 未找到 s_v_web_id")

    def _save_fp_to_db(self, fp):
        proxy = {'http': 'http://192.168.110.54:9965', 'https': 'http://192.168.110.54:9965'}
        if not fp:
            return
        sql = f"""
            INSERT INTO {TABLE_CACHE_FP} (fp, region, status)
            VALUES (%s, 'TH', 1)
            ON DUPLICATE KEY UPDATE region = 'TH', status = 1, update_time = NOW()
        """
        try:
            self.mysql_fish.execute(sql, (fp,))
            print(f"[FP] 已存储 fp: {fp}")
        except Exception as e:
            try:
                requests.post("https://datacrawl.domehappy.com/plugin_search_keyword/save_fp",json={
                    'fp': fp,
                    'region': 'TH',
                },proxies=proxy,timeout=60)
            except Exception as e:
                print(f"[FP] save_fp 存储失败: {e}")
        if not fp:
            return
        sql = f"""
            INSERT INTO {TABLE_CACHE_FP2} (fp, region, status)
            VALUES (%s, 'TH', 1)
            ON DUPLICATE KEY UPDATE region = 'TH', status = 1, update_time = NOW()
        """
        try:
            self.mysql_fish.execute(sql, (fp,))
            print(f"[FP] 已存储 fp: {fp}")
        except Exception as e:
            try:
                requests.post("https://datacrawl.domehappy.com/plugin_search_keyword/save_fp_active",json={
                    'fp': fp,
                    'region': 'TH',
                },proxies=proxy,timeout=60)
            except Exception as e:
                print(f"[FP] save_fp_active 存储失败: {e}")

    @staticmethod
    def generate_human_track(distance, target_duration=1.6):
        if distance <= 0:
            return []
        if distance < 5:
            return [(distance, 0, 0.02)]
        steps = max(25, min(60, int(distance / random.uniform(2.2, 3.5))))
        total_time = target_duration + random.uniform(-0.2, 0.6)
        base_interval = total_time / steps
        accel_ratio = random.uniform(0.25, 0.4)
        decel_ratio = random.uniform(0.3, 0.45)
        accel_end = int(steps * accel_ratio)
        decel_start = int(steps * (1 - decel_ratio))
        if decel_start <= accel_end:
            decel_start = accel_end + 1
        track = []
        current = 0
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
            track.append((round(step, 2), round(y_jitter, 2), interval))
            if current >= distance:
                break
        total_x = sum(s[0] for s in track)
        if abs(total_x - distance) > 0.8:
            track.append((round(distance - total_x, 2), 0, base_interval * 0.4))
        return track

    def drag_slider(self, page, distance):
        drag_el = None
        for sel in [".secsdk-captcha-drag-icon", "#secsdk-captcha-drag-wrapper", ".react-draggable"]:
            el = page.query_selector(sel)
            if el and el.bounding_box() and el.bounding_box()['width'] > 0:
                drag_el = el
                break
        if not drag_el:
            return False
        box = drag_el.bounding_box()
        start_x = box['x'] + box['width'] / 2
        start_y = box['y'] + box['height'] / 2
        track = self.generate_human_track(distance)
        if not track:
            track = [(distance, 0, 0.02)]
        page.mouse.move(start_x, start_y)
        time.sleep(random.uniform(0.1, 0.3))
        for _ in range(random.randint(2, 4)):
            page.mouse.move(start_x + random.uniform(-2, 2), start_y + random.uniform(-2, 2))
            time.sleep(0.01)
        page.mouse.move(start_x, start_y)
        time.sleep(0.1)
        page.mouse.down()
        time.sleep(0.05)
        cur_x, cur_y = start_x, start_y
        for dx, dy, interval in track:
            cur_x += dx
            cur_y += dy
            page.mouse.move(cur_x, cur_y, steps=1)
            time.sleep(interval)
        time.sleep(0.1)
        page.mouse.up()
        return True

    @staticmethod
    def is_captcha_success(page):
        try:
            if page.query_selector('.captcha_verify_message-success') and page.query_selector('.captcha_verify_message-success').is_visible():
                return True
            if not page.query_selector('.captcha_verify_container'):
                return True
        except:
            pass
        return False

    @classmethod
    def refresh_captcha(cls,page):
        try:
            refresh_btn = page.query_selector('a.secsdk_captcha_refresh')
            if refresh_btn:
                refresh_btn.click(force=True)
            else:
                page.evaluate('document.querySelector(".secsdk_captcha_refresh")?.click()')
            page.wait_for_selector('#captcha-verify-image', state='visible', timeout=5000)
            page.wait_for_function('''() => {
                   const img = document.getElementById('captcha-verify-image');
                   return img && img.complete && img.naturalWidth > 0;
               }''', timeout=5000)
            print("新验证码图片已加载")
            time.sleep(0.5)
            cls.failed = 0
            return True
        except Exception as e:
            msg = f"刷新验证码失败: {e}"
            print('wait_for_selector' in msg,msg)
            cls.failed += 1
            if cls.failed >= 5:
                raise Exception(msg)
            return False

    def wait_page_load(self, url):
        failed = 1
        while True:

            # 每次循环都获取最新的有效页面
            page = self._ensure_browser_and_page()
            try:
                # 检查页面是否包含 "Verify to continue:"
                has_string = page.evaluate('''() => {
                    return document.body.innerText.includes('Verify to continue:');
                }''')
                if has_string:
                    try:
                        has_image_loaded = page.evaluate('''() => {
                            const img = document.getElementById('captcha-verify-image');
                            return img && img.complete && img.naturalWidth > 0;
                        }''')
                        if has_image_loaded:
                            return page   # 成功返回
                        else:
                            if not self.refresh_captcha(page):
                                failed += 1
                            time.sleep(2)
                    except Exception as e:
                        print(e)
                        # 刷新验证码或检查图片时出错，重启浏览器
                        # self.restart_browser()
                        failed += 1
                        if failed % 3 == 0:
                            cookie = self.get_target_cookie(page)
                            if cookie:
                                self.delete_fp(page, target_cookie=cookie)
                        elif failed % 5 == 0:
                            self.restart_browser()
                        continue
                else:
                    try:
                        page.goto(url, wait_until="networkidle", timeout=12000)
                    except Exception as e:
                        print(f"导航失败: {e}")
                        failed+=1
                        if failed % 3 == 0:
                            cookie = self.get_target_cookie(page)
                            if cookie:
                                self.delete_fp(page, target_cookie=cookie)
                        elif failed % 5 == 0:
                            self.restart_browser()
                        continue
            except Exception as e:
                print('wait_page_load 异常:', e)
                time.sleep(2)
                self.restart_browser()
                # 继续循环，重新获取 page
                continue

    def _auto_login(self, page, email="coleblakemail@gmail.com", password="@8DBmds$"):
        try:
            print("[登录] 检测到登录页面，开始自动登录...")
            email_input = page.wait_for_selector('input[data-uid*="emaillogin"]', timeout=10000)
            email_input.fill(email)
            password_input = page.wait_for_selector('#password_input', timeout=5000)
            password_input.fill(password)
            submit_btn = page.wait_for_selector('button[type="submit"]', timeout=5000)
            page.evaluate('(btn) => btn.click()', submit_btn)
            return True
        except Exception as e:
            print(f"[登录] 自动登录出错: {e}")
            return False

    # ---------- 核心提取（含错误检测与稳健恢复） ----------
    def _extract_single_url(self, page, url):
        need_clear_fp = True
        success = 0
        try:
            page.goto(url, wait_until="networkidle", timeout=16000)
        except:pass
        while True:
            # 检测页面错误
            try:
                error_locator = page.locator('text="An unexpected error occurred. Please try again.[5005]"')
                if error_locator.count() > 0:
                    print("检测到页面错误 [5005]，准备重启浏览器...")
                    # 重启并验证
                    for attempt in range(3):
                        try:
                            self.restart_browser()
                            page = self._ensure_browser_and_page()
                            if page.url == "about:blank":
                                page.goto(url, wait_until="networkidle", timeout=12000)
                            # 等待几秒后检查错误是否消失
                            time.sleep(3)
                            if page.locator('text="An unexpected error occurred. Please try again.[5005]"').count() == 0:
                                print("重启成功，错误已消除")
                                break
                            else:
                                print(f"重启后仍存在错误，尝试再次重启 ({attempt+1}/3)")
                        except Exception as e:
                            print(f"重启尝试 {attempt+1} 失败: {e}")
                            time.sleep(2)
                    else:
                        print("多次重启后仍无法消除错误，暂停一下...")
                        time.sleep(10)
                        continue
                    # 重置状态
                    need_clear_fp = True
                    continue
            except Exception as e:
                # 若检查出错，可能页面崩溃，也尝试重启
                print(f"检查错误时异常: {e}，尝试重启浏览器")
                try:
                    self.restart_browser()
                    page = self._ensure_browser_and_page()
                    if page.url == "about:blank":
                        page.goto(url, wait_until="networkidle", timeout=12000)
                except:
                    pass
                need_clear_fp = True
                continue

            if need_clear_fp:
                need_clear_fp = False
                cookie = self.get_target_cookie(page)
                if cookie:
                    self.delete_fp(page, target_cookie=cookie)
            page = self.wait_page_load(url)
            distance_raw = self.captcha.get_slider_distance(page)
            if distance_raw is None:
                if not self.refresh_captcha(page):
                    self.restart_browser()
                need_clear_fp = True
                print("未获取到缺口距离，刷新验证码")
            else:
                css_distance = distance_raw * self.captcha.last_image_width_ratio
                final_distance = css_distance + self.distance_offset
                print(f"尝试滑动距离: {final_distance:.2f}px")
                time.sleep(1.2)
                self.drag_slider(page, final_distance)
                for _ in range(8):
                    time.sleep(0.5)
                    if self.is_captcha_success(page):
                        print("验证码通过")
                        cookie = self.get_target_cookie(page)
                        if cookie:
                            fp = self.get_fp(cookie)
                            self._save_fp_to_db(fp)

                            success += 1
                            need_clear_fp = True
                            break
                    elif _ == 7:
                        if not self.refresh_captcha(page):
                            self.restart_browser()

            if success > 10:
                print("暂时退出")
                break

            gc.collect()

    def extract_from_url(self, url):
        page = self._ensure_browser_and_page()
        if page.url == "about:blank":
            try:
                page.goto(url, wait_until="networkidle", timeout=12000)
            except:
                pass
        if "/account/login" in page.url:
            self._auto_login(page)
        while True:
            if "login" in page.url:
                input("需要手动过邮箱验证")
            else:
                break
        try:
            self._extract_single_url(page, url)
        except Exception as e:
            print(e)
            traceback.print_exc()
        finally:
            try:
                if self._page:
                    self._page.close()
                    self._page = None
                if self._context:
                    self._context.close()
                    self._context = None
            except:
                pass
            gc.collect()
            gc.collect()

    # ---------- 重启浏览器（先杀端口，再启动） ----------
    def restart_browser(self):
        print("[重启] 开始重启浏览器...")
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
        print("[重启] 浏览器重启成功")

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
            print(f"Database connection failed: {e}")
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
            print(f"Query error: {e}")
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
            print(f"Execute error: {e}")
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
                print(f"Table {table_name} created successfully.")
                return True
        except pymysql.MySQLError as e:
            print(f"Error: {e}")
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
        print(f"\r执行时间 {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())} 内存: {get_memory_usage():.1f} MB")
        sql_delete = f"DELETE FROM {TABLE_CACHE_FP} WHERE create_time < NOW() - INTERVAL 6 MINUTE"
        if n := self.mysql_fish.execute(sql_delete):
            print("删除过期记录:", n)

        sql_count = f"SELECT COUNT(*) as cnt FROM {TABLE_CACHE_FP}"
        result = self.mysql_fish.fetch_all(sql_count)
        if result and result[0]['cnt'] > 40:
            print("fp_pool_contact_info 充足 (≥40)")
            return

        print("fp_pool_contact_info 不足，开始提取...")
        try:
            url = "https://partner.tiktokshop.com/affiliate-cmp/creator?market=5"
            self.extractor.extract_from_url(url)
        except Exception as e:
            print("浏览器运行错误", e)
            traceback.print_exc()
        finally:
            gc.collect()
            print(f"提取结束，内存: {get_memory_usage():.1f} MB")


def main_loop():
    if not ensure_browser_installed():
        print("❌ 浏览器安装失败，退出程序")
        sys.exit(1)

    HEADLESS = False
    MAX_RETRY = 3
    DISTANCE_OFFSET = -6
    PROXY ='http://192.168.110.54:9961'
    extractor = TikTokShopCreatorExtractor(
        headless=HEADLESS,
        max_retry=MAX_RETRY,
        distance_offset=DISTANCE_OFFSET,
        proxy=PROXY,
        browser_port=9336
    )

    transfer = TikTokShopCreatorTransfer(extractor)

    print("定时任务已启动，每60秒检查一次，浏览器每小时重启一次")
    last_restart = time.time()
    while True:
        try:
            if time.time() - last_restart >= 3600:
                try:
                    extractor.restart_browser()
                except Exception as e:
                    print(f"浏览器重启失败: {e}，尝试继续运行...")
                last_restart = time.time()

            transfer.run()
        except Exception as e:
            print(f"主循环异常: {e}")
        time.sleep(60)


def ensure_single_instance():
    mutex_name = "Global\\TikTokShopFpContactInfoDMMI"
    try:
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, mutex_name)
        last_error = ctypes.windll.kernel32.GetLastError()
        if last_error == 183:
            print("检测到已有 \TikTokShopFpContactInfoDMMI实例在运行，退出当前进程。")
            return False
        return True
    except Exception as e:
        print(f"单实例检查失败: {e}，将继续运行（可能已有多个实例）")
        return True


if __name__ == '__main__':
    multiprocessing.freeze_support()
    if not ensure_single_instance():
        sys.exit(0)
    main_loop()