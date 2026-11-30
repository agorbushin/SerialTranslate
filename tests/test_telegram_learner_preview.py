from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import learner_preview
import telegram_bot as bot


def test_language_uses_russian_client_and_respects_explicit_english():
    ctx = SimpleNamespace(user_data={})
    update = SimpleNamespace(effective_user=SimpleNamespace(language_code="ru-RU"))
    bot._use_telegram_language(update, ctx)
    assert bot._get_user_translation_mode(ctx) == "russian"
    bot._set_user_translation_mode(ctx, "english_dictionary")
    bot._use_telegram_language(update, ctx)
    assert bot._get_user_translation_mode(ctx) == "english_dictionary"
    ctx.user_data.clear()
    update.effective_user.language_code = "en"
    bot._use_telegram_language(update, ctx)
    assert bot._get_user_translation_mode(ctx) == "english_dictionary"


@pytest.fixture
def first_screen(tmp_path, monkeypatch):
    for key, filename in [
        ("TRANSLATIONS_BASE", "translations"), ("WORD_LINK_INDEX_JSON", "links.json"),
        ("USER_DICTIONARY_JSON", "dictionary.json"),
    ]:
        monkeypatch.setattr(bot, key, tmp_path / filename)
    monkeypatch.setattr(bot, "_update_pipeline_status", AsyncMock())
    subtitle = tmp_path / "source.srt"
    subtitle.write_text("1\n00:00:01,000 --> 00:00:02,000\nPlease call it off.\n")
    update = SimpleNamespace(effective_user=SimpleNamespace(id=8), message=SimpleNamespace(
        reply_text=AsyncMock(return_value=SimpleNamespace(chat_id=8, message_id=4))))
    ctx = SimpleNamespace(user_data={"last_episode_dir": "/some/other/title"}, bot=SimpleNamespace(username="example"))
    return subtitle, update, ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("media_type", ["tv", "movie"])
async def test_deliver_preview_and_save_actual_source(first_screen, monkeypatch, media_type):
    subtitle, update, ctx = first_screen
    rows = [("call it off", "отменить это", "Please call it off.")]
    preview = Mock(return_value=rows)
    monkeypatch.setattr(learner_preview, "get_learner_preview", preview)
    identity = dict(media_type=media_type, canonical_title="Example", season=2, episode=3, year=2004)
    metrics = bot._new_latency("example", media_type)
    await bot._send_episode_preview(update, ctx, identity, subtitle, None, metrics)
    assert preview.call_args.kwargs == {"is_tv_episode": media_type == "tv"}
    assert metrics["status"] == "success" and metrics["shown_count"] == 1
    assert "last_episode_dir" not in ctx.user_data
    assert ctx.user_data["preview_catalog_request"]["subtitle_path"] == str(subtitle)
    title = "Example* S2E3" if media_type == "tv" else "Example* (2004)"
    assert title in update.message.reply_text.call_args.args[0]
    view = ctx.user_data["word_list_anchor"]["view"]
    assert view["rows"] == rows
    assert view["kind"] == "learner_preview"

    word, translation, line = rows[0]
    entry_key = bot._dict_entry_key(word, translation)
    token = bot._register_word_link_tokens(rows, include_quote=True)[entry_key]
    another_quote = [(word, translation, "Can we call it off?")]
    assert bot._register_word_link_tokens(another_quote, include_quote=True)[entry_key] != token
    assert bot._toggle_dictionary_word_by_token(8, token)
    assert bot._get_user_dictionary(8)[entry_key]["example"] == line
    assert "📚" in bot._render_word_view_text(view, {entry_key}, bot_username="example")


@pytest.mark.asyncio
async def test_failed_generation_can_use_russian_catalog_only(first_screen, tmp_path, monkeypatch):
    subtitle, update, ctx = first_screen
    monkeypatch.setattr(learner_preview, "get_learner_preview", Mock(return_value=[]))
    catalog = tmp_path / "legacy"
    catalog.mkdir()
    (catalog / "tier_1_translations.csv").write_text(
        "word,translation_ru,example_en\ncall,to phone,Please call it off.\n"
    )
    identity = dict(media_type="tv", series_name="Example")
    metrics = bot._new_latency("example", "series")
    await bot._send_episode_preview(update, ctx, identity, subtitle, catalog, metrics)
    assert metrics["status"] == "failed" and metrics["shown_count"] == 0
    assert "выбери" in update.message.reply_text.call_args.args[0].lower()
    (catalog / "tier_b2_translations.csv").write_text(
        "word,translation_ru,example_en\ncall it off,отменить,Please call it off.\n"
    )
    await bot._send_episode_preview(update, ctx, identity, subtitle, catalog, metrics)
    assert metrics["branch"] == "learner_preview_cached_words" and metrics["shown_count"] == 1
    message = update.message.reply_text.call_args.args[0]
    assert "частотного списка" in message and "to phone" not in message


@pytest.mark.asyncio
@pytest.mark.parametrize('is_movie', [False, True])
@pytest.mark.parametrize('explicit_english', [False, True])
async def test_pipeline_routes_displayed_episode_by_language(first_screen, tmp_path, monkeypatch, is_movie, explicit_english):
    import hashlib
    import json
    import time
    from download_subtitles import get_translations_episode_dir, get_translations_movie_dir

    subtitle, update, ctx = first_screen
    monkeypatch.setattr(bot, 'BASE_DIR', tmp_path)
    update.effective_user.language_code = 'ru'
    if explicit_english:
        bot._set_user_translation_mode(ctx, 'english_dictionary')
    lookup = '_find_existing_movie' if is_movie else '_find_existing'
    folder = (get_translations_movie_dir(bot.TRANSLATIONS_BASE, 'Example', 2004) if is_movie else
              get_translations_episode_dir(bot.TRANSLATIONS_BASE, 'Example', 2, 3))
    folder.mkdir(parents=True)
    digest = hashlib.sha256(subtitle.read_bytes()).hexdigest()
    (folder / f'learner_preview_ru_v4_{digest}.json').write_text(json.dumps({
        'stage': 'reviewed', 'cards': [{'cue': 1, 'surface': 'call it off', 'ru': 'отменить это'}],
    }))
    monkeypatch.setattr(bot, lookup, lambda *_: (None, folder, subtitle))
    monkeypatch.setattr(learner_preview, 'get_openai_api_key', lambda: pytest.fail('valid v4 cache'))
    monkeypatch.setattr(bot, '_write_latency_async', AsyncMock())
    monkeypatch.setattr(bot, '_monitoring_record_pipeline_finish', lambda *_: None)
    legacy_send = AsyncMock()
    monkeypatch.setattr(bot, '_send_translations_list', legacy_send)
    mode = 'movie' if is_movie else 'tv'
    identity = {'canonical_title': 'Example', 'media_type': mode, 'season': 2, 'episode': 3, 'year': 2004}
    metrics = bot._new_latency('Example', mode)
    pipeline = bot._run_movie_pipeline if is_movie else bot._run_series_pipeline
    await pipeline(update, ctx, identity, metrics, time.perf_counter())
    assert metrics['status'] == 'success'
    if explicit_english:
        assert metrics['branch'] == 'cache_hit_translations'
        legacy_send.assert_awaited_once()
        assert 'preview_catalog_request' not in ctx.user_data
    else:
        assert metrics['branch'] == 'learner_preview'
        assert 'отменить это' in update.message.reply_text.call_args.args[0]
        assert bot._resolve_subtitle_for_word_catalog(folder, ctx) == subtitle
        legacy_send.assert_not_awaited()
