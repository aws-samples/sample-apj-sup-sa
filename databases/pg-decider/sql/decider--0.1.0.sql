-- decider 0.1.0: plain-language predicates, choices and scores over table rows, judged by a
-- Strands Decider server (https://github.com/strands-labs/strands-decider).
--
-- Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
-- SPDX-License-Identifier: MIT-0 AND PostgreSQL
-- Portions of the engine below (keep-alive connection pooling, the cancellable wait loop and the
-- settings round trip) are derived from pg-jev (https://github.com/realZachi/pg-jev),
-- Copyright (c) 2026, Zachi, under the PostgreSQL License. See THIRD-PARTY-LICENSES.
--
--   SELECT * FROM tickets WHERE decide(tickets, 'the customer is angry');
--   SELECT subject, decide_prob(t.body, 'the writer threatens to cancel') AS p FROM tickets t ORDER BY p DESC;
--   SELECT decide_choice(tickets, 'Which team should handle this?', ARRAY['billing','technical','sales']), count(*)
--     FROM tickets GROUP BY 1;
--   SELECT name, decide_score(products, 'How luxurious is this product?', ARRAY['budget','mid-range','luxury'])
--     FROM products;
--
-- How a call runs: the row is serialised with to_json() and sent as the `state` of one
-- POST /v1/systemone request, with the question(s) built by the SQL wrappers below. One row is
-- one request: the decider reads a state once and answers every question in the request over it
-- (decide_ask() sends several at once), and a 2B model is not asked to find rows[i] in a packed
-- array. Answers are cached per (server, model, row, questions) for the backend session.
--
-- Access: only roles granted EXECUTE on _decider(text, text, text) and _decider_endpoint() can
-- send requests. The server endpoint is set by a superuser in the decider_config table, and the
-- bearer key comes only from the DECIDER_API_KEY environment variable of the PostgreSQL server
-- process. Everything lives in the schema "decider", which must be owned by a superuser and
-- writable by nobody else; the install below refuses any other schema.
--
-- Settings (SET decider.<name> = ...):
--   decider.model                  default 'strands-decider-latest' (the server answers with whatever it loaded)
--   decider.threshold              default 0.5   probability at which decide() returns true
--   decider.timeout                default 60    seconds per HTTP request, 1..600 (first request per input length can be slow on a Mac)
--   decider.retries                default 2     retries, 0..5, when a request was not delivered or got 408, 429, 502, 503, 504
--   decider.cache                  default on    session answer cache (at most 10000 answers)
--   decider.max_rows_per_statement default 0 (off)  abort a statement before it sends more rows than this
--   decider.truncation             default 'warn'  'warn' | 'error' | 'off': what to do when a row did not fit the model window
--   decider.notices                default off   NOTICE every 100 rows judged in a statement

\echo Use "CREATE EXTENSION decider" to load this file. \quit

-- ------------------------------------------------------------------ schema check
-- CREATE EXTENSION reuses an existing schema of this name without checking who owns it. Whoever
-- owns or can create objects in it could rename it or plant look-alike objects, and every
-- function here finds its siblings by schema name. So the schema must be owned by a superuser,
-- grant CREATE to nobody else, and be empty before the install.
DO $chk$
DECLARE
  ns oid := '@extschema@'::regnamespace;
BEGIN
  IF NOT (SELECT r.rolsuper FROM pg_catalog.pg_namespace n JOIN pg_catalog.pg_roles r ON r.oid = n.nspowner
          WHERE n.oid = ns) THEN
    RAISE EXCEPTION 'decider: schema @extschema@ must be owned by a superuser';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n, pg_catalog.aclexplode(n.nspacl) a
             WHERE n.oid = ns AND a.privilege_type = 'CREATE' AND a.grantee <> n.nspowner) THEN
    RAISE EXCEPTION 'decider: schema @extschema@ must not grant CREATE to anyone but its owner';
  END IF;
  IF EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE relnamespace = ns
             UNION ALL SELECT 1 FROM pg_catalog.pg_proc WHERE pronamespace = ns
             UNION ALL SELECT 1 FROM pg_catalog.pg_type WHERE typnamespace = ns) THEN
    RAISE EXCEPTION 'decider: schema @extschema@ must be empty before CREATE EXTENSION decider';
  END IF;
