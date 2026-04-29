"""
Telegram 大文件上传模块 — 双擎智能路由
======================================
根据 config.yaml 中 telegram.api_id / api_hash 是否为空，
自动选择上传引擎：

  MODE = "PYROGRAM"  →  MTProto 协议，支持最大 2GB
  MODE = "HTTP"      →  基础 Bot API，仅支持 50MB

用法：
  1. 作为模块调用: upload_task_folder(task_folder_path)
  2. 独立测试运行: python tg_uploader.py  → 弹出文件选择框
"""

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yaml

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# 常量
# ──────────────────────────────────────────────
CONFIG_PATH = Path(__file__).parent / "config.yaml"

# HTTP 模式上限（Telegram Bot API 官方限制）
HTTP_MAX_BYTES = 50 * 1024 * 1024  # 50 MB

# Pyrogram 模式上限（Telegram 协议物理极限）
PYROGRAM_MAX_BYTES = 2000 * 1024 * 1024  # 2000 MB (2 GB)

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".flv", ".mov", ".wmv", ".ts", ".webm"}

# 运行时确定的引擎模式（模块加载时由 _detect_mode() 设定）
MODE: str = "UNKNOWN"


# ──────────────────────────────────────────────
# 配置加载 & 引擎路由
# ──────────────────────────────────────────────
def load_config() -> dict:
    """读取 config.yaml 并返回配置字典。"""
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _detect_mode(cfg: dict) -> str:
    """检测 telegram.api_id / api_hash 是否已填写，决定引擎模式。

    - api_id 和 api_hash 均非空 → PYROGRAM（MTProto，大文件支持）
    - 其中任一为空               → HTTP（基础 Bot API，50MB 封顶）
    """
    tg = cfg.get("telegram", {})
    api_id = str(tg.get("api_id", "") or "").strip()
    api_hash = str(tg.get("api_hash", "") or "").strip()

    if api_id and api_hash:
        return "PYROGRAM"
    return "HTTP"


# ──────────────────────────────────────────────
# 代理配置解析
# ──────────────────────────────────────────────
def _get_proxy(cfg: dict) -> tuple[dict | None, str | None]:
    """从 config.yaml 解析代理配置，返回 (pyrogram_proxy_dict, raw_url)。

    proxy.enable 为 false 时返回 (None, None)。
    """
    proxy_cfg = cfg.get("proxy", {})
    if not proxy_cfg.get("enable", False):
        return None, None

    proxy_url = proxy_cfg.get("url", "")
    if not proxy_url:
        return None, None

    parsed = urlparse(proxy_url)
    pyrogram_proxy = {
        "scheme": "socks5",
        "hostname": parsed.hostname,
        "port": parsed.port,
    }
    return pyrogram_proxy, proxy_url


# ──────────────────────────────────────────────
# 文案构建工具
# ──────────────────────────────────────────────
def _html_escape(text: str) -> str:
    """转义 HTML 特殊字符，避免 caption 解析出错。"""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _build_caption(meta: dict) -> str:
    """从 meta.json 的字段拼接 HTML 格式推文文案。"""
    title = meta.get("title", "无标题")
    description = meta.get("description", "")
    page_url = meta.get("page_url", "")

    lines = [f"<b>{_html_escape(title)}</b>"]
    if description:
        lines.append("")
        lines.append(_html_escape(description))
    if page_url:
        lines.append("")
        lines.append(f'  <a href="{page_url}">原始页面</a>')

    return "\n".join(lines)


# ──────────────────────────────────────────────
# 文件探测
# ──────────────────────────────────────────────
def _find_video_file(task_dir: Path) -> Path | None:
    """在 task 文件夹中找到第一个视频文件。"""
    for f in sorted(task_dir.iterdir()):
        if f.is_file() and f.suffix.lower() in VIDEO_EXTS:
            return f
    return None


def _fmt_size(n_bytes: int) -> str:
    """将字节数格式化为人类可读的大小字符串。"""
    for unit in ("B", "KB", "MB", "GB"):
        if n_bytes < 1024:
            return f"{n_bytes:.1f} {unit}"
        n_bytes /= 1024
    return f"{n_bytes:.1f} TB"


