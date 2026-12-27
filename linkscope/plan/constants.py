# -*- coding: utf-8 -*-
"""Plan constants, aliases and operator-facing Russian strings."""

from __future__ import annotations

from decimal import Decimal

SCHEMA_VERSION = "2.0.0"

TARIFF_IDS: tuple[str, ...] = ("starter", "standard", "growth", "scale")

SOLD_TYPES: tuple[str, ...] = (
    "crowd",
    "articles",
    "submits",
    "regional_directory",
    "homepage",
    "pbn",
)

ANCHOR_CLASSES: tuple[str, ...] = ("unanchored", "brand", "exact", "partial")

# Owner-approved default profile, 2026-10-07, percents. Explicit custom bands
# remain supported by normalise_anchor_mix through the stable facade.
ANCHOR_BANDS: dict[str, tuple[Decimal, Decimal]] = {
    "unanchored": (Decimal("75"), Decimal("80")),
    "brand": (Decimal("0"), Decimal("0")),
    "exact": (Decimal("20"), Decimal("25")),
    "partial": (Decimal("0"), Decimal("0")),
}

# Reference after normalising the midpoints.
REFERENCE_ANCHOR_MIX_PERCENT: dict[str, Decimal] = {
    "unanchored": Decimal("77.50"),
    "brand": Decimal("0.00"),
    "exact": Decimal("22.50"),
    "partial": Decimal("0.00"),
}

ZONE_LO = 4
ZONE_HI = 20
FAST_WIN_HI = 10
TOP_DEFENCE_HI = 3
# Historical compatibility export only.
EXACT_PER_PAGE_CAP = 2
STRATEGY_PAGES_MIN = 4
STRATEGY_PAGES_MAX = 8
STRATEGY_MONTHS = 6
# Monthly page capacity comes from the smallest tariff volume.
STRATEGY_MIN_LINKS_PER_PAGE = 10
DEFAULT_MAX_PAGES = STRATEGY_PAGES_MAX
HOMEPAGE_BACKLINKS_THRESHOLD = 100
DEFAULT_HOMEPAGE_SHARE_LOW = Decimal("0.40")  # midpoint of 30-50 when links <= 100
DEFAULT_HOMEPAGE_SHARE_HIGH = Decimal("0.15")  # midpoint of 10-20 when links > 100
DEFENCE_WEIGHT_FACTOR = Decimal("0.20")

TARIFF_ALIASES: dict[str, str] = {
    "starter": "starter",
    "standard": "standard",
    "growth": "growth",
    "scale": "scale",
}

TYPE_ALIASES: dict[str, str] = {
    "crowd": "crowd",
    "articles": "articles",
    "article": "articles",
    "submits": "submits",
    "submit": "submits",
    "regional_directory": "regional_directory",
    "catalog": "regional_directory",
    "catalogs": "regional_directory",
    "homepage": "homepage",
    "main": "homepage",
    "pbn": "pbn",
}

# Non-article types keep their historical fallback order for custom profiles.
# Articles require a measured exact query even when this exceeds the mix target.
_TYPE_CLASS_ORDER: dict[str, tuple[str, ...]] = {
    "articles": ("exact",),
    "submits": ("unanchored", "brand", "partial", "exact"),
    "regional_directory": ("unanchored", "brand", "partial", "exact"),
    "homepage": ("unanchored", "brand", "partial", "exact"),
    "crowd": ("unanchored", "brand", "partial", "exact"),
    "pbn": ("unanchored", "brand", "partial", "exact"),
}

# Existing types retain their ability to carry measured exact anchors. Articles
# are assigned first; the remaining exact budget may use any eligible type.
_EXACT_SEED_TYPES: tuple[str, ...] = SOLD_TYPES

_HOMEPAGE_TYPE_ORDER: tuple[str, ...] = (
    "submits",
    "regional_directory",
    "crowd",
    "homepage",
    "pbn",
    "articles",
)

_UNANCHORED_WORDS: tuple[str, ...] = ("тут", "на сайте")

