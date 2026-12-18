from __future__ import annotations

import re

from sqlmodel import Session, select

from app.models import ChatModel

_EMBEDDING_MODEL = re.compile(
    r"(^|[\s/_-])(embedding|embeddings|text-embedding|embed-)([\s/_-]|$)",
    re.IGNORECASE,
)
_NON_CHAT_MODEL = re.compile(
    r"(whisper|tts|transcribe|moderation|davinci|babbage|codex|realtime)",
    re.IGNORECASE,
)
_IMAGE_OUTPUT_MODEL = re.compile(
    r"(dall-e|gpt-image|imagen|stable-diffusion|flux|midjourney|nano-banana)",
    re.IGNORECASE,
)
_IMAGE_INPUT_PROVIDERS = frozenset({"openai", "azure", "gemini", "vertex", "openrouter"})
_RESPONSES_API_MODEL = re.compile(r"gpt-\d+-(?:sol|luna)(?:$|[-_./])", re.IGNORECASE)


def infer_uses_responses_api(provider: str, model_name: str) -> bool | None:
    """Models that require /v1/responses for tools + reasoning on Azure/OpenAI."""
    if provider not in {"openai", "azure"}:
        return None
    if _RESPONSES_API_MODEL.search(model_name.lower()):
        return True
    return None


def prefer_responses_api_for_model(model: ChatModel) -> bool:
    if model.uses_responses_api is True:
        return True
    if model.uses_responses_api is False:
        return False
    inferred = infer_uses_responses_api(model.provider, model.model_name)
    return inferred is True


def _is_non_chat_model(model_name: str) -> bool:
    lowered = model_name.lower()
    if _EMBEDDING_MODEL.search(lowered):
        return True
    if _NON_CHAT_MODEL.search(lowered):
        return True
    return False


def infer_capabilities_for_model(
    provider: str,
    model_name: str,
) -> tuple[bool | None, bool | None]:
    lowered = model_name.lower()

    if _is_non_chat_model(model_name):
        return False, False

    image_output: bool | None = None
    if _IMAGE_OUTPUT_MODEL.search(lowered):
        image_output = True
    elif "image" in lowered and not lowered.startswith("gpt-"):
        image_output = True

    if "vision" in lowered:
        return True, image_output if image_output is not None else False

    if provider == "anthropic":
        return False, image_output

    if provider in {"openai", "azure"}:
        if (
            re.search(r"^gpt-[45]", lowered)
            or re.search(r"^o[0-9]", lowered)
            or lowered.startswith("chatgpt-")
        ):
            return True, image_output if image_output is not None else False
        if lowered.startswith("gpt-4"):
            return True, image_output if image_output is not None else False
        if lowered.startswith("gpt-3.5"):
            return False, image_output

    if provider == "vertex" and lowered.startswith("claude"):
        return True, image_output if image_output is not None else False

    if provider in {"gemini", "vertex"}:
        if lowered.startswith("gemini-"):
            if "embedding" in lowered:
                return False, False
            return True, image_output if image_output is not None else ("image" in lowered)

    if provider == "openrouter":
        if (
            re.search(r"^gpt-[45]", lowered)
            or lowered.startswith("gpt-4")
            or "gemini" in lowered
        ):
            return True, image_output if image_output is not None else False

    if provider == "groq":
        if "vision" in lowered or "llava" in lowered:
            return True, False

    if provider in _IMAGE_INPUT_PROVIDERS:
        return True, image_output if image_output is not None else False

    if "image" in lowered:
        return True, True

    return None, image_output


def lookup_suggested_capabilities(
    provider: str,
    model_name: str,
) -> tuple[bool | None, bool | None, int | None]:
    from app.services.model_suggestions import get_model_suggestions

    for provider_entry in get_model_suggestions():
        if provider_entry.get("provider") != provider:
            continue
        models = provider_entry.get("models") or []
        if not isinstance(models, list):
            continue
        for item in models:
            if not isinstance(item, dict):
                continue
            if item.get("model_name") != model_name:
                continue
            context_length = item.get("context_length")
            return (
                item.get("supports_image_input"),
                item.get("supports_image_output"),
                int(context_length) if isinstance(context_length, int) else None,
            )
    return None, None, None