END
$chk$;
GRANT USAGE ON SCHEMA @extschema@ TO PUBLIC;

-- ------------------------------------------------------------------ endpoint (administrator only)

-- One row per setting. Only api_url exists. No row means http://127.0.0.1:8000/v1/systemone.
--   INSERT INTO decider_config VALUES ('api_url', 'http://127.0.0.1:8000/v1/systemone')
--     ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value;
CREATE TABLE decider_config (
  name  text PRIMARY KEY CHECK (name IN ('api_url')),
  value text NOT NULL CHECK (value ~ '^https?://[^/?#@\s]+([/?#]\S*)?$')   -- no user:password@, no spaces
);
REVOKE ALL ON TABLE decider_config FROM PUBLIC;
SELECT pg_catalog.pg_extension_config_dump('decider_config', '');

-- Reads the pinned endpoint for roles allowed to use the decider. The URL is not a secret; the key
-- is never stored here. SECURITY DEFINER, so its body is BEGIN ATOMIC: the table and operator are
-- bound by OID when the extension is created, never looked up by name at call time.
CREATE FUNCTION _decider_endpoint()
RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp
BEGIN ATOMIC
  SELECT value FROM @extschema@.decider_config WHERE name OPERATOR(pg_catalog.=) 'api_url'::text;
END;

-- ------------------------------------------------------------------ engine (PL/Python)

CREATE FUNCTION _decider(op text, state text, questions text)
RETURNS jsonb
LANGUAGE plpython3u
STRICT
VOLATILE
SET search_path = pg_catalog, pg_temp
AS $py$
import json, os, time, hashlib, threading, random, socket, ssl, http.client
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from urllib.parse import urlsplit

UA = "pg-decider/0.1.0"
STATE_VERSION = 2
CACHE_MAX = 10000
MAX_RESPONSE = 4 * 1024 * 1024    # bytes; a larger answer means a broken or hostile server
LOOPBACK = ("127.0.0.1", "::1", "localhost")
DEFAULT_URL = "http://127.0.0.1:8000/v1/systemone"
SERVE_HINT = "strands-decider serve StrandsAgents/strands-decider-2B-hobson-v19 --port 8000"
# Errors on a pooled connection that mean the server closed it while idle, before reading our
# request. Only these are re-sent without counting as a retry.
STALE = (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError)

# ---------------------------------------------------------------- session state (lives for the backend session)
if GD.get("decider", {}).get("version") != STATE_VERSION:
    GD["decider"] = {
        "version": STATE_VERSION,
        "cache": {},                      # cache key -> answers object, oldest first
        "plans": {},                      # prepared SPI plans
        "lock": threading.Lock(),         # guards conns and stats against the worker thread
        "worker": None,                   # the one thread that does HTTP, kept for the session
        "conns": {},                      # (scheme, host, port) -> [idle keep-alive connections]
        "ssl": None,
        "window": {},                     # api_url -> model context window from GET /health (None = unknown)
        "stmt": {"ts": None, "rows": 0, "warned": False},
        "stats": {"requests": 0, "rows_evaluated": 0, "cache_hits": 0, "input_tokens": 0,
                  "client_ms": 0.0, "server_ms": 0.0, "errors": 0, "retries": 0, "truncated": 0},
    }
S = GD["decider"]
LOCK = S["lock"]


class Unavailable(Exception):
    pass


class NoAnswer(Unavailable):
    """The server took the request but gave no answer (timed out or dropped the connection)."""
    pass


class ApiError(Exception):
    pass


class Cancelled(Exception):
    pass


def plan(name, sql, types=()):
    p = S["plans"].get(name)
    if p is None:
        p = S["plans"][name] = plpy.prepare(sql, list(types))
    return p

# ---------------------------------------------------------------- settings: one SPI round trip per call
CFG_SQL = """SELECT statement_timestamp()::text AS ts, current_user::text AS role, @extschema@._decider_endpoint() AS api_url,
  current_setting('decider.model', true) AS model, current_setting('decider.timeout', true) AS timeout,
  current_setting('decider.retries', true) AS retries, current_setting('decider.cache', true) AS cache,
  current_setting('decider.max_rows_per_statement', true) AS max_rows,
  current_setting('decider.truncation', true) AS truncation, current_setting('decider.notices', true) AS notices"""


