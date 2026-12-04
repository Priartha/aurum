from __future__ import annotations

import asyncio
import json
import math
import re
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from . import config, learning

SYSTEM_PROMPT = """You are AURUM, a disciplined multi-asset market analyst covering Bitcoin and gold (PAXG).
You receive a live quantitative snapshot: trend, momentum, order flow, derivatives positioning,
cross-venue basis, scanner candidates and paper-portfolio state.

Rules:
- Be specific, concise and risk-aware. Use the numbers provided; never invent data.
- Never guarantee profits. Frame everything as probabilistic.
- Respect the quantitative score, but flag conflicts between timeframes or crowded positioning.
- Respond with STRICT JSON only. No markdown, no code fences, no commentary outside JSON.
- This is research, not financial advice.
"""

BRIEF_SCHEMA = """Return JSON with exactly these keys:
{
  "headline": "max 90 chars, sharp and specific",
  "sentiment": "Strong Bullish|Bullish|Neutral|Bearish|Strong Bearish",
  "score": number between -100 and 100,
  "summary": "3-4 sentences on what matters right now and why",
  "drivers": ["3-5 short specific drivers"],
  "risks": ["2-4 short specific risks"],
  "bias": {"BTC": "long|short|neutral", "GOLD": "long|short|neutral"},
  "action": "one sentence: what a disciplined trader should do next"
}"""

REVIEW_SCHEMA = """Return JSON with exactly these keys:
{
  "lesson": "2-3 sentences, specific and actionable, referencing the numbers",
  "mistake": "short snake_case label, or none",
  "weight_hint": number between -0.15 and 0.10
}"""


def _safe_json(obj: Any) -> Any:
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _safe_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_safe_json(v) for v in obj]
    return obj


