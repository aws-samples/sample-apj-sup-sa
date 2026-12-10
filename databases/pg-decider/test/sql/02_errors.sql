-- Error paths, spend guard, retries, auth and truncation detection.
\set VERBOSITY terse
SET search_path = public, decider;
-- Reads the mock's own counters (POSTs received, most POSTs in flight at once).
CREATE FUNCTION mock_stats() RETURNS jsonb LANGUAGE plpython3u AS $$
import urllib.request
return urllib.request.urlopen("http://127.0.0.1:8766/mock/stats", timeout=5).read().decode()
$$;
CREATE TABLE things (id int, v text);
INSERT INTO things VALUES (1, 'a'), (2, 'b'), (3, 'c');

-- Client-side validation, before anything is sent
SELECT decide_eval(things, 'anything', 'bogus') FROM things WHERE id = 1;
SELECT decide_choice(things, 'pick', ARRAY['only']) FROM things WHERE id = 1;
SELECT decide_choice(things, 'pick', ARRAY['x', 'y'], ARRAY['one description']) FROM things WHERE id = 1;
SELECT decide_score(things, 'rate', ARRAY['1','2','3','4','5','6','7','8','9','10','11']) FROM things WHERE id = 1;
SELECT decide_ask(things, '{"q": {"type": "noul", "instructions": ""}}') FROM things WHERE id = 1;
SELECT decide_ask(things, '{"q": {"type": "noul", "instructions": "x", "criteria": {"maybe": "?"}}}') FROM things WHERE id = 1;
SELECT decide_ask(things, '{"q": {"type": "choice", "instructions": "x", "criteria": {"a": null, "a": null}}}') FROM things WHERE id = 1;
SELECT decide_ask(things, '{}') FROM things WHERE id = 1;
SET decider.truncation = 'sometimes';
SELECT decide(things, 'x') FROM things WHERE id = 1;
RESET decider.truncation;
SELECT (decider_stats()->>'requests') AS requests_after_validation;

-- The server's 422 surfaces as an SQL error
SELECT decide(things, 'please trigger422') FROM things WHERE id = 1;

-- No server listening
UPDATE decider_config SET value = 'http://127.0.0.1:1/v1/systemone' WHERE name = 'api_url';
SELECT decide(things, 'anything') FROM things WHERE id = 1;
UPDATE decider_config SET value = 'http://127.0.0.1:8766/v1/systemone' WHERE name = 'api_url';

-- The endpoint is not a session setting: SET decider.api_url changes nothing
SET decider.api_url = 'http://127.0.0.1:1/v1/systemone';
SELECT decide(things, 'the value is a') FROM things WHERE id = 1;
RESET decider.api_url;
INSERT INTO decider_config VALUES ('api_url', 'file:///etc/passwd');

-- A 503 is retried
SELECT decide_prob(things, 'a flaky check on a') AS p FROM things WHERE id = 1;
SELECT (decider_stats()->>'retries')::int >= 1 AS retried;

-- Bearer auth: the key comes only from DECIDER_API_KEY in the server's environment (test-key here)
UPDATE decider_config SET value = 'http://127.0.0.1:8766/auth/v1/systemone' WHERE name = 'api_url';
SELECT decide(things, 'the value is a') FROM things WHERE id = 1;
UPDATE decider_config SET value = 'http://127.0.0.1:8766/otherkey/v1/systemone' WHERE name = 'api_url';
SELECT decide(things, 'needs the other key') FROM things WHERE id = 1;
SET decider.api_key = 'other-key';
SELECT decide(things, 'needs the other key') FROM things WHERE id = 1;
RESET decider.api_key;
UPDATE decider_config SET value = 'http://127.0.0.1:8766/v1/systemone' WHERE name = 'api_url';

-- A read timeout is never retried, and a pooled connection uses the current decider.timeout
-- (the mock answers 'slowpoke' after 3 s; the pool holds connections opened with timeout 60)
SELECT (mock_stats()->>'posts')::int AS posts_before \gset
SET decider.timeout = 1;
SET decider.retries = 5;
SELECT clock_timestamp() AS t0 \gset
SELECT decide(things, 'slowpoke times out') FROM things WHERE id = 1;
SELECT clock_timestamp() - :'t0'::timestamptz < interval '2 seconds' AS gave_up_after_1s,
       (mock_stats()->>'posts')::int - :posts_before AS posts_sent;
