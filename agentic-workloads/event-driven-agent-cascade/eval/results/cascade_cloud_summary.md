| Target | Mode | Checks passed | Claude model calls | Billed Claude input (cache-weighted) | Decider calls | Seconds |
|---|---|---|---|---|---|---|
| cloud | cascade | 15/15 | 30 | 146,571 | 11 | 105.8 |

cloud cascade run 1: routing 87%; code 18, Decider 3, Claude 9
- misrouted evt-11: got llm/unrelated (0.8954), expected {'layer': 'decider', 'answer': 'unrelated'}
- misrouted evt-17: got llm/delivery_update (0.8079), expected {'layer': 'decider', 'answer': 'delivery_update'}
- misrouted evt-25: got llm/yes (0.8832), expected {'layer': 'decider', 'answer': 'yes'}
- misrouted evt-26: got llm/None (0.7859), expected {'layer': 'decider', 'answer': 'INV-7003=hold'}

Failed checks:
none