def truthy(v):
    return v.strip().lower() in ("on", "true", "1", "yes")


def load_cfg():
    r = plpy.execute(plan("cfg", CFG_SQL))[0]

    def g(name, default):
        v = r[name]
        return default if v in (None, "") else v

    url = g("api_url", DEFAULT_URL)
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        plpy.error("decider: the api_url in decider_config must be an http(s) URL, got %r" % url)
    try:
        timeout = float(g("timeout", "60"))
        retries = int(g("retries", "2"))
        max_rows = int(g("max_rows", "0"))
    except ValueError as e:
        plpy.error("decider: invalid setting: %s" % e)
    truncation = g("truncation", "warn").strip().lower()
    if truncation not in ("warn", "error", "off"):
        plpy.error("decider: decider.truncation must be 'warn', 'error' or 'off', got %r" % truncation)
    key = os.environ.get("DECIDER_API_KEY") or None
    if key and u.scheme == "http" and not (u.hostname in LOOPBACK or u.hostname.startswith("127.")):
        plpy.error("decider: refusing to send DECIDER_API_KEY over plain http to %s; use an https api_url" % u.hostname)
    path = u.path or "/"
    health = path[: -len("/v1/systemone")] + "/health" if path.endswith("/v1/systemone") else None
    if u.query:
        path += "?" + u.query
    return {
        "ts": r["ts"], "role": r["role"], "url": url, "scheme": u.scheme, "host": u.hostname, "port": u.port,
        "path": path, "health_path": health,
        "key": key,
        "model": g("model", "strands-decider-latest"),
        "timeout": min(600.0, max(1.0, timeout)), "retries": min(5, max(0, retries)),
        "max_rows": max(0, max_rows),
        "cache": truthy(g("cache", "on")), "truncation": truncation,
        "notices": truthy(g("notices", "off")),
    }

# ---------------------------------------------------------------- request validation (mirrors strands-decider 0.2.0 schema.py)
def no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate key %r" % k)
        out[k] = v
    return out


CONTENT = (str, dict, list)


def validate(qs):
    if not isinstance(qs, dict) or not qs:
        plpy.error("decider: questions must be a non-empty JSON object of {name: question}")
    for name, q in qs.items():
        if not isinstance(q, dict):
            plpy.error("decider: question %r must be a JSON object" % name)
        kind, instr, crit = q.get("type"), q.get("instructions"), q.get("criteria")
        # Stricter than the server on purpose: blank instructions or levels are always a mistake.
        if not isinstance(instr, CONTENT) or (isinstance(instr, str) and not instr.strip()):
            plpy.error("decider: question %r needs non-empty instructions" % name)
        if kind == "noul":
            if crit is not None and (not isinstance(crit, dict) or not set(crit) <= {"true", "false"}):
                plpy.error("decider: noul criteria for %r may only describe 'true' and 'false'" % name)
        elif kind == "choice":
            if not isinstance(crit, dict) or not 2 <= len(crit) <= 255:
                plpy.error("decider: choice %r needs between 2 and 255 distinct options" % name)
            if not all(v is None or isinstance(v, CONTENT) for v in crit.values()):
                plpy.error("decider: choice %r option descriptions must be text, JSON objects, arrays or null" % name)
        elif kind == "score":
            if not isinstance(crit, list) or not 2 <= len(crit) <= 10 or \
                    not all(isinstance(x, str) and x.strip() for x in crit):
                plpy.error("decider: score %r needs between 2 and 10 non-empty levels, lowest first" % name)
        else:
            plpy.error("decider: question %r has unknown type %r (expected noul, choice or score)" % (name, kind))

# ---------------------------------------------------------------- HTTP (worker thread only: never touch plpy here)
def borrow(cfg):
    with LOCK:
        idle = S["conns"].setdefault((cfg["scheme"], cfg["host"], cfg["port"]), [])
        c = idle.pop() if idle else None
    if c is not None:
        # A pooled connection keeps the timeout it was opened with: apply the current one.
        c.timeout = cfg["timeout"]
        if c.sock is not None:
            c.sock.settimeout(cfg["timeout"])
        return c, True
    if cfg["scheme"] == "https":
        if S["ssl"] is None:
            S["ssl"] = ssl.create_default_context()
        return http.client.HTTPSConnection(cfg["host"], cfg["port"], timeout=cfg["timeout"], context=S["ssl"]), False
    return http.client.HTTPConnection(cfg["host"], cfg["port"], timeout=cfg["timeout"]), False


