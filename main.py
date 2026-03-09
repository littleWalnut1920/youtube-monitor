"""多频道视频监控 - 主程序（Bilibili + YouTube）"""
import json
import logging
import sys
import threading
from datetime import datetime
from pathlib import Path

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, render_template, jsonify, request

from crawler import (
    check_for_updates,
    fetch_transcript,
    build_summary_text,
    load_videos,
    save_videos,
    fetch_channel_videos,
)
from youtube_crawler import (
    check_yt_for_updates,
    fetch_yt_transcript,
    build_yt_summary_text,
    load_yt_videos,
    save_yt_videos,
    fetch_yt_channel_videos,
)
from summarizer import generate_summary

# 日志配置
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(
            Path(__file__).parent / "data" / "monitor.log",
            encoding="utf-8",
        ),
    ],
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

CONFIG_FILE = Path(__file__).parent / "config.yaml"


@app.template_filter("format_duration")
def format_duration(seconds):
    """将秒数格式化为 HH:MM:SS 或 MM:SS"""
    if not seconds:
        return ""
    seconds = int(seconds)
    h, m, s = seconds // 3600, (seconds % 3600) // 60, seconds % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


app.jinja_env.globals["format_duration"] = format_duration
_bilibili_lock = threading.Lock()
_youtube_lock = threading.Lock()


def load_config():
    """加载配置"""
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


# ==================== 通用处理 ====================

def _process_video(video, config, platform="bilibili"):
    """处理单个视频：获取字幕/音频转录并生成摘要"""
    if platform == "youtube":
        transcript = fetch_yt_transcript(config, video)
    else:
        transcript = fetch_transcript(config, video)

    # 如果没有字幕，且配置了DashScope，尝试音频转录
    if not transcript and config.get("dashscope_api_key"):
        try:
            from transcriber import transcribe_video
            # YouTube 需要通过代理获取音频
            if platform == "youtube":
                video["_proxy"] = config.get("youtube_proxy")
            logger.info("无字幕，尝试音频转录: %s", video["id"])
            transcript = transcribe_video(video, config)
        except Exception as e:
            logger.error("音频转录失败 %s: %s", video["id"], e)

    # 构建摘要输入文本
    if platform == "youtube":
        summary_text = build_yt_summary_text(video, transcript)
    else:
        summary_text = build_summary_text(video, transcript)

    if transcript:
        video["transcript"] = transcript[:10000]
        video["has_audio_transcript"] = True
    else:
        video["transcript"] = ""
        video["has_audio_transcript"] = False

    if summary_text:
        video["summary"] = generate_summary(summary_text, config)
    else:
        video["summary"] = video.get("title", "暂无内容")

    video["discovered_at"] = datetime.now().isoformat()
    video["is_new"] = True


# ==================== Bilibili 调度 ====================

def run_bilibili_check():
    """执行一次B站检查"""
    if not _bilibili_lock.acquire(blocking=False):
        logger.info("[B站] 上一次检查还在进行中，跳过")
        return

    try:
        config = load_config()
        new_videos, data, fetched = check_for_updates(config)

        if not fetched:
            logger.warning("[B站] 未能获取到视频列表")
            return

        if not new_videos:
            logger.info("[B站] 没有新视频")
            data["last_check"] = datetime.now().isoformat()
            save_videos(data)
            return

        logger.info("[B站] 发现 %d 个新视频！", len(new_videos))

        for video in new_videos:
            logger.info("[B站] 新视频: %s", video["title"])
            _process_video(video, config, "bilibili")

        data["videos"] = new_videos + data["videos"]
        max_videos = config.get("max_videos", 100)
        data["videos"] = data["videos"][:max_videos]
        data["last_check"] = datetime.now().isoformat()
        save_videos(data)

        logger.info("[B站] 检查完成，已保存 %d 个新视频", len(new_videos))

    except Exception as e:
        logger.error("[B站] 检查过程中出错: %s", e, exc_info=True)
    finally:
        _bilibili_lock.release()


# ==================== YouTube 调度 ====================

def run_youtube_check():
    """执行一次YouTube检查"""
    if not _youtube_lock.acquire(blocking=False):
        logger.info("[YouTube] 上一次检查还在进行中，跳过")
        return

    try:
        config = load_config()
        new_videos, data, fetched = check_yt_for_updates(config)

        if not fetched:
            logger.warning("[YouTube] 未能获取到视频列表")
            return

        if not new_videos:
            logger.info("[YouTube] 没有新视频")
            data["last_check"] = datetime.now().isoformat()
            save_yt_videos(data)
            return

        logger.info("[YouTube] 发现 %d 个新视频！", len(new_videos))

        for video in new_videos:
            logger.info("[YouTube] 新视频: %s", video["title"])
            _process_video(video, config, "youtube")

        data["videos"] = new_videos + data["videos"]
        max_videos = config.get("max_videos", 100)
        data["videos"] = data["videos"][:max_videos]
        data["last_check"] = datetime.now().isoformat()
        save_yt_videos(data)

        logger.info("[YouTube] 检查完成，已保存 %d 个新视频", len(new_videos))

    except Exception as e:
        logger.error("[YouTube] 检查过程中出错: %s", e, exc_info=True)
    finally:
        _youtube_lock.release()


# ==================== 路由 ====================

@app.route("/")
def index():
    """H5主页面 - 默认显示B站tab"""
    return _render_page("bilibili")


