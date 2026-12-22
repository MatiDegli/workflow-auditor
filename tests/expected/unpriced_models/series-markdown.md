# Workflow accounting by period

Zone: UTC; every 1h. Registered sources only; estimates are not billing.

UTC range: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Each period is the report over that window; edge periods are clipped to the range.

| Local start | Status | Events | Agent-hours | Input tokens | Output tokens | List estimate |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 2026-10-20T10:00:00+00:00 | ready | 1 | 0.166667 | 100 | 10 | test_units 0.000120–0.000120 |
| 2026-10-20T11:00:00+00:00 | ready | 3 | 0.166667 | 700 | 30 | test_units 0.000625–0.000625 |

`*` marks a period clipped to the range.
For field-level coverage and provenance, use the JSON series report.
