import json
from unittest.mock import Mock

import pytest

import telegram_bot as bot


@pytest.fixture
def office(tmp_path, monkeypatch, mock_update, mock_context):
    monkeypatch.setattr(bot, "BASE_DIR", tmp_path)
    for setting in ("SUBTITLE_BASE", "TRANSLATIONS_BASE", "TIERLIST_BASE", "USER_DICTIONARY_JSON",
                    "WORD_LINK_INDEX_JSON", "MONITORING_ACTIVITY_JSON"):
        monkeypatch.setattr(bot, setting, tmp_path / getattr(bot, setting).name)
    source = bot.SUBTITLE_BASE / "The Office" / "Season 5" / "the_office_s5_e5.srt"
    source.parent.mkdir(parents=True)
    source.write_text("1\n00:16:00,000 --> 00:16:05,000\nThat is an arbitrary review process.\n")
    mock_update.message.reply_text.return_value = mock_update.message
    mock_context.bot.username = "test_bot"
    return source


@pytest.mark.asyncio
@pytest.mark.parametrize(("preview", "mode"), [(True, "russian"), (False, "english_dictionary")])
async def test_full_and_button_use_actual_subtitle_and_sense(office, monkeypatch, mock_update, mock_context,
                                                            mock_callback_query, preview, mode):
    import learner_catalog
    import rare_c_catalog

    source = office
    legacy = bot.TRANSLATIONS_BASE / "The Office S5 E5" / "Season 1" / "1"
    legacy.mkdir(parents=True)
    (legacy / "translation_info.json").write_text(json.dumps({
        "series": "The Office S5 E5", "season_number": 1, "episode_number": 1, "source_subtitle": source.name,
    }))
    (legacy / bot.TIER_4_RARE_C_TRANSLATIONS_CSV).write_text("word,translation_ru\nobsolete,obsolete canned card\n")
    mock_context.user_data.update(last_translations_dir=str(legacy), translation_mode=mode)
    if preview:
        mock_context.user_data["preview_catalog_request"] = {
            "subtitle_path": str(source), "identity": {"media_type": "tv", "series_name": "The Office", "season": 5,
                                                      "episode": 5},
        }
    row = ("arbitrary", "произвольный" if preview else "based on personal whim", "That is an arbitrary review process.")
    judge = Mock(return_value=[row])
    monkeypatch.setattr(rare_c_catalog, "get_rare_c_cards", judge)
    monkeypatch.setattr(learner_catalog, "prepare_word_catalog", lambda *_: pytest.fail("old tier gate"))
    mock_update.callback_query = mock_callback_query
    await bot.button_callback(mock_update, mock_context)
    await bot.send_full_list(mock_update, mock_context)
    args = (source, bot.TRANSLATIONS_BASE / ".catalog" / "rare_c",
            bot.BASE_DIR / "Frequency list" / "English" / "complete english vocabulary.xlsx", mode)
    assert [c.args for c in judge.call_args_list] == [args, args]
    sent = mock_update.message.reply_text.call_args.args[0]
    assert "The Office" in sent and "S5E5" in sent and row[1] in sent and row[2] in sent
    assert "obsolete" not in sent and "S1E1" not in sent
    assert mock_context.user_data["word_list_anchor"]["view"]["rows"] == [row]
    index = json.loads(bot.WORD_LINK_INDEX_JSON.read_text())
    assert any(value["example"] == row[2] for value in index.values())


@pytest.mark.asyncio
async def test_empty_and_provider_failure_have_distinct_messages(office, monkeypatch, mock_update, mock_context):
    import rare_c_catalog

    mock_context.user_data.update(
        translation_mode="russian", last_translations_dir=str(bot.TRANSLATIONS_BASE),
        preview_catalog_request={"subtitle_path": str(office),
                                 "identity": {"media_type": "tv", "series_name": "The Office", "season": 5,
                                              "episode": 5}},
    )
    judge = Mock(side_effect=[RuntimeError("temporary provider error"), []])
    monkeypatch.setattr(rare_c_catalog, "get_rare_c_cards", judge)
    await bot.send_full_list(mock_update, mock_context)
    assert "ещё раз" in mock_update.message.reply_text.call_args.args[0]
    await bot.send_full_list(mock_update, mock_context)
    assert "не нашлось значений" in mock_update.message.reply_text.call_args.args[0]
    assert judge.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("preview", [False, True])
async def test_movie_full_and_button_keep_the_existing_tier(office, monkeypatch, mock_update, mock_context,
                                                            mock_callback_query, preview):
    import learner_catalog
    import rare_c_catalog

    directory = bot.TRANSLATIONS_BASE / "Movies" / "Example (2004)"
    directory.mkdir(parents=True)
    (directory / "translation_info.json").write_text(json.dumps({"series": "Example", "is_movie": True, "year": 2004}))
    (directory / bot.TIER_4_RARE_C_TRANSLATIONS_CSV).write_text("word,translation_ru\nkeepsake,сувенир\n")
    mock_context.user_data["last_translations_dir"] = str(directory)
    if preview:
        mock_context.user_data["preview_catalog_request"] = {
            "identity": {"media_type": "movie", "movie_name": "Example", "year": 2004}, "subtitle_path": str(office)}
    prepare = Mock(return_value=(directory, directory, True))
    monkeypatch.setattr(learner_catalog, "prepare_word_catalog", prepare)
    monkeypatch.setattr(rare_c_catalog, "get_rare_c_cards", lambda *_: pytest.fail("movie entered the episode selector"))
    mock_update.callback_query = mock_callback_query
    await bot.button_callback(mock_update, mock_context)
    await bot.send_full_list(mock_update, mock_context)
    assert prepare.call_count == (2 if preview else 0)
    assert "сувенир" in mock_update.message.reply_text.call_args.args[0]
    assert mock_context.user_data["word_list_anchor"]["view"]["is_movie"] is True