@app.route("/youtube")
def youtube_page():
    """YouTube tab 页面"""
    return _render_page("youtube")


def _render_page(active_tab):
    """渲染页面，带 tab 信息"""
    config = load_config()

    # B站数据
    bili_data = load_videos()
    bili_videos = bili_data.get("videos", [])
    for v in bili_videos:
        if v.get("thumbnail"):
            v["thumbnail_proxy"] = f"/api/thumb/{v['id']}"

    # YouTube数据
    yt_data = load_yt_videos()
    yt_videos = yt_data.get("videos", [])

    return render_template(
        "index.html",
        active_tab=active_tab,
        bili_videos=bili_videos,
        bili_last_check=bili_data.get("last_check"),
        yt_videos=yt_videos,
        yt_last_check=yt_data.get("last_check"),
        uploader_name=config.get("uploader_name", ""),
        mid=config.get("mid", ""),
        yt_channel_name=config.get("youtube_channel_name", "Best Partners TV"),
    )


@app.route("/api/thumb/<video_id>")
def api_thumb(video_id):
    """代理B站缩略图，绕过防盗链"""
    import requests as req
    data = load_videos()
    thumb_url = ""
    for v in data.get("videos", []):
        if v["id"] == video_id:
            thumb_url = v.get("thumbnail", "")
            break
    if not thumb_url:
        return "", 404
    thumb_url = thumb_url.replace("http://", "https://")
    try:
        resp = req.get(thumb_url, headers={
            "Referer": "https://www.bilibili.com",
            "User-Agent": "Mozilla/5.0",
        }, timeout=10)
        from flask import Response
        return Response(resp.content, content_type=resp.headers.get("Content-Type", "image/jpeg"))
    except Exception:
        return "", 502


@app.route("/api/videos")
def api_videos():
    """B站视频数据API"""
    data = load_videos()
    return jsonify(data)


@app.route("/api/yt_videos")
def api_yt_videos():
    """YouTube视频数据API"""
    data = load_yt_videos()
    return jsonify(data)


@app.route("/api/check", methods=["POST"])
def api_manual_check():
    """手动触发检查"""
    platform = request.args.get("platform", "bilibili")
    if platform == "youtube":
        threading.Thread(target=run_youtube_check, daemon=True).start()
    else:
        threading.Thread(target=run_bilibili_check, daemon=True).start()
    return jsonify({"status": "ok", "message": f"{platform} 检查已触发"})


@app.route("/api/mark_read/<video_id>", methods=["POST"])
def api_mark_read(video_id):
    """标记视频为已读"""
    platform = request.args.get("platform", "bilibili")

    if platform == "youtube":
        data = load_yt_videos()
        for v in data["videos"]:
            if v["id"] == video_id:
                v["is_new"] = False
                break
        save_yt_videos(data)
    else:
        data = load_videos()
        for v in data["videos"]:
            if v["id"] == video_id:
                v["is_new"] = False
                break
        save_videos(data)
    return jsonify({"status": "ok"})


# ==================== 初始化 ====================

def initial_bilibili_check(config):
    """B站首次初始化"""
    data = load_videos()
    if not data["videos"]:
        logger.info("[B站] 首次运行，正在获取UP主视频列表...")
        fetched = fetch_channel_videos(config, limit=10)
        if fetched:
            for video in fetched:
                _process_video(video, config, "bilibili")
            data["videos"] = fetched
            data["last_check"] = datetime.now().isoformat()
            save_videos(data)
            logger.info("[B站] 初始化完成，获取了 %d 个视频", len(fetched))


def initial_youtube_check(config):
    """YouTube首次初始化"""
    data = load_yt_videos()
    if not data["videos"]:
        logger.info("[YouTube] 首次运行，正在获取频道视频列表...")
        fetched = fetch_yt_channel_videos(config, limit=10)
        if fetched:
            for video in fetched:
                _process_video(video, config, "youtube")
            data["videos"] = fetched
            data["last_check"] = datetime.now().isoformat()
            save_yt_videos(data)
            logger.info("[YouTube] 初始化完成，获取了 %d 个视频", len(fetched))


def main():
    config = load_config()
    bili_interval = config.get("check_interval_minutes", 60)
    yt_interval = config.get("youtube_check_interval_minutes", 60)
    port = config.get("web_port", 8686)

    (Path(__file__).parent / "data").mkdir(exist_ok=True)

    # B站初始化
    threading.Thread(target=initial_bilibili_check, args=(config,), daemon=True).start()

    # YouTube初始化（稍微延迟，避免同时争抢资源）
    def delayed_yt_init():
        import time
        time.sleep(5)
        initial_youtube_check(config)

    threading.Thread(target=delayed_yt_init, daemon=True).start()

    scheduler = BackgroundScheduler()
    scheduler.add_job(run_bilibili_check, "interval", minutes=bili_interval, id="bilibili_check")
    scheduler.add_job(run_youtube_check, "interval", minutes=yt_interval, id="youtube_check")
    scheduler.start()
    logger.info("定时任务已启动: B站每%d分钟, YouTube每%d分钟", bili_interval, yt_interval)

    logger.info("H5页面地址: http://localhost:%d", port)
    try:
        app.run(host="0.0.0.0", port=port, debug=False)
    except KeyboardInterrupt:
        scheduler.shutdown()
        logger.info("程序已停止")


if __name__ == "__main__":
    main()
