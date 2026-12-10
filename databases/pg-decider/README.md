# pg-decider

> **Sample code — not intended for production use.** This project is a demonstration provided as-is, without warranties or SLAs. It has not undergone the security testing and hardening a production deployment requires. In particular, the extension runs as untrusted PL/Python with the database server's OS privileges, makes outbound HTTP calls, and the decider server has no authentication by default — read the Caveats section and review the security posture before using it anywhere beyond a trusted development environment.

Ask your Postgres rows plain-language questions, answered by a [Strands Decider](https://github.com/strands-labs/strands-decider) server running on your own machine.

```sql
CREATE EXTENSION decider CASCADE;      -- installs into its own schema, "decider"
SET search_path = public, decider;     -- or schema-qualify: decider.decide(...)

SELECT * FROM tickets WHERE decide(tickets, 'the customer is angry');

SELECT subject, decide_prob(t.body, 'the writer threatens to cancel') AS p
FROM tickets t ORDER BY p DESC LIMIT 20;

SELECT decide_choice(tickets, 'Which team should handle this?',
                     ARRAY['billing', 'technical', 'sales']) AS team, count(*)
FROM tickets GROUP BY 1;

SELECT name, decide_score(products, 'How luxurious is this product?',
                          ARRAY['budget', 'mid-range', 'premium', 'luxury']) AS luxury
FROM products ORDER BY luxury DESC;
```

Strands Decider is a 2B "decision model". It doesn't generate text. It answers yes/no (`noul`), pick-one (`choice`) and rating (`score`) questions with calibrated probabilities, in about 100–300 ms per question on a laptop GPU (measured with the 2B model on an M3 Pro; see Development for the setup and numbers). It serves `POST /v1/systemone`, the same request shape [pg-jev](https://github.com/realZachi/pg-jev) uses for TypeSafe's Jev. This extension follows pg-jev's structure but is built around how the decider works and what its server can handle.

## Quick start

1. Start a decider server. The model is about 4.5 GB and downloads on first use.
   ```bash
   pip install strands-decider==0.2.0   # the version this extension is tested against
   strands-decider serve StrandsAgents/strands-decider-2B-hobson-v19 --port 8000   # add --device mps|cuda|cpu (mps on Apple Silicon)
   ```
2. Install the extension. It needs PostgreSQL 14–17 with `plpython3u` and a superuser.
   ```bash
   make install                          # or: make install PG_CONFIG=/path/to/pg_config
   psql -c "CREATE EXTENSION decider CASCADE"
   ```
   Or use Docker. Publish the port on `127.0.0.1` only and use a generated password, because the container's `postgres` role is a superuser:
   ```bash
   export PGPASSWORD="$(openssl rand -hex 16)"
   docker build -t pg-decider .
   docker run -d -p 127.0.0.1:5432:5432 -e POSTGRES_PASSWORD="$PGPASSWORD" \
     --add-host=host.docker.internal:host-gateway pg-decider      # --add-host is needed on Linux only
   psql -h 127.0.0.1 -U postgres -c "CREATE EXTENSION decider CASCADE"
   ```
   Postgres inside the container reaches the server on your host at `host.docker.internal`. On Docker Desktop (macOS, Windows) the server's default `127.0.0.1` bind works. On Linux, `host.docker.internal` is the Docker bridge address, so start the server with `--host 172.17.0.1` (the bridge IP), not `0.0.0.0`.
   The extension creates and uses the schema `decider`. If a schema of that name already exists, the install refuses it unless a superuser owns it, nobody else can create objects in it, and it is empty.
3. Point the extension at the server (superuser only) and let a role use it:
   ```sql
   INSERT INTO decider.decider_config VALUES ('api_url', 'http://host.docker.internal:8000/v1/systemone')
     ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value;   -- skip this for the default http://127.0.0.1:8000/v1/systemone
   GRANT EXECUTE ON FUNCTION decider._decider(text, text, text), decider._decider_endpoint(),
     decider.decider_health(), decider.decider_stats(), decider.decider_cache_clear() TO app_role;
   ALTER ROLE app_role SET search_path = "$user", public, decider;   -- optional: call decide() unqualified
   ```
4. Check the connection:
   ```sql
   SELECT decider_health();                       -- checkpoint, device, context window
   SELECT decide('Help! My payouts have been failing for 3 days!'::text, 'This conveys urgency');
   ```

## Functions

| Function | Returns | Purpose |
|---|---|---|
| `decide(row, statement [, threshold, when_true, when_false])` | boolean | `WHERE` predicate. Threshold: argument, then `decider.threshold`, then 0.5 |
| `decide_prob(row, statement [, when_true, when_false])` | float8 | P(statement is true of the row) |
| `decide_choice(row, question, options text[] [, descriptions text[]])` | text | Most likely option. Descriptions explain each option |
| `decide_score(row, question, levels text[])` | float8 | Expected level, 0 .. n-1, lowest first (2–10 levels) |
| `decide_score_norm(row, question, levels)` | float8 | Same, scaled to 0..1 |
| `decide_confidence(row, question, kind [, options, descriptions, when_true, when_false])` | float8 | Confidence of a choice or score answer. For `noul` it returns \|2p−1\| |
| `decide_eval(row, question [, kind, options, descriptions, when_true, when_false])` | jsonb | Full answer: probabilities, legend, confidence |
| `decide_ask(row, questions json)` | jsonb | Several questions about one row in one request |
| `decider_health()` | jsonb | The server's `GET /health` |
| `decider_stats()` | jsonb | Requests, cache hits, tokens, latency, retries, truncations this session |
| `decider_cache_clear()` | void | Forget cached answers |

`decide_eval()` and `decide_confidence()` take the same `descriptions` and `when_true` / `when_false` as `decide_choice()` and `decide_prob()`. Pass the same arguments and they ask the same question, so they reuse its cached answer instead of sending another request.

`row` can be a table alias (`decide(tickets, ...)`), which sends the whole row as JSON. It can also be one column (`decide(t.body, ...)`), which sends just that text. Prefer a single column or a view with only the columns the question needs. The model has a context window of a few thousand tokens.

Phrase `noul` questions as statements. The decider's prompt asks "whether the statement is true of the state". `when_true` / `when_false` describe what each answer means, and the decider's docs say this sharpens the boundary considerably:

```sql
SELECT * FROM tool_calls
WHERE decide(tool_calls, 'The argument values are grounded in what the user said',
             when_true  => 'every argument traces back to something the user said',
             when_false => 'an argument was guessed or invented');
```

Several questions can go in one request. The decider encodes the row once and adds each question's tokens. On the 16 short tickets in `test/live/live_test.sql`, three questions in one request took about as long as three separate requests (from about 15% faster to 18% slower across three runs), so use it for convenience, not speed. The saving may grow with longer rows, but that has not been measured:

```sql
SELECT id, a->'urgent'->>'noul' AS urgent, a->'team'->>'choice' AS team
FROM (SELECT id, decide_ask(tickets, '{
        "urgent": {"type": "noul",   "instructions": "This needs a reply today"},
        "team":   {"type": "choice", "instructions": "Which team should handle this?",
                   "criteria": {"billing": "payments, invoices", "technical": "bugs, outages", "sales": "pricing"}}
      }') AS a FROM tickets) s;
```

## Access and endpoint

- Only roles granted `EXECUTE` on `_decider(text, text, text)` and `_decider_endpoint()` can send requests. The public wrappers run with the caller's rights, so a role without those grants gets `permission denied for function _decider`. `decider_health()`, `decider_stats()` and `decider_cache_clear()` are revoked from `PUBLIC` too.
- The endpoint lives in the `decider.decider_config` table. Only a superuser can read or change it, because both the table and the schema `decider` belong to the superuser who installed the extension, and nobody else can create objects in that schema. `_decider_endpoint()`, which reads the table for permitted callers, has a `BEGIN ATOMIC` body, so it is bound to that exact table when the extension is created and cannot be redirected later by renaming or replacing schemas. With no row, the endpoint is `http://127.0.0.1:8000/v1/systemone`.
- The bearer key comes only from the `DECIDER_API_KEY` environment variable of the PostgreSQL server process. It is never stored in the database and cannot be set or read from SQL. It is sent only to the endpoint in `decider.decider_config`. With Docker, pass it with `-e DECIDER_API_KEY=...` on `docker run`. The extension refuses to send it over plain `http` to anything but a loopback address, so set an `https` endpoint when the server is on another host.
- Every function pins `search_path = pg_catalog, pg_temp`. A role that can create objects in a schema on the caller's `search_path` (`public` on PostgreSQL 14, where `PUBLIC` still has `CREATE`) therefore cannot plant a better-matching `to_json(text)` or similar and have it run as the caller ([CVE-2018-1058](https://wiki.postgresql.org/wiki/A_Guide_to_CVE-2018-1058%3A_Protect_Your_Search_Path)).
- Server responses over 4 MB are rejected unread, so a broken or hostile server cannot exhaust the backend's memory. The endpoint URL may not contain `user:password@`.

## Settings

All of these are ordinary settings: `SET decider.<name>`, `ALTER ROLE/DATABASE ... SET`, or `postgresql.conf`.

| Setting | Default | Meaning |
|---|---|---|
| `decider.model` | `strands-decider-latest` | Sent as `model`. The server answers with whichever checkpoint it loaded |
| `decider.threshold` | `0.5` | Probability at which `decide()` returns true |
| `decider.timeout` | `60` | Seconds per HTTP request, 1–600. Applies to pooled connections too. On a Mac, the first request at a new input length can take seconds |
| `decider.retries` | `2` | Retries (0–5) when a request was not delivered, or the server answered 408/429/502/503/504. A request that timed out is never sent again |
| `decider.cache` | `on` | Session answer cache, at most 10,000 answers |
| `decider.max_rows_per_statement` | `0` (off) | Abort a statement before it sends more rows than this |
| `decider.truncation` | `warn` | `warn` / `error` / `off`, for when a row didn't fit the model's window |
| `decider.notices` | `off` | NOTICE every 100 rows judged in a statement |

## How it works

All of the extension is in `sql/decider--0.1.0.sql`. One `plpython3u` function, `_decider(op, state, questions)`, does the HTTP, validation and caching. The public functions are SQL wrappers that build the question JSON and pass `to_json(row)` as the decider's `state`.

1. **One row is one request.** The row (or column) is the request's `state`, and the question(s) go in `questions`. pg-jev packs 20 rows into one state and asks about `rows[i]` by position. That was measured to work for Jev. For the decider it would be unmeasured, and the server silently cuts a state that's too long for its window. That would drop later rows from a batch without any error.
2. **A session never has two requests in flight.** The decider's server is a single uvicorn worker, and its docs say its "behaviour under concurrent requests is not verified". Before 0.2.0 its engine also had a race (`_fit` kept per-request offsets on the engine, upstream issue #9) that crashed it on MPS when requests overlapped. So each session uses one long-lived worker thread for HTTP, with no read-ahead. When a query is cancelled, its request finishes on the server but is never retried, and the next request waits for it. Different sessions can still send requests at the same time; 0.2.0 serialises them on the server. Throughput is about one row per model latency: roughly 6 rows/s measured on an M3 Pro (see Development), so 1,000 rows take a few minutes. Put cheap SQL predicates before `decide()`, use `LIMIT`, and set `statement_timeout` or `decider.max_rows_per_statement`.
3. **Answers are cached** in PL/Python's session dictionary (`GD`), keyed by the current role, server URL, model, row JSON and question JSON, so a `SET ROLE` in the same session never reuses another role's answers. Re-running a query, changing the threshold or sorting by probability doesn't hit the server again. `decide()` and `decide_prob()` share cache entries. The cache holds up to 10,000 answers (oldest dropped first) until `decider_cache_clear()` or the end of the session.
4. **Waiting stays cancellable.** The HTTP call runs on a worker thread. The main thread waits in 250 ms slices with an SPI `SELECT 1` between them, so `statement_timeout` and Ctrl-C work mid-request. Worker threads never call `plpy`, because the Postgres backend isn't thread-safe.
5. **Timeouts are not retried.** A read timeout means the server may still be working on the request, so it is reported as an error and never sent again. Only failures where the request cannot have reached the server (connection refused or reset before sending, an idle pooled connection the server closed) and 408/429/502/503/504 answers are retried.
6. **Truncation is detected.** With one question, the server's `usage.input_tokens` reaching the window from `GET /health` means it cut the state. The extension warns once per statement, or raises an error with `decider.truncation = error`. With strands-decider 0.2.0 you can also start the server with `--strict-window` to make it reject such rows with HTTP 422 (0.4.0 removed that flag).
7. **Validation is client-side.** Option counts (choice 2–255, score 2–10), `noul` criteria keys and duplicate option names are checked before anything is sent, using the same limits as strands-decider 0.2.0's `schema.py`. Blank instructions and score levels are rejected on purpose, although the server accepts them. An option with no description is sent as `""`; `decide_ask()` also accepts `null`, as 0.2.0 does.

## Caveats

- `plpython3u` is an untrusted language. Only a superuser can `CREATE EXTENSION decider`, and the code runs with the server's OS privileges.
- Keep the `decider` schema superuser-owned and do not `GRANT CREATE` on it. Anyone who owns that schema or can create objects in it can redirect requests, steal the key and, through the `SECURITY DEFINER` function, act as the superuser. Earlier drafts installed into `public`, which a database owner controls on PostgreSQL 15 and later; the install check above rejects that setup. That rules out managed hosts: Amazon RDS, Aurora, Supabase and Neon don't offer `plpython3u`.
- The decider server has no authentication and binds to `127.0.0.1` by default. Keep it that way, or put it behind an authenticating proxy and set `DECIDER_API_KEY` in the PostgreSQL server's environment.
- Server error details (up to 300 characters, without the request data the server echoes) appear in SQL errors and so in the Postgres log.
- The model is downloaded by the decider server, not shipped here. `StrandsAgents/strands-decider-2B-hobson-v19` is published under Apache-2.0 and is built on `Qwen/Qwen3.5-2B-Base`; check both licenses before you use it.
- To report a security issue, use the [AWS vulnerability reporting page](https://aws.amazon.com/security/vulnerability-reporting/). Please do not open a public GitHub issue.
- Every row the executor asks about is one model call. This is a full scan by design, with no index.
- A 2B model is wrong sometimes. Upstream reports JevBench accuracy of 0.723, with answers at confidence ≥ 0.9 correct about 95% of the time on short tasks. Look at the `decide_prob()` distribution before choosing a threshold, and use `decide_confidence()` to route uncertain rows to a person.
- A 2B model can also reflect biases in its training data. Answers may differ across demographically marked text — names, dialects, non-English languages — in ways the aggregate accuracy numbers don't show. Evaluate on your own data before relying on outputs, and keep a person in the loop for decisions that affect people (routing, triage, prioritization), using `decide_confidence()` to flag the rows that need review.
- The functions are marked `VOLATILE` and pin `search_path`. They still work in `WHERE`, but the planner never calls them while planning (so `EXPLAIN` sends nothing), never duplicates a call within a query, and does not inline the SQL wrappers. That costs microseconds per row against a model call of about 100 ms.

## Development

```bash
make docker-test                 # builds test/Dockerfile and runs pg_regress against the mock (PG_MAJOR=16)
make docker-test PG_MAJOR=17     # tested on 14, 16 and 17
```

Running locally against a server and `pg_config` on PATH: `python3 test/mock_decider.py &` then `make installcheck`. `test/mock_decider.py` speaks the decider's wire format with deterministic answers; its rules are in its docstring. The tests never load a real model.

`test/live/live_test.sql` runs against a real server. It uses 16 labelled support tickets in a `TEMP` table and covers every function, accuracy, multi-question timing, the cache, truncation and `statement_timeout`. It stops at the first unexpected error, and it sets the endpoint in `decider_config`, so run it as a superuser on a development database:

```bash
psql -v url="'http://127.0.0.1:8099/v1/systemone'" -f test/live/live_test.sql
```

Measured with `strands-decider-2B-hobson-v19`, `--device mps`, on Apple Silicon, with Postgres 16 in Docker: strands-decider 0.1.0 on an M3 Pro (2026-10-05) and 0.2.0 (2026-12-08, under memory pressure):

| Check | 0.1.0 | 0.2.0 |
|---|---|---|
| Team routing, `decide_choice` with descriptions | 15/16 correct | 15/16 correct |
| Urgent, `decide` at 0.5 | 15/16 correct | 15/16 correct |
| Angry, `decide_score_norm` ≥ 0.5 | 12/16 correct (3 false positives at 0.55–0.64) | 12/16 correct (4 false positives at 0.549–0.641) |
| One question over 16 short rows | about 1.3 s, ~80 ms per row | about 1.7 s, ~108 ms per row |
| 3 questions per row: `decide_ask` vs 3 separate calls | not measured | 4.5–6.2 s vs 5.2–5.3 s (three runs) |
| Re-running a cached query | 2 ms | 1 ms |
| A row over the 4096-token window | warned and counted as truncated | warned and counted as truncated; HTTP 422 with `--strict-window` |
| `statement_timeout` during a long request | cancelled cleanly (50 ms) | cancelled cleanly (50 ms and 200 ms) |

Every angry false positive in both runs scored below 0.65. Check how many true positives a higher threshold drops before raising it; 16 rows are too few to pick one from.

A cancelled request still runs to completion on the server. The next query in the same session waits for it before sending its own request.

## Repository layout

```
decider.control           extension metadata (default_version, requires plpython3u)
sql/decider--0.1.0.sql    the whole extension: PL/Python engine + SQL wrappers
THIRD-PARTY-LICENSES      pg-jev's license notice, for the files derived from it
Makefile                  PGXS build: make install / installcheck / docker-test
Dockerfile                postgres + plpython3u + the extension, ready to run
test/sql, test/expected   pg_regress tests and their expected output
test/mock_decider.py      deterministic stand-in for `strands-decider serve`
test/run.sh, Dockerfile   throwaway cluster + mock server, used by `make docker-test`
test/live/live_test.sql   end-to-end check against a real decider server
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to test changes and cut a release, and [CHANGELOG.md](CHANGELOG.md) for what changed in each version.

## License

[MIT-0](LICENSE), the same license as the rest of this repository. Parts of the build files, the test harness and the engine (keep-alive connection pooling, cancellable waits, the mock-server test setup) are derived from [pg-jev](https://github.com/realZachi/pg-jev), Copyright (c) 2026, Zachi, under the PostgreSQL License. Its notice is in [THIRD-PARTY-LICENSES](THIRD-PARTY-LICENSES), and each derived file says so in its header. It talks to a [Strands Decider](https://github.com/strands-labs/strands-decider) server, which is a separate project under its own license. This project isn't affiliated with the Strands or TypeSafe projects.
