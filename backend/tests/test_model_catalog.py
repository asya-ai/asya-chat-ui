import time

import pytest

from app.models import ChatModel
from app.services import model_catalog
from app.services.model_capabilities import (
    _apply_missing_capabilities,
    infer_capabilities_for_model,
    resolve_capabilities_for_storage,
)


LITELLM = {
    "sample_spec": {"mode": "chat"},
    "vertex_ai/gemini-2.5-flash-image": {
        "litellm_provider": "vertex_ai-language-models",
        "mode": "image_generation",
        "supports_vision": True,
    },
    "gpt-4o": {"litellm_provider": "openai", "mode": "chat", "supports_vision": True},
    "gpt-3.5-turbo": {"litellm_provider": "openai", "mode": "chat", "supports_vision": False},
}
OPENROUTER = {
    "data": [
        {
            "id": "google/gemini-3-pro-image-preview",
            "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["image", "text"]},
        }
    ]
}
MODELS_DEV = {
    "google-vertex": {
        "models": {
            "gemini-nano-banana-2.1": {"modalities": {"input": ["text", "image"], "output": ["text", "image"]}},
        }
    }
}


@pytest.fixture
def catalog(monkeypatch):
    payloads = {
        model_catalog._LITELLM_URL: LITELLM,
        model_catalog._OPENROUTER_MODELS_URL: OPENROUTER,
        model_catalog._MODELS_DEV_URL: MODELS_DEV,
    }
    monkeypatch.setattr(model_catalog, "_fetch_json", lambda url: payloads.get(url))
    monkeypatch.setattr(model_catalog, "_cache", None)
    assert model_catalog.refresh_catalog(force=True)
    yield
    monkeypatch.setattr(model_catalog, "_cache", None)


def test_litellm_modes_and_vision(catalog):
    caps = model_catalog.lookup_catalog_capabilities("openai", "gpt-4o")
    assert (caps.image_input, caps.image_output) == (True, False)
    caps = model_catalog.lookup_catalog_capabilities("openai", "gpt-3.5-turbo")
    assert (caps.image_input, caps.image_output) == (False, False)


def test_openrouter_modalities_for_openrouter_and_author(catalog):
    caps = model_catalog.lookup_catalog_capabilities("openrouter", "google/gemini-3-pro-image-preview")
    assert caps.image_output is True
    caps = model_catalog.lookup_catalog_capabilities("gemini", "gemini-3-pro-image-preview")
    assert caps.image_output is True


def test_models_dev_vertex(catalog):
    caps = model_catalog.lookup_catalog_capabilities("vertex", "gemini-nano-banana-2.1")
    assert (caps.image_input, caps.image_output) == (True, True)


def test_litellm_vertex_provider_alias(catalog):
    caps = model_catalog.lookup_catalog_capabilities("vertex", "gemini-2.5-flash-image")
    assert caps.image_output is True


def test_unknown_model_returns_none(catalog):
    assert model_catalog.lookup_catalog_capabilities("openai", "nonexistent-model") is None


def test_lookup_without_fetch_never_downloads(monkeypatch):
    monkeypatch.setattr(model_catalog, "_cache", None)

    def boom(url):
        raise AssertionError("network used")

    monkeypatch.setattr(model_catalog, "_fetch_json", boom)
    assert model_catalog.lookup_catalog_capabilities("openai", "gpt-4o") is None


def test_catalog_beats_heuristics(catalog):
    # Heuristics alone say gpt-3.5 has no vision either; use a case where they differ.
    assert infer_capabilities_for_model("vertex", "gemini-2.5-flash-image")[1] is True
    _, output, _ = resolve_capabilities_for_storage("openai", "gpt-4o")
    assert output is False


def test_name_heuristic_detects_nano_banana(monkeypatch):
    monkeypatch.setattr(model_catalog, "_cache", None)
    assert infer_capabilities_for_model("vertex", "gemini-nano-banana-2.1")[1] is True


def test_catalog_corrects_stored_false(catalog):
    model = ChatModel(
        provider="vertex",
        model_name="gemini-nano-banana-2.1",
        display_name="Nano Banana",
        supports_image_input=True,
        supports_image_output=False,
    )
    assert _apply_missing_capabilities(model) is True
    assert model.supports_image_output is True


def test_admin_override_is_never_touched(catalog):
    model = ChatModel(
        provider="vertex",
        model_name="gemini-nano-banana-2.1",
        display_name="Nano Banana",
        supports_image_input=False,
        supports_image_output=False,
        capabilities_overridden=True,
    )
    _apply_missing_capabilities(model)
    assert (model.supports_image_input, model.supports_image_output) == (False, False)


def test_failed_fetch_keeps_previous_cache(monkeypatch, catalog):
    monkeypatch.setattr(model_catalog, "_fetch_json", lambda url: None)
    assert model_catalog.refresh_catalog(force=True) is True
    assert model_catalog.lookup_catalog_capabilities("openai", "gpt-4o") is not None
