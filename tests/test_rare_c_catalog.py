from concurrent.futures import ThreadPoolExecutor

import pytest

import rare_c_catalog as rare


def test_lowest_priority_does_not_discard_a_whole_batch_of_confirmed_b_words(monkeypatch):
    cues = {1: "This branch will move."}
    words = [rare.Occurrence(1, 5, "branch", "branch", [])]
    decision = {"id": 0, "pos": "noun", "level": "B1", "en": "a local office", "ru": "филиал", "priority": 0}
    monkeypatch.setattr(rare, "_judge", lambda *args: [decision])
    result = rare._verified_batch(words, cues, set(), "test", "b")
    assert [(row["word"], row["level"], row["priority"]) for row in result] == [("branch", "B1", 1)]


def below(occurrences):
    return [dict(id=i, level="below_C", pos="noun", en="", ru="") for i in range(len(occurrences))]


def test_every_rare_family_eligible_regardless_of_dictionary_band_or_global_frequency():
    senses = {"motive": [("noun", "", "B2")], "date": [("verb", "", "B1")],
              "dog": [("noun", "ANIMAL", "A1")], "arbitrary": [("adjective", "", "C2")]}
    groups = rare._occurrence_groups({
        1: "Motive motives motives. I date, dated and am dating.",
        2: "We should dog her. An arbitrary rule is inane.",
        3: "The dog slept.",
    }, senses)
    by_lemma = {group[0].lemma: group for group in groups}
    assert "motive" not in by_lemma and "date" not in by_lemma and "motif" not in by_lemma
    assert [o.cue for o in by_lemma["dog"]] == [2, 3]
    assert by_lemma["arbitrary"][0].entries == [("adjective", "", "C2")]
    assert by_lemma["inane"][0].entries == []


@pytest.fixture
def material(tmp_path, monkeypatch):
    source = tmp_path / "test.srt"
    wordbook = tmp_path / "levels.xlsx"
    wordbook.write_bytes(b"first dictionary")
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nSynch: Creditname\n\n"
                      "2\n00:00:02,000 --> 00:00:03,000\nMy little dog is asleep.\n\n"
                      "3\n00:00:04,000 --> 00:00:05,000\nWe should dog her about it.\n")
    monkeypatch.setattr(rare, "load_vocabulary_senses", lambda path: {"dog": [("noun", "", "A1")]})
    monkeypatch.setattr(rare, "resolve_openai_api_key", lambda: "test")
    monkeypatch.setattr(rare, "_request", lambda key, name, schema, instructions, rows:
                        {str(row["id"]): "keep" for row in rows})
    return source, tmp_path / "reviews", wordbook


def test_context_review_quotes_chosen_use_and_shares_both_modes(material, monkeypatch):
    calls = []
    def judge(occurrences, cues, key, band):
        calls.append(1)
        assert 1 not in cues
        choices = [(i, o.cue) for i, o in enumerate(occurrences) if o.surface == "dog"]
        assert [n for _, n in choices] == [2, 3]
        result = below(occurrences)
        i = choices[1][0]
        result[i] = {"id": i, "level": "C1", "pos": "verb", "ru": "изводить", "en": "to persistently harass"}
        return result
    monkeypatch.setattr(rare, "_judge", judge)
    quote = "We should dog her about it."
    with ThreadPoolExecutor(2) as pool:
        ru, en = [f.result() for f in [
            pool.submit(rare.get_rare_c_cards, *material, lang)
            for lang in ("russian", "english_dictionary")
        ]]
    assert ru == [("dog", "изводить", quote)] and en == [("dog", "to persistently harass", quote)]
    assert len(calls) == 1
    material[2].write_bytes(b"revised dictionary")
    assert rare.get_rare_c_cards(*material, "russian") == ru
    assert len(calls) == 2


def test_failed_or_invalid_review_is_retryable_but_reviewed_empty_is_cached(material, monkeypatch):
    answers = iter([TimeoutError("timeout"), [{"id": 900, "level": "C2", "ru": "тест", "en": "test"}], None])
    def judge(*args):
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return below(args[0]) if answer is None else answer
    monkeypatch.setattr(rare, "_judge", judge)
    for error in (TimeoutError, ValueError):
        with pytest.raises(error):
            rare.get_rare_c_cards(*material, "russian")
        assert not list(material[1].glob("*.json"))
    assert rare.get_rare_c_cards(*material, "russian") == []
    assert rare.get_rare_c_cards(*material, "english_dictionary") == []


