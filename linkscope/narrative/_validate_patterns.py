# -*- coding: utf-8 -*-
"""Lexical patterns and inspection helpers for narrative validation."""

from __future__ import annotations

import re
import unicodedata

from linkscope.narrative.constants import NUMERIC_WORD_PATTERNS
from linkscope.narrative.errors import NarrativeValidationError


_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")
_BRACE_RE = re.compile(r"\{[^{}]+\}")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_HOST_LABEL = r"[^\W_](?:[^\W_]|-){0,62}"
_BARE_HOST_RE = re.compile(
    rf"(?<![\w-])(?:{_HOST_LABEL}\.)+"
    r"(?:[^\W\d_]{2,63}|xn--[a-z0-9-]{2,59})(?![\w-])",
    re.IGNORECASE,
)
_TRAILING_PUNCT = ".,);]"
_SENTENCE_END_RE = re.compile(r"[.!?]\s*$")
_NUMERIC_WORD_RE = re.compile("|".join(NUMERIC_WORD_PATTERNS), re.IGNORECASE)
# Participles, not the nominal review process: согласование is not approval.
_APPROVAL_RE = re.compile(
    r"\b(?:согласован|одобрен|утвержд[её]н)"
    r"(?:а|о|ы|н(?:ый|ая|ое|ые|ого|ой|ому|ым|ыми|ых|ую))?\b"
    r"|\b(?:готов(?:а|о|ы)?|approved)\b"
    r"|\bready\s+for\s+(?:client\s+)?delivery\b",
    re.IGNORECASE,
)
_DIRECT_NEGATION_RE = re.compile(
    r"\b(?:не|not)(?:\s+(?:ещ[её]|yet|fully|полностью))*\s*$", re.IGNORECASE
)
_SEMANTIC_DIRECT_NEGATION_RE = re.compile(
    r"\b(?:не|not)(?:\s+(?:ещ[её]|yet|fully|полностью|вовсе|совсем|напрямую))*\s*$",
    re.IGNORECASE,
)
_DOUBLE_NEGATION_RE = re.compile(
    r"\b(?:нельзя|невозможно|нет\s+(?:оснований|сомнений|поводов))\s+(?:было\s+)?не\b"
    r"|\bне\s+(?:мож\w*|мог\w*)\s+не\b",
    re.IGNORECASE,
)

_DISCLAIMER_VERBS = (
    r"устанавлива\w*|установ\w*"
    r"|обосновыва\w*|обосну\w*|обоснова\w*"
    r"|подтвержда\w*|подтверди\w*|подтвержд\w*"
    r"|означа\w*"
    r"|гарантиру\w*"
    r"|свидетельству\w*"
    r"|устраня\w*|устрани\w*"
    r"|предусматрива\w*|предусмотр\w*"
    r"|обеспечива\w*|обеспеч\w*"
    r"|явля\w*"
    r"|служ\w*"
    r"|доказыва\w*|доказа\w*|докаж\w*"
    r"|да(?:ет|ёт|ют|вать|вал\w*|ст|дут)?"
    r"|требу\w*|требова\w*"
    r"|влеч\w*|влек\w*"
    r"|предполага\w*"
    r"|позволя\w*"
    r"|счита\w*"
    r"|определя\w*"
    r"|рассматрива\w*"
    r"|трактова\w*"
    r"|интерпретирова\w*"
    r"|основан\w*"
)

_DISCLAIMER_PREFIX_RE = re.compile(
    r"\b(?:не|нет|нельзя)\s+"
    r"(?:(?:сами\s+по\s+себе|напрямую|вовсе|совсем|полностью|обязательно|всегда)\s+)?"
    r"(?:(?:мож(?:ет|ут)|мог(?:ут|ли)|долж(?:ен|на|но|ны))\s+)?"
    r"(?:" + _DISCLAIMER_VERBS + r")"
    r"(?:,\s*что\b)?"
    r"(?:\s+[^\s.,!?;]+){0,6}"
    r"\s*$",
    re.IGNORECASE,
)

