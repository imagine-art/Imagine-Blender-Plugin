# SPDX-License-Identifier: GPL-3.0-or-later
"""OpenAI-compatible chat client (OpenRouter now; the ImagineArt gateway later, billed in credits).
Off the main thread only. Returns the assistant message dict (content and/or tool_calls) plus usage.
"""
from . import ProviderError, request

DEFAULT_BASE = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "anthropic/claude-sonnet-5.5"


class ChatClient:
    def __init__(self, key, base=DEFAULT_BASE, model=DEFAULT_MODEL):
        if not key:
            raise ProviderError("no chat key: add it in ImagineArt > Settings (or set IAB_LLM_KEY)")
        self.base = base.rstrip("/")
        self.model = model or DEFAULT_MODEL
        self.headers = {"Authorization": f"Bearer {key}", "X-Title": "ImagineArt for Blender"}

    def chat(self, messages, tools=None, max_tokens=2048):
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens}
        if tools:
            body["tools"] = tools
        r = request("POST", f"{self.base}/chat/completions", body, self.headers, timeout=180)
        if r.get("error"):
            raise ProviderError(f"chat error: {r['error']}")
        try:
            msg = r["choices"][0]["message"]
        except (KeyError, IndexError):
            raise ProviderError(f"unexpected chat reply: {str(r)[:300]}") from None
        return msg, r.get("usage") or {}