def test_missing_dictionary_and_unreadable_subtitles_do_not_become_empty_results(material, monkeypatch):
    monkeypatch.setattr(rare, "load_vocabulary_senses", lambda p: {})
    with pytest.raises(ValueError, match="dictionary"):
        rare.get_rare_c_cards(*material, "english_dictionary")
    monkeypatch.setattr(rare, "load_vocabulary_senses", lambda p: {"one": [("number", "", "A1")]})
    material[0].write_text("missing subtitle data")
    with pytest.raises(ValueError, match="dialogue"):
        rare.get_rare_c_cards(*material, "english_dictionary")


def test_all_batches_include_long_cues_and_metadata_is_excluded(material, monkeypatch):
    seen = set()
    def judge(occurrences, cues, key, band):
        seen.update(o.surface for o in occurrences)
        return below(occurrences)
    monkeypatch.setattr(rare, "_judge", judge)
    monkeypatch.setattr(rare, "_nominate", lambda batch, *_: {o.lemma for o in batch})
    monkeypatch.setattr(rare, "_BATCH_SIZE", 2)
    material[0].write_text("1\n00:00:01,000 --> 00:00:02,000\n" + "word " * 80 +
                           "alpha beta gamma delta epsilon.\n\n2\n00:00:03,000 --> 00:00:04,000\n"
                           "Episode 5x05 FakeTitle\n")
    assert rare.get_rare_c_cards(*material, "english_dictionary") == []
    assert seen == {"alpha", "beta", "gamma", "delta", "epsilon"}


def test_corrupt_but_decodable_cache_is_rebuilt(material, monkeypatch):
    calls = []
    monkeypatch.setattr(rare, "_judge", lambda *a: calls.append(1) or below(a[0]))
    assert rare.get_rare_c_cards(*material, "russian") == []
    next(material[1].glob("*.json")).write_text('[{}]')
    assert rare.get_rare_c_cards(*material, "russian") == []
    assert calls == [1, 1]


def test_zip_ignores_macos_metadata(material, monkeypatch):
    import zipfile
    path, dest, dictionary = material
    archive = path.with_suffix(".zip")
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("__MACOSX/._clip.srt", b"file metadata")
        bundle.write(path, "clip.srt")
    checked = []
    monkeypatch.setattr(rare, "_judge", lambda occurrences, cues, key, band: checked.append(len(cues)) or below(occurrences))
    assert rare.get_rare_c_cards(archive, dest, dictionary, "russian") == []
    assert checked == [2]


def test_reviewer_sees_distinct_parts_of_speech_and_guided_senses():
    senses = {
        "seasoned": [("adjective", "EXPERIENCED", "C2")],
        "season": [("verb", "FOOD", "B2")],
        "sacred": [("adjective", "HOLY", "C1"), ("adjective", "IMPORTANT", "C2")],
    }
    groups = rare._occurrence_groups({1: "Seasoned cooks know that tradition is sacred."}, senses)
    by_word = {g[0].surface: g[0] for g in groups}
    assert by_word["Seasoned"].entries == [("adjective", "EXPERIENCED", "C2"), ("verb", "FOOD", "B2")]
    assert by_word["sacred"].entries == senses["sacred"]


def test_all_dictionary_c_entries_are_reviewed_even_when_discovery_returns_nothing(material, monkeypatch):
    path, _, _ = material
    path.write_text("1\n00:00:00,000 --> 00:00:02,000\nAn arbitrary ring.\n")
    monkeypatch.setattr(rare, "load_vocabulary_senses", lambda p: {"arbitrary": [("adjective", "", "C2")]})
    monkeypatch.setattr(rare, "_BATCH_SIZE", 1)
    discovered, reviewed = [], []
    def nominate(occurrences, *_):
        discovered.extend(o.surface for o in occurrences)
        return set()
    def judge(occurrences, *_):
        reviewed.extend(o.surface for o in occurrences)
        return below(occurrences)
    monkeypatch.setattr(rare, "_nominate", nominate)
    monkeypatch.setattr(rare, "_judge", judge)
    assert rare.get_rare_c_cards(*material, "russian") == []
    assert reviewed == ["arbitrary"] and set(discovered) == {"An", "ring"}


def test_long_display_quote_still_shows_the_attested_target_near_the_end():
    line = "A complete sentence here. " * 20 + "They attempted blackmail once again."
    cues = {1: line}
    groups = rare._occurrence_groups(cues, {})
    occurrence = next(o for g in groups for o in g if o.surface == "blackmail")
    quote = rare._quote(occurrence, cues, set())
    assert quote in line and len(quote) <= 180
    assert quote.endswith("They attempted blackmail once again.")
    start = line.index(quote)
    assert start == 0 or line[start - 1].isspace()


def test_final_audit_can_remove_a_misleading_card_and_failure_retries(material, monkeypatch):
    def judge(occurrences, *_):
        rows = below(occurrences)
        first, second = [i for i, o in enumerate(occurrences) if o.surface in ("little", "asleep")]
        for i in (first, second):
            rows[i] = dict(id=i, level="C1", pos="adjective", en="erroneous", ru="ошибка")
        return rows
    monkeypatch.setattr(rare, "_judge", judge)
    replies = iter([{}, {"0": "remove", "1": "keep"}])
    def request(key, name, schema, instructions, records):
        assert name == "rare_word_card_proofread"
        assert all(row["word"] in row["target_line"] and "dictionary_entries" in row for row in records)
        return next(replies)
    monkeypatch.setattr(rare, "_request", request)
    with pytest.raises(ValueError, match="proofreader"):
        rare.get_rare_c_cards(*material, "russian")
    assert not list(material[1].glob("*.json"))
    assert [row[0] for row in rare.get_rare_c_cards(*material, "russian")] == ["asleep"]


def test_sparse_gloss_repair_preserves_source_order_and_all_unedited_fields(monkeypatch):
    cues = {7: "They form a frail alliance."}
    cards = [dict(word="frail", cue=7, pos="adjective", level="C1", en="weak", ru="непрочный", quote=cues[7]),
             dict(word="alliance", cue=7, pos="noun", level="C1", en="a partnership", ru="непрочный союз", quote=cues[7])]
    entries = {(7, "frail"): [], (7, "alliance"): []}
    monkeypatch.setattr(rare, "_request", lambda *a: {"0": "keep", "1": {"en": None, "ru": "союз"}})
    output = rare._audit_batch(cards, cues, entries, "test")
    assert output[0] is cards[0]
    assert output[1] == {**cards[1], "ru": "союз"}
    assert cards[1]["ru"] == "непрочный союз"


@pytest.mark.parametrize("reply", [
    {"0": "keep", "2": "remove"},
    {"0": {"ru": None, "en": None}},
    {"0": {"ru": "wrong language", "en": None}},
    {"0": {"ru": "верно", "en": None, "word": "fabricated"}},
])
def test_invalid_repairs_fail_without_replacing_the_card(reply, monkeypatch):
    card = dict(word="term", cue=1, pos="noun", level="C1", en="period", ru="срок", quote="A term.")
    monkeypatch.setattr(rare, "_request", lambda *a: reply)
    with pytest.raises(ValueError, match="proofreader"):
        rare._audit_batch([card], {1: "A term."}, {(1, "term"): []}, "test")


def test_competing_dictionary_meanings_are_selected_blindly_and_mapped_to_their_own_bands(monkeypatch):
    cues = {1: "A bright room.", 2: "They have a bright future.", 3: "They will confer."}
    senses = [("adjective", "LIGHT", "A2"), ("adjective", "PROMISING", "C1"), ("noun", "", "C2")]
    cards = [dict(word="bright", pos="adjective", cue=n, level="C2", en="previous gloss") for n in (1, 2)]
    cards.append(dict(word="confer", pos="verb", cue=3, level="C1"))
    entries = {(1, "bright"): senses, (2, "bright"): senses, (3, "confer"): [("verb", "", "C1")]}
    def select(key, name, schema, instructions, records):
        assert list(records) == ["0", "1"] and name == "rare_word_dictionary_sense"
        assert all(r["meanings"] == ["LIGHT", "PROMISING"] for r in records.values())
        assert "A2" not in str(records) and "previous gloss" not in str(records)
        assert records["1"]["line"] == cues[2]
        return {"0": 0, "1": 1}
    monkeypatch.setattr(rare, "_request", select)
    assert rare._resolve_competing_senses(cards, cues, entries, "test") == [
        {**cards[1], "level": "C1"}, cards[2]]
    monkeypatch.setattr(rare, "_request", lambda *args: {"0": -2, "1": -1})
    assert rare._resolve_competing_senses(cards, cues, entries, "test") == cards[1:]
    monkeypatch.setattr(rare, "_request", lambda *args: {"0": 5, "1": -1})
    with pytest.raises(ValueError, match="index"):
        rare._resolve_competing_senses(cards, cues, entries, "test")