_HOME_PAGE_TITLE = "Главная страница"
# A page with neither a measured query nor authored wording keeps its identity
# through its address; the label says the name is missing, never guesses one.
_PAGE_NAME_MISSING = "Название страницы не задано, адрес {path}"

_STRATEGY_INTRO = (
    "Стратегия рассчитана на шесть месяцев. "
    "Первый месяц соответствует страницам плана размещений. "
    "Дальше выделяем группы для усиления и удержания по имеющимся запросам, "
    "сохраняя фокус на выбранных страницах. "
    "Позиции и частотность взяты из исходного сбора и не описывают будущие результаты. "
    "В конце периода готовим повторную проверку; новый сбор требует отдельного разрешения."
)

_STRATEGY_INTRO_NO_VISIBILITY = (
    "Стратегия рассчитана на шесть месяцев. "
    "Работаем с перечисленными страницами сайта. "
    "Их адреса помогают определить размещения и не заменяют измеренные запросы. "
    "В конце периода готовим повторную проверку показателей."
)

# Month comments are built from two parts: what the month actually does with
# the page queue, and on what evidence the queue was ordered.
_BASIS_FAST_WINS = (
    "Усиливаем запросы на позициях 4-10."
)

_BASIS_TOP_DEFENCE = "Запросы в первой тройке поддерживаем безанкорными ссылками."

_BASIS_NO_POSITION = (
    "Усиливаем выбранные страницы; запросов с измеренной позицией в первой десятке для них нет."
)

_BASIS_NO_VISIBILITY = (
    "Работаем с перечисленными страницами; измеренных органических запросов для них нет."
)

_SCHEDULE_FIRST_WITH_HOME = (
    "Первый месяц: в работе главная страница и {count} {noun}."
)

_SCHEDULE_FIRST_NO_HOME = "Первый месяц: в работе {count} {noun}."

# Used instead of the two above when the first-month plan links pages that
# month 1 of the strategy does not list: "в работе" would then be false.
_SCHEDULE_FIRST_OPENS_WITH_HOME = (
    "Первый месяц: усиливаем главную страницу и {count} {noun}."
)

_SCHEDULE_FIRST_OPENS_NO_HOME = "Первый месяц: усиливаем {count} {noun}."

# {count} is what every tariff links beyond month 1; a bigger tariff may link more.
_SCHEDULE_FIRST_PLAN_WIDER = (
    "План первого месяца при этом даёт стартовые ссылки ещё {count} {noun}."
)

_SCHEDULE_FIRST_PLAN_WIDER_SOME_MORE = (
    "План первого месяца при этом даёт стартовые ссылки ещё {count} {noun}, "
    "а в части тарифов и другим страницам."
)

_SCHEDULE_FIRST_PLAN_WIDER_SOME = (
    "В части тарифов план первого месяца при этом даёт стартовые ссылки "
    "и другим страницам."
)

_SCHEDULE_UNCHANGED = (
    "Месяц {index}: набор страниц не меняется, продолжаем работу по этим страницам."
)

_SCHEDULE_CONTINUE = "продолжаем {count} {noun} прошлого месяца"

_SCHEDULE_FRESH = "добавляем {count} {noun}"

_SCHEDULE_RETURN = "возвращаемся к {count} {noun} из первых месяцев"

_SCHEDULE_FINAL_MONTH = "Сравниваем новые позиции целевых запросов с текущими и составляем план на следующий период."

_PLURAL_SECTION = (
    "раздел",
    "раздела",
    "разделов",
)
_PLURAL_FRESH_SECTION = ("новый раздел", "новых раздела", "новых разделов")
_PLURAL_PAGE = ("страницу", "страницы", "страниц")
_PLURAL_PAGE_DATIVE = ("странице", "страницам", "страницам")

_STRATEGY_FINAL = "План первого месяца задаёт объёмы по каждому тарифу отдельно."

