import csv
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

import learner_catalog as catalog
import telegram_bot as bot


@pytest.fixture
def preview_request(tmp_path):
    source = tmp_path / "show.srt"
    source.write_text("1\n00:00:01,000 --> 00:00:02,000\nThe kettle is boiling.\n")
    return {
        "identity": {"media_type": "tv", "series_name": "Example", "season": 2, "episode": 3},
        "subtitle_path": str(source),
    }


def test_catalog_location_separates_source_language_and_movie(tmp_path, preview_request):
    base, path, title = catalog.catalog_location(preview_request, "russian", tmp_path)
    assert title == "Example"
    assert path.relative_to(base).as_posix() == "Example/Season 2/3"
    assert catalog.catalog_location(preview_request, "english_dictionary", tmp_path)[1] != path
    Path(preview_request["subtitle_path"]).write_text("Another cut")
    assert catalog.catalog_location(preview_request, "russian", tmp_path)[1] != path
    preview_request["identity"] = {"media_type": "movie", "movie_name": "Example", "year": 2000}
    base, path, _ = catalog.catalog_location(preview_request, "russian", tmp_path)
    assert path.relative_to(base).as_posix() == "Movies/Example/example_2000"


@pytest.mark.asyncio
async def test_callback_serves_only_requested_tier_and_reuses_matching_cache(
    tmp_path, preview_request, monkeypatch, mock_update, mock_context, mock_callback_query
):
    monkeypatch.setattr(bot, "BASE_DIR", tmp_path)
    monkeypatch.setattr(bot, "TIERLIST_BASE", tmp_path / "tiers")
    monkeypatch.setattr(bot, "TRANSLATIONS_BASE", tmp_path / "translations")
    monkeypatch.setattr(bot, "SUBTITLE_BASE", tmp_path)
    monkeypatch.setattr(bot, "WORD_LINK_INDEX_JSON", tmp_path / "links.json")
    monkeypatch.setattr(bot, "MONITORING_ACTIVITY_JSON", tmp_path / "activity.json")
    monkeypatch.setattr(bot, "USER_DICTIONARY_JSON", tmp_path / "words.json")
    tier = tmp_path / "tiers" / "Example" / "Season 2" / "3"
    tier.mkdir(parents=True)
    (tier / catalog.TIER_1_CSV).write_text("word\nkettle\n")
    (tier / "episode_info.json").write_text(json.dumps({"series": "Example", "season_number": 2,
                                                       "episode_number": 3, "subtitle_file": "show.srt"}))
    monkeypatch.setattr(catalog, "run_pipeline", Mock(return_value=tier))
    calls = []

    def translate(**kwargs):
        mode = kwargs["translation_mode"]
        calls.append((mode, kwargs["tier_ids"]))
        base, out, _ = catalog.catalog_location(preview_request, mode, bot.TRANSLATIONS_BASE)
        assert base == kwargs["translations_base"]
        out.mkdir(parents=True)
        with (out / "tier_1_translations.csv").open("w") as f:
            csv.writer(f).writerows([("word", "translation_ru", "example_en"), (
                "kettle", "чайник" if mode == "russian" else "a vessel for boiling water",
                "The kettle is boiling.")])
        (out / "translation_info.json").write_text((tier / "episode_info.json").read_text())
        return True, None

    monkeypatch.setattr(catalog, "translate_tiers", translate)
    mock_context.user_data.update(preview_catalog_request=preview_request, translation_mode="russian")
    mock_context.bot.username = "example_bot"
    mock_callback_query.data = "frequent_c_words"
    mock_update.callback_query = mock_callback_query
    mock_update.message.reply_text.return_value = mock_update.message
    for mode in ("russian", "russian", "english_dictionary"):
        mock_context.user_data["translation_mode"] = mode
        await bot.button_callback(mock_update, mock_context)
        sent = mock_update.message.reply_text.call_args.args[0]
        assert "Frequent C" in sent and "Example" in sent and "S2E3" in sent
        assert ("чайник" if mode == "russian" else "a vessel") in sent
        assert "Перед просмотром" not in sent
    assert calls == [("russian", {"tier_1"}), ("english_dictionary", {"tier_1"})]

    mock_callback_query.data = "b_level_words"
    await bot.button_callback(mock_update, mock_context)
    assert "нет слов" in mock_update.message.reply_text.call_args.args[0]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_catalog_failure_can_be_retried(tmp_path, preview_request, monkeypatch, mock_update, mock_context):
    mock_context.user_data.update(preview_catalog_request=preview_request, translation_mode="russian")
    attempt = Mock(side_effect=[OSError(), (tmp_path / "tier", tmp_path / "out", True)])
    monkeypatch.setattr(catalog, "prepare_word_catalog", attempt)
    assert not await bot._prepare_preview_word_list(mock_update, mock_context, "frequent_c_words")
    assert "ещё раз" in mock_update.message.reply_text.call_args.args[0]
    assert await bot._prepare_preview_word_list(mock_update, mock_context, "frequent_c_words")
    assert mock_context.user_data["last_translations_dir"] == str(tmp_path / "out")




def test_all_skipped_is_cached_but_provider_failure_retries(tmp_path, preview_request, monkeypatch):
    tier = tmp_path / "tier"
    tier.mkdir()
    (tier / catalog.TIER_1_CSV).write_text("word\nkettle\n")
    monkeypatch.setattr(catalog, "run_pipeline", Mock(return_value=tier))
    statuses = iter(["error", "skipped"])
    base, out, _ = catalog.catalog_location(preview_request, "russian", tmp_path)

    def translate(**kwargs):
        assert kwargs["translations_base"] == base
        out.mkdir(parents=True, exist_ok=True)
        (out / "tier_1_translations.csv").write_text(
            f"word,translation_ru,status\nkettle,,{next(statuses)}\n"
        )
        return True, None

    run = Mock(side_effect=translate)
    monkeypatch.setattr(catalog, "translate_tiers", run)
    args = (preview_request, "frequent_c_words", "russian", tmp_path, tmp_path, tmp_path)
    with pytest.raises(RuntimeError):
        catalog.prepare_word_catalog(*args)
    assert catalog.prepare_word_catalog(*args) == (tier, out, False)
    assert catalog.prepare_word_catalog(*args) == (tier, out, False)
    assert run.call_count == 2
