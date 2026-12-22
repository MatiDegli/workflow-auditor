# Period comparison

## Before

# Workflow accounting

Status: ready. Registered sources only; estimates are not billing.

UTC window: [2026-10-20T10:00:00+00:00, 2026-10-20T11:00:00+00:00). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: 0.166667; known subtotal: 0.166667.
Project activity hours: 0.166667; parallelism: 1.000000.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| repo=repo, provider=test, role=builder | 1 | 0.166667 | 100 | 10 | test_units 0.000120–0.000120 | test_units 0.000720–0.000720 |

List estimates:

- test_units: 0.000120–0.000120; per agent-hour: 0.000720–0.000720.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 3, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.

For field-level coverage and provenance, use the JSON report.

## After

# Workflow accounting

Status: ready. Registered sources only; estimates are not billing.

UTC window: [2026-10-20T11:00:00+00:00, 2026-10-20T12:00:00+00:00). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: 0.166667; known subtotal: 0.166667.
Project activity hours: 0.166667; parallelism: 1.000000.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| repo=repo, provider=test, role=builder | 3 | 0.166667 | 700 | 30 | test_units 0.000625–0.000625 | test_units 0.003750–0.003750 |

List estimates:

- test_units: 0.000625–0.000625; per agent-hour: 0.003750–0.003750.
- Unpriced events: 0; zero-usage events priced at 0: 1.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 1, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.

For field-level coverage and provenance, use the JSON report.

Activity-normalized consumption; outcome efficiency requires accepted-result evidence.