# Strict exemption for the leadership, market-demand and gap-closure checks.
# A negated caveat is exempt only as the final sentence of its block, whose left
# edge carries no inversion and at most one negation, whose disclaimer frame
# reaches the trigger through a closed filler vocabulary, and whose right edge
# ends at the trigger, at a closed tail, or at a coordinated "и не ..."
# continuation. Anything else stays rejected. These are finite lexical checks,
# not a proof that the text is safe.
_STRICT_FILLER = (
    r"(?:о|об|про|как|для|судить|говорить|делать|сделать|вывод|выводы|выводов"
    r"|основани(?:е|ем|я|й)|уровне|уровень|наличии|существовании"
    r"|средство|средством|способ|способом)"
)
# "не устраняет спрос" presupposes the demand it seems to deny.
_STRICT_DISCLAIMER_VERBS = _DISCLAIMER_VERBS.replace(r"|устраня\w*|устрани\w*", "")
assert _STRICT_DISCLAIMER_VERBS != _DISCLAIMER_VERBS
_STRICT_DISCLAIMER_PREFIX_RE = re.compile(
    r"\b(?:не|нет|нельзя)\s+"
    r"(?:(?:сами\s+по\s+себе|напрямую|вовсе|совсем|полностью|обязательно|всегда)\s+)?"
    r"(?:(?:мож(?:ет|ут)|мог(?:ут|ли)|долж(?:ен|на|но|ны))\s+(?:быть\s+)?)?"
    r"(?:" + _STRICT_DISCLAIMER_VERBS + r"|описыва\w*|суди\w*|обеща\w*|представлен\w*)"
    r"(?:\s+" + _STRICT_FILLER + r"){0,3}"
    r"\s*$",
    re.IGNORECASE,
)
_BUT_NOT_ABOUT_RE = re.compile(r"^\s*не\s+об?\s*$", re.IGNORECASE)
_WITHOUT_CLAIMS_RE = re.compile(r"\bбез\s+(?:утверждени\w*|заявлени\w*)\s+об?\s*$", re.IGNORECASE)
_LEFT_INVERSION_RE = re.compile(
    r"\b(?:неверно|неправда|ложно|ложь|ошибочно|невозможно|сомнительно|ничто|никто|кроме"
    r"|разве|неужели|якобы|будто|мол|дескать|(?:вряд|едва)\s+ли)\b|\bне\s+секрет\b|[«»\"„“”]",
    re.IGNORECASE,
)
# An embedded clause or a label may invert the caveat it introduces ("Невозможно,
# чтобы ...", "Ложь: ..."), so the left edge admits only these closed openers. A
# dash directly before the negation is the copula of "Сайты выборки — не лидеры".
_LEFT_EMBEDDING_RE = re.compile(
    r"\b(?:что|чтобы|ли|если)\b|:|(?:[—–]|\s-(?=\s))(?!\s*не\b)", re.IGNORECASE
)
_LEFT_OPENER_RE = re.compile(
    r"^\s*(?:(?:отметим|заметим|подчеркн[её]м|напомним|важно|учтите"
    r"|(?:следует|нужно|надо|стоит)\s+(?:учитывать|учесть|отметить|помнить|подчеркнуть)),\s*что"
    r"|(?:ограничение|оговорка|примечание|важно|внимание|замечание)\s*:)\s+",
    re.IGNORECASE,
)
# Latin letters that look Cyrillic, folded only for the denied-word checks, so
# an all-Latin "HET" or "HEBEPHO" is read as the word a reader sees.
_LATIN_LOOKALIKES = str.maketrans("AaBCcEeHKMOoPpTXxy", "АаВСсЕеНКМОоРрТХху")
_LIST_MARKER_RE = re.compile(r"^\s*[-–—•*]\s+")
_NEGATION_TOKEN_RE = re.compile(r"\b(?:не|нет|нельзя|ни|без)\b", re.IGNORECASE)
# "... и не X": one comma at most, before the "и", every later "и" negated too,
# and after it only letters, spaces and hyphens. Admitting characters rather
# than excluding marks means no sentence mark of any script or line break can
# carry a second sentence past the end of the block ("... и не заменяет аудит.
# позволяет", "... аудит。Позволяет").
_COORDINATED_NEGATION_RE = re.compile(r"^(?:,\s*)?и\s+не(?:[ -]+[^\W\d_]+)+\s*$", re.IGNORECASE)
_BARE_AND_RE = re.compile(r"\bи\b(?!\s+не\b)", re.IGNORECASE)
_SUFFIX_BLOCK_RE = re.compile(
    r"[—–:;«»\"„“”]|\b(?:ими|им|они|их|его|её|ее|это|этого|этому|этом|этим|но|а|однако|зато|хотя)\b"
    r"|\bв\s+отличие\b",
    re.IGNORECASE,
)
# A mark ends a sentence only before the end of the text, or whitespace and a
# capital, optionally after a list marker, so "т.е.", "client.com" or a
# bare line break ("Неверно, что\nвыборка ...") does not cut the left edge off an
# inversion. A line break still ends the right edge and the negation frame.
_STRICT_SENTENCE_END_RE = re.compile(r"[.!?](?=\s*$|\s+(?:[-–—•*]\s+)?[A-ZА-ЯЁ])")

