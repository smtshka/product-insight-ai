"""Versioned phrase rules. Match on the original string to keep Unicode offsets."""

import re

from .classification import Problem, ReviewResult

VERSION = "demo.ru.v1"
SCHEMA = "review.v1"


def phrase(*patterns):
    return re.compile(r"\b(?:" + "|".join(patterns) + r")\b", re.IGNORECASE)


RULES = {
    "recipient/not_found/phone": phrase(
        r"(?:получател[ья]|номер\w*|телефон\w*)[^.!?\n]{0,40}?не\s+(?:наход\w*|найден\w*|наш[её]л\w*)",
        r"не\s+(?:находит|наш[её]л\w*|могу\s+найти)\s+(?:получателя|номер|никого)",
        r"по\s+(?:номеру|телефону)\s+никого\s+нет"),
    "recipient/not_found/bank": phrase(
        r"банк[а-я]*\s+(?:в\s+списке\s+)?(?:нет|отсутствует|не\s+(?:найден\w*|наход\w*))",
        r"(?:нет|не\s+вижу|не\s+могу\s+найти)\s+(?:нужного\s+|нужный\s+|его\s+)?банк[а-я]*"),
    "confirmation/missing_code/sms": phrase(
        r"(?:смс|sms|код)[^.!?\n]{0,48}?не\s+при(?:ш[её]л|шла|шло|ход\w*)",
        r"не\s+(?:приш[её]л|пришло|приходит|получил[аи]?|дождал[ась]+)\s+(?:смс|sms|код[а]?)",
        r"нет\s+(?:смс|кода\s+подтверждения)"),
    "confirmation/unclear_fee/fee": phrase(
        r"(?:не\s*(?:понимаю|видно|ясно|понятно|вижу)|сколько\s+снимут)[^.!?\n]{0,55}?комисси[а-я]+",
        r"комисси[а-я]+\s+(?:не\s*(?:ясна|видна|понятна)|скрыта)"),
    "sending/rejected/transfer": phrase(
        r"(?:перевод|плат[её]ж|операци[яю])\s+(?:был[а]?\s+)?(?:отклон[её]н[а]?|отклонили|отклонена)",
        r"ошибк[ауи]\s+(?:при\s+)?отправк[еи]",
        r"(?:при\s+отправке|отправляю\s+перевод|нажимаю\s+«?перевести»?)[, :—–-]+(?:вижу\s+)?ошибк[ау]",
        r"отказ\s+в\s+переводе"),
    "result/unclear_status/transfer": phrase(
        r"(?:не\s*(?:понимаю|понятно|ясно|знаю|видно)|не\s+могу\s+понять)[, ]+\s*(?:прош(?:[её]л|л[аи])|ушли|дошли|получены|перевелись)\s+ли(?:\s+(?:перевод|деньги|средства))?",
        r"(?:не\s+(?:вижу|показывает)|непонятен|неясен)\s+статус",
        r"статус(?:\s+перевода)?\s+(?:не\s*(?:ясен|понятен|виден|отображается)|(?:так\s+и\s+)?не\s+появился)"),
    "result/unavailable/receipt": phrase(
        r"не\s+(?:могу|уда[её]тся|получается)\s+(?:открыть|скачать|загрузить)\s+чек",
        r"чек(?:\s+перевода)?\s+не\s*(?:скачивается|открывается|загружается|доступен)",
        r"не\s+(?:скачивается|открывается|загружается)\s+чек"),
}
SENT = phrase(r"(?<!не )отправил[аи]?", r"перевод\s+отправлен", r"после\s+отправки",
              r"деньги\s+(?:ушли|списались)", r"после\s+перевода")
OUTSIDE = phrase(r"(?:планировать|запланировать|отменить)\s+перевод",
                 r"(?:отложенн|регулярн|автоматическ)\w+\s+перевод\w*", r"автоплат[её]ж\w*",
                 r"комиссия\s+(?:слишком\s+)?высокая")
UNCLEAR = phrase(r"что-то\s+не\s+так", r"не\s+работает", r"какая-то\s+проблема")
POSITIVE = phrase(r"вс[её]\s+(?:прошло\s+отлично|получилось|удобно|отлично|хорошо|работает)",
                  r"(?:нет\s+жалоб|жалоб\s+нет|без\s+проблем|спасибо)",
                  r"перевод\s+(?:прош[её]л|успешен)")


def classify(number: int, original: str) -> ReviewResult:
    problems = []
    uncertain = bool(UNCLEAR.search(original))
    for key, pattern in RULES.items():
        match = pattern.search(original)
        if not match:
            continue
        if key == "result/unclear_status/transfer" and not SENT.search(original):
            uncertain = True
            continue
        category, subcategory, entity = key.split("/")
        problems.append(Problem(category=category, subcategory=subcategory,
                                entity=entity, quote=match.group()))
    reason = None
    if OUTSIDE.search(original):
        reason = "outside_taxonomy"
    elif uncertain:
        reason = "ambiguous"
    elif not problems:
        reason = "no_complaint" if POSITIVE.search(original) else "ambiguous"
    return ReviewResult(row_id=number, problems=problems, reason=reason)
