import hashlib
import json

import pytest
from openai import OpenAIError

import learner_preview as preview


_SUBTITLE = """1
00:00:01,000 --> 00:00:02,400
SAM: The estimate was low,

2
00:00:02,500 --> 00:00:04,000
so we went over budget.

3
00:01:10,000 --> 00:01:12,000
We saw Madison leave.

4
00:01:12,500 --> 00:01:14,100
She's banking on it.
"""


def test_grounding_uses_actual_surface_and_only_the_adjacent_continuation():
    cues, continuations = preview._dialogue_cues(_SUBTITLE.encode())
    rows = [
        {"cue": 4, "surface": "go over budget", "ru": "выйти за рамки бюджета"},
        {"cue": 4, "surface": "bank", "ru": "банк"},
        {"cue": True, "surface": "estimate", "ru": "смета"},
        {"cue": 3, "surface": "madison", "ru": "Мэдисон"},
        {"cue": 4, "surface": "banking on", "ru": "relying on"},
        {"cue": 2, "surface": "went over budget", "ru": "вышли за рамки бюджета"},
        {"cue": 2, "surface": "over budget", "ru": "сверх бюджета"},
        {"cue": 4, "surface": "Banking on", "ru": "рассчитывает на"},
    ]
    assert preview._ground_cards(rows, cues, continuations) == [
        ("went over budget", "вышли за рамки бюджета", "The estimate was low, so we went over budget."),
        ("banking on", "рассчитывает на", "She's banking on it."),
    ]


def test_long_input_is_bounded_and_covers_opening_and_ending():
    cues = {i: f"Dialogue from scene {i}." for i in range(1, 601)}
    assert preview._select_cues(cues, budget=100_000) == cues
    picked = preview._select_cues(cues, budget=1_000)
    assert 1 in picked and 600 in picked and any(250 <= i <= 350 for i in picked)
    assert sum(len(str(i)) + len(line) + 2 for i, line in picked.items()) <= 1_000
    assert list(picked) == sorted(picked)


def test_sentence_punctuation_does_not_hide_an_exact_expression():
    cues = {1: "Can we call it a day?", 2: "Don't jump the gun!", 3: "You're on your own."}
    rows = [
        {"cue": 1, "surface": "“call it a day?”", "ru": "на сегодня закончим"},
        {"cue": 2, "surface": "Don't jump the gun!", "ru": "не торопись с выводами"},
        {"cue": 3, "surface": "You... on your own.", "ru": "сам по себе"},
        {"cue": 3, "surface": "You.", "ru": "ты"},
    ]
    assert [w for w, _, _ in preview._ground_cards(rows, cues, set())] == [
        "call it a day", "Don't jump the gun",
    ]


def test_successful_cache_is_keyed_by_subtitle_content(tmp_path, monkeypatch):
    subtitle = tmp_path / "episode.srt"
    dest = tmp_path / "translations"
    subtitle.write_text(_SUBTITLE)
    calls = []
    def generate(cues, key):
        calls.append(len(cues))
        return [{"cue": 2, "surface": "went over budget", "ru": "превысили бюджет"}]
    monkeypatch.setattr(preview, "_generate", generate)
    reviews = []
    def review(entries, key):
        reviews.append(len(entries))
        return [{"id": 1, "cue": 2, "surface": "went over budget", "ru": "потратили больше сметы"}]
    monkeypatch.setattr(preview, "_review", review)
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "test")
    result = preview.get_learner_preview(subtitle, dest)
    assert len(result) == 1 and result[0][1] == "потратили больше сметы"
    assert preview.get_learner_preview(subtitle, dest) == result
    assert calls == [4]
    subtitle.write_text(_SUBTITLE.replace("went over budget", "changed the budget"))
    assert not preview.get_learner_preview(subtitle, dest)
    assert calls == [4, 4]
    assert reviews == [1, 1]
    assert len(list(dest.glob("*.json"))) == 3


