@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion

:: ===== 请根据实际情况修改以下两个路径 =====
:: BROWSER_EXE：本机 Chromium/Chrome 可执行文件路径，必须存在才能启动
set "BROWSER_EXE=D:\caidongdong\dome-python\dome-python-tiktok-shop-data-crawl\localserve\cache_fp_contact_info_test\browsers\chromium-1248\chrome-win64\chrome.exe"

:: DATA_ROOT：浏览器用户数据根目录（登录态、Cookie、指纹都写在这下面）
set "DATA_ROOT=D:\caidongdong\dome-python\dome-python-tiktok-shop-data-crawl\localserve\cache_fp_contact_info_test"
:: ==========================================

:: ========== 与 Python 爬虫对应的环境变量 ==========
:: TABLE_CACHE_FP：fp 写入的 MySQL 表名；表不存在时由 Python 自动创建
set "TABLE_CACHE_FP=cache_fp_pool"
:: HEADLESS：是否无头启动浏览器。1/true=不弹窗口，0/false=显示窗口
set "HEADLESS=0"
:: PROXY：浏览器和接口请求共用的代理，例如 http://127.0.0.1:7890；留空则直连
set "PROXY=http://127.0.0.1:7890"
:: DB_HOST：MySQL 主机地址
set "DB_HOST=rm-7xvni6y47225yc3q2go.mysql.rds.aliyuncs.com"
:: DB_PORT：MySQL 端口
set "DB_PORT=3306"
:: DB_USER：MySQL 用户名
set "DB_USER=crm_user"
:: DB_PASSWORD：MySQL 密码
set "DB_PASSWORD=EEsGVsCkWFhKa8S"
:: DB_CHARSET：MySQL 字符集
set "DB_CHARSET=utf8mb4"
:: DB_NAME：MySQL 数据库名
set "DB_NAME=python-data-crawl"
:: ==================================================

:: PORT：Chrome 远程调试端口。不传参数时默认 9336，也可 启动指定端口.bat 9337
if "%~1"=="" (
    set "PORT=9336"
) else (
    set "PORT=%~1"
)
:: BROWSER_PORT：给 Python 读的调试端口，与 PORT 保持一致
set "BROWSER_PORT=%PORT%"

:: USER_DATA_DIR：本次 Chrome 使用的用户目录（固定用 chromium_profile）
set "USER_DATA_DIR=%DATA_ROOT%\chromium_profile"

if not exist "%BROWSER_EXE%" (
    echo [ERROR] Chrome not found: %BROWSER_EXE%
    pause
    exit /b 1
)

echo BROWSER_EXE=%BROWSER_EXE%
echo PORT=%PORT%
echo PROXY=%PROXY%
echo HEADLESS=%HEADLESS%
echo USER_DATA_DIR=%USER_DATA_DIR%

:: 同一 user-data-dir 已被无头 Chrome 占用时，新进程会附加上去，不会再弹窗口
echo Killing existing process on port %PORT% ...
for /f "tokens=5" %%P in ('netstat -ano ^| findstr /R /C:":%PORT% .*LISTENING"') do (
    echo   taskkill PID=%%P
    taskkill /F /T /PID %%P >nul 2>&1
)
timeout /t 2 /nobreak >nul

set "EXTRA_ARGS="
if not "%PROXY%"=="" set "EXTRA_ARGS=!EXTRA_ARGS! --proxy-server=%PROXY%"
if /I "%HEADLESS%"=="1" set "EXTRA_ARGS=!EXTRA_ARGS! --headless=new"
if /I "%HEADLESS%"=="true" set "EXTRA_ARGS=!EXTRA_ARGS! --headless=new"
if /I not "%HEADLESS%"=="1" if /I not "%HEADLESS%"=="true" (
    set "EXTRA_ARGS=!EXTRA_ARGS! --new-window --start-maximized"
)

:: start 的第一个引号参数是窗口标题，必须单独写
start "" "%BROWSER_EXE%" --remote-debugging-port=%PORT% --user-data-dir="%USER_DATA_DIR%" !EXTRA_ARGS!

echo Chrome started: http://localhost:%PORT%
pause
