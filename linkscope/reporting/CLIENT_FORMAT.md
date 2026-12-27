# Reference-template client format

`python tools/render_report.py SOURCE.xlsx CANDIDATE.xlsx` projects a
validated canonical report into six visible client worksheets. The employee
HTTP download uses the same projection after canonical ownership, readiness,
run/report binding, size and hash checks. Direct Manager download, the legacy
nine-sheet report, saved-report validator, schemas and completed jobs retain
their contracts. No source collection, inference, publication or approval is
performed by the projection.

The runtime asset `assets/client_reference.xlsx` is a sanitized style-only
design template, SHA-256
`acf9f3f73db543cea350686b5f8794a73a6df46af7f1bd6dc80fe0d1745ae00e`.
It contains only cell styles, grouped column widths, compact row heights,
merges, view/print geometry, and empty chart prototypes. Every cell value,
formula, comment, hyperlink, source name, client identity, chart series/cache,
and external relationship is absent from the asset.
Its package-data declaration ships the runtime design; no external reference or
artifact directory is needed at runtime.

| Client sheet | Canonical data and reference design regions |
| --- | --- |
| Дашборд | Analysis rows 3/4/6/7/8/11 populate reference KPI cards A4:K7. Configured tiers occupy the dynamic tariff grid. The benchmark tier first-month rows follow in the A/B:E/F:H/I plan layout. A compact realistic baseline/benchmark/growth table sits beside the two-series traffic chart; the following blocks move with plan length. |
| Конкуренты | Canonical comparison columns are reordered into client/reference/gap/mean/mean-gap/peers. The compact matrix of the actual source DR intervals precedes all original bounds, counts, shares and source explanations. Peer count controls matrix width. |
| Типы доноров | Reference-like full-sample shares, nonspam sample counts and full-population estimates precede the complete original paired count/share evidence and tariff denominator basis. Missing estimates or competitor means remain unavailable. |
| Прогноз | Baseline plus configured tiers times four scenarios occupy the reference transposed grid with all 13 monthly values and their original number formats. Rounded source share labels remain text. Original scenario headers, month-zero label, limitations and delayed-start annotations remain visible below. |
| Тарифы и план | Reference tariff grid and full benchmark inline plan precede all configured original plans, exact-anchor disclosures, source tariff descriptions, capped alternatives and monetary residuals. |
| Стратегия | Reference URL/query/month matrix and month commentary precede intact source strategy details. Monthly totals count distinct URLs, preserving the original semantics. |

Every nonempty canonical cell has an accessible destination in `CellProjectionMap`.
`SourceWorkbookSHA256` identifies the exact immutable input bytes, and
`ReportFormat` records `client-six-sheet-v1`. Identical semantic labels can share
a destination: for example the original conclusions' budget heading maps to the
existing dashboard budget heading, while its full narrative remains visible. No
source detail is discarded to achieve density.
Genuinely redundant raw tables are grouped and collapsed by default; all unique
source disclosures and sample denominators stay visible. The groups can be
expanded in Excel or structurally compatible spreadsheet readers.
Internal pointers and hyperlinks are remapped. Ordinary and data-only reloads
validate literal equality and chart references before atomic replacement.

Editorial normalization is confined to known worksheet-reference syntax:
`на листе "SOURCE1" и на листе "SOURCE2"` becomes one mention only when
the two distinct canonical sheet names resolve to the same client sheet.
Same-origin repetitions, different destinations, cell/anchor suffixes and other
prose retain their wording. Standalone source disclosure titles become the
styled dashboard sections themselves, retaining their source bindings and
metadata; exceptionally long titles retain vertically merged prose space.
Raw-identical, undecorated explanatory tail notes shared by the two forecast
source sheets with the same preceding raw tail prose are paired one to one,
with both source cells mapped to that visible note. Within-source multiplicity,
distinct text, tariff context,
emphasized headers, comments, hyperlinks, scenario labels and multi-column
annotations are preserved separately.

The design deliberately corrects reference mistakes. Its purchased forecast
silently selected the anchor tier despite equal sample tariff data; the dashboard now
explicitly compares the benchmark tier and baseline. Its donor chart used numerical
counts as categories; current domains and both actual populations are shown.
Its strategy COUNT formula counted query rows; distinct-page totals survive.
All configured tariffs and all scenario series remain individually identified.

Canonical XLSX does not expose exact unit prices or unrounded scenario weights.
The unit-price field is marked unavailable with an explanation; it is never
recovered by dividing rounded totals. Scenario shares are copied as source text,
without reconstructing weights or adding unsupported weighted forecasts.
Canonical strategy query cells contain joined free text: the query/position/
frequency summary stays intact across B:D instead of ambiguously parsing user
keywords into invented numeric fields. The original detailed wording remains
visible, including measured/formulated and missing-value distinctions.

Reference minima expand only where actual text requires space; long plan URLs,
anchors, narrative and strategy notes span enough rows within Excel's height
limit. KPI values stay left aligned, hints muted and signed gaps colored by
value. Money formats use mandatory decimals only where needed, preserving exact
stored numbers without trailing decimal separators. Currency labels come from
the canonical report. Benchmark labels stay neutral for legacy mean-based
reports. Internal diagnostics, limitations and provisional/client-review labels
remain accessible and retain their authority.

Structural tests compare the source-derived styles and geometry on all six
sheets and check OOXML chart categories/caches, merged layouts, literal-only
cells and absence of active/external parts. These are compatibility evidence for
standard Excel/Google Sheets structures. They do not claim live Google Sheets
rendering. Native Excel side-by-side review at equal scale remains a separate
visual acceptance step; historical readability passes do not establish reference
fidelity.