def test_b_catalogue_selects_real_occurrences_and_ranks_reusable_cards(material, monkeypatch):
    import json

    source, cache, workbook = material
    source.write_text("1\n00:00:01,000 --> 00:00:02,000\nMy jacket is green.\n\n"
                      "2\n00:00:03,000 --> 00:00:04,000\nWe rented a van for moving.\n\n"
                      "3\n00:00:05,000 --> 00:00:06,000\nThey are watching The Green Mile.\n\n"
                      "4\n00:00:07,000 --> 00:00:08,000\nMy brother-in-law is a driver.\n")
    senses = {"green": [("adjective", "COLOUR", "A1")], "rent": [("verb", "", "B1")],
              "jacket": [("noun", "", "B1")], "brother-in-law": [("noun", "", "B2")]}
    monkeypatch.setattr(rare, "load_vocabulary_senses", lambda _: senses)
    requests = []
    def request(key, name, schema, instructions, records):
        requests.append(name)
        if name == "rare_word_card_proofread":
            return {str(row["id"]): "keep" for row in records}
        assert name == "rare_words_by_sense" and "B1" in instructions
        assert "law" not in {row["word"] for row in records}
        choices = {"rented": ("verb", "B1", 3, "арендовать", "to pay to use something temporarily"),
                   "jacket": ("noun", "B1", 1, "куртка", "a short coat"),
                   "brother-in-law": ("noun", "B2", 2, "родственник по браку", "a male relative by marriage")}
        cards = []
        for row in records:
            pos, level, priority, ru, en = choices.get(row["word"], ("", "outside_B", 0, "", ""))
            if row["word"] in choices:
                assert row["dictionary_entries"] and row["word"] in row["target_line"]
            if row["word"] == "Green":
                assert "watching The Green Mile" in row["target_line"]
            cards.append(dict(id=row["id"], pos=pos, level=level, priority=priority, ru=ru, en=en))
        return {"cards": cards}
    monkeypatch.setattr(rare, "_request", request)
    ru = rare.get_rare_b_cards(source, cache, workbook, "russian")
    en = rare.get_rare_b_cards(source, cache, workbook, "english_dictionary")
    assert [w for w, _, _ in ru] == ["rented", "brother-in-law", "jacket"]
    assert [w for w, _, _ in en] == [w for w, _, _ in ru]
    assert [q for _, _, q in en] == [q for _, _, q in ru]
    assert en[0][1].startswith("to pay") and ru[0][1] == "арендовать"
    assert requests.count("rare_words_by_sense") == 1
    cache_file, = cache.glob("rare_b_v1_*.json")
    assert [row["priority"] for row in json.loads(cache_file.read_text())] == [3, 2, 1]
    monkeypatch.setattr(rare, "_review", lambda *args: [])
    assert rare.get_rare_c_cards(source, cache, workbook, "russian") == []
    assert list(cache.glob("rare_c_v7_*.json"))
    assert rare.get_rare_b_cards(source, cache, workbook, "russian") == ru


def test_intermediate_homograph_checks_both_sides_of_band(monkeypatch):
    cues = {1: "The plain is flat.", 2: "They wore plain shirts.", 3: "A plain fact."}
    cards = [dict(word="plain", pos="adjective", level="B2", cue=i) for i in cues]
    senses = [("adjective", "SIMPLE", "A2"), ("adjective", "NO DECORATION", "B1"),
              ("adjective", "EVIDENT", "C1")]
    entries = {(i, "plain"): senses for i in cues}
    def request(key, name, schema, instructions, records):
        assert name == "rare_word_dictionary_sense"
        assert all(r["meanings"] == ["SIMPLE", "NO DECORATION", "EVIDENT"] for r in records.values())
        return {"0": 0, "1": 1, "2": 2}
    monkeypatch.setattr(rare, "_request", request)
    assert rare._resolve_competing_senses(cards, cues, entries, "key", "b") == [{**cards[1], "level": "B1"}]


