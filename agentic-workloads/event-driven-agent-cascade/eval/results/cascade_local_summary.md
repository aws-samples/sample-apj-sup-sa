| Target | Mode | Checks passed | Claude model calls | Billed Claude input (cache-weighted) | Decider calls | Seconds |
|---|---|---|---|---|---|---|
| local | llm_only | 15/15 | 96 | 649,279 | 0 | 168.9 |
| local | cascade | 15/15 | 29 | 143,156 | 11 | 89.3 |

local cascade run 1: routing 87%; code 18, Decider 3, Claude 9
- misrouted evt-11: got llm/unrelated (0.8969), expected {'layer': 'decider', 'answer': 'unrelated'}
- misrouted evt-17: got llm/delivery_update (0.8067), expected {'layer': 'decider', 'answer': 'delivery_update'}
- misrouted evt-25: got llm/yes (0.8833), expected {'layer': 'decider', 'answer': 'yes'}
- misrouted evt-26: got llm/None (0.7878), expected {'layer': 'decider', 'answer': 'INV-7003=hold'}

Failed checks:
none