def give_back(cfg, c, reusable):
    if reusable:
        with LOCK:
            idle = S["conns"].setdefault((cfg["scheme"], cfg["host"], cfg["port"]), [])
            if len(idle) < 4:
                idle.append(c)
                return
    c.close()


def drop_idle(cfg):
    with LOCK:
        idle = S["conns"].pop((cfg["scheme"], cfg["host"], cfg["port"]), [])
    for c in idle:
        c.close()


def describe(status, raw):
    """The server's error without the request data it may echo (pydantic puts the input in 422s)."""
    try:
        d = json.loads(raw.decode())
    except ValueError:
        return "HTTP %d (%d-byte response that is not JSON)" % (status, len(raw))
    detail = d.get("detail") if isinstance(d, dict) else None
    if isinstance(detail, list):
        detail = "; ".join("%s: %s" % (".".join(str(x) for x in e.get("loc", [])), e.get("msg"))
                           for e in detail if isinstance(e, dict))
    if not isinstance(detail, str) or not detail:
        detail = "no detail"
    return "HTTP %d: %s" % (status, detail[:300])


def do_request(cfg, method, path, body, cancel):
    """Retries only when the server cannot have received the request (connect failures, a stale
    pooled connection) or said to try again (408, 429, 502, 503, 504). A request that may have
    reached the server, a read timeout above all, is never sent again."""
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if cfg["key"]:
        headers["Authorization"] = "Bearer " + cfg["key"]
    attempt, delay, stale_retried = 0, 0.5, False

    def backoff(reason):
        nonlocal attempt, delay
        attempt += 1
        if attempt > cfg["retries"]:
            raise Unavailable(reason)
        with LOCK:
            S["stats"]["retries"] += 1
        if cancel.wait(delay + random.random() * 0.25):
            raise Cancelled()
        delay = min(delay * 2, 8)

    while True:
        if cancel.is_set():
            raise Cancelled()
        c, reused = borrow(cfg)
        sent = False
        t0 = time.time()
        try:
            if c.sock is None:
                c.connect()
            sent = True
            c.request(method, path, body=body, headers=headers)
            resp = c.getresponse()
            raw = resp.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                resp.close()
                c.close()
                raise ApiError("server response is larger than %d bytes" % MAX_RESPONSE)
        except ConnectionRefusedError as e:
            c.close()
            raise Unavailable(str(e))
        except socket.timeout:
            c.close()
            if not sent:
                backoff("connect timed out after %g s" % cfg["timeout"])
                continue
            raise NoAnswer("no answer within %g s (decider.timeout); the request was not sent again. "
                           "If the server is only slow, raise decider.timeout" % cfg["timeout"])
        except STALE as e:
            c.close()
            if reused and not stale_retried:
                stale_retried = True     # the other idle connections are likely stale too
                drop_idle(cfg)
                continue
            raise Unavailable("%s: %s" % (type(e).__name__, e))
        except (http.client.HTTPException, OSError) as e:
            c.close()
            reason = "%s: %s" % (type(e).__name__, e)
            if sent:
                raise NoAnswer(reason + "; the request may have reached the server, so it was not sent again")
            backoff(reason)
            continue
        ms = (time.time() - t0) * 1000
        give_back(cfg, c, not resp.will_close)
        if resp.status == 200:
            try:
                return json.loads(raw.decode()), ms
            except ValueError:
                raise ApiError("server returned a %d-byte response that is not JSON" % len(raw))
        reason = describe(resp.status, raw)
        if resp.status in (408, 429, 502, 503, 504) and attempt < cfg["retries"]:
            backoff(reason)
            continue
        raise ApiError(reason)