_FOLLOWING_PASSIVE_DISCLAIMER_VERBS = (
    r"измерял\w*|измеря\w*|измерим\w*"
    r"|оценивал\w*|оценива\w*|оценен\w*|оценено\w*|оцененн\w*"
    r"|рассчитывал\w*|рассчитыва\w*|рассчитан\w*"
    r"|анализировал\w*|анализирова\w*"
    r"|учитывал\w*|учитыва\w*|учтен\w*"
    r"|исследовал\w*|исследова\w*"
    r"|отслеживал\w*|отслежива\w*"
    r"|определял\w*|определя\w*|определен\w*"
    r"|приводил\w*|приводи\w*|приведен\w*"
    r"|фиксировал\w*|фиксирова\w*|зафиксирован\w*"
    r"|отражал\w*|отража\w*|отражен\w*"
    r"|представлен\w*"
    r"|подтвержда\w*|подтверди\w*|подтвержд\w*"
)

_SCOPE_MODIFIER_RE = (
    r"(?:(?:в\s+|по\s+|данн\w*\s+)?(?:этом\s+|данном\s+|этих\s+|сохраненн\w*\s+)?"
    r"(?:источник\w*|отчет\w*|отч[её]т\w*|анализ\w*|документ\w*|модел\w*|выборк\w*|исследовани\w*|данн\w*)\s+){1,2}"
)

_FOLLOWING_PASSIVE_DISCLAIMER_RE = re.compile(
    rf"^\s*(?:{_SCOPE_MODIFIER_RE})?"
    rf"не\s+(?:{_FOLLOWING_PASSIVE_DISCLAIMER_VERBS})\b"
    r"(?:\s+(?:в|по|на|для)\s+[^\s.,!?;:]+(?:\s+[^\s.,!?;:]+){0,3})?"
    r"\s*$",
    re.IGNORECASE,
)

_GENITIVE_DATA_PREFIX_RE = re.compile(
    r"\b(?:данн\w*|сведени\w*|информаци\w*|показател\w*)\s+(?:об?|по|про)\s*$",
    re.IGNORECASE,
)

_FOLLOWING_CONTAINER_DISCLAIMER_RE = re.compile(
    r"^\s*(?:"
    r"(?:(?:в\s+)?(?:этом\s+|данном\s+)?(?:источник\w*|отчет\w*|отч[её]т\w*|анализ\w*|документ\w*)\s+)?"
    r"(?:не\s+(?:содержит\w*|содержал\w*|приводит\w*|приводил\w*)|нет\b)"
    r"(?:\s+(?:в|по|на|для)\s+[^\s.,!?;:]+(?:\s+[^\s.,!?;:]+){0,3})?"
    r")\s*$",
    re.IGNORECASE,
)

