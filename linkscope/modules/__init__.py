"""Seven pipeline modules and optional transports.

1. collect.collect          raw.json
2. classify.classify        classified.json
3. analysis.analyze         analysis.json
4. tariffs.compute_tariffs  tariffs.json
5. forecast.run_forecast    forecast.json
6. plan.build_plan          plan.json
7. report.build_workbook    report.xlsx

Before collect, if settings have a transport:
  structure.discover_structure  sitemap / depth-1 menu
  rdap.lookup_domain_age        IANA-selected authoritative RDAP registry

Before plan, if a transport is present:
  pagecheck.check_pages         200 / noindex / redirect
"""
