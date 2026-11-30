#!/usr/bin/env python3
"""
Telegram bot: request by series name → (use cache if present) → analyze subtitle → translate hard words → save to translations folder.
Uses existing tier lists and translations when found; shows step-by-step status like the archive.
"""

import asyncio
import csv
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Collection, Dict, List, Literal, Optional, Tuple

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest
from telegram.helpers import escape_markdown
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

from env_config import (
    get_openai_api_key,
    get_opensubtitles_api_key,
    get_opensubtitles_api_keys,
    resolve_openai_api_key,
)
from title_resolution import (
    ResolvedTitle,
    detect_media_intent,
    new_pending_token,
    pending_to_dict,
    resolve_input_async,
)
from translation_modes import DEFAULT_TRANSLATION_MODE, TranslationMode, normalize_translation_mode

TELEGRAM_BOT_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
OPENAI_API_KEY = get_openai_api_key()
OPENSUBTITLES_API_KEY = get_opensubtitles_api_key()

# Build/start time set when main() runs (see main())
BOT_BUILD_DATETIME = ""
# Shown in /start (tests assert this appears in the welcome text)
BOT_VERSION = "0.1"
BASE_DIR = Path(__file__).resolve().parent
SUBTITLE_BASE = BASE_DIR / "Subtitle"
TIERLIST_BASE = BASE_DIR / "Tier_lists"
TRANSLATIONS_BASE = BASE_DIR / "translations"
USER_DICTIONARY_JSON = BASE_DIR / "user_dictionary.json"
WORD_LINK_INDEX_JSON = BASE_DIR / "word_link_index.json"
MONITORING_ACTIVITY_JSON = BASE_DIR / "monitoring_activity.json"
MONITORING_RECENT_EVENTS_LIMIT = 120
MONITORING_RECENT_EVENTS_PER_USER = 30
# Legacy tier CSVs are still used by movies and the mobile API.
RARE_WORD_PREVIEW_LIMIT = 15
TIER_4_RARE_C_TRANSLATIONS_CSV = "tier_4_rare_c_translations.csv"
TIER_4_RARE_B_TRANSLATIONS_CSV = "tier_4_rare_b_translations.csv"
PHRASAL_VERBS_CSV = "phrasal_verbs.csv"
PHRASAL_VERBS_PREVIEW_LIMIT = 15
IDIOMATIC_EXPRESSIONS_CSV = "idiomatic_expressions.csv"
IDIOMS_PREVIEW_LIMIT = 15
# When False, /idioms and the Idioms button show a placeholder instead of extraction / CSV.
IDIOMS_FEATURE_ENABLED = False

_IDIOMS_WIP_MESSAGE = (
    "🚧 *Idioms — work in progress*\n\n"
    "We're polishing this feature so lists are clearer and more reliable.\n\n"
    "✨ *Still available:* word tiers, rare lists, and phrasal verbs — same as before.\n\n"
    "_Thanks for your patience._"
)
LATENCY_METRICS_BASE = BASE_DIR / "latency_metrics"
OPENAI_HTTP_TIMEOUT_SEC = 45.0
USER_TRANSLATION_MODE_KEY = "translation_mode"
CALLBACK_SET_TRANSLATION_MODE_PREFIX = "set_translation_mode:"


def _md1(text: str) -> str:
    """Escape for Telegram legacy Markdown when embedding user/model-derived titles."""
    return escape_markdown((text or "").strip(), version=1)


def _wrap_callback_update(query: Any) -> Any:
    """Minimal Update-like object for callback handlers (message + user from the button tap)."""
    msg = query.message
    user = getattr(query, "from_user", None) or getattr(msg, "from_user", None)

    class CallbackWrappedUpdate:
        __slots__ = ("message", "effective_user")

        def __init__(self, message, effective_user):
            self.message = message
            self.effective_user = effective_user

    return CallbackWrappedUpdate(msg, user)


def _safe_user_id(update: Update, *, query=None) -> Optional[int]:
    user = query.from_user if query else getattr(update, "effective_user", None)
    if user is None:
        msg = getattr(update, "message", None)
        if msg is not None:
            user = getattr(msg, "from_user", None)
    if not user:
        return None
    try:
        return int(user.id)
    except (TypeError, ValueError):
        return None