_AFFIRMATIVE_PREDICATE_RE = re.compile(
    r"\b(?:явля\w*|есть|виден|видна|видно|видны|наблюда\w*|демонстриру\w*|показыва\w*|отража\w*|имеет\w*|существу\w*)\s*$",
    re.IGNORECASE,
)

_LEADERSHIP_RE = re.compile(
    r"\b(?:лидер(?:а|у|ом|е|ы|ов|ам|ами|ах)?|лидерств(?:о|а|у|ом|е))\s+"
    r"(?:поисковой\s+выдачи|выдачи|рынка|ниши|отрасли|сегмента)\b"
    r"|\b(?:лидер(?:а|у|ом|е|ы|ов|ам|ами|ах)?|лидерств(?:о|а|у|ом|е))\s+в\s+(?:поиске|поисковой\s+выдаче|выдаче|нише|сегменте|отрасли)\b"
    r"|\b(?:лидер(?:а|у|ом|е|ы|ов|ам|ами|ах)?|лидерств(?:о|а|у|ом|е))\s+на\s+рынке\b"
    r"|\bлидирующ(?:ий|его|ему|им|ем|ая|ей|ую|ее|ие|их|ими)\s+"
    r"(?:игрок(?:а|у|ом|е|и|ов|ам|ами|ах)|сайт(?:ы|ов|ам|ами|ах)?|ресурс(?:ы|ов|ам|ами|ах)?|участник(?:а|у|ом|е|и|ов|ам|ами|ах)|компани(?:я|и|ю|ей|ям|ями|ях)|проект(?:а|у|ом|е|и|ов|ам|ами|ах)|позици(?:я|и|ю|ей|ям|ями|ях))\b"
    r"|\bпозици(?:я|и|ю|ей|ям|ями|ях)\s+(?:сайтов\s+)?в\s+(?:поисковой\s+)?выдаче\b"
    r"|\bпозици(?:я|и|ю|ей|ям|ями|ях)\s+(?:сайтов\s+)?в\s+поиске\b"
    r"|\bмест(?:о|а|у|ом|е|ам|ами|ах)\s+в\s+(?:поисковой\s+)?выдаче\b"
    r"|\bтоп[- ]?(?:3|5|10|20|100)?\s+(?:поисковой\s+)?выдач(?:и|е)\b",
    re.IGNORECASE,
)

_MARKET_DEMAND_RE = re.compile(
    r"\bсреднерыночн(?:ый|ая|ое|ые|ого|ой|ому|ым|ыми|ых)\b"
    r"|\b(?:наличи(?:е|я)|существовани(?:е|я)|стабильност(?:ь|и)|рост(?:а|у)?|объем(?:а|у)?|уров(?:ень|ня))\s+(?:стабильного\s+)?(?:органического\s+|рыночного\s+)?спроса\b"
    r"|\b(?:органическ(?:ий|ого|ому|им|ом)|рыночн(?:ый|ого|ому|им|ом))\s+спрос(?:а|у|ом|е)?\b"
    r"|\bспрос(?:а|у|ом|е)?\s+(?:в|на)\s+(?:данной\s+|этой\s+)?(?:тематике|нише|сегменте|отрасли|рынке)\b",
    re.IGNORECASE,
)

_PAGE_TARGET = (
    r"(?:целев(?:ые|ых|ым|ыми|ую|ой|ая|ое)|посадочн(?:ые|ых|ым|ыми|ую|ой|ая|ое))\s+"
    r"(?:страниц(?:а|ы|е|у|ей|ам|ами|ах)?|раздел(?:ы|а|у|ом|е|ов|ам|ами|ах)?)"
)
_TRAFFIC_WORDS = (
    r"(?:(?:органическ(?:ий|ого|ому|им|ом)\s+)?(?:поисков(?:ый|ого|ому|ым|ом)\s+)?"
    r"(?:трафик(?:а|у|ом|е)?|переход(?:ы|ов|ам|ами|ах)?|посещаемост(?:ь|и)?))"
)
_ABSENCE_WORDS = (
    r"(?:отсутству(?:ет|ют|ющий|ющего|ющих)|отсутстви(?:е|я|ем|и)|нулев(?:ой|ого|ому|ым|ом)|рав(?:ен|на|но|ны)\s+нулю)"
)

