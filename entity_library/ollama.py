# -*- coding: utf-8 -*-
"""Ollama 原生 HTTP 适配：生成裁判与真实稠密向量，不做语义降级伪造。"""
from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from .cluster_dedup import Qwen08BJudge


class OllamaError(RuntimeError):
    """Ollama 连接、状态码或响应契约错误。"""


class OllamaClient:
    """禁环境代理的本地客户端；标准库实现，无 SDK 依赖。"""

    def __init__(self, model: str = "qwen3.5:0.8b",
                 base_url: str = "http://127.0.0.1:11434", timeout: float = 60.0,
                 keep_alive: str = "5m") -> None:
        self.model, self.base_url = model, base_url.rstrip("/")
        self.timeout, self.keep_alive = timeout, keep_alive
        self._opener = build_opener(ProxyHandler({}))
        self.last_metrics: Dict[str, int] = {}

    def _post(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        payload = {**payload, "model": self.model, "keep_alive": self.keep_alive}
        request = Request(self.base_url + path, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read()
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise OllamaError(f"Ollama {path} HTTP {exc.code}: {detail}") from exc
        except URLError as exc:
            raise OllamaError(f"Ollama {path} 连接失败: {exc.reason}") from exc
        try:
            data = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise OllamaError(f"Ollama {path} 返回非 JSON 响应") from exc
        self.last_metrics = {key: int(data[key]) for key in
                             ("total_duration", "load_duration", "prompt_eval_count")
                             if key in data}
        return data

    def generate(self, prompt: str) -> str:
        data = self._post("/api/generate", {
            "prompt": prompt, "stream": False, "think": False,
            "options": {"temperature": 0, "num_predict": 4},
        })
        answer = data.get("response")
        if not isinstance(answer, str):
            raise OllamaError("Ollama generate 响应缺少 response 文本")
        return answer

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        if not texts:
            return []
        data = self._post("/api/embed", {"input": list(texts), "truncate": True})
        vectors = data.get("embeddings")
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            raise OllamaError("Ollama embedding 数量与输入不一致")
        result = []
        for vector in vectors:
            if not isinstance(vector, list) or not vector:
                raise OllamaError("Ollama embedding 返回空向量")
            values = [float(value) for value in vector]
            if len(values) != len(vectors[0]) or not all(math.isfinite(value) for value in values):
                raise OllamaError("Ollama embedding 维度不一致或含非有限值")
            result.append(values)
        return result


class OllamaEmbedder:
    """直接走 /api/embed；HTTP/向量校验失败向调用方抛错。"""

    def __init__(self, client: Optional[OllamaClient] = None, **client_kwargs: Any) -> None:
        self.client = client or OllamaClient(**client_kwargs)

    def encode(self, texts: Sequence[str]) -> List[List[float]]:
        return self.client.embed(texts)


class OllamaEntityJudge(Qwen08BJudge):
    """关闭思考与随机性，复用严格 YES/NO 裁判协议。"""

    def __init__(self, client: Optional[OllamaClient] = None, **client_kwargs: Any) -> None:
        self.client = client or OllamaClient(**client_kwargs)
        super().__init__(self.client.generate)
