| Strategy | Checks passed | Input tokens / stream | Billed input (cache-weighted) | Model calls | Seconds / stream | Retrievals |
|---|---|---|---|---|---|---|
| none | 22/22 (100%) | 302,625 | 302,625 | 20 | 40.5 | 0 |
| caching | 22/22 (100%) | 293,157 | 48,048 | 19 | 38.7 | 0 |
| sliding_window | 22/22 (100%) | 265,915 | 265,915 | 24 | 53.6 | 0 |
| summarizing | 22/22 (100%) | 180,444 | 180,444 | 20 | 72.0 | 0 |
| presets | 22/22 (100%) | 238,734 | 238,734 | 21 | 43.5 | 5 |
| task_aware | 22/22 (100%) | 287,650 | 287,650 | 20 | 52.0 | 2 |
| task_aware_cached | 22/22 (100%) | 287,288 | 54,383 | 20 | 50.4 | 2 |
| per_exception | 22/22 (100%) | 330,129 | 330,129 | 29 | 64.8 | 0 |

Task-aware: intent accuracy 25%, Decider 10.0 s / stream, offloaded 3,512 tokens / stream, Decider errors 0.

Failed checks:
