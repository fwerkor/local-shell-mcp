"""Public model metadata fallback for recognized provider endpoints."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from time import monotonic
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

_CATALOG_URL = "https://models.dev/api.json"
_TTL = 6 * 60 * 60
_RETRY = 10 * 60
_MAX_BYTES = 16 * 1024 * 1024

# The protocol alone is not a provider identity. In particular a private
# OpenAI-compatible deployment can have a different effective context limit.
# Separate plan endpoints only when they identify the plan unambiguously.
_ENDPOINTS = {
    ("api.openai.com", "/v1"): ("openai", {"openai", "openai-responses"}),
    ("api.anthropic.com", "/v1"): ("anthropic", {"anthropic"}),
    ("generativelanguage.googleapis.com", "/v1beta"): ("google", {"google"}),
    ("generativelanguage.googleapis.com", "/v1"): ("google", {"google"}),
    ("openrouter.ai", "/api/v1"): ("openrouter", {"openai", "openai-responses"}),
    ("api.deepseek.com", ""): ("deepseek", {"openai"}),
    ("api.deepseek.com", "/v1"): ("deepseek", {"openai"}),
    ("api.x.ai", "/v1"): ("xai", {"openai", "openai-responses"}),
    ("api.mistral.ai", "/v1"): ("mistral", {"openai"}),
    ("api.groq.com", "/openai/v1"): ("groq", {"openai"}),
    ("api.together.xyz", "/v1"): ("togetherai", {"openai"}),
    ("api.cerebras.ai", "/v1"): ("cerebras", {"openai"}),
    ("api.fireworks.ai", "/inference/v1"): ("fireworks-ai", {"openai"}),
    ("api.moonshot.ai", "/v1"): ("moonshotai", {"openai"}),
    ("api.moonshot.cn", "/v1"): ("moonshotai-cn", {"openai"}),
    ("api.z.ai", "/api/paas/v4"): ("zai", {"openai"}),
    ("api.z.ai", "/api/coding/paas/v4"): ("zai-coding-plan", {"openai"}),
    ("dashscope-intl.aliyuncs.com", "/compatible-mode/v1"): ("alibaba", {"openai"}),
    ("integrate.api.nvidia.com", "/v1"): ("nvidia", {"openai"}),
    ("api.deepinfra.com", "/v1/openai"): ("deepinfra", {"openai"}),
    ("api.sambanova.ai", "/v1"): ("sambanova", {"openai"}),
    ("api.perplexity.ai", ""): ("perplexity", {"openai"}),
    ("api.stepfun.com", "/v1"): ("stepfun", {"openai"}),
    ("router.huggingface.co", "/v1"): ("huggingface", {"openai"}),
    ("opencode.ai", "/inference/openai/v1"): ("opencode", {"openai"}),
    ("opencode.ai", "/zen/v1"): ("opencode", {"openai"}),
    ("opencode.ai", "/inference/go/openai/v1"): ("opencode-go", {"openai"}),
    ("opencode.ai", "/zen/go/v1"): ("opencode-go", {"openai"}),
}
_PROVIDERS = frozenset(provider for provider, _ in _ENDPOINTS.values())


def _provider(kind: str, base: str) -> str | None:
    try:
        url = urlsplit(base)
        if (url.scheme != "https" or url.port not in (None, 443)
                or url.username is not None or url.password is not None
                or url.query or url.fragment):
            return None
        entry = _ENDPOINTS.get((url.hostname, url.path.rstrip("/")))
    except ValueError:
        return None
    return entry[0] if entry and kind in entry[1] else None


@dataclass
class ModelCatalog:
    contexts: dict[str, dict[str, int]] = field(default_factory=dict)
    outputs: dict[str, dict[str, int]] = field(default_factory=dict)
    plugin_sources: dict[str, dict] = field(default_factory=dict)


def _parse_catalog(data: dict) -> ModelCatalog:
    if not isinstance(data, dict):
        raise ValueError("Invalid public model catalog")
    result = ModelCatalog()
    for provider in _PROVIDERS:
        entry = data.get(provider)
        models = entry.get("models") if isinstance(entry, dict) else None
        if not isinstance(models, dict):
            continue
        # V1 authentication plugins may expect OpenCode's built-in provider
        # source. Keep a bounded, text-generation-only projection separately
        # from context metadata used by ordinary API channels.
        sdk = entry.get("npm")
        api = entry.get("api") or {
            "openai": "https://api.openai.com/v1",
            "anthropic": "https://api.anthropic.com/v1",
            "google": "https://generativelanguage.googleapis.com/v1beta",
        }.get(provider)
        source_models = {}
        for model, item in models.items():
            if not (isinstance(model, str) and isinstance(item, dict) and item.get("id", model) == model):
                continue
            limit = item.get("limit")
            modalities = item.get("modalities")
            if (isinstance(sdk, str) and isinstance(modalities, dict)
                    and isinstance(modalities.get("output"), list)
                    and "text" in modalities["output"]
                    and item.get("type") in (None, "language", "chat", "text")
                    and item.get("status") != "deprecated"
                    and 0 < len(model) <= 200 and model.strip() == model
                    and not any(ord(char) < 32 for char in model)):
                override = item.get("provider") or {}
                if isinstance(override, dict) and override.get("npm", sdk) == sdk and override.get("api", api) == api:
                    source_models[model] = {
                        "id": model, "name": item.get("name", model),
                        "limit": {key: value for key, value in (limit or {}).items()
                                  if key in ("context", "output") and type(value) is int and 0 < value <= 2_000_000}
                                  if isinstance(limit, dict) else {},
                    }
            if not isinstance(limit, dict):
                continue
            for field_name, target in (("context", result.contexts), ("output", result.outputs)):
                value = limit.get(field_name)
                if type(value) is int and 0 < value <= 2_000_000:
                    target.setdefault(provider, {})[model] = value
        if source_models and len(source_models) <= 128:
            result.plugin_sources[provider] = {
                "name": entry.get("name", provider), "npm": sdk, "api": api,
                "models": source_models,
            }
    if not result.contexts and not result.outputs:
        raise ValueError("No supported providers in public model catalog")
    return result


async def _download_catalog() -> ModelCatalog:
    # No channel URL, model ID or credential is sent to this public endpoint.
    async with (
        asyncio.timeout(20),
        httpx.AsyncClient(timeout=10, follow_redirects=False) as client,
        client.stream("GET", _CATALOG_URL, headers={"accept": "application/json"}) as response,
    ):
        response.raise_for_status()
        content = bytearray()
        async for chunk in response.aiter_bytes():
            if len(content) + len(chunk) > _MAX_BYTES:
                raise ValueError("Public model catalog is too large")
            content.extend(chunk)
    return _parse_catalog(json.loads(content))


class _CatalogCache:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._catalog = ModelCatalog()
        self._next_refresh = 0.0

    async def get(self) -> ModelCatalog:
        if monotonic() < self._next_refresh:
            return self._catalog
        async with self._lock:
            if monotonic() < self._next_refresh:
                return self._catalog
            try:
                catalog = await _download_catalog()
            except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError) as exc:
                # A fallback outage must never invalidate successful upstream
                # discovery or discard the last good in-process catalog.
                logger.warning("Public model metadata refresh failed: %s", type(exc).__name__)
                self._next_refresh = monotonic() + _RETRY
            else:
                self._catalog = catalog
                self._next_refresh = monotonic() + _TTL
            return self._catalog


_cache = _CatalogCache()


async def plugin_provider_sources(providers: list[str]) -> dict:
    """Return public source metadata only for explicitly declared V1 providers."""
    requested = _PROVIDERS.intersection(providers)
    if not requested:
        return {}
    catalog = await _cache.get()
    return {key: catalog.plugin_sources[key] for key in requested if key in catalog.plugin_sources}


async def fill_missing_contexts(kind: str, base: str, models: dict[str, int | None], *,
                                outputs: dict[str, int] | None = None) -> None:
    provider = _provider(kind, base)
    missing = [model for model, limit in models.items() if limit is None]
    missing_outputs = [model for model in models if model not in outputs] if outputs is not None else []
    if not provider or not (missing or missing_outputs):
        return
    catalog = await _cache.get()
    contexts = catalog.contexts.get(provider, {})
    for model in missing:
        if model in contexts:
            models[model] = contexts[model]
    if outputs is not None:
        output_limits = catalog.outputs.get(provider, {})
        for model in missing_outputs:
            if model in output_limits:
                outputs[model] = output_limits[model]
