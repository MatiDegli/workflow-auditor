# Workflow accounting

Status: ready_with_missing_metrics. Registered sources only; estimates are not billing.

- 1 agent or aggregate has no activity evidence, so agent-hours are blank.
- 1 aggregate crosses a date boundary and is withheld.

UTC window: [2026-10-20T10:00:00+00:00, 2026-10-20T11:00:00+00:00). Unbounded endpoints are null.

Activity method: observed_own_intervals_v1. Parallel agents add to agent-hours.
Agent-hours: unknown; known subtotal: 0.000000.
Project activity hours: unknown; parallelism: unknown.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |

List estimates:

- no events.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 1.
- Omitted by time/boundary/filter: {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 1, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: False. Use the global summary when false.
- Crossing aggregates are withheld from tokens and prices, never prorated; agent-hours stay blank unless they carry their own activity evidence.

For field-level coverage and provenance, use the JSON report.
