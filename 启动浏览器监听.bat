@echo off
setlocal DisableDelayedExpansion
cd /d "D:\caidongdong\dome-python\dome-python-tiktok-shop-data-crawl"
set "PYTHONHOME="
set "PYTHONPATH="
REM ========== TikTok账号配置 ==========
set "TIKTOK_AUTO_LOGIN_ENABLED=1"
set "TIKTOK_USERNAME=1364752144@qq.com"
set "TIKTOK_PASSWORD=CDDzooz0310!"
set "TIKTOK_LOGIN_TIMEOUT=30"
REM ========== 邮箱配置 ==========
set "MAIL_IMAP_HOST=imap.qq.com"
set "MAIL_IMAP_PORT=993"
set "MAIL_USERNAME=1364752144@qq.com"
set "MAIL_APP_PASSWORD=ydyqmvtzzukwhfja"
set "MAIL_EXPECTED_SENDER=partner@email.tiktok.com"
set "MAIL_SUBJECT_KEYWORD=TikTok Shop Partner Center verification code"
set "MAIL_CODE_PATTERN=Partner\s+Center\s*:\s*([A-Z0-9]{6})\b"
set "MAIL_TIMEOUT_SECONDS=60"
set "MAIL_POLL_SECONDS=3"
REM ========== 检查Python环境 ==========
if not exist ".venv\Scripts\python.exe" (
    echo [错误] 找不到虚拟环境 Python: .venv\Scripts\python.exe
    pause
    exit /b 1
)
REM ========== 启动Python程序 ==========
".venv\Scripts\python.exe" "localserve\cache_fp_contact_info_test\fp_pool_contact_info.py"
endlocal