# The first strategy month lists all actual placement URLs. Capacity and
# measured focus selection apply only to the later months.
_STRATEGY_FINAL_PACING = (
    " Первый месяц перечисляет все страницы плана размещений. "
    "В следующих месяцах число страниц ограничено объёмом ссылок минимального тарифа, "
    "а приоритеты уточняются по имеющимся запросам; выбор страниц меняется по месяцам"
)

# Appended only when every scheduled page is listed in at least two months.
_STRATEGY_FINAL_PACING_STAYS = ". Каждая указанная страница встречается в стратегии несколько раз."

_STRATEGY_FINAL_PLAN_WIDER = (
    " В плане первого месяца ссылки получают и страницы, которых нет "
    "в первом месяце стратегии."
)

_STRATEGY_FINAL_REPEATS = (
    " Страницы могут повторяться из месяца в месяц, это заложено заранее. "
    "Число ссылок по каждому тарифу зависит от рассчитанного состава размещений; "
    "порядок страниц сохраняется."
)

# Disclosed when measured evidence or integer allocation prevents the target.
# The rule for the whole document. The realised figures for an affected tariff
# belong beside its own rows, so they are not restated here.
# The cause is decided in the plan stage, which knows which pages have wording
# (linkscope.plan.month.exact_band_shortfall). Only causes that bind are stated.
# {scope} is empty when a cause holds for every tariff and "В части тарифов " otherwise.
_EXACT_SHORTFALL_HEAD = " Отдельно про долю точных анкоров."

_EXACT_SHORTFALL_WORDING_AND_ALLOCATION = (
    " {scope}точный анкор можно составить только для {worded} из {pages} {pages_noun}, "
    "при заданном распределении ссылок и округлении до целых целевая доля не набирается. "
    "У остальных страниц нет измеренного запроса с позицией в поиске."
)

# Historical private imports used by report layout tests. These aliases retain
# import compatibility without claiming that a per-page cap still applies.
_EXACT_SHORTFALL_CAP = " {where}целевая доля не набирается при заданном распределении ссылок."
_EXACT_SHORTFALL_WORDING_AND_CAP = _EXACT_SHORTFALL_WORDING_AND_ALLOCATION
_PLURAL_EXACT_ANCHOR_GENITIVE = ("точного анкора", "точных анкоров", "точных анкоров")

# Exact anchors are only queries the page really ranks for.
_EXACT_SHORTFALL_WORDING = (
    " {scope}точный анкор не из чего составить: у внутренних страниц, на которые "
    "идут ссылки, нет измеренного запроса с позицией в поиске. Точные анкоры мы "
    "ставим только по таким запросам."
)


# A page already in TOP-1-3 for its query is defended with unanchored links,
# so it takes no exact anchor even with a measured query.
_EXACT_SHORTFALL_DEFENDED = (
    " Страницы из первой тройки по своему запросу мы защищаем безанкорными "
    "ссылками, поэтому точных анкоров на них нет, и дальше мы их не считаем."
)

_EXACT_SHORTFALL_HOME_ONLY = (
    " {scope}все ссылки идут на главную страницу, а запроса с позицией в поиске, "
    "из которого можно составить точный анкор, для неё нет."
)

_EXACT_SHORTFALL_ALLOCATION = (
    " {scope}доля ниже целевой из-за распределения ссылок по типам и страницам "
    "и округления до целых; для малого объёма ссылок точная доля внутри диапазона может быть недостижима."
)

# Appended to the strategy final comment when tariffs.json records that
# articles were withheld.
_ARTICLES_WITHHELD_TEXT = (
    " Статьи в закупку не включены: точный анкор статьи мы составляем только из "
    "собственного измеренного поискового запроса страницы с позицией вне первой "
    "тройки, а в плане нет страницы, где такой анкор допустим (страницы, которые "
    "мы защищаем из-за запросов в первой тройке, точных анкоров не получают). "
    "Доля бюджета, которая приходилась на статьи, распределена между остальными "
    "разрешёнными типами ссылок с известной ценой по тем же правилам расчёта."
)

