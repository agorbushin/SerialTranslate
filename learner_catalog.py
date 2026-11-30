"""On-demand word lists for a title opened from a Russian episode preview."""

from __future__ import annotations

import csv
import hashlib
from pathlib import Path

from download_subtitles import get_translations_episode_dir, get_translations_movie_dir
from env_config import resolve_openai_api_key
from subtitle_analyzer import PIPELINE_FINGERPRINT_VERSION, run_pipeline
from translate_tier_translations import (
    TIER_1_CSV,
    TIER_4_RARE_B_CSV,
    TIER_4_RARE_C_CSV,
    TIER_B1_CSV,
    TIER_B2_CSV,
    load_tier_words,
    run as translate_tiers,
)
from translation_modes import TranslationMode

# The second filename is the translation written by translate_tiers.
TIER_FILES = {
    "frequent_c_words": (("tier_1", TIER_1_CSV, "tier_1_translations.csv"),),
    "b_level_words": (
        ("b1", TIER_B1_CSV, "tier_b1_translations.csv"),
        ("b2", TIER_B2_CSV, "tier_b2_translations.csv"),
    ),
    "rare_c_series": (("tier_4c", TIER_4_RARE_C_CSV, "tier_4_rare_c_translations.csv"),),
    "rare_b_series": (("tier_4b", TIER_4_RARE_B_CSV, "tier_4_rare_b_translations.csv"),),
}


def catalog_location(request: dict, mode: TranslationMode, translations_base: Path) -> tuple[Path, Path, str]:
    identity = request["identity"]
    subtitle = Path(request["subtitle_path"])
    digest = hashlib.sha256(subtitle.read_bytes()).hexdigest()
    # Separate legacy CSVs (which can mix languages) from source- and mode-specific results.
    base = translations_base / ".catalog" / f"v{PIPELINE_FINGERPRINT_VERSION}" / digest / mode
    movie = identity["media_type"] == "movie"
    if movie:
        title = identity.get("movie_name") or identity["canonical_title"]
        location = get_translations_movie_dir(base, title, int(identity.get("year") or 0))
    else:
        title = identity.get("series_name") or identity["canonical_title"]
        location = get_translations_episode_dir(
            base, title, int(identity.get("season") or 1), int(identity.get("episode") or 1)
        )
    return base, location, title


def _translation_state(path: Path, expected: set[str]) -> tuple[bool, bool]:
    """Return (complete, has cards). Intentional skips are a completed result."""
    if not path.is_file():
        return False, False
    with path.open(newline="", encoding="utf-8") as source:
        rows = {
            (row.get("word") or "").strip(): row
            for row in csv.DictReader(source)
        }
    if set(rows) != expected:
        return False, False
    complete, has_cards = True, False
    for row in rows.values():
        gloss = (row.get("translation_ru") or "").strip().lower()
        usable = gloss not in {"", "—", "n/a", "na", "[translation failed]"}
        has_cards |= usable
        complete &= usable or row.get("status") == "skipped"
    return complete, has_cards


def prepare_word_catalog(
    request: dict, action: str, mode: TranslationMode,
    base_dir: Path, tierlist_base: Path, translations_base: Path,
) -> tuple[Path, Path, bool]:
    """Return (tier dir, translated dir, nonempty); raise on a retryable failure."""
    identity = request["identity"]
    subtitle = Path(request["subtitle_path"])
    base, out, title = catalog_location(request, mode, translations_base)
    key = resolve_openai_api_key() or None
    handoff = {}
    episode = run_pipeline(
        subtitle_path=subtitle, base_dir=base_dir, tierlist_base_dir=tierlist_base,
        series_name=title, season_number=int(identity.get("season") or 1),
        episode_number=int(identity.get("episode") or 1), is_movie=identity["media_type"] == "movie",
        year=int(identity.get("year") or 0), openai_api_key=key,
        skip_if_outputs_fresh=True, handoff_out=handoff,
    )
    if episode is None:
        raise RuntimeError("subtitle analysis failed")

    expected = {
        (tier_id, filename): set(load_tier_words(episode, source))
        for tier_id, source, filename in TIER_FILES[action]
    }
    needed = {tier: words for tier, words in expected.items() if words}
    states = {tier: _translation_state(out / tier[1], words) for tier, words in needed.items()}
    pending = {tier_id for (tier_id, _), (complete, _) in states.items() if not complete}
    if pending:
        ok, _ = translate_tiers(
            episode_dir=episode, subtitle_path=subtitle, subtitle_raw=handoff.get("subtitle_raw"),
            api_key=key, translations_base=base, tier_ids=pending, translation_mode=mode,
        )
        if not ok:
            raise RuntimeError("translation failed")
        states = {tier: _translation_state(out / tier[1], words) for tier, words in needed.items()}
        if not any(has_cards for _, has_cards in states.values()) and not all(complete for complete, _ in states.values()):
            raise RuntimeError("no usable translations")
    return episode, out, any(has_cards for _, has_cards in states.values())
