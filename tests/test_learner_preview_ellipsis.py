import hashlib
import os
import json
from pathlib import Path

from openai import OpenAIError
import pytest

import learner_preview as preview


@pytest.fixture(autouse=True)
def no_extra_nominations(monkeypatch):
    monkeypatch.setattr(preview, "_request_additional", lambda *_: [])

_RAW = b"""1
00:00:00,000 --> 00:00:01,000
I could be wrong...

2
00:00:01,100 --> 00:00:02,100
but it's none of your business.

3
00:00:03,000 --> 00:00:04,000
Call me back.
"""
_CHANGED = {"cue": 2, "surface": "none of your business", "ru": "не твоё дело"}
_SAME = {"cue": 3, "surface": "Call me back", "ru": "перезвони мне"}


def prepare(tmp_path, approved):
    path = tmp_path / "episode.srt"
    path.write_bytes(_RAW)
    digest = hashlib.sha256(_RAW).hexdigest()
    files = {n: tmp_path / f"learner_preview_ru_v{n}_{digest}.json" for n in (3, 4, 5)}
    if approved:
        files[4].write_text(json.dumps({"stage": "reviewed", "cards": approved}))
    return path, files


def test_unchanged_v4_quotes_survive_ellipsis_elsewhere_without_network(tmp_path, monkeypatch):
    path, files = prepare(tmp_path, [_SAME])
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: pytest.fail("valid v4"))
    assert preview.get_learner_preview(path, tmp_path, is_tv_episode=True) == [
        ("Call me back", "перезвони мне", "Call me back.")
    ]
    assert not files[5].exists()


@pytest.mark.parametrize("failure", ["missing_key", "error", "rejected", "ungrounded"])
def test_unavailable_new_review_returns_entire_prior_screen(tmp_path, monkeypatch, failure):
    path, files = prepare(tmp_path, [_CHANGED, _SAME])
    monkeypatch.setattr(preview, "_request_additional", lambda *_: pytest.fail("v4 migration"))
    # A malformed v5 cannot displace the existing, reviewable v4 fallback.
    files[5].write_text('{"stage":"reviewed","cards":[{"cue":999}]}')
    saved = files[4].read_bytes()
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "" if failure == "missing_key" else "test")
    monkeypatch.setattr(preview, "_generate", lambda *_: pytest.fail("v4 has usable candidates"))
    def review(entries, key):
        assert entries[0]["display_quote"] == "I could be wrong... but it's none of your business."
        if failure == "error":
            raise OpenAIError("test")
        return [] if failure == "rejected" else [{**_CHANGED, "surface": "not in dialogue"}]
    monkeypatch.setattr(preview, "_review", review)
    assert preview.get_learner_preview(path, tmp_path, is_tv_episode=True) == [
        ("none of your business", "не твоё дело", "but it's none of your business."),
        ("Call me back", "перезвони мне", "Call me back."),
    ]
    assert files[4].read_bytes() == saved


@pytest.mark.parametrize("has_legacy", [False, True])
def test_reuses_v3_draft_and_only_serves_revised_quote_after_review(tmp_path, monkeypatch, has_legacy):
    path, files = prepare(tmp_path, [_CHANGED] if has_legacy else [])
    if has_legacy:
        monkeypatch.setattr(preview, "_request_additional", lambda *_: pytest.fail("v4 migration"))
    files[3].write_text(json.dumps([{**_CHANGED, "ru": "черновик"}]))
    saved = files[3].read_bytes()
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: "test")
    monkeypatch.setattr(preview, "_generate", lambda *_: pytest.fail("v3 draft exists"))
    reviews = []
    def review(entries, key):
        assert entries[0]["ru"] == "черновик"
        reviews.append(entries[0]["display_quote"])
        return [_CHANGED]
    monkeypatch.setattr(preview, "_review", review)
    result = preview.get_learner_preview(path, tmp_path, is_tv_episode=True)
    assert reviews == ["I could be wrong... but it's none of your business."]
    assert result == [("none of your business", "не твоё дело", reviews[0])]
    assert files[3].read_bytes() == saved and files[5].exists()
    monkeypatch.setattr(preview, "get_openai_api_key", lambda: pytest.fail("warm v5"))
    assert preview.get_learner_preview(path, tmp_path, is_tv_episode=True) == result


