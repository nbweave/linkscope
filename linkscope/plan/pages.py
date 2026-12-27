# -*- coding: utf-8 -*-
"""Page scoring, selection and six-month strategy."""

from __future__ import annotations

from collections import Counter
from decimal import Decimal
from typing import Any, Collection, Mapping, Sequence

from linkscope.plan.check_evidence import page_check_allows_client_plan
from linkscope.plan.constants import (
    FAST_WIN_HI,
    STRATEGY_MIN_LINKS_PER_PAGE,
    STRATEGY_MONTHS,
    STRATEGY_PAGES_MAX,
    STRATEGY_PAGES_MIN,
    TOP_DEFENCE_HI,
    ZONE_HI,
    ZONE_LO,
    _BASIS_FAST_WINS,
    _BASIS_NO_POSITION,
    _BASIS_NO_VISIBILITY,
    _BASIS_TOP_DEFENCE,
    _EXACT_SHORTFALL_ALLOCATION,
    _EXACT_SHORTFALL_HEAD,
    _EXACT_SHORTFALL_DEFENDED,
    _EXACT_SHORTFALL_HOME_ONLY,
    _EXACT_SHORTFALL_POINTER,
    _EXACT_SHORTFALL_SOME_TARIFFS,
    _EXACT_SHORTFALL_WORDING,
    _EXACT_SHORTFALL_WORDING_AND_ALLOCATION,
    _STRATEGY_EMPTY_NO_QUERIES,
    _STRATEGY_EMPTY_WITH_QUERIES,
    _PLURAL_FRESH_SECTION,
    _PLURAL_PAGE,
    _PLURAL_PAGE_DATIVE,
    _PLURAL_PAGE_GENITIVE,
    _PLURAL_SECTION,
    _SCHEDULE_CONTINUE,
    _SCHEDULE_FINAL_MONTH,
    _SCHEDULE_FIRST_NO_HOME,
    _SCHEDULE_FIRST_OPENS_NO_HOME,
    _SCHEDULE_FIRST_OPENS_WITH_HOME,
    _SCHEDULE_FIRST_PLAN_WIDER,
    _SCHEDULE_FIRST_PLAN_WIDER_SOME,
    _SCHEDULE_FIRST_PLAN_WIDER_SOME_MORE,
    _SCHEDULE_FIRST_WITH_HOME,
    _SCHEDULE_FRESH,
    _SCHEDULE_RETURN,
    _SCHEDULE_UNCHANGED,
    _UNLISTED_LINKED,
    _UNLISTED_PARTLY_LINKED,
    _STRATEGY_FINAL,
    _STRATEGY_FINAL_AUTHORED_ANCHORS,
    _BAND_OVERFLOW_CAUSE,
    _BAND_OVERFLOW_CLASS,
    _BAND_OVERFLOW_HEAD,
    _STRATEGY_FINAL_PACING,
    _STRATEGY_FINAL_PACING_STAYS,
    _STRATEGY_FINAL_PLAN_WIDER,
    _STRATEGY_FINAL_REPEATS,
    _STRATEGY_FINAL_UNLISTED_MANY,
    _STRATEGY_FINAL_UNLISTED_ONE,
    _STRATEGY_INTRO,
    _STRATEGY_INTRO_AUTHORED_LABELS,
    _STRATEGY_INTRO_MISSING_NAMES,
    _STRATEGY_INTRO_NO_VISIBILITY,
)
from linkscope.plan.models import KeywordHit, PageCheck, SelectedPage
from linkscope.plan.support import (
    _norm_url,
    _ru_page_title,
)


def proximity_to_top(position: int | None, zone_hi: int = ZONE_HI) -> Decimal:
    """Proximity to the top. We use (zone_hi + 1 - p) / zone_hi.

    On this scale position 8 with volume 1300 ranks above position 5 with 60.
    """

    if position is None or position < 1:
        return Decimal("0")
    raw = Decimal(zone_hi + 1 - int(position)) / Decimal(zone_hi)
    return raw if raw > 0 else Decimal("0")


def zone_potential(position: int | None, volume: int | None) -> Decimal:
    """Zone 4-20 potential: volume * proximity to the top."""

    return Decimal(int(volume or 0)) * proximity_to_top(position)


def _ensure_candidate_page(
    by_url: dict[str, SelectedPage],
    checks_index: Mapping[str, PageCheck],
    url: str,
    role: str,
    score: Decimal,
) -> SelectedPage:
    """Insert or update a candidate page in the pool with role-promotion rules."""
    key = _norm_url(url)
    page = by_url.get(key)
    if page is None:
        check = checks_index.get(key)
        page = SelectedPage(
            url=key,
            role=role,
            score=score,
            is_commercial=check.is_commercial if check else None,
            page_gap=check.page_gap if check else None,
            check=check,
        )
        by_url[key] = page
        return page
    if score > page.score:
        page.score = score
    if page.role == "defence" and role == "push":
        page.role = "push"
    elif page.role == "structure" and role in {"push", "priority", "homepage"}:
        page.role = role
    return page


def _init_candidate_pages(
    homepage_url: str | None,
    priority_urls: Sequence[str],
    checks_index: Mapping[str, PageCheck],
) -> tuple[dict[str, SelectedPage], str | None]:
    """Seed the initial candidate pool with normalized homepage and priority URLs."""
    by_url: dict[str, SelectedPage] = {}
    home = _norm_url(homepage_url) if homepage_url else None
    if home:
        _ensure_candidate_page(by_url, checks_index, home, "homepage", Decimal("0"))

    for raw_url in priority_urls:
        if not raw_url:
            continue
        page = _ensure_candidate_page(by_url, checks_index, raw_url, "priority", Decimal("0"))
        if home and page.url == home:
            page.role = "homepage"
    return by_url, home