@pytest.mark.parametrize("response", ["error", [], [{"cue": 5, "surface": "swim", "ru": "плыть"}]])
def test_failed_or_ungrounded_generations_are_retriable(tmp_path, monkeypatch, response):
    subtitle = tmp_path / "episode.srt"
    dest = tmp_path / "translations"
    subtitle.write_text(_SUBTITLE)
    calls = []
    def generate(cues, key):
        calls.append(key)
        if response == "error":
            raise OpenAIError("test")
        return response
    monkeypatch.setattr(preview, "_generate", generate)
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "test")
    assert preview.get_learner_preview(subtitle, dest) == []
    assert preview.get_learner_preview(subtitle, dest) == []
    assert len(calls) == 2 and not dest.exists()


@pytest.mark.parametrize("outcome", ["error", "empty"])
def test_old_draft_survives_failed_review_without_being_shown(tmp_path, monkeypatch, outcome):
    subtitle = tmp_path / "episode.srt"
    subtitle.write_text(_SUBTITLE)
    digest = hashlib.sha256(subtitle.read_bytes()).hexdigest()
    draft = [{"cue": 4, "surface": "banking on", "ru": "черновик"}]
    (tmp_path / f"learner_preview_ru_v3_{digest}.json").write_text(json.dumps(draft))
    final = tmp_path / f"learner_preview_ru_v4_{digest}.json"
    monkeypatch.setattr(preview, "_generate", lambda *_: pytest.fail("already has draft"))
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "test")
    reviews = []
    def review(entries, key):
        reviews.append(entries)
        if len(reviews) == 1:
            if outcome == "error":
                raise OpenAIError("test")
            return []
        return [{"id": 1, "cue": 4, "surface": "banking on", "ru": "рассчитывает на"}]
    monkeypatch.setattr(preview, "_review", review)
    assert preview.get_learner_preview(subtitle, tmp_path) == []
    assert not final.exists()
    assert preview.get_learner_preview(subtitle, tmp_path)[0][1] == "рассчитывает на"
    assert json.loads(final.read_text())["stage"] == "reviewed"
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "")
    assert preview.get_learner_preview(subtitle, tmp_path)[0][1] == "рассчитывает на"
    assert len(reviews) == 2


def test_review_binds_id_to_its_own_cue_and_uses_displayed_context():
    cues, continuations = preview._dialogue_cues(_SUBTITLE.encode())
    draft = [{"cue": 2, "surface": "went over budget", "ru": "черновик"},
             {"cue": 4, "surface": "banking on", "ru": "черновик"}]
    entries = preview.make_review_input(draft, cues, continuations)
    assert entries[0]["display_quote"] == preview._ground_cards(draft, cues, continuations)[0][2]
    assert set(entries[0]["context"]) == {1, 2, 3, 4}
    matched = {"id": 2, "cue": 4, "surface": "banking on", "ru": "рассчитывает на"}
    decisions = [
        {"id": True, "cue": 2}, {"id": 1, "cue": 4}, {"id": 3, "cue": 2}, matched, matched,
    ]
    assert preview.approved_candidates(entries, decisions) == [matched]


def test_editor_can_repair_unprinted_draft_but_cannot_publish_unprinted_word(tmp_path, monkeypatch):
    subtitle = tmp_path / "episode.srt"
    subtitle.write_text(_SUBTITLE)
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "test")
    monkeypatch.setattr(preview, "_generate", lambda *_: [
        {"cue": 2, "surface": "to go over budget", "ru": "превысить смету"},
    ])
    repairs = iter(["to go over budget", "went over budget"])
    monkeypatch.setattr(preview, "_review", lambda *_: [
        {"id": 1, "cue": 2, "surface": next(repairs), "ru": "вышли за рамки бюджета"},
    ])
    assert preview.get_learner_preview(subtitle, tmp_path) == []
    assert preview.get_learner_preview(subtitle, tmp_path)[0][0] == "went over budget"
