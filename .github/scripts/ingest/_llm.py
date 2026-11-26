#!/usr/bin/env python3
"""ingest/_llm.py — 经自建 LLM 网关调用模型：文本、视觉（image_url）、联网检索与 STT。

环境变量（与 lib/llm_client.py 一致）：
    LLM_API_KEY    必填，网关 API 密钥
    LLM_API_BASE   必填，网关 OpenAI 兼容端点（如 https://llm.leisiyu.dev/v1）
    LLM_MODEL      文本任务模型（校对/编排），缺省取网关上版本最新的 gpt-*-luna
    OCR_MODEL      视觉任务模型（OCR），缺省同上
    STT_MODEL      音频转写模型，缺省 whisper-1

仅依赖标准库 urllib，与项目现有脚本保持零额外依赖。
"""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional
from urllib import request
from urllib.error import HTTPError, URLError

# 歌词本直接看图分轨：多模态、长上下文可一次带整本、支持 structured outputs
LUNA_FAMILY = re.compile(r"gpt-(\d+(?:\.\d+)*)-luna")
STT_MODEL = "whisper-1"
_latest_luna: dict[str, str] = {}


class LLMError(RuntimeError):
    """LLM 调用最终失败（重试用尽）。"""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default) or default


def api_key() -> str:
    key = _env("LLM_API_KEY")
    if not key:
        raise LLMError("未设置 LLM_API_KEY 环境变量")
    return key


def api_base() -> str:
    base = _env("LLM_API_BASE")
    if not base:
        raise LLMError("未设置 LLM_API_BASE 环境变量（LLM 网关端点）")
    return base.rstrip("/")


def auth_headers() -> dict[str, str]:
    # 网关在 Cloudflare 后面，urllib 默认 UA 会被浏览器完整性检查拦截（1010）
    return {"Authorization": f"Bearer {api_key()}", "User-Agent": "lrc-ingest"}


def configured() -> bool:
    return bool(_env("LLM_API_KEY") and _env("LLM_API_BASE"))


def latest_luna(base: Optional[str] = None, key: Optional[str] = None) -> str:
    """网关对该 key 开放的 gpt-*-luna 中版本最新的一个（按端点缓存）。"""
    base = (base or api_base()).rstrip("/")
    if base not in _latest_luna:
        headers = {**auth_headers(), "Authorization": f"Bearer {key}"} if key else auth_headers()
        req = request.Request(f"{base}/models", headers=headers)
        try:
            with request.urlopen(req, timeout=30) as resp:
                ids = [m.get("id", "") for m in json.loads(resp.read().decode("utf-8")).get("data") or []]
        except (HTTPError, URLError, ValueError) as e:
            raise LLMError(f"读取网关模型列表失败：{e}") from e
        versions = [(tuple(int(x) for x in m.group(1).split(".")), name)
                    for name in ids if (m := LUNA_FAMILY.fullmatch(name))]
        if not versions:
            raise LLMError("网关模型列表里没有可用的 gpt-*-luna")
        _latest_luna[base] = max(versions)[1]
    return _latest_luna[base]


def text_model() -> str:
    return _env("LLM_MODEL") or latest_luna()


def vision_model() -> str:
    return _env("OCR_MODEL") or latest_luna()


def stt_model() -> str:
    return _env("STT_MODEL", STT_MODEL)


def encode_image_data_url(path: str | Path) -> str:
    """把本地图片编码成 data:URL，供 image_url content 使用。"""
    p = Path(path)
    mime, _ = mimetypes.guess_type(p.name)
    if mime is None or not mime.startswith("image/"):
        mime = "image/png"
    return encode_image_bytes_data_url(p.read_bytes(), mime)