def _score_url_keywords(
    hits: Sequence[KeywordHit],
) -> tuple[Decimal, Decimal, bool, bool]:
    """Calculate best push potential, defence score and zone memberships."""
    best_push = Decimal("0")
    defence_score = Decimal("0")
    in_zone = False
    in_defence = False
    for hit in hits:
        if hit.position is None:
            continue
        if ZONE_LO <= hit.position <= ZONE_HI:
            in_zone = True
            best_push = max(best_push, zone_potential(hit.position, hit.volume))
        if 1 <= hit.position <= TOP_DEFENCE_HI:
            in_defence = True
            defence_score = max(
                defence_score, zone_potential(hit.position, hit.volume)
            )
    return best_push, defence_score, in_zone, in_defence


def _incorporate_keyword_url(
    by_url: dict[str, SelectedPage],
    url: str,
    hits: Sequence[KeywordHit],
    home: str | None,
    checks_index: Mapping[str, PageCheck],
) -> None:
    """Score and integrate keywords for a single URL into the candidate pool."""
    best_push, defence_score, in_zone, in_defence = _score_url_keywords(hits)
    if not (url in by_url or in_zone or in_defence or (home and url == home)):
        return
    role = "push" if in_zone else "defence" if in_defence else "priority"
    if home and url == home:
        role = "homepage"
    score = best_push if in_zone else defence_score
    page = _ensure_candidate_page(by_url, checks_index, url, role, score)
    # Preserve every observed row. Downstream ranking intentionally resolves
    # duplicate keyword text using position and volume; collapsing by
    # (keyword, position) here would discard that evidence.
    page.keywords.extend(hits)
    if in_zone:
        page.score = max(page.score, best_push)
    if role == "defence":
        page.role = "defence"


def _populate_keyword_candidates(
    by_url: dict[str, SelectedPage],
    keywords: Sequence[KeywordHit],
    home: str | None,
    checks_index: Mapping[str, PageCheck],
) -> None:
    """Group keywords by URL, compute potential scores and populate candidate pages."""
    by_kw_url: dict[str, list[KeywordHit]] = {}
    for hit in keywords:
        if not hit.url:
            continue
        by_kw_url.setdefault(_norm_url(hit.url), []).append(hit)

    for url, hits in by_kw_url.items():
        _incorporate_keyword_url(by_url, url, hits, home, checks_index)


def _populate_structure_candidates(
    by_url: dict[str, SelectedPage],
    structure_urls: Sequence[str],
    home: str | None,
    checks_index: Mapping[str, PageCheck],
) -> None:
    """Seed site structure URLs when no organic keyword visibility is available."""
    for url in structure_urls:
        if not url:
            continue
        page = _ensure_candidate_page(by_url, checks_index, url, "structure", Decimal("1"))
        if home and page.url == home:
            page.role = "homepage"


def _select_pages(
    *,
    keywords: Sequence[KeywordHit],
    homepage_url: str | None,
    priority_urls: Sequence[str],
    structure_urls: Sequence[str],
    max_pages: int,
    checks_index: Mapping[str, PageCheck],
    checks_supplied: bool,
) -> list[SelectedPage]:
    by_url, home = _init_candidate_pages(homepage_url, priority_urls, checks_index)

    if keywords:
        _populate_keyword_candidates(by_url, keywords, home, checks_index)
    else:
        _populate_structure_candidates(by_url, structure_urls, home, checks_index)

    if checks_supplied:
        # Eligibility is part of the candidate set, not a post-selection
        # decoration. Filter before ranking and max_pages truncation so a bad
        # high-ranked page cannot consume a slot that a lower-ranked checked
        # page could legitimately fill.
        by_url = {
            url: page
            for url, page in by_url.items()
            if page_check_allows_client_plan(page.check)
        }

    if not by_url:
        return []

    ordered = _order_candidate_pages(list(by_url.values()), home=home)
    selected = _truncate_selected_pages(
        ordered,
        max_pages=max_pages,
        home=home,
        by_url=by_url,
        required_urls={_norm_url(url) for url in priority_urls if url},
    )
    if checks_supplied:
        _sync_page_check_evidence(selected)
    return selected


def _order_candidate_pages(
    pages: Sequence[SelectedPage],
    home: str | None,
) -> list[SelectedPage]:
    """Order eligible candidate pages by role priority and sort key."""
    sorted_pages = sorted(pages, key=_page_sort_key)
    by_url = {page.url: page for page in sorted_pages}
    selected: list[SelectedPage] = []
    seen: set[str] = set()

    def add(page: SelectedPage | None) -> None:
        if page is not None and page.url not in seen:
            selected.append(page)
            seen.add(page.url)

    if home and home in by_url:
        add(by_url[home])

    for role in ("priority", "push", "defence"):
        for page in sorted_pages:
            if page.role == role:
                add(page)

    for page in sorted_pages:
        add(page)

    return selected


def _truncate_selected_pages(
    pages: Sequence[SelectedPage],
    *,
    max_pages: int,
    home: str | None,
    by_url: Mapping[str, SelectedPage],
    required_urls: Collection[str] = (),
) -> list[SelectedPage]:
    """Retain required pages and truncate remaining candidates to max_pages."""
    # A supplied priority page may acquire the defence role from TOP-1-3
    # observations. Keep its operator priority without erasing that role (and
    # therefore without enabling exact anchors on a defended page).
    must = [
        page for page in pages
        if page.role in {"homepage", "priority"} or page.url in required_urls
    ]
    rest = [page for page in pages if page not in must]
    room = max(0, max_pages - len(must))
    selected = must + rest[:room]
    if home and home in by_url and by_url[home] not in selected:
        selected = [by_url[home]] + [page for page in selected if page.url != home]
        selected = selected[: max(max_pages, 1)]
    return selected


