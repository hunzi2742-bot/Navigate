"""
流水线控制器 — 项目总入口
=========================
读取 config.yaml 中 pipeline.enable_auto 开关:
  - false: 打印提示，建议单独运行 spider.py 或 tg_uploader.py
  - true:  启动自动流水线 — 抓取 → 检测 task 文件夹 → 上传 → 清理
"""

import json
import logging
import shutil
import sys
import time
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).parent / "config.yaml"
DOWNLOAD_DIR = Path(__file__).parent / "downloads"


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _find_pending_tasks() -> list[Path]:
    """扫描 downloads/ 下包含 meta.json 的 task 文件夹。"""
    if not DOWNLOAD_DIR.exists():
        return []
    pending = []
    for child in sorted(DOWNLOAD_DIR.iterdir()):
        if child.is_dir() and child.name.startswith("task_"):
            if (child / "meta.json").exists():
                pending.append(child)
    return pending


def _run_pipeline(cfg: dict):
    """单次流水线：抓取 → 上传 → 清理。"""
    from spider import run_crawl, init_db
    from tg_uploader import upload_task_folder

    conn = init_db()
    try:
        # Step 1: 抓取
        logger.info("[Pipeline] ===== 开始抓取 =====")
        run_crawl(cfg, conn)
    finally:
        conn.close()

    # Step 2: 检测待上传的 task 文件夹
    pending = _find_pending_tasks()
    if not pending:
        logger.info("[Pipeline] 本轮无新 task 需要上传")
        return

    logger.info("[Pipeline] 发现 %d 个待上传 task", len(pending))

    # Step 3: 逐个上传并清理
    for task_dir in pending:
        logger.info("[Pipeline] 正在上传: %s", task_dir.name)
        ok = upload_task_folder(task_dir, cfg)
        if ok:
            logger.info("[Pipeline] 上传成功，清理: %s", task_dir.name)
            try:
                shutil.rmtree(task_dir)
            except Exception as e:
                logger.error("[Pipeline] 清理失败: %s — %s", task_dir, e)
        else:
            logger.warning("[Pipeline] 上传失败，保留: %s", task_dir.name)


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )

    cfg = load_config()
    enable_auto = cfg.get("pipeline", {}).get("enable_auto", False)

    if not enable_auto:
        print("=" * 50)
        print("  自动流水线已关闭 (pipeline.enable_auto = false)")
        print("  请单独运行以下模块进行测试:")
        print("    python spider.py       — 运行爬虫")
        print("    python tg_uploader.py  — 弹出文件选择框上传测试")
        print("=" * 50)
        return

    interval = cfg.get("schedule", {}).get("interval_minutes", 30)

    logger.info(
        "[Pipeline] 自动流水线已启动 | 间隔: %d 分钟",
        interval,
    )

    try:
        while True:
            try:
                _run_pipeline(cfg)
            except Exception as e:
                logger.critical("[Pipeline] 流水线异常: %s", e, exc_info=True)

            logger.info("[Pipeline] 下一轮将在 %d 分钟后开始...", interval)
            time.sleep(interval * 60)
    except KeyboardInterrupt:
        logger.info("[Pipeline] 收到终止信号，流水线退出")


if __name__ == "__main__":
    main()
