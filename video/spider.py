"""
基于 Playwright 的自动化增量影视爬虫系统
==========================================
功能：
  - 从 config.yaml 读取所有配置
  - 三级路由：分类页 -> 动态嗅探 -> 视频源提取
  - SQLite 增量去重
  - 网络拦截捕获 m3u8/mp4 真实地址
  - 定时循环 + 随机延迟 + 异常保护
"""

import logging
import os
import random
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

import yaml
import imageio_ffmpeg
from playwright.sync_api import sync_playwright, TimeoutError as PwTimeout

# ──────────────────────────────────────────────
# 日志配置
# ──────────────────────────────────────────────
LOG_DIR = Path(__file__).parent / "logs"
LOG_DIR.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            LOG_DIR / f"spider_{datetime.now():%Y%m%d}.log",
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# 文件名清洗
# ──────────────────────────────────────────────
def sanitize_filename(name: str) -> str:
    """去除换行符、制表符，并替换 Windows 非法文件名字符。"""
    # 去掉所有控制字符（\n \r \t 等）
    name = "".join(c for c in name if c >= " " and c not in "\x7f")
    # 替换 Windows 文件名非法字符
    for ch in r'\/:*?"<>|':
        name = name.replace(ch, "_")
    return name.strip() or f"video_{int(time.time())}"


# ──────────────────────────────────────────────
# 加载配置
# ──────────────────────────────────────────────
CONFIG_PATH = Path(__file__).parent / "config.yaml"


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    logger.info("配置已加载: %s", CONFIG_PATH)
    return cfg


# ──────────────────────────────────────────────
# SQLite 增量去重存储
# ──────────────────────────────────────────────
DB_PATH = Path(__file__).parent / "data" / "movies.db"
DOWNLOAD_DIR = Path(__file__).parent / "downloads"
AUTH_FILE = Path(__file__).parent / "auth.json"