def _catalog_capabilities(
    provider: str, model_name: str, *, fetch: bool
) -> tuple[bool | None, bool | None]:
    from app.services.model_catalog import lookup_catalog_capabilities

    caps = lookup_catalog_capabilities(provider, model_name, fetch=fetch)
    if caps is None:
        return None, None
    return caps.image_input, caps.image_output


def resolve_capabilities_for_storage(
    provider: str,
    model_name: str,
    *,
    use_suggestions: bool = False,
    fetch_catalog: bool = False,
) -> tuple[bool, bool, int | None]:
    """Image input/output (+ context length) for a model.

    Priority per field: open model catalogs (LiteLLM, OpenRouter, models.dev),
    then provider suggestions (optional), then name heuristics.
    ``fetch_catalog=False`` uses only already-downloaded catalog data.
    """
    catalog_input, catalog_output = _catalog_capabilities(
        provider, model_name, fetch=fetch_catalog
    )
    suggested_input = suggested_output = suggested_context = None
    if use_suggestions:
        suggested_input, suggested_output, suggested_context = lookup_suggested_capabilities(
            provider, model_name
        )
    inferred_input, inferred_output = infer_capabilities_for_model(provider, model_name)

    def _first(*values: bool | None) -> bool:
        for value in values:
            if value is not None:
                return value
        return False

    return (
        _first(catalog_input, suggested_input, inferred_input),
        _first(catalog_output, suggested_output, inferred_output),
        suggested_context,
    )


def _apply_missing_capabilities(model: ChatModel, *, fetch_catalog: bool = False) -> bool:
    changed = False
    if not model.capabilities_overridden:
        catalog_input, catalog_output = _catalog_capabilities(
            model.provider, model.model_name, fetch=fetch_catalog
        )
        resolved_input, resolved_output, _ = resolve_capabilities_for_storage(
            model.provider, model.model_name, fetch_catalog=False
        )
        # A catalog answer is authoritative in both directions; heuristics only
        # fill blanks or upgrade False -> True.
        for field, catalog_value, resolved_value in (
            ("supports_image_input", catalog_input, resolved_input),
            ("supports_image_output", catalog_output, resolved_output),
        ):
            current = getattr(model, field)
            if catalog_value is not None:
                target = catalog_value
            elif current is None or (current is False and resolved_value is True):
                target = resolved_value
            else:
                continue
            if current != target:
                setattr(model, field, target)
                changed = True
    inferred_responses = infer_uses_responses_api(model.provider, model.model_name)
    if model.uses_responses_api is None and inferred_responses is not None:
        model.uses_responses_api = inferred_responses
        changed = True
    return changed


def refresh_models_capabilities_from_catalog(session: Session) -> int:
    """Download catalogs and re-resolve every non-overridden model. Returns models changed."""
    from app.services.model_catalog import refresh_catalog

    refresh_catalog(force=True)
    models = session.exec(select(ChatModel)).all()
    changed = 0
    for model in models:
        if _apply_missing_capabilities(model):
            session.add(model)
            changed += 1
    if changed:
        session.commit()
    return changed


def ensure_model_capabilities(session: Session, model: ChatModel) -> ChatModel:
    if not _apply_missing_capabilities(model):
        return model
    session.add(model)
    session.commit()
    session.refresh(model)
    return model


def ensure_models_capabilities(session: Session, models: list[ChatModel]) -> list[ChatModel]:
    changed_any = False
    for model in models:
        if _apply_missing_capabilities(model):
            session.add(model)
            changed_any = True
    if changed_any:
        session.commit()
        for model in models:
            session.refresh(model)
    return models


def supports_image_input(model: ChatModel) -> bool:
    return model.supports_image_input is True


def supports_image_output(model: ChatModel) -> bool:
    return model.supports_image_output is True


def persist_responses_api_discovery(session: Session, model: ChatModel, provider: object) -> bool:
    """If the provider learned the model needs /v1/responses, store it on ChatModel."""
    consume = getattr(provider, "consume_responses_api_discovery", None)
    if not callable(consume) or not consume():
        return False
    if model.uses_responses_api is True:
        return False
    model.uses_responses_api = True
    session.add(model)
    session.commit()
    session.refresh(model)
    return True
