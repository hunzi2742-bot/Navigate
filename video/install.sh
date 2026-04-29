#!/bin/bash
set -e

echo "============================================"
echo "  影视爬虫 - 依赖安装脚本"
echo "============================================"
echo ""

echo "[1/3] 升级 pip..."
python3 -m pip install --upgrade pip || true

echo ""
echo "[2/3] 安装 Python 依赖包..."
pip3 install -r requirements.txt

echo ""
echo "[3/3] 下载 Playwright 浏览器内核 (Chromium)..."
playwright install chromium

echo ""
echo "============================================"
echo "  安装完成！"
echo "  运行命令: python3 spider.py"
echo "============================================"