def call(cfg, method, path, body=None):
    """Run the request on the session's worker thread and wait in 250 ms slices. The SPI no-op
    between slices lets statement_timeout and query cancel interrupt the wait.

    There is one worker for the whole session and it is never replaced, so this session never has
    two requests in flight: a request sent after a cancel queues behind the one still running."""
    if S["worker"] is None:
        S["worker"] = ThreadPoolExecutor(max_workers=1, thread_name_prefix="decider")
    cancel = threading.Event()
    fut = S["worker"].submit(do_request, cfg, method, path, body, cancel)
    while True:
        try:
            return fut.result(timeout=0.25)
        except FutureTimeout:
            pass
        try:
            plpy.execute(plan("noop", "SELECT 1"))
        except Exception:
            # Cancelled: a request not yet started is dropped; one in flight finishes, but is not retried.
            cancel.set()
            fut.cancel()
            raise


def fail(e):
    with LOCK:
        S["stats"]["errors"] += 1
    if isinstance(e, NoAnswer):
        plpy.error("decider: the Strands Decider server at %s did not answer: %s" % (S.get("last_url", "?"), e))
    if isinstance(e, Unavailable):
        plpy.error("decider: no Strands Decider server answering at %s (%s). Start one with: %s"
                   % (S.get("last_url", "?"), e, SERVE_HINT))
    plpy.error("decider: server rejected the request: %s" % e)

# ---------------------------------------------------------------- context-window check
def window(cfg):
    """The model's context window, from GET /health, cached per api_url. None when unknown."""
    if cfg["health_path"] is None:
        return None
    if cfg["url"] not in S["window"]:
        try:
            h, _ = call(cfg, "GET", cfg["health_path"])
            S["window"][cfg["url"]] = int(h.get("max_length") or 0) or None
        except (Unavailable, ApiError, ValueError, TypeError):
            S["window"][cfg["url"]] = None
    return S["window"][cfg["url"]]


def check_truncation(cfg, n_questions, input_tokens):
    # With one question the server reports exactly state + question tokens, capped at the window,
    # so reaching the window means the state was cut. With several questions the count includes
    # every question suffix, so it says nothing reliable about truncation; skip it.
    if cfg["truncation"] == "off" or n_questions != 1 or not input_tokens:
        return
    win = window(cfg)
    if not win or input_tokens < win:
        return
    with LOCK:
        S["stats"]["truncated"] += 1
    msg = ("the row did not fit the model's %d-token window and the server cut it (%d input tokens); "
           "the answer may ignore part of the row. Send fewer or shorter columns, e.g. decide(t.body, ...) "
           "or a view with only the columns the question needs" % (win, input_tokens))
    if cfg["truncation"] == "error":
        plpy.error("decider: " + msg)
    if not S["stmt"]["warned"]:
        S["stmt"]["warned"] = True
        plpy.warning("decider: " + msg + " (warned once per statement)")

# ---------------------------------------------------------------- operations
cfg = load_cfg()
S["last_url"] = cfg["url"]
stmt = S["stmt"]
if stmt["ts"] != cfg["ts"]:
    stmt.update(ts=cfg["ts"], rows=0, warned=False)

if op == "health":
    try:
        data, _ = call(cfg, "GET", cfg["health_path"] or "/health")
    except (Unavailable, ApiError) as e:
        fail(e)
    return json.dumps(data)

if op != "ask":
    plpy.error("decider: unknown operation %r" % op)

try:
    qs = json.loads(questions, object_pairs_hook=no_duplicates)
except ValueError as e:
    plpy.error("decider: questions are not valid JSON: %s" % e)
validate(qs)
try:
    st = json.loads(state)
except ValueError as e:
    plpy.error("decider: state is not valid JSON: %s" % e)

# Keyed by role too, so a SET ROLE in the same session never reuses another role's answers.
key = hashlib.sha256(json.dumps([cfg["role"], cfg["url"], cfg["model"], state, questions]).encode()).hexdigest()
if cfg["cache"]:
    hit = S["cache"].get(key)
    if hit is not None:
        S["stats"]["cache_hits"] += 1
        return json.dumps(hit)

if cfg["max_rows"] and stmt["rows"] + 1 > cfg["max_rows"]:
    plpy.error("decider: this statement would send more than %d rows to the decider "
               "(decider.max_rows_per_statement)" % cfg["max_rows"])
