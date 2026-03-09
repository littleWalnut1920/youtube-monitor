"""B站视频音频转录模块 - 使用阿里云百炼 DashScope fun-asr

采用 fun-asr 异步录音文件识别方案：
1. 通过 yt-dlp 获取B站音频直链 URL（无需下载文件）
2. 将 URL 提交给 DashScope fun-asr 异步转录任务
3. 轮询任务状态直到完成
4. 解析并返回转录文本

优势：不受文件大小限制，支持最长12小时音频。
"""
import json
import logging
import subprocess
import sys
import time

import requests

logger = logging.getLogger(__name__)

# 最大允许转录的视频时长（秒）
MAX_DURATION_SECONDS = 5400  # 90分钟

# 轮询间隔和超时
POLL_INTERVAL = 3  # 秒
POLL_TIMEOUT = 600  # 最长等待10分钟

DASHSCOPE_SUBMIT_URL = "https://dashscope.aliyuncs.com/api/v1/services/audio/asr/transcription"
DASHSCOPE_TASK_URL = "https://dashscope.aliyuncs.com/api/v1/tasks/{task_id}"


def _get_audio_stream_url(video_url, proxy=None):
    """通过 yt-dlp 获取视频的直接音频流 URL（不下载文件）"""
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--get-url",
        "-f", "worstaudio",
        "--no-warnings",
        "--no-playlist",
    ]
    if proxy:
        cmd.extend(["--proxy", proxy])
    cmd.append(video_url)

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace"
        )
        if result.returncode != 0:
            logger.error("获取音频URL失败: %s", result.stderr[:300])
            return None

        url = result.stdout.strip()
        if url and url.startswith("http"):
            logger.info("获取音频直链成功 (长度: %d)", len(url))
            return url

        logger.error("获取到的URL无效: %s", url[:100] if url else "(空)")
        return None

    except subprocess.TimeoutExpired:
        logger.error("获取音频URL超时")
        return None
    except Exception as e:
        logger.error("获取音频URL异常: %s", e)
        return None


def _submit_transcription(audio_url, api_key):
    """提交异步转录任务到 DashScope fun-asr

    Returns:
        task_id 字符串，失败返回 None
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-DashScope-Async": "enable",
    }
    payload = {
        "model": "fun-asr",
        "input": {
            "file_urls": [audio_url]
        },
        "parameters": {
            "language_hints": ["zh"],
        }
    }

    try:
        resp = requests.post(
            DASHSCOPE_SUBMIT_URL, headers=headers,
            data=json.dumps(payload), timeout=30
        )
        resp.raise_for_status()
        data = resp.json()

        task_id = data.get("output", {}).get("task_id")
        task_status = data.get("output", {}).get("task_status", "")
        if task_id:
            logger.info("转录任务已提交: task_id=%s, status=%s", task_id, task_status)
            return task_id

        logger.error("提交转录任务失败，无task_id: %s", json.dumps(data, ensure_ascii=False)[:500])
        return None

    except requests.exceptions.HTTPError as e:
        logger.error("提交转录任务HTTP错误 %s: %s", e.response.status_code, e.response.text[:500])
        return None
    except Exception as e:
        logger.error("提交转录任务异常: %s", e)
        return None


def _poll_task(task_id, api_key):
    """轮询转录任务状态，返回结果列表

    Returns:
        results 列表（包含 transcription_url），失败返回 None
    """
    headers = {"Authorization": f"Bearer {api_key}"}
    url = DASHSCOPE_TASK_URL.format(task_id=task_id)

    start_time = time.time()
    while time.time() - start_time < POLL_TIMEOUT:
        try:
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()

            status = data.get("output", {}).get("task_status", "")

            if status == "SUCCEEDED":
                results = data.get("output", {}).get("results", [])
                logger.info("转录任务完成: task_id=%s", task_id)
                return results

            elif status == "FAILED":
                msg = data.get("output", {}).get("message", "未知错误")
                logger.error("转录任务失败: %s - %s", task_id, msg)
                return None

            # PENDING 或 RUNNING，继续等待
            elapsed = int(time.time() - start_time)
            logger.debug("转录任务进行中: %s (%s, %ds)", task_id, status, elapsed)

        except Exception as e:
            logger.warning("轮询任务状态异常: %s", e)

        time.sleep(POLL_INTERVAL)

    logger.error("转录任务超时 (%ds): %s", POLL_TIMEOUT, task_id)
    return None


def _fetch_transcription_text(results):
    """从转录结果中下载并解析文本

    fun-asr 返回的 results 中包含 transcription_url，
    下载该 URL 得到 JSON 格式的详细转录结果。
    """
    if not results:
        return None

    all_texts = []
    for item in results:
        trans_url = item.get("transcription_url")
        if not trans_url:
            continue

        try:
            resp = requests.get(trans_url, timeout=30)
            resp.raise_for_status()
            trans_data = resp.json()

            # fun-asr 结果格式: {"transcripts": [{"text": "...", ...}]}
            transcripts = trans_data.get("transcripts", [])
            for t in transcripts:
                text = t.get("text", "").strip()
                if text:
                    all_texts.append(text)

            # 也尝试直接从 sentences 中提取
            if not all_texts:
                sentences = trans_data.get("transcripts", [{}])[0].get("sentences", [])
                for s in sentences:
                    text = s.get("text", "").strip()
                    if text:
                        all_texts.append(text)

        except Exception as e:
            logger.error("下载转录结果失败: %s", e)
            continue

    full_text = " ".join(all_texts)
    if full_text:
        logger.info("解析转录文本完成，长度: %d 字符", len(full_text))
    return full_text if full_text else None


def transcribe_video(video, config):
    """完整的视频音频转录流程

    流程：获取B站音频直链 → 提交fun-asr异步转录 → 轮询等待 → 解析结果

    Args:
        video: 视频信息字典（需包含 id, url, duration）
        config: 配置字典（需包含 dashscope_api_key）

    Returns:
        转录文本字符串，失败返回 None
    """
    api_key = config.get("dashscope_api_key")
    if not api_key:
        logger.warning("未配置 dashscope_api_key，跳过音频转录")
        return None

    video_id = video["id"]
    video_url = video["url"]
    duration = video.get("duration", 0) or 0

    # 检查时长限制
    if duration > MAX_DURATION_SECONDS:
        logger.info("视频时长 %d 秒超过限制 (%d 秒)，跳过: %s",
                     duration, MAX_DURATION_SECONDS, video_id)
        return None

    logger.info("开始转录视频: %s (%s)", video_id, video.get("title", "")[:30])

    # Step 1: 获取音频直链（YouTube需代理）
    proxy = video.get("_proxy")
    audio_url = _get_audio_stream_url(video_url, proxy=proxy)
    if not audio_url:
        return None

    # Step 2: 提交异步转录任务
    task_id = _submit_transcription(audio_url, api_key)
    if not task_id:
        return None

    # Step 3: 轮询等待任务完成
    results = _poll_task(task_id, api_key)
    if not results:
        return None

    # Step 4: 下载并解析转录文本
    text = _fetch_transcription_text(results)
    return text
