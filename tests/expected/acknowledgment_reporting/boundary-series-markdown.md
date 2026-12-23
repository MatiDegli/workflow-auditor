# Workflow accounting by period

Zone: UTC; every 1h. Registered sources only; estimates are not billing.

Status: ready_with_missing_metrics, in 1 of 1 period.

- 1 agent or aggregate has no activity evidence, so agent-hours are blank.
- 1 aggregate crosses a date boundary and is withheld.

UTC range: [2026-10-20T10:00:00+00:00, 2026-10-20T11:00:00+00:00). Each period is the report over that window; edge periods are clipped to the range.

| Local start | Status | Events | Agent-hours | Input tokens | Output tokens | List estimate |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 2026-10-20T10:00:00+00:00 | ready_with_missing_metrics | 0 | unknown | None | None | no events |

`*` marks a period clipped to the range.
For field-level coverage and provenance, use the JSON series report.
- Crossing aggregates are withheld from tokens and prices, never prorated; agent-hours stay blank unless they carry their own activity evidence.