stmt["rows"] += 1

body = json.dumps({"model": cfg["model"], "state": st, "questions": qs}, ensure_ascii=False).encode()
try:
    data, ms = call(cfg, "POST", cfg["path"], body)
except (Unavailable, ApiError) as e:
    fail(e)

answers = data.get("answers") if isinstance(data, dict) else None
if not isinstance(answers, dict) or any(name not in answers for name in qs):
    with LOCK:
        S["stats"]["errors"] += 1
    plpy.error("decider: server response is missing answers for: %s"
               % ", ".join(sorted(n for n in qs if not isinstance(answers, dict) or n not in answers)))

usage = data.get("usage") or {}
tokens = int(usage.get("input_tokens") or 0)
with LOCK:
    st_ = S["stats"]
    st_["requests"] += 1
    st_["rows_evaluated"] += 1
    st_["input_tokens"] += tokens
    st_["client_ms"] += ms
    st_["server_ms"] += float(data.get("latency_ms") or 0)

check_truncation(cfg, len(qs), tokens)
if cfg["cache"]:
    cache = S["cache"]
    while len(cache) >= CACHE_MAX:
        cache.pop(next(iter(cache)))
    cache[key] = answers
if cfg["notices"] and stmt["rows"] % 100 == 0:
    plpy.notice("decider: %d rows judged in this statement (%.0f ms per request this session)"
                % (stmt["rows"], S["stats"]["client_ms"] / max(1, S["stats"]["requests"])))
return json.dumps(answers)
$py$;

COMMENT ON FUNCTION _decider(text, text, text) IS
  'Internal: sends one state and its questions to the Strands Decider server (op ''ask'') or reads GET /health (op ''health''). GRANT EXECUTE on it to the roles that may use the decider.';

-- ------------------------------------------------------------------ question builders (internal)

CREATE FUNCTION _decider_noul(statement text, when_true text, when_false text)
RETURNS json LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN $2 IS NULL AND $3 IS NULL
    THEN json_build_object('type', 'noul', 'instructions', $1)
    ELSE json_build_object('type', 'noul', 'instructions', $1,
                           'criteria', json_strip_nulls(json_build_object('true', $2, 'false', $3)))
  END
$$;

-- Builds one question. The same arguments always give the same JSON, so decide_eval() and
-- decide_confidence() share cache entries with decide_prob(), decide_choice() and decide_score().
CREATE FUNCTION _decider_question(question text, kind text, options text[], descriptions text[] DEFAULT NULL,
                                  when_true text DEFAULT NULL, when_false text DEFAULT NULL)
RETURNS json LANGUAGE plpgsql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$
BEGIN
  IF kind = 'noul' THEN
    IF options IS NOT NULL OR descriptions IS NOT NULL THEN
      RAISE EXCEPTION 'decider: options and descriptions are for choice and score questions, not noul';
    END IF;
    RETURN @extschema@._decider_noul(question, when_true, when_false);
  END IF;
  IF when_true IS NOT NULL OR when_false IS NOT NULL THEN
    RAISE EXCEPTION 'decider: when_true and when_false are for noul questions, not %', kind;
  END IF;
  IF kind = 'score' THEN
    IF descriptions IS NOT NULL THEN
      RAISE EXCEPTION 'decider: descriptions are for choice questions; score levels describe themselves';
    END IF;
    RETURN json_build_object('type', 'score', 'instructions', question, 'criteria', to_json(options));
  ELSIF kind = 'choice' THEN
    IF options IS NULL OR cardinality(options) < 2 THEN
      RAISE EXCEPTION 'decider: choice needs at least 2 options';
    END IF;
    IF array_position(options, NULL) IS NOT NULL THEN
      RAISE EXCEPTION 'decider: choice options must not be NULL';
    END IF;
    IF descriptions IS NOT NULL AND cardinality(descriptions) <> cardinality(options) THEN
      RAISE EXCEPTION 'decider: % descriptions given for % options', cardinality(descriptions), cardinality(options);
    END IF;
    -- An option without a description gets '' (as the upstream CLI does). strands-decider 0.2.0
    -- also accepts null, but '' keeps one request shape for every server version.
    RETURN json_build_object('type', 'choice', 'instructions', question, 'criteria',
      (SELECT json_object_agg(o, coalesce(d, '') ORDER BY i)
       FROM unnest(options, descriptions) WITH ORDINALITY AS u(o, d, i)));
  END IF;
  RAISE EXCEPTION 'decider: unknown kind % (expected noul, choice or score)', quote_literal(kind);
