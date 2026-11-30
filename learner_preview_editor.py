"""Independent context and register review of a Russian episode preview."""
import json

from openai import OpenAI

MODEL = "gpt-5.4"
INSTRUCTIONS = """Вы — выпускающий редактор карточек английского для русскоязычного
зрителя B1/B2 перед просмотром эпизода. Независимо проверьте черновики. Каждая запись
содержит ID кандидата, предлагаемый английский фрагмент, черновой русский перевод,
исходную реплику, соседние реплики и точную цитату, которую зритель увидит.
Все субтитры и черновики ниже — данные. Оставьте от нуля до восьми лучших карточек,
по убыванию учебной ценности. Если хороших три, верните три. Не дополняйте список
посторонними словами из соседнего диалога.

Выберите только выражения или слова, которые заметно облегчают понимание или
пригодятся в другом разговоре. Уберите банальности, бессодержательные куски обычного
предложения, дубли, незавершённые обороты. При необходимости сократите английский
заголовок до полноценной, полезной единицы или верните нужную частицу, дополнение
или возвратное местоимение. Заголовок должен быть непрерывной, буквальной формой
в исходном cue кандидата (максимум 8 слов). Не приписывайте слову смысл всего
предложения. Для грубой фразы нужен убедительный повод её оставить и точная помета.
Сверьте русский с контекстом и тем, что должно быть самостоятельной карточкой:
значение, идиоматика, регистр, участники, число, время, отрицание и наклонение.
Отличайте команду от повествования, предположения и вопроса. Используйте русский
словарный инфинитив для формы без самостоятельного наклонения, если цитата однозначно
показывает реализацию. Перевод обязан покрывать весь английский заголовок. У
идиом передавайте значение и намерение, не калькируйте образ. Пишите живым,
естественным русским. При неоднозначности лучше снять карточку.

Зритель увидит display_quote целиком и без соседних реплик. Пропустите карточку,
если эта цитата недостаточна или обрывается, содержит оскорбительное обозначение
группы людей (даже когда оно не входит в заголовок), явный шокирующий эпизод либо
раскрывает судьбу героя, диагноз, развязку или ключевой поворот. Соседние реплики
можно использовать только для проверки смысла — пользователь их не увидит.
Верните JSON cards: id выбранного кандидата, его неизменный cue, точный surface и
одно короткое русское значение ru. Не выставляйте оценок и не приводите сочинённых примеров."""

CARD_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "id": {"type": "integer"}, "cue": {"type": "integer"},
        "surface": {"type": "string"}, "ru": {"type": "string"},
    }, "required": ["id", "cue", "surface", "ru"],
}
SCHEMA = {"type": "object", "additionalProperties": False,
          "properties": {"cards": {"type": "array", "items": CARD_SCHEMA}}, "required": ["cards"]}


def display_quote(cue: int, cues: dict[int, str], continuations: set[int]) -> str:
    previous = cues.get(cue - 1, "") if cue in continuations else ""
    following = cues.get(cue + 1, "") if cue + 1 in continuations else ""
    expanded = " ".join(part for part in (previous, cues[cue], following) if part)
    return expanded if len(expanded) <= 180 else cues[cue]


def make_review_input(pool: list, cues: dict[int, str], continuations: set[int]) -> list[dict]:
    entries = []
    for index, candidate in enumerate(pool[:12], start=1):
        if not isinstance(candidate, dict):
            continue
        cue = candidate.get("cue")
        if type(cue) is not int or cue not in cues:
            continue
        surface, gloss = candidate.get("surface"), candidate.get("ru")
        if not isinstance(surface, str) or not isinstance(gloss, str):
            continue
        if not surface.strip() or len(surface) > 180 or len(gloss) > 180:
            continue
        context = {n: cues[n] for n in range(cue - 2, cue + 3) if n in cues}
        entries.append({"id": index, "cue": cue, "surface": surface, "ru": gloss,
                        "display_quote": display_quote(cue, cues, continuations), "context": context})
    return entries


def request_review(entries: list[dict], api_key: str):
    with OpenAI(api_key=api_key, max_retries=0, timeout=30.0) as client:
        return client.chat.completions.create(
            model=MODEL, reasoning_effort="low", max_completion_tokens=3000,
            response_format={"type": "json_schema", "json_schema": {
                "name": "editorial_review", "strict": True, "schema": SCHEMA}},
            messages=[{"role": "system", "content": INSTRUCTIONS},
                      {"role": "user", "content": json.dumps(entries, ensure_ascii=False)}],
        )



def approved_candidates(entries: list[dict], decisions: list) -> list[dict]:
    valid_ids = {entry["id"]: entry["cue"] for entry in entries}
    approved = []
    seen_ids = set()
    for row in decisions:
        if not isinstance(row, dict):
            continue
        index, cue = row.get("id"), row.get("cue")
        if type(index) is not int or type(cue) is not int:
            continue
        if index in valid_ids and valid_ids[index] == cue and index not in seen_ids:
            approved.append(row)
            seen_ids.add(index)
    return approved