def encode_image_bytes_data_url(data: bytes, mime: str = "image/jpeg") -> str:
    """把已在内存中的图片字节编码成 data:URL（如方向已校正过的图片）。"""
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def chat(
    messages: list[dict[str, Any]],
    *,
    model: Optional[str] = None,
    max_tokens: Optional[int] = None,
    timeout: int = 600,
    max_retries: int = 3,
) -> str:
    """调用 /chat/completions，返回文本内容。失败抛 LLMError。

    messages 支持 OpenAI 多模态格式：content 可为 str，或
    [{"type":"text","text":...}, {"type":"image_url","image_url":{"url":...}}]。

    默认不发送 max_completion_tokens——人为预算上限曾两次把大任务的可见输出
    挤压成空补全（推理模型的思维链与可见输出共享该预算），不设上限让模型用满
    原生输出能力，这类截断问题从根上不可能再发生。
    """
    url = f"{api_base()}/chat/completions"
    payload: dict[str, Any] = {
        "model": model or text_model(),
        "messages": messages,
    }
    if max_tokens:
        payload["max_completion_tokens"] = max_tokens
    # 本管线的任务（OCR 转录/校对/分轨）都是机械转换，不需要深度推理（可用 LLM_REASONING_EFFORT 覆盖）
    payload["reasoning_effort"] = _env("LLM_REASONING_EFFORT", "low")
    headers = {"Content-Type": "application/json", **auth_headers()}
    data = json.dumps(payload).encode("utf-8")

    last_err: str = ""
    for attempt in range(max_retries + 1):
        req = request.Request(url, data=data, headers=headers, method="POST")
        try:
            with request.urlopen(req, timeout=timeout) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            usage = result.get("usage") or {}
            if usage:
                print(f"  · tokens prompt={usage.get('prompt_tokens')} "
                      f"completion={usage.get('completion_tokens')}",
                      file=sys.stderr, flush=True)
            choice = (result.get("choices") or [{}])[0]
            content = ((choice.get("message") or {}).get("content") or "").strip()
            if not content:
                # 空补全（例如触发了内容审核但没有报错，finish_reason 常见
                # "content_filter"/"length"）不该当成功返回——调用方（proofread
                # 的失败回退、booklet 分轨的兜底单轨逻辑）依赖 LLMError 才会
                # 触发，静默返回空字符串会让上游好不容易识别出的文本被无声吞掉。
                last_err = f"空补全 finish_reason={choice.get('finish_reason')}"
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
                continue
            return content
        except HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8")[:300]
            except Exception:
                pass
            last_err = f"HTTP {e.code} {e.reason} {body}"
            # 4xx（除 429）通常不可重试
            if 400 <= e.code < 500 and e.code != 429:
                break
        except (URLError, KeyError, json.JSONDecodeError) as e:
            last_err = str(e)
        if attempt < max_retries:
            time.sleep(2 ** attempt)
    raise LLMError(f"LLM 请求失败: {last_err}")


def chat_auto(
    messages: list[dict[str, Any]],
    *,
    kind: str,
    max_tokens: Optional[int] = None,
    timeout: int = 600,
) -> str:
    """按任务类型选模型调用 chat()。kind: "text" 或 "vision"。"""
    model = vision_model() if kind == "vision" else text_model()
    return chat(messages, model=model, max_tokens=max_tokens, timeout=timeout)


def search_chat(prompt: str, *, model: Optional[str] = None, timeout: int = 600) -> str:
    """Responses API + web_search 工具：联网检索后返回模型输出文本。失败抛 LLMError。"""
    payload = {
        "model": model or text_model(),
        "input": prompt,
        "tools": [{"type": "web_search"}],
        "reasoning": {"effort": _env("LLM_REASONING_EFFORT", "low")},
    }
    req = request.Request(
        f"{api_base()}/responses",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **auth_headers()},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8")[:300]
        except Exception:
            pass
        raise LLMError(f"web_search 请求失败: HTTP {e.code} {body}")
    except (URLError, json.JSONDecodeError) as e:
        raise LLMError(f"web_search 请求失败: {e}")
    usage = result.get("usage") or {}
    if usage:
        print(f"  · tokens prompt={usage.get('input_tokens')} "
              f"completion={usage.get('output_tokens')} (web_search)",
              file=sys.stderr, flush=True)
    texts = [part.get("text", "")
             for item in (result.get("output") or [])
             for part in (item.get("content") or [])
             if part.get("type") == "output_text"]
    out = "\n".join(t for t in texts if t).strip()
    if not out:
        raise LLMError(f"web_search 空输出 status={result.get('status')}")
    return out


def extract_json(text: str) -> Optional[Any]:
    """从 LLM 输出里抽第一个 JSON 对象/数组（容忍 markdown 代码块包裹）。"""
    if not text:
        return None
    stripped = text.strip()
    # 去掉 ```json ... ``` 包裹
    if stripped.startswith("```"):
        stripped = stripped.split("```", 2)
        stripped = stripped[1] if len(stripped) > 1 else text
        if stripped.lstrip().startswith("json"):
            stripped = stripped.lstrip()[4:]
    # 找第一个 { 或 [
    for opener, closer in (("{", "}"), ("[", "]")):
        start = stripped.find(opener)
        end = stripped.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(stripped[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None
