# Experiment: task-aware context offloading (negative result)

Before building the cascade, we tested a different idea: keep a long-running agent's context
small by tracking the user's tasks with Strands Decider and offloading content of finished
tasks to the Strands `ContextManager` stash (retrievable with `retrieve_context`). It did not
pay off. This folder keeps the code and results so you can check our conclusion.

## What we compared

Two accounts payable event streams (`ap_scenarios/`), 8 strategies, 2 runs each, Anthropic Claude Sonnet 5.5:

| Strategy | Checks passed | Input tokens / stream | Billed input (cache-weighted) | Seconds / stream |
|---|---|---|---|---|
| No pruning | 22/22 | 302,625 | 302,625 | 40.5 |
| **Prompt caching** | 22/22 | 293,157 | **48,048 (−84%)** | **38.7** |
| Sliding window (12 messages) | 22/22 | 265,915 | 265,915 | 53.6 |
| Summarizing | 22/22 | 180,444 | 180,444 | 72.0 |
| Strands presets (`large_tool_offloading`, `stale_tool_cleanup`) | 22/22 | 238,734 | 238,734 | 43.5 |
| Task-aware offloading (Decider) | 22/22 | 287,650 | 287,650 | 52.0 |
| Task-aware offloading + caching | 22/22 | 287,288 | 54,383 | 50.4 |
| One fresh session per exception | 22/22 | 330,129 | 330,129 | 64.8 |

Billed input weights cache reads at 0.1x and cache writes at 1.25x of the base input price.
Full results: `results/events_summary.md` and `results/events_results.json`.

## What we learned

1. **Prompt caching had the lowest billed input of the strategies tested**, and it does not change the context.
2. **Pruning on top of caching made it worse** (task-aware + caching cost 13% more than caching
   alone): every change in the middle of the context invalidates the cache from that point on.
3. **In our test, Strands Decider did not fit task tracking in ID-keyed events.** It matched our
   expected task labels 25% of the time: "new exception EX-01 for INV-4471" and "new exception
   EX-02 for INV-4480" mean the same thing and differ only by IDs, so it merged them and did not
   close them. Code resolves identity exactly; a decision model should not be asked to.
4. **The same model scored 11 of 11 on short semantic judgments** (what a vendor email asks for,
   what a manager decided per invoice, whether a credit note covers an overcharge), at about
   200 ms per call on an Apple M4. That is where the cascade in this sample uses it.

## Running it

```bash
python experiments/context_offloading/run_events.py --runs 2      # calls Amazon Bedrock and Decider
pytest experiments/context_offloading/tests                       # unit tests, no AWS
```
