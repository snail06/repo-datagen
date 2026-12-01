"""OpenAI 兼容客户端：同一接口对接 vLLM / SGLang 自部署模型和商用 API。

- 磁盘缓存：相同请求不重复花钱，流水线中断重跑时也能复用
- 返回 reasoning_content（推理模型的思维链）和可选 logprobs（logit 蒸馏用）
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any


class LLMClient:
    def __init__(self, model: str, base_url: str | None = None, api_key_env: str = "OPENAI_API_KEY",
                 cache_dir: Path | None = None, max_retries: int = 3, timeout: float = 600,
                 sdk_max_retries: int = 2, **defaults: Any):
        self.model = model
        self.base_url = base_url
        self.api_key_env = api_key_env
        self.defaults = defaults
        self.max_retries = max_retries
        self.sdk_max_retries = sdk_max_retries
        self.timeout = timeout
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._client = None
        self._lock = threading.Lock()

    @property
    def client(self):
        with self._lock:
            if self._client is None:
                from openai import OpenAI
                self._client = OpenAI(base_url=self.base_url, timeout=self.timeout, max_retries=self.sdk_max_retries,
                                      api_key=os.environ.get(self.api_key_env, "EMPTY"))
        return self._client

    def _cache_path(self, payload: dict[str, Any]) -> Path | None:
        if not self.cache_dir:
            return None
        key = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        return self.cache_dir / key[:2] / f"{key}.json"

    def chat(self, messages: list[dict[str, Any]], n: int = 1, **params: Any) -> list[dict[str, Any]]:
        payload = {"model": self.model, "messages": messages, "n": n, **self.defaults, **params}
        cp = self._cache_path(payload)
        if cp and cp.exists():
            return json.loads(cp.read_text("utf-8"))

        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = self.client.chat.completions.create(**payload)
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                time.sleep(2 ** attempt)
        else:
            raise RuntimeError(f"LLM 调用失败: {last_err}")

        outs = []
        for ch in resp.choices:
            msg = ch.message
            outs.append({
                "content": msg.content or "",
                "reasoning": getattr(msg, "reasoning_content", None),
                "logprobs": ch.logprobs.model_dump() if getattr(ch, "logprobs", None) else None,
                "finish_reason": ch.finish_reason,
            })
        if cp:
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text(json.dumps(outs, ensure_ascii=False), "utf-8")
        return outs
