import json

import pytest
from fastapi import BackgroundTasks, Request

import core
from routers import explain


ENGLISH = (
    "Medium veins drain venous plexuses and accompany medium arteries. "
    "A key feature of medium veins is the presence of venous valves, "
    "which prevent the backflow of blood. These valves are important in the limbs."
)
DUTCH = (
    "Middelgrote aders voeren bloed af uit veneuze netwerken. Hun kleppen voorkomen "
    "dat het bloed terugstroomt, vooral in armen en benen, waar de zwaartekracht meespeelt."
)


@pytest.mark.parametrize("stream", [False, True])
def test_refresh_regenerates_after_inflight_request_even_with_usable_cache(
    monkeypatch, stream,
):
    request = core.ExplainRequest(
        file_hash="test-hash", page_index=0, language="Nederlands",
        detail_level="short", stream=stream, force_refresh=True,
    )
    old = {"markdown": DUTCH, "model": "old"}
    fresh = "Veneuze kleppen houden het bloed in de juiste richting, ook als het omhoog moet stromen."
    calls = []

    class InFlight:
        def wait(self, timeout):
            calls.append("wait")
            return True

    claims = iter([(InFlight(), False), (InFlight(), True)])
    monkeypatch.setattr(explain.auth, "require_account", lambda _request: {"id": "test-account"})
    monkeypatch.setattr(explain, "ensure_document_exists", lambda *_args: {"total_pages": 1})
    monkeypatch.setattr(explain, "quota_gate", lambda *_args, **_kw: None)
    monkeypatch.setattr(explain, "prefetch_ahead", lambda *_args: None)
    monkeypatch.setattr(explain, "prepare_explain_inputs", lambda *_args: {
        "contents": [], "system_instruction": "prompt", "used_vision": False, "minimum_words": 0,
    })
    monkeypatch.setattr(explain, "claim_generation", lambda _key: next(claims))
    monkeypatch.setattr(explain, "release_generation", lambda _key: None)
    monkeypatch.setattr(explain, "load_explanation_cache", lambda _key: old)

    def generate(_contents, _prompt, **kw):
        assert kw["explanation_language"] == "Nederlands"
        calls.append("generate")
        return fresh, "new"

    def stream_markdown(contents, prompt, cache_key, used_vision, **kw):
        assert cache_key
        text, model = generate(contents, prompt, **kw)
        yield core.sse_event({"type": "delta", "text": text})
        yield core.sse_event({"type": "done", "model": model, "cached": False})

    monkeypatch.setattr(explain, "generate_markdown", generate)
    monkeypatch.setattr(explain, "stream_markdown", stream_markdown)
    monkeypatch.setattr(explain, "save_explanation_cache", lambda *_args: None)
    monkeypatch.setattr(explain, "StreamingResponse", lambda body, **_kw: body)

    response = explain.explain(request, BackgroundTasks(), Request({"type": "http"}))
    if stream:
        assert fresh in "".join(response)
    else:
        assert response["markdown"] == fresh and response["cached"] is False
    assert calls == ["wait", "generate"]


def test_english_slide_explanation_is_repaired_before_stream_or_cache(monkeypatch):
    class Candidate:
        label = "test-provider"

        def stream(self, _contents, prompt, _temperature):
            assert "in Nederlands" in prompt
            yield ENGLISH[:120]
            yield ENGLISH[120:]

        def generate(self, _contents, prompt, _temperature):
            assert "Schrijf de volledige uitleg in het Nederlands" in prompt
            return DUTCH

    monkeypatch.setattr(core.ai_engine, "candidates", lambda **_kwargs: [Candidate()])
    monkeypatch.setattr(core.ai_engine, "candidate_available", lambda _candidate: True)
    monkeypatch.setattr(core.ai_engine, "report_success", lambda *_a, **_kw: None)
    saved = []
    monkeypatch.setattr(core, "save_explanation_cache", lambda _key, markdown, *_a: saved.append(markdown))

    prompt = core.build_system_instruction("Nederlands", "short_plus", False)
    req = core.ExplainRequest(file_hash="hash", page_index=0, language="Nederlands")
    assert not explain._usable_cached_explanation({"markdown": ENGLISH}, req)
    assert explain._usable_cached_explanation({"markdown": DUTCH}, req)
    assert core.explanation_matches_language(
        'De term "Great and small saphenous veins" verwijst naar twee oppervlakkige aders in het been.',
        "Nederlands",
    )
    assert core.explanation_matches_language(ENGLISH, "English")
    contents = [core.Message(role="user", parts=[core.text_part(ENGLISH)])]
    events = [json.loads(event.removeprefix("data: ")) for event in core.stream_markdown(
        contents, prompt, "test-key", interactive=True, explanation_language="Nederlands",
    )]

    assert "".join(event.get("text", "") for event in events) == DUTCH
    assert events[-1]["type"] == "done"
    assert saved == [DUTCH]
