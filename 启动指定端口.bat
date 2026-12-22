@echo off
setlocal enabledelayedexpansion

:: ===== 请根据实际情况修改以下两个路径 =====
:: 浏览器可执行文件（若 browsers 下有 chrome.exe 或 msedge.exe）
set BROWSER_EXE=D:\caidongdong\dome-python\dome-python-tiktok-shop-data-crawl\localserve\cache_fp_contact_info_test\browsers\chromium-1248\chrome-win64\chrome.exe

:: 用户数据根目录（指纹存放位置）
set DATA_ROOT=D:\caidongdong\dome-python\dome-python-tiktok-shop-data-crawl\localserve\cache_fp_contact_info_test
:: ==========================================

:: 端口号：默认 9335，也可通过命令行参数指定
if "%1"=="" (
    set PORT=9336
) else (
    set PORT=%1
)

:: 每个端口独立数据目录，形成不同“指纹”
set USER_DATA_DIR=%DATA_ROOT%\chromium_profile

:: 检查浏览器是否存在
if not exist "%BROWSER_EXE%" (
    echo 错误：未找到浏览器 %BROWSER_EXE%
    echo 请检查路径或修改 BROWSER_EXE 变量。
    pause
    exit /b 1
)

:: 启动浏览器，开启远程调试端口
echo 启动浏览器：%BROWSER_EXE%
echo 端口：%PORT%
echo 指纹目录：%USER_DATA_DIR%
start "" "%BROWSER_EXE%" --remote-debugging-port=%PORT% --user-data-dir="%USER_DATA_DIR%"

echo 浏览器已启动，可通过 http://localhost:%PORT% 连接调试。
pause
