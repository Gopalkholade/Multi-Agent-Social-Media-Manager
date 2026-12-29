"""LiteLLM-backed multi-tier LLM provider with FinOps cost tracking."""
from __future__ import annotations

import hashlib
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import litellm

from src.core.config import TIER_LLM_DEFAULTS, ServiceTier, get_settings
from src.core.finops import FinOpsTracker


@dataclass
class LLMResponse:
    content: str
    model: str
    usd_cost: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0


class LLMProvider(ABC):
    @abstractmethod
    async def generate(
        self,
        agent_name: str,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 2000,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        raise NotImplementedError

    @abstractmethod
    async def embed(self, text: str) -> list[float]:
        raise NotImplementedError


def normalize_embedding_dim(vec: list[float], target_dim: int = 1536) -> list[float]:
    """Pad or truncate an embedding vector to target_dim and L2-normalize it."""
    if len(vec) < target_dim:
        adjusted = list(vec) + [0.0] * (target_dim - len(vec))
    else:
        adjusted = list(vec[:target_dim])
    norm = math.sqrt(sum(v * v for v in adjusted))
    if norm > 0.0:
        return [v / norm for v in adjusted]
    return adjusted


def deterministic_hash_embedding(text: str, dimensions: int = 1536) -> list[float]:
    """Local zero-cost normalized embedding fallback when no embedding API key is set."""
    vec = [0.0] * dimensions
    tokens = text.lower().split()
    if not tokens:
        return vec
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dimensions
        sign = 1.0 if digest[4] % 2 == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


class LiteLLMProvider(LLMProvider):
    """Routes agent calls to Ollama/Gemini/OpenRouter/Claude/GPT via LiteLLM."""

    def __init__(
        self,
        tier: ServiceTier,
        finops: FinOpsTracker,
        tier_config: dict[str, Any] | None = None,
        byok_keys: dict[str, str] | None = None,
    ) -> None:
        self.tier = tier
        self.finops = finops
        self.tier_config = tier_config or {}
        self.byok_keys = byok_keys or {}
        self.settings = get_settings()

    def resolve_model(self, agent_name: str) -> str:
        overrides = self.tier_config.get("llm_routing", {})
        if overrides.get(agent_name):
            return str(overrides[agent_name])
        model = TIER_LLM_DEFAULTS[self.tier].get(agent_name, "gemini/gemini-2.0-flash")
        if (
            agent_name != "embedding"
            and self.tier == ServiceTier.LEAN
            and model.startswith(("gemini/", "openrouter/", "openai/", "anthropic/"))
            and self._api_key_for_model(model) is None
        ):
            return self.settings.ollama_default_model
        return model

    def _api_key_for_model(self, model: str) -> str | None:
        lower = model.lower()
        if lower.startswith("openai/"):
            return self.byok_keys.get("openai") or self.settings.openai_api_key or None
        if lower.startswith("anthropic/"):
            return self.byok_keys.get("anthropic") or self.settings.anthropic_api_key or None
        if lower.startswith("openrouter/"):
            return self.byok_keys.get("openrouter") or self.settings.openrouter_api_key or None
        if lower.startswith("gemini/"):
            return self.byok_keys.get("gemini") or self.settings.gemini_api_key or None
        return None

    async def generate(
        self,
        agent_name: str,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 2000,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        self.finops.ensure_within_budget()
        model = self.resolve_model(agent_name)
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        api_key = self._api_key_for_model(model)
        if api_key:
            kwargs["api_key"] = api_key
        if model.startswith("ollama/"):
            kwargs["api_base"] = self.settings.ollama_base_url
        if response_format:
            kwargs["response_format"] = response_format

        response = await litellm.acompletion(**kwargs)
        content = response.choices[0].message.content or ""
        usage = getattr(response, "usage", None)
        in_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        out_tok = int(getattr(usage, "completion_tokens", 0) or 0)

        try:
            cost = float(litellm.completion_cost(completion_response=response) or 0.0)
        except Exception:
            cost = 0.0

        self.finops.record_spend(agent_name, cost)
        self._emit_langfuse_trace(
            agent_name=agent_name,
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            completion=content,
            input_tokens=in_tok,
            output_tokens=out_tok,
            usd_cost=cost,
        )
        return LLMResponse(
            content=content,
            model=model,
            usd_cost=cost,
            input_tokens=in_tok,
            output_tokens=out_tok,
        )

    def _emit_langfuse_trace(
        self,
        *,
        agent_name: str,
        model: str,
        system_prompt: str,
        user_prompt: str,
        completion: str,
        input_tokens: int,
        output_tokens: int,
        usd_cost: float,
    ) -> None:
        if not (self.settings.langfuse_public_key and self.settings.langfuse_secret_key):
            return
        try:
            from langfuse import Langfuse

            lf = Langfuse(
                public_key=self.settings.langfuse_public_key,
                secret_key=self.settings.langfuse_secret_key,
                host=self.settings.langfuse_host,
            )
            trace = lf.trace(name=f"agent:{agent_name}", metadata={"tier": self.tier.value})
            trace.generation(
                name=agent_name,
                model=model,
                input=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                output=completion,
                usage={"input": input_tokens, "output": output_tokens},
                metadata={"usd_cost": usd_cost},
            )
        except Exception:
            pass

    async def embed(self, text: str) -> list[float]:
        model = self.resolve_model("embedding")
        api_key = self._api_key_for_model(model) or self.settings.openai_api_key
        if not api_key and not model.startswith("ollama/"):
            if self.settings.ollama_embedding_model:
                model = self.settings.ollama_embedding_model
            else:
                return deterministic_hash_embedding(text, self.settings.embedding_dimensions)

        kwargs: dict[str, Any] = {"model": model, "input": [text]}
        if api_key:
            kwargs["api_key"] = api_key
        if model.startswith("ollama/"):
            kwargs["api_base"] = self.settings.ollama_base_url

        try:
            response = await litellm.aembedding(**kwargs)
            raw_vec = list(response.data[0]["embedding"])
            return normalize_embedding_dim(raw_vec, self.settings.embedding_dimensions)
        except Exception:
            return deterministic_hash_embedding(text, self.settings.embedding_dimensions)
