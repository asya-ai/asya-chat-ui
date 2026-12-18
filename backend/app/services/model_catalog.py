"""Image input/output capabilities from open model catalogs.

Sources, in priority order:
  1. LiteLLM model_prices_and_context_window.json (supports_vision, mode, modalities)
  2. OpenRouter /api/v1/models (architecture.input_modalities / output_modalities)
  3. models.dev api.json (modalities.input / modalities.output)

Fetching is slow (several MB), so callers on hot paths use ``fetch=False`` to
read only what is already cached; the daily refresh task and model creation fetch.
"""

from dataclasses import dataclass
import logging
import threading
import time

from app.services.model_pricing import (
    _fetch_json,
    _model_name_candidates,
    _normalize_key,
    _provider_candidates,
)

logger = logging.getLogger(__name__)

_LITELLM_URL = (
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
)
_OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
_MODELS_DEV_URL = "https://models.dev/api.json"
_CACHE_TTL_SECONDS = 6 * 60 * 60

# models.dev provider ids -> our provider keys (as produced by _provider_candidates).
_MODELS_DEV_PROVIDER_ALIASES = {
    "google": "google",
    "google-vertex": "vertex",
    "openai": "openai",
    "azure": "azure",
    "anthropic": "anthropic",
    "groq": "groq",
    "openrouter": "openrouter",
}


@dataclass(frozen=True)
class CatalogCapabilities:
    image_input: bool | None
    image_output: bool | None


@dataclass(frozen=True)
class _CatalogCache:
    fetched_at: float
    by_provider: dict[str, dict[str, CatalogCapabilities]]


_cache: _CatalogCache | None = None
_lock = threading.Lock()


def _modalities(value: object) -> set[str] | None:
    if not isinstance(value, list):
        return None
    return {str(item).strip().lower() for item in value if isinstance(item, str)}


def _index(
    by_provider: dict[str, dict[str, CatalogCapabilities]],
    provider: str,
    key: str,
    caps: CatalogCapabilities,
) -> None:
    if caps.image_input is None and caps.image_output is None:
        return
    entries = by_provider.setdefault(_normalize_key(provider), {})
    normalized_provider = _normalize_key(provider)
    keys = [key]
    normalized_key = _normalize_key(key)
    if normalized_key.startswith(f"{normalized_provider}/"):
        keys.append(normalized_key.removeprefix(f"{normalized_provider}/"))
    for item in keys:
        for candidate in _model_name_candidates(item):
            # First source wins; sources are merged in priority order.
            entries.setdefault(candidate, caps)


def _merge_litellm(by_provider: dict[str, dict[str, CatalogCapabilities]], payload: dict) -> None:
    for key, item in payload.items():
        if not isinstance(key, str) or not isinstance(item, dict) or key == "sample_spec":
            continue
        provider = item.get("litellm_provider")
        if not isinstance(provider, str):
            provider = key.split("/", 1)[0] if "/" in key else ""
        if not provider:
            continue
        if provider.startswith("vertex_ai"):
            provider = "vertex"
        mode = item.get("mode")
        inputs = _modalities(item.get("supported_modalities"))
        outputs = _modalities(item.get("supported_output_modalities"))

        image_input: bool | None = None
        if isinstance(item.get("supports_vision"), bool):
            image_input = item["supports_vision"]
        elif inputs is not None:
            image_input = "image" in inputs

        image_output: bool | None = None
        if outputs is not None:
            image_output = "image" in outputs
        elif mode == "image_generation":
            image_output = True
        elif mode == "chat":
            image_output = False

        _index(by_provider, provider, key, CatalogCapabilities(image_input, image_output))


def _merge_openrouter(
    by_provider: dict[str, dict[str, CatalogCapabilities]], payload: dict
) -> None:
    models = payload.get("data")
    if not isinstance(models, list):
        return
    for item in models:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        architecture = item.get("architecture")
        if not isinstance(architecture, dict):
            continue
        inputs = _modalities(architecture.get("input_modalities"))
        outputs = _modalities(architecture.get("output_modalities"))
        caps = CatalogCapabilities(
            image_input=("image" in inputs) if inputs is not None else None,
            image_output=("image" in outputs) if outputs is not None else None,
        )
        model_id = item["id"]
        _index(by_provider, "openrouter", model_id, caps)
        # Also expose under the routed author (google/…, openai/…) for direct providers.
        if "/" in model_id:
            author, slug = model_id.split("/", 1)
            _index(by_provider, author, slug, caps)


def _merge_models_dev(
    by_provider: dict[str, dict[str, CatalogCapabilities]], payload: dict
) -> None:
    for provider_id, provider_entry in payload.items():
        if not isinstance(provider_entry, dict):
            continue
        provider = _MODELS_DEV_PROVIDER_ALIASES.get(str(provider_id).lower())
        if not provider:
            continue
        models = provider_entry.get("models")
        if not isinstance(models, dict):
            continue
        for model_id, item in models.items():
            if not isinstance(item, dict):
                continue
            modalities = item.get("modalities")
            if not isinstance(modalities, dict):
                continue
            inputs = _modalities(modalities.get("input"))
            outputs = _modalities(modalities.get("output"))
            caps = CatalogCapabilities(
                image_input=("image" in inputs) if inputs is not None else None,
                image_output=("image" in outputs) if outputs is not None else None,
            )
            _index(by_provider, provider, str(model_id), caps)


def refresh_catalog(force: bool = False) -> bool:
    """Download catalogs into the in-process cache. Returns True when data is available."""
    global _cache
    with _lock:
        now = time.monotonic()
        if not force and _cache and now - _cache.fetched_at < _CACHE_TTL_SECONDS:
            return True
        by_provider: dict[str, dict[str, CatalogCapabilities]] = {}
        fetched = False
        litellm = _fetch_json(_LITELLM_URL)
        if isinstance(litellm, dict):
            _merge_litellm(by_provider, litellm)
            fetched = True
        openrouter = _fetch_json(_OPENROUTER_MODELS_URL)
        if isinstance(openrouter, dict):
            _merge_openrouter(by_provider, openrouter)
            fetched = True
        models_dev = _fetch_json(_MODELS_DEV_URL)
        if isinstance(models_dev, dict):
            _merge_models_dev(by_provider, models_dev)
            fetched = True
        if not fetched:
            logger.warning("Model capability catalogs unavailable; using name heuristics")
            return _cache is not None
        _cache = _CatalogCache(fetched_at=now, by_provider=by_provider)
        return True


def lookup_catalog_capabilities(
    provider: str | None,
    model_name: str | None,
    *,
    fetch: bool = False,
) -> CatalogCapabilities | None:
    """Return catalog capabilities, or None when the model is not listed.

    With ``fetch=False`` only already-cached data is used (never blocks on network).
    """
    if not provider or not model_name:
        return None
    if fetch:
        refresh_catalog()
    cache = _cache
    if cache is None:
        return None
    for provider_key in _provider_candidates(provider, model_name):
        entries = cache.by_provider.get(provider_key, {})
        for candidate in _model_name_candidates(model_name):
            caps = entries.get(candidate)
            if caps:
                return caps
    return None