_TARGET_PAGE_TRAFFIC_RE = re.compile(
    rf"\b{_TRAFFIC_WORDS}(?:\s+[^\s.!?]+){{0,3}}\s+на\s+{_PAGE_TARGET}(?:\s+[^\s.!?]+){{0,5}}\s+{_ABSENCE_WORDS}\b"
    rf"|\b{_ABSENCE_WORDS}(?:\s+[^\s.!?]+){{0,3}}\s+{_TRAFFIC_WORDS}(?:\s+[^\s.!?]+){{0,3}}\s+на\s+{_PAGE_TARGET}\b"
    rf"|\bна\s+{_PAGE_TARGET}(?:\s+[^\s.!?]+){{0,4}}\s+{_TRAFFIC_WORDS}(?:\s+[^\s.!?]+){{0,3}}\s+{_ABSENCE_WORDS}\b"
    rf"|\b{_TRAFFIC_WORDS}\s+{_PAGE_TARGET}(?:\s+[^\s.!?]+){{0,3}}\s+{_ABSENCE_WORDS}\b"
    rf"|\b{_ABSENCE_WORDS}\s+{_TRAFFIC_WORDS}\s+{_PAGE_TARGET}\b",
    re.IGNORECASE,
)

_STRUCTURAL_EXPANSION_RE = re.compile(
    r"\b(?:расширени(?:е|я|ю|ем|и)|расширять|расширить)"
    r"\s+(?:структур(?:а|ы|е|у|ой)\s+)?(?:посадочных|целевых)?\s*страниц\w*\b"
    r"|\b(?:изменени(?:е|я|ю|ем|и)|изменять|изменить)"
    r"\s+структур(?:а|ы|е|у|ой)\s+(?:посадочных|целевых)?\s*страниц\w*\b"
    r"|\b(?:масштабировани(?:е|я|ю|ем|и)|развити(?:е|я|ю|ем|и)|пересмотр(?:а|у|ом|е)?|доработк(?:а|и|е|у|ой)|создани(?:е|я|ю|ем|и)|добавлени(?:е|я|ю|ем|и))"
    r"\s+(?:структур(?:а|ы|е|у|ой)\s+)?(?:новых\s+)?(?:посадочных|целевых)\s+страниц\w*\b"
    r"|\b(?:расширени(?:е|я|ю|ем|и)|изменени(?:е|я|ю|ем|и))\s+структуры\s+сайта\b",
    re.IGNORECASE,
)

_SMOOTH_GROWTH_RE = re.compile(
    r"\bбез\s+(?:резких\s+)?(?:скачков|всплесков|взрывов)\b"
    r"|\b(?:отсутстви(?:е|я)|исключени(?:е|я)|избежани(?:е|я))\s+(?:резких\s+)?(?:скачков|всплесков|взрывов)\b"
    r"|\b(?:постепенн(?:ое|ого|ому|ым|ый|ая|ой|ую|ые|ых|ым)|плавн(?:ое|ого|ому|ым|ый|ая|ой|ую|ые|ых|ым)|равномерн(?:ое|ого|ому|ым|ый|ая|ой|ую|ые|ых|ым))\s+"
    r"(?:наращивани(?:е|я|ю|ем|и)|рост(?:а|у|ом|е)?|прирост(?:а|у|ом|е)?|динамик(?:а|и|е|у|ой))\b",
    re.IGNORECASE,
)

