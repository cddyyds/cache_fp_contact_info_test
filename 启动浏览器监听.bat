@echo off
setlocal DisableDelayedExpansion
REM 切到项目根目录，后面用相对路径找 .venv 和 Python 脚本
cd /d "D:\caidongdong\dome-python\dome-python-tiktok-shop-data-crawl"
REM PYTHONHOME / PYTHONPATH：清空，避免系统里其它 Python 干扰当前虚拟环境
set "PYTHONHOME="
set "PYTHONPATH="

REM ========== TikTok账号配置 ==========
REM TIKTOK_AUTO_LOGIN_ENABLED：是否启用自动登录。1=启用，其它值=需要手动登录
set "TIKTOK_AUTO_LOGIN_ENABLED=1"
REM TIKTOK_USERNAME：TikTok Partner 登录邮箱
set "TIKTOK_USERNAME=1364752144@qq.com"
REM TIKTOK_PASSWORD：TikTok Partner 登录密码
set "TIKTOK_PASSWORD=CDDzooz0310!"
REM TIKTOK_LOGIN_TIMEOUT：等待登录页元素 / 跳转结果的超时秒数
set "TIKTOK_LOGIN_TIMEOUT=30"

REM ========== 邮箱配置（用来收取 Partner 登录验证码） ==========
REM MAIL_IMAP_HOST：邮箱 IMAP 服务器地址
set "MAIL_IMAP_HOST=imap.qq.com"
REM MAIL_IMAP_PORT：IMAP 端口，QQ 邮箱 SSL 一般为 993
set "MAIL_IMAP_PORT=993"
REM MAIL_USERNAME：收验证码的邮箱账号
set "MAIL_USERNAME=1364752144@qq.com"
REM MAIL_APP_PASSWORD：邮箱 IMAP 授权码（不是 QQ 登录密码）
set "MAIL_APP_PASSWORD=ydyqmvtzzukwhfja"
REM MAIL_EXPECTED_SENDER：只认这个发件人的验证码邮件
set "MAIL_EXPECTED_SENDER=partner@email.tiktok.com"
REM MAIL_SUBJECT_KEYWORD：邮件主题需包含的关键字，用来过滤验证码信
set "MAIL_SUBJECT_KEYWORD=TikTok Shop Partner Center verification code"
REM MAIL_CODE_PATTERN：从邮件正文提取验证码的正则
set "MAIL_CODE_PATTERN=Partner\s+Center\s*:\s*([A-Z0-9]{6})\b"
REM MAIL_TIMEOUT_SECONDS：等待新验证码邮件的最长时间（秒）
set "MAIL_TIMEOUT_SECONDS=60"
REM MAIL_POLL_SECONDS：轮询收件箱的间隔（秒）
set "MAIL_POLL_SECONDS=3"

REM ========== 爬虫环境变量 ==========
REM TABLE_CACHE_FP：fp 写入的 MySQL 表名；表不存在时由程序自动创建
set "TABLE_CACHE_FP=cache_fp_pool"
REM HEADLESS：是否无头启动 Chrome。1/true=不弹窗口，0/false=显示窗口
set "HEADLESS=1"
REM PROXY：浏览器和接口请求共用的代理；留空则直连
set "PROXY=http://192.168.110.54:9961"
REM BROWSER_PORT：本机 Chrome 远程调试端口，Python 通过 CDP 连这个端口
set "BROWSER_PORT=9336"
REM DB_HOST：MySQL 主机地址
set "DB_HOST=rm-7xvni6y47225yc3q2go.mysql.rds.aliyuncs.com"
REM DB_PORT：MySQL 端口
set "DB_PORT=3306"
REM DB_USER：MySQL 用户名
set "DB_USER=crm_user"
REM DB_PASSWORD：MySQL 密码
set "DB_PASSWORD=EEsGVsCkWFhKa8S"
REM DB_CHARSET：MySQL 字符集
set "DB_CHARSET=utf8mb4"
REM DB_NAME：MySQL 数据库名，fp 池
set "DB_NAME=python-data-crawl"
REM CRM_DB_NAME：自动登录后写入 cookie 的 CRM 库
set "CRM_DB_NAME=domi-crm-system"
REM TABLE_PLUGIN_SETTINGS：CRM 中存储 Partner 插件配置的表名
set "TABLE_PLUGIN_SETTINGS=tiktok_shop_plugin_settings"
REM PLUGIN_ORGANIZATION：写入插件表的 organization
set "PLUGIN_ORGANIZATION=DOMI"
REM PLUGIN_TENANT_NAME：租户公司全称，可直接写中文
set "PLUGIN_TENANT_NAME=福建多米时代科技有限公司"

REM ========== 检查Python环境 ==========
if not exist ".venv\Scripts\python.exe" (
    echo [错误] 找不到虚拟环境 Python: .venv\Scripts\python.exe
    pause
    exit /b 1
)

REM 先杀掉占用 BROWSER_PORT 的旧 Chrome，避免无头进程占着同一用户目录导致不弹窗
echo Killing existing process on port %BROWSER_PORT% ...
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /R /C:":%BROWSER_PORT% .*LISTENING"') do (
    echo   taskkill PID=%%P
    taskkill /F /T /PID %%P >nul 2>&1
)
timeout /t 2 /nobreak >nul

REM ========== 启动Python程序 ==========
".venv\Scripts\python.exe" "localserve\cache_fp_contact_info_test\fp_pool_contact_info.py"
endlocal
