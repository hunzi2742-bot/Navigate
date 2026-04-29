@echo off
chcp 65001 >nul
echo ============================================
echo   影视爬虫 - 依赖安装脚本
echo ============================================
echo.

echo [1/3] 升级 pip...
python -m pip install --upgrade pip
if errorlevel 1 (
    echo [警告] pip 升级失败，继续安装依赖...
)

echo.
echo [2/3] 安装 Python 依赖包...
pip install -r requirements.txt
if errorlevel 1 (
    echo [错误] Python 依赖安装失败！
    pause
    exit /b 1
)

echo.
echo [3/3] 下载 Playwright 浏览器内核 (Chromium)...
playwright install chromium
if errorlevel 1 (
    echo [错误] 浏览器内核下载失败！
    pause
    exit /b 1
)

echo.
echo ============================================
echo   安装完成！
echo   运行命令: python spider.py
echo ============================================
pause