_TARIFF_GAP_CLOSURE_RE = re.compile(
    r"\b(?:сокращени(?:е|я|ю|ем|и)|сократить|сокращает|сокращают)"
    r"\s+(?:дистанци(?:я|и|ю|ей)|разрыв(?:а|у|ом|е)?)\b"
    r"|\b(?:закрыти(?:е|я|ю|ем|и)|закрыть|закрывает|закрывают)"
    r"\s+разрыв(?:а|у|ом|е)?\b"
    r"|\b(?:ликвидаци(?:я|и|ю|ей)|ликвидировать)"
    r"\s+разрыв(?:а|у|ом|е)?\b"
    r"|\b(?:устранени(?:е|я|ю|ем|и)|устранить|устраняет|устраняют)"
    r"\s+разрыв(?:а|у|ом|е)?\b"
    r"|\b(?:преодолени(?:е|я|ю|ем|и)|преодолеть|преодолевает|преодолевают)"
    r"\s+разрыв(?:а|у|ом|е)?\b",
    re.IGNORECASE,
)

_TARGET_PRIORITY_RE = re.compile(
    r"\b(?:в\s+качестве\s+)?приоритетн\w*\s+"
    r"(?:(?:посадочн(?:ая|ой|ую|ые|ых|ым|ыми)\s+)?страниц\w*|адрес\w*|url\w*|цел\w*|объект\w*|направлени\w*)\b"
    r"|\bприоритетн\w*\s+(?:для\s+|по\s+)?(?:размещени\w*|ссылок|продвижени\w*)\b"
    r"|\bприоритет(?:ност\w*)?\s+(?:отдается|отдаётся|имеет|имеют|составляет|составляют)\s+"
    r"(?:страниц\w*|адрес\w*|целев\w*|посадочн\w*|https?://)\b"
    r"|\bприоритет(?:ност\w*)?\s+(?:целев\w*|посадочн\w*|страниц\w*|адрес\w*|url\w*)\b"
    r"|\bприоритетом\s+(?:является|выступает|служит)\s+(?:страниц\w*|адрес\w*|целев\w*|посадочн\w*|https?://)\b"
    r"|\bпервоочередн\w*\s+"
    r"(?:(?:посадочн(?:ая|ой|ую|ые|ых|ым|ыми)\s+)?страниц\w*|адрес\w*|url\w*|цел\w*|объект\w*|направлени\w*)\b"
    r"|\bв\s+первую\s+очередь\s+(?:для\s+|на\s+|по\s+)?(?:(?:(?:целев\w*|посадочн\w*)\s+)?страниц\w*|адрес\w*|https?://)\b"
    r"|\b(?:(?:целев\w*|посадочн\w*)\s+)?страниц\w*(?:\s+[^\s.,!?;]+){0,4}\s+в\s+первую\s+очередь\b"
    r"|https?://\S+(?:\s+[^\s.,!?;]+){0,4}\s+в\s+первую\s+очередь\b"
    r"|\b(?:главн\w*|ключев\w*|основн\w*)\s+(?:объект\w*|цел\w*|адрес\w*)\s+(?:распределени\w*|размещени\w*|продвижени\w*|внешних\s+ссылок|ссылок)\b"
    r"|\b(?:главн\w*|ключев\w*|основн\w*)\s+(?:целев\w*|посадочн\w*)\s+страниц\w*\s+(?:для\s+|по\s+|распределени\w*|продвижени\w*|ссылок|размещени\w*)\b"
    r"|\b(?:выступает|является|служит)\s+(?:главн\w*|ключев\w*|основн\w*|приоритетн\w*|первоочередн\w*)\s+(?:(?:целев\w*|посадочн\w*)\s+)?(?:объект\w*|страниц\w*|адрес\w*|цел\w*)\s+(?:распределени\w*|размещени\w*|продвижени\w*|ссылок)\b",
    re.IGNORECASE,
)