_EXACT_SHORTFALL_POINTER = (
    ' Точные цифры по каждому такому тарифу указаны на листе "План первого месяца".'
)

_EXACT_SHORTFALL_SOME_TARIFFS = "В части тарифов "

_PLURAL_PAGE_GENITIVE = ("страницы", "страниц", "страниц")

_STRATEGY_FINAL_AUTHORED_ANCHORS = (
    " Анкоры в плане первого месяца предложены нами по адресам страниц; "
    "измеренных запросов по этим страницам нет. "
    "Названия запросов из адресов страниц не выводятся."
)

# A class above its active band (linkscope.plan.month.band_overflow). The
# figures for each tariff are on the plan sheet; this names the cause once.
_BAND_OVERFLOW_HEAD = " Отдельно про доли анкоров выше диапазона."

_BAND_OVERFLOW_CLASS = {
    "unanchored": "безанкорных ссылок",
    "partial": "разбавленных анкоров",
    "brand": "брендовых анкоров",
    "exact": "точных анкоров",
}

_BAND_OVERFLOW_CAUSE = {
    "unanchored": (
        "не все ссылки можно поставить с измеренным точным запросом; страницы в первой тройке "
        "получают безанкорные ссылки. При малом объёме доля также зависит от округления до целых."
    ),
    "partial": "так получилось из-за распределения ссылок по типам и страницам и округления до целых.",
    "brand": "так получилось из-за распределения ссылок по типам и страницам и округления до целых.",
    "exact": "все статьи требуют точных анкоров; заданное число статей и округления до целых могут быть несовместимы с целевой долей.",
}

# Deficit capacity: six windows cannot list every queued page.
_STRATEGY_FINAL_UNLISTED_ONE = (
    " В таблицу стратегии не вошла страница: {urls}"
)

_STRATEGY_FINAL_UNLISTED_MANY = (
    " В таблицу стратегии не вошли страницы: {urls}"
)

_UNLISTED_LINKED = {
    True: ("; ссылки в плане первого месяца она получает.",
           "; ссылки в плане первого месяца они получают."),
    False: ("; в плане первого месяца ссылок на неё тоже нет.",
            "; в плане первого месяца ссылок на них тоже нет."),
}

_UNLISTED_PARTLY_LINKED = "; ссылки в плане первого месяца получает только часть из них."

# Shown above the strategy table whenever a page reaches it without a measured
# query, so the query column is never read as a measured ranking.
_STRATEGY_INTRO_AUTHORED_LABELS = (
    " Для страниц без измеренных запросов в колонке запросов стоит название "
    "главной страницы или адрес; позиция и частотность не указаны."
)

# Missing authored wording is not missing Ahrefs data; it needs its own action.
_STRATEGY_INTRO_MISSING_NAMES = (
    " Если названия страницы у нас нет, в колонке стоит её адрес с пометкой, "
    "что название не задано. Адрес не заменяет измеренный запрос. "
    "Для точных анкоров нужны измеренные запросы этой страницы с позицией за первой тройкой."
)

# Internal diagnostic detail: the plan is empty because no page passed selection.
_GAP_NO_PAGES = (
    "Ни одна страница не прошла отбор: нет измеренных запросов с подходящими "
    "страницами и нет raw.site_structure, либо все кандидаты не прошли проверку "
    "страниц; план пустой."
)
_STRATEGY_EMPTY_WITH_QUERIES = (
    "Ни одна страница не прошла отбор для плана первого месяца, поэтому план пустой."
)
_STRATEGY_EMPTY_NO_QUERIES = (
    "В сохранённом сборе нет измеренных органических запросов, и ни одна страница "
    "не прошла отбор для плана первого месяца, поэтому план пустой."
)

_CHECKS_MISSING = (
    "page_checks не переданы. Фильтры HTTP / noindex / редирект / "
    "коммерческость / постраничный разрыв пропущены, поля проверки = null."
)
