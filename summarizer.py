"""Bilibili UP主监控 - 摘要模块"""
import logging
import re

import requests

logger = logging.getLogger(__name__)


STOP_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "can", "shall", "this", "that", "these",
    "those", "it", "its", "and", "or", "but", "if", "then", "so", "not",
    "from", "with", "for", "about", "into", "through", "during", "before",
    "after", "above", "below", "to", "of", "in", "on", "at", "by", "up",
    "out", "off", "over", "under", "again", "further", "once", "here",
    "there", "when", "where", "why", "how", "all", "each", "every",
    "both", "few", "more", "most", "other", "some", "such", "no", "nor",
    "only", "own", "same", "than", "too", "very", "just", "because",
    "as", "until", "while", "what", "which", "who", "whom", "your",
    "we", "they", "he", "she", "me", "him", "her", "us", "them", "my",
    "his", "our", "their", "you", "i",
    "的", "了", "是", "在", "我", "有", "和", "就", "不", "人", "都",
    "一", "一个", "上", "也", "很", "到", "说", "要", "去", "你",
    "会", "着", "没有", "看", "好", "自己", "这", "他", "她", "它",
    "们", "那", "这个", "那个", "什么", "怎么", "为什么", "吗", "呢",
    "吧", "啊", "哦", "嗯", "呃", "还", "其实", "然后", "所以", "因为",
    "但是", "而且", "或者", "如果", "虽然", "不过", "可以", "已经",
    "可能", "这样", "那样", "这种", "那种", "比较", "非常", "特别",
    "对于", "关于", "通过", "以及", "还是", "或是", "而是", "只是",
    "就是", "但", "与", "及", "等", "把", "被", "让", "给", "从",
    "向", "对", "为", "用", "以", "来", "下", "中", "里", "个",
    "大家", "我们", "你们", "他们", "这里", "那里", "现在", "今天",
}


def _split_sentences(text):
    """智能分句：支持中英文标点和无标点的语音文本"""
    # 先按标准标点分句
    sentences = re.split(r'(?<=[。！？.!?\n])\s*', text)
    sentences = [s.strip() for s in sentences if len(s.strip()) > 10]

    if len(sentences) >= 5:
        return sentences

    # 对于无标点的语音文本，按逗号和空格分段后再合并为合理长度
    fragments = re.split(r'[，,\s]+', text)
    fragments = [f.strip() for f in fragments if len(f.strip()) > 2]

    if not fragments:
        # 最后手段：按固定长度切分
        return [text[i:i+80] for i in range(0, len(text), 80) if text[i:i+80].strip()]

    # 将碎片合并为60-120字的句子
    sentences = []
    current = ""
    for frag in fragments:
        if len(current) + len(frag) > 100 and current:
            sentences.append(current)
            current = frag
        else:
            current = current + "，" + frag if current else frag
    if current:
        sentences.append(current)

    return sentences


def extractive_summary(text, max_chars=800):
    """提取式摘要：从文本中提取关键句子，控制在max_chars字符内"""
    if not text:
        return "暂无字幕内容"

    text = re.sub(r'\s+', ' ', text).strip()

    if len(text) <= max_chars:
        return text

    sentences = _split_sentences(text)
    if not sentences:
        return text[:max_chars] + "..."

    # 词频统计
    word_freq = {}
    all_words = re.findall(r'[\u4e00-\u9fff]{2,}|[a-zA-Z]+', text.lower())
    for w in all_words:
        if w not in STOP_WORDS:
            word_freq[w] = word_freq.get(w, 0) + 1

    # 句子评分
    scored = []
    for i, sent in enumerate(sentences):
        words = re.findall(r'[\u4e00-\u9fff]{2,}|[a-zA-Z]+', sent.lower())
        content_words = [w for w in words if w not in STOP_WORDS]
        if not content_words:
            continue
        score = sum(word_freq.get(w, 0) for w in content_words) / len(content_words)
        # 位置权重：开头和结尾更重要
        total = len(sentences)
        if i < 3:
            score *= 1.6
        elif i >= total - 2:
            score *= 1.3
        elif i < total * 0.2:
            score *= 1.2
        scored.append((i, sent, score))

    # 按得分排序，贪心选择直到达到字符限制
    scored.sort(key=lambda x: x[2], reverse=True)
    selected = []
    total_len = 0
    for item in scored:
        if total_len + len(item[1]) > max_chars:
            continue
        selected.append(item)
        total_len += len(item[1])

    if not selected:
        # 至少选第一个句子
        selected = [scored[0]] if scored else []

    # 按原始顺序排列
    selected.sort(key=lambda x: x[0])
    summary = " ".join(s[1] for s in selected)
    return summary


def dashscope_summary(text, config):
    """使用阿里云百炼 Qwen 大模型生成高质量摘要"""
    try:
        api_key = config.get("dashscope_api_key")
        if not api_key:
            logger.warning("未配置 dashscope_api_key，回退到提取式摘要")
            return extractive_summary(text)

        # 截断过长文本（Qwen模型上下文限制）
        if len(text) > 15000:
            text = text[:15000] + "..."

        url = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        model = config.get("dashscope_summary_model", "qwen-plus")
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "你是一个专业的视频内容摘要助手。请根据提供的视频语音转录文本，"
                        "生成一个结构清晰、重点突出的中文摘要。摘要应包含：\n"
                        "1. 视频主题概述（一句话总结）\n"
                        "2. 核心观点和关键信息（分点列出）\n"
                        "3. 重要结论\n\n"
                        "摘要应简明扼要但信息丰富，控制在300-600字之间。"
                        "不要添加原文中没有的信息。"
                    )
                },
                {
                    "role": "user",
                    "content": f"请为以下视频语音转录内容生成摘要：\n\n{text}"
                }
            ],
            "max_tokens": 1500,
            "temperature": 0.3,
        }

        resp = requests.post(url, headers=headers, json=payload, timeout=60)
        resp.raise_for_status()
        result = resp.json()
        return result["choices"][0]["message"]["content"]

    except Exception as e:
        logger.error("DashScope摘要生成失败: %s，回退到提取式摘要", e)
        return extractive_summary(text)


def openai_summary(text, config):
    """使用OpenAI API生成摘要"""
    try:
        import requests

        api_key = config.get("openai_api_key")
        base_url = config.get("openai_base_url", "https://api.openai.com/v1")
        model = config.get("openai_model", "gpt-4o-mini")

        if not api_key:
            logger.warning("未配置OpenAI API Key，回退到提取式摘要")
            return extractive_summary(text)

        # 截断过长文本
        if len(text) > 15000:
            text = text[:15000] + "..."

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": "你是一个视频内容摘要助手。请根据提供的视频字幕内容，生成一个结构清晰、重点突出的中文摘要。摘要应包含：1）视频主题 2）核心观点 3）关键信息点。"
                },
                {
                    "role": "user",
                    "content": f"请为以下视频字幕内容生成摘要：\n\n{text}"
                }
            ],
            "max_tokens": 1000,
            "temperature": 0.3,
        }

        proxies = {}
        proxy = config.get("proxy")
        if proxy:
            proxies = {"http": proxy, "https": proxy}

        resp = requests.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json=payload,
            proxies=proxies,
            timeout=60,
        )
        resp.raise_for_status()
        result = resp.json()
        return result["choices"][0]["message"]["content"]

    except Exception as e:
        logger.error("OpenAI摘要生成失败: %s，回退到提取式摘要", e)
        return extractive_summary(text)


def generate_summary(text, config):
    """根据配置选择摘要方法"""
    method = config.get("summary_method", "extractive")
    if method == "dashscope":
        return dashscope_summary(text, config)
    elif method == "openai":
        return openai_summary(text, config)
    return extractive_summary(text)
