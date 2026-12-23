# Workflow accounting

Status: ready_with_missing_metrics. Registered sources only; estimates are not billing.

- 1 event has no list price.

UTC window: [None, None). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: 0.166667; known subtotal: 0.166667.
Project activity hours: 0.166667; parallelism: 1.000000.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| label=unlabeled, provider=test | 1 | 0.166667 | 10 | 2 | unpriced | unpriced |

List estimates:

- unpriced.
- Unpriced events: 1; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.
- Labels: 1 unlabeled event; 0 matched more than one label.

For field-level coverage and provenance, use the JSON report.
