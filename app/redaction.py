import asyncio
import difflib
import logging
import re

import httpx

from app.config import Settings
from app.transcription import Segment

logger = logging.getLogger(__name__)

REDACTION_PROMPT_TEMPLATE = """Замени персональные данные (ФИО, адреса, телефоны, email, паспорт, СНИЛС, ИНН, карты) на ****. Уже заменённые **** не трогай. Если персональных данных нет, верни текст без изменений. Верни только отредактированный текст без пояснений.

Пример:
Меня зовут Анна Смирнова, я живу в городе Москва, улица Ленина, дом 5.
Результат: Меня зовут ****, я живу в ****, ****, ****.

Текст:
{text}
Результат:"""

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?:\+7|8)[\s\-\(]*\d{3}[\s\-\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}")
INTL_PHONE_RE = re.compile(r"\+\d[\d\s\-\(\)]{9,}\d")
COMMA_PHONE_RE = re.compile(r"(?:\+?7|8)(?:[ \t,.\-]*\d){9,10}")
CARD_RE = re.compile(r"\b\d{4}(?:[ \-]?\d{4}){3}\b")
SNILS_RE = re.compile(r"\b\d{3}-\d{3}-\d{3}[ \-]\d{2}\b")
PASSPORT_RE = re.compile(r"\b\d{2}\s\d{2}\s\d{6}\b")
INN_RE = re.compile(r"\b\d{10,12}\b")
PHONE_FRAGMENT_RE = re.compile(r"(?<!\d)(?:\d[ \t\-.()]*){9,10}\d(?!\d)")
PHONE_PREFIX_RE = re.compile(r"(?:\+7|8)(?:[ \t,.\-]*\d){1,}")
_NUM_WORD = (
    r"(?:ноль|один|одна|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять|"
    r"одиннадцать|двенадцать|тринадцать|четырнадцать|пятнадцать|шестнадцать|"
    r"семнадцать|восемнадцать|девятнадцать|двадцать|тридцать|сорок|пятьдесят|"
    r"шестьдесят|семьдесят|восемьдесят|девяносто|сто|двести|триста|четыреста|"
    r"пятьсот|шестьсот|семьсот|восемьсот|девятьсот)"
)
NUM_WORDS_RE = re.compile(
    rf"\b{_NUM_WORD}(?:[\s,.\-]+{_NUM_WORD}){{5,}}\b",
    re.IGNORECASE,
)
PLUS_NUM_WORDS_RE = re.compile(
    rf"(?i)\bплюс\s+(?:{_NUM_WORD}[\s,.\-]*)+",
)
_SPOKEN_TOKEN = rf"(?:{_NUM_WORD}|\d+)"
NUM_SEQUENCE_RE = re.compile(
    rf"(?<!\w){_SPOKEN_TOKEN}(?:[ \t,.\-]+{_SPOKEN_TOKEN}){{3,}}(?!\w)",
    re.IGNORECASE,
)
SHORT_PHONE_RE = re.compile(r"(?<!\d)\d{3}[ \-]\d{2}[ \-]\d{2}(?!\d)")

_PREMASK_PATTERNS = (
    EMAIL_RE,
    CARD_RE,
    SNILS_RE,
    PASSPORT_RE,
    INN_RE,
    NUM_WORDS_RE,
    PLUS_NUM_WORDS_RE,
    PHONE_PREFIX_RE,
    NUM_SEQUENCE_RE,
    PHONE_FRAGMENT_RE,
    SHORT_PHONE_RE,
    COMMA_PHONE_RE,
    PHONE_RE,
    INTL_PHONE_RE,
)

_UNREDACTED_PATTERNS = (
    EMAIL_RE,
    PHONE_RE,
    INTL_PHONE_RE,
    PHONE_FRAGMENT_RE,
    SHORT_PHONE_RE,
    COMMA_PHONE_RE,
    NUM_SEQUENCE_RE,
    CARD_RE,
    SNILS_RE,
    PASSPORT_RE,
    INN_RE,
)

_TRANSCRIPT_LINE_RE = re.compile(
    r"^\[(\d{2,}:\d{2}:\d{2})\] Участник (\d+): (.*)$"
)
_WORD_OR_DIGIT_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]")
_PREAMBLE_RE = re.compile(
    r"^(?:(?:неплохо|хорошо|отлично|конечно|готово|да)[.!,]?\s*)?"
    r"(?:(?:вот\s+)?(?:отредактированный|исправленный|обработанный|итоговый)\s+текст"
    r"|результат|ответ)\s*[:.]?\s*",
    re.IGNORECASE,
)
_EXPLANATION_RE = re.compile(
    r"(?:текст\s+не\s+предоставлен|невозможно\s+выполнить|не\s+могу\s+выполнить|"
    r"предоставьте\s+текст|пожалуйста,\s*предоставьте|в\s+предоставленном\s+тексте|"
    r"нет\s+текста|вот\s+отредактированный|отредактированный\s+текст\s*:|"
    r"нет\s+персональных\s+данных|персональных\s+данных\s+нет|"
    r"^\s*результат\s*:|^\s*вход\s*:)",
    re.IGNORECASE,
)
_LINE_REDACTION_CONCURRENCY = 4


class RedactionError(Exception):
    pass


class RedactionUnavailableError(RedactionError):
    pass