# ──────────────────────────────────────────────
# 缩略图提取
# ──────────────────────────────────────────────
def _extract_thumbnail(video_path: Path) -> str | None:
    """提取视频第一帧作为缩略图，返回临时 JPG 路径；失败返回 None。"""
    try:
        import cv2
    except ImportError:
        logger.warning("opencv-python 未安装，跳过缩略图提取。")
        return None

    cap = cv2.VideoCapture(str(video_path))
    try:
        if not cap.isOpened():
            logger.warning("无法打开视频文件，跳过缩略图: %s", video_path)
            return None

        ret, frame = cap.read()
        if not ret or frame is None:
            logger.warning("无法读取视频首帧，跳过缩略图: %s", video_path)
            return None

        # 缩放到宽度 320px，保持比例
        h, w = frame.shape[:2]
        if w > 320:
            scale = 320 / w
            frame = cv2.resize(frame, (320, int(h * scale)))

        tmp = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
        tmp.close()
        cv2.imwrite(tmp.name, frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        logger.info("缩略图已提取: %s", tmp.name)
        return tmp.name
    finally:
        cap.release()


# ──────────────────────────────────────────────
# 视频元数据读取
# ──────────────────────────────────────────────
def _get_video_info(video_path: Path) -> dict:
    """获取视频的 duration (秒, int), width, height。

    优先使用 ffprobe，回退到 cv2。
    """
    # 方案 1: ffprobe（最可靠）
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            result = subprocess.run(
                [
                    ffprobe, "-v", "quiet",
                    "-print_format", "json",
                    "-show_format", "-show_streams",
                    str(video_path),
                ],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0:
                info = json.loads(result.stdout)
                duration = int(float(info["format"].get("duration", 0)))
                # 找到视频流取宽高
                for s in info.get("streams", []):
                    if s.get("codec_type") == "video":
                        return {
                            "duration": duration,
                            "width": int(s.get("width", 0)),
                            "height": int(s.get("height", 0)),
                        }
        except Exception as e:
            logger.warning("ffprobe 读取视频信息失败: %s", e)

    # 方案 2: cv2 回退
    try:
        import cv2
        cap = cv2.VideoCapture(str(video_path))
        try:
            fps = cap.get(cv2.CAP_PROP_FPS)
            frames = cap.get(cv2.CAP_PROP_FRAME_COUNT)
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            duration = int(frames / fps) if fps > 0 else 0
            return {"duration": duration, "width": w, "height": h}
        finally:
            cap.release()
    except Exception as e:
        logger.warning("cv2 读取视频信息失败: %s", e)

    return {"duration": 0, "width": 0, "height": 0}


# ──────────────────────────────────────────────
# ffmpeg Fast Start（moov atom 前移）
# ──────────────────────────────────────────────
def _fast_start(video_path: Path) -> Path:
    """用 ffmpeg 将 moov atom 移到文件头（mp4/mov），返回处理后路径。

    非 mp4/mov 或 ffmpeg 不可用时直接返回原路径。
    """
    if video_path.suffix.lower() not in {".mp4", ".mov"}:
        return video_path

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return video_path

    tmp = tempfile.NamedTemporaryFile(suffix=video_path.suffix, delete=False)
    tmp.close()

    try:
        result = subprocess.run(
            [
                ffmpeg, "-y", "-i", str(video_path),
                "-c", "copy", "-movflags", "+faststart",
                tmp.name,
            ],
            capture_output=True, timeout=600,
        )
        if result.returncode == 0 and os.path.getsize(tmp.name) > 0:
            logger.info("Fast Start 完成: %s → %s", video_path.name, tmp.name)
            return Path(tmp.name)
        else:
            os.remove(tmp.name)
            return video_path
    except Exception as e:
        logger.warning("Fast Start 失败，使用原始文件: %s", e)
        if os.path.exists(tmp.name):
            os.remove(tmp.name)
        return video_path


# ──────────────────────────────────────────────
def _upload_via_http(
    video_path: Path,
    caption: str,
    channel_id: str,
    cfg: dict,
) -> bool:
    """使用 requests.post 调用 Telegram Bot API sendVideo。

    前置拦截：文件 > 50MB 时直接阻断并提示用户开启 Pyrogram。
    """
    import requests

    bot_token = cfg["telegram"]["bot_token"]
    file_size = video_path.stat().st_size

    # ── 前置拦截：文件大小校验 ──
    if file_size > HTTP_MAX_BYTES:
        logger.error(
            "[HTTP] 文件大小 %s 超出 HTTP 模式 50MB 上限！"
            "请在 config.yaml 中填入 telegram.api_id 和 telegram.api_hash "
            "以开启 Pyrogram 大文件支持。",
            _fmt_size(file_size),
        )
        return False

    logger.info(
        "[HTTP] 文件大小 %s — 未超限，开始上传...", _fmt_size(file_size)
    )

    url = f"https://api.telegram.org/bot{bot_token}/sendVideo"

    _, proxy_url = _get_proxy(cfg)
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

    info = _get_video_info(video_path)

    try:
        with open(video_path, "rb") as f:
            resp = requests.post(
                url,
                data={
                    "chat_id": channel_id,
                    "caption": caption,
                    "parse_mode": "HTML",
                    "supports_streaming": True,
                    "duration": info["duration"],
                    "width": info["width"],
                    "height": info["height"],
                },
                files={"video": (video_path.name, f)},
                proxies=proxies,
                timeout=600,
            )

        if resp.status_code == 200 and resp.json().get("ok"):
            logger.info("[HTTP] 上传成功: %s", video_path.name)
            return True
        else:
            logger.error(
                "[HTTP] 上传失败 (HTTP %d): %s",
                resp.status_code,
                resp.text[:300],
            )
            return False

    except Exception as e:
        logger.error("[HTTP] 上传异常: %s — %s", video_path.name, e)
        return False


# ──────────────────────────────────────────────
# 引擎 B — Pyrogram 全速引擎（支持 2GB）
# ──────────────────────────────────────────────
def _upload_via_pyrogram(
    video_path: Path,
    caption: str,
    channel_id: str,
    cfg: dict,
) -> bool:
    """使用 Pyrogram（MTProto 协议）上传大文件。

    前置拦截：文件 > 2GB 时阻断，这是 Telegram 协议物理极限。
    """
    from pyrogram import Client
    from pyrogram.enums import ParseMode

    tg = cfg["telegram"]
    api_id = int(tg["api_id"])
    api_hash = tg["api_hash"]
    bot_token = tg["bot_token"]

    file_size = video_path.stat().st_size

    # ── 前置拦截：文件大小校验 ──
    if file_size > PYROGRAM_MAX_BYTES:
        logger.error(
            "[Pyrogram] 文件大小 %s 超出 Telegram 2GB 物理极限，无法上传。",
            _fmt_size(file_size),
        )
        return False

    logger.info(
        "[Pyrogram] 文件大小 %s — 未超限，开始上传...", _fmt_size(file_size)
    )

    session_name = str(Path(__file__).parent / "tg_bot_session")

    proxy_dict, _ = _get_proxy(cfg)
    if proxy_dict:
        logger.info("[Pyrogram] 使用代理: %s", proxy_dict)

    # ── Fast Start & 元数据 ──
    upload_path = _fast_start(video_path)
    info = _get_video_info(upload_path)
    logger.info(
        "[Pyrogram] 视频信息: %ds, %dx%d",
        info["duration"], info["width"], info["height"],
    )

    thumb_path = _extract_thumbnail(upload_path)

    def _progress(current: int, total: int):
        pct = current * 100 / total
        bar_len = 30
        filled = int(bar_len * current / total)
        bar = "█" * filled + "░" * (bar_len - filled)
        sys.stdout.write(
            f"\r[Pyrogram] |{bar}| {pct:5.1f}%  "
            f"({_fmt_size(current)} / {_fmt_size(total)})"
        )
        sys.stdout.flush()
        if current >= total:
            sys.stdout.write("\n")

    try:
        client = Client(
            name=session_name,
            api_id=api_id,
            api_hash=api_hash,
            bot_token=bot_token,
            proxy=proxy_dict,
            sleep_threshold=60,
        )
        client.start()
        try:
            kwargs = dict(
                chat_id=channel_id,
                video=str(upload_path),
                caption=caption,
                parse_mode=ParseMode.HTML,
                supports_streaming=True,
                progress=_progress,
                duration=info["duration"],
                width=info["width"],
                height=info["height"],
            )
            if thumb_path:
                kwargs["thumb"] = thumb_path
            client.send_video(**kwargs)
            logger.info("[Pyrogram] 上传成功: %s", video_path.name)
            return True
        finally:
            client.stop()
    except Exception as e:
        logger.error("[Pyrogram] 上传异常: %s — %s", video_path.name, e)
        return False
    finally:
        if thumb_path and os.path.exists(thumb_path):
            os.remove(thumb_path)
        if upload_path != video_path and os.path.exists(upload_path):
            os.remove(upload_path)


# ──────────────────────────────────────────────
# 统一对外接口
# ──────────────────────────────────────────────
def upload_video(
    video_path: Path,
    caption: str,
    channel_id: str,
    cfg: dict,
) -> bool:
    """根据 MODE 自动路由到对应引擎执行上传。

    这是所有上传操作的内部统一调度点。
    """
    mode = _detect_mode(cfg)

    if mode == "PYROGRAM":
        logger.info("[TG] 引擎模式: 【高速 Pyrogram 引擎】(MTProto, 上限 2GB)")
        return _upload_via_pyrogram(video_path, caption, channel_id, cfg)
    else:
        logger.info("[TG] 引擎模式: 【基础 HTTP 后备引擎】(Bot API, 上限 50MB)")
        return _upload_via_http(video_path, caption, channel_id, cfg)


def upload_task_folder(task_folder: str | Path, cfg: dict | None = None) -> bool:
    """上传指定 task 文件夹中的视频到 Telegram 频道。

    这是对外暴露的统一入口，供 main.py 流水线调用。

    Args:
        task_folder: task 文件夹路径，内含视频文件和 meta.json
        cfg:         可选配置字典；不传则自动从 config.yaml 加载

    Returns:
        True  表示上传成功
        False 表示上传失败或参数校验不通过
    """
    if cfg is None:
        cfg = load_config()

    task_dir = Path(task_folder)
    if not task_dir.is_dir():
        logger.error("task 文件夹不存在: %s", task_dir)
        return False

    # ── 读取 meta.json ──
    meta_path = task_dir / "meta.json"
    if not meta_path.exists():
        logger.error("meta.json 不存在: %s", meta_path)
        return False

    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    # ── 查找视频文件 ──
    video_path = _find_video_file(task_dir)
    if video_path is None:
        logger.error("task 文件夹中未找到视频文件: %s", task_dir)
        return False

    # ── 读取 channel_id ──
    channel_id = cfg.get("telegram", {}).get("channel_id", "")
    if not channel_id:
        logger.error("telegram.channel_id 未配置")
        return False

    # ── 拼接文案并路由上传 ──
    caption = _build_caption(meta)
    return upload_video(video_path, caption, channel_id, cfg)


# ──────────────────────────────────────────────
# 独立测试入口
# ──────────────────────────────────────────────
def _pick_file_and_upload():
    """tkinter 弹出文件选择框，选择本地视频后自动路由上传。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()

    file_path = filedialog.askopenfilename(
        title="选择要上传的视频文件",
        filetypes=[
            ("视频文件", "*.mp4 *.mkv *.avi *.flv *.mov *.wmv *.ts *.webm"),
            ("所有文件", "*.*"),
        ],
    )
    root.destroy()

    if not file_path:
        print("未选择文件，退出。")
        return

    file_path = Path(file_path)
    cfg = load_config()

    # 检测并显示当前引擎模式
    mode = _detect_mode(cfg)
    if mode == "PYROGRAM":
        print("引擎模式: 【高速 Pyrogram 引擎】(MTProto, 上限 2GB)")
    else:
        print("引擎模式: 【基础 HTTP 后备引擎】(Bot API, 上限 50MB)")

    channel_id = cfg.get("telegram", {}).get("channel_id", "")
    if not channel_id:
        print("错误: telegram.channel_id 未配置")
        return

    # 构建临时文案
    meta = {"title": file_path.stem, "description": "", "page_url": ""}
    caption = _build_caption(meta)

    print(f"正在上传: {file_path.name} → Telegram 频道 {channel_id} ...")

    ok = upload_video(file_path, caption, channel_id, cfg)
    if ok:
        print(f"上传成功: {file_path.name}")
    else:
        print(f"上传失败: {file_path.name}")


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    _pick_file_and_upload()