def ranked_candidates(count):
    cards = []
    for i in range(count):
        word = "item" + chr(ord("a") + i // 26) + chr(ord("a") + i % 26)
        cards.append(dict(word=word, cue=i + 1, quote=f"We can try {word}.", pos="noun", level="B1",
                          en="a meaning", ru="значение", priority=2))
    return cards


def test_b_shortlist_is_shared_and_reserves_replace_words_that_later_appear_in_c(material, monkeypatch):
    import json

    source, common, workbook = material
    source_dir, c_dir = common / "rare_b", common / "rare_c"
    cards = ranked_candidates(35)
    source.write_text("\n\n".join(f'{c["cue"]}\n00:00:01,000 --> 00:00:02,000\n{c["quote"]}' for c in cards))
    monkeypatch.setattr(rare, "_review", lambda groups, cues, joins, band: cards if band == "b" else pytest.fail("C rebuild"))
    ids = list(range(34, 4, -1))
    def choose(key, name, schema, instructions, records):
        assert name == "rare_b_episode_shortlist"
        assert {r["id"] for r in records} == set(range(35))
        return {"ids": ids}
    monkeypatch.setattr(rare, "_request", choose)
    full = rare.get_rare_b_cards(source, source_dir, workbook, "russian")
    assert [w for w, _, _ in full[:15]] == [cards[i]["word"] for i in ids[:15]]
    assert len({w for w, _, _ in full}) == 35
    monkeypatch.setattr(rare, "_request", lambda *_: pytest.fail("uncached second rank"))
    monkeypatch.setattr(rare, "_review", lambda *_: pytest.fail("warm catalogue generation"))
    b_file, = source_dir.glob("rare_b_v1_*.json")
    c_path = c_dir / b_file.name.replace("rare_b_v1_", "rare_c_v7_")
    c_dir.mkdir()
    repeated = cards[34]["word"].upper()
    c_rows = [{**cards[34], "word": repeated, "quote": repeated + " again.", "level": "C1"},
              {**cards[33], "cue": 999, "level": "C2"}]
    c_path.with_name(c_path.stem + "_other_dictionary.json").write_text(json.dumps(c_rows))
    assert rare.get_rare_b_cards(source, source_dir, workbook, "russian") == full
    c_path.write_text(json.dumps(c_rows))
    en = rare.get_rare_b_cards(source, source_dir, workbook, "english_dictionary")
    assert [w for w, _, _ in en] == [w for w, _, _ in full[1:]]
    assert en[14][0] == cards[ids[15]]["word"] and all(gloss == "a meaning" for _, gloss, _ in en)
    assert len(list((source_dir / "order").glob("*.json"))) == 1


@pytest.mark.parametrize("band", ["b", "c"])
def test_cached_cards_grouped_by_episode_count_once_per_family(material, monkeypatch, band):
    import hashlib
    import json

    source, cache, workbook = material
    lines = ["We infer, seeking clarity.", "They filed two appeals.", "An appeal can succeed.",
             "We review the work.", "They reviewed it.", "Synch: clarity"]
    source.write_text("\n\n".join(f"{i}\n00:00:01,000 --> 00:00:03,000\n{line}" for i, line in enumerate(lines, 1)))
    level = band.upper() + "2"
    heads = [("clarity", 1), ("reviewed", 5), ("infer", 1), ("appeals", 2), ("review", 4)]
    cards = [dict(word=w, cue=n, quote=lines[n-1], pos="noun", level=level, en="meaning", ru="значение")
             for w, n in heads]
    cache.mkdir()
    version = rare._B_VERSION if band == "b" else rare._VERSION
    src_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    vocab_hash = hashlib.sha256(workbook.read_bytes()).hexdigest()
    path = cache / f"rare_{band}_v{version}_{rare._MODEL}_{src_hash}_{vocab_hash}.json"
    payload = json.dumps(cards)
    path.write_text(payload)
    monkeypatch.setattr(rare, "_request", lambda *_: pytest.fail("cached catalogue invoked the model"))
    get = rare.get_rare_b_cards if band == "b" else rare.get_rare_c_cards
    for language in ("english_dictionary", "russian"):
        words = [w for w, _, _ in get(source, cache, workbook, language)]
        assert words == ["reviewed", "appeals", "clarity", "infer"]
    assert path.read_text() == payload


@pytest.mark.parametrize("response", [None, {"ids": []}, {"ids": [0] * 16},
                                      {"ids": list(range(15))}, {"ids": list(range(1, 17))}])
def test_failed_or_incomplete_shortlist_retries_without_losing_source_cards(tmp_path, monkeypatch, response):
    cards = ranked_candidates(16)
    monkeypatch.setattr(rare, "resolve_openai_api_key", lambda: "key")
    replies = iter([response, {"ids": list(range(15, -1, -1))}, {"ids": list(range(16))}])
    def choose(*_):
        value = next(replies)
        if value is None:
            raise TimeoutError("temporary")
        return value
    monkeypatch.setattr(rare, "_request", choose)
    assert rare._rank_b_cards([], tmp_path) == []
    assert rare._rank_b_cards(cards[:15], tmp_path) == cards[:15]
    assert rare._rank_b_cards(cards, tmp_path) == cards
    assert not list(tmp_path.rglob("*.json"))
    assert rare._rank_b_cards(cards, tmp_path) == cards[::-1]
    assert rare._rank_b_cards(cards, tmp_path) == cards[::-1]
    revised = [{**card, "ru": "новое значение"} for card in cards]
    assert rare._rank_b_cards(revised, tmp_path) == revised
    assert len(list(tmp_path.rglob("*.json"))) == 2