def init_db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS movies (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            url         TEXT    UNIQUE NOT NULL,
            title       TEXT    DEFAULT '',
            source_url  TEXT    DEFAULT '',
            created_at  TEXT    DEFAULT (datetime('now', 'localtime')),
            updated_at  TEXT    DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    conn.commit()
    logger.info("数据库初始化完成: %s", DB_PATH)
    return conn


def is_known(conn: sqlite3.Connection, url: str) -> bool:
    row = conn.execute("SELECT 1 FROM movies WHERE url = ?", (url,)).fetchone()
    return row is not None


def save_movie(conn: sqlite3.Connection, url: str, title: str, source_url: str):
    conn.execute(
        """
        INSERT INTO movies (url, title, source_url)
        VALUES (?, ?, ?)
        ON CONFLICT(url) DO UPDATE SET
            title      = excluded.title,
            source_url = excluded.source_url,
            updated_at = datetime('now', 'localtime')
        """,
        (url, title, source_url),
    )
    conn.commit()
    logger.info("已保存: %s | %s", title, source_url[:80])


# ──────────────────────────────────────────────
# 工具函数
# ──────────────────────────────────────────────
def random_sleep(cfg: dict):
    lo = cfg.get("delay", {}).get("min", 2)
    hi = cfg.get("delay", {}).get("max", 5)
    t = random.uniform(lo, hi)
    logger.debug("随机等待 %.1fs", t)
    time.sleep(t)


CHROME_DATA_DIR = Path(__file__).parent / "chrome_data"


def build_persistent_context_args(cfg: dict) -> dict:
    """根据配置构建 launch_persistent_context 参数。"""
    headless = cfg.get("browser", {}).get("headless", False)
    args: dict = {
        "user_data_dir": str(CHROME_DATA_DIR),
        "channel": "chrome",
        "headless": headless,
        "no_viewport": True,
        "args": [
            "--disable-blink-features=AutomationControlled",
            "--disable-extensions",
        ],
    }
    proxy_cfg = cfg.get("proxy", {})
    if proxy_cfg.get("enable"):
        args["proxy"] = {"server": proxy_cfg["url"]}
        logger.info("代理已启用: %s", proxy_cfg["url"])
    return args


# ──────────────────────────────────────────────
# ★ 在这里替换为你在目标网站 F12 审查元素后找到的选择器 ★
# ──────────────────────────────────────────────
# 使用方法：
#   1. 浏览器打开目标分类页，按 F12
#   2. 点击左上角"元素选择"箭头（或按 Ctrl+Shift+C）
#   3. 鼠标悬停某部电影的封面/标题链接上，点击
#   4. 在 DevTools 面板中，右键该 <a> 标签 → Copy → Copy selector
#   5. 把复制到的内容粘贴到下面第一个位置
#
# ★ 关键：LIST_CONTAINER_SELECTOR 是视频列表的"容器"元素选择器
#   - 用于在 Cloudflare 验证通过后，等待真实内容加载完成
#   - 去目标站 F12，找到包裹所有视频列表项的那个父级 div/ul，复制它的 class
#   - supjav.com 示例: 每个视频项在 <div class="box"> 内的 <a class="video-card"> 中
#     容器是包裹这些 box 的父级 <div class="content"> 或 <div class="video-list">
#
LIST_CONTAINER_SELECTOR = "div.post"

# 列表中每个视频项的链接选择器（用于提取 href 和标题）
MOVIE_ITEM_SELECTORS = [
    # supjav.com: 每个视频在外层 <div class="post"> 内，提取其中的链接
    "div.post a",
]


# ──────────────────────────────────────────────
# Cloudflare Turnstile 检测与等待
# ──────────────────────────────────────────────
def _is_cloudflare_page(page) -> bool:
    """通过页面标题和 Turnstile iframe 判断是否被 Cloudflare 拦截。"""
    title = page.title().lower()
    if any(kw in title for kw in ("just a moment", "attention", "cloudflare")):
        return True
    if page.query_selector("iframe[src*='challenges.cloudflare.com']"):
        return True
    return False


def _wait_for_cloudflare(page):
    """检测 Cloudflare 验证页面，若被拦截则提示人工操作并智能等待。

    通过验证后，还会等待真实页面的视频列表容器出现，确保不会在 CF 中间页上执行提取。
    """
    if not _is_cloudflare_page(page):
        return

    logger.warning(
        "[Cloudflare] 检测到 Turnstile 验证页面！请在弹出的浏览器中手动完成验证。"
    )
    # 等待最长 90 秒：每 3 秒检查一次 CF 页面是否消失
    for i in range(30):
        page.wait_for_timeout(3000)
        if not _is_cloudflare_page(page):
            logger.info("[Cloudflare] 验证已通过（等待 %d 秒后）", (i + 1) * 3)
            # CF 盾消失后，页面可能还在加载跳转，等待真实内容出现
            _wait_for_real_content(page)
            return
    logger.warning("[Cloudflare] 等待 90 秒后仍未通过验证，将尝试继续执行")


def _wait_for_real_content(page):
    """CF 验证通过后，等待目标网站的真实视频列表容器加载出来。

    使用 page.wait_for_selector 阻塞等待，确保不会在中间过渡页上提取数据。
    """
    logger.info("[Content] 等待页面真实内容加载（选择器: %s）...", LIST_CONTAINER_SELECTOR)
    try:
        page.wait_for_selector(LIST_CONTAINER_SELECTOR, timeout=30000)
        logger.info("[Content] 真实内容已加载")
    except PwTimeout:
        logger.warning(
            "[Content] 等待 30 秒后列表容器 '%s' 仍未出现，页面可能尚未准备好",
            LIST_CONTAINER_SELECTOR,
        )
    # 额外等待一下让 JS 渲染列表项
    page.wait_for_timeout(2000)


# ──────────────────────────────────────────────
# Level 1 — 分类页：提取电影入口 URL
# ──────────────────────────────────────────────
def crawl_category(page, category_url: str) -> list[dict]:
    """
    访问分类页，返回 [{url, title}, ...]。
    适配常见影视 CMS（苹果 CMS / 海洋 CMS 等）的列表结构。
    """
    logger.info("[Level 1] 访问分类页: %s", category_url)
    page.goto(category_url, wait_until="domcontentloaded")

    # 等待网络空闲，确保 JS 渲染完成
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        logger.debug("networkidle 等待超时，使用固定延迟兜底")
        page.wait_for_timeout(3000)

    # 检测 Cloudflare Turnstile 验证页面，等待人工验证通过
    _wait_for_cloudflare(page)

    # ── 关键：无论是否经过 CF 验证，都必须等待真实视频列表容器出现 ──
    # 这样可以确保不会在 CF 中间页或过渡页上执行提取逻辑
    _wait_for_real_content(page)

    items: list[dict] = []
    for sel in MOVIE_ITEM_SELECTORS:
        elements = page.query_selector_all(sel)
        if elements:
            seen = set()
            for el in elements:
                href = el.get_attribute("href")
                if not href:
                    continue
                full_url = urljoin(category_url, href)
                if full_url in seen:
                    continue
                seen.add(full_url)
                # 获取标题：优先 <a> 的 title 属性，其次 <img> 的 alt，最后 inner_text
                title = el.get_attribute("title") or el.get_attribute("alt")
                if not title:
                    img = el.query_selector("img")
                    if img:
                        title = img.get_attribute("alt")
                if not title:
                    raw = el.inner_text().strip()
                    title = raw.split("\n")[0].strip() if raw else None
                title = title or "未知标题"
                items.append({"url": full_url, "title": title})
            logger.info("[Level 1] 使用选择器 '%s' 找到 %d 个项目", sel, len(items))
            break

    if not items:
        logger.warning("[Level 1] 分类页未提取到任何影片: %s", category_url)
        # 把页面上所有 <a> 的 href 输出前 20 条，方便调试
        all_links = page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
        logger.info(
            "[Level 1] 页面全部链接前 20 条（调试用）:\n  %s",
            "\n  ".join(all_links[:20]),
        )
        logger.info("[Level 1] 等待 10 秒以便观察页面排版...")
        page.wait_for_timeout(10000)
    return items


# ──────────────────────────────────────────────
# Level 2 — 动态特征嗅探
# ──────────────────────────────────────────────
def sniff_page(page, movie_url: str) -> str | None:
    """
    访问影片入口 URL，判断页面形态：
      - 情况 A（详情页）：找到播放链接，返回该链接
      - 情况 B（直达播放页）：直接有 video/iframe，返回当前 URL
      - 否则返回 None
    """
    logger.info("[Level 2] 嗅探页面: %s", movie_url)
    page.goto(movie_url, wait_until="domcontentloaded")

    # ── 情况 B：页面直接包含 video 或播放器 iframe ──
    video_el = page.query_selector("video")
    iframe_el = page.query_selector("iframe[src*='player'], iframe[src*='m3u8']")
    if video_el or iframe_el:
        logger.info("[Level 2] 检测到直接播放元素 (video/iframe)，跳转播放页")
        return movie_url  # 当前页就是播放页

    # ── 情况 A：寻找播放列表链接 ──
    play_selectors = [
        "a:has-text('立即播放')",
        "a:has-text('播放')",
        "a[href*='/play/']",
        "a:has-text('正片')",
        "a:has-text('m3u8')",
        "a:has-text('第1集')",
        "a:has-text('1')",
        # 常见播放列表区域
        "div.stui-playlist a",
        "ul.stui-playlist__list a",
        "div.playlist a",
        "ul.playlist a",
    ]

    for sel in play_selectors:
        el = page.query_selector(sel)
        if el:
            href = el.get_attribute("href")
            if href:
                play_url = urljoin(movie_url, href)
                logger.info("[Level 2] 找到播放链接: %s", play_url)
                return play_url

    logger.warning("[Level 2] 未能识别页面形态: %s", movie_url)
    return None


# ──────────────────────────────────────────────
# Level 3 — 视频源提取（网络拦截）
# ──────────────────────────────────────────────
def extract_video_source(page, play_url: str, cfg: dict) -> str | None:
    """
    在播放页通过网络拦截捕获 .m3u8 / .mp4 真实地址。
    """
    logger.info("[Level 3] 提取视频源: %s", play_url)
    captured: list[str] = []

    def on_response(response):
        url = response.url
        if ".m3u8" in url or ".mp4" in url:
            captured.append(url)
            logger.info("[Level 3] 捕获到视频流: %s", url[:120])

    page.on("response", on_response)

    try:
        page.goto(play_url, wait_until="domcontentloaded")
        # 等待一段时间让 JS 加载播放器并发出请求
        timeout = cfg.get("browser", {}).get("timeout_ms", 30000)
        page.wait_for_timeout(min(timeout, 15000))

        # 尝试点击播放按钮（有些页面需要手动触发）
        for btn_sel in [
            "button:has-text('播放')",
            ".vjs-big-play-button",
            "video",
            "div.player",
        ]:
            btn = page.query_selector(btn_sel)
            if btn:
                try:
                    btn.click()
                    page.wait_for_timeout(5000)
                except Exception:
                    pass
                break

    except PwTimeout:
        logger.error("[Level 3] 页面加载超时: %s", play_url)
    except Exception as e:
        logger.error("[Level 3] 页面访问异常: %s — %s", play_url, e)
    finally:
        page.remove_listener("response", on_response)

    if captured:
        # 优先返回 m3u8
        m3u8_list = [u for u in captured if ".m3u8" in u]
        best = m3u8_list[0] if m3u8_list else captured[0]
        logger.info("[Level 3] 最终视频源: %s", best[:120])
        return best

    logger.warning("[Level 3] 未捕获到视频流: %s", play_url)
    return None


# ──────────────────────────────────────────────
# 视频下载（yt-dlp）+ task 文件夹 + meta.json
# ──────────────────────────────────────────────
def download_video(source_url: str, title: str, page_url: str = "", description: str = "") -> Path | None:
    """调用 yt-dlp 下载视频到 downloads/task_标题/ 子文件夹，并生成 meta.json。

    返回 task 文件夹路径（成功时），失败返回 None。
    """
    import yt_dlp
    import json as _json

    DOWNLOAD_DIR.mkdir(exist_ok=True)

    safe_title = sanitize_filename(title)
    task_dir = DOWNLOAD_DIR / f"task_{safe_title}"
    task_dir.mkdir(exist_ok=True)

    output_path = str(task_dir / f"{safe_title}.%(ext)s")
    ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()

    ydl_opts = {
        "outtmpl": output_path,
        "no_check_certificates": True,
        "ffmpeg_location": ffmpeg_path,
        # ── 调试与进度 ──
        "verbose": True,
        "quiet": False,
        # ── 重试机制 ──
        "retries": 10,
        "fragment_retries": 10,
        "retry_sleep_functions": {"fragment": lambda n: 5},
        "buffersize": 1024 * 256,
        # ── 多线程加速（使用 aria2c 作为外部下载器）──
        "external_downloader": "aria2c",
        "external_downloader_args": [
            "--min-split-size=1M",
            "--max-connection-per-server=16",
            "--split=16",
        ],
    }

    logger.info("[下载] 开始: %s → %s", safe_title, source_url[:100])

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([source_url])
        logger.info("[下载] 成功: %s", safe_title)
    except Exception as e:
        logger.error("[下载] 异常: %s — %s", safe_title, e)
        return None

    # ── 生成 meta.json ──
    meta = {
        "title": title,
        "description": description,
        "page_url": page_url,
        "source_url": source_url,
    }
    meta_path = task_dir / "meta.json"
    try:
        with open(meta_path, "w", encoding="utf-8") as f:
            _json.dump(meta, f, ensure_ascii=False, indent=2)
        logger.info("[meta] 已生成: %s", meta_path)
    except Exception as e:
        logger.error("[meta] 写入失败: %s — %s", meta_path, e)

    return task_dir


# ──────────────────────────────────────────────
# 主抓取流程
# ──────────────────────────────────────────────
def run_crawl(cfg: dict, conn: sqlite3.Connection):
    """单次抓取：遍历所有分类页，增量处理每一部影片。"""
    categories = cfg.get("categories", [])
    if not categories:
        logger.warning("配置文件中未定义任何分类页 (categories)")
        return

    launch_args = build_persistent_context_args(cfg)
    timeout = cfg.get("browser", {}).get("timeout_ms", 30000)

    with sync_playwright() as pw:
        # 使用持久化上下文：直接用真实 Chrome 配置，Cookie/状态自动持久化在 chrome_data/
        context = pw.chromium.launch_persistent_context(**launch_args)
        context.set_default_timeout(timeout)
        page = context.pages[0] if context.pages else context.new_page()

        for cat_url in categories:
            try:
                movies = crawl_category(page, cat_url)
            except Exception as e:
                logger.error("[Level 1] 分类页抓取失败: %s — %s", cat_url, e)
                continue

            for movie in movies:
                movie_url = movie["url"]
                movie_title = movie["title"]

                # ── 增量去重 ──
                if is_known(conn, movie_url):
                    logger.debug("已存在，跳过: %s", movie_title)
                    continue

                random_sleep(cfg)

                # ── Level 2: 动态嗅探 ──
                try:
                    play_url = sniff_page(page, movie_url)
                except Exception as e:
                    logger.error(
                        "[Level 2] 嗅探失败: %s — %s", movie_url, e
                    )
                    continue

                if not play_url:
                    logger.warning("无法获取播放链接，跳过: %s", movie_title)
                    continue

                random_sleep(cfg)

                # ── Level 3: 视频源提取 ──
                try:
                    source_url = extract_video_source(page, play_url, cfg)
                except Exception as e:
                    logger.error(
                        "[Level 3] 视频源提取失败: %s — %s", play_url, e
                    )
                    continue

                if source_url:
                    save_movie(conn, movie_url, movie_title, source_url)
                    # 立即下载，失败不影响后续爬取
                    try:
                        download_video(source_url, movie_title, page_url=movie_url)
                    except Exception as e:
                        logger.error("[下载] 调用异常，继续下一部: %s — %s", movie_title, e)
                else:
                    # 即使没拿到源，也记录 URL 避免重复访问
                    save_movie(conn, movie_url, movie_title, "")

        # 持久化上下文的 Cookie / 状态已自动保存在 chrome_data/ 目录中
        context.close()

    logger.info("本轮抓取完成")


# ──────────────────────────────────────────────
# 定时调度
# ──────────────────────────────────────────────
def main():
    cfg = load_config()
    conn = init_db()
    interval = cfg.get("schedule", {}).get("interval_minutes", 30)

    logger.info(
        "爬虫启动 | 抓取间隔: %d 分钟 | 分类数: %d",
        interval,
        len(cfg.get("categories", [])),
    )

    try:
        while True:
            try:
                run_crawl(cfg, conn)
            except Exception as e:
                logger.critical("抓取循环异常: %s", e, exc_info=True)

            logger.info("下次抓取将在 %d 分钟后开始...", interval)
            time.sleep(interval * 60)
    except KeyboardInterrupt:
        logger.info("收到终止信号，爬虫退出")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
