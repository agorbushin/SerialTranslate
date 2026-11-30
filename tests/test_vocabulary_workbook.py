from openpyxl import Workbook

from subtitle_analyzer import load_vocabulary_levels, load_vocabulary_senses


def test_workbook_preserves_lowest_level_and_ignores_invalid_rows(tmp_path):
    path = tmp_path / "levels.xlsx"
    book = Workbook()
    sheet = book.active
    for row in [
        ("level", "topic", "word"),
        (" c2 ", "work", " Dated "),
        ("B1", "relationships", "dated"),
        ("C1", "legal", "accusation"),
        ("unknown", None, "fake"),
        ("C2", None, None),
    ]:
        sheet.append(row)
    book.save(path)
    book.close()

    assert load_vocabulary_levels(path) == {"dated": "B1", "accusation": "C1"}
    assert load_vocabulary_senses(path)["dated"] == [("", "", "C2"), ("", "", "B1")]


def test_contextual_levels_keep_parts_of_speech_and_distinct_senses(tmp_path):
    path = tmp_path / "senses.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["word", "guid_word", "level", "speech"])
    sheet.append(["charge", "MONEY", "B1", "verb"])
    sheet.append(["charge", "MONEY", "B1", "noun"])
    sheet.append(["charge", "CRIME", "C1", "noun"])
    sheet.append(["dated", None, "C2", "adjective"])
    book.save(path)
    book.close()

    assert load_vocabulary_senses(path) == {
        "charge": [("verb", "MONEY", "B1"), ("noun", "MONEY", "B1"), ("noun", "CRIME", "C1")],
        "dated": [("adjective", "", "C2")],
    }
    assert load_vocabulary_levels(path) == {"charge": "B1", "dated": "C2"}