def _sync_page_check_evidence(pages: Sequence[SelectedPage]) -> None:
    """Synchronize scoring evidence from verified check records."""
    for page in pages:
        # The pre-truncation eligibility filter above guarantees a check.
        # Keep optional scoring evidence synchronized with the selected row.
        assert page.check is not None
        if page.is_commercial is None:
            page.is_commercial = page.check.is_commercial
        if page.page_gap is None:
            page.page_gap = page.check.page_gap


def _page_sort_key(page: SelectedPage) -> tuple[Any, ...]:
    commercial_rank = 0
    if page.is_commercial is True:
        commercial_rank = -1
    elif page.is_commercial is False:
        commercial_rank = 1
    return (commercial_rank, -page.score, page.url)


def _plural(count: int, forms: tuple[str, str, str]) -> str:
    """Russian count agreement: one, few, many."""
    tail_100 = count % 100
    tail_10 = count % 10
    if 11 <= tail_100 <= 14:
        return forms[2]
    if tail_10 == 1:
        return forms[0]
    if 2 <= tail_10 <= 4:
        return forms[1]
    return forms[2]


def _strategy_basis(*, visibility: bool, has_fast_or_top: bool, has_top: bool = False) -> str:
    if not visibility:
        return _BASIS_NO_VISIBILITY
    parts = [_BASIS_FAST_WINS] if has_fast_or_top else []
    if has_top:
        parts.append(_BASIS_TOP_DEFENCE)
    return " ".join(parts) if parts else _BASIS_NO_POSITION


def _first_month_schedule(
    now: set[str], home: str | None, plan_only: tuple[int, int]
) -> str:
    """Month 1 wording, true to the first-month plan it sits next to.

    ``plan_only`` is (pages every tariff links, pages some tariff links) that
    month 1 does not list. Then month 1 only opens the queue, and the comment
    says how far each tariff's plan reaches beyond it.
    """
    sections = len(now - ({home} if home else set()))
    noun = _plural(sections, _PLURAL_SECTION)
    common, anywhere = plan_only
    if not anywhere:
        template = _SCHEDULE_FIRST_WITH_HOME if home in now else _SCHEDULE_FIRST_NO_HOME
        return template.format(count=sections, noun=noun)
    template = (
        _SCHEDULE_FIRST_OPENS_WITH_HOME if home in now else _SCHEDULE_FIRST_OPENS_NO_HOME
    )
    if not common:
        wider = _SCHEDULE_FIRST_PLAN_WIDER_SOME
    else:
        wider = (
            _SCHEDULE_FIRST_PLAN_WIDER if common == anywhere
            else _SCHEDULE_FIRST_PLAN_WIDER_SOME_MORE
        ).format(count=common, noun=_plural(common, _PLURAL_PAGE_DATIVE))
    return f"{template.format(count=sections, noun=noun)} {wider}"


def _strategy_month_comment(
    index: int,
    *,
    current: Sequence[str],
    previous: Sequence[str],
    seen_before: set[str],
    home: str | None,
    basis: str,
    plan_only: tuple[int, int] = (0, 0),
) -> str:
    """Say what this month does with the page queue, then on what evidence."""
    now = set(current)
    before = set(previous)
    if index == 1:
        schedule = _first_month_schedule(now, home, plan_only)
    elif now == before:
        schedule = _SCHEDULE_UNCHANGED.format(index=index)
    else:
        fresh = now - seen_before
        returning = (now & seen_before) - before
        parts: list[str] = []
        kept = len(now & before)
        if kept:
            parts.append(
                _SCHEDULE_CONTINUE.format(count=kept, noun=_plural(kept, _PLURAL_PAGE))
            )
        if fresh:
            parts.append(
                _SCHEDULE_FRESH.format(
                    count=len(fresh), noun=_plural(len(fresh), _PLURAL_FRESH_SECTION)
                )
            )
        if returning:
            parts.append(
                _SCHEDULE_RETURN.format(
                    count=len(returning),
                    noun=_plural(len(returning), _PLURAL_PAGE_DATIVE),
                )
            )
        schedule = f"Месяц {index}: " + ", ".join(parts) + "."
    text = f"{schedule} {basis}"
    if index == STRATEGY_MONTHS:
        text = f"{text} {_SCHEDULE_FINAL_MONTH}"
    return text


def _strategy_has_position(page: SelectedPage, lo: int, hi: int) -> bool:
    return any(
        _norm_url(hit.url) == _norm_url(page.url)
        and hit.position is not None and lo <= hit.position <= hi
        for hit in page.keywords
    )


def _strategy_intro(
    *,
    pool: Sequence[SelectedPage],
    visibility: bool,
    has_fast_or_top: bool,
    authored_labels: bool = False,
    missing_names: bool = False,
) -> str:
    intro_body = (
        _STRATEGY_INTRO
        if visibility and has_fast_or_top
        else _STRATEGY_INTRO_NO_VISIBILITY
    )
    if authored_labels:
        intro_body += _STRATEGY_INTRO_AUTHORED_LABELS
    if missing_names:
        intro_body += _STRATEGY_INTRO_MISSING_NAMES
    if not pool:
        empty = _STRATEGY_EMPTY_WITH_QUERIES if visibility else _STRATEGY_EMPTY_NO_QUERIES
        return empty + " " + intro_body
    if not visibility:
        return (
            "В сохранённом сборе нет измеренных органических запросов; "
            "страницы взяты из структуры сайта. " + intro_body
        )
    return intro_body


