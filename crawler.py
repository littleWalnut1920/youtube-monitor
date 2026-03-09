"""Bilibili UP主监控 - 爬虫模块（多频道版）"""
import functools
import hashlib
import json
import logging
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "data"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://www.bilibili.com",
}

# WBI 签名所需的混淆表
_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]


def _data_file(channel_key):
    """返回频道对应的数据文件路径"""
    return DATA_DIR / f"{channel_key}.json"


def load_videos(channel_key="bili_default"):
    """加载已知视频列表"""
    fpath = _data_file(channel_key)
    if fpath.exists():
        with open(fpath, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"videos": [], "last_check": None}


def save_videos(data, channel_key="bili_default"):
    """保存视频列表"""
    DATA_DIR.mkdir(exist_ok=True)
    fpath = _data_file(channel_key)
    with open(fpath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _get_mixin_key(orig):
    return functools.reduce(lambda s, i: s + orig[i], _MIXIN_KEY_ENC_TAB, "")[:32]


def _wbi_sign(params, img_key, sub_key):
    """对请求参数进行 WBI 签名"""
    mixin_key = _get_mixin_key(img_key + sub_key)
    params["wts"] = str(round(time.time()))
    params = dict(sorted(params.items()))
    query = urllib.parse.urlencode(params)
    params["w_rid"] = hashlib.md5((query + mixin_key).encode()).hexdigest()
    return params


def _get_session_and_wbi():
    """创建带 cookie 的 Session 并获取 WBI 密钥"""
    sess = requests.Session()
    sess.headers.update(_HEADERS)

    # 访问首页获取必要 cookie
    sess.get("https://www.bilibili.com/", timeout=10)

    # 获取 WBI 密钥
    r = sess.get("https://api.bilibili.com/x/web-interface/nav", timeout=10)
    d = r.json()
    wbi_img = d.get("data", {}).get("wbi_img", {})
    img_key = wbi_img.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = wbi_img.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]

    return sess, img_key, sub_key


def fetch_channel_videos(channel_info, config, limit=15):
    """通过B站 WBI API 获取UP主最新视频列表

    Args:
        channel_info: 频道信息字典，包含 mid, name
        config: 全局配置
        limit: 获取数量
    """
    mid = channel_info["mid"]
    logger.info("正在获取UP主视频列表: mid=%s", mid)

    try:
        sess, img_key, sub_key = _get_session_and_wbi()

        params = _wbi_sign({
            "mid": str(mid),
            "ps": str(limit),
            "pn": "1",
            "order": "pubdate",
        }, img_key, sub_key)

        url = "https://api.bilibili.com/x/space/wbi/arc/search?" + urllib.parse.urlencode(params)
        r = sess.get(url, timeout=15)
        d = r.json()

        if d.get("code") != 0:
            logger.error("获取视频列表失败: code=%s, message=%s", d.get("code"), d.get("message"))
            return []

        vlist = d.get("data", {}).get("list", {}).get("vlist", [])
        bvids = [v["bvid"] for v in vlist if v.get("bvid")]
        logger.info("获取到 %d 个BVID", len(bvids))

        # 通过B站API获取每个视频的详细信息
        videos = []
        for bvid in bvids:
            detail = _fetch_video_detail(bvid)
            if detail:
                videos.append(detail)
            time.sleep(0.3)

        logger.info("成功获取 %d 个视频详情", len(videos))
        return videos

    except Exception as e:
        logger.error("获取视频列表失败: %s", e, exc_info=True)
        return []