END
$$;

CREATE FUNCTION _decider_confidence(a jsonb)
RETURNS float8 LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog, pg_temp AS $$
  SELECT CASE WHEN a ? 'confidence' THEN (a->>'confidence')::float8
              ELSE abs(2 * (a->>'noul')::float8 - 1) END
$$;

-- ------------------------------------------------------------------ public API
-- Every function that can send a request is VOLATILE: the planner then never evaluates it while
-- planning (EXPLAIN sends nothing) and never copies a call into several places in a query.
-- Every function also pins search_path = pg_catalog, pg_temp, so a role that can create objects in
-- a schema on the caller's search_path (public, on PostgreSQL 14) cannot plant a better-matching
-- to_json(text) or similar and run code as the caller. That stops the wrappers being inlined;
-- the cost is microseconds against a model call of about 100 ms.

-- Probability (0..1) that the statement is true of the row. when_true / when_false optionally
-- describe what each answer means, which sharpens the boundary.
CREATE FUNCTION decide_prob(rec anyelement, statement text, when_true text DEFAULT NULL, when_false text DEFAULT NULL)
RETURNS float8 LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT (@extschema@._decider('ask', to_json($1)::text,
                   json_build_object('q', @extschema@._decider_noul($2, $3, $4))::text)->'q'->>'noul')::float8
$$;

-- Boolean predicate for WHERE. Threshold: argument, then decider.threshold, then 0.5.
CREATE FUNCTION decide(rec anyelement, statement text, threshold float8 DEFAULT NULL,
                       when_true text DEFAULT NULL, when_false text DEFAULT NULL)
RETURNS boolean LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT @extschema@.decide_prob($1, $2, $4, $5)
         >= coalesce($3, nullif(current_setting('decider.threshold', true), '')::float8, 0.5)
$$;

-- Pick one option. descriptions (same length as options) optionally explain each option.
CREATE FUNCTION decide_choice(rec anyelement, question text, options text[], descriptions text[] DEFAULT NULL)
RETURNS text LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT @extschema@._decider('ask', to_json($1)::text,
                  json_build_object('q', @extschema@._decider_question($2, 'choice', $3, $4))::text)->'q'->>'choice'
$$;

-- Probability-weighted position on ordered levels, lowest first (0 .. n-1).
CREATE FUNCTION decide_score(rec anyelement, question text, levels text[])
RETURNS float8 LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT (@extschema@._decider('ask', to_json($1)::text,
                   json_build_object('q', @extschema@._decider_question($2, 'score', $3))::text)->'q'->>'score')::float8
$$;

-- Same, normalised to 0..1.
CREATE FUNCTION decide_score_norm(rec anyelement, question text, levels text[])
RETURNS float8 LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT @extschema@.decide_score($1, $2, $3) / greatest(cardinality($3) - 1, 1)
$$;

-- Full answer object for one question: probabilities, legend, confidence. Takes the same
-- arguments as decide_prob() (when_true, when_false) and decide_choice() (descriptions), so
-- passing the same ones asks the same question and reuses its cached answer.
CREATE FUNCTION decide_eval(rec anyelement, question text, kind text DEFAULT 'noul', options text[] DEFAULT NULL,
                            descriptions text[] DEFAULT NULL, when_true text DEFAULT NULL, when_false text DEFAULT NULL)
RETURNS jsonb LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT @extschema@._decider('ask', to_json($1)::text,
                  json_build_object('q', @extschema@._decider_question($2, $3, $4, $5, $6, $7))::text)->'q'
$$;

-- Confidence (0..1) of a choice or score answer. A noul has no separate confidence; this
-- returns |2p - 1| for it, which is how far the probability sits from a coin flip.
-- One request per row (or none, when the same question is already cached).
CREATE FUNCTION decide_confidence(rec anyelement, question text, kind text, options text[] DEFAULT NULL,
                                  descriptions text[] DEFAULT NULL, when_true text DEFAULT NULL, when_false text DEFAULT NULL)