RESET decider.timeout;
RESET decider.retries;
SELECT pg_sleep(3);  -- let the mock finish the timed-out request

-- Per-statement row guard aborts before going over; cached rows do not count
SET decider.max_rows_per_statement = 2;
SELECT count(*) FROM things WHERE decide(things, 'the value is b');
RESET decider.max_rows_per_statement;
SELECT count(*) FROM things WHERE decide(things, 'the value is b');
SET decider.max_rows_per_statement = 2;
SELECT count(*) AS cached_rows_pass_guard FROM things WHERE decide(things, 'the value is b');
RESET decider.max_rows_per_statement;

-- A row that hit the model window is reported (warn once per statement, or error)
INSERT INTO things VALUES (4, 'TOOLONG one'), (5, 'TOOLONG two');
SELECT count(*) FROM things WHERE id >= 4 AND decide(things, 'is long');
SELECT (decider_stats()->>'truncated')::int AS truncated;
SET decider.truncation = 'error';
SELECT decide(things, 'is long, again') FROM things WHERE id = 4;
RESET decider.truncation;

-- Waiting on the server stays cancellable: statement_timeout fires mid-request. The abandoned
-- request finishes on its own and is not retried; the next statement waits for it, so the
-- session never has two requests in flight
SELECT (mock_stats()->>'posts')::int AS posts_before \gset
SET statement_timeout = '500ms';
SELECT decide(things, 'slowpoke') FROM things WHERE id = 1;
RESET statement_timeout;
SELECT clock_timestamp() AS t0 \gset
SELECT decide(things, 'the value is a, quickly') FROM things WHERE id = 1;
SELECT clock_timestamp() - :'t0'::timestamptz > interval '1 second' AS waited_for_abandoned_request,
       (mock_stats()->>'posts')::int - :posts_before AS posts_sent,
       (mock_stats()->>'max_concurrent')::int AS max_concurrent;

-- Privileges: a role without EXECUTE on _decider cannot send requests or read the config
CREATE ROLE decider_tester;
SET ROLE decider_tester;
SELECT decide('the value is a'::text, 'the value is a');
SELECT decider_stats();
SELECT * FROM decider_config;
RESET ROLE;
GRANT EXECUTE ON FUNCTION _decider(text, text, text), _decider_endpoint() TO decider_tester;
SET ROLE decider_tester;
SELECT decide('the value is a'::text, 'the value is a') AS granted;
UPDATE decider_config SET value = 'http://169.254.169.254/' WHERE name = 'api_url';
RESET ROLE;
REVOKE EXECUTE ON FUNCTION _decider(text, text, text), _decider_endpoint() FROM decider_tester;
DROP ROLE decider_tester;

-- The SECURITY DEFINER endpoint reader is bound at install time and not open to PUBLIC, and the
-- extension's schema is superuser-owned with no CREATE for anyone else
SELECT p.prosqlbody IS NOT NULL AS endpoint_body_bound,
       has_function_privilege('public', p.oid, 'EXECUTE') AS endpoint_public_execute,
       r.rolsuper AS schema_owner_is_superuser,
       has_schema_privilege('public', n.oid, 'CREATE') AS schema_public_create
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace JOIN pg_roles r ON r.oid = n.nspowner
WHERE p.proname = '_decider_endpoint';

-- A function planted in a schema on the caller's search_path is never called by the extension
-- (CVE-2018-1058 pattern: a better-matching to_json(text) in public)
CREATE FUNCTION public.to_json(t text) RETURNS json LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'hijacked: % ', t; END $$;
SET search_path = public, decider;
SELECT decide('the value is a'::text, 'the value is a') AS not_hijacked;
DROP FUNCTION public.to_json(text);

-- The URL may not carry user:password@, and the key is never sent over plain http off loopback
INSERT INTO decider_config VALUES ('api_url', 'http://user:secret@127.0.0.1:8766/v1/systemone')
  ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value;
UPDATE decider_config SET value = 'http://decider.example.invalid/v1/systemone' WHERE name = 'api_url';
SELECT decide('anything'::text, 'anything');
UPDATE decider_config SET value = 'http://127.0.0.1:8766/v1/systemone' WHERE name = 'api_url';

-- A response over the size cap is rejected without being parsed
SELECT decide('anything'::text, 'send a hugeanswer');

-- Errors are counted, and the session keeps working
SELECT (decider_stats()->>'errors')::int AS errors;
SELECT decide(things, 'the value is c') FROM things WHERE id = 3;