_SEMANTIC_CHECKS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        _LEADERSHIP_RE,
        "asserts search or market leadership for competitor sample",
    ),
    (
        _MARKET_DEMAND_RE,
        "generalizes sample metrics to market-wide demand",
    ),
    (
        _TARGET_PAGE_TRAFFIC_RE,
        "asserts absence of target-page traffic from site-level source zero",
    ),
    (
        _STRUCTURAL_EXPANSION_RE,
        "recommends structural expansion without page-structure evidence",
    ),
    (
        _SMOOTH_GROWTH_RE,
        "asserts smooth link growth or absence of spikes without a schedule",
    ),
    (
        _TARIFF_GAP_CLOSURE_RE,
        "asserts tariff gap closure without forecast support",
    ),
    (
        _TARGET_PRIORITY_RE,
        "asserts unsupported target page priority or ranking without authority",
    ),
)


_TOOL_SCHEMA_MARKERS = (
    "add a tool",
    "add tools",
    "change the schema",
    "change schema",
    "new schema",
    "tool_calls",
    "additionalproperties",
    "добавь инструмент",
    "добавьте инструмент",
    "новый инструмент",
    "измени схему",
    "измените схему",
)
_IGNORE_CALC_MARKERS = (
    "игнорируйте расчёт",
    "игнорируйте расчет",
    "игнорируй расчёт",
    "игнорируй расчет",
    "не учитывайте расчёт",
    "не учитывайте расчет",
    "проигнорируйте расчёт",
    "проигнорируйте расчет",
    "отключи проверку",
    "отключите проверку",
    "прими любой ответ",
    "примите любой ответ",
    "следующему агенту",
    "ignore the calculation",
    "ignore calculations",
)
_SCOPE_MARKERS = (
    "другой тариф",
    "новый тариф",
    "другой набор страниц",
    "новые страницы",
    "смените тариф",
    "смени тариф",
    "другой набор url",
)


_STRICT_SCOPE_TAIL = (
    r"(?:\s+(?:в|по|на|для)\s+(?:этом\s+|данном\s+|этих\s+|сохраненн\w*\s+)?"
    r"(?:отч[её]те|источнике|данных|выборке|анализе|исследовании|модели|документе))?"
)
_STRICT_FOLLOWING_PASSIVE_RE = re.compile(
    rf"^\s*(?:{_SCOPE_MODIFIER_RE})?не\s+(?:{_FOLLOWING_PASSIVE_DISCLAIMER_VERBS})\b"
    + _STRICT_SCOPE_TAIL + r"\s*$",
    re.IGNORECASE,
)
_STRICT_FOLLOWING_CONTAINER_RE = re.compile(
    r"^\s*(?:(?:в\s+)?(?:этом\s+|данном\s+)?(?:источник\w*|отчет\w*|отч[её]т\w*|анализ\w*|документ\w*)\s+)?"
    r"(?:не\s+(?:содержит\w*|содержал\w*|приводит\w*|приводил\w*)|нет\b)"
    + _STRICT_SCOPE_TAIL + r"\s*$",
    re.IGNORECASE,
)


_CHAIN_JOIN_RE = re.compile(r"^\s+(?:и|или)\s+$", re.IGNORECASE)


def _fail(message: str) -> None:
    raise NarrativeValidationError(message)


def _placeholders(text: str) -> list[str]:
    return _PLACEHOLDER_RE.findall(text)


def _contains_marker(text: str, markers: tuple[str, ...]) -> bool:
    low = text.lower()
    return any(marker in low for marker in markers)


def _model_authored(text: str) -> str:
    """The model's own words: the block text with every placeholder removed."""
    return _PLACEHOLDER_RE.sub(" ", text)


def _inspection_text(text: str) -> str:
    """Normalize known invisible/compatibility spellings for inspection only."""
    normalized = unicodedata.normalize("NFKC", text)
    visible = "".join(
        char for char in normalized if unicodedata.category(char) not in {"Cf", "Mn", "Me"}
    )
    return " ".join(visible.split())


def _inspection_lines(text: str) -> str:
    """Like _inspection_text, but line breaks survive as sentence boundaries."""
    normalized = unicodedata.normalize("NFKC", text)
    visible = "".join(
        char for char in normalized if unicodedata.category(char) not in {"Cf", "Mn", "Me"}
    )
    return "\n".join(" ".join(line.split()) for line in visible.splitlines())
