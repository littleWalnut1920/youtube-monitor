"""多频道视频监控 - 主程序（支持多Bilibili UP主 + 多YouTube频道）"""
import json
import logging
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

import yaml
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, render_template, jsonify, request, Response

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
    _channel_id_from_info,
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

# 每个频道一把锁: channel_key -> Lock
_channel_locks = {}


def _get_lock(channel_key):
    """获取频道锁（线程安全的懒初始化）"""
    if channel_key not in _channel_locks:
        _channel_locks[channel_key] = threading.Lock()
    return _channel_locks[channel_key]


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


def load_config():
    """加载配置"""
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


def _build_channels(config):
    """从配置构建统一的频道列表

    返回列表，每项包含:
        platform: "bilibili" | "youtube"
        channel_key: 唯一标识，如 "bili_1040680334", "yt_bestpartners"
        name: 显示名称
        tab_url: tab 路由地址
        info: 原始频道配置字典
    """
    channels = []

    for ch in config.get("bilibili_channels", []):
        mid = str(ch["mid"])
        channels.append({
            "platform": "bilibili",
            "channel_key": f"bili_{mid}",
            "name": ch.get("name", f"UP主 {mid}"),
            "tab_url": f"/bili/{mid}",
            "info": ch,
        })

    for ch in config.get("youtube_channels", []):
        cid = _channel_id_from_info(ch)
        channels.append({
            "platform": "youtube",
            "channel_key": f"yt_{cid}",
            "name": ch.get("name", cid),
            "tab_url": f"/yt/{cid}",
            "info": ch,
        })

    return channels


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

def run_bilibili_check(channel_info, config_loader):
    """执行一次B站频道检查"""
    channel_key = f"bili_{channel_info['mid']}"
    lock = _get_lock(channel_key)
    name = channel_info.get("name", channel_key)

    if not lock.acquire(blocking=False):
        logger.info("[B站-%s] 上一次检查还在进行中，跳过", name)
        return

    try:
        config = config_loader()
        new_videos, data, fetched = check_for_updates(channel_info, config)

        if not fetched:
            logger.warning("[B站-%s] 未能获取到视频列表", name)
            return

        if not new_videos:
            logger.info("[B站-%s] 没有新视频", name)
            data["last_check"] = datetime.now().isoformat()
            save_videos(data, channel_key)
            return

        logger.info("[B站-%s] 发现 %d 个新视频！", name, len(new_videos))

        for video in new_videos:
            logger.info("[B站-%s] 新视频: %s", name, video["title"])
            _process_video(video, config, "bilibili")

        data["videos"] = new_videos + data["videos"]
        max_videos = config.get("max_videos", 100)
        data["videos"] = data["videos"][:max_videos]
        data["last_check"] = datetime.now().isoformat()
        save_videos(data, channel_key)

        logger.info("[B站-%s] 检查完成，已保存 %d 个新视频", name, len(new_videos))

    except Exception as e:
        logger.error("[B站-%s] 检查过程中出错: %s", name, e, exc_info=True)
    finally:
        lock.release()


# ==================== YouTube 调度 ====================

def run_youtube_check(channel_info, config_loader):
    """执行一次YouTube频道检查"""
    cid = _channel_id_from_info(channel_info)
    channel_key = f"yt_{cid}"
    lock = _get_lock(channel_key)
    name = channel_info.get("name", channel_key)

    if not lock.acquire(blocking=False):
        logger.info("[YouTube-%s] 上一次检查还在进行中，跳过", name)
        return

    try:
        config = config_loader()
        new_videos, data, fetched = check_yt_for_updates(channel_info, config)

        if not fetched:
            logger.warning("[YouTube-%s] 未能获取到视频列表", name)
            return

        if not new_videos:
            logger.info("[YouTube-%s] 没有新视频", name)
            data["last_check"] = datetime.now().isoformat()
            save_yt_videos(data, channel_key)
            return

        logger.info("[YouTube-%s] 发现 %d 个新视频！", name, len(new_videos))

        for video in new_videos:
            logger.info("[YouTube-%s] 新视频: %s", name, video["title"])
            _process_video(video, config, "youtube")

        data["videos"] = new_videos + data["videos"]
        max_videos = config.get("max_videos", 100)
        data["videos"] = data["videos"][:max_videos]
        data["last_check"] = datetime.now().isoformat()
        save_yt_videos(data, channel_key)

        logger.info("[YouTube-%s] 检查完成，已保存 %d 个新视频", name, len(new_videos))

    except Exception as e:
        logger.error("[YouTube-%s] 检查过程中出错: %s", name, e, exc_info=True)
    finally:
        lock.release()


# ==================== 路由 ====================

@app.route("/")
def index():
    """首页 - 重定向到第一个频道"""
    config = load_config()
    channels = _build_channels(config)
    if channels:
        return _render_page(channels[0]["channel_key"])
    return "未配置任何频道，请编辑 config.yaml", 404


@app.route("/bili/<mid>")
def bilibili_page(mid):
    """B站频道页面"""
    return _render_page(f"bili_{mid}")


@app.route("/yt/<channel_id>")
def youtube_page(channel_id):
    """YouTube频道页面"""
    return _render_page(f"yt_{channel_id}")


