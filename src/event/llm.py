# -*- coding: utf-8 -*-
"""事件模块的轻量 LLM 客户端。

为什么不复用 src/analyzer.py 的调用链：那套 router 与审计/取消/channel 回退深度
耦合（_call_litellm 家族），事件模块只需要「一发 JSON 回包」。这里读与 DSA
相同的 LLM_CUSTOM_* 环境变量（GitHub Actions Variables/Secrets 注入，本地跑
用 DSA_LLM_URL/DSA_LLM_MODEL 兜底），保证换模型（如 -fast 切换）两处口径一致。

防「思考吃光预算」（2026-12-22 丢股事故，见 docs/deploy-local-litellm.md）：
第 1 次空回复且带 reasoning_content 或 finish=length → 第 2 次自动附
chat_template_kwargs.enable_thinking=false（已在 LiteLLM 网关实测 reasoning 归 0）。
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
from typing import List, Optional

SYSTEM_PROMPT = "你是严谨的A股事件驱动研究员。只输出用户要求的 JSON，不要解释、不要代码块围栏。"


class EventLLMError(RuntimeError):
    """LLM 调用或解析失败。raw 保留原始回包用于排障（不静默）。"""

    def __init__(self, msg: str, raw: str = ""):
        super().__init__(msg)
        self.raw = raw


def resolve_endpoint():
    """(base_url, model, api_key)。渠道变量优先，本地兜底指向 mini 的 LiteLLM 网关。"""
    base = (os.getenv("LLM_CUSTOM_BASE_URL")
            or os.getenv("DSA_LLM_URL")
            or "http://192.168.1.41:4001/v1").rstrip("/")
    model = (os.getenv("LLM_CUSTOM_MODELS")
             or os.getenv("DSA_LLM_MODEL")
             or "qwen3.8-flash-next-fast").split(",")[0].strip()
    key = os.getenv("LLM_CUSTOM_API_KEY") or "-"  # 网关无鉴权，占位即可
    return base, model, key


def chat(messages: List[dict], max_tokens: int = 1600,
         temperature: float = 0.2, timeout: int = 240) -> str:
    base, model, key = resolve_endpoint()
    body = {"model": model, "max_tokens": max_tokens,
            "temperature": temperature, "messages": messages}
    last_raw = ""
    for attempt in (1, 2):
        payload = dict(body)
        if attempt == 2:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        req = urllib.request.Request(
            base + "/chat/completions", data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + key})
        try:
            d = json.load(urllib.request.urlopen(req, timeout=timeout))
        except Exception as e:
            if attempt == 2:
                raise EventLLMError(f"LLM 请求失败(第2次,{base}): {type(e).__name__} {e}", last_raw)
            last_raw = f"request: {type(e).__name__} {e}"
            continue
        choices = d.get("choices") or [{}]
        msg = choices[0].get("message") or {}
        content = (msg.get("content") or "").strip()
        reasoning = msg.get("reasoning_content") or ""
        if content:
            return content
        last_raw = f"finish={choices[0].get('finish_reason')} reasoning[:300]={reasoning[:300]}"
        # 仅当看起来是思考吞噬（有 reasoning 或被截断）才值得关思考重试
        if attempt == 1 and (reasoning or choices[0].get("finish_reason") == "length"):
            continue
        break
    raise EventLLMError(f"LLM 空回复(model={model})", last_raw)


def chat_json(user_prompt: str, max_tokens: int = 1600,
              system: str = SYSTEM_PROMPT) -> dict:
    raw = chat([{"role": "system", "content": system},
                {"role": "user", "content": user_prompt}], max_tokens=max_tokens)
    out = extract_json(raw)
    if not isinstance(out, dict):
        raise EventLLMError("JSON 解析失败（原始回包见 .raw）", raw[:2000])
    return out


def repair_truncated(s: str):
    """给被截断的 JSON 补上缺的闭合（字符串引号 + 括号），修不了返回原串。

    背景实测：max_tokens 顶到时回包形如 {"picks":[{"code":"000030","score":8…
    宽容提取会退化成“解析出第一个完整内层对象”→ 上游拿到 {"code":..} 当成结果，
    picks 静默为空（2026-12-22 实跑抓到）。先修截断再提，比事后猜靠谱。
    """
    stack, in_str, esc = [], False, False
    for ch in s:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch in "{[":
                stack.append(ch)
            elif ch == "}" and stack and stack[-1] == "{":
                stack.pop()
            elif ch == "]" and stack and stack[-1] == "[":
                stack.pop()
    out = s if not in_str else s + '"'
    out = out.rstrip().rstrip(",")
    if stack:
        out += "".join("}" if c == "{" else "]" for c in reversed(stack))
    return out


# ---------- JSON 宽容提取（spike 验证过的实现，配平括号版） ----------
def _match_bracket(s: str, start: int) -> Optional[str]:
    open_ch = s[start]
    close_ch = "}" if open_ch == "{" else "]"
    depth, in_str, esc = 0, False, False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
    return None


def extract_json(raw: str):
    """裸 JSON / ```围栏 / 前后夹杂文字。失败返回 None，由调用方打 raw。"""
    s = (raw or "").strip()
    if not s:
        return None
    fence = re.findall(r"```(?:json)?\s*(.+?)```", s, re.S)
    for cand in [s] + [f.strip() for f in fence]:
        for variant in (cand, repair_truncated(cand)):
            try:
                return json.loads(variant)
            except Exception:
                pass
        for start in [i for i, ch in enumerate(cand) if ch in "{["]:
            frag = _match_bracket(cand, start)
            if frag:
                for variant in (frag, repair_truncated(frag)):
                    try:
                        return json.loads(variant)
                    except Exception:
                        continue
    return None