def _exact_shortfall_text(
    shortfalls: Sequence[tuple[str, Mapping[str, Any]]],
) -> str:
    """The document-wide rule behind a missed exact band, without the figures.

    The realised share of an affected tariff is disclosed beside its own rows
    on the plan sheet, so repeating the numbers here would only risk drift.
    """
    if not shortfalls:
        return ""
    tariffs = int(shortfalls[0][1].get("tariffs") or len(shortfalls))
    reasons = [str(item.get("reason") or "allocation") for _, item in shortfalls]
    say = _ShortfallPhrasing(reasons, tariffs)
    parts = [_EXACT_SHORTFALL_HEAD]
    if any(int(item.get("plan_defended") or 0) for _, item in shortfalls):
        parts.append(_EXACT_SHORTFALL_DEFENDED)
    parts += _wording_sentences(say)
    if "wording_and_allocation" in reasons:
        item = next(item for _, item in shortfalls if item.get("reason") == "wording_and_allocation")
        pages, worded = int(item["plan_pages"]), int(item["plan_worded"])
        parts.append(say.opening(
            _EXACT_SHORTFALL_WORDING_AND_ALLOCATION, "wording_and_allocation",
            worded=worded, pages=pages, pages_noun=_plural(pages, _PLURAL_PAGE_GENITIVE),
        ))
    if "allocation" in reasons:
        parts.append(say.opening(_EXACT_SHORTFALL_ALLOCATION, "allocation"))
    return "".join(parts)


def _band_overflow_text(
    overflows: Sequence[tuple[str, Mapping[str, Any]]], *, tariffs: int,
) -> str:
    """Why a class ends above its 9.3 band, once per class, without the figures.

    The figures for each tariff are on the plan sheet beside its rows.
    """
    if not overflows:
        return ""
    parts: list[str] = []
    for cls in ("unanchored", "partial", "brand", "exact"):
        hit = sum(1 for _, item in overflows if cls in item)
        if not hit:
            continue
        scope = "" if hit == tariffs else _EXACT_SHORTFALL_SOME_TARIFFS
        text = (
            f"{scope}доля {_BAND_OVERFLOW_CLASS[cls]} выше целевого диапазона: "
            f"{_BAND_OVERFLOW_CAUSE[cls]}"
        )
        parts.append(f" {text[0].upper()}{text[1:]}")
    return _BAND_OVERFLOW_HEAD + "".join(parts)


class _ShortfallPhrasing:
    """Scope a cause to every tariff or to some, and fill the shared nouns."""

    def __init__(self, reasons: Sequence[str], tariffs: int) -> None:
        self.reasons = list(reasons)
        self.tariffs = tariffs

    def everywhere(self, *group: str) -> bool:
        return len(self.reasons) == self.tariffs and all(r in group for r in self.reasons)

    def opening(self, template: str, *group: str, **values: Any) -> str:
        if not self.everywhere(*group):
            return template.format(scope=_EXACT_SHORTFALL_SOME_TARIFFS, **values)
        text = template.format(scope="", **values)
        return f" {text[1].upper()}{text[2:]}"


def _wording_sentences(say: _ShortfallPhrasing) -> list[str]:
    parts: list[str] = []
    if "wording" in say.reasons:
        parts.append(say.opening(_EXACT_SHORTFALL_WORDING, "wording"))
    if "home_only" in say.reasons:
        parts.append(say.opening(_EXACT_SHORTFALL_HOME_ONLY, "home_only"))
    return parts


def _strategy_capacity(monthly_links: int) -> int:
    """Bound the later monthly focus using the smallest positive tariff.

    The strategy is shared across the four tariffs, so later focus windows
    use the smallest bought volume and the existing 4-8 slot range. Month 1
    separately lists every actual placement URL, including any additional
    pages reached only by a larger tariff after integer allocation.
    """
    if monthly_links <= 0:
        return STRATEGY_PAGES_MIN
    fits = monthly_links // STRATEGY_MIN_LINKS_PER_PAGE
    return max(STRATEGY_PAGES_MIN, min(STRATEGY_PAGES_MAX, fits))


def _strategy_queue(
    pool: Sequence[SelectedPage],
    priority_urls: Sequence[str],
    home: str | None,
) -> list[str]:
    """The operator priority order first, then the remaining ranked pool."""
    in_pool = {page.url for page in pool}
    queue: list[str] = []
    for raw in priority_urls:
        if not raw:
            continue
        url = _norm_url(raw)
        if url in in_pool and url != home and url not in queue:
            queue.append(url)
    for page in pool:
        if page.url != home and page.url not in queue:
            queue.append(page.url)
    return queue


def _pad_to_floor(picked: list[str], pool: Sequence[SelectedPage]) -> list[str]:
    """keeps 4-8 slots. Fewer pages exist only by repeating them."""
    if not picked:
        return []
    cycle = [page.url for page in pool if page.url]
    if not cycle:
        return picked[:STRATEGY_PAGES_MAX]
    out = list(picked)
    while len(out) < STRATEGY_PAGES_MIN:
        out.append(cycle[len(out) % len(cycle)])
    return out[:STRATEGY_PAGES_MAX]


