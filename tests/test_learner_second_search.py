import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from openai import OpenAIError
import pytest

import learner_preview as preview
import learner_preview_editor as editor


CUES = {1: "Could you call it off?", 2: "Do not take the bait."}
BASE = [{"cue": 1, "surface": "call it off", "ru": "отменить"}]
EXTRA = {"cue": 2, "surface": "take the bait", "ru": "попасться на уловку"}


def sdk_answer(payload):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def test_request_matches_recorded_experimental_sdk_replay(monkeypatch):
    sdk = MagicMock()
    create = sdk.return_value.__enter__.return_value.chat.completions.create
    create.return_value = sdk_answer({"nominations": [EXTRA]})
    monkeypatch.setattr(preview, "OpenAI", sdk)
    assert preview._request_additional(CUES, "api-key-for-tests", BASE) == [EXTRA]
    # Fingerprint of the actual constructor and create calls captured from the
    # frozen ordinary-pass experiment with these exact cues, base draft and key.
    encoded = json.dumps([sdk.call_args.kwargs, create.call_args.kwargs], sort_keys=True,
                         ensure_ascii=False, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == "c849500d46f92b6d8d1c1bcc64405bbfa30985cb7e7b8a69f4de228164d28604"


def test_pool_keeps_original_order_and_displaces_only_the_tail():
    cues = {n: "I might change my mind." for n in range(1, 16)}
    base = [{"cue": n, "surface": f"candidate {n}", "ru": "слово"} for n in range(1, 13)]
    new = [{"cue": 13, "surface": "change my mind", "ru": "передумать"},
           {"cue": 14, "surface": "might change", "ru": "могу изменить"}]
    ghost = {"cue": 15, "surface": "throw it away", "ru": "выбросить"}
    assert preview._merge_additional(base, [*new, ghost], cues) == base[:10] + new
    assert len(base) == 12
    base[11]["surface"] = "“CHANGE MY MIND!”"
    same_cue = {**new[1], "cue": 1}
    assert preview._merge_additional(base, [same_cue, new[0], ghost, new[1]], cues) == base
    assert preview._merge_additional([], [new[0], new[0], new[1]], cues) == new


@pytest.fixture
def episode(tmp_path, monkeypatch):
    source = tmp_path / "show.srt"
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\n" + CUES[1] +
                      "\n\n2\n00:00:03,000 --> 00:00:04,000\n" + CUES[2] + "\n")
    output = tmp_path / "translations"
    output.mkdir()
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "test")
    return source, output


@pytest.mark.parametrize("options", [{"is_tv_episode": True}, {"is_tv_episode": False}, {}], ids=["episode", "movie", "default"])
def test_cold_model_calls_by_media_type_and_warm_zero(episode, monkeypatch, options):
    source, output = episode
    is_tv = options.get("is_tv_episode", False)
    calls = []
    sdk = MagicMock()
    def respond(**kwargs):
        name = kwargs["response_format"]["json_schema"]["name"]
        calls.append(name)
        if name == "episode_preview":
            return sdk_answer({"cards": BASE})
        if name == "additional_nominations":
            return sdk_answer({"nominations": [EXTRA]})
        entries = json.loads(kwargs["messages"][-1]["content"])
        assert [e["cue"] for e in entries] == ([1, 2] if is_tv else [1])
        return sdk_answer({"cards": [{"id": e["id"], "cue": e["cue"], "surface": e["surface"], "ru": e["ru"]}
                                      for e in entries]})
    sdk.return_value.__enter__.return_value.chat.completions.create.side_effect = respond
    monkeypatch.setattr(preview, "OpenAI", sdk)
    monkeypatch.setattr(editor, "OpenAI", sdk)
    shown = preview.get_learner_preview(source, output, **options)
    assert [r[0] for r in shown] == (["call it off", "take the bait"] if is_tv else ["call it off"])
    expected = ["episode_preview", "additional_nominations", "editorial_review"] if is_tv else ["episode_preview", "editorial_review"]
    assert calls == expected
    assert json.loads(next(output.glob("learner_preview_ru_v3_*.json")).read_text()) == BASE
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: pytest.fail("warm screen"))
    assert preview.get_learner_preview(source, output, **options) == shown and calls == expected


@pytest.mark.parametrize("outcome", ["empty", "sdk_error", "timeout"])
def test_v3_draft_survives_empty_or_failed_search_and_retry(episode, monkeypatch, outcome):
    source, output = episode
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    draft = output / f"learner_preview_ru_v3_{digest}.json"
    draft.write_text(json.dumps(BASE))
    original = draft.read_bytes()
    searches = []
    def additional(cues, key, base):
        searches.append(base)
        if outcome == "timeout":
            raise TimeoutError
        if outcome == "sdk_error":
            raise OpenAIError("offline")
        return []
    reviews = []
    def review(entries, key):
        reviews.append(entries)
        return [] if len(reviews) == 1 else BASE
    monkeypatch.setattr(preview, "_generate", lambda *_: pytest.fail("v3 draft should be reused"))
    monkeypatch.setattr(preview, "_request_additional", additional)
    monkeypatch.setattr(preview, "_review", review)
    assert preview.get_learner_preview(source, output, is_tv_episode=True) == []
    expected = [("call it off", "отменить", CUES[1])]
    assert preview.get_learner_preview(source, output, is_tv_episode=True) == expected
    assert preview.get_learner_preview(source, output, is_tv_episode=True) == expected
    assert len(searches) == (1 if outcome == "empty" else 2)
    assert len(reviews) == 2 and all([e["cue"] for e in batch] == [1] for batch in reviews)
    assert draft.read_bytes() == original


def test_nominations_cache_follows_actual_base_pool(episode, monkeypatch):
    source, output = episode
    calls = []
    def request(cues, key, base):
        calls.append(base)
        return [EXTRA] if len(calls) == 1 else []
    monkeypatch.setattr(preview, "_request_additional", request)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert preview._second_search(BASE, CUES, "test", output, digest) == BASE + [EXTRA]
    assert preview._second_search(BASE, CUES, "test", output, digest) == BASE + [EXTRA]
    assert preview._second_search([EXTRA], CUES, "test", output, digest) == [EXTRA]
    assert len(calls) == 2
