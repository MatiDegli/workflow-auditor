# Workflow accounting

Status: ready. Registered sources only; estimates are not billing.

UTC window: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: 0.333333; known subtotal: 0.333333.
Project activity hours: 0.333333; parallelism: 1.000000.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| repo=repo, provider=test, role=builder | 4 | 0.333333 | 800 | 40 | test_units 0.000745–0.000745 | test_units 0.002235–0.002235 |

List estimates:

- test_units: 0.000745–0.000745; per agent-hour: 0.002235–0.002235.
- Unpriced events: 0; zero-usage events priced at 0: 1.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.

For field-level coverage and provenance, use the JSON report.