def test_no_join_from_unknown_voice_with_only_leading_ellipsis():
    raw = _RAW.replace(b"I could be wrong...", b"I could be wrong").replace(b"but it's", b"...but it's")
    assert preview._parse_dialogue(raw)[2] == set()


# Source hashes and exact extra cue IDs from the frozen prototype on the eleven release tracks.
# The downloadable local subtitle corpus can be mounted without copying it into the repo.
_TRIAL_LINKS = {
    'friends_s1_e1.srt': ('349befb4738c09cb1d91e7eb713ca2ee1e1d79e16d224b0c93de8f0f715f7baf', [15, 59, 68, 143, 147, 151, 165, 167, 250, 263, 276, 314]),
    'friends_s1_e2.srt': ('fd7118a3ec0a85bd1141cf6939ae8d8b264e5578a85499efbf441e05698518bd', [11, 15, 58, 74, 105, 107, 127, 132, 138, 145, 149, 155, 178, 198, 277, 296, 308]),
    'friends_s1_e3.srt': ('964255590c8064fbc08bf3e6bf67fae3fd71de04b31d428c7ed01918ea310ce4', [12, 18, 60, 63, 169, 213, 291]),
    'fargo_s1_e1.srt': ('f2c83b11a16262d46a9832762db14ac87b7ee16f54db9400c0855fb9436a91ab', [33, 55, 205, 231, 264, 407, 450, 459, 504, 862, 904, 955, 958, 995, 1003, 1005, 1008, 1077, 1119]),
    'sherlock_s1_e1.srt': ('7671a86080f3e7a4377633e69cf21cd53c0e4e0d2d2a33f0132e9ab8077ff6e9', [507, 654, 666, 924, 949, 1010, 1031, 1116, 1188, 1283]),
    'succession_s1_e2.srt': ('5be69dd304c8d51fdab2b7be418bb3720a0f45668d5b531bb2540d3610a1c3d2', [220, 226, 316, 492, 555, 855]),
    'the_last_of_us_s1_e1.srt': ('7f8014500c25b7b08bdc5c112abe17e4cda5b021e4eac535092aef0e25f2fc40', [36, 161, 576, 637, 641, 644, 721, 1017, 1156]),
    'forrest_gump_1994.srt': ('5643f39be7c0aeede4dd9940f4e7189b1012b54f3e8d9ae4b60273697e04c75f', [442]),
    'good_will_hunting_1997.srt': ('be69cbb5926cb859bb485ca8ea27db2ca887151cecf5358a1715f0493c9acbf6', [10, 12, 112, 116, 177, 186, 193, 225, 301, 335, 390, 406, 617, 628, 634, 708, 766, 842, 883, 969, 1012, 1066, 1087, 1181, 1202, 1231, 1273, 1328, 1335, 1370, 1382, 1389, 1432, 1516, 1615]),
    'back_to_the_future_1985.srt': ('eb3c0e77524e7cbb28440e3fc432a5b98b92c4f7a3930d636f609c075ffa45ab', [4, 6, 116, 125, 147, 167, 173, 177, 181, 221, 229, 235, 247, 283, 377, 395, 564, 630, 699, 720, 731, 733, 804, 885, 906, 908, 940, 1029, 1036, 1038, 1060, 1089, 1122, 1135, 1160, 1180, 1204, 1243]),
    'inception_2010.srt': ('a459f7355bf8655f6e26ccfc15915911ded66dee7445d800c74298f903e26818', [22, 25, 30, 33, 63, 113, 195, 210, 254, 258, 263, 284, 343, 351, 369, 420, 422, 454, 458, 506, 514, 624, 644, 666, 686, 694, 732, 820, 823, 836, 909, 920, 933, 946, 984, 1038, 1080, 1129, 1194, 1228, 1236, 1245, 1253, 1268, 1289, 1339, 1389, 1493, 1629]),
}


@pytest.mark.parametrize("filename", sorted(_TRIAL_LINKS))
def test_actual_corpus_matches_validated_links(filename):
    folder = Path(os.getenv("LEARNER_PREVIEW_TEST_SUBTITLES", Path(__file__).resolve().parents[1] / "Subtitle"))
    digest, expected_links = _TRIAL_LINKS[filename]
    for path in folder.rglob(filename):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() == digest:
            assert sorted(preview._parse_dialogue(raw)[2]) == expected_links
            return
    pytest.skip(f"Reference subtitle not present: {filename}")