def _strategy_schedule(
    *,
    pool: Sequence[SelectedPage],
    priority_urls: Sequence[str],
    home: str | None,
    monthly_links: int,
) -> list[list[str]]:
    """Advance a capacity-sized window along the priority queue, month by month.

    The homepage holds a slot every month because it carries a fixed share of
    the volume. The window advances by the step that covers the whole
    queue once across the six months, never by more than the window itself; a
    short queue simply wraps, and then a month legitimately repeats an earlier
    one. A queue longer than six windows lists its first six windows of pages.
    """
    if not pool:
        return [[] for _ in range(STRATEGY_MONTHS)]
    queue = _strategy_queue(pool, priority_urls, home)
    # The caller decides whether the homepage is admitted; when it passes one,
    # it holds a slot every month even if it never scored as a page.
    home_slots = 1 if home else 0
    capacity = _strategy_capacity(monthly_links)
    window = min(max(capacity - home_slots, 1), len(queue)) if queue else 0
    # A step wider than the window would skip queue positions every month. When
    # six windows cannot hold the queue, advance by whole windows: that lists
    # six times the window distinct pages, the most the slots allow, in order.
    step = max(1, min(window, -(-len(queue) // STRATEGY_MONTHS))) if queue else 1
    schedule = [
        _strategy_urls_for_month(
            month_index=index,
            pool=pool,
            queue=queue,
            home=home if home_slots else None,
            window=window,
            step=step,
        )
        for index in range(1, STRATEGY_MONTHS + 1)
    ]
    # A full small pool otherwise rotates without changing the work. Where
    # measured position groups differ, intermediate months can focus on a
    # smaller permitted subset. Large queues retain the existing coverage
    # windows; a sparse pool is never padded with invented pages.
    if len(queue) == window and len(set(schedule[0])) > STRATEGY_PAGES_MIN:
        _focus_complete_pool(schedule, pool, priority_urls, home, capacity)
    return schedule


def _focus_complete_pool(
    schedule: list[list[str]],
    pool: Sequence[SelectedPage],
    priority_urls: Sequence[str],
    home: str | None,
    capacity: int,
) -> None:
    """Select intermediate page priorities from observed query groups only."""
    queue = _strategy_queue(pool, priority_urls, home)
    by_url: dict[str, SelectedPage] = {}
    for page in pool:
        by_url.setdefault(page.url, page)
    hits = {url: _page_keyword_hits(url, by_url[url], ()) for url in queue}
    groups = {_position_group(hit.position) for own in hits.values() for hit in own}
    if len(groups - {"other"}) < 2:
        return
    priorities = [url for raw in priority_urls if raw and (url := _norm_url(raw)) in queue]
    priorities = list(dict.fromkeys(priorities))
    home_slots = int(home is not None)
    focus_size = min(capacity, max(
        STRATEGY_PAGES_MIN,
        (len(queue) + home_slots + 1) // 2,
        len(priorities) + home_slots,
    ))
    for index in range(2, STRATEGY_MONTHS):
        order = _phase_groups(index)

        def rank(url: str) -> tuple[Any, ...]:
            own = hits[url]
            group_index = min(
                (order.index(_position_group(hit.position)) for hit in own),
                default=len(order) - 1,
            )
            preferred = [hit for hit in own if _position_group(hit.position) == order[group_index]]
            demand = max((hit.volume for hit in preferred if hit.volume is not None), default=-1)
            return (
                priorities.index(url) if url in priorities else len(priorities),
                group_index,
                index == 4 and url in schedule[2],
                -demand,
                queue.index(url),
            )

        picked = ([home] if home else []) + sorted(queue, key=rank)[: focus_size - home_slots]
        schedule[index - 1] = picked


def _first_month_allocated_urls(
    pool: Sequence[SelectedPage],
    first_month_urls: Sequence[Collection[str]],
    priority_urls: Sequence[str],
    home: str | None,
) -> list[str]:
    """List the complete actual allocation without the later-month ceiling."""
    allocated = {_norm_url(url) for urls in first_month_urls for url in urls if url}
    available = {_norm_url(page.url) for page in pool}
    if allocated - available:
        raise ValueError("first-month allocation has no selected page evidence")
    queue = ([home] if home else []) + _strategy_queue(pool, priority_urls, home)
    picked = list(dict.fromkeys(_norm_url(url) for url in queue if _norm_url(url) in allocated))
    # Retain the historical four-slot floor by repeating only allocated pages.
    # Do not reuse _pad_to_floor: it may add unallocated pages and caps at eight.
    cycle = list(picked)
    while picked and len(picked) < STRATEGY_PAGES_MIN:
        picked.append(cycle[len(picked) % len(cycle)])
    return picked


def _strategy_urls_for_month(
    *,
    month_index: int,
    pool: Sequence[SelectedPage],
    queue: Sequence[str],
    home: str | None,
    window: int,
    step: int,
) -> list[str]:
    """One month of the schedule: the homepage slot plus this month's window."""
    picked = [home] if home else []
    if queue:
        start = ((month_index - 1) * step) % len(queue)
        for offset in range(window):
            url = queue[(start + offset) % len(queue)]
            if url not in picked:
                picked.append(url)
    return _pad_to_floor(picked, pool)


def _plan_pages_outside_month_one(
    schedule: Sequence[Sequence[str]], first_month_urls: Sequence[Collection[str]]
) -> tuple[int, int]:
    """Pages every tariff's plan, and some tariff's plan, links beyond month 1."""
    if not schedule or not first_month_urls:
        return 0, 0
    listed = {_norm_url(url) for url in schedule[0] if url}
    beyond = [{_norm_url(url) for url in urls if url} - listed for urls in first_month_urls]
    return len(set.intersection(*beyond)), len(set.union(*beyond))


def _unlisted_text(unlisted: Sequence[str], linked_urls: Collection[str]) -> str:
    """Name the queued pages no month could hold, and what the plan does with them."""
    if not unlisted:
        return ""
    many = len(unlisted) > 1
    template = _STRATEGY_FINAL_UNLISTED_MANY if many else _STRATEGY_FINAL_UNLISTED_ONE
    linked = {_norm_url(url) for url in linked_urls}
    hits = [url in linked for url in unlisted]
    tail = (
        _UNLISTED_LINKED[all(hits)][int(many)]
        if all(hits) or not any(hits)
        else _UNLISTED_PARTLY_LINKED
    )
    return template.format(urls=", ".join(unlisted)) + tail


def _strategy_final_text(
    schedule: Sequence[Sequence[str]],
    *,
    plan_only: tuple[int, int],
    unlisted: Sequence[str] = (),
    linked_urls: Collection[str] = (),
) -> str:
    """The closing note states only what this schedule and plan actually do."""
    text = _STRATEGY_FINAL
    first = set(schedule[0]) if schedule else set()
    if any(set(month) != first for month in schedule[1:]):
        months_listed = Counter(url for month in schedule for url in set(month))
        stays = all(count >= 2 for count in months_listed.values())
        text += _STRATEGY_FINAL_PACING + (_STRATEGY_FINAL_PACING_STAYS if stays else ".")
    if plan_only[1]:
        text += _STRATEGY_FINAL_PLAN_WIDER
    text += _unlisted_text(unlisted, linked_urls)
    return text + _STRATEGY_FINAL_REPEATS


def _build_strategy(
    *,
    pages: Sequence[SelectedPage],
    keywords: Sequence[KeywordHit],
    homepage_url: str | None,
    visibility: bool,
    checks_supplied: bool,
    priority_urls: Sequence[str] = (),
    monthly_links: int = 0,
    exact_shortfalls: Sequence[tuple[str, Mapping[str, Any]]] = (),
    band_overflows: Sequence[tuple[str, Mapping[str, Any]]] = (),
    first_month_urls: Sequence[Collection[str]] = (),
) -> dict[str, Any]:
    (
        home,
        pool,
        observed,
        has_fast_or_top,
        schedule,
        plan_only,
    ) = _construct_strategy_schedule(
        pages=pages,
        keywords=keywords,
        homepage_url=homepage_url,
        priority_urls=priority_urls,
        monthly_links=monthly_links,
        first_month_urls=first_month_urls,
    )
    months = _strategy_month_loop(
        schedule=schedule,
        pool=pool,
        keywords=keywords,
        checks_supplied=checks_supplied,
        home=home,
        visibility=visibility,
        plan_only=plan_only,
        observed=observed,
    )
    return _assemble_strategy_document(
        pool=pool,
        observed=observed,
        has_fast_or_top=has_fast_or_top,
        schedule=schedule,
        plan_only=plan_only,
        months=months,
        home=home,
        visibility=visibility,
        priority_urls=priority_urls,
        first_month_urls=first_month_urls,
        exact_shortfalls=exact_shortfalls,
        band_overflows=band_overflows,
    )


def _construct_strategy_schedule(
    *,
    pages: Sequence[SelectedPage],
    keywords: Sequence[KeywordHit],
    homepage_url: str | None,
    priority_urls: Sequence[str],
    monthly_links: int,
    first_month_urls: Sequence[Collection[str]],
) -> tuple[
    str | None,
    list[SelectedPage],
    list[KeywordHit],
    bool,
    list[list[str]],
    tuple[int, int],
]:
    home = _norm_url(homepage_url) if homepage_url else None
    pool = list(pages)
    observed = [hit for page in pool for hit in _page_keyword_hits(page.url, page, keywords)]
    has_fast_or_top = any(
        hit.position is not None and 1 <= hit.position <= FAST_WIN_HI for hit in observed
    )
    schedule = _strategy_schedule(
        pool=pool,
        priority_urls=priority_urls,
        home=home,
        monthly_links=monthly_links,
    )
    if first_month_urls:
        schedule[0] = _first_month_allocated_urls(pool, first_month_urls, priority_urls, home)
    plan_only = _plan_pages_outside_month_one(schedule, first_month_urls)

    return (
        home,
        pool,
        observed,
        has_fast_or_top,
        schedule,
        plan_only,
    )


def _strategy_month_loop(
    *,
    schedule: list[list[str]],
    pool: list[SelectedPage],
    keywords: Sequence[KeywordHit],
    checks_supplied: bool,
    home: str | None,
    visibility: bool,
    plan_only: tuple[int, int],
    observed: list[KeywordHit],
) -> list[dict[str, Any]]:
    months: list[dict[str, Any]] = []
    previous: list[str] = []
    seen_before: set[str] = set()
    for index, chosen in enumerate(schedule, start=1):
        month_pages = [
            _strategy_page(
                url,
                next((item for item in pool if item.url == url), None),
                keywords,
                checks_supplied,
                home=home,
                month_index=index,
            )
            for url in chosen
        ]
        positions = [query.get("position") for page in month_pages for query in page["queries"]]
        basis = _strategy_basis(
            visibility=visibility,
            has_fast_or_top=any(position is not None and ZONE_LO <= position <= FAST_WIN_HI for position in positions),
            has_top=any(position is not None and 1 <= position <= TOP_DEFENCE_HI for position in positions),
        )
        comment = _strategy_month_comment(
            index,
            current=chosen,
            previous=previous,
            seen_before=seen_before,
            home=home,
            basis=basis,
            plan_only=plan_only,
        )
        comment += _strategy_query_focus(month_pages, home=home, month_index=index, seen_before=seen_before)
        comment += _strategy_focus_comment(index, month_pages, months[-1]["pages"] if months else [], observed)
        months.append(
            {
                "month_index": index,
                "pages": month_pages,
                "comment": comment,
            }
        )
        seen_before |= set(chosen)
        previous = chosen

    return months


def _assemble_strategy_document(
    *,
    pool: list[SelectedPage],
    observed: list[KeywordHit],
    has_fast_or_top: bool,
    schedule: list[list[str]],
    plan_only: tuple[int, int],
    months: list[dict[str, Any]],
    home: str | None,
    visibility: bool,
    priority_urls: Sequence[str],
    first_month_urls: Sequence[Collection[str]],
    exact_shortfalls: Sequence[tuple[str, Mapping[str, Any]]],
    band_overflows: Sequence[tuple[str, Mapping[str, Any]]],
) -> dict[str, Any]:
    # A page shows our wording only when it has no measured query of its own;
    # a measured keyword without position or volume is still the vendor's.
    measured_urls = {_norm_url(hit.url) for hit in observed if hit.keyword and hit.url}
    authored_labels = any(
        _norm_url(page["url"]) not in measured_urls
        for month in months
        for page in month["pages"]
    )
    listed = {url for month in schedule for url in month}
    final_comment = _strategy_final_text(
        schedule,
        plan_only=plan_only,
        unlisted=[
            url for url in _strategy_queue(pool, priority_urls, home) if url not in listed
        ],
        linked_urls=set().union(*first_month_urls) if first_month_urls else set(),
    )
    if not visibility:
        final_comment += _STRATEGY_FINAL_AUTHORED_ANCHORS
    anchor_notes = _exact_shortfall_text(exact_shortfalls) + _band_overflow_text(
        band_overflows, tariffs=sum(bool(urls) for urls in first_month_urls)
    )
    if anchor_notes:
        final_comment += anchor_notes + _EXACT_SHORTFALL_POINTER
    return {
        "intro": _strategy_intro(
            pool=pool,
            visibility=visibility,
            has_fast_or_top=has_fast_or_top,
            authored_labels=authored_labels,
            missing_names=_names_missing(months, home, measured_urls),
        ),
        "months": months,
        "final_comment": final_comment,
    }


def _strategy_query_focus(
    pages: Sequence[Mapping[str, Any]], *, home: str | None, month_index: int, seen_before: Collection[str],
) -> str:
    """Connect each phase to an observed homepage query and a current-page query."""
    focus: list[str] = []
    seen: set[str] = set()
    for page in sorted(pages, key=lambda page: page["url"] != home):
        url = str(page["url"])
        if url in seen:
            continue
        seen.add(url)
        measured = [query for query in page["queries"] if (query.get("position") or 0) >= 1]
        if not measured:
            continue
        eligible = [query for query in measured if query["position"] > TOP_DEFENCE_HI]
        query = max(eligible or measured, key=lambda query: (query.get("volume") or 0, -query["position"]))
        label = "Главная страница" if url == home else f"Страница {url}"
        details = f"позиция {query['position']}"
        if query.get("volume") is not None:
            details += f", частотность {query['volume']}"
        action = {
            1: "начинаем усиливать запрос",
            2: "продолжаем усиливать запрос",
            3: "добавляем ссылки под запрос",
            4: "повторяем размещения под запрос",
            5: "закрепляем поддержку запроса",
            6: "оцениваем результат по запросу",
        }[month_index]
        if url not in seen_before and month_index != 6:
            action = "начинаем усиливать запрос"
        if query["position"] <= TOP_DEFENCE_HI:
            action = "поддерживаем безанкорными ссылками запрос"
        focus.append(f'{label}: {action} "{query["keyword"]}"; текущие показатели: {details}.')
        if len(focus) == 2:
            break
    if not focus:
        return " Измеренных запросов с позициями для этих страниц нет."
    return " " + " ".join(focus)


def _names_missing(
    months: Sequence[Mapping[str, Any]], home: str | None, measured_urls: Collection[str],
) -> bool:
    """True when an internal page can only be identified by its address."""
    return any(
        page["url"] != home
        and _norm_url(page["url"]) not in measured_urls
        for month in months
        for page in month["pages"]
    )


def _strategy_queries(
    url: str, hits: Sequence[KeywordHit], *, home: str | None = None,
    month_index: int | None = None,
) -> list[dict[str, Any]]:
    """Client-visible queries for one strategy page, never empty.

    Known positions lead, then position ascending and volume descending; the
    first row of a repeated keyword keeps its metadata.
    """

    queries: list[dict[str, Any]] = []
    seen: set[str] = set()
    ordered = sorted(
        hits,
        key=lambda hit: (
            hit.position is None,
            hit.position or 10**6,
            -(hit.volume or 0),
        ),
    )
    for hit in ordered:
        if _norm_url(hit.url) != _norm_url(url) or not hit.keyword or hit.keyword in seen:
            continue
        seen.add(hit.keyword)
        item: dict[str, Any] = {"keyword": hit.keyword}
        if hit.position is not None:
            item["position"] = hit.position
        if hit.volume is not None:
            item["volume"] = hit.volume
        queries.append(item)
    if not queries:
        # No measured query exists for this page. Name the page in Russian and
        # leave position and volume absent; a transliterated slug must never
        # stand where a measured query belongs.
        queries.append({"keyword": _ru_page_title(url, is_home=url == home)})
    selected = _select_strategy_queries(queries, month_index)
    if url == home:
        eligible = [query for query in queries if (query.get("position") or 0) > TOP_DEFENCE_HI]
        if eligible:
            priority = max(eligible, key=lambda query: (query.get("volume") or 0, -query["position"]))
            if priority not in selected:
                selected = [*selected, priority]
    return selected


def _position_group(position: int | None) -> str:
    if position is not None:
        if 1 <= position <= TOP_DEFENCE_HI:
            return "defence"
        if ZONE_LO <= position <= FAST_WIN_HI:
            return "fast"
        if FAST_WIN_HI < position <= ZONE_HI:
            return "competitive"
    return "other"


def _phase_groups(month_index: int) -> tuple[str, ...]:
    if month_index in (3, 4):
        return "competitive", "fast", "other", "defence"
    if month_index == 5:
        return "defence", "fast", "competitive", "other"
    return "fast", "defence", "competitive", "other"


def _select_strategy_queries(
    queries: list[dict[str, Any]], month_index: int | None,
) -> list[dict[str, Any]]:
    """Choose a useful measured focus, with full inventory in months 1 and 6.

    Position groups are observations, never predictions. The first and second
    halves of an expansion group give months 3 and 4 complementary work; when
    only one query exists it legitimately repeats. All source metrics stay on
    their original query row, including explicit zero and missing volume.
    """
    if month_index not in (2, 3, 4, 5) or len(queries) <= 1:
        return queries
    ordered = sorted(queries, key=lambda query: (
        query.get("volume") is None,
        -(query.get("volume") or 0),
        query.get("position") is None,
        query.get("position") or 10**6,
        query["keyword"],
    ))
    for group in _phase_groups(month_index):
        preferred = [query for query in ordered if _position_group(query.get("position")) == group]
        if preferred:
            half = (len(preferred) + 1) // 2
            return preferred[half:] if month_index == 4 and len(preferred) > 1 else preferred[:half]
    return queries


def _strategy_focus_comment(
    index: int,
    current: Sequence[Mapping[str, Any]],
    previous: Sequence[Mapping[str, Any]],
    observed: Sequence[KeywordHit],
) -> str:
    """Describe actual query selection without asserting future measurements."""
    observed_keys = {(_norm_url(hit.url), hit.keyword) for hit in observed if hit.keyword}

    def selected(rows: Sequence[Mapping[str, Any]]) -> set[tuple[str, str]]:
        return {
            (_norm_url(str(page["url"])), query["keyword"])
            for page in rows for query in page["queries"]
        } & observed_keys

    now, before = selected(current), selected(previous)
    if index == 1:
        if not now:
            return (
                " Для перечисленных страниц измеренных запросов нет; "
                "адреса в таблице не являются запросами. "
                "Количества ссылок указаны в плане размещений."
            )
        return (
            " Показанные измеренные запросы взяты из исходного сбора; "
            "позиции и частотность указаны только там, где они измерены. "
            "Количества ссылок указаны в плане размещений."
        )
    if index == STRATEGY_MONTHS:
        if not now:
            return (
                " Для перечисленных страниц измеренных запросов нет. "
                "Проверьте актуальность страниц; для подбора запросов и оценки "
                "их позиций и частотности нужен отдельный разрешённый сбор."
            )
        return (
            " Для страниц с измеренными запросами полный набор запросов исходного сбора служит "
            "списком для повторной проверки. Новые позиции и частотность здесь не прогнозируются; "
            "новый сбор требует отдельного разрешения."
        )
    current_urls = {_norm_url(str(page["url"])) for page in current}
    inventory = {key for key in observed_keys if key[0] in current_urls}
    movement = _strategy_focus_movement(index, now, before, inventory)
    groups = {
        _position_group(query.get("position"))
        for page in current for query in page["queries"]
        if (_norm_url(str(page["url"])), query["keyword"]) in now
    }
    names = {
        "fast": "позиции 4-10",
        "competitive": "позиции 11-20",
        "defence": "позиции 1-3",
        "other": "остальные имеющиеся наблюдения",
    }
    named = [names[group] for group in _phase_groups(index) if group in groups]
    if named:
        movement += " Основа текущего фокуса: " + ", ".join(named) + "."
    return movement


def _strategy_focus_movement(
    index: int,
    now: set[tuple[str, str]],
    before: set[tuple[str, str]],
    inventory: set[tuple[str, str]],
) -> str:
    """Describe movement using only the selected and observed query identities."""
    if not now:
        movement = " Для этих страниц измеренных запросов нет; сохраняем работу с URL и брендом без придуманных показателей."
    elif now == before and now == inventory:
        movement = " Набор измеренных запросов ограничен; повторяем доступный фокус без добавления новых показателей."
    elif now == before:
        movement = " Повторно усиливаем выбранную группу запросов, сохраняя исходные позиции и частотность в таблице."
    elif index == 2:
        movement = " В фокусе первичное усиление выбранных запросов; внутри группы выше стоят запросы с большей известной частотностью."
    elif index in (3, 4):
        movement = (
            " Фокус переносим на другие запросы исходного сбора, сохраняя связь с их страницами."
            if now - before else
            " Сужаем фокус до части ранее выбранных запросов исходного сбора."
        )
    else:
        movement = " Закрепляем работу по выбранным запросам перед итоговой проверкой."
    return movement


def _page_keyword_hits(
    url: str, page: SelectedPage | None, keywords: Sequence[KeywordHit],
) -> list[KeywordHit]:
    key = _norm_url(url)
    hits = [
        hit for hit in page.keywords
        if _norm_url(page.url) == key and _norm_url(hit.url) == key
    ] if page is not None else []
    return hits or [hit for hit in keywords if _norm_url(hit.url) == key]


def _strategy_check_evidence(check: PageCheck) -> dict[str, Any]:
    """Page-check evidence in published key order, omitting unmeasured fields."""

    evidence: dict[str, Any] = {}
    if check.response_code is not None:
        evidence["response_code"] = check.response_code
    if check.indexable is not None:
        evidence["indexable"] = check.indexable
    if check.has_redirect is not None:
        evidence["has_redirect"] = check.has_redirect
    if check.checked_at:
        evidence["checked_at"] = check.checked_at
    return evidence


def _strategy_page(
    url: str,
    page: SelectedPage | None,
    keywords: Sequence[KeywordHit],
    checks_supplied: bool,
    *,
    home: str | None = None,
    month_index: int | None = None,
) -> dict[str, Any]:
    hits = _page_keyword_hits(url, page, keywords)
    out: dict[str, Any] = {
        "url": url,
        "queries": _strategy_queries(url, hits, home=home, month_index=month_index),
    }
    if checks_supplied and page is not None and page.check is not None:
        out.update(_strategy_check_evidence(page.check))
    return out
