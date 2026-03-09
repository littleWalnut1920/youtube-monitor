"""YouTube频道监控 - 爬虫模块（多频道版）"""
import json
import logging
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "data"


def _data_file(channel_key):
    """返回频道对应的数据文件路径"""
    return DATA_DIR / f"{channel_key}.json"


def load_yt_videos(channel_key="yt_default"):
    """加载YouTube已知视频列表"""
    fpath = _data_file(channel_key)
    if fpath.exists():
        with open(fpath, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"videos": [], "last_check": None}


def save_yt_videos(data, channel_key="yt_default"):
    """保存YouTube视频列表"""
    DATA_DIR.mkdir(exist_ok=True)
    fpath = _data_file(channel_key)
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _yt_dlp_cmd(proxy, extra_args):
    """构建带代理的 yt-dlp 命令"""
    cmd = [sys.executable, "-m", "yt_dlp"]
    if proxy:
        cmd.extend(["--proxy", proxy])
    cmd.extend(["--no-warnings", "--socket-timeout", "20"])
    cmd.extend(extra_args)
    return cmd


def _is_within_days(upload_date_str, days=1):
    """判断 upload_date (YYYYMMDD) 是否在最近 N 天内"""
    if not upload_date_str or len(upload_date_str) < 8:
        return True  # 无日期信息则保留
    try:
        upload_dt = datetime.strptime(upload_date_str[:8], "%Y%m%d")
        cutoff = datetime.now() - timedelta(days=days)
        return upload_dt >= cutoff.replace(hour=0, minute=0, second=0)
    except ValueError:
        return True


def fetch_yt_channel_videos(channel_info, config, limit=10):
    """通过 yt-dlp 获取 YouTube 频道最新视频列表

    Args:
        channel_info: 频道信息字典，包含 url, name, recent_days
        config: 全局配置
        limit: 获取数量
    """
    channel_url = channel_info.get("url", "")
    days = channel_info.get("recent_days", config.get("youtube_recent_days", 1))
    proxy = config.get("youtube_proxy")
    logger.info("正在获取YouTube频道视频: %s (最近%d天)", channel_url, days)

    # Step 1: 获取频道视频ID列表（flat-playlist 速度快）
    cmd = _yt_dlp_cmd(proxy, [
        "--flat-playlist", "--playlist-end", str(limit),
        "--dump-json",
        channel_url,
    ])

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=120,
            encoding="utf-8", errors="replace"
        )
        if result.returncode != 0:
            logger.error("获取YouTube频道列表失败: %s", result.stderr[:300])
            return []

        lines = [l for l in result.stdout.strip().split("\n") if l.strip()]
        video_ids = []
        for line in lines:
            try:
                d = json.loads(line)
                vid = d.get("id")
                if vid:
                    video_ids.append(vid)
            except json.JSONDecodeError:
                continue

        logger.info("获取到 %d 个YouTube视频ID", len(video_ids))

    except subprocess.TimeoutExpired:
        logger.error("获取YouTube频道列表超时")
        return []
    except Exception as e:
        logger.error("获取YouTube频道列表异常: %s", e)
        return []

    # Step 2: 获取每个视频的详细信息
    videos = []
    for vid in video_ids:
        detail = _fetch_yt_video_detail(vid, proxy)
        if not detail:
            continue
        # 过滤：只保留最近N天的视频
        if not _is_within_days(detail.get("upload_date"), days):
            logger.info("跳过旧视频: %s (%s)", detail["title"][:30], detail.get("upload_date"))
            continue
        videos.append(detail)
        time.sleep(0.5)

    logger.info("最近%d天的YouTube视频: %d 个", days, len(videos))
    return videos


def _fetch_yt_video_detail(video_id, proxy=None):
    """通过 yt-dlp 获取单个YouTube视频详细信息"""
    url = f"https://www.youtube.com/watch?v={video_id}"
    cmd = _yt_dlp_cmd(proxy, [
        "--dump-json", "--skip-download", url,
    ])

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace"
        )
        if result.returncode != 0:
            logger.warning("获取YouTube视频详情失败 %s: %s", video_id, result.stderr[:200])
            return None

        d = json.loads(result.stdout)

        # 提取字幕语言列表
        subtitle_langs = list((d.get("subtitles") or {}).keys())
        auto_caption_langs = list((d.get("automatic_captions") or {}).keys())

        return {
            "id": video_id,
            "title": d.get("title", ""),
            "url": url,
            "duration": d.get("duration"),
            "upload_date": d.get("upload_date", ""),
            "description": d.get("description", ""),
            "thumbnail": d.get("thumbnail", ""),
            "view_count": d.get("view_count"),
            "like_count": d.get("like_count"),
            "uploader": d.get("uploader") or d.get("channel", ""),
            "tags": (d.get("tags") or [])[:10],
            "subtitle_langs": subtitle_langs,
            "auto_caption_langs": auto_caption_langs,
            "platform": "youtube",
        }
    except Exception as e:
        logger.error("获取YouTube视频详情异常 %s: %s", video_id, e)
        return None