def _render_page(active_channel_key):
    """渲染页面，根据频道key动态加载数据"""
    config = load_config()
    channels = _build_channels(config)

    # 找到当前活跃频道
    active_channel = None
    for ch in channels:
        if ch["channel_key"] == active_channel_key:
            active_channel = ch
            break

    if not active_channel:
        return "频道未找到", 404

    platform = active_channel["platform"]

    # 加载当前频道的视频数据
    if platform == "bilibili":
        data = load_videos(active_channel_key)
        videos = data.get("videos", [])
        # B站缩略图代理
        for v in videos:
            if v.get("thumbnail"):
                v["thumbnail_proxy"] = f"/api/thumb/{active_channel_key}/{v['id']}"
    else:
        data = load_yt_videos(active_channel_key)
        videos = data.get("videos", [])

    # 构建频道外链
    if platform == "bilibili":
        mid = active_channel["info"]["mid"]
        header_link = f"https://space.bilibili.com/{mid}"
    else:
        url = active_channel["info"].get("url", "")
        # 提取频道主页 URL（去掉 /videos 后缀）
        header_link = re.sub(r"/videos$", "", url)

    return render_template(
        "index.html",
        channels=channels,
        active_channel_key=active_channel_key,
        active_channel=active_channel,
        platform=platform,
        videos=videos,
        last_check=data.get("last_check"),
        header_link=header_link,
    )


@app.route("/api/thumb/<channel_key>/<video_id>")
def api_thumb(channel_key, video_id):
    """代理B站缩略图，绕过防盗链"""
    import requests as req
    data = load_videos(channel_key)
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
        return Response(resp.content, content_type=resp.headers.get("Content-Type", "image/jpeg"))
    except Exception:
        return "", 502


@app.route("/api/videos/<channel_key>")
def api_videos(channel_key):
    """频道视频数据API"""
    if channel_key.startswith("bili_"):
        data = load_videos(channel_key)
    else:
        data = load_yt_videos(channel_key)
    return jsonify(data)


@app.route("/api/check/<channel_key>", methods=["POST"])
def api_manual_check(channel_key):
    """手动触发某个频道的检查"""
    config = load_config()
    channels = _build_channels(config)

    target = None
    for ch in channels:
        if ch["channel_key"] == channel_key:
            target = ch
            break

    if not target:
        return jsonify({"status": "error", "message": "频道未找到"}), 404

    if target["platform"] == "bilibili":
        threading.Thread(
            target=run_bilibili_check,
            args=(target["info"], load_config),
            daemon=True,
        ).start()
    else:
        threading.Thread(
            target=run_youtube_check,
            args=(target["info"], load_config),
            daemon=True,
        ).start()

    return jsonify({"status": "ok", "message": f"{target['name']} 检查已触发"})


@app.route("/api/mark_read/<channel_key>/<video_id>", methods=["POST"])
def api_mark_read(channel_key, video_id):
    """标记视频为已读"""
    if channel_key.startswith("bili_"):
        data = load_videos(channel_key)
        for v in data["videos"]:
            if v["id"] == video_id:
                v["is_new"] = False
                break
        save_videos(data, channel_key)
    else:
        data = load_yt_videos(channel_key)
        for v in data["videos"]:
            if v["id"] == video_id:
                v["is_new"] = False
                break
        save_yt_videos(data, channel_key)
    return jsonify({"status": "ok"})


# ==================== 初始化 ====================

def initial_channel_check(channel, config):
    """首次初始化频道数据"""
    platform = channel["platform"]
    channel_key = channel["channel_key"]
    channel_info = channel["info"]
    name = channel["name"]

    if platform == "bilibili":
        data = load_videos(channel_key)
        if not data["videos"]:
            logger.info("[B站-%s] 首次运行，正在获取UP主视频列表...", name)
            fetched = fetch_channel_videos(channel_info, config, limit=10)
            if fetched:
                for video in fetched:
                    _process_video(video, config, "bilibili")
                data["videos"] = fetched
                data["last_check"] = datetime.now().isoformat()
                save_videos(data, channel_key)
                logger.info("[B站-%s] 初始化完成，获取了 %d 个视频", name, len(fetched))
    else:
        data = load_yt_videos(channel_key)
        if not data["videos"]:
            logger.info("[YouTube-%s] 首次运行，正在获取频道视频列表...", name)
            fetched = fetch_yt_channel_videos(channel_info, config, limit=10)
            if fetched:
                for video in fetched:
                    _process_video(video, config, "youtube")
                data["videos"] = fetched
                data["last_check"] = datetime.now().isoformat()
                save_yt_videos(data, channel_key)
                logger.info("[YouTube-%s] 初始化完成，获取了 %d 个视频", name, len(fetched))


def main():
    config = load_config()
    channels = _build_channels(config)
    interval = config.get("check_interval_minutes", 60)
    port = config.get("web_port", 8686)

    (Path(__file__).parent / "data").mkdir(exist_ok=True)

    # 初始化所有频道（每个频道一个线程，错开启动）
    import time as _time
    for i, ch in enumerate(channels):
        def _init(channel=ch, delay=i * 5):
            _time.sleep(delay)
            initial_channel_check(channel, config)

        threading.Thread(target=_init, daemon=True).start()

    # 为每个频道创建定时任务
    scheduler = BackgroundScheduler()

    for ch in channels:
        if ch["platform"] == "bilibili":
            scheduler.add_job(
                run_bilibili_check,
                "interval",
                minutes=interval,
                id=ch["channel_key"],
                args=[ch["info"], load_config],
            )
        else:
            scheduler.add_job(
                run_youtube_check,
                "interval",
                minutes=interval,
                id=ch["channel_key"],
                args=[ch["info"], load_config],
            )

    scheduler.start()

    channel_names = [f"{ch['name']}({ch['platform']})" for ch in channels]
    logger.info("定时任务已启动: %d 个频道, 每%d分钟检查: %s",
                len(channels), interval, ", ".join(channel_names))

    logger.info("H5页面地址: http://localhost:%d", port)
    try:
        app.run(host="0.0.0.0", port=port, debug=False)
    except KeyboardInterrupt:
        scheduler.shutdown()
        logger.info("程序已停止")


if __name__ == "__main__":
    main()
