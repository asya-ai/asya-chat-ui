from uuid import uuid4

from app.models import ChatMessage, ChatMessageAttachment
from app.services.tools import image_tool
from app.services.tools.image_tool import build_gemini_image_conversation


def _msg(role, content, status="done"):
    return ChatMessage(id=uuid4(), chat_id=uuid4(), role=role, content=content, status=status)


def _img(message, name):
    return ChatMessageAttachment(
        id=uuid4(), message_id=message.id, file_name=name, content_type="image/png"
    )


def _fake_b64(monkeypatch):
    monkeypatch.setattr(
        image_tool, "_attachment_to_base64", lambda a: (f"b64:{a.file_name}", "image/png")
    )


def test_generated_image_survives_intermediate_question(monkeypatch):
    _fake_b64(monkeypatch)
    u1 = _msg("user", "Make an image of a cucumber")
    a1 = _msg("assistant", "")
    u2 = _msg("user", "Are cucumbers fruit?")
    a2 = _msg("assistant", "Botanically, yes.")
    u3 = _msg("user", "Add cat ears to the cucumber image")
    attachments = {a1.id: [_img(a1, "generated.png")]}

    contents = build_gemini_image_conversation([u1, a1, u2, a2, u3], attachments)

    assert [c["role"] for c in contents] == ["user", "model", "user", "model", "user"]
    assert contents[1]["parts"] == [
        {
            "inline_data": {"mime_type": "image/png", "data": "b64:generated.png"},
            "thought_signature": "skip_thought_signature_validator",
        }
    ]
    assert contents[-1]["parts"] == [{"text": "Add cat ears to the cucumber image"}]


def test_only_newest_images_are_inline(monkeypatch):
    _fake_b64(monkeypatch)
    u = _msg("user", "refs")
    a = _msg("assistant", "")
    attachments = {
        u.id: [_img(u, "old1.png"), _img(u, "old2.png")],
        a.id: [_img(a, "new.png")],
    }
    contents = build_gemini_image_conversation(
        [u, a, _msg("user", "edit")], attachments, image_limit=2
    )
    user_parts = contents[0]["parts"]
    assert user_parts[0] == {"text": "[Earlier image: old1.png]"}
    assert user_parts[1]["inline_data"]["data"] == "b64:old2.png"
    assert contents[1]["parts"][0]["inline_data"]["data"] == "b64:new.png"


def test_failed_assistant_text_dropped_and_roles_merged(monkeypatch):
    _fake_b64(monkeypatch)
    history = [
        _msg("assistant", "greeting before user"),
        _msg("user", "Make a dog"),
        _msg("assistant", "Image generation not supported", status="failed"),
        _msg("user", "Try again"),
    ]
    contents = build_gemini_image_conversation(history, {})
    assert [c["role"] for c in contents] == ["user"]
    assert contents[0]["parts"] == [{"text": "Make a dog"}, {"text": "Try again"}]


def test_stored_signature_is_replayed_as_bytes(monkeypatch):
    import base64

    _fake_b64(monkeypatch)
    u = _msg("user", "Make a cat")
    a = _msg("assistant", "Here it is")
    img = _img(a, "generated.png")
    img.thought_signature = base64.b64encode(b"sig-bytes").decode()
    contents = build_gemini_image_conversation([u, a, _msg("user", "bigger")], {a.id: [img]})
    assert contents[1]["parts"][0]["thought_signature"] == b"sig-bytes"


def test_user_uploads_have_no_signature(monkeypatch):
    _fake_b64(monkeypatch)
    u = _msg("user", "Edit this")
    contents = build_gemini_image_conversation([u], {u.id: [_img(u, "upload.png")]})
    assert "thought_signature" not in contents[0]["parts"][0]


class _FakeModels:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def generate_content(self, **kwargs):
        from types import SimpleNamespace as NS

        self.calls.append(kwargs)
        part = NS(text=self.answer, thought=False)
        return NS(candidates=[NS(content=NS(parts=[part]))])


class _FakeClient:
    def __init__(self, answer):
        self.models = _FakeModels(answer)


def _edit_history():
    u1 = _msg("user", "Make a cucumber")
    a1 = _msg("assistant", "")
    u2 = _msg("user", "Add cat ears")
    a2 = _msg("assistant", "Here it is")
    u3 = _msg("user", "Edit the original one instead")
    imgs = {a1.id: [_img(a1, "orig.png")], a2.id: [_img(a2, "cat.png")]}
    return [u1, a1, u2, a2, u3], imgs


def test_resolver_picks_numbered_image(monkeypatch):
    import asyncio

    _fake_b64(monkeypatch)
    history, imgs = _edit_history()
    client = _FakeClient("1")
    target = asyncio.run(image_tool.resolve_edit_target(client, "m", history, imgs))
    assert target.file_name == "orig.png"
    sent = client.models.calls[0]["contents"]
    labels = [p["text"] for c in sent for p in c["parts"] if p.get("text", "").startswith("[Image")]
    assert labels == ["[Image 1]", "[Image 2]"]


def test_resolver_zero_or_garbage_means_no_target(monkeypatch):
    import asyncio

    _fake_b64(monkeypatch)
    history, imgs = _edit_history()
    for answer in ("0", "none", "7"):
        assert asyncio.run(
            image_tool.resolve_edit_target(_FakeClient(answer), "m", history, imgs)
        ) is None


def test_resolver_skipped_when_latest_turn_has_upload(monkeypatch):
    import asyncio

    _fake_b64(monkeypatch)
    history, imgs = _edit_history()
    imgs[history[-1].id] = [_img(history[-1], "upload.png")]
    client = _FakeClient("1")
    assert asyncio.run(image_tool.resolve_edit_target(client, "m", history, imgs)) is None
    assert client.models.calls == []


def test_resolver_never_sends_foreign_signatures(monkeypatch):
    import asyncio
    import base64

    _fake_b64(monkeypatch)
    history, imgs = _edit_history()
    for attachments in imgs.values():
        for attachment in attachments:
            attachment.thought_signature = base64.b64encode(b"nano-banana-sig").decode()
    client = _FakeClient("1")
    asyncio.run(image_tool.resolve_edit_target(client, "flash", history, imgs))
    sent = [
        p["thought_signature"]
        for c in client.models.calls[0]["contents"]
        for p in c["parts"]
        if "thought_signature" in p
    ]
    assert sent and all(sig == "skip_thought_signature_validator" for sig in sent)
