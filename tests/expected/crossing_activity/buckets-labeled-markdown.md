# Workflow accounting

Status: ready. Registered sources only; estimates are not billing.

UTC window: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: 0.333333; known subtotal: 0.333333.
Project activity hours: 0.333333; parallelism: 1.000000.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| label=task | 2 | 0.333333 | 200 | 40 | test_units 0.000262–0.000262 | test_units 0.000786–0.000786 |

List estimates:

- test_units: 0.000262–0.000262; per agent-hour: 0.000786–0.000786.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.
- Labels: 0 unlabeled events; 1 matched more than one label.

For field-level coverage and provenance, use the JSON report.

# Workflow accounting by period

Zone: UTC; every 1h. Registered sources only; estimates are not billing.

UTC range: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Each period is the report over that window; edge periods are clipped to the range.

| Group | Local start | Status | Events | Agent-hours | Input tokens | Output tokens | List estimate |
| --- | --- | --- | ---: | ---: | ---: | ---: | --- |
| label=task | 2026-10-20T10:00:00+00:00 | ready | 1 | 0.166667 | 100 | 20 | test_units 0.000131–0.000131 |
| label=task | 2026-10-20T11:00:00+00:00 | ready | 1 | 0.166667 | 100 | 20 | test_units 0.000131–0.000131 |

`*` marks a period clipped to the range.
For field-level coverage and provenance, use the JSON series report.

# Workflow accounting by period

Zone: UTC; every 1h. Registered sources only; estimates are not billing.

UTC range: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Each period is the report over that window; edge periods are clipped to the range.

| Local start | Status | Events | Agent-hours | Input tokens | Output tokens | List estimate |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| 2026-10-20T10:00:00+00:00 | ready | 1 | 0.166667 | 100 | 20 | test_units 0.000131–0.000131 |
| 2026-10-20T11:00:00+00:00 | ready | 1 | 0.166667 | 100 | 20 | test_units 0.000131–0.000131 |

`*` marks a period clipped to the range.
For field-level coverage and provenance, use the JSON series report.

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
| label=task | 1 | 0.166667 | 100 | 20 | test_units 0.000131–0.000131 | test_units 0.000786–0.000786 |

List estimates:

- test_units: 0.000131–0.000131; per agent-hour: 0.000786–0.000786.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 1, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.
- Labels: 0 unlabeled events; 1 matched more than one label.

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
| label=task | 1 | 0.166667 | 100 | 20 | test_units 0.000131–0.000131 | test_units 0.000786–0.000786 |

List estimates:

- test_units: 0.000131–0.000131; per agent-hour: 0.000786–0.000786.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 1, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.
- Labels: 0 unlabeled events; 0 matched more than one label.

For field-level coverage and provenance, use the JSON report.

Activity-normalized consumption; outcome efficiency requires accepted-result evidence.

# Workflow accounting

Status: ready. Registered sources only; estimates are not billing.

UTC window: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: 0.000000; known subtotal: 0.000000.
Project activity hours: 0.000000; parallelism: unknown.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |

List estimates:

- no events.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: True. Use the global summary when false.
- Labels: 0 unlabeled events; 0 matched more than one label.

For field-level coverage and provenance, use the JSON report.

# Workflow accounting

Status: ready_with_missing_metrics. Registered sources only; estimates are not billing.

- 1 agent or aggregate has no activity evidence, so agent-hours are blank.

UTC window: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: unknown; known subtotal: 0.000000.
Project activity hours: unknown; parallelism: unknown.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| label=task | 1 | unknown | 100 | 20 | test_units 0.000131–0.000131 | test_units unknown–unknown |

List estimates:

- test_units: 0.000131–0.000131; per agent-hour: unknown–unknown.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 1.
- Omitted by time/boundary/filter: {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 0; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: False. Use the global summary when false.
- Labels: 0 unlabeled events; 1 matched more than one label.

For field-level coverage and provenance, use the JSON report.

# Workflow accounting

Status: partial. Registered sources only; estimates are not billing.

- 1 record in 1 file could not be read, so some use may be missing, dated later or counted under another model. Nothing to fix; acknowledge it to release the totals (README, "Acknowledging a source issue").

UTC window: [2026-10-20T10:00:00+00:00, 2026-10-20T12:00:00+00:00). Unbounded endpoints are null.

Activity method: occupied_request_buckets_v1. Parallel agents add to agent-hours.
Agent-hours: unknown; known subtotal: 0.166667.
Project activity hours: unknown; parallelism: unknown.

| Group | Events | Agent-hours | Input tokens | Output tokens | List estimate | List estimate / agent-hour |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| label=task | 1 | unknown | None | None | test_units 0.000131–0.000131 | test_units unknown–unknown |

List estimates:

- test_units: 0.000131–0.000131; per agent-hour: unknown–unknown.
- Unpriced events: 0; zero-usage events priced at 0: 0.
- Aggregates/agents without activity evidence: 0.
- Omitted by time/boundary/filter: {"outside_window": 0, "unknown_time": 0, "aggregate_crosses_boundary": 0, "filters": 0}.
- Unavailable primary sources: 0; source issues: 1; conflicts: 0; copied responses reattributed: 0.
- Copies that disagree on speed or geo, unpriced: 0.
- Group activity totals additive for this selection: False. Use the global summary when false.
- Labels: 0 unlabeled events; 1 matched more than one label.

For field-level coverage and provenance, use the JSON report.