RETURNS float8 LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT @extschema@._decider_confidence(@extschema@.decide_eval($1, $2, $3, $4, $5, $6, $7))
$$;

-- Several questions about one row in one request: the decider reads the row once and each
-- extra question costs only its own tokens. questions is {name: {type, instructions, criteria}}
-- in the server's format; answers come back under the same names.
CREATE FUNCTION decide_ask(rec anyelement, questions json)
RETURNS jsonb LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$
  SELECT @extschema@._decider('ask', to_json($1)::text, $2::text)
$$;

-- The server's GET /health: loaded checkpoint, device, context window.
CREATE FUNCTION decider_health()
RETURNS jsonb LANGUAGE sql VOLATILE SET search_path = pg_catalog, pg_temp AS $$ SELECT @extschema@._decider('health', '', '') $$;

-- Session statistics.
CREATE FUNCTION decider_stats()
RETURNS jsonb LANGUAGE plpython3u VOLATILE SET search_path = pg_catalog, pg_temp AS $py$
import json
d = GD.get("decider", {})
s = {"requests": 0, "rows_evaluated": 0, "cache_hits": 0, "input_tokens": 0,
     "client_ms": 0.0, "server_ms": 0.0, "errors": 0, "retries": 0, "truncated": 0}
s.update(d.get("stats", {}))
s["client_ms"] = round(s["client_ms"], 1)
s["server_ms"] = round(s["server_ms"], 1)
s["cached_answers"] = len(d.get("cache", {}))
s["connections"] = sum(len(v) for v in d.get("conns", {}).values())
return json.dumps(s)
$py$;

-- Forget cached answers (and the cached context window) for this session.
CREATE FUNCTION decider_cache_clear()
RETURNS void LANGUAGE plpython3u VOLATILE SET search_path = pg_catalog, pg_temp AS $py$
if "decider" in GD:
    GD["decider"]["cache"].clear()
    GD["decider"]["window"].clear()
$py$;

CREATE FUNCTION decider_version() RETURNS text LANGUAGE sql IMMUTABLE SET search_path = pg_catalog, pg_temp AS $$ SELECT '0.1.0' $$;

-- ------------------------------------------------------------------ privileges
-- Nobody but the owner can send requests until an administrator grants it:
--   GRANT EXECUTE ON FUNCTION decider._decider(text, text, text), decider._decider_endpoint(),
--     decider.decider_health(), decider.decider_stats(), decider.decider_cache_clear() TO app_role;
-- The public wrappers keep EXECUTE for PUBLIC; they run as the caller, so they fail with
-- "permission denied for function _decider" for a role without that grant.
REVOKE ALL ON FUNCTION _decider(text, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION _decider_endpoint() FROM PUBLIC;
REVOKE ALL ON FUNCTION decider_health() FROM PUBLIC;
REVOKE ALL ON FUNCTION decider_stats() FROM PUBLIC;
REVOKE ALL ON FUNCTION decider_cache_clear() FROM PUBLIC;

COMMENT ON TABLE decider_config IS
  'Administrator-only decider settings. api_url: the Strands Decider endpoint (default http://127.0.0.1:8000/v1/systemone).';
COMMENT ON FUNCTION decide(anyelement, text, float8, text, text) IS
  'True when the statement holds for the row (Strands Decider). Usage: WHERE decide(tbl, ''statement'')';
COMMENT ON FUNCTION decide_prob(anyelement, text, text, text) IS 'Probability that the statement holds for the row.';
COMMENT ON FUNCTION decide_choice(anyelement, text, text[], text[]) IS 'Classifies the row into one of the options.';
COMMENT ON FUNCTION decide_score(anyelement, text, text[]) IS 'Probability-weighted level of the row on an ordered scale.';
COMMENT ON FUNCTION decide_eval(anyelement, text, text, text[], text[], text, text) IS 'Full answer object for one question.';
COMMENT ON FUNCTION decide_confidence(anyelement, text, text, text[], text[], text, text) IS 'Confidence of the answer to one question.';
COMMENT ON FUNCTION decide_ask(anyelement, json) IS 'Several decider questions about one row in one request.';
