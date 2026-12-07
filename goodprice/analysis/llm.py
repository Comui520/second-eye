import json
import logging
import time
from typing import Any, Optional

import httpx

from goodprice.analysis.json_extract import extract_json_object
from goodprice.analysis.parse_utils import clamp_score
from goodprice.analysis.prompts import (
    BATCH_VALUE_SYSTEM_PROMPT,
    BATCH_VALUE_USER_TEMPLATE,
    CONDITION_SYSTEM_PROMPT,
    CONDITION_USER_TEMPLATE,
    REQUIREMENT_SYSTEM_PROMPT,
    REQUIREMENT_USER_TEMPLATE,
)

logger = logging.getLogger(__name__)

_IMAGE_ERROR_MARKERS = (
    "image_url",
    "image",
    "图片",
    "vision",
    "multimodal",
    "多模态",
    "unsupported",
    "not support",
)


def parse_analysis_json(raw: str) -> dict[str, Any]:
    data = extract_json_object(raw)
    score = clamp_score(data.get("condition_score", 0))
    defects = [str(d) for d in data.get("defects", [])][:10]
    return {
        "condition_score": score,
        "defects": defects,
        "recommended": bool(data.get("recommended", False)),
        "reason": str(data.get("reason", ""))[:500],
    }


def parse_requirement_json(raw: str) -> dict[str, Any]:
    data = extract_json_object(raw)
    matched = data.get("matched")
    if not isinstance(matched, bool):
        raise ValueError(f"需求判断输出缺少布尔 matched: {raw!r}")
    return {"matched": matched, "reason": str(data.get("reason", ""))[:500]}


def parse_batch_value_json(raw: str) -> dict[str, Any]:
    """解析批量性价比输出：{"items": [{"id", "value_score", "reason"}], "best": id}。"""
    data = extract_json_object(raw)
    items = data.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError(f"批量性价比输出缺少 items: {raw!r}")
    scores: dict[str, int] = {}
    reasons: dict[str, str] = {}
    for it in items:
        item_id = str(it.get("id", "")).strip()
        if not item_id:
            continue
        score = clamp_score(it.get("value_score", 0))
        scores[item_id] = score
        reasons[item_id] = str(it.get("reason", ""))[:200]
    best = str(data.get("best", "")).strip()
    if not best or best not in scores:
        raise ValueError(f"批量性价比输出缺少有效 best: {raw!r}")
    return {"scores": scores, "best": best, "reasons": reasons}


class LLMClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 60.0,
        transport: Optional[httpx.BaseTransport] = None,
        allow_image_fallback: bool = True,
        retry_delay: float = 5.0,
        api_format: str = "chat_completions",
        max_attempts: int = 3,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self._transport = transport
        self.allow_image_fallback = allow_image_fallback
        self.retry_delay = retry_delay
        self.api_format = api_format.strip().lower()
        if not 1 <= max_attempts <= 3:
            raise ValueError("Model attempts must be between 1 and 3")
        self.max_attempts = max_attempts

    @property
    def enabled(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def list_models(self) -> list[str]:
        """Return the model IDs exposed by the configured provider."""
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        with httpx.Client(transport=self._transport, timeout=self.timeout) as client:
            response = client.get(f"{self.base_url}/models", headers=headers)
            response.raise_for_status()
            payload = response.json()
        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            raise ValueError("模型列表格式无效")
        model_ids = {row["id"].strip() for row in entries if isinstance(row, dict)
                     and isinstance(row.get("id"), str) and row["id"].strip()}
        if entries and not model_ids:
            raise ValueError("模型列表没有可用的模型 ID")
        return sorted(model_ids, key=lambda value: (value.casefold(), value))

    def analyze_requirement(
        self, title: str, description: str = "", requirement: str = ""
    ) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("LLM 未配置")
        text = REQUIREMENT_USER_TEMPLATE.format(
            title=title, description=description or "无", requirement=requirement or "无"
        )
        return self._complete(
            self._payload([{"type": "text", "text": text}], system=REQUIREMENT_SYSTEM_PROMPT),
            parser=parse_requirement_json,
        )

    def analyze_condition(
        self,
        title: str,
        price: float,
        description: str = "",
        requirement: str = "",
        image_urls: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise RuntimeError("LLM 未配置")
        image_urls = image_urls or []
        text = CONDITION_USER_TEMPLATE.format(
            title=title,
            price=price,
            description=description or "无",
            requirement=requirement or "无",
            image_count=len(image_urls),
        )
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        content.extend(
            {"type": "image_url", "image_url": {"url": url}} for url in image_urls[:4]
        )
        try:
            return self._complete(self._payload(content))
        except httpx.HTTPStatusError as exc:
            # 部分模型（如 DeepSeek）是纯文本模型，会拒绝 image_url 内容。
            # 仅当报错明确与图片输入相关时，降级为纯文本重试，保证仍能给出评分。
            error_text = (exc.response.text or "").lower()
            image_rejected = any(marker in error_text for marker in _IMAGE_ERROR_MARKERS)
            if (
                image_urls
                and image_rejected
                and exc.response.status_code in (400, 422)
                and self.allow_image_fallback
            ):
                logger.info("模型不支持图片输入，降级为纯文本分析（%s）", exc.response.status_code)
                fallback_text = f"{text}\n（注：当前模型不支持图片输入，本次仅依据文字信息判断品相）"
                return self._complete(self._payload([{"type": "text", "text": fallback_text}]))
            raise

    def analyze_batch_value(
        self, items: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """对同一批商品做横向性价比对比，返回 {scores, best, reasons}。"""
        if not self.enabled:
            raise RuntimeError("LLM 未配置")
        if not items:
            return {"scores": {}, "best": None, "reasons": {}}
        requirement = str(items[0].get("requirement") or "")
        lines = []
        for i, it in enumerate(items, 1):
            defects = "、".join(str(d) for d in (it.get("defects") or [])[:5]) or "无"
            lines.append(
                f"[{i}] id={it.get('external_id')} 标题={it.get('title')} "
                f"价格={it.get('price')}元 品相分={it.get('condition_score') or '未评估'} "
                f"瑕疵={defects} 卖家风险={it.get('seller_risk') or '未知'}"
            )
        text = BATCH_VALUE_USER_TEMPLATE.format(
            requirement=requirement or "无", items="\n".join(lines)
        )
        return self._complete(
            self._payload(
                [{"type": "text", "text": text}], system=BATCH_VALUE_SYSTEM_PROMPT
            ),
            parser=parse_batch_value_json,
        )

    def _payload(
        self, content: list[dict[str, Any]], system: str = CONDITION_SYSTEM_PROMPT
    ) -> dict[str, Any]:
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "temperature": 0.2,
        }

    def payload(self, content: list[dict[str, Any]], system: str = "") -> dict[str, Any]:
        """公开请求体构造，供判断层/路由复用，无需访问私有 ``_payload``。"""
        return self._payload(content, system=system)

    def complete(self, payload: dict[str, Any], parser=parse_analysis_json) -> dict[str, Any]:
        """公开补全入口，按 ``api_format`` 自动选择 chat/responses。"""
        return self._complete(payload, parser=parser)

    def _complete(
        self, payload: dict[str, Any], parser=parse_analysis_json
    ) -> dict[str, Any]:
        if self.api_format == "responses":
            return self._complete_responses(payload, parser)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        with httpx.Client(transport=self._transport, timeout=self.timeout) as client:
            for attempt in range(self.max_attempts):
                response = client.post(
                    f"{self.base_url}/chat/completions", json=payload, headers=headers
                )
                if response.status_code == 429 and attempt < self.max_attempts - 1:
                    if self.retry_delay:
                        time.sleep(self.retry_delay)
                    continue
                if response.status_code >= 400:
                    detail = response.text[:300]
                    raise httpx.HTTPStatusError(
                        f"LLM 请求失败 {response.status_code}: {detail}",
                        request=response.request,
                        response=response,
                    )
                raw = response.json()["choices"][0]["message"]["content"]
                return parser(raw)
        raise RuntimeError("LLM 请求重试耗尽")  # pragma: no cover

    def _complete_responses(
        self, payload: dict[str, Any], parser=parse_analysis_json
    ) -> dict[str, Any]:
        """调用 OpenAI Responses API，并收集 bridge 返回的 SSE 文本增量。"""
        messages = payload.get("messages") or []
        instructions = ""
        input_messages = []
        for message in messages:
            role = message.get("role", "user")
            content = message.get("content", "")
            if role == "system":
                instructions = content if isinstance(content, str) else str(content)
                continue
            if isinstance(content, str):
                content = [{"type": "input_text", "text": content}]
            else:
                converted = []
                for part in content or []:
                    if part.get("type") == "text":
                        converted.append({"type": "input_text", "text": part.get("text", "")})
                    elif part.get("type") == "image_url":
                        image = part.get("image_url") or {}
                        converted.append({"type": "input_image", "image_url": image.get("url")})
                content = converted
            input_messages.append({"role": role, "content": content})
        response_payload = {
            "model": payload["model"],
            "instructions": instructions,
            "input": input_messages,
            "stream": True,
            "store": False,
        }
        headers = {"Authorization": f"Bearer {self.api_key}"}
        with httpx.Client(transport=self._transport, timeout=self.timeout) as client:
            for attempt in range(self.max_attempts):
                with client.stream(
                    "POST", f"{self.base_url}/responses", json=response_payload, headers=headers
                ) as response:
                    if response.status_code == 429 and attempt < self.max_attempts - 1:
                        if self.retry_delay:
                            time.sleep(self.retry_delay)
                        continue
                    if response.status_code >= 400:
                        detail = response.read().decode("utf-8", errors="replace")[:300]
                        raise httpx.HTTPStatusError(
                            f"LLM 请求失败 {response.status_code}: {detail}",
                            request=response.request,
                            response=response,
                        )
                    text_parts = []
                    for line in response.iter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw_event = line[5:].strip()
                        if not raw_event or raw_event == "[DONE]":
                            continue
                        try:
                            event = json.loads(raw_event)
                        except json.JSONDecodeError:
                            continue
                        if event.get("type") == "response.output_text.delta":
                            text_parts.append(event.get("delta", ""))
                        elif event.get("type") == "response.output_text.done" and not text_parts:
                            text_parts.append(event.get("text", ""))
                    return parser("".join(text_parts))
        raise RuntimeError("LLM 请求重试耗尽")  # pragma: no cover