def _fetch_video_detail(bvid):
    """通过B站API获取单个视频详细信息"""
    try:
        r = requests.get(
            f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}",
            headers=_HEADERS, timeout=10
        )
        d = r.json()
        if d.get("code") != 0:
            logger.warning("获取视频详情失败 %s: %s", bvid, d.get("message"))
            return None

        info = d["data"]
        pubdate = info.get("pubdate", 0)
        upload_date = datetime.fromtimestamp(pubdate).strftime("%Y%m%d") if pubdate else ""

        return {
            "id": bvid,
            "title": info.get("title", ""),
            "url": f"https://www.bilibili.com/video/{bvid}",
            "duration": info.get("duration"),
            "upload_date": upload_date,
            "pubdate": pubdate,
            "description": info.get("desc", ""),
            "thumbnail": (info.get("pic", "") or "").replace("http://", "https://"),
            "view_count": info.get("stat", {}).get("view"),
            "like_count": info.get("stat", {}).get("like"),
            "coin_count": info.get("stat", {}).get("coin"),
            "favorite_count": info.get("stat", {}).get("favorite"),
            "reply_count": info.get("stat", {}).get("reply"),
            "danmaku_count": info.get("stat", {}).get("danmaku"),
            "uploader": info.get("owner", {}).get("name", ""),
            "cid": info.get("cid"),
            "tags": _fetch_tags(bvid),
        }
    except Exception as e:
        logger.error("获取视频详情异常 %s: %s", bvid, e)
        return None


def _fetch_tags(bvid):
    """获取视频标签"""
    try:
        r = requests.get(
            f"https://api.bilibili.com/x/tag/archive/tags?bvid={bvid}",
            headers=_HEADERS, timeout=10
        )
        d = r.json()
        if d.get("code") == 0 and d.get("data"):
            return [t["tag_name"] for t in d["data"]]
    except Exception:
        pass
    return []


def fetch_transcript(config, video):
    """尝试获取B站视频字幕"""
    bvid = video["id"]
    cid = video.get("cid")

    if not cid:
        return None

    try:
        r = requests.get(
            f"https://api.bilibili.com/x/player/v2?bvid={bvid}&cid={cid}",
            headers=_HEADERS, timeout=10
        )
        d = r.json()
        if d.get("code") != 0:
            return None

        subtitles = d.get("data", {}).get("subtitle", {}).get("subtitles", [])
        if not subtitles:
            return None

        # 优先中文字幕
        sub_url = None
        for sub in subtitles:
            lang = sub.get("lan", "")
            if "zh" in lang:
                sub_url = sub.get("subtitle_url", "")
                break
        if not sub_url and subtitles:
            sub_url = subtitles[0].get("subtitle_url", "")

        if not sub_url:
            return None

        if sub_url.startswith("//"):
            sub_url = "https:" + sub_url

        # 下载字幕JSON
        r2 = requests.get(sub_url, headers=_HEADERS, timeout=15)
        sub_data = r2.json()

        texts = []
        for item in sub_data.get("body", []):
            content = item.get("content", "").strip()
            if content:
                texts.append(content)

        return " ".join(texts) if texts else None

    except Exception as e:
        logger.warning("获取字幕失败 %s: %s", bvid, e)
        return None


def build_summary_text(video, transcript=None):
    """构建用于生成摘要的文本（字幕优先，否则用标题+描述+标签）"""
    if transcript:
        return transcript

    parts = []
    if video.get("title"):
        parts.append(video["title"])
    if video.get("description") and video["description"] != video.get("title"):
        parts.append(video["description"])
    if video.get("tags"):
        parts.append("标签: " + ", ".join(video["tags"]))
    return "\n".join(parts) if parts else ""


def check_for_updates(channel_info, config):
    """检查UP主更新，返回新视频列表

    Args:
        channel_info: 频道信息字典，包含 mid, name
        config: 全局配置
    """
    channel_key = f"bili_{channel_info['mid']}"
    data = load_videos(channel_key)
    known_ids = {v["id"] for v in data["videos"]}

    fetched = fetch_channel_videos(channel_info, config)
    new_videos = []

    for video in fetched:
        if video["id"] and video["id"] not in known_ids:
            new_videos.append(video)

    return new_videos, data, fetched
