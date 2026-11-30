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


def _all_button(markup):
    if markup:
        return next((button for row in markup.inline_keyboard for button in row
                     if button.text == "Посмотреть все"), None)
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("band", ["b", "c"])
@pytest.mark.parametrize("size", [15, 16, 45])
async def test_rare_preview_limit_and_original_full_view(office, monkeypatch, mock_update, mock_context,
                                                        mock_callback_query, band, size):
    import learner_catalog
    import rare_c_catalog

    ctx = mock_context
    ctx.user_data.update(translation_mode="russian", last_translations_dir=str(bot.TRANSLATIONS_BASE),
                         preview_catalog_request={"subtitle_path": str(office),
                                                  "identity": {"media_type": "tv", "series_name": "The Office",
                                                               "season": 5, "episode": 5}})
    quote = ("A word in context. " * 9).strip()
    rows = [(f"word_{i:03d}", "перевод " * 18, quote) for i in range(1, size + 1)]
    judge = Mock(return_value=rows)
    monkeypatch.setattr(rare_c_catalog, f"get_rare_{band}_cards", judge)
    monkeypatch.setattr(learner_catalog, "prepare_word_catalog", lambda *_: pytest.fail("legacy tier gate"))
    mock_update.callback_query = mock_callback_query
    mock_callback_query.data = f"rare_{band}_series"
    await bot.button_callback(mock_update, ctx)
    judge.assert_called_once_with(office, bot.TRANSLATIONS_BASE / ".catalog" / f"rare_{band}",
                                  bot.BASE_DIR / "Frequency list" / "English" / "complete english vocabulary.xlsx",
                                  "russian")
    anchor = ctx.user_data["word_list_anchor"]
    assert anchor["view"]["rows"] == rows[:15]
    replies = mock_update.message.reply_text.call_args_list
    assert len(replies) > 1 and all(len(c.args[0].encode("utf-16-le")) // 2 <= 4096 for c in replies)
    assert all(c.kwargs["reply_markup"] is None for c in replies[:-1])
    button = _all_button(replies[-1].kwargs["reply_markup"])
    if size == 15:
        assert button is None
        return
    assert button.callback_data.startswith(f"rare_all_{band}:") and len(button.callback_data.encode()) <= 64
    assert f"15 из {size}" in replies[0].args[0]
    # Saving a word on a multi-message preview must preserve the full-list action.
    await bot._refresh_word_list_anchor(ctx, saved_keys={bot._dict_entry_key(*rows[14][:2])})
    edit = ctx.bot.edit_message_text.call_args
    assert "📚" in edit.kwargs["text"] and _all_button(edit.kwargs["reply_markup"]) == button

    # A restart, changed mode, and another opened title cannot redirect or retranslate this old button.
    ctx.user_data.clear()
    ctx.user_data.update(translation_mode="english_dictionary", last_series_name="Other")
    mock_callback_query.data = button.callback_data
    mock_update.message.reply_text.reset_mock()
    await bot.button_callback(mock_update, ctx)
    view = ctx.user_data["word_list_anchor"]["view"]
    assert view["series_name"] == "The Office" and view["band"] == band
    assert list(map(tuple, view["rows"])) == rows
    replies = mock_update.message.reply_text.call_args_list
    assert all(len(c.args[0].encode("utf-16-le")) // 2 <= 4096 for c in replies)
    assert not any(_all_button(c.kwargs["reply_markup"]) for c in replies)
    assert judge.call_count == 1
    index = json.loads(bot.WORD_LINK_INDEX_JSON.read_text())
    assert any(v["word"] == rows[-1][0] and v["example"] == quote.strip() for v in index.values())


@pytest.mark.asyncio
async def test_expired_or_wrong_band_button_does_not_open_current_context(office, mock_update, mock_context,
                                                                         mock_callback_query):
    view = {"band": "b", "kind": "rare_b", "rows": [["unpack", "распаковать", "I need to unpack."]]}
    callback = bot._store_rare_view(view)
    mock_update.callback_query = mock_callback_query
    for data in [callback.replace("rare_all_b", "rare_all_c"), "rare_all_b:" + "0" * 32, "rare_all_b:../../file"]:
        mock_callback_query.data = data
        await bot.button_callback(mock_update, mock_context)
        assert "больше недоступна" in mock_update.message.reply_text.call_args.args[0]
        assert "word_list_anchor" not in mock_context.user_data


@pytest.mark.asyncio
async def test_movie_rare_b_preview_uses_legacy_words(office, monkeypatch, mock_update, mock_context,
                                                    mock_callback_query):
    import rare_c_catalog
    directory = bot.TRANSLATIONS_BASE / "Movies" / "Example (2004)"
    directory.mkdir(parents=True)
    (directory / "translation_info.json").write_text(json.dumps({"series": "Example", "is_movie": True, "year": 2004}))
    words = [f"term{i}" for i in range(18)]
    (directory / bot.TIER_4_RARE_B_TRANSLATIONS_CSV).write_text(
        "word,translation_ru\n" + "".join(f"{w},значение\n" for w in words))
    mock_context.user_data["last_translations_dir"] = str(directory)
    monkeypatch.setattr(rare_c_catalog, "get_rare_b_cards", lambda *_: pytest.fail("movie entered the episode selector"))
    mock_update.callback_query = mock_callback_query
    mock_callback_query.data = "rare_b_series"
    await bot.button_callback(mock_update, mock_context)
    view = mock_context.user_data["word_list_anchor"]["view"]
    assert view["is_movie"] and [r[0] for r in view["rows"]] == words[:15]
    mock_callback_query.data = view["all_callback"]
    await bot.button_callback(mock_update, mock_context)
    assert [r[0] for r in mock_context.user_data["word_list_anchor"]["view"]["rows"]] == words