def _load_user_dictionary_map() -> Dict[str, Dict[str, Dict[str, str]]]:
    if not USER_DICTIONARY_JSON.exists():
        return {}
    try:
        data = json.loads(USER_DICTIONARY_JSON.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        out: Dict[str, Dict[str, Dict[str, str]]] = {}
        for uid, words in data.items():
            if isinstance(words, dict):
                out[str(uid)] = words
        return out
    except Exception:
        return {}


def _save_user_dictionary_map(data: Dict[str, Dict[str, Dict[str, str]]]) -> None:
    USER_DICTIONARY_JSON.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _dict_entry_key(word: str, translation: str) -> str:
    return f"{word.strip().lower()}::{translation.strip().lower()}"


def _load_word_link_index() -> Dict[str, Dict[str, str]]:
    if not WORD_LINK_INDEX_JSON.exists():
        return {}
    try:
        raw = json.loads(WORD_LINK_INDEX_JSON.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception:
        return {}


def _save_word_link_index(data: Dict[str, Dict[str, str]]) -> None:
    WORD_LINK_INDEX_JSON.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _register_word_link_tokens(rows: List[Tuple[str, str, str]], *, include_quote: bool = False) -> Dict[str, str]:
    """Map dict entry key → short token for t.me deep links."""
    index = _load_word_link_index()
    mapping: Dict[str, str] = {}
    for word, translation, example in rows:
        key = _dict_entry_key(word, translation)
        payload = json.dumps([key, example or ""], ensure_ascii=False) if include_quote else key
        token = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
        mapping[key] = token
        index[token] = {
            "word": word,
            "translation": translation,
            "example": example or "",
        }
    _save_word_link_index(index)
    return mapping


def _deep_link_for_word_token(bot_username: str, token: Optional[str]) -> Optional[str]:
    if not bot_username or not token:
        return None
    return f"https://t.me/{bot_username}?start=dw_{token}"


def _toggle_dictionary_word_by_token(user_id: int, token: str) -> bool:
    payload = _load_word_link_index().get(token)
    if not payload:
        return False
    word = (payload.get("word") or "").strip()
    translation = (payload.get("translation") or "").strip()
    if not word or not translation:
        return False
    words_map = _get_user_dictionary(user_id)
    key = _dict_entry_key(word, translation)
    if key in words_map:
        words_map.pop(key, None)
    else:
        words_map[key] = {
            "word": word,
            "translation": translation,
            "example": payload.get("example") or "",
            "saved_at": datetime.now().isoformat(),
        }
    _set_user_dictionary(user_id, words_map)
    return True


def _bot_username_from_context(context: ContextTypes.DEFAULT_TYPE) -> str:
    bot = getattr(context, "bot", None)
    if not bot:
        return ""
    return (getattr(bot, "username", None) or "").strip().lstrip("@")


def _persist_word_list_anchor(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    chat_id: int,
    message_id: int,
    view: Dict[str, Any],
) -> None:
    context.user_data["word_list_anchor"] = {
        "chat_id": chat_id,
        "message_id": message_id,
        "view": view,
    }


def _get_user_dictionary(user_id: int) -> Dict[str, Dict[str, str]]:
    data = _load_user_dictionary_map()
    return data.get(str(user_id), {})


def _set_user_dictionary(user_id: int, words_map: Dict[str, Dict[str, str]]) -> None:
    data = _load_user_dictionary_map()
    data[str(user_id)] = words_map
    _save_user_dictionary_map(data)


def _is_show_my_words_text(text: str) -> bool:
    t = (text or "").strip().lower()
    return t in {"показать мои слова", "мои слова", "my words", "show my words"}


def _ms_since(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


# Tier folders often use Season 1/1 while the display title already includes the real ep (e.g. "Fallout S2 E5").
# Avoid showing "Fallout S2 E5 S1E1" by not appending folder S/E when the name already has an S…E… label.
_EPISODE_LABEL_IN_SERIES_NAME = re.compile(
    r"\bS\s*\d{1,2}\s*E\s*\d{1,2}\b",
    re.IGNORECASE,
)


def _tv_episode_suffix(series_name: str, season: int, episode: int) -> str:
    """Return ' S1E2' for TV display lines unless series_name already encodes an episode label."""
    name = (series_name or "").strip()
    if name and _EPISODE_LABEL_IN_SERIES_NAME.search(name):
        return ""
    if season <= 0 and episode <= 0:
        return ""
    return f" S{season}E{episode}"


def _new_latency(raw_input: str, mode: str) -> Dict[str, Any]:
    return {
        "request_id": uuid.uuid4().hex,
        "mode": mode,
        "raw_input": raw_input,
        "started_at": datetime.now().isoformat(),
        "finished_at": None,
        "status": "in_progress",
        "branch": "",
        "identity": {},
        "phase_timings_ms": {},
        "timings_ms": {"total_e2e_ms": 0},
        "analyze_metrics": None,
        "translator_metrics": None,
        "error": None,
    }


def _write_latency(metrics: Dict[str, Any]) -> None:
    try:
        LATENCY_METRICS_BASE.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        req_id = metrics.get("request_id", "unknown")
        out = LATENCY_METRICS_BASE / f"{ts}_{req_id}.json"
        out.write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"Warning: could not write latency metrics: {e}")


async def _write_latency_async(metrics: Dict[str, Any]) -> None:
    await asyncio.to_thread(_write_latency, metrics)


def _monitoring_allowed_user_ids() -> set[int]:
    raw = (
        os.environ.get("MONITORING_ADMIN_IDS")
        or os.environ.get("TELEGRAM_ADMIN_IDS")
        or ""
    )
    out: set[int] = set()
    for part in raw.split(","):
        item = part.strip()
        if item.isdigit():
            out.add(int(item))
    return out


def _monitoring_user_from_update(update: Update, *, query=None) -> Optional[Any]:
    if query is not None:
        user = getattr(query, "from_user", None)
        if user is not None:
            return user
    user = getattr(update, "effective_user", None)
    if user is not None:
        return user
    msg = getattr(update, "message", None)
    if msg is not None:
        return getattr(msg, "from_user", None)
    return None


def _monitoring_user_id(update: Update, *, query=None) -> Optional[int]:
    user = _monitoring_user_from_update(update, query=query)
    if user is None:
        return None
    raw_id = getattr(user, "id", None)
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        return raw_id
    if isinstance(raw_id, str) and raw_id.strip().isdigit():
        return int(raw_id.strip())
    return None


def _monitoring_user_label(user: Dict[str, Any]) -> str:
    username = (user.get("username") or "").strip()
    if username:
        return f"@{username}"
    name = " ".join(
        p
        for p in [
            str(user.get("first_name") or "").strip(),
            str(user.get("last_name") or "").strip(),
        ]
        if p
    ).strip()
    return name or f"user {user.get('id', '?')}"


def _monitoring_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _monitoring_load() -> Dict[str, Any]:
    if not MONITORING_ACTIVITY_JSON.exists():
        return {
            "created_at": _monitoring_now(),
            "updated_at": None,
            "events_total": 0,
            "event_counts": {},
            "action_counts": {},
            "click_counts": {},
            "pipeline_status_counts": {},
            "pipeline_total_ms": 0,
            "pipeline_count": 0,
            "recent_events": [],
            "users": {},
        }
    try:
        raw = json.loads(MONITORING_ACTIVITY_JSON.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw.setdefault("events_total", 0)
            raw.setdefault("event_counts", {})
            raw.setdefault("action_counts", {})
            raw.setdefault("click_counts", {})
            raw.setdefault("pipeline_status_counts", {})
            raw.setdefault("pipeline_total_ms", 0)
            raw.setdefault("pipeline_count", 0)
            raw.setdefault("recent_events", [])
            raw.setdefault("users", {})
            return raw
    except Exception as e:
        print(f"Warning: could not read monitoring activity: {e}", flush=True)
    return {
        "created_at": _monitoring_now(),
        "updated_at": None,
        "events_total": 0,
        "event_counts": {},
        "action_counts": {},
        "click_counts": {},
        "pipeline_status_counts": {},
        "pipeline_total_ms": 0,
        "pipeline_count": 0,
        "recent_events": [],
        "users": {},
    }


def _monitoring_save(data: Dict[str, Any]) -> None:
    try:
        data["updated_at"] = _monitoring_now()
        tmp = MONITORING_ACTIVITY_JSON.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(MONITORING_ACTIVITY_JSON)
    except Exception as e:
        print(f"Warning: could not write monitoring activity: {e}", flush=True)


def _monitoring_inc(mapping: Dict[str, Any], key: str, amount: int = 1) -> None:
    mapping[key] = int(mapping.get(key, 0) or 0) + amount


def _monitoring_trim(text: Any, limit: int = 120) -> str:
    value = str(text or "").replace("\n", " ").strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "..."


def _monitoring_record_event(
    update: Update,
    event_type: str,
    action: str,
    *,
    query=None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    user_obj = _monitoring_user_from_update(update, query=query)
    user_id = _monitoring_user_id(update, query=query)
    if user_id is None:
        return

    data = _monitoring_load()
    users = data.setdefault("users", {})
    key = str(user_id)
    now = _monitoring_now()
    user = users.setdefault(
        key,
        {
            "id": user_id,
            "first_seen": now,
            "last_seen": now,
            "username": "",
            "first_name": "",
            "last_name": "",
            "message_count": 0,
            "command_count": 0,
            "callback_count": 0,
            "document_count": 0,
            "pipeline_count": 0,
            "pipeline_status_counts": {},
            "pipeline_total_ms": 0,
            "click_counts": {},
            "event_counts": {},
            "recent_events": [],
            "last_action": "",
        },
    )
    user["id"] = user_id
    user["last_seen"] = now
    if user_obj is not None:
        user["username"] = _monitoring_trim(getattr(user_obj, "username", None), 80)
        user["first_name"] = _monitoring_trim(getattr(user_obj, "first_name", None), 80)
        user["last_name"] = _monitoring_trim(getattr(user_obj, "last_name", None), 80)

    data["events_total"] = int(data.get("events_total", 0) or 0) + 1
    _monitoring_inc(data.setdefault("event_counts", {}), event_type)
    _monitoring_inc(data.setdefault("action_counts", {}), action)
    _monitoring_inc(user.setdefault("event_counts", {}), event_type)
    if event_type == "message":
        user["message_count"] = int(user.get("message_count", 0) or 0) + 1
    elif event_type == "command":
        user["command_count"] = int(user.get("command_count", 0) or 0) + 1
    elif event_type == "callback":
        user["callback_count"] = int(user.get("callback_count", 0) or 0) + 1
        _monitoring_inc(data.setdefault("click_counts", {}), action)
        _monitoring_inc(user.setdefault("click_counts", {}), action)
    elif event_type == "document":
        user["document_count"] = int(user.get("document_count", 0) or 0) + 1

    event = {
        "at": now,
        "user_id": user_id,
        "user": _monitoring_user_label(user),
        "type": event_type,
        "action": action,
    }
    if details:
        event["details"] = {
            str(k): _monitoring_trim(v, 160) if isinstance(v, str) else v
            for k, v in details.items()
            if v is not None
        }
    user["last_action"] = f"{event_type}:{action}"
    user_events = user.setdefault("recent_events", [])
    user_events.append(event)
    del user_events[:-MONITORING_RECENT_EVENTS_PER_USER]
    recent_events = data.setdefault("recent_events", [])
    recent_events.append(event)
    del recent_events[:-MONITORING_RECENT_EVENTS_LIMIT]
    _monitoring_save(data)


def _monitoring_record_pipeline_start(
    update: Update,
    *,
    mode: str,
    raw_input: str,
) -> None:
    _monitoring_record_event(
        update,
        "pipeline_start",
        f"{mode}_request",
        details={"input": _monitoring_trim(raw_input, 120)},
    )
    user_id = _monitoring_user_id(update)
    if user_id is None:
        return
    data = _monitoring_load()
    user = data.setdefault("users", {}).setdefault(str(user_id), {"id": user_id})
    user["active_pipeline"] = {
        "started_at": _monitoring_now(),
        "mode": mode,
        "input": _monitoring_trim(raw_input, 120),
    }
    _monitoring_save(data)


def _monitoring_record_pipeline_finish(update: Update, latency: Dict[str, Any]) -> None:
    user_id = _monitoring_user_id(update)
    if user_id is None:
        return
    status = str(latency.get("status") or "unknown")
    total_ms = int((latency.get("timings_ms") or {}).get("total_e2e_ms") or 0)
    identity = latency.get("identity") if isinstance(latency.get("identity"), dict) else {}
    if identity.get("movie_name"):
        title = _movie_label(str(identity.get("movie_name")), int(identity.get("year") or 0))
    else:
        title = str(identity.get("series_name") or identity.get("canonical_title") or "")

    data = _monitoring_load()
    user = data.setdefault("users", {}).setdefault(str(user_id), {"id": user_id})
    user["pipeline_count"] = int(user.get("pipeline_count", 0) or 0) + 1
    user["pipeline_total_ms"] = int(user.get("pipeline_total_ms", 0) or 0) + total_ms
    user.pop("active_pipeline", None)
    _monitoring_inc(user.setdefault("pipeline_status_counts", {}), status)
    data["pipeline_count"] = int(data.get("pipeline_count", 0) or 0) + 1
    data["pipeline_total_ms"] = int(data.get("pipeline_total_ms", 0) or 0) + total_ms
    _monitoring_inc(data.setdefault("pipeline_status_counts", {}), status)
    user["last_pipeline"] = {
        "at": _monitoring_now(),
        "status": status,
        "branch": latency.get("branch") or "",
        "title": _monitoring_trim(title, 120),
        "duration_ms": total_ms,
        "error": _monitoring_trim(latency.get("error") or "", 160),
    }
    _monitoring_save(data)
    _monitoring_record_event(
        update,
        "pipeline_finish",
        status,
        details={
            "title": title,
            "branch": latency.get("branch") or "",
            "duration_s": round(total_ms / 1000, 2),
            "error": latency.get("error") or "",
        },
    )


def _monitoring_parse_time(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _monitoring_format_span(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {seconds}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h"


def _monitoring_top_items(mapping: Dict[str, Any], limit: int = 8) -> List[str]:
    pairs = sorted(
        ((str(k), int(v or 0)) for k, v in mapping.items()),
        key=lambda item: (-item[1], item[0]),
    )
    return [f"{k}: {v}" for k, v in pairs[:limit]]


def _monitoring_render_report() -> str:
    data = _monitoring_load()
    now = datetime.now()
    users = [
        u for u in data.get("users", {}).values() if isinstance(u, dict)
    ]
    active_24h = 0
    active_7d = 0
    for user in users:
        last = _monitoring_parse_time(user.get("last_seen"))
        if not last:
            continue
        age = (now - last).total_seconds()
        if age <= 24 * 3600:
            active_24h += 1
        if age <= 7 * 24 * 3600:
            active_7d += 1

    pipeline_count = int(data.get("pipeline_count", 0) or 0)
    pipeline_total_ms = int(data.get("pipeline_total_ms", 0) or 0)
    avg_pipeline = (
        f"{pipeline_total_ms / pipeline_count / 1000:.1f}s"
        if pipeline_count
        else "n/a"
    )
    lines = [
        "Monitoring",
        "",
        f"Users: {len(users)} total, {active_24h} active in 24h, {active_7d} active in 7d",
        f"Events: {int(data.get('events_total', 0) or 0)}",
        f"Pipelines: {pipeline_count}, avg {avg_pipeline}",
    ]
    status_line = ", ".join(_monitoring_top_items(data.get("pipeline_status_counts", {}), 6))
    if status_line:
        lines.append(f"Pipeline statuses: {status_line}")
    top_clicks = ", ".join(_monitoring_top_items(data.get("click_counts", {}), 8))
    if top_clicks:
        lines.extend(["", f"Top clicks: {top_clicks}"])

    active = []
    for user in users:
        active_pipeline = user.get("active_pipeline")
        if isinstance(active_pipeline, dict):
            started = _monitoring_parse_time(active_pipeline.get("started_at"))
            age = _monitoring_format_span((now - started).total_seconds()) if started else "?"
            active.append(
                f"{_monitoring_user_label(user)}: {active_pipeline.get('mode', '?')} "
                f"for {age} ({active_pipeline.get('input', '')})"
            )
    if active:
        lines.extend(["", "Active now:"])
        lines.extend(active[:8])

    users_sorted = sorted(
        users,
        key=lambda user: str(user.get("last_seen") or ""),
        reverse=True,
    )
    if users_sorted:
        lines.extend(["", "Users:"])
    for idx, user in enumerate(users_sorted[:10], start=1):
        first = _monitoring_parse_time(user.get("first_seen"))
        last = _monitoring_parse_time(user.get("last_seen"))
        lifetime = (
            _monitoring_format_span((last - first).total_seconds())
            if first and last
            else "?"
        )
        last_seen = last.strftime("%Y-%m-%d %H:%M") if last else "?"
        clicks = int(user.get("callback_count", 0) or 0)
        messages = int(user.get("message_count", 0) or 0)
        commands = int(user.get("command_count", 0) or 0)
        pipelines = int(user.get("pipeline_count", 0) or 0)
        avg_user_pipeline = (
            f"{int(user.get('pipeline_total_ms', 0) or 0) / pipelines / 1000:.1f}s"
            if pipelines
            else "n/a"
        )
        last_pipeline = user.get("last_pipeline") if isinstance(user.get("last_pipeline"), dict) else {}
        lines.append(
            f"{idx}. {_monitoring_user_label(user)} ({user.get('id')}) - "
            f"last {last_seen}; in bot {lifetime}; msg {messages}, cmd {commands}, "
            f"click {clicks}, runs {pipelines}, avg run {avg_user_pipeline}"
        )
        if last_pipeline:
            lp_title = last_pipeline.get("title") or ""
            lp_status = last_pipeline.get("status") or "?"
            lp_seconds = int(last_pipeline.get("duration_ms") or 0) / 1000
            lines.append(f"   last run: {lp_status} {lp_seconds:.1f}s {lp_title}".rstrip())
        click_line = ", ".join(_monitoring_top_items(user.get("click_counts", {}), 4))
        if click_line:
            lines.append(f"   clicks: {click_line}")

    recent = data.get("recent_events", [])
    if recent:
        lines.extend(["", "Recent actions:"])
    for event in list(reversed(recent))[:12]:
        at = _monitoring_parse_time(event.get("at"))
        stamp = at.strftime("%H:%M:%S") if at else "?"
        detail = ""
        details = event.get("details")
        if isinstance(details, dict):
            if details.get("input"):
                detail = f" - {details.get('input')}"
            elif details.get("title"):
                detail = f" - {details.get('title')}"
        lines.append(
            f"{stamp} {event.get('user', '?')}: "
            f"{event.get('type', '?')} {event.get('action', '?')}{detail}"
        )

    return "\n".join(lines)[:3900]


async def monitoring(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    allowed = _monitoring_allowed_user_ids()
    user_id = _monitoring_user_id(update)
    if allowed and user_id not in allowed:
        await update.message.reply_text("Monitoring is not available for this account.")
        return
    _monitoring_record_event(update, "command", "monitoring")
    await update.message.reply_text(_monitoring_render_report())


def _short_api_error(error: Optional[str], limit: int = 220) -> str:
    text = " ".join(str(error or "").split())
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _format_api_status(name: str, ok: bool, error: Optional[str] = None) -> str:
    if ok:
        return f"[OK] {name}"
    suffix = f": {_short_api_error(error)}" if error else ""
    return f"[FAIL] {name}{suffix}"


def _test_single_opensubtitles_key(api_key: str) -> Tuple[bool, Optional[str]]:
    from download_subtitles import OpenSubtitlesDownloader

    downloader = OpenSubtitlesDownloader(api_key=api_key)
    downloader.api_keys = [api_key]
    downloader._set_active_key(0)
    try:
        results = downloader.search_subtitles(
            query="Friends",
            languages=["en"],
            season_number=1,
            episode_number=1,
        )
    except Exception as exc:
        return False, str(exc)
    if results:
        return True, None
    return False, "OpenSubtitles returned no results for the test query"


async def _run_server_api_tests() -> str:
    from api_health_check import APIHealthChecker

    lines = ["Server API test"]
    checker = APIHealthChecker()

    openai_ok, openai_error, _ = await checker.test_openai_api()
    lines.append(_format_api_status("OpenAI", openai_ok, openai_error))

    opensubs_keys = get_opensubtitles_api_keys()
    if not opensubs_keys:
        lines.append("[FAIL] OpenSubtitles: no API keys configured")
    else:
        lines.append(f"OpenSubtitles keys configured: {len(opensubs_keys)}")
        tasks = [
            asyncio.to_thread(_test_single_opensubtitles_key, key)
            for key in opensubs_keys
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for index, result in enumerate(results, start=1):
            if isinstance(result, Exception):
                lines.append(
                    _format_api_status(
                        f"OpenSubtitles key #{index}", False, str(result)
                    )
                )
                continue
            ok, error = result
            lines.append(_format_api_status(f"OpenSubtitles key #{index}", ok, error))

    return "\n".join(lines)


async def server_api_test(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _monitoring_record_event(update, "command", "test")
    await update.message.reply_text("Testing server APIs...")
    report = await _run_server_api_tests()
    await update.message.reply_text(report, parse_mode=None)


def keyboard_discovery(context: ContextTypes.DEFAULT_TYPE) -> InlineKeyboardMarkup:
    """Pre-load: start another TV show, movie, or YouTube video."""
    _ = context  # reserved for future (e.g. optional Next movie)
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📺 Next series", callback_data="next_series"),
                InlineKeyboardButton("▶️ YouTube", callback_data="next_youtube"),
            ],
            [InlineKeyboardButton("⚙️ Translation setting", callback_data="open_translation_settings")],
        ]
    )


def keyboard_loaded(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    extra_phrasal_count: Optional[int] = None,
    extra_idiom_count: Optional[int] = None,
    rare_all_callback: Optional[str] = None,
) -> InlineKeyboardMarkup:
    """After a title is loaded: word lists, phrasal, idioms, optional full-list rows, next series."""
    _ = context
    rows: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton("📗 Frequent C", callback_data="frequent_c_words"),
            InlineKeyboardButton("📗 Frequent B", callback_data="b_level_words"),
        ],
        [
            InlineKeyboardButton("📉 Rare C", callback_data="rare_c_series"),
            InlineKeyboardButton("📉 Rare B", callback_data="rare_b_series"),
        ],
        [
            InlineKeyboardButton("🔤 Phrasal verbs", callback_data="phrasal_verbs"),
            InlineKeyboardButton("💬 Idioms", callback_data="idiomatic_expressions"),
        ],
    ]
    if rare_all_callback:
        rows.insert(0, [InlineKeyboardButton("Посмотреть все", callback_data=rare_all_callback)])
    if (
        extra_phrasal_count is not None
        and extra_phrasal_count > PHRASAL_VERBS_PREVIEW_LIMIT
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    f"📋 All phrasal verbs ({extra_phrasal_count})",
                    callback_data="phrasal_verbs_all",
                )
            ]
        )
    if extra_idiom_count is not None and extra_idiom_count > IDIOMS_PREVIEW_LIMIT:
        rows.append(
            [
                InlineKeyboardButton(
                    f"📋 All idioms ({extra_idiom_count})",
                    callback_data="idiomatic_expressions_all",
                )
            ]
        )
    rows.append([InlineKeyboardButton("📺 Next series", callback_data="next_series")])
    rows.append([InlineKeyboardButton("⚙️ Translation setting", callback_data="open_translation_settings")])
    rows.append([InlineKeyboardButton("📚 My dictionary", callback_data="show_my_words")])
    return InlineKeyboardMarkup(rows)


def _use_telegram_language(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Start Russian Telegram clients in RU mode; /settings always takes precedence."""
    user = getattr(update, "effective_user", None)
    language = getattr(user, "language_code", None)
    if isinstance(language, str) and language.lower().split("-")[0] == "ru":
        context.user_data.setdefault(USER_TRANSLATION_MODE_KEY, "russian")


def _get_user_translation_mode(context: ContextTypes.DEFAULT_TYPE) -> TranslationMode:
    raw = context.user_data.get(USER_TRANSLATION_MODE_KEY)
    if raw is None:
        return DEFAULT_TRANSLATION_MODE
    return normalize_translation_mode(str(raw))


def _set_user_translation_mode(context: ContextTypes.DEFAULT_TYPE, mode: str) -> TranslationMode:
    normalized = normalize_translation_mode(mode)
    context.user_data[USER_TRANSLATION_MODE_KEY] = normalized
    return normalized


def _translation_mode_label(mode: TranslationMode) -> str:
    if mode == "russian":
        return "Russian translation"
    return "Dictionary translation (English)"


def _settings_keyboard(mode: TranslationMode) -> InlineKeyboardMarkup:
    en_prefix = "✅ " if mode == "english_dictionary" else ""
    ru_prefix = "✅ " if mode == "russian" else ""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"{en_prefix}📘 Dictionary (EN)",
                    callback_data=f"{CALLBACK_SET_TRANSLATION_MODE_PREFIX}english_dictionary",
                )
            ],
            [
                InlineKeyboardButton(
                    f"{ru_prefix}🇷🇺 Russian",
                    callback_data=f"{CALLBACK_SET_TRANSLATION_MODE_PREFIX}russian",
                )
            ],
        ]
    )


def _settings_text(mode: TranslationMode) -> str:
    return (
        "⚙️ *Translation setting*\n\n"
        f"Current: *{_md1(_translation_mode_label(mode))}*\n\n"
        "Choose translation output style:\n"
        "- *Dictionary (EN)* — English dictionary-style glosses\n"
        "- *Russian* — Russian translation\n\n"
        "_Applies to newly generated word lists and phrasal verbs._"
    )


async def settings(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, query=None
) -> None:
    _use_telegram_language(update, context)
    mode = _get_user_translation_mode(context)
    await _reply_bot_message(
        update,
        query=query,
        text=_settings_text(mode),
        reply_markup=_settings_keyboard(mode),
    )


def _csv_data_row_count(csv_path: Path) -> int:
    """Number of data rows (excluding header)."""
    if not csv_path.is_file():
        return 0
    try:
        with open(csv_path, encoding="utf-8") as f:
            return max(0, sum(1 for _ in f) - 1)
    except OSError:
        return 0


def _extra_preview_count(csv_path: Path, preview_limit: int) -> Optional[int]:
    """If file has more than preview_limit rows, return total count for 'show all' button."""
    n = _csv_data_row_count(csv_path)
    return n if n > preview_limit else None


def _parse_series_input(text: str) -> Tuple[str, int, int]:
    """
    Parse user message into series name and optional season/episode (simple regex only).
    Examples: "Game of Thrones", "Fallout s2 e3", "Breaking Bad S01E05"
    Returns (series_name, season, episode); season/episode default to 1.
    """
    text = (text or "").strip()
    season, episode = 1, 1
    m = None
    # Match "season N episode M" or "s N e M" at end (season first)
    m = re.search(
        r"\b[sS](?:eason)?\s*(\d+)\s*[eE](?:p(?:isode)?)?\s*(\d+)\s*$",
        text,
    )
    if m:
        season = int(m.group(1))
        episode = int(m.group(2))
        text = text[: m.start()].strip(" .,;")
    # Match "ep N season M" at end (episode first)
    if not m:
        m = re.search(
            r"\b[eE](?:p(?:isode)?)?\s*(\d+)\s*[sS](?:eason)?\s*(\d+)\s*$",
            text,
        )
        if m:
            episode = int(m.group(1))
            season = int(m.group(2))
            text = text[: m.start()].strip(" .,;")
    # S01E05 style at end
    if not m:
        m = re.search(r"\b[Ss]\s*(\d+)\s*[Ee]\s*(\d+)\s*$", text)
        if m:
            season = int(m.group(1))
            episode = int(m.group(2))
            text = text[: m.start()].strip(" .,;")
    series_name = re.sub(r"\s+", " ", text).strip()
    if not series_name:
        series_name = "Unknown"
    elif len(series_name) > 1 and not any(c.isupper() for c in series_name[1:]):
        series_name = series_name.title()
    return series_name, season, episode


def _raw_looks_like_tv_season_episode(text: str) -> bool:
    """True if text contains explicit TV season/episode cues (not a bare trailing year)."""
    t = (text or "").strip()
    if not t:
        return False
    if re.search(
        r"\b[sS](?:eason)?\s*\d+\s*[eE](?:p(?:isode)?)?\s*\d+",
        t,
    ):
        return True
    if re.search(
        r"\b[eE](?:p(?:isode)?)?\s*\d+\s*[sS](?:eason)?\s*\d+",
        t,
    ):
        return True
    if re.search(r"\b[Ss]\s*\d+\s*[Ee]\s*\d+", t):
        return True
    if re.search(r"\b(?:season|episode)\s+\d+", t, re.I):
        return True
    return False


def _should_auto_route_movie_from_series_mode(raw: str) -> bool:
    """Title + trailing year (movie-shaped) while mode is still series — use movie pipeline."""
    return detect_media_intent(raw, "series") == "movie"


def _parse_movie_input(text: str) -> Tuple[str, int]:
    """
    Parse user message into movie name and optional year.
    Examples: "Inception", "The Matrix 1999", "Dune (2021)"
    Returns (movie_name, year); year defaults to 0 if not found.
    """
    text = (text or "").strip()
    year = 0
    # Match year at end: 1999, (1999), (2021)
    m = re.search(r"\(?(19\d{2}|20\d{2})\)?\s*$", text)
    if m:
        year = int(m.group(1))
        text = text[: m.start()].strip(" .,;()")
    movie_name = re.sub(r"\s+", " ", text).strip()
    if not movie_name:
        movie_name = "Unknown"
    elif len(movie_name) > 1 and not any(c.isupper() for c in movie_name[1:]):
        movie_name = movie_name.title()
    return movie_name, year


def _simple_parse_likely_failed(raw: str, series_name: str, season: int, episode: int) -> bool:
    """True if the raw input looks like it had season/episode info that simple parse may have missed."""
    raw_lower = raw.lower()
    has_ep_or_season = "ep " in raw_lower or "episode" in raw_lower or "season" in raw_lower
    # Using defaults while user typed something like "ep 2 season 2"
    if (season, episode) == (1, 1) and has_ep_or_season:
        return True
    # Series name still contains episode-like tokens (e.g. "Game Of Thrones Ep 2 Season 2")
    name_lower = series_name.lower()
    if " ep " in name_lower or " season " in name_lower or " episode " in name_lower:
        return True
    return False


async def _normalize_with_chatgpt(user_input: str) -> Optional[Tuple[str, int, int]]:
    """
    Ask ChatGPT to normalize user input into (series_name, season, episode).
    Returns None if API key missing, request fails, or result is UNKNOWN.
    """
    api_key = resolve_openai_api_key()
    if not api_key or not user_input.strip():
        return None
    prompt = f"""The user wants frequent hard words from a TV series (with English dictionary-style glosses). They entered: "{user_input}"

Extract:
1. The official TV series name (as used on IMDb / OpenSubtitles), e.g. "Game of Thrones", "Breaking Bad".
2. Season number (integer, default 1 if not mentioned).
3. Episode number (integer, default 1 if not mentioned).

Return ONLY a JSON object with exactly these keys: "series_name", "season", "episode".
Examples:
- "game of thrones ep 2 season 2" -> {{"series_name": "Game of Thrones", "season": 2, "episode": 2}}
- "fallout s1 e3" -> {{"series_name": "Fallout", "season": 1, "episode": 3}}
- "breaking bad" -> {{"series_name": "Breaking Bad", "season": 1, "episode": 1}}
If the input is too vague or not a series name, set series_name to "UNKNOWN". Return only valid JSON, no markdown."""

    def _normalize_sync() -> Optional[Tuple[str, int, int]]:
        from openai import OpenAI
        client = OpenAI(api_key=api_key, timeout=OPENAI_HTTP_TIMEOUT_SEC)
        response = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": "You extract TV series name and season/episode from user text. Reply only with a JSON object."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            max_tokens=80,
        )
        content = (response.choices[0].message.content or "").strip()
        # Strip markdown code block if present
        if content.startswith("```"):
            content = re.sub(r"^```\w*\n?", "", content)
            content = re.sub(r"\n?```\s*$", "", content)
        data = json.loads(content)
        sn = (data.get("series_name") or "").strip() or "UNKNOWN"
        if sn.upper() == "UNKNOWN":
            return None
        season = int(data.get("season", 1))
        episode = int(data.get("episode", 1))
        if season < 1:
            season = 1
        if episode < 1:
            episode = 1
        return (sn, season, episode)
    try:
        return await asyncio.to_thread(_normalize_sync)
    except Exception as e:
        print(f"ChatGPT normalization failed: {e}")
        return None


async def _correct_series_title_typos(series_name: str) -> str:
    """
    Fix obvious typos in a parsed TV series title using a small chat model.
    Returns the original string if the API key is missing, the title is empty/Unknown, or on failure.
    """
    name = (series_name or "").strip()
    api_key = resolve_openai_api_key()
    if not api_key or not name or name.upper() == "UNKNOWN":
        return name
    model = (os.environ.get("OPENAI_SERIES_SPELLCHECK_MODEL") or "").strip() or "gpt-4o-mini"
    prompt = f"""The following string is a TV series title (season/episode was already removed). Fix only clear spelling mistakes or obvious typos to the usual IMDb-style official title. Do not substitute a different show. If the title is already correct or you are uncertain, return it unchanged.

Title: "{name}"

Return ONLY a JSON object with exactly this key: "series_name". No markdown."""

    def _spellfix_sync() -> str:
        from openai import OpenAI

        client = OpenAI(api_key=api_key, timeout=OPENAI_HTTP_TIMEOUT_SEC)
        response = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": 'You fix TV series title spelling only. Reply with a single JSON object {"series_name": "..."}.',
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=60,
        )
        content = (response.choices[0].message.content or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```\w*\n?", "", content)
            content = re.sub(r"\n?```\s*$", "", content)
        data = json.loads(content)
        sn = (data.get("series_name") or "").strip()
        if not sn:
            return name
        return sn

    try:
        return await asyncio.to_thread(_spellfix_sync)
    except Exception as e:
        print(f"ChatGPT title spellfix failed: {e}")
        return name


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _monitoring_record_event(update, "command", "start")
    context.user_data["mode"] = "series"
    args = context.args if isinstance(getattr(context, "args", None), list) else []
    if args and str(args[0]).startswith("dw_"):
        await _handle_dictionary_deep_link(update, context, str(args[0])[3:])
        return
    _use_telegram_language(update, context)
    if _get_user_translation_mode(context) == "russian":
        await update.message.reply_text(
            "Перед просмотром я подберу слова и выражения из реплик, дам их смысл по-русски "
            "и покажу, как они звучат в сцене. Понравившиеся выражения можно сохранить.\n\n"
            "Введите сериал и серию, например Friends S1E1, или фильм с годом выхода. "
            "Язык перевода можно изменить в /settings.",
            reply_markup=keyboard_discovery(context),
        )
        return
    build = BOT_BUILD_DATETIME or "unknown"
    await update.message.reply_text(
        "👋 **Welcome to SerialTranslate**\n\n"
        "Gives a list of hard words with short English meanings from a specific episode of a TV series, a movie, or a YouTube video.\n\n"
        "Keeps track of the words you want to learn\n\n"
        "Use /settings to switch translation mode: Dictionary (EN) or Russian.\n\n"
        "To start enter the name of a TV series with season and episode, a movie with a year, or a YouTube link \n(e.g. Fallout S2E2, _The Matrix 1999_).\n\n"
        f"_v{BOT_VERSION} · {build}_",
        parse_mode="Markdown",
        reply_markup=keyboard_discovery(context),
    )


async def next_series(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.__class__.__name__ != "CallbackWrappedUpdate":
        _monitoring_record_event(update, "command", "next")
    context.user_data["mode"] = "series"
    await update.message.reply_text(
        "📺 **Which TV series?**\n\n"
        "Send the show name and, if you want a specific episode, season/episode "
        "(e.g. _Fallout_, _Game of Thrones s2 e3_).",
        parse_mode="Markdown",
        reply_markup=keyboard_discovery(context),
    )


async def next_movie(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.__class__.__name__ != "CallbackWrappedUpdate":
        _monitoring_record_event(update, "command", "movie")
    context.user_data["mode"] = "movie"
    await update.message.reply_text(
        "🎬 **Which movie?**\n\n"
        "Send the title (optional year helps), e.g. _Inception_, _The Matrix 1999_, _Dune (2021)_.",
        parse_mode="Markdown",
        reply_markup=keyboard_discovery(context),
    )


async def next_youtube(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.__class__.__name__ != "CallbackWrappedUpdate":
        _monitoring_record_event(update, "command", "youtube")
    context.user_data["mode"] = "youtube"
    await update.message.reply_text(
        "▶️ **Which YouTube video?**\n\n"
        "Send a YouTube link. I’ll use manual captions when available, otherwise auto captions.",
        parse_mode="Markdown",
        reply_markup=keyboard_discovery(context),
    )


def _find_existing(
    series_name: str, season: int, episode: int
) -> Tuple[Optional[Path], Optional[Path], Optional[Path]]:
    """
    Look for existing tier list and/or translations for this series/season/episode.
    Returns (episode_dir, translations_dir, subtitle_path).
    - episode_dir: Tier_lists/.../tier_1_hard_usable_words.csv exists
    - translations_dir: translations/.../tier_1_translations.csv exists
    - subtitle_path: Subtitle file path (from get_subtitle_path or episode_info)
    """
    from download_subtitles import (
        get_tierlist_episode_dir,
        get_translations_episode_dir,
        get_subtitle_path,
    )

    episode_dir = get_tierlist_episode_dir(TIERLIST_BASE, series_name, season, episode)
    has_tier = episode_dir.exists() and (episode_dir / "tier_1_hard_usable_words.csv").exists()

    translations_dir = get_translations_episode_dir(
        TRANSLATIONS_BASE, series_name, season, episode
    )
    has_translations = (translations_dir / "tier_1_translations.csv").exists()

    subtitle_path = get_subtitle_path(SUBTITLE_BASE, series_name, season, episode)
    if not subtitle_path.exists() and episode_dir.exists():
        info_file = episode_dir / "episode_info.json"
        if info_file.exists():
            try:
                info = json.loads(info_file.read_text(encoding="utf-8"))
                sn = info.get("series") or series_name
                s = int(info.get("season_number", season))
                e = int(info.get("episode_number", episode))
                sub_name = info.get("subtitle_file")
                if sub_name:
                    subtitle_path = (
                        SUBTITLE_BASE / sn / f"Season {s}" / sub_name
                    )
            except Exception:
                pass

    return (
        episode_dir if has_tier else None,
        translations_dir if has_translations else None,
        subtitle_path if subtitle_path.exists() else None,
    )


def _find_existing_movie(
    movie_name: str, year: int
) -> Tuple[Optional[Path], Optional[Path], Optional[Path]]:
    """
    Look for existing tier list and/or translations for this movie.
    Returns (episode_dir, translations_dir, subtitle_path).
    """
    from download_subtitles import (
        get_tierlist_movie_dir,
        get_translations_movie_dir,
        get_movie_subtitle_path,
    )

    episode_dir = get_tierlist_movie_dir(TIERLIST_BASE, movie_name, year)
    has_tier = episode_dir.exists() and (episode_dir / "tier_1_hard_usable_words.csv").exists()

    translations_dir = get_translations_movie_dir(TRANSLATIONS_BASE, movie_name, year)
    has_translations = (translations_dir / "tier_1_translations.csv").exists()

    subtitle_path = get_movie_subtitle_path(SUBTITLE_BASE, movie_name, year)
    if not subtitle_path.exists() and episode_dir.exists():
        info_file = episode_dir / "episode_info.json"
        if info_file.exists():
            try:
                info = json.loads(info_file.read_text(encoding="utf-8"))
                mn = info.get("series") or movie_name
                yr = int(info.get("year", year))
                sub_name = info.get("subtitle_file")
                if sub_name:
                    subtitle_path = SUBTITLE_BASE / "Movies" / mn / sub_name
            except Exception:
                pass

    return (
        episode_dir if has_tier else None,
        translations_dir if has_translations else None,
        subtitle_path if subtitle_path.exists() else None,
    )


def _find_existing_youtube(
    video_title: str, video_id: str
) -> Tuple[Optional[Path], Optional[Path], Optional[Path]]:
    """Look for existing tier list/translations/subtitle for a YouTube video."""
    from download_subtitles import (
        get_tierlist_youtube_dir,
        get_translations_youtube_dir,
        get_youtube_subtitle_path,
    )

    episode_dir = get_tierlist_youtube_dir(TIERLIST_BASE, video_title, video_id)
    has_tier = episode_dir.exists() and (episode_dir / "tier_1_hard_usable_words.csv").exists()

    translations_dir = get_translations_youtube_dir(TRANSLATIONS_BASE, video_title, video_id)
    has_translations = (translations_dir / "tier_1_translations.csv").exists()

    subtitle_path = get_youtube_subtitle_path(SUBTITLE_BASE, video_title, video_id)
    if not subtitle_path.exists() and episode_dir.exists():
        info_file = episode_dir / "episode_info.json"
        if info_file.exists():
            try:
                info = json.loads(info_file.read_text(encoding="utf-8"))
                title = info.get("series") or video_title
                sub_name = info.get("subtitle_file")
                if sub_name:
                    subtitle_path = SUBTITLE_BASE / "YouTube" / title / sub_name
            except Exception:
                pass

    return (
        episode_dir if has_tier else None,
        translations_dir if has_translations else None,
        subtitle_path if subtitle_path.exists() else None,
    )


def _do_download(series_name: str, season: int, episode: int) -> Optional[Path]:
    """Download subtitle. Returns subtitle path or None."""
    from download_subtitles import get_subtitle_path, download_subtitle

    path = download_subtitle(
        series_name,
        season,
        episode,
        base_dir=SUBTITLE_BASE,
        api_key=OPENSUBTITLES_API_KEY,
    )
    return path


def _do_analyze(
    subtitle_path: Path,
) -> Tuple[Optional[Path], Dict[str, int], Optional[str]]:
    """Run tier pipeline for series. Returns (episode_dir_or_none, analyze_metrics, subtitle_raw_for_translate)."""
    from subtitle_analyzer import run_pipeline

    analyze_metrics: Dict[str, int] = {}
    handoff: Dict[str, Any] = {}
    oa_key = resolve_openai_api_key() or None
    episode_dir = run_pipeline(
        subtitle_path=subtitle_path,
        base_dir=BASE_DIR,
        tierlist_base_dir=TIERLIST_BASE,
        max_english_freq=20_000_000,
        openai_api_key=oa_key,
        metrics_out=analyze_metrics,
        handoff_out=handoff,
        skip_if_outputs_fresh=True,
    )
    if not episode_dir or not (episode_dir / "tier_1_hard_usable_words.csv").exists():
        return None, analyze_metrics, None
    raw = handoff.get("subtitle_raw")
    return episode_dir, analyze_metrics, raw if isinstance(raw, str) else None


def _do_download_movie(
    movie_name: str,
    year: int,
    *,
    imdb_id: Optional[str] = None,
) -> Optional[Path]:
    """Download movie subtitle. Returns subtitle path or None."""
    from download_movie_subtitles import download_movie_subtitle

    path = download_movie_subtitle(
        movie_title=movie_name,
        year=year,
        imdb_id=imdb_id,
        base_dir=SUBTITLE_BASE,
        api_key=OPENSUBTITLES_API_KEY,
    )
    return path


def _do_download_youtube(url: str) -> Any:
    """Download YouTube captions as SRT. Returns YouTubeSubtitleResult."""
    from youtube_subtitles import download_youtube_subtitle

    return download_youtube_subtitle(url, base_dir=SUBTITLE_BASE)


def _youtube_label(video_title: str) -> str:
    return f"*{_md1(video_title or 'YouTube video')}*"


def _movie_label(movie_name: str, year: int) -> str:
    return f"*{_md1(movie_name)}*" + (f" ({year})" if year else "")


def _identity_from_resolved(resolved: ResolvedTitle) -> Dict[str, Any]:
    d = resolved.to_identity_dict()
    if resolved.media_type == "movie":
        d["movie_name"] = resolved.canonical_title
    else:
        d["series_name"] = resolved.canonical_title
    return d


def _identity_from_pending_choice(
    pending: Dict[str, Any], choice: str, pick_index: Optional[int] = None
) -> Dict[str, Any]:
    mt = pending.get("media_type") or "movie"
    if choice == "keep":
        up = dict(pending.get("user_parsed") or {})
        if mt == "movie":
            name = str(up.get("movie_name") or "Unknown")
            return {
                "media_type": "movie",
                "movie_name": name,
                "canonical_title": name,
                "year": int(up.get("year") or 0),
            }
        name = str(up.get("series_name") or "Unknown")
        return {
            "media_type": "tv",
            "series_name": name,
            "canonical_title": name,
            "season": int(up.get("season") or 1),
            "episode": int(up.get("episode") or 1),
        }
    if choice == "pick" and pick_index is not None:
        alts = pending.get("alternatives") or []
        if 0 <= pick_index < len(alts):
            alt = dict(alts[pick_index])
            if mt == "movie":
                alt["movie_name"] = alt.get("canonical_title") or alt.get("movie_name")
            else:
                alt["series_name"] = alt.get("canonical_title") or alt.get("series_name")
            alt["media_type"] = mt
            return alt
    sug = dict(pending.get("suggestion") or {})
    if mt == "movie":
        sug["movie_name"] = sug.get("canonical_title") or sug.get("movie_name")
    else:
        sug["series_name"] = sug.get("canonical_title") or sug.get("series_name")
    sug["media_type"] = mt
    return sug


def _title_confirmation_keyboard(token: str, pending: Dict[str, Any]) -> InlineKeyboardMarkup:
    rows: List[List[InlineKeyboardButton]] = [
        [InlineKeyboardButton("✅ Use suggestion", callback_data=f"title_use:{token}")]
    ]
    alts = pending.get("alternatives") or []
    for i, alt in enumerate(alts[:2]):
        title = alt.get("canonical_title") or "?"
        alt_mt = alt.get("media_type") or pending.get("media_type")
        if alt_mt == "movie":
            yr = int(alt.get("year") or 0)
            label = f"🎬 {title} ({yr})" if yr else f"🎬 {title}"
        else:
            label = f"📺 {title} S{alt.get('season', 1)}E{alt.get('episode', 1)}"
        rows.append(
            [InlineKeyboardButton(label[:42], callback_data=f"title_pick:{token}:{i}")]
        )
    rows.append(
        [InlineKeyboardButton("↩️ Keep what I typed", callback_data=f"title_keep:{token}")]
    )
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"title_cancel:{token}")])
    return InlineKeyboardMarkup(rows)


def _title_confirmation_text(pending: Dict[str, Any], resolved: ResolvedTitle) -> str:
    raw = pending.get("raw") or ""
    mt = resolved.media_type if resolved.media_type in ("movie", "tv") else (
        pending.get("media_type") or "movie"
    )
    issue = pending.get("issue") or resolved.issue or ""
    if mt == "movie":
        up = pending.get("user_parsed") or {}
        entered = f"*{_md1(up.get('movie_name', raw))}*"
        uy = int(up.get("year") or 0)
        if uy:
            entered += f" ({uy})"
        suggested = _movie_label(resolved.canonical_title, resolved.year)
        if issue == "year_mismatch":
            body = f"You entered: {entered}\nBest match: {suggested} — use this year?"
        elif issue == "ambiguous":
            body = f"You entered: {entered}\nDid you mean {suggested}?"
        else:
            body = f"You entered: {entered}\nSuggested: {suggested}"
    else:
        up = pending.get("user_parsed") or {}
        sn = up.get("series_name") or raw
        s, e = int(up.get("season", 1)), int(up.get("episode", 1))
        entered = f"*{_md1(sn)}*{_tv_episode_suffix(sn, s, e)}"
        suggested = (
            f"*{_md1(resolved.canonical_title)}*"
            f"{_tv_episode_suffix(resolved.canonical_title, resolved.season, resolved.episode)}"
        )
        if issue == "episode_out_of_range":
            body = f"You entered: {entered}\n{resolved.reason}\nSuggested: {suggested}"
        else:
            body = f"You entered: {entered}\nDid you mean {suggested}?"
    return f"🔍 **Confirm title**\n\n{body}\n\nTap a button to continue."


async def _send_title_confirmation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    resolved: ResolvedTitle,
    token: str,
    raw: str,
    latency: Dict[str, Any],
    req_started: float,
) -> None:
    pending = pending_to_dict(resolved, token, raw)
    pending["latency"] = latency
    pending["req_started"] = req_started
    context.user_data["pending_title"] = pending
    await update.message.reply_text(
        _title_confirmation_text(pending, resolved),
        parse_mode="Markdown",
        reply_markup=_title_confirmation_keyboard(token, pending),
    )


async def _send_episode_preview(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    identity: Dict[str, Any],
    subtitle_path: Optional[Path],
    existing_translations: Optional[Path],
    latency: Dict[str, Any],
) -> None:
    """Deliver the Russian first screen directly from the requested subtitle."""
    from download_subtitles import get_translations_episode_dir, get_translations_movie_dir
    from learner_preview import get_learner_preview

    is_movie = identity["media_type"] == "movie"
    title = identity.get("movie_name" if is_movie else "series_name") or identity["canonical_title"]
    season = int(identity.get("season") or 1) if not is_movie else 0
    episode = int(identity.get("episode") or 1) if not is_movie else 0
    year = int(identity.get("year") or 0)
    if is_movie:
        directory = get_translations_movie_dir(TRANSLATIONS_BASE, title, year)
    else:
        directory = get_translations_episode_dir(TRANSLATIONS_BASE, title, season, episode)

    await _update_pipeline_status(update, context, "Подбираю слова и выражения из реплик…")
    if subtitle_path is None:
        started = time.perf_counter()
        if is_movie:
            download = asyncio.to_thread(_do_download_movie, title, year, imdb_id=identity.get("imdb_id"))
        else:
            download = asyncio.to_thread(_do_download, title, season, episode)
        subtitle_path = await asyncio.wait_for(download, timeout=600)
        latency["phase_timings_ms"]["download_subtitle"] = _ms_since(started)

    latency["branch"] = "learner_preview"
    rows = []
    if subtitle_path:
        started = time.perf_counter()
        rows = await asyncio.to_thread(
            get_learner_preview, subtitle_path, directory, is_tv_episode=identity["media_type"] == "tv"
        )
        latency["phase_timings_ms"]["learner_preview"] = _ms_since(started)

    if not rows and existing_translations:
        # Legacy CSVs can hold English definitions in a column named translation_ru.
        b1, b2 = _load_b_level_pairs(existing_translations)
        previous = b1 + b2 + _load_translations_list(existing_translations)
        seen = set()
        for word, gloss, quote in _attach_subtitle_examples(previous, subtitle_path):
            if quote and _CYRILLIC_RE.search(gloss) and word.casefold() not in seen:
                seen.add(word.casefold())
                rows.append((word, gloss, quote))
                if len(rows) == 8:
                    break
        if rows:
            latency["branch"] = "learner_preview_cached_words"

    _clear_pipeline_status(context)
    context.user_data.pop("last_episode_dir", None)
    context.user_data.pop("word_list_anchor", None)
    context.user_data["last_translations_dir"] = str((existing_translations or directory).resolve())
    context.user_data["last_series_name"] = title
    if subtitle_path:
        context.user_data["preview_catalog_request"] = {
            "identity": identity, "subtitle_path": str(subtitle_path.resolve())
        }
    keyboard = keyboard_loaded(context) if subtitle_path or existing_translations else keyboard_discovery(context)
    latency["shown_count"] = len(rows)
    if not rows:
        latency["status"] = "failed"
        latency["error"] = "preview_unavailable" if subtitle_path else "subtitle_download_failed"
        message = (
            "Сейчас не удалось собрать подборку. Выберите другой список ниже или отправьте название ещё раз."
            if subtitle_path or existing_translations else
            "Не удалось получить субтитры. Проверьте название и номер серии и попробуйте ещё раз."
        )
        await _reply_bot_message(update, text=message, reply_markup=keyboard)
        return

    view = {
        "kind": "learner_preview", "series_name": title, "season": season, "episode": episode,
        "is_movie": is_movie, "year": year, "rows": rows,
        "catalog_fallback": latency["branch"] == "learner_preview_cached_words",
    }
    uid = _safe_user_id(update)
    saved = _get_user_dictionary(uid).keys() if uid is not None else ()
    text = _render_word_view_text(view, saved, bot_username=_bot_username_from_context(context))
    sent = await _reply_bot_message(update, text=text, reply_markup=keyboard)
    if sent is not None and hasattr(sent, "message_id") and hasattr(sent, "chat_id"):
        _persist_word_list_anchor(context, chat_id=int(sent.chat_id), message_id=int(sent.message_id), view=view)
    latency["status"] = "success"


async def _run_movie_pipeline(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    identity: Dict[str, Any],
    latency: Dict[str, Any],
    req_started: float,
) -> None:
    movie_name = str(identity.get("movie_name") or identity.get("canonical_title") or "Unknown")
    year = int(identity.get("year") or 0)
    imdb_id = identity.get("imdb_id")
    latency["identity"] = {"movie_name": movie_name, "year": year, "imdb_id": imdb_id}
    label = _movie_label(movie_name, year)
    loop = asyncio.get_running_loop()
    timeout = 600.0

    try:
        phase_started = time.perf_counter()
        episode_dir, translations_dir, subtitle_path = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: _find_existing_movie(movie_name, year),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["find_existing"] = _ms_since(phase_started)

        context.user_data.pop("preview_catalog_request", None)
        _use_telegram_language(update, context)
        if _get_user_translation_mode(context) == "russian":
            await _send_episode_preview(
                update, context, {**identity, "media_type": "movie"}, subtitle_path, translations_dir, latency
            )
            return

        if translations_dir is not None:
            latency["branch"] = "cache_hit_translations"
            await _update_pipeline_status(update, context, 
                f"🎬 Processing: {label}\n"
                f"✅ Found existing translations.\n\n"
                f"📁 Saved to: `{translations_dir.relative_to(BASE_DIR)}/`",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            await _send_translations_list(
                update,
                context,
                translations_dir,
                movie_name,
                0,
                0,
                is_movie=True,
                year=year,
                latency_ms=_ms_since(req_started),
            )
            _persist_loaded_title_context(
                context,
                translations_dir=translations_dir,
                series_name=movie_name,
                episode_dir=episode_dir,
            )
            latency["status"] = "success"
            return

        if episode_dir is not None:
            latency["branch"] = "tier_exists_translate_only"
            await _update_pipeline_status(update, context, 
                f"🎬 Processing: {label}\n"
                f"✅ Found existing hard words list.\n\n"
                "⏳ Translating words…",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            if subtitle_path is None:
                await _update_pipeline_status(update, context, 
                    f"🎬 Processing: {label}\n"
                    "⏳ Subtitle file missing, downloading…",
                    parse_mode="Markdown",
                    reply_markup=keyboard_discovery(context),
                )
                phase_started = time.perf_counter()
                subtitle_path = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        lambda m=movie_name, y=year, imdb=imdb_id: _do_download_movie(
                            m, y, imdb_id=imdb
                        ),
                    ),
                    timeout=timeout,
                )
                latency["phase_timings_ms"]["download_subtitle"] = _ms_since(phase_started)
                if not subtitle_path:
                    await _update_pipeline_status(update, context, 
                        f"❌ **Subtitle download failed** for {label}.\n\n"
                        "Possible causes: wrong movie name, or subtitle not on OpenSubtitles.",
                        parse_mode="Markdown",
                        reply_markup=keyboard_discovery(context),
                    )
                    latency["status"] = "failed"
                    latency["error"] = "subtitle_download_failed"
                    return
            phase_started = time.perf_counter()
            ok, out_dir, trans_err, translator_metrics = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: _do_translate(
                        episode_dir,
                        subtitle_path,
                        translation_mode=_get_user_translation_mode(context),
                    ),
                ),
                timeout=timeout,
            )
            latency["phase_timings_ms"]["translate"] = _ms_since(phase_started)
            latency["translator_metrics"] = translator_metrics
            if not ok or not out_dir:
                reason = (trans_err or "Translation failed.").strip()
                await _update_pipeline_status(update, context, 
                    f"❌ **Translation failed.**\n\n{_md1(reason)}",
                    parse_mode="Markdown",
                    reply_markup=keyboard_discovery(context),
                )
                latency["status"] = "failed"
                latency["error"] = reason
                return
            await _update_pipeline_status(
                update,
                context,
                f"✅ {label}\n\n⏳ Sending word list…",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            await _send_translations_list(
                update,
                context,
                out_dir,
                movie_name,
                0,
                0,
                is_movie=True,
                year=year,
                latency_ms=_ms_since(req_started),
            )
            _persist_loaded_title_context(
                context,
                translations_dir=out_dir,
                series_name=movie_name,
                episode_dir=episode_dir,
            )
            latency["status"] = "success"
            return

        latency["branch"] = "full_pipeline"
        await _update_pipeline_status(update, context, 
            f"🎬 Processing: {label}\n\n"
            "⏳ Downloading subtitle…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        subtitle_path = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda m=movie_name, y=year, imdb=imdb_id: _do_download_movie(m, y, imdb_id=imdb),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["download_subtitle"] = _ms_since(phase_started)
        if not subtitle_path:
            await _update_pipeline_status(update, context, 
                f"❌ **Subtitle download failed** for {label}.\n\n"
                "Possible causes: wrong movie name, or subtitle not on OpenSubtitles.",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = "subtitle_download_failed"
            return

        await _update_pipeline_status(update, context, 
            f"🎬 Processing: {label}\n"
            f"✅ Subtitle downloaded.\n\n"
            "⏳ Building the hard-word list from the subtitle…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        episode_dir, analyze_metrics, subtitle_raw_handoff = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda sp=subtitle_path, mn=movie_name, y=year: _do_analyze_movie(sp, mn, y),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["analyze_subtitle"] = _ms_since(phase_started)
        latency["analyze_metrics"] = analyze_metrics
        if not episode_dir:
            await _update_pipeline_status(update, context, 
                "❌ **Hard-word list build failed** (could not read the subtitle).\n\n"
                "The file may be invalid or empty.",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = "tier_list_build_failed"
            return

        await _update_pipeline_status(update, context, 
            f"🎬 Processing: {label}\n"
            f"✅ C-level list ready.\n\n"
            "⏳ Translating words…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        ok, out_dir, trans_err, translator_metrics = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda ed=episode_dir, sp=subtitle_path, raw=subtitle_raw_handoff: _do_translate(
                    ed,
                    sp,
                    subtitle_raw=raw,
                    translation_mode=_get_user_translation_mode(context),
                ),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["translate"] = _ms_since(phase_started)
        latency["translator_metrics"] = translator_metrics
        if not ok or not out_dir:
            reason = (trans_err or "Translation failed.").strip()
            await _update_pipeline_status(update, context, 
                f"❌ **Translation failed.**\n\n{_md1(reason)}",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = reason
            return

        await _update_pipeline_status(
            update,
            context,
            f"✅ {label}\n\n⏳ Sending word list…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        await _send_translations_list(
            update,
            context,
            out_dir,
            movie_name,
            0,
            0,
            is_movie=True,
            year=year,
            latency_ms=_ms_since(req_started),
        )
        _persist_loaded_title_context(
            context,
            translations_dir=out_dir,
            series_name=movie_name,
            episode_dir=episode_dir,
        )
        latency["status"] = "success"

    except asyncio.TimeoutError:
        await _update_pipeline_status(update, context, 
            "❌ **Request timed out** (download/analysis/translation took too long).",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        latency["status"] = "timeout"
        latency["error"] = "request_timeout"
    except Exception as e:
        await _update_pipeline_status(update, context, 
            f"❌ **Error:** {_md1(str(e)[:150])}",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        latency["status"] = "failed"
        latency["error"] = str(e)[:200]
    finally:
        latency["finished_at"] = datetime.now().isoformat()
        latency["timings_ms"]["total_e2e_ms"] = _ms_since(req_started)
        await _write_latency_async(latency)
        _monitoring_record_pipeline_finish(update, latency)


async def _run_series_pipeline(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    identity: Dict[str, Any],
    latency: Dict[str, Any],
    req_started: float,
) -> None:
    series_name = str(identity.get("series_name") or identity.get("canonical_title") or "Unknown")
    season = int(identity.get("season") or 1)
    episode = int(identity.get("episode") or 1)
    latency["identity"] = {
        "series_name": series_name,
        "season": season,
        "episode": episode,
    }
    loop = asyncio.get_running_loop()
    timeout = 600.0

    try:
        phase_started = time.perf_counter()
        episode_dir, translations_dir, subtitle_path = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda sn=series_name, s=season, e=episode: _find_existing(sn, s, e),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["find_existing"] = _ms_since(phase_started)

        context.user_data.pop("preview_catalog_request", None)
        _use_telegram_language(update, context)
        if _get_user_translation_mode(context) == "russian":
            await _send_episode_preview(
                update, context, {**identity, "media_type": "tv"}, subtitle_path, translations_dir, latency
            )
            return

        if translations_dir is not None:
            latency["branch"] = "cache_hit_translations"
            await _update_pipeline_status(update, context, 
                f"🔍 Processing: *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n"
                f"✅ Found existing translations.\n\n"
                f"📁 Saved to: `{translations_dir.relative_to(BASE_DIR)}/`",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            await _send_translations_list(
                update,
                context,
                translations_dir,
                series_name,
                season,
                episode,
                latency_ms=_ms_since(req_started),
            )
            _persist_loaded_title_context(
                context,
                translations_dir=translations_dir,
                series_name=series_name,
                episode_dir=episode_dir,
            )
            latency["status"] = "success"
            return

        if episode_dir is not None:
            latency["branch"] = "tier_exists_translate_only"
            await _update_pipeline_status(update, context, 
                f"🔍 Processing: *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n"
                f"✅ Found existing hard words list.\n\n"
                "⏳ Translating words…",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            if subtitle_path is None:
                await _update_pipeline_status(update, context, 
                    f"🔍 Processing: *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n"
                    "⏳ Subtitle file missing, downloading…",
                    parse_mode="Markdown",
                    reply_markup=keyboard_discovery(context),
                )
                phase_started = time.perf_counter()
                subtitle_path = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        lambda sn=series_name, s=season, e=episode: _do_download(sn, s, e),
                    ),
                    timeout=timeout,
                )
                latency["phase_timings_ms"]["download_subtitle"] = _ms_since(phase_started)
                if not subtitle_path:
                    await _update_pipeline_status(update, context, 
                        f"❌ **Subtitle download failed** for *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}.\n\n"
                        "Possible causes: wrong series/episode name, or subtitle not on OpenSubtitles.",
                        parse_mode="Markdown",
                        reply_markup=keyboard_discovery(context),
                    )
                    latency["status"] = "failed"
                    latency["error"] = "subtitle_download_failed"
                    return
            phase_started = time.perf_counter()
            ok, out_dir, trans_err, translator_metrics = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda ed=episode_dir, sp=subtitle_path: _do_translate(
                        ed,
                        sp,
                        translation_mode=_get_user_translation_mode(context),
                    ),
                ),
                timeout=timeout,
            )
            latency["phase_timings_ms"]["translate"] = _ms_since(phase_started)
            latency["translator_metrics"] = translator_metrics
            if not ok or not out_dir:
                reason = (trans_err or "Translation failed.").strip()
                await _update_pipeline_status(update, context, 
                    f"❌ **Translation failed.**\n\n{_md1(reason)}\n\n💡 Use /next or **Next series** to try another title.",
                    parse_mode="Markdown",
                    reply_markup=keyboard_discovery(context),
                )
                latency["status"] = "failed"
                latency["error"] = reason
                return
            await _update_pipeline_status(
                update,
                context,
                f"✅ *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n\n"
                "⏳ Sending word list…",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            await _send_translations_list(
                update,
                context,
                out_dir,
                series_name,
                season,
                episode,
                latency_ms=_ms_since(req_started),
            )
            _persist_loaded_title_context(
                context,
                translations_dir=out_dir,
                series_name=series_name,
                episode_dir=episode_dir,
            )
            latency["status"] = "success"
            return

        latency["branch"] = "full_pipeline"
        await _update_pipeline_status(update, context, 
            f"🔍 Processing: *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n\n"
            "⏳ Downloading subtitle…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        subtitle_path = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda sn=series_name, s=season, e=episode: _do_download(sn, s, e),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["download_subtitle"] = _ms_since(phase_started)
        if not subtitle_path:
            await _update_pipeline_status(update, context, 
                f"❌ **Subtitle download failed** for *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}.\n\n"
                "Possible causes: wrong series/episode name, or subtitle not on OpenSubtitles.",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = "subtitle_download_failed"
            return

        await _update_pipeline_status(update, context, 
            f"🔍 Processing: *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n"
            f"✅ Subtitle downloaded.\n\n"
            "⏳ Building the hard-word list from the subtitle…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        episode_dir, analyze_metrics, subtitle_raw_handoff = await asyncio.wait_for(
            loop.run_in_executor(None, lambda sp=subtitle_path: _do_analyze(sp)),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["analyze_subtitle"] = _ms_since(phase_started)
        latency["analyze_metrics"] = analyze_metrics
        if not episode_dir:
            await _update_pipeline_status(update, context, 
                "❌ **Hard-word list build failed** (could not read the subtitle).\n\n"
                "The file may be invalid or empty.",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = "tier_list_build_failed"
            return

        await _update_pipeline_status(update, context, 
            f"🔍 Processing: *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n"
            f"✅ C-level list ready.\n\n"
            "⏳ Translating words…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        ok, out_dir, trans_err, translator_metrics = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda ed=episode_dir, sp=subtitle_path, raw=subtitle_raw_handoff: _do_translate(
                    ed,
                    sp,
                    subtitle_raw=raw,
                    translation_mode=_get_user_translation_mode(context),
                ),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["translate"] = _ms_since(phase_started)
        latency["translator_metrics"] = translator_metrics
        if not ok or not out_dir:
            reason = (trans_err or "Translation failed.").strip()
            await _update_pipeline_status(update, context, 
                f"❌ **Translation failed.**\n\n{_md1(reason)}",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = reason
            return

        await _update_pipeline_status(
            update,
            context,
            f"✅ *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}\n\n"
            "⏳ Sending word list…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        await _send_translations_list(
            update,
            context,
            out_dir,
            series_name,
            season,
            episode,
            latency_ms=_ms_since(req_started),
        )
        _persist_loaded_title_context(
            context,
            translations_dir=out_dir,
            series_name=series_name,
            episode_dir=episode_dir,
        )
        latency["status"] = "success"

    except asyncio.TimeoutError:
        await _update_pipeline_status(update, context, 
            "❌ **Request timed out** (download/analysis/translation took too long).",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        latency["status"] = "timeout"
        latency["error"] = "request_timeout"
    except Exception as e:
        await _update_pipeline_status(update, context, 
            f"❌ **Error:** {_md1(str(e)[:150])}",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        latency["status"] = "failed"
        latency["error"] = str(e)[:200]
    finally:
        latency["finished_at"] = datetime.now().isoformat()
        latency["timings_ms"]["total_e2e_ms"] = _ms_since(req_started)
        await _write_latency_async(latency)
        _monitoring_record_pipeline_finish(update, latency)


async def _run_youtube_pipeline(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    url: str,
    latency: Dict[str, Any],
    req_started: float,
) -> None:
    loop = asyncio.get_running_loop()
    timeout = 600.0

    try:
        latency["branch"] = "youtube_pipeline"
        await _update_pipeline_status(
            update,
            context,
            "▶️ Processing YouTube video\n\n⏳ Fetching captions…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        yt = await asyncio.wait_for(
            loop.run_in_executor(None, lambda: _do_download_youtube(url)),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["download_subtitle"] = _ms_since(phase_started)
        latency["identity"] = {
            "media_type": "youtube",
            "video_title": yt.video_title,
            "youtube_id": yt.video_id,
            "language": yt.language,
            "is_auto_generated": yt.is_auto_generated,
        }

        label = _youtube_label(yt.video_title)
        episode_dir, translations_dir, subtitle_path = _find_existing_youtube(
            yt.video_title, yt.video_id
        )
        subtitle_path = subtitle_path or yt.subtitle_path

        if translations_dir is not None:
            latency["branch"] = "cache_hit_translations"
            await _update_pipeline_status(
                update,
                context,
                f"▶️ Processing: {label}\n"
                f"✅ Found existing translations.\n\n"
                f"📁 Saved to: `{translations_dir.relative_to(BASE_DIR)}/`",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            await _send_translations_list(
                update,
                context,
                translations_dir,
                yt.video_title,
                0,
                0,
                latency_ms=_ms_since(req_started),
            )
            _persist_loaded_title_context(
                context,
                translations_dir=translations_dir,
                series_name=yt.video_title,
                episode_dir=episode_dir,
            )
            latency["status"] = "success"
            return

        if episode_dir is None:
            caption_kind = "auto captions" if yt.is_auto_generated else "captions"
            await _update_pipeline_status(
                update,
                context,
                f"▶️ Processing: {label}\n"
                f"✅ Downloaded {caption_kind} ({_md1(yt.language)}).\n\n"
                "⏳ Building the hard-word list from captions…",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            phase_started = time.perf_counter()
            episode_dir, analyze_metrics, subtitle_raw_handoff = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: _do_analyze_youtube(
                        yt.subtitle_path,
                        yt.video_title,
                        yt.video_id,
                        yt.webpage_url,
                    ),
                ),
                timeout=timeout,
            )
            latency["phase_timings_ms"]["analyze_subtitle"] = _ms_since(phase_started)
            latency["analyze_metrics"] = analyze_metrics
            if not episode_dir:
                await _update_pipeline_status(
                    update,
                    context,
                    "❌ **Hard-word list build failed** (could not read the captions).",
                    parse_mode="Markdown",
                    reply_markup=keyboard_discovery(context),
                )
                latency["status"] = "failed"
                latency["error"] = "tier_list_build_failed"
                return
        else:
            subtitle_raw_handoff = None
            latency["branch"] = "tier_exists_translate_only"

        await _update_pipeline_status(
            update,
            context,
            f"▶️ Processing: {label}\n"
            "✅ C-level list ready.\n\n"
            "⏳ Translating words…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        phase_started = time.perf_counter()
        ok, out_dir, trans_err, translator_metrics = await asyncio.wait_for(
            loop.run_in_executor(
                None,
                lambda: _do_translate(
                    episode_dir,
                    subtitle_path,
                    subtitle_raw=subtitle_raw_handoff,
                    translation_mode=_get_user_translation_mode(context),
                ),
            ),
            timeout=timeout,
        )
        latency["phase_timings_ms"]["translate"] = _ms_since(phase_started)
        latency["translator_metrics"] = translator_metrics
        if not ok or not out_dir:
            reason = (trans_err or "Translation failed.").strip()
            await _update_pipeline_status(
                update,
                context,
                f"❌ **Translation failed.**\n\n{_md1(reason)}",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = reason
            return

        await _update_pipeline_status(
            update,
            context,
            f"✅ {label}\n\n⏳ Sending word list…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        await _send_translations_list(
            update,
            context,
            out_dir,
            yt.video_title,
            0,
            0,
            latency_ms=_ms_since(req_started),
        )
        _persist_loaded_title_context(
            context,
            translations_dir=out_dir,
            series_name=yt.video_title,
            episode_dir=episode_dir,
        )
        latency["status"] = "success"

    except asyncio.TimeoutError:
        await _update_pipeline_status(
            update,
            context,
            "❌ **Request timed out** (caption download/analysis/translation took too long).",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        latency["status"] = "timeout"
        latency["error"] = "request_timeout"
    except Exception as e:
        await _update_pipeline_status(
            update,
            context,
            f"❌ **YouTube captions failed:** {_md1(str(e)[:180])}",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        latency["status"] = "failed"
        latency["error"] = str(e)[:200]
    finally:
        latency["finished_at"] = datetime.now().isoformat()
        latency["timings_ms"]["total_e2e_ms"] = _ms_since(req_started)
        await _write_latency_async(latency)
        _monitoring_record_pipeline_finish(update, latency)


def _do_analyze_movie(
    subtitle_path: Path, movie_name: str, year: int
) -> Tuple[Optional[Path], Dict[str, int], Optional[str]]:
    """Run tier pipeline for movie. Returns (episode_dir_or_none, analyze_metrics, subtitle_raw_for_translate)."""
    from subtitle_analyzer import run_pipeline

    analyze_metrics: Dict[str, int] = {}
    handoff: Dict[str, Any] = {}
    oa_key = resolve_openai_api_key() or None
    episode_dir = run_pipeline(
        subtitle_path=subtitle_path,
        base_dir=BASE_DIR,
        tierlist_base_dir=TIERLIST_BASE,
        max_english_freq=20_000_000,
        openai_api_key=oa_key,
        is_movie=True,
        series_name=movie_name,
        year=year if year > 0 else None,
        metrics_out=analyze_metrics,
        handoff_out=handoff,
        skip_if_outputs_fresh=True,
    )
    if not episode_dir or not (episode_dir / "tier_1_hard_usable_words.csv").exists():
        return None, analyze_metrics, None
    raw = handoff.get("subtitle_raw")
    return episode_dir, analyze_metrics, raw if isinstance(raw, str) else None


def _do_analyze_youtube(
    subtitle_path: Path,
    video_title: str,
    video_id: str,
    source_url: str,
) -> Tuple[Optional[Path], Dict[str, int], Optional[str]]:
    """Run tier pipeline for YouTube captions."""
    from subtitle_analyzer import run_pipeline

    analyze_metrics: Dict[str, int] = {}
    handoff: Dict[str, Any] = {}
    oa_key = resolve_openai_api_key() or None
    episode_dir = run_pipeline(
        subtitle_path=subtitle_path,
        base_dir=BASE_DIR,
        tierlist_base_dir=TIERLIST_BASE,
        max_english_freq=20_000_000,
        openai_api_key=oa_key,
        is_youtube=True,
        series_name=video_title,
        youtube_id=video_id,
        source_url=source_url,
        metrics_out=analyze_metrics,
        handoff_out=handoff,
        skip_if_outputs_fresh=True,
    )
    if not episode_dir or not (episode_dir / "tier_1_hard_usable_words.csv").exists():
        return None, analyze_metrics, None
    raw = handoff.get("subtitle_raw")
    return episode_dir, analyze_metrics, raw if isinstance(raw, str) else None


def _do_translate(
    episode_dir: Path,
    subtitle_path: Optional[Path],
    subtitle_raw: Optional[str] = None,
    translation_overwrite: bool = False,
    *,
    tier_ids: Optional[Collection[str]] = None,
    translation_mode: TranslationMode = DEFAULT_TRANSLATION_MODE,
) -> Tuple[bool, Optional[Path], Optional[str], Optional[Dict[str, Any]]]:
    """Translate selected tiers and save to translations/. Returns (success, out_dir, error_reason, metrics).

    tier_ids None: frequent lists only (tier_1, B1, B2). Pass explicit ids for on-demand rare tiers.
    """
    from download_subtitles import (
        get_translations_episode_dir,
        get_translations_movie_dir,
        get_translations_youtube_dir,
    )
    from translate_tier_translations import FREQUENT_TRANSLATION_TIER_IDS, run as run_translate

    metrics: Dict[str, Any] = {}
    tiers = FREQUENT_TRANSLATION_TIER_IDS if tier_ids is None else tier_ids
    oa_key = resolve_openai_api_key() or None
    ok, err = run_translate(
        episode_dir=episode_dir,
        subtitle_path=subtitle_path,
        api_key=oa_key,
        translations_base=TRANSLATIONS_BASE,
        subtitle_base=SUBTITLE_BASE,
        metrics_out=metrics,
        subtitle_raw=subtitle_raw,
        translation_overwrite=translation_overwrite,
        tier_ids=tiers,
        translation_mode=translation_mode,
    )
    if not ok:
        return False, None, err or "Translation failed.", metrics
    info = episode_dir / "episode_info.json"
    series_name = "Unknown"
    season_num = episode_num = 1
    is_movie = False
    is_youtube = False
    youtube_id = ""
    year = 0
    if info.exists():
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
            series_name = data.get("series") or series_name
            season_num = int(data.get("season_number", 1))
            episode_num = int(data.get("episode_number", 1))
            is_movie = bool(data.get("is_movie", False))
            is_youtube = bool(data.get("is_youtube", False))
            youtube_id = str(data.get("youtube_id") or "")
            year = int(data.get("year", 0))
        except Exception:
            pass
    if is_youtube:
        out_dir = get_translations_youtube_dir(
            TRANSLATIONS_BASE,
            series_name,
            youtube_id,
        )
    elif is_movie:
        out_dir = get_translations_movie_dir(TRANSLATIONS_BASE, series_name, year)
    else:
        out_dir = get_translations_episode_dir(
            TRANSLATIONS_BASE, series_name, season_num, episode_num
        )
    return True, out_dir, None, metrics


async def _handle_message_movie(
    update: Update, context: ContextTypes.DEFAULT_TYPE, raw: str
) -> None:
    """Handle movie search flow: parse, resolve title, confirm if needed, then pipeline."""
    _monitoring_record_pipeline_start(update, mode="movie", raw_input=raw)
    context.user_data.pop("pending_title", None)
    _clear_pipeline_status(context)
    req_started = time.perf_counter()
    latency = _new_latency(raw, "movie")
    phase_started = time.perf_counter()
    movie_name, year = _parse_movie_input(raw)
    latency["phase_timings_ms"]["parse_input"] = _ms_since(phase_started)

    label = _movie_label(movie_name, year)
    await _update_pipeline_status(update, context, 
        f"🎬 Processing request for: {label}\n\n"
        "⏳ Resolving title…",
        parse_mode="Markdown",
        reply_markup=keyboard_discovery(context),
    )

    phase_started = time.perf_counter()
    resolved = await resolve_input_async(
        raw, mode="movie", movie_name=movie_name, year=year
    )
    latency["phase_timings_ms"]["resolve_title"] = _ms_since(phase_started)
    latency["title_resolution"] = {
        "confidence": resolved.confidence,
        "issue": resolved.issue,
        "canonical_title": resolved.canonical_title,
        "year": resolved.year,
    }

    if resolved.confidence == "high":
        identity = _identity_from_resolved(resolved)
        await _update_pipeline_status(update, context, 
            f"🎬 Processing: {_movie_label(identity['movie_name'], identity['year'])}\n\n"
            "⏳ Looking for a saved word list or translations…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        await _run_movie_pipeline(update, context, identity, latency, req_started)
        return

    token = new_pending_token()
    await _send_title_confirmation(update, context, resolved, token, raw, latency, req_started)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        await _update_pipeline_status(update, context, 
            "❌ Please send a TV series or movie title.",
            reply_markup=keyboard_discovery(context),
        )
        return

    raw = update.message.text.strip()
    if raw == "\\monitoring":
        await monitoring(update, context)
        return
    _monitoring_record_event(
        update,
        "message",
        "text",
        details={"input": _monitoring_trim(raw, 120)},
    )
    if _is_show_my_words_text(raw):
        await show_my_words(update, context)
        return
    req_started = time.perf_counter()
    latency = _new_latency(raw, "series")
    if len(raw) < 2:
        await _update_pipeline_status(update, context, 
            "❌ Name too short. Try e.g. _Fallout_, _Inception_, _Game of Thrones_.",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        latency["status"] = "failed"
        latency["error"] = "name_too_short"
        latency["finished_at"] = datetime.now().isoformat()
        latency["timings_ms"]["total_e2e_ms"] = _ms_since(req_started)
        _write_latency(latency)
        return

    mode = context.user_data.get("mode", "series")
    from youtube_subtitles import is_youtube_url

    if mode == "youtube" or is_youtube_url(raw):
        if not is_youtube_url(raw):
            await _update_pipeline_status(update, context,
                "❌ Please send a valid YouTube link.",
                parse_mode="Markdown",
                reply_markup=keyboard_discovery(context),
            )
            latency["status"] = "failed"
            latency["error"] = "invalid_youtube_url"
            latency["finished_at"] = datetime.now().isoformat()
            latency["timings_ms"]["total_e2e_ms"] = _ms_since(req_started)
            _write_latency(latency)
            return
        _monitoring_record_pipeline_start(update, mode="youtube", raw_input=raw)
        context.user_data.pop("pending_title", None)
        _clear_pipeline_status(context)
        latency["mode"] = "youtube"
        await _run_youtube_pipeline(update, context, raw, latency, req_started)
        return

    if mode == "movie":
        await _handle_message_movie(update, context, raw)
        return

    if detect_media_intent(raw, mode) == "movie":
        await _handle_message_movie(update, context, raw)
        return

    _monitoring_record_pipeline_start(update, mode="series", raw_input=raw)
    context.user_data.pop("pending_title", None)
    _clear_pipeline_status(context)
    phase_started = time.perf_counter()
    series_name, season, episode = _parse_series_input(raw)
    latency["phase_timings_ms"]["parse_input"] = _ms_since(phase_started)
    latency["identity"] = {
        "series_name": series_name,
        "season": season,
        "episode": episode,
    }
    await _update_pipeline_status(update, context, 
        f"🔍 Processing request for: *{_md1(raw)}*\n\n"
        "⏳ Resolving title…",
        parse_mode="Markdown",
        reply_markup=keyboard_discovery(context),
    )

    if _simple_parse_likely_failed(raw, series_name, season, episode):
        phase_started = time.perf_counter()
        chatgpt_result = await _normalize_with_chatgpt(raw)
        latency["phase_timings_ms"]["normalize_input"] = _ms_since(phase_started)
        if chatgpt_result is not None:
            series_name, season, episode = chatgpt_result
            latency["identity"] = {
                "series_name": series_name,
                "season": season,
                "episode": episode,
            }

    phase_started = time.perf_counter()
    resolved = await resolve_input_async(
        raw,
        mode="series",
        series_name=series_name,
        season=season,
        episode=episode,
    )
    latency["phase_timings_ms"]["resolve_title"] = _ms_since(phase_started)
    latency["title_resolution"] = {
        "confidence": resolved.confidence,
        "issue": resolved.issue,
        "canonical_title": resolved.canonical_title,
        "season": resolved.season,
        "episode": resolved.episode,
    }

    if resolved.confidence == "high":
        identity = _identity_from_resolved(resolved)
        await _update_pipeline_status(update, context, 
            f"🔍 Processing: *{_md1(identity['series_name'])}*"
            f"{_tv_episode_suffix(identity['series_name'], identity['season'], identity['episode'])}\n\n"
            "⏳ Looking for a saved word list or translations…",
            parse_mode="Markdown",
            reply_markup=keyboard_discovery(context),
        )
        await _run_series_pipeline(update, context, identity, latency, req_started)
        return

    token = new_pending_token()
    await _send_title_confirmation(update, context, resolved, token, raw, latency, req_started)


def _load_translation_pairs_csv(csv_path: Path) -> List[Tuple[str, str, str]]:
    """Load word → translation_ru (+ optional example_en) from a translations CSV."""
    if not csv_path.exists():
        return []
    out: List[Tuple[str, str, str]] = []
    empty_values = {"", "—", "n/a", "na", "[translation failed]"}
    try:
        with open(csv_path, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                w = (row.get("word") or "").strip()
                t = (row.get("translation_ru") or "").strip()
                if not w:
                    continue
                t_lower = t.lower()
                if t_lower in empty_values or not t:
                    continue
                ex = (row.get("example_en") or "").strip()
                out.append((w, t, ex))
    except Exception:
        pass
    return out


def _attach_subtitle_examples(
    rows: List[Tuple[str, str, str]],
    subtitle_path: Optional[Path],
) -> List[Tuple[str, str, str]]:
    """Attach one subtitle dialogue line per word when an .srt is available."""
    if not rows or subtitle_path is None or not subtitle_path.is_file():
        return rows
    from subtitle_text_utils import extract_word_examples_from_srt_path

    words = [w for w, _t, _ex in rows]
    ex_map = extract_word_examples_from_srt_path(subtitle_path, words, max_per_word=1)
    filled: List[Tuple[str, str, str]] = []
    for w, t, ex in rows:
        lines = ex_map.get(w, [])
        if lines:
            filled.append((w, t, lines[0]))
        elif ex and ex.upper() != "N/A":
            filled.append((w, t, ex))
        else:
            filled.append((w, t, ""))
    return filled


def _fill_missing_word_examples(
    rows: List[Tuple[str, str, str]],
    subtitle_path: Optional[Path],
) -> List[Tuple[str, str, str]]:
    """Back-compat alias: always prefer subtitle examples when possible."""
    return _attach_subtitle_examples(rows, subtitle_path)


def _word_list_example_suffix(example: str, *, max_len: int = 180) -> str:
    """Italic example line under a word entry (same style as phrasal verbs)."""
    ex = (example or "").strip()
    if not ex or ex.upper() == "N/A":
        return ""
    short = ex[:max_len] + ("…" if len(ex) > max_len else "")
    return f"\n   _{short}_"


def _word_list_dictionary_hint() -> str:
    """Footer shown under clickable word lists (deep-link save to personal dictionary)."""
    return (
        "\n\n_💡 Tap a **word** in the list to add it to your personal dictionary "
        "(tap again to remove). Saved words show 📚 — open **My dictionary** anytime._"
    )


def _format_my_words_list(
    rows: List[Tuple[str, str, str]],
    *,
    saved_keys: Optional[Collection[str]] = None,
    word_tokens: Optional[Dict[str, str]] = None,
    bot_username: str = "",
) -> str:
    """Format personal dictionary list with clickable words (tap to remove)."""
    if not rows:
        return (
            "📚 *My words*\n\n"
            "_Your personal dictionary is empty._\n\n"
            "_Add words by tapping them in a translation list._"
        )
    saved = set(saved_keys or [])
    tokens = word_tokens or {}
    lines = [
        _format_word_entry_line(
            i,
            w,
            t,
            ex,
            is_saved=_dict_entry_key(w, t) in saved,
            word_link=_deep_link_for_word_token(
                bot_username, tokens.get(_dict_entry_key(w, t))
            ),
        )
        for i, (w, t, ex) in enumerate(rows, 1)
    ]
    header = f"📚 *My words*\n\n📊 *Saved words: {len(rows)}*\n\n"
    return header + "\n".join(lines) + _word_list_dictionary_hint()


def _format_word_entry_line(
    index: int,
    word: str,
    translation: str,
    example: str = "",
    *,
    is_saved: bool = False,
    word_link: Optional[str] = None,
) -> str:
    shown_word = f"{word} 📚" if is_saved else word
    if word_link:
        word_part = f"[{_md1(shown_word)}]({word_link})"
    else:
        word_part = f"*{_md1(shown_word)}*"
    line = f"{index}. {word_part} → {_md1(translation)}"
    line += _word_list_example_suffix(example)
    return line


def _load_translations_list(translations_dir: Path) -> List[Tuple[str, str]]:
    """Load word → translation from tier_1_translations.csv."""
    return _load_translation_pairs_csv(translations_dir / "tier_1_translations.csv")


def _load_b_level_pairs(
    translations_dir: Path,
) -> Tuple[List[Tuple[str, str]], List[Tuple[str, str]]]:
    """B-level translation pairs loaded from internal B-tier CSVs."""
    b1 = _load_translation_pairs_csv(translations_dir / "tier_b1_translations.csv")
    b2 = _load_translation_pairs_csv(translations_dir / "tier_b2_translations.csv")
    return b1, b2


def _format_b_level_list(
    series_name: str,
    season: int,
    episode: int,
    b1: List[Tuple[str, str, str]],
    b2: List[Tuple[str, str, str]],
    *,
    is_movie: bool = False,
    year: int = 0,
    max_lines_per_band: int = 40,
    saved_keys: Optional[Collection[str]] = None,
    word_tokens: Optional[Dict[str, str]] = None,
    bot_username: str = "",
) -> str:
    """Format a single B-level list; truncates with '… and N more'."""
    if is_movie:
        title = f"🎬 *{_md1(series_name)}*" + (f" ({year})" if year else "")
    else:
        title = f"📺 *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}"
    merged: List[Tuple[str, str, str]] = []
    seen = set()
    for w, t, ex in [*b1, *b2]:
        key = (w.strip().lower(), t.strip().lower())
        if key in seen:
            continue
        seen.add(key)
        merged.append((w, t, ex))
    n = len(merged)
    header = f"📗 *Frequent B-level words* — {title}\n\n📊 *B-level words: {n}*\n\n"
    if not merged:
        return header + "_No words._"
    show = merged[:max_lines_per_band]
    saved = set(saved_keys or [])
    tokens = word_tokens or {}
    lines = [
        _format_word_entry_line(
            i,
            w,
            t,
            ex,
            is_saved=_dict_entry_key(w, t) in saved,
            word_link=_deep_link_for_word_token(
                bot_username, tokens.get(_dict_entry_key(w, t))
            ),
        )
        for i, (w, t, ex) in enumerate(show, 1)
    ]
    body = "\n".join(lines)
    if n > max_lines_per_band:
        body += f"\n\n… and {n - max_lines_per_band} more."
    return header + body + _word_list_dictionary_hint()


def _format_word_list(
    series_name: str,
    season: int,
    episode: int,
    pairs: List[Tuple[str, str, str]],
    max_lines: int = 25,
    *,
    is_movie: bool = False,
    year: int = 0,
    saved_keys: Optional[Collection[str]] = None,
    word_tokens: Optional[Dict[str, str]] = None,
    bot_username: str = "",
) -> str:
    """Format header + numbered word list. If pairs > max_lines, show first max_lines and '... and N more'."""
    n = len(pairs)
    if is_movie:
        title = f"🎬 *{_md1(series_name)}*" + (f" ({year})" if year else "")
    else:
        title = f"📺 *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}"
    header = f"📗 *Frequent C-level words* — {title}\n\n📊 *C-level words: {n}*\n\n"
    if not pairs:
        return header + "_No words._"
    show = pairs[:max_lines]
    saved = set(saved_keys or [])
    tokens = word_tokens or {}
    lines = [
        _format_word_entry_line(
            i,
            w,
            t,
            ex,
            is_saved=_dict_entry_key(w, t) in saved,
            word_link=_deep_link_for_word_token(
                bot_username, tokens.get(_dict_entry_key(w, t))
            ),
        )
        for i, (w, t, ex) in enumerate(show, 1)
    ]
    body = "\n".join(lines)
    if n > max_lines:
        body += f"\n\n… and {n - max_lines} more words."
    return header + body + _word_list_dictionary_hint()


def _format_rare_in_series_full_list(
    series_name: str,
    season: int,
    episode: int,
    pairs: List[Tuple[str, str, str]],
    *,
    is_movie: bool = False,
    year: int = 0,
    band: str = "c",
    count_label: Optional[str] = None,
    saved_keys: Optional[Collection[str]] = None,
    word_tokens: Optional[Dict[str, str]] = None,
    bot_username: str = "",
) -> str:
    """Full numbered list for rare-in-series translations (C-level vs B-level band)."""
    n = len(pairs)
    list_label = "Rare C-level words" if band == "c" else "Rare B-level words"
    if is_movie:
        title = f"🎬 *{_md1(series_name)}*" + (f" ({year})" if year else "")
    else:
        title = f"📺 *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}"
    header = f"📉 *{list_label}* — {title}\n\n📊 *{count_label or f'{n} words'}*\n\n"
    if not pairs:
        return header + "_No words._"
    saved = set(saved_keys or [])
    tokens = word_tokens or {}
    lines = [
        _format_word_entry_line(
            i,
            w,
            t,
            ex,
            is_saved=_dict_entry_key(w, t) in saved,
            word_link=_deep_link_for_word_token(
                bot_username, tokens.get(_dict_entry_key(w, t))
            ),
        )
        for i, (w, t, ex) in enumerate(pairs, 1)
    ]
    return header + "\n".join(lines) + _word_list_dictionary_hint()


def _split_message_chunks(text: str, max_len: int = 4096) -> List[str]:
    """Split text into chunks of at most max_len, breaking at newlines."""
    if len(text) <= max_len:
        return [text] if text else []
    chunks = []
    start = 0
    while start < len(text):
        end = start + max_len
        if end >= len(text):
            chunks.append(text[start:])
            break
        # Break at last newline in this range
        segment = text[start:end]
        last_nl = segment.rfind("\n")
        if last_nl != -1:
            end = start + last_nl + 1
        chunks.append(text[start:end])
        start = end
    return chunks


def _chat_message(update: Update, *, query=None):
    """Message object to reply on — callback queries use the message that held the button."""
    return query.message if query else update.message


_PIPELINE_STATUS_KEY = "pipeline_status"


def _clear_pipeline_status(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(_PIPELINE_STATUS_KEY, None)


def _seed_pipeline_status(
    context: ContextTypes.DEFAULT_TYPE, chat_id: Any, message_id: Any
) -> None:
    try:
        context.user_data[_PIPELINE_STATUS_KEY] = {
            "chat_id": int(chat_id),
            "message_id": int(message_id),
        }
    except (TypeError, ValueError):
        pass


async def _update_pipeline_status(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: str = "Markdown",
) -> None:
    """Create or edit the single in-flight status message (download / translate progress)."""
    msg = update.message
    if msg is None:
        return
    kb = reply_markup if reply_markup is not None else keyboard_discovery(context)
    anchor = context.user_data.get(_PIPELINE_STATUS_KEY)
    chat_id = msg.chat_id

    if anchor and anchor.get("chat_id") == chat_id and anchor.get("message_id"):
        try:
            await context.bot.edit_message_text(
                chat_id=int(anchor["chat_id"]),
                message_id=int(anchor["message_id"]),
                text=text,
                parse_mode=parse_mode,
                reply_markup=kb,
            )
            return
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return

    try:
        sent = await msg.reply_text(text, parse_mode=parse_mode, reply_markup=kb)
    except BadRequest:
        if parse_mode is None:
            raise
        sent = await msg.reply_text(text, parse_mode=None, reply_markup=kb)
    if sent is not None:
        _seed_pipeline_status(context, getattr(sent, "chat_id", None), getattr(sent, "message_id", None))


async def _reply_bot_message(
    update: Update,
    *,
    query=None,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: str = "Markdown",
) -> Any:
    """Send bot text as a new chat message (append to history, never edit prior messages)."""
    msg = _chat_message(update, query=query)
    try:
        return await msg.reply_text(text, parse_mode=parse_mode, reply_markup=reply_markup)
    except BadRequest:
        if parse_mode is None:
            raise
    return await msg.reply_text(text, parse_mode=None, reply_markup=reply_markup)


async def _reply_bot_chunks(
    update: Update,
    *,
    query=None,
    chunks: List[str],
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: str = "Markdown",
) -> None:
    """Send chunked bot text as new messages; keyboard on the last chunk only."""
    if not chunks:
        return
    msg = _chat_message(update, query=query)
    last = len(chunks) - 1
    for i, part in enumerate(chunks):
        markup = reply_markup if i == last else None
        try:
            await msg.reply_text(part, parse_mode=parse_mode, reply_markup=markup)
        except BadRequest:
            if parse_mode is None:
                raise
            await msg.reply_text(part, parse_mode=None, reply_markup=markup)


def _tier_episode_dir_ready(episode_dir: Path) -> bool:
    return (episode_dir / "tier_1_hard_usable_words.csv").is_file()


def _resolve_episode_dir(
    translations_dir: Path,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    episode_dir_hint: Optional[Path] = None,
) -> Optional[Path]:
    """
    Locate Tier_lists episode folder for a loaded translations dir.
    Handles cache hits where translations exist but last_episode_dir was empty or path mismatched.
    """
    from download_subtitles import (
        get_tierlist_episode_dir,
        get_tierlist_movie_dir,
        get_tierlist_youtube_dir,
    )

    if episode_dir_hint is not None:
        hinted = Path(episode_dir_hint).resolve()
        if _tier_episode_dir_ready(hinted):
            return hinted

    led = (context.user_data.get("last_episode_dir") or "").strip()
    if led:
        cached = Path(led).resolve()
        if _tier_episode_dir_ready(cached):
            return cached

    ti = _read_translation_info_json(translations_dir)
    if ti:
        series = str(ti.get("series") or context.user_data.get("last_series_name") or "").strip()
        if series:
            if ti.get("is_youtube"):
                candidate = get_tierlist_youtube_dir(
                    TIERLIST_BASE,
                    series,
                    str(ti.get("youtube_id") or ""),
                )
            elif ti.get("is_movie"):
                yr = int(ti.get("year", 0))
                candidate = get_tierlist_movie_dir(TIERLIST_BASE, series, yr)
            else:
                candidate = get_tierlist_episode_dir(
                    TIERLIST_BASE,
                    series,
                    int(ti.get("season_number", 1)),
                    int(ti.get("episode_number", 1)),
                )
            if _tier_episode_dir_ready(candidate):
                return candidate.resolve()

    try:
        mirrored = (TIERLIST_BASE / translations_dir.resolve().relative_to(TRANSLATIONS_BASE.resolve())).resolve()
        if _tier_episode_dir_ready(mirrored):
            return mirrored
    except ValueError:
        pass

    sub_name = (ti or {}).get("source_subtitle") or ""
    if sub_name:
        for info_path in TIERLIST_BASE.rglob("episode_info.json"):
            try:
                data = json.loads(info_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if data.get("subtitle_file") != sub_name:
                continue
            parent = info_path.parent.resolve()
            if _tier_episode_dir_ready(parent):
                return parent
    return None


def _persist_loaded_title_context(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    translations_dir: Path,
    series_name: str,
    episode_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Store last_translations_dir and a reliable last_episode_dir for list buttons."""
    resolved = _resolve_episode_dir(
        translations_dir, context, episode_dir_hint=episode_dir
    )
    context.user_data.pop("preview_catalog_request", None)
    context.user_data["last_translations_dir"] = str(translations_dir.resolve())
    context.user_data["last_series_name"] = series_name
    context.user_data["last_episode_dir"] = str(resolved) if resolved else ""
    return resolved


def _get_translations_header(
    translations_dir: Path, context: ContextTypes.DEFAULT_TYPE
) -> Tuple[str, int, int, bool, int]:
    """Get (series_name, season, episode, is_movie, year) from translation_info.json or context."""
    request = context.user_data.get("preview_catalog_request")
    if request:
        identity = request["identity"]
        movie = identity["media_type"] == "movie"
        title = identity.get("movie_name" if movie else "series_name") or identity["canonical_title"]
        return (title, int(identity.get("season") or 0), int(identity.get("episode") or 0),
                movie, int(identity.get("year") or 0))
    info_path = translations_dir / "translation_info.json"
    if info_path.exists():
        try:
            data = json.loads(info_path.read_text(encoding="utf-8"))
            return (
                data.get("series") or context.user_data.get("last_series_name") or "Unknown",
                int(data.get("season_number", 0)),
                int(data.get("episode_number", 0)),
                bool(data.get("is_movie", False)),
                int(data.get("year", 0)),
            )
        except Exception:
            pass
    return (
        context.user_data.get("last_series_name") or "Unknown",
        0,
        0,
        False,
        0,
    )


async def _send_translations_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    translations_dir: Path,
    series_name: str,
    season: int,
    episode: int,
    *,
    is_movie: bool = False,
    year: int = 0,
    latency_ms: Optional[int] = None,
    query=None,
) -> None:
    """Load tier_1 translations and send frequent C-level list (chunked). Supports callback via query=."""
    _clear_pipeline_status(context)
    episode_dir = _resolve_episode_dir(translations_dir, context)
    pairs = _load_translations_list(translations_dir)
    user_id = _safe_user_id(update, query=query)
    saved_keys: Collection[str] = ()
    if user_id is not None:
        saved_keys = set(_get_user_dictionary(user_id).keys())
    sp = _subtitle_path_for_loaded_title(
        series_name,
        season,
        episode,
        is_movie=is_movie,
        year=year,
        episode_dir=episode_dir,
        translations_dir=translations_dir,
    )
    pairs = _attach_subtitle_examples(pairs, sp)
    latency_suffix = (
        f"\n⏱ *Latency:* {latency_ms / 1000:.2f}s"
        if isinstance(latency_ms, int) and latency_ms >= 0
        else ""
    )
    kb = keyboard_loaded(context)
    rel = f"`{translations_dir.relative_to(BASE_DIR)}/`"
    if not pairs:
        header = f"🎬 *{_md1(series_name)}*" + (f" ({year})" if year else "") if is_movie else f"📺 *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}"
        body = f"{header}\n\n📁 Saved to: {rel}{latency_suffix}\n\n_No words in CSV._"
        await _reply_bot_message(update, query=query, text=body, reply_markup=kb)
        return
    shown_rows = pairs[:25]
    bot_username = _bot_username_from_context(context)
    word_tokens = _register_word_link_tokens(shown_rows)
    text = _format_word_list(
        series_name,
        season,
        episode,
        pairs,
        is_movie=is_movie,
        year=year,
        saved_keys=saved_keys,
        word_tokens=word_tokens,
        bot_username=bot_username,
    )
    if latency_suffix:
        text += f"\n\n{latency_suffix}"
    max_len = 4096
    if len(text) <= max_len:
        sent = await _reply_bot_message(update, query=query, text=text, reply_markup=kb)
        if sent and hasattr(sent, "chat_id") and hasattr(sent, "message_id"):
            _persist_word_list_anchor(
                context,
                chat_id=int(sent.chat_id),
                message_id=int(sent.message_id),
                view={
                    "kind": "frequent_c",
                    "series_name": series_name,
                    "season": season,
                    "episode": episode,
                    "is_movie": is_movie,
                    "year": year,
                    "rows": shown_rows,
                },
            )
    else:
        parts = _split_message_chunks(text, max_len=max_len)
        await _reply_bot_chunks(update, query=query, chunks=parts, reply_markup=kb)


async def send_frequent_c_words(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
) -> None:
    """Send frequent C-level list (tier_1_translations) for last loaded title."""
    last_dir = context.user_data.get("last_translations_dir")
    if not last_dir:
        msg = (
            "❌ No episode or movie loaded yet.\n\n"
            "Send a title first, then tap **Frequent C**."
        )
        kbd = keyboard_discovery(context)
        await _reply_bot_message(update, query=query, text=msg, reply_markup=kbd)
        return
    translations_dir = Path(last_dir).resolve()
    if not translations_dir.exists():
        msg = f"❌ Translations folder not found: `{_rel_path(last_dir)}/`"
        kbd = keyboard_discovery(context)
        await _reply_bot_message(update, query=query, text=msg, reply_markup=kbd)
        return
    series_name, season, episode, is_movie, year = _get_translations_header(
        translations_dir, context
    )
    await _send_translations_list(
        update,
        context,
        translations_dir,
        series_name,
        season,
        episode,
        is_movie=is_movie,
        year=year,
        query=query,
    )


def _rel_path(path_str: str) -> str:
    try:
        p = Path(path_str).resolve()
        return str(p.relative_to(BASE_DIR.resolve()))
    except (ValueError, TypeError):
        return path_str


def _subtitle_path_for_loaded_title(
    series_name: str,
    season: int,
    episode: int,
    *,
    is_movie: bool,
    year: int,
    episode_dir: Optional[Path] = None,
    translations_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Resolved .srt path for the loaded title, or None if missing."""
    from download_subtitles import get_movie_subtitle_path, get_subtitle_path
    from translate_tier_translations import load_episode_info, resolve_subtitle_path

    if episode_dir is not None:
        ei = load_episode_info(episode_dir)
        if ei:
            p = resolve_subtitle_path(episode_dir, ei, SUBTITLE_BASE, None)
            if p and p.is_file():
                return p

    if translations_dir is not None:
        ti = _read_translation_info_json(translations_dir)
        if ti:
            ep = _episode_info_from_translation_info(ti)
            if ep.get("subtitle_file"):
                p = resolve_subtitle_path(translations_dir, ep, SUBTITLE_BASE, None)
                if p and p.is_file():
                    return p

    if is_movie:
        p = get_movie_subtitle_path(SUBTITLE_BASE, series_name, year)
    else:
        p = get_subtitle_path(SUBTITLE_BASE, series_name, season, episode)
    return p if p.is_file() else None


async def _send_legacy_rare_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
    band: Literal["c", "b"],
    show_all: bool,
) -> None:
    """Send full rare-in-series list (C1–C2 or B) from tier_4_rare_*_translations.csv."""
    from translate_tier_translations import (
        TIER_4_RARE_B_CSV,
        TIER_4_RARE_C_CSV,
        TIER_ID_TIER_4B,
        TIER_ID_TIER_4C,
        load_tier_words,
    )

    if band == "c":
        translations_csv = TIER_4_RARE_C_TRANSLATIONS_CSV
        tier_words_csv = TIER_4_RARE_C_CSV
        tier_id = TIER_ID_TIER_4C
        not_loaded_hint = "Send a title first, then use /full or tap **Rare C**."
        missing_episode_hint = "Send the episode title again, then tap **Rare C**."
        empty_tier_msg = (
            "_No rare-in-series (C1–C2) words in this episode’s tier list._ "
            "Re-run analysis if you expect `tier_4_rare_c_words.csv` to be non-empty."
        )
        progress = "⏳ Translating rare-in-series (C1–C2) list…"
        timeout_band = "(C)"
        retry_button = "**Rare C**"
        format_band: Literal["c", "b"] = "c"
    else:
        translations_csv = TIER_4_RARE_B_TRANSLATIONS_CSV
        tier_words_csv = TIER_4_RARE_B_CSV
        tier_id = TIER_ID_TIER_4B
        not_loaded_hint = "Send a title first, then tap **Rare B**."
        missing_episode_hint = "Send the episode title again, then tap **Rare B**."
        empty_tier_msg = "_No rare-in-series (B) words in this episode’s tier list._"
        progress = "⏳ Translating rare-in-series (B) list…"
        timeout_band = "(B)"
        retry_button = "**Rare B**"
        format_band = "b"

    last_dir = context.user_data.get("last_translations_dir")
    if not last_dir:
        msg = f"❌ No episode or movie loaded yet.\n\n{not_loaded_hint}"
        kb = keyboard_discovery(context)
        await _reply_bot_message(update, query=query, text=msg, reply_markup=kb)
        return

    translations_dir = Path(last_dir).resolve()
    if not translations_dir.exists():
        msg = f"❌ Translations folder not found: `{_rel_path(last_dir)}/`"
        kb = keyboard_discovery(context)
        await _reply_bot_message(update, query=query, text=msg, reply_markup=kb)
        return

    series_name, season, episode, is_movie, year = _get_translations_header(
        translations_dir, context
    )
    episode_dir = _resolve_episode_dir(translations_dir, context)
    pairs = _load_translation_pairs_csv(translations_dir / translations_csv)
    sp = _subtitle_path_for_loaded_title(
        series_name,
        season,
        episode,
        is_movie=is_movie,
        year=year,
        episode_dir=episode_dir,
        translations_dir=translations_dir,
    )
    if not pairs:
        header = (
            f"🎬 *{_md1(series_name)}*" + (f" ({year})" if year else "")
            if is_movie
            else f"📺 *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}"
        )
        kb_loaded = keyboard_loaded(context)

        if episode_dir is None:
            msg = (
                f"{header}\n\n📁 `{_rel_path(last_dir)}/`\n\n"
                "_Could not locate the tier list folder to translate rare words._ "
                f"{missing_episode_hint}"
            )
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_loaded
            )
            return

        episode_dir = episode_dir.resolve()
        if not load_tier_words(episode_dir, tier_words_csv):
            msg = f"{header}\n\n📁 `{_rel_path(last_dir)}/`\n\n{empty_tier_msg}"
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_loaded
            )
            return

        await _reply_bot_message(
            update, query=query, text=progress, reply_markup=kb_loaded
        )

        sp = _subtitle_path_for_loaded_title(
            series_name,
            season,
            episode,
            is_movie=is_movie,
            year=year,
            episode_dir=episode_dir,
            translations_dir=translations_dir,
        )
        loop = asyncio.get_running_loop()
        timeout = 600.0
        tid = tier_id
        ed = episode_dir
        try:
            ok, _out_dir, trans_err, _metrics = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda ed=ed, p=sp, t=tid: _do_translate(
                        ed,
                        p,
                        tier_ids=frozenset({t}),
                        translation_mode=_get_user_translation_mode(context),
                    ),
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            msg = (
                f"{header}\n\n❌ **Timed out** translating the rare-in-series {timeout_band} list.\n\n"
                f"Try {retry_button} again."
            )
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_loaded
            )
            return

        if not ok:
            reason = (trans_err or "Translation failed.").strip()
            msg = f"{header}\n\n❌ **Rare list translation failed.**\n\n{_md1(reason)}"
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_loaded
            )
            return

        pairs = _load_translation_pairs_csv(translations_dir / translations_csv)
        if not pairs:
            msg = (
                f"{header}\n\n📁 `{_rel_path(last_dir)}/`\n\n"
                "_Rare list translation produced no usable rows._"
            )
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_loaded
            )
            return

    pairs = _attach_subtitle_examples(pairs, sp)
    await _deliver_rare_cards(update, context, query, series_name, season, episode, is_movie, year, format_band, pairs, show_all=show_all)


def _rare_view_path(token: str) -> Path:
    return TRANSLATIONS_BASE / ".catalog" / "rare_views" / f"{token}.json"


def _store_rare_view(view: dict) -> str:
    # Link to the exact cards in the language originally shown, including after a bot restart.
    payload = json.dumps(view, ensure_ascii=False, separators=(",", ":")).encode()
    token = hashlib.sha256(payload).hexdigest()[:32]
    path = _rare_view_path(token)
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            temp.write_bytes(payload)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
    return f"rare_all_{view['band']}:{token}"


def _rare_message_parts(text: str) -> List[str]:
    """Keep cards together and reserve space for a saved-word icon on every card."""
    parts = []
    pending = ""
    size = 0
    for block in re.split(r"(?m)(?=^\d+\. )", text):
        # Telegram counts UTF-16 units. Ignore the variable saved marker when sizing.
        cost = len(block.replace(" 📚", "").encode("utf-16-le")) // 2 + 3
        if size + cost > 4096 and pending:
            parts.append(pending)
            pending, size = "", 0
        if cost > 4096:
            parts.extend(_split_message_chunks(block, max_len=2000))
        else:
            pending += block
            size += cost
    if pending:
        parts.append(pending)
    return parts


async def _send_rare_view(update, context, query, view: dict) -> None:
    user_id = _safe_user_id(update, query=query)
    saved = _get_user_dictionary(user_id).keys() if user_id is not None else ()
    text = _render_word_view_text(view, saved, bot_username=_bot_username_from_context(context))
    parts = _rare_message_parts(text)
    keyboard = keyboard_loaded(context, rare_all_callback=view.get("all_callback"))
    messages = []
    for i, part in enumerate(parts):
        sent = await _reply_bot_message(update, query=query, text=part,
                                        reply_markup=keyboard if i == len(parts) - 1 else None)
        if sent is not None and hasattr(sent, "chat_id") and hasattr(sent, "message_id"):
            messages.append((int(sent.message_id), part))
    if messages and len(messages) == len(parts):
        _persist_word_list_anchor(context, chat_id=int(sent.chat_id), message_id=messages[-1][0], view=view)
        context.user_data["word_list_anchor"]["rare_parts"] = messages


async def _deliver_rare_cards(
    update: Update, context: ContextTypes.DEFAULT_TYPE, query, title: str, season: int, episode: int,
    is_movie: bool, year: int, band: Literal["b", "c"], rows: List[Tuple[str, str, str]], *, show_all: bool,
) -> None:
    view = {
        "kind": f"rare_{band}", "band": band, "series_name": title, "season": season, "episode": episode,
        "is_movie": is_movie, "year": year, "rows": rows,
    }
    if not show_all and len(rows) > RARE_WORD_PREVIEW_LIMIT:
        callback = _store_rare_view(view)
        count = (f"{RARE_WORD_PREVIEW_LIMIT} из {len(rows)}" if _get_user_translation_mode(context) == "russian"
                 else f"{RARE_WORD_PREVIEW_LIMIT} of {len(rows)}")
        view = {**view, "rows": rows[:RARE_WORD_PREVIEW_LIMIT], "all_callback": callback, "count_label": count}
    await _send_rare_view(update, context, query, view)


async def _open_rare_view(update, context, query, data: str) -> None:
    match = re.fullmatch(r"rare_all_([bc]):([0-9a-f]{32})", data)
    if match:
        band, token = match.groups()
        try:
            payload = _rare_view_path(token).read_bytes()
        except FileNotFoundError:
            payload = b""
        if hashlib.sha256(payload).hexdigest()[:32] == token:
            view = json.loads(payload)
            if view["band"] == band:
                await _send_rare_view(update, context, query, view)
                return
    await _reply_bot_message(update, query=query,
                             text="Эта подборка больше недоступна. Откройте нужную серию или фильм ещё раз.")


async def _send_rare_word_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, band: Literal["b", "c"], query=None,
    show_all: bool = False,
) -> None:
    """Judge infrequent words in the loaded episode. Preserve legacy movie selection."""
    import rare_c_catalog
    label = f"Rare {band.upper()}"
    last_dir = context.user_data.get("last_translations_dir")
    if not last_dir:
        await _reply_bot_message(
            update, query=query, text=f"No episode or movie loaded yet. Send a title first, then tap {label}.",
            reply_markup=keyboard_discovery(context),
        )
        return

    directory = Path(last_dir)
    title, season, episode, is_movie, year = _get_translations_header(directory, context)
    is_youtube = band == "b" and bool((_read_translation_info_json(directory) or {}).get("is_youtube"))
    if is_movie or is_youtube:
        await _send_legacy_rare_list(update, context, query=query, band=band, show_all=show_all)
        return
    source = _resolve_subtitle_for_word_catalog(directory, context)
    if source is None and not context.user_data.get("preview_catalog_request"):
        source = _subtitle_path_for_loaded_title(
            title, season, episode, is_movie=is_movie, year=year, translations_dir=directory,
        )
    mode = _get_user_translation_mode(context)
    if source is None:
        message = ("Не удалось найти субтитры. Заново откройте серию или фильм."
                   if mode == "russian" else "Could not find the subtitles. Open the title again.")
        await _reply_bot_message(update, query=query, text=message, reply_markup=keyboard_loaded(context))
        return

    # Some historical caches have an S1E1 placeholder in their metadata. In the
    # canonical episode layout the subtitle's series directory and filename identify the actual source.
    match = re.search(r"_s(\d+)_e(\d+)$", source.stem, re.IGNORECASE)
    if match and source.parent.name.casefold() == f"season {int(match[1])}" and not is_movie:
        title, season, episode = source.parent.parent.name, int(match[1]), int(match[2])

    try:
        preparation = asyncio.create_task(asyncio.to_thread(
            rare_c_catalog.get_rare_b_cards if band == "b" else rare_c_catalog.get_rare_c_cards,
            source, TRANSLATIONS_BASE / ".catalog" / f"rare_{band}",
            BASE_DIR / "Frequency list" / "English" / "complete english vocabulary.xlsx", mode,
        ))
        done, _ = await asyncio.wait({preparation}, timeout=1.0)
        if not done:
            message = ("Проверяю значения редких слов в репликах…" if mode == "russian"
                       else "Checking the meanings of rare words in the dialogue…")
            await _reply_bot_message(update, query=query, text=message)
        rows = await asyncio.wait_for(preparation, timeout=600)
    except Exception as exc:
        print(f"{label} preparation failed ({type(exc).__name__})", flush=True)
        message = (f"Не удалось проверить слова. Нажмите {label} ещё раз." if mode == "russian"
                   else f"Could not check the words. Tap {label} to try again.")
        await _reply_bot_message(update, query=query, text=message, reply_markup=keyboard_loaded(context))
        return

    if not rows:
        levels = "B1–B2" if band == "b" else "C1–C2"
        message = (f"Среди редких слов в этих субтитрах не нашлось значений уровня {levels}."
                   if mode == "russian" else f"No infrequent words had a {levels} meaning in this dialogue.")
        await _reply_bot_message(update, query=query, text=message, reply_markup=keyboard_loaded(context))
        return
    await _deliver_rare_cards(update, context, query, title, season, episode, is_movie, year, band, rows, show_all=show_all)


# Backwards compatibility for tests and /full
async def send_full_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
) -> None:
    if query is None:
        _monitoring_record_event(update, "command", "full")
    if not await _prepare_preview_word_list(update, context, "rare_c_series", query=query):
        return
    await _send_rare_word_list(update, context, band="c", query=query, show_all=True)


async def send_b_level_words(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
) -> None:
    """Send B-level translations for the last loaded title. Use query= when invoked from inline button."""
    last_dir = context.user_data.get("last_translations_dir")
    if not last_dir:
        msg = (
            "❌ No episode or movie loaded yet.\n\n"
            "Send a title first, then tap **Frequent B**."
        )
        kb = keyboard_discovery(context)
        await _reply_bot_message(update, query=query, text=msg, reply_markup=kb)
        return

    translations_dir = Path(last_dir).resolve()
    if not translations_dir.exists():
        msg = f"❌ Translations folder not found: `{_rel_path(last_dir)}/`"
        kb = keyboard_discovery(context)
        await _reply_bot_message(update, query=query, text=msg, reply_markup=kb)
        return

    series_name, season, episode, is_movie, year = _get_translations_header(
        translations_dir, context
    )
    episode_dir = _resolve_episode_dir(translations_dir, context)
    b1, b2 = _load_b_level_pairs(translations_dir)
    sp = _subtitle_path_for_loaded_title(
        series_name,
        season,
        episode,
        is_movie=is_movie,
        year=year,
        episode_dir=episode_dir,
        translations_dir=translations_dir,
    )
    kb = keyboard_loaded(context)
    user_id = _safe_user_id(update, query=query)
    saved_keys: Collection[str] = ()
    if user_id is not None:
        saved_keys = set(_get_user_dictionary(user_id).keys())
    title = (
        f"🎬 *{_md1(series_name)}*" + (f" ({year})" if year else "")
        if is_movie
        else f"📺 *{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}"
    )

    if not b1 and not b2:
        from translate_tier_translations import (
            TIER_B1_CSV,
            TIER_B2_CSV,
            TIER_ID_B1,
            TIER_ID_B2,
            load_tier_words,
        )

        has_b_words = episode_dir is not None and bool(
            load_tier_words(episode_dir, TIER_B1_CSV)
            or load_tier_words(episode_dir, TIER_B2_CSV)
        )
        if has_b_words and episode_dir is not None:
            await _reply_bot_message(
                update,
                query=query,
                text=f"📗 *Frequent B-level words* — {title}\n\n⏳ Translating B-level list…",
                reply_markup=kb,
            )
            loop = asyncio.get_running_loop()
            ed = episode_dir.resolve()
            try:
                ok, _out_dir, trans_err, _metrics = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        lambda: _do_translate(
                            ed,
                            sp,
                            tier_ids=frozenset({TIER_ID_B1, TIER_ID_B2}),
                            translation_mode=_get_user_translation_mode(context),
                        ),
                    ),
                    timeout=600.0,
                )
            except asyncio.TimeoutError:
                await _reply_bot_message(
                    update,
                    query=query,
                    text=f"{title}\n\n❌ **Timed out** translating B-level words.",
                    reply_markup=kb,
                )
                return
            if not ok:
                reason = (trans_err or "Translation failed.").strip()
                await _reply_bot_message(
                    update,
                    query=query,
                    text=f"{title}\n\n❌ **B-level translation failed.**\n\n{_md1(reason)}",
                    reply_markup=kb,
                )
                return
            b1, b2 = _load_b_level_pairs(translations_dir)
        else:
            hint = (
                "\n\n_If this title has B-level words in tier output, re-run translation "
                "to generate the B-level translation file._"
            )
            if episode_dir is None:
                hint = (
                    "\n\n_Could not find the tier list folder for this title. "
                    "Send the episode name again, then tap **Frequent B**._"
                )
            msg = f"📗 *Frequent B-level words* — {title}\n\n_No B-level translations in this folder yet._{hint}"
            await _reply_bot_message(update, query=query, text=msg, reply_markup=kb)
            return

    b1 = _attach_subtitle_examples(b1, sp)
    b2 = _attach_subtitle_examples(b2, sp)

    if not b1 and not b2:
        msg = (
            f"📗 *Frequent B-level words* — {title}\n\n"
            "_B-level translation produced no usable rows._"
        )
        await _reply_bot_message(update, query=query, text=msg, reply_markup=kb)
        return

    shown_rows = [*b1, *b2][:40]
    bot_username = _bot_username_from_context(context)
    word_tokens = _register_word_link_tokens(shown_rows)
    full_text = _format_b_level_list(
        series_name,
        season,
        episode,
        b1,
        b2,
        is_movie=is_movie,
        year=year,
        saved_keys=saved_keys,
        word_tokens=word_tokens,
        bot_username=bot_username,
    )
    chunks = _split_message_chunks(full_text)
    if len(chunks) == 1:
        sent = await _reply_bot_message(update, query=query, text=chunks[0], reply_markup=kb)
        if sent and hasattr(sent, "chat_id") and hasattr(sent, "message_id"):
            _persist_word_list_anchor(
                context,
                chat_id=int(sent.chat_id),
                message_id=int(sent.message_id),
                view={
                    "kind": "b_level",
                    "series_name": series_name,
                    "season": season,
                    "episode": episode,
                    "is_movie": is_movie,
                    "year": year,
                    "rows": shown_rows,
                },
            )
    else:
        await _reply_bot_chunks(update, query=query, chunks=chunks, reply_markup=kb)


def _read_translation_info_json(translations_dir: Path) -> Optional[Dict[str, Any]]:
    p = translations_dir / "translation_info.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def _episode_info_from_translation_info(data: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "series": data.get("series") or "",
        "subtitle_file": data.get("source_subtitle") or "",
        "season_number": int(data.get("season_number", 0)),
        "episode_number": int(data.get("episode_number", 0)),
        "is_movie": bool(data.get("is_movie", False)),
        "year": int(data.get("year", 0)),
    }
    if data.get("is_youtube"):
        out["is_youtube"] = True
        out["media_type"] = "youtube"
        out["youtube_id"] = str(data.get("youtube_id") or "")
        if data.get("source_url"):
            out["source_url"] = str(data.get("source_url") or "")
    return out


def _resolve_subtitle_for_word_catalog(
    translations_dir: Path,
    context: ContextTypes.DEFAULT_TYPE,
) -> Optional[Path]:
    """Locate .srt for phrasal extraction using translation_info.json or tier list episode_info."""
    from translate_tier_translations import load_episode_info, resolve_subtitle_path

    request = context.user_data.get("preview_catalog_request")
    if request:
        source = Path(request["subtitle_path"])
        return source if source.is_file() else None
    ti = _read_translation_info_json(translations_dir)
    if ti:
        ep = _episode_info_from_translation_info(ti)
        # subtitle_file alone is enough; resolve_subtitle_path can locate by basename under Subtitle/
        if ep.get("subtitle_file"):
            p = resolve_subtitle_path(translations_dir, ep, SUBTITLE_BASE, None)
            if p and p.exists():
                return p

    led = context.user_data.get("last_episode_dir")
    if led:
        ed = Path(led)
        ei = load_episode_info(ed)
        if ei:
            p = resolve_subtitle_path(ed, ei, SUBTITLE_BASE, None)
            if p and p.exists():
                return p
    return None


def _series_name_for_phrasal(translations_dir: Path, context: ContextTypes.DEFAULT_TYPE) -> str:
    ti = _read_translation_info_json(translations_dir)
    if ti and ti.get("series"):
        return str(ti["series"])
    return str(context.user_data.get("last_series_name") or "Unknown")


def _run_extract_phrasal_verbs(
    subtitle_path: Path,
    translations_dir: Path,
    series_name: str,
    api_key: str,
) -> bool:
    from phrasal_verbs import extract_phrasal_verbs_from_episode

    return extract_phrasal_verbs_from_episode(
        subtitle_path, translations_dir, series_name, api_key
    )


def _run_extract_idiomatic_expressions(
    subtitle_path: Path,
    translations_dir: Path,
    series_name: str,
    api_key: str,
    season: int,
    episode: int,
) -> bool:
    from idiomatic_expressions import extract_idioms_from_episode

    s = season if season > 0 else 1
    e = episode if episode > 0 else 1
    return extract_idioms_from_episode(
        subtitle_path,
        translations_dir,
        series_name,
        api_key,
        season_number=s,
        episode_number=e,
    )


def _load_phrasal_rows(translations_dir: Path) -> List[Tuple[str, str, str, str, str]]:
    """Rows for display: pv, freq, translation, example, optional score note (legacy CSVs supported)."""
    path = translations_dir / PHRASAL_VERBS_CSV
    rows: List[Tuple[str, str, str, str, str]] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            pv = (row.get("phrasal_verb") or row.get("verb") or "").strip()
            if not pv:
                continue
            freq = (row.get("frequency") or "").strip()
            tr = (row.get("translation") or "").strip()
            ex = (row.get("example") or "").strip()
            idi = (row.get("idiomaticity_score") or "").strip()
            lit = (row.get("literality_score") or "").strip()
            if idi or lit:
                note = f"id{idi}/lit{lit}" if idi and lit else (idi or lit)
            else:
                note = (row.get("phrasality_score") or "").strip()
            rows.append((pv, freq, tr, ex, note))
    return rows


_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")


def _phrasal_rows_need_english_refresh(rows: List[Tuple[str, str, str, str, str]]) -> bool:
    """Detect legacy non-English phrasal glosses (Russian/Cyrillic)."""
    if not rows:
        return False
    sample = rows[: min(12, len(rows))]
    cyr = 0
    for _pv, _freq, tr, _ex, _note in sample:
        if tr and _CYRILLIC_RE.search(tr):
            cyr += 1
    return cyr >= max(1, len(sample) // 3)


def _load_idiom_rows(translations_dir: Path) -> List[Tuple[str, str, str, str, str]]:
    """Rows: expression, freq, translation, example, idiomacy_rating (or legacy idiomaticity_score)."""
    path = translations_dir / IDIOMATIC_EXPRESSIONS_CSV
    rows: List[Tuple[str, str, str, str, str]] = []
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            expr = (row.get("expression") or "").strip()
            if not expr:
                continue
            freq = (row.get("frequency") or "").strip()
            tr = (row.get("translation") or "").strip()
            ex = (row.get("example") or "").strip()
            rating = (row.get("idiomacy_rating") or row.get("idiomaticity_score") or "").strip()
            rows.append((expr, freq, tr, ex, rating))
    return rows


def _format_phrasal_list(
    series_name: str,
    season: int,
    episode: int,
    rows: List[Tuple[str, str, str, str, str]],
    *,
    is_movie: bool = False,
    year: int = 0,
    full_total: Optional[int] = None,
) -> str:
    """Format phrasal list. If ``full_total`` is set and greater than ``len(rows)``, label as a preview."""
    shown = len(rows)
    if is_movie:
        title = (
            f"🔤 *Phrasal verbs* — 🎬 *{_md1(series_name)}*"
            + (f" ({year})" if year else "")
        )
    else:
        title = (
            f"🔤 *Phrasal verbs* — 📺 *{_md1(series_name)}*"
            f"{_tv_episode_suffix(series_name, season, episode)}"
        )
    if not rows:
        return f"{title}\n\n_No phrasal verbs._"

    if full_total is not None and full_total > shown:
        stats = (
            f"📊 *Top {shown} of {full_total}* phrasal verbs"
            f" — _Use the 📋 All phrasal verbs button for the rest._\n\n"
        )
    else:
        stats = f"📊 *{shown}* phrasal verbs\n\n"

    header = f"{title}\n\n{stats}"
    lines: List[str] = []
    for i, row in enumerate(rows, 1):
        pv, _freq, tr, ex = row[0], row[1], row[2], row[3]
        disp = tr if tr else "N/A"
        line = f"{i}. *{pv}* → {disp}"
        if ex and ex not in ("N/A", ""):
            short = ex[:180] + ("…" if len(ex) > 180 else "")
            line += f"\n   _{short}_"
        lines.append(line)
    return header + "\n".join(lines)


def _format_idiom_list(
    series_name: str,
    season: int,
    episode: int,
    rows: List[Tuple[str, str, str, str, str]],
    *,
    is_movie: bool = False,
    year: int = 0,
    full_total: Optional[int] = None,
) -> str:
    """Format repeated idioms list (preview or full)."""
    shown = len(rows)
    if is_movie:
        title = (
            f"💬 *Idioms* — 🎬 *{_md1(series_name)}*"
            + (f" ({year})" if year else "")
        )
    else:
        title = (
            f"💬 *Idioms* — 📺 *{_md1(series_name)}*"
            f"{_tv_episode_suffix(series_name, season, episode)}"
        )
    if not rows:
        return f"{title}\n\n_No idioms._"

    if full_total is not None and full_total > shown:
        stats = (
            f"📊 *Top {shown} of {full_total}* idioms"
            f" — _Use the 📋 All idioms button for the rest._\n\n"
        )
    else:
        stats = f"📊 *{shown}* idioms\n\n"

    header = f"{title}\n\n{stats}"
    lines: List[str] = []
    for i, row in enumerate(rows, 1):
        expr, _freq, tr, ex, rating = row[0], row[1], row[2], row[3], row[4]
        disp = tr if tr else "N/A"
        line = f"{i}. *{expr}* → {disp}"
        if rating:
            line += f" _(idiomacy {rating}/10)_"
        if ex and ex not in ("N/A", ""):
            short = ex[:180] + ("…" if len(ex) > 180 else "")
            line += f"\n   _{short}_"
        lines.append(line)
    return header + "\n".join(lines)


def _keyboard_with_list_extras(
    context: ContextTypes.DEFAULT_TYPE,
    translations_dir: Path,
    *,
    phrasal_all_count: Optional[int] = None,
    hide_phrasal_all_button: bool = False,
    idiom_all_count: Optional[int] = None,
    hide_idiom_all_button: bool = False,
) -> InlineKeyboardMarkup:
    """Build loaded keyboard; optional overrides for 'show all' rows (e.g. after preview)."""
    if hide_phrasal_all_button:
        pc: Optional[int] = None
    elif phrasal_all_count is not None:
        pc = (
            phrasal_all_count
            if phrasal_all_count > PHRASAL_VERBS_PREVIEW_LIMIT
            else None
        )
    else:
        pc = _extra_preview_count(
            translations_dir / PHRASAL_VERBS_CSV, PHRASAL_VERBS_PREVIEW_LIMIT
        )

    if hide_idiom_all_button:
        ic: Optional[int] = None
    elif idiom_all_count is not None:
        ic = idiom_all_count if idiom_all_count > IDIOMS_PREVIEW_LIMIT else None
    else:
        ic = _extra_preview_count(
            translations_dir / IDIOMATIC_EXPRESSIONS_CSV, IDIOMS_PREVIEW_LIMIT
        )

    return keyboard_loaded(context, extra_phrasal_count=pc, extra_idiom_count=ic)


async def send_phrasal_verbs(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
    show_all: bool = False,
) -> None:
    """Load or generate phrasal_verbs.csv; send top N preview unless ``show_all``."""
    if query is None:
        _monitoring_record_event(update, "command", "phrasal")
    last_dir = context.user_data.get("last_translations_dir")
    kb_empty = keyboard_discovery(context)

    if not last_dir:
        msg = (
            "❌ No episode or movie loaded yet.\n\n"
            "Send a title first, then tap **Phrasal verbs** or use /phrasal."
        )
        await _reply_bot_message(
            update, query=query, text=msg, reply_markup=kb_empty
        )
        return

    translations_dir = Path(last_dir).resolve()
    if not translations_dir.exists() and not context.user_data.get("preview_catalog_request"):
        msg = f"❌ Translations folder not found: `{_rel_path(last_dir)}/`"
        await _reply_bot_message(
            update, query=query, text=msg, reply_markup=kb_empty
        )
        return

    kb_after = _keyboard_with_list_extras(context, translations_dir)

    series_name, season, episode, is_movie, year = _get_translations_header(
        translations_dir, context
    )
    csv_path = translations_dir / PHRASAL_VERBS_CSV
    loop = asyncio.get_running_loop()

    need_rebuild = not csv_path.exists()
    if csv_path.exists():
        try:
            existing_rows = _load_phrasal_rows(translations_dir)
            need_rebuild = _phrasal_rows_need_english_refresh(existing_rows)
        except Exception:
            need_rebuild = True

    if need_rebuild:
        if not OPENAI_API_KEY.strip():
            msg = (
                "❌ *OPENAI_API_KEY* is not set.\n\n"
                "Set it to extract and translate phrasal verbs and idioms."
            )
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_after
            )
            return

        subtitle_path = _resolve_subtitle_for_word_catalog(translations_dir, context)
        if not subtitle_path:
            msg = (
                "❌ Could not find the subtitle file for this title.\n\n"
                "Ensure subtitles exist under `Subtitle/` for this episode or movie."
            )
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_after
            )
            return

        sn = _series_name_for_phrasal(translations_dir, context)
        loading = "🔤 *Phrasal verbs*\n\n⏳ Extracting and translating (English dictionary glosses)…"
        await _reply_bot_message(
            update, query=query, text=loading, reply_markup=kb_after
        )

        ok = await loop.run_in_executor(
            None,
            lambda: _run_extract_phrasal_verbs(
                subtitle_path, translations_dir, sn, OPENAI_API_KEY.strip()
            ),
        )
        if not ok:
            err = (
                "❌ Could not build a phrasal verb list (no matches or read error).\n\n"
                f"📁 `{_rel_path(str(translations_dir))}/`"
            )
            await _reply_bot_message(
                update, query=query, text=err, reply_markup=kb_after
            )
            return

    rows = _load_phrasal_rows(translations_dir)
    total_n = len(rows)
    if show_all or total_n <= PHRASAL_VERBS_PREVIEW_LIMIT:
        display_rows = rows
        full_text = _format_phrasal_list(
            series_name,
            season,
            episode,
            display_rows,
            is_movie=is_movie,
            year=year,
        )
        kb = _keyboard_with_list_extras(
            context, translations_dir, hide_phrasal_all_button=True
        )
    else:
        display_rows = rows[:PHRASAL_VERBS_PREVIEW_LIMIT]
        full_text = _format_phrasal_list(
            series_name,
            season,
            episode,
            display_rows,
            is_movie=is_movie,
            year=year,
            full_total=total_n,
        )
        kb = _keyboard_with_list_extras(
            context, translations_dir, phrasal_all_count=total_n
        )

    chunks = _split_message_chunks(full_text)
    await _reply_bot_chunks(update, query=query, chunks=chunks, reply_markup=kb)


async def _send_idioms_disabled_placeholder(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
) -> None:
    """Telegram Markdown message when idioms are temporarily unavailable."""
    last_dir = context.user_data.get("last_translations_dir")
    kb_empty = keyboard_discovery(context)
    kb: InlineKeyboardMarkup
    if last_dir:
        td = Path(last_dir).resolve()
        if td.is_dir():
            kb = _keyboard_with_list_extras(
                context, td, hide_idiom_all_button=True
            )
        else:
            kb = kb_empty
    else:
        kb = kb_empty
    await _reply_bot_message(
        update, query=query, text=_IDIOMS_WIP_MESSAGE, reply_markup=kb
    )


async def send_idiomatic_expressions(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
    show_all: bool = False,
) -> None:
    """Load or generate idiomatic_expressions.csv; send top N preview unless ``show_all``."""
    if query is None:
        _monitoring_record_event(update, "command", "idioms")
    if not IDIOMS_FEATURE_ENABLED:
        await _send_idioms_disabled_placeholder(update, context, query=query)
        return

    last_dir = context.user_data.get("last_translations_dir")
    kb_empty = keyboard_discovery(context)

    if not last_dir:
        msg = (
            "❌ No episode or movie loaded yet.\n\n"
            "Send a title first, then tap **Idioms** or use /idioms."
        )
        await _reply_bot_message(
            update, query=query, text=msg, reply_markup=kb_empty
        )
        return

    translations_dir = Path(last_dir).resolve()
    if not translations_dir.exists() and not context.user_data.get("preview_catalog_request"):
        msg = f"❌ Translations folder not found: `{_rel_path(last_dir)}/`"
        await _reply_bot_message(
            update, query=query, text=msg, reply_markup=kb_empty
        )
        return

    kb_after = _keyboard_with_list_extras(context, translations_dir)

    series_name, season, episode, is_movie, year = _get_translations_header(
        translations_dir, context
    )
    csv_path = translations_dir / IDIOMATIC_EXPRESSIONS_CSV
    loop = asyncio.get_running_loop()

    if not csv_path.exists():
        if not OPENAI_API_KEY.strip():
            msg = (
                "❌ *OPENAI_API_KEY* is not set.\n\n"
                "Set it to extract and translate idioms."
            )
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_after
            )
            return

        subtitle_path = _resolve_subtitle_for_word_catalog(translations_dir, context)
        if not subtitle_path:
            msg = (
                "❌ Could not find the subtitle file for this title.\n\n"
                "Ensure subtitles exist under `Subtitle/` for this episode or movie."
            )
            await _reply_bot_message(
                update, query=query, text=msg, reply_markup=kb_after
            )
            return

        sn = _series_name_for_phrasal(translations_dir, context)
        loading = "💬 *Idioms*\n\n⏳ Extracting repeated expressions and translating…"
        await _reply_bot_message(
            update, query=query, text=loading, reply_markup=kb_after
        )

        ok = await loop.run_in_executor(
            None,
            lambda: _run_extract_idiomatic_expressions(
                subtitle_path,
                translations_dir,
                sn,
                OPENAI_API_KEY.strip(),
                season,
                episode,
            ),
        )
        if not ok:
            err = (
                "❌ Could not build an idiom list (no repeated matches or read error).\n\n"
                f"📁 `{_rel_path(str(translations_dir))}/`"
            )
            await _reply_bot_message(
                update, query=query, text=err, reply_markup=kb_after
            )
            return

    rows = _load_idiom_rows(translations_dir)
    total_n = len(rows)
    if show_all or total_n <= IDIOMS_PREVIEW_LIMIT:
        display_rows = rows
        full_text = _format_idiom_list(
            series_name,
            season,
            episode,
            display_rows,
            is_movie=is_movie,
            year=year,
        )
        kb = _keyboard_with_list_extras(
            context, translations_dir, hide_idiom_all_button=True
        )
    else:
        display_rows = rows[:IDIOMS_PREVIEW_LIMIT]
        full_text = _format_idiom_list(
            series_name,
            season,
            episode,
            display_rows,
            is_movie=is_movie,
            year=year,
            full_total=total_n,
        )
        kb = _keyboard_with_list_extras(
            context, translations_dir, idiom_all_count=total_n
        )

    chunks = _split_message_chunks(full_text)
    await _reply_bot_chunks(update, query=query, chunks=chunks, reply_markup=kb)


async def show_my_words(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    query=None,
) -> None:
    if query is None:
        _monitoring_record_event(update, "command", "mywords")
    user_id = _safe_user_id(update, query=query)
    if user_id is None:
        await _reply_bot_message(
            update,
            query=query,
            text="❌ Could not identify the user for personal dictionary.",
            reply_markup=keyboard_discovery(context),
        )
        return
    words_map = _get_user_dictionary(user_id)
    if not words_map:
        await _reply_bot_message(
            update,
            query=query,
            text="📚 Личный словарь пока пуст.\n\nДобавляй слова кликом по ним в списках перевода.",
            reply_markup=keyboard_loaded(context),
            parse_mode=None,
        )
        return
    rows: List[Tuple[str, str, str]] = []
    for payload in words_map.values():
        rows.append(
            (
                payload.get("word", ""),
                payload.get("translation", ""),
                payload.get("example", ""),
            )
        )
    rows.sort(key=lambda item: item[0].lower())
    bot_username = _bot_username_from_context(context)
    word_tokens = _register_word_link_tokens(rows)
    saved_keys = set(words_map.keys())
    text = _format_my_words_list(
        rows,
        saved_keys=saved_keys,
        word_tokens=word_tokens,
        bot_username=bot_username,
    )
    kb = keyboard_loaded(context)
    max_len = 4096
    if len(text) <= max_len:
        sent = await _reply_bot_message(
            update, query=query, text=text, reply_markup=kb
        )
        if sent and hasattr(sent, "chat_id") and hasattr(sent, "message_id"):
            _persist_word_list_anchor(
                context,
                chat_id=int(sent.chat_id),
                message_id=int(sent.message_id),
                view={"kind": "my_words", "rows": rows},
            )
    else:
        for part in _split_message_chunks(text, max_len=max_len):
            await _reply_bot_message(
                update,
                query=query,
                text=part,
                reply_markup=kb,
            )


def _render_word_view_text(
    view: Dict[str, Any],
    saved_keys: Collection[str],
    *,
    bot_username: str = "",
) -> str:
    kind = view.get("kind", "")
    rows = view.get("rows", [])
    series_name = view.get("series_name", "Unknown")
    season = int(view.get("season", 0))
    episode = int(view.get("episode", 0))
    is_movie = bool(view.get("is_movie", False))
    year = int(view.get("year", 0))
    word_tokens = _register_word_link_tokens(rows, include_quote=(kind == "learner_preview" or (kind in {"rare_b", "rare_c"} and not is_movie)))
    if kind == "learner_preview":
        title = _movie_label(series_name, year) if is_movie else f"*{_md1(series_name)}*{_tv_episode_suffix(series_name, season, episode)}"
        heading = "Слова из частотного списка" if view.get("catalog_fallback") else "Перед просмотром"
        lines = [
            _format_word_entry_line(
                i, word, gloss, quote, is_saved=_dict_entry_key(word, gloss) in saved_keys,
                word_link=_deep_link_for_word_token(bot_username, word_tokens.get(_dict_entry_key(word, gloss))),
            )
            for i, (word, gloss, quote) in enumerate(rows, 1)
        ]
        hint = "\n\nНажмите на слово или выражение, чтобы сохранить его в словарь." if bot_username else ""
        return f"{title} · {heading}\n\n" + "\n\n".join(lines) + hint
    if kind == "my_words":
        all_rows = view.get("rows", [])
        rows = [
            r
            for r in all_rows
            if _dict_entry_key(r[0], r[1]) in saved_keys
        ]
        rows.sort(key=lambda item: item[0].lower())
        word_tokens = _register_word_link_tokens(rows)
        return _format_my_words_list(
            rows,
            saved_keys=saved_keys,
            word_tokens=word_tokens,
            bot_username=bot_username,
        )
    if kind == "b_level":
        return _format_b_level_list(
            series_name,
            season,
            episode,
            rows,
            [],
            is_movie=is_movie,
            year=year,
            saved_keys=saved_keys,
            word_tokens=word_tokens,
            bot_username=bot_username,
        )
    if kind.startswith("rare_"):
        return _format_rare_in_series_full_list(
            series_name,
            season,
            episode,
            rows,
            is_movie=is_movie,
            year=year,
            band=view.get("band", "c"),
            count_label=view.get("count_label"),
            saved_keys=saved_keys,
            word_tokens=word_tokens,
            bot_username=bot_username,
        )
    return _format_word_list(
        series_name,
        season,
        episode,
        rows,
        is_movie=is_movie,
        year=year,
        max_lines=max(1, len(rows)),
        saved_keys=saved_keys,
        word_tokens=word_tokens,
        bot_username=bot_username,
    )


async def _refresh_word_list_anchor(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    saved_keys: Collection[str],
) -> None:
    anchor = context.user_data.get("word_list_anchor")
    if not anchor or not getattr(context, "bot", None):
        return
    bot_username = _bot_username_from_context(context)
    text = _render_word_view_text(
        anchor["view"], saved_keys, bot_username=bot_username
    )
    kb = keyboard_loaded(context, rare_all_callback=anchor["view"].get("all_callback"))
    previous = anchor.get("rare_parts")
    parts = _rare_message_parts(text) if previous else [text]
    messages = previous or [(anchor["message_id"], None)]
    if len(parts) != len(messages):
        return
    for i, ((message_id, last_text), part) in enumerate(zip(messages, parts)):
        if part == last_text:
            continue
        options = dict(chat_id=int(anchor["chat_id"]), message_id=int(message_id),
                       text=part, reply_markup=kb if i == len(parts) - 1 else None)
        try:
            await context.bot.edit_message_text(**options, parse_mode="Markdown")
        except BadRequest:
            await context.bot.edit_message_text(**options, parse_mode=None)
        if previous:
            previous[i] = (message_id, part)


async def _handle_dictionary_deep_link(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    token: str,
) -> None:
    user_id = _safe_user_id(update)
    if user_id is None:
        return
    if not _toggle_dictionary_word_by_token(user_id, token):
        await update.message.reply_text(
            "Не удалось найти слово. Откройте список слов заново.",
            reply_markup=keyboard_loaded(context),
        )
        return
    try:
        await update.message.delete()
    except Exception:
        pass
    saved_keys = set(_get_user_dictionary(user_id).keys())
    await _refresh_word_list_anchor(context, saved_keys=saved_keys)


# Registered in main() as /phrasal; keep name so main() stays unchanged.
send_phrasal_placeholder = send_phrasal_verbs
send_idioms_placeholder = send_idiomatic_expressions


async def _handle_title_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    query: Any,
    data: str,
    wrapped: Any,
) -> None:
    parts = data.split(":")
    if len(parts) < 2:
        await query.answer("Invalid action.", show_alert=True)
        return
    action, token = parts[0], parts[1]
    pick_index: Optional[int] = None
    if len(parts) > 2 and action == "title_pick":
        try:
            pick_index = int(parts[2])
        except ValueError:
            pick_index = None

    pending = context.user_data.get("pending_title")
    if not pending or pending.get("token") != token:
        await query.answer("Confirmation expired — send the title again.", show_alert=True)
        return

    latency = pending.get("latency")
    req_started = float(pending.get("req_started") or time.perf_counter())
    context.user_data.pop("pending_title", None)

    if action == "title_cancel":
        if isinstance(latency, dict):
            latency["status"] = "cancelled"
            latency["error"] = "user_cancelled"
            latency["finished_at"] = datetime.now().isoformat()
            latency["timings_ms"]["total_e2e_ms"] = _ms_since(req_started)
            await _write_latency_async(latency)
            _monitoring_record_pipeline_finish(wrapped, latency)
        await _reply_bot_message(
            wrapped,
            query=query,
            text="Cancelled. Send another title or tap **Next series**.",
            reply_markup=keyboard_discovery(context),
            parse_mode="Markdown",
        )
        return

    if action == "title_use":
        identity = _identity_from_pending_choice(pending, "use")
    elif action == "title_keep":
        identity = _identity_from_pending_choice(pending, "keep")
    elif action == "title_pick":
        identity = _identity_from_pending_choice(pending, "pick", pick_index)
    else:
        await query.answer("Unknown action.", show_alert=True)
        return

    if not isinstance(latency, dict):
        latency = _new_latency(pending.get("raw") or "", pending.get("media_type") or "series")

    mt = identity.get("media_type") or pending.get("media_type")
    if mt == "movie":
        label = _movie_label(
            identity.get("movie_name") or identity.get("canonical_title") or "?",
            int(identity.get("year") or 0),
        )
    else:
        sn = identity.get("series_name") or identity.get("canonical_title") or "?"
        label = f"*{_md1(sn)}*{_tv_episode_suffix(sn, int(identity.get('season', 1)), int(identity.get('episode', 1)))}"

    if query.message:
        _seed_pipeline_status(
            context, query.message.chat_id, query.message.message_id
        )
    await _update_pipeline_status(
        wrapped,
        context,
        f"⏳ Processing {label}…",
        reply_markup=keyboard_discovery(context),
        parse_mode="Markdown",
    )

    if mt == "movie":
        await _run_movie_pipeline(wrapped, context, identity, latency, req_started)
    else:
        await _run_series_pipeline(wrapped, context, identity, latency, req_started)


async def _prepare_preview_word_list(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    action: str,
    *,
    query=None,
) -> bool:
    """Prepare a legacy word tier lazily after a Russian preview."""
    request = context.user_data.get("preview_catalog_request")
    if not request or action not in {"frequent_c_words", "b_level_words", "rare_c_series", "rare_b_series"}:
        return True
    if action in {"rare_c_series", "rare_b_series"} and request["identity"]["media_type"] == "tv":
        return True
    from learner_catalog import prepare_word_catalog

    try:
        preparation = asyncio.create_task(
            asyncio.to_thread(prepare_word_catalog, request, action, _get_user_translation_mode(context),
                              BASE_DIR, TIERLIST_BASE, TRANSLATIONS_BASE)
        )
        done, _ = await asyncio.wait({preparation}, timeout=1.0)
        if not done:
            await _reply_bot_message(update, query=query, text="Готовлю выбранный список по субтитрам…")
        episode_dir, translations_dir, has_words = await asyncio.wait_for(preparation, timeout=600.0)
    except Exception as exc:
        print(f"Word catalogue preparation failed ({type(exc).__name__})", flush=True)
        await _reply_bot_message(
            update, query=query, text="Не удалось подготовить этот список. Нажмите кнопку ещё раз.",
            reply_markup=keyboard_loaded(context),
        )
        return False
    if not has_words:
        await _reply_bot_message(
            update, query=query, text="В субтитрах нет слов, подходящих для этой категории.",
            reply_markup=keyboard_loaded(context),
        )
        return False
    context.user_data["last_episode_dir"] = str(episode_dir)
    context.user_data["last_translations_dir"] = str(translations_dir)
    return True


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    if not query.message:
        return
    _monitoring_record_event(
        update,
        "callback",
        data.split(":", 1)[0] if data.startswith(("title_", "rare_all_")) else data,
        query=query,
        details={"callback_data": _monitoring_trim(data, 160)},
    )

    wrapped = _wrap_callback_update(query)

    try:
        if not await _prepare_preview_word_list(wrapped, context, data, query=query):
            return
        if data.startswith("title_"):
            await _handle_title_callback(update, context, query, data, wrapped)
        elif data == "frequent_c_words":
            await send_frequent_c_words(wrapped, context, query=query)
        elif data == "rare_c_series":
            await _send_rare_word_list(wrapped, context, band="c", query=query)
        elif data == "rare_b_series":
            await _send_rare_word_list(wrapped, context, band="b", query=query)
        elif data.startswith(("rare_all_b:", "rare_all_c:")):
            await _open_rare_view(wrapped, context, query, data)
        elif data == "b_level_words":
            await send_b_level_words(wrapped, context, query=query)
        elif data == "phrasal_verbs":
            await send_phrasal_verbs(wrapped, context, query=query)
        elif data == "phrasal_verbs_all":
            await send_phrasal_verbs(wrapped, context, query=query, show_all=True)
        elif data == "idiomatic_expressions":
            await send_idiomatic_expressions(wrapped, context, query=query)
        elif data == "idiomatic_expressions_all":
            await send_idiomatic_expressions(wrapped, context, query=query, show_all=True)
        elif data == "show_my_words":
            await show_my_words(wrapped, context, query=query)
        elif data == "next_series":
            await next_series(wrapped, context)
        elif data == "next_movie":
            await next_movie(wrapped, context)
        elif data == "next_youtube":
            await next_youtube(wrapped, context)
        elif data == "open_translation_settings":
            await settings(wrapped, context, query=query)
        elif data.startswith(CALLBACK_SET_TRANSLATION_MODE_PREFIX):
            selected = data.split(":", 1)[1] if ":" in data else ""
            mode = _set_user_translation_mode(context, selected)
            await _reply_bot_message(
                wrapped,
                query=query,
                text=f"✅ Mode set: *{_md1(_translation_mode_label(mode))}*",
                reply_markup=keyboard_discovery(context),
            )
            await settings(wrapped, context, query=query)
        else:
            await _reply_bot_message(
                wrapped,
                query=query,
                text="Unknown action.",
                reply_markup=keyboard_discovery(context),
                parse_mode=None,
            )
    except Exception as e:
        print(f"button_callback error ({data}): {e}", flush=True)
        kb = keyboard_loaded(context) if context.user_data.get("last_translations_dir") else keyboard_discovery(context)
        await _reply_bot_message(
            wrapped,
            query=query,
            text=(
                "❌ **Could not show that list.**\n\n"
                f"{_md1(str(e)[:200])}\n\n"
                "Try sending the title again, or tap the button once more."
            ),
            reply_markup=kb,
        )


async def handle_document_placeholder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _monitoring_record_event(update, "document", "upload_placeholder")
    await update.message.reply_text(
        "📥 Subtitle file upload: *coming soon.*\n\n"
        "For now, send a TV series or movie title (e.g. _Game of Thrones s2 e3_) to build a word list.",
        parse_mode="Markdown",
        reply_markup=keyboard_discovery(context),
    )


def main() -> None:
    global BOT_BUILD_DATETIME
    if not TELEGRAM_BOT_TOKEN:
        print("Set TELEGRAM_BOT_TOKEN in the environment.")
        return
    BOT_BUILD_DATETIME = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"Bot build (start) time: {BOT_BUILD_DATETIME}", flush=True)
    print("Bot running. Real output: hard-word translations saved under translations/", flush=True)
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    app.add_handler(CommandHandler("monitoring", monitoring))
    app.add_handler(CommandHandler("test", server_api_test))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("next", next_series))
    app.add_handler(CommandHandler("movie", next_movie))
    app.add_handler(CommandHandler("youtube", next_youtube))
    app.add_handler(CommandHandler("full", send_full_list))
    app.add_handler(CommandHandler("mywords", show_my_words))
    app.add_handler(CommandHandler("phrasal", send_phrasal_placeholder))
    app.add_handler(CommandHandler("idioms", send_idioms_placeholder))
    app.add_handler(CommandHandler("settings", settings))
    app.add_handler(CallbackQueryHandler(button_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document_placeholder))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    # Retry bootstrap forever to survive transient Telegram/network hiccups.
    app.run_polling(
        allowed_updates=Update.ALL_TYPES,
        bootstrap_retries=-1,
    )


if __name__ == "__main__":
    main()