def fetch_yt_transcript(config, video):
    """获取YouTube视频字幕（优先手动字幕，其次自动字幕）"""
    video_id = video["id"]
    url = f"https://www.youtube.com/watch?v={video_id}"
    proxy = config.get("youtube_proxy")

    # 优先下载中文手动字幕
    for lang in ["zh-Hans", "zh", "zh-CN", "zh-TW"]:
        text = _download_yt_subtitle(url, lang, proxy, auto=False)
        if text:
            logger.info("YouTube手动字幕获取成功 (%s): %s", lang, video_id)
            return text

    # 尝试英文手动字幕
    text = _download_yt_subtitle(url, "en", proxy, auto=False)
    if text:
        logger.info("YouTube英文字幕获取成功: %s", video_id)
        return text

    # 尝试自动生成的中文字幕
    for lang in ["zh-Hans", "zh", "zh-CN"]:
        text = _download_yt_subtitle(url, lang, proxy, auto=True)
        if text:
            logger.info("YouTube自动字幕获取成功 (%s): %s", lang, video_id)
            return text

    # 尝试自动生成的英文字幕
    text = _download_yt_subtitle(url, "en", proxy, auto=True)
    if text:
        logger.info("YouTube英文自动字幕获取成功: %s", video_id)
        return text

    logger.info("YouTube视频无可用字幕: %s", video_id)
    return None


def _download_yt_subtitle(url, lang, proxy=None, auto=False):
    """下载YouTube字幕并转为纯文本"""
    import tempfile
    import os

    tmpdir = tempfile.mkdtemp()
    output_tmpl = os.path.join(tmpdir, "sub")

    cmd = _yt_dlp_cmd(proxy, [
        "--skip-download",
        "--write-auto-sub" if auto else "--write-sub",
        "--sub-lang", lang,
        "--sub-format", "json3",
        "-o", output_tmpl,
        url,
    ])

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=60,
            encoding="utf-8", errors="replace"
        )

        # 查找生成的字幕文件
        for f in os.listdir(tmpdir):
            if f.endswith(".json3"):
                filepath = os.path.join(tmpdir, f)
                with open(filepath, "r", encoding="utf-8") as fh:
                    sub_data = json.load(fh)

                texts = []
                for event in sub_data.get("events", []):
                    segs = event.get("segs", [])
                    line = "".join(s.get("utf8", "") for s in segs).strip()
                    if line and line != "\n":
                        texts.append(line)

                return " ".join(texts) if texts else None

        return None

    except Exception as e:
        logger.warning("下载YouTube字幕失败 %s: %s", lang, e)
        return None
    finally:
        # 清理临时文件
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)


def build_yt_summary_text(video, transcript=None):
    """构建YouTube视频摘要输入文本"""
    if transcript:
        return transcript

    parts = []
    if video.get("title"):
        parts.append(video["title"])
    if video.get("description"):
        desc = video["description"][:2000]
        if desc != video.get("title"):
            parts.append(desc)
    if video.get("tags"):
        parts.append("Tags: " + ", ".join(video["tags"]))
    return "\n".join(parts) if parts else ""


def check_yt_for_updates(channel_info, config):
    """检查YouTube频道更新

    Args:
        channel_info: 频道信息字典，包含 url, name, recent_days
        config: 全局配置
    """
    channel_key = "yt_" + _channel_id_from_info(channel_info)
    data = load_yt_videos(channel_key)
    known_ids = {v["id"] for v in data["videos"]}

    fetched = fetch_yt_channel_videos(channel_info, config)
    new_videos = []

    for video in fetched:
        if video["id"] and video["id"] not in known_ids:
            new_videos.append(video)

    return new_videos, data, fetched


def _channel_id_from_info(channel_info):
    """从频道信息中提取用于文件命名的安全ID"""
    url = channel_info.get("url", "")
    # 提取 @handle 部分，如 @bestpartners
    if "/@" in url:
        handle = url.split("/@")[1].split("/")[0]
        return handle
    # 提取 /channel/xxx 部分
    if "/channel/" in url:
        return url.split("/channel/")[1].split("/")[0]
    # 回退：使用 name
    name = channel_info.get("name", "unknown")
    return name.replace(" ", "_").lower()
