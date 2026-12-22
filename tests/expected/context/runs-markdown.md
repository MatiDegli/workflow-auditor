# Runs ranked by list estimate

Status: ready_with_missing_metrics. Registered sources only; estimates are not billing.

UTC window: [None, None). Unbounded endpoints are null.

## u1

Ranked runs: 2; runs with unpriced events: 0; total: 4.000000–6.000000; p50: 2.000000; p90: 2.000000–4.000000; p99: 2.000000–4.000000; costliest tenth: 1 run, share 0.333333–1.000000; complete: no (known amounts only: lower bounds).

| Rank | Run | Repos | Models | Events | Agent-hours | List estimate |
| ---: | --- | --- | --- | ---: | ---: | --- |
| 1 | plain | repo | ranged | 1 | 0.166667 | 2.000000–4.000000 |
| 2 | run\|1 | repo | exact | 1 | 0.166667 | 2.000000 |

## u2

Ranked runs: 1; runs with unpriced events: 0; total: 3.000000; p50: 3.000000; p90: 3.000000; p99: 3.000000; costliest tenth: 1 run, share 1.000000; complete: no (known amounts only: lower bounds).

| Rank | Run | Repos | Models | Events | Agent-hours | List estimate |
| ---: | --- | --- | --- | ---: | ---: | --- |
| 1 | run-é | repo | other | 1 | 0.166667 | 3.000000 |

Runs ranked by known list estimate. List estimates are not billing; a run with unpriced events is ranked by a lower bound.