class RedactionFormatError(RedactionError):
    pass


def format_timestamp(seconds: float) -> str:
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def render_transcript(segments: list[Segment]) -> str:
    ordered = sorted(segments, key=lambda s: (s.start, s.end))
    lines: list[str] = []
    for seg in ordered:
        text = seg.text.strip()
        if not text:
            continue
        lines.append(f"[{format_timestamp(seg.start)}] Участник {seg.speaker}: {text}")
    return "\n".join(lines)


def premask_text(text: str) -> str:
    for pattern in _PREMASK_PATTERNS:
        text = pattern.sub("****", text)
    return text


def find_unredacted(text: str) -> list[str]:
    matches: list[str] = []
    for pattern in _UNREDACTED_PATTERNS:
        for match in pattern.findall(text):
            if match not in matches:
                matches.append(match)
    return matches


def build_messages(transcript: str) -> list[dict[str, str]]:
    return [
        {
            "role": "user",
            "content": REDACTION_PROMPT_TEMPLATE.format(text=transcript),
        }
    ]


def _nonempty_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def _strip_preambles(text: str) -> str:
    cleaned = text.strip()
    for _ in range(2):
        updated = _PREAMBLE_RE.sub("", cleaned, count=1).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _clean_reasoning(text: str) -> str:
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.IGNORECASE | re.DOTALL)
    if "</think>" in cleaned.lower():
        cleaned = re.split(r"</think>", cleaned, flags=re.IGNORECASE)[-1]
    cleaned = cleaned.replace("<think>", "").replace("</think>", "")
    return cleaned.strip()


async def _chat_completion(
    messages: list[dict[str, str]],
    settings: Settings,
    max_tokens: int,
) -> str:
    payload = {
        "model": settings.llama_model,
        "messages": messages,
        "temperature": 0,
        "stream": False,
        "max_tokens": max_tokens,
    }
    try:
        async with httpx.AsyncClient(timeout=settings.llama_timeout_seconds) as client:
            response = await client.post(
                f"{settings.llama_server_url}/v1/chat/completions",
                json=payload,
            )
            if response.status_code // 100 != 2:
                raise RedactionUnavailableError(
                    f"llama.cpp вернул HTTP {response.status_code}"
                )
            data = response.json()
    except httpx.HTTPError as exc:
        raise RedactionUnavailableError(f"llama.cpp недоступен: {exc}") from exc
    except ValueError as exc:
        raise RedactionFormatError("llama.cpp вернул неожиданный ответ") from exc

    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RedactionFormatError("llama.cpp вернул неожиданный ответ") from exc

    if not isinstance(content, str):
        raise RedactionFormatError("llama.cpp вернул неожиданный ответ")
    cleaned = _clean_reasoning(content)
    if not cleaned:
        raise RedactionFormatError("llama.cpp вернул пустой ответ")
    return cleaned


async def redact_transcript(transcript: str, settings: Settings) -> str:
    lines = _nonempty_lines(transcript)
    if not lines:
        return ""
    parsed: list[tuple[str, str, str]] = []
    for line in lines:
        match = _TRANSCRIPT_LINE_RE.match(line)
        if match is None:
            raise RedactionError("неожиданный формат строки транскрипта")
        parsed.append(match.groups())

    semaphore = asyncio.Semaphore(_LINE_REDACTION_CONCURRENCY)

    async def redact_line(prefix: str, speaker: str, text: str) -> str:
        async with semaphore:
            try:
                redacted_text = await redact_text(text, settings)
            except RedactionFormatError as exc:
                logger.warning(
                    "Не удалось отредактировать строку транскрипта: %s", exc
                )
                redacted_text = "****"
        return f"[{prefix}] Участник {speaker}: {redacted_text}"

    results = await asyncio.gather(*(redact_line(p, s, t) for p, s, t in parsed))
    redacted = "\n".join(results)
    leftover = find_unredacted(redacted)
    if leftover:
        raise RedactionError("в очищенном тексте остались персональные данные")
    return redacted


async def redact_text(text: str, settings: Settings) -> str:
    prepared = premask_text(text)
    if not _WORD_OR_DIGIT_RE.search(prepared):
        return prepared.strip()
    redacted = await _chat_completion(build_messages(prepared), settings, 512)
    input_lines = _nonempty_lines(text)
    output_lines = _nonempty_lines(redacted)
    if len(output_lines) > max(40, len(input_lines) * 8):
        raise RedactionFormatError("модель вернула слишком много строк")
    if len(input_lines) == 1:
        candidates = [_strip_preambles(line) for line in output_lines]
        candidates = [
            line
            for line in candidates
            if line and not _EXPLANATION_RE.search(line)
        ]
        safe = [line for line in candidates if not find_unredacted(line)]
        pool = safe or candidates
        if not pool:
            raise RedactionFormatError("модель вернула пояснение вместо текста")
        redacted = max(
            pool,
            key=lambda line: difflib.SequenceMatcher(None, prepared, line).ratio(),
        )
    elif len(output_lines) != len(input_lines):
        raise RedactionFormatError("модель изменила число строк")
    if len(redacted) > len(prepared) * 2 + 50:
        raise RedactionFormatError("модель вернула пояснение вместо текста")
    leftover = find_unredacted(redacted)
    if leftover:
        raise RedactionFormatError("в очищенном тексте остались персональные данные")
    return redacted
