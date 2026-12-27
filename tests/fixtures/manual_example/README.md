# Manual Example Fixture

Synthetic offline reference fixture covering the full backlink-planning pipeline:

- `raw.json` — collected client and competitor backlink/metric inputs (`client-gaming.example` and peers).
- `analysis.json` — competitor average metrics, anomalies, and link-type share calculations.
- `tariffs.json` — tariff tier selection and budget allocation output.
- `plan.json` — month-by-month link placement schedule.
- `expected.json` — workbook cell reference snapshot for regression testing.

All domains in this fixture use RFC 2606 `.example` names.