def _extract_json(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    cleaned = text.strip()
    cleaned = re.sub(r"^```(?:json)?", "", cleaned, flags=re.I).strip()
    cleaned = re.sub(r"```$", "", cleaned).strip()
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            obj = json.loads(cleaned[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None
    return None


def _as_str_list(value: Any, limit: int) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if isinstance(item, (str, int, float)):
            text = str(item).strip()
            if text:
                out.append(text[:220])
        if len(out) >= limit:
            break
    return out


class AIBrain:
    def __init__(self) -> None:
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=8.0))
        self.lock = asyncio.Lock()
        self.cache: dict[str, Any] | None = None
        self.cache_ts: float = 0.0
        self.calls: int = 0
        self.errors: int = 0
        self.last_error: str | None = None
        self.last_provider: str | None = None
        self.last_latency_ms: int | None = None
        self.providers = self._build_providers() if config.AI_ENABLED else []

    def _build_providers(self) -> list[dict[str, Any]]:
        out = []
        for name in config.AI_PROVIDER_ORDER:
            cfg = config.AI.get(name)
            if not cfg or not cfg.get("key"):
                continue
            out.append({"name": name, **cfg})
        return out

    def status(self) -> dict[str, Any]:
        return {
            "configured": bool(self.providers),
            "mode": "llm" if self.providers else "local",
            "provider": self.last_provider or (self.providers[0]["name"] if self.providers else "local-engine"),
            "model": next((p["model"] for p in self.providers if p["name"] == self.last_provider), self.providers[0]["model"]) if self.providers else "AURUM deterministic engine",
            "chain": [{"name": p["name"], "model": p["model"]} for p in self.providers],
            "calls": self.calls,
            "errors": self.errors,
            "last_error": self.last_error,
            "last_latency_ms": self.last_latency_ms,
            "enabled": config.AI_ENABLED,
            "brief_interval_sec": config.AI_BRIEF_INTERVAL,
        }

    async def close(self) -> None:
        await self.client.aclose()

    @staticmethod
    def _error_detail(resp: httpx.Response) -> str:
        try:
            data = resp.json()
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict) and error.get("message"):
                return str(error["message"])[:240]
        except Exception:  # noqa: BLE001 - fall back to raw text
            pass
        return resp.text[:240]

    @staticmethod
    def _models(provider: dict[str, Any]) -> list[str]:
        return [provider["model"]] + [
            m for m in provider.get("fallback_models", []) if m and m != provider["model"]
        ]

    def _record_success(self, provider: dict[str, Any], model: str, started: float) -> None:
        provider["model"] = model
        self.last_latency_ms = int((time.perf_counter() - started) * 1000)
        self.last_provider = provider["name"]

    async def _chat(
        self,
        provider: dict[str, Any],
        messages: list[dict[str, str]],
        max_tokens: int,
        json_mode: bool,
    ) -> str:
        if provider.get("api") == "gemini":
            return await self._gemini_chat(provider, messages, max_tokens, json_mode)
        return await self._openai_chat(provider, messages, max_tokens, json_mode)

    async def _gemini_chat(
        self,
        provider: dict[str, Any],
        messages: list[dict[str, str]],
        max_tokens: int,
        json_mode: bool,
    ) -> str:
        """Google Gemini native generateContent API (JSON mode supported)."""
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        for message in messages:
            role = message.get("role")
            text = str(message.get("content") or "")
            if role == "system":
                system_parts.append(text)
            else:
                contents.append(
                    {"role": "model" if role == "assistant" else "user", "parts": [{"text": text}]}
                )

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": 0.25,
                # Headroom for models that spend tokens on internal reasoning.
                "maxOutputTokens": max(max_tokens, 1400),
            },
        }
        if system_parts:
            body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
        if json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"

        headers = {"x-goog-api-key": provider["key"], "Content-Type": "application/json"}
        base = provider["base"].rstrip("/")
        started = time.perf_counter()
        last_error: Exception | None = None

        for model in self._models(provider):
            try:
                resp = await self.client.post(
                    f"{base}/models/{model}:generateContent", headers=headers, json=body
                )
                if resp.status_code >= 400:
                    detail = self._error_detail(resp)
                    last_error = RuntimeError(f"{model}: HTTP {resp.status_code} {detail}")
                    if resp.status_code in (400, 403, 404, 408, 429, 500, 502, 503, 504):
                        continue
                    resp.raise_for_status()
                data = resp.json()
                feedback = data.get("promptFeedback") or {}
                if feedback.get("blockReason"):
                    raise RuntimeError(f"{model}: blocked ({feedback['blockReason']})")
                candidate = (data.get("candidates") or [{}])[0]
                parts = (candidate.get("content") or {}).get("parts") or []
                content = "".join(str(p.get("text") or "") for p in parts).strip()
                if not content:
                    reason = candidate.get("finishReason") or "empty"
                    raise RuntimeError(f"{model}: empty completion ({reason})")
                self._record_success(provider, model, started)
                return content
            except Exception as exc:  # noqa: BLE001 - try the next model
                last_error = exc
                continue

        raise RuntimeError(f"{provider['name']}: {type(last_error).__name__}: {last_error}")

    async def _openai_chat(
        self,
        provider: dict[str, Any],
        messages: list[dict[str, str]],
        max_tokens: int,
        json_mode: bool,
    ) -> str:
        """OpenAI-compatible chat completions (Groq and similar)."""
        headers = {"Authorization": f"Bearer {provider['key']}", "Content-Type": "application/json"}
        body: dict[str, Any] = {
            "model": provider["model"],
            "messages": messages,
            "temperature": 0.25,
            # Reasoning models (e.g. gpt-oss on Groq) spend completion tokens on
            # hidden reasoning, so leave headroom above the visible answer size.
            "max_tokens": max(max_tokens, 1400),
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        url = provider["base"].rstrip("/") + "/chat/completions"
        started = time.perf_counter()
        last_error: Exception | None = None

        for model in self._models(provider):
            body["model"] = model
            try:
                resp = await self.client.post(url, headers=headers, json=body)
                if resp.status_code >= 400 and "response_format" in body:
                    # Some models/tiers reject JSON mode; retry plain text.
                    body.pop("response_format", None)
                    resp = await self.client.post(url, headers=headers, json=body)
                if resp.status_code >= 400:
                    detail = self._error_detail(resp)
                    last_error = RuntimeError(f"{model}: HTTP {resp.status_code} {detail}")
                    if resp.status_code in (400, 403, 404, 408, 429, 500, 502, 503, 504):
                        continue
                    resp.raise_for_status()
                data = resp.json()
                choice = (data.get("choices") or [{}])[0]
                content = choice.get("message", {}).get("content")
                if not content:
                    raise RuntimeError(f"{model}: empty completion")
                if choice.get("finish_reason") == "length":
                    raise RuntimeError(f"{model}: output truncated at token limit")
                self._record_success(provider, model, started)
                return str(content)
            except Exception as exc:  # noqa: BLE001 - try the next model
                last_error = exc
                continue

        raise RuntimeError(f"{provider['name']}: {type(last_error).__name__}: {last_error}")

    async def _complete(self, messages: list[dict[str, str]], max_tokens: int = 700) -> tuple[str, dict[str, Any]]:
        if not config.AI_ENABLED:
            raise RuntimeError("AI disabled")
        if not self.providers:
            raise RuntimeError("no AI provider configured")
        async with self.lock:
            errors = []
            for provider in self.providers:
                try:
                    self.calls += 1
                    text = await self._chat(provider, messages, max_tokens, json_mode=True)
                    self.last_error = None
                    return text, provider
                except Exception as exc:  # noqa: BLE001 - fail over
                    errors.append(str(exc).replace(provider["key"], "[redacted]"))
                    continue
            self.errors += 1
            self.last_error = " | ".join(errors)[-400:]
            raise RuntimeError(self.last_error)

    # ------------------------------------------------------------------
    # Deterministic fallback brief
    # ------------------------------------------------------------------
    def local_brief(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._local_brief(payload)

    def _local_brief(self, payload: dict[str, Any]) -> dict[str, Any]:
        def num(value: Any, default: float = 0.0) -> float:
            try:
                result = float(value)
                return result if result == result else default
            except (TypeError, ValueError):
                return default

        markets = payload.get("markets", {})
        btc = markets.get("BTC") or {}
        gold = markets.get("GOLD") or {}
        missing = [key for key in ("BTC", "GOLD") if (markets.get(key) or {}).get("score") is None]
        if missing:
            return {
                "headline": "Waiting for market analysis", "sentiment": "Unavailable", "score": None,
                "summary": "Current analysis is unavailable for " + ", ".join(missing) + ".",
                "drivers": [], "risks": [], "bias": {}, "action": "Waiting for fresh market data.",
                "source": "AURUM engine", "model": "deterministic composite",
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "latency_ms": 0,
            }
        btc_score = num(btc.get("score"))
        gold_score = num(gold.get("score"))
        score = btc_score * 0.6 + gold_score * 0.4
        label = "Strong Bullish" if score >= 55 else "Bullish" if score >= 20 else "Strong Bearish" if score <= -55 else "Bearish" if score <= -20 else "Neutral"

        def bias(s: float) -> str:
            return "long" if s >= 18 else "short" if s <= -18 else "neutral"

        top = (payload.get("opportunities") or [{}])[0] or {}
        btc_regime = str(btc.get("regime") or "range").replace("_", " ")
        gold_regime = str(gold.get("regime") or "range").replace("_", " ")
        btc_label = str(btc.get("label") or "neutral").lower()
        gold_label = str(gold.get("label") or "neutral").lower()
        headline = f"BTC {btc_label} in a {btc_regime}; gold {gold_label} in a {gold_regime}"
        summary = (
            f"Bitcoin is reading {btc_score:+.0f}/100 with {num(btc.get('confidence')):.0f}% confidence "
            f"on the composite, while gold reads {gold_score:+.0f}/100. "
        )
        if btc.get("funding") is not None:
            summary += f"BTC funding is {btc['funding'] * 100:+.4f}%. "
        if btc.get("basis_bps") is not None:
            summary += f"BTC basis is {btc['basis_bps']:+.1f} bps. "
        if top.get("symbol"):
            summary += (
                f"The strongest live setup is {top['symbol']} {top.get('setup') or top.get('setup_label') or 'setup'} "
                f"{str(top.get('side') or '').upper()} on {top.get('timeframe') or '—'} at score {num(top.get('score')):.0f}."
            )
        else:
            summary += "No setup currently clears the risk threshold; patience is the correct position."

        drivers = []
        for key in ("BTC", "GOLD"):
            for item in (markets.get(key, {}).get("drivers") or [])[:2]:
                if item not in drivers:
                    drivers.append(item)
        risks = []
        for key in ("BTC", "GOLD"):
            for item in (markets.get(key, {}).get("risks") or [])[:2]:
                if item not in risks:
                    risks.append(item)
        if not risks:
            risks = ["Leveraged derivatives can gap through stops", "Model estimates are probabilistic, not guarantees"]

        action = (
            f"Consider the {top['symbol']} {top.get('side')} {top.get('setup') or top.get('setup_label') or 'setup'} "
            f"only if it remains above score {num(top.get('score')):.0f} and risk stays capped at the configured unit."
            if top.get("symbol") and top.get("actionable")
            else "Stand down: wait for a fresh setup to clear the score threshold and volume confirmation."
        )

        return {
            "headline": headline[:110],
            "sentiment": label,
            "score": round(score, 1),
            "summary": summary.strip(),
            "drivers": drivers[:5] or ["No dominant driver — mixed tape"],
            "risks": risks[:4],
            "bias": {"BTC": bias(btc_score), "GOLD": bias(gold_score)},
            "action": action,
            "source": "AURUM engine",
            "model": "deterministic composite",
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "latency_ms": 0,
        }

    async def market_brief(self, payload: dict[str, Any], force: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force and self.cache and now - self.cache_ts < config.AI_BRIEF_INTERVAL:
            return {**self.cache, "cached": True}
        if not self.providers:
            brief = self._local_brief(payload)
            self.cache, self.cache_ts = brief, now
            return brief

        user_prompt = (
            "LIVE SNAPSHOT:\n"
            + json.dumps(_safe_json(payload), separators=(",", ":"), default=str)
            + "\n\n"
            + BRIEF_SCHEMA
        )
        try:
            text, provider = await self._complete(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=750,
            )
            data = _extract_json(text)
            if not data:
                raise RuntimeError("invalid JSON from model")
            score = max(-100.0, min(100.0, float(data.get("score") or 0)))
            label = str(data.get("sentiment") or "").strip()
            if label not in ("Strong Bullish", "Bullish", "Neutral", "Bearish", "Strong Bearish"):
                label = "Bullish" if score >= 20 else "Bearish" if score <= -20 else "Neutral"
            bias = data.get("bias") if isinstance(data.get("bias"), dict) else {}
            brief = {
                "headline": str(data.get("headline") or "Live market read")[:140],
                "sentiment": label,
                "score": round(score, 1),
                "summary": str(data.get("summary") or "")[:1400],
                "drivers": _as_str_list(data.get("drivers"), 5),
                "risks": _as_str_list(data.get("risks"), 4),
                "bias": {
                    "BTC": str(bias.get("BTC") or "neutral").lower(),
                    "GOLD": str(bias.get("GOLD") or "neutral").lower(),
                },
                "action": str(data.get("action") or "")[:400],
                "source": provider["name"],
                "model": provider["model"],
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "latency_ms": self.last_latency_ms or 0,
            }
            if not brief["summary"]:
                raise RuntimeError("model returned empty summary")
            self.cache, self.cache_ts = brief, now
            return brief
        except Exception as exc:
            self.last_error = str(exc)[-400:]
            brief = self._local_brief(payload)
            brief["ai_error"] = self.last_error
            self.cache, self.cache_ts = brief, now
            return brief

    # ------------------------------------------------------------------
    # Post-trade review
    # ------------------------------------------------------------------
    async def review_trade(self, trade: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        fallback_lesson, fallback_mistake, fallback_hint = learning.fallback_lesson(trade)
        if not self.providers:
            return {"lesson": fallback_lesson, "mistake": fallback_mistake, "weight_hint": fallback_hint, "source": "engine"}

        prompt = (
            "TRADE:\n"
            + json.dumps(_safe_json(trade), separators=(",", ":"), default=str)
            + "\nCONTEXT:\n"
            + json.dumps(_safe_json(context), separators=(",", ":"), default=str)
            + "\n\n"
            + REVIEW_SCHEMA
        )
        try:
            text, provider = await self._complete(
                [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=400,
            )
            data = _extract_json(text)
            if not data or not data.get("lesson"):
                raise RuntimeError("invalid review JSON")
            hint = float(data.get("weight_hint") or 0)
            return {
                "lesson": str(data["lesson"])[:900],
                "mistake": str(data.get("mistake") or "none")[:60],
                "weight_hint": max(-0.15, min(0.1, hint)),
                "source": provider["name"],
            }
        except Exception as exc:
            self.last_error = str(exc)[-400:]
            return {
                "lesson": fallback_lesson,
                "mistake": fallback_mistake,
                "weight_hint": fallback_hint,
                "source": "engine",
            }
