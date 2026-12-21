#!/usr/bin/env python3
"""llm-budget-guard — local-first LLM cost guard for AI agents.

Zero-dependency Python 3.9+ (stdlib only). Subcommands:

  estimate        Token / USD cost estimate across major models + free tiers
  check-endpoint  Latency & HTTP health check for an OpenAI-compatible URL
  guard           Record spend in local SQLite; exit non-zero if the daily
                  USD cap would be exceeded (fail-closed)
  report          JSON / Markdown spend summary from the local database
  mcp             Stdio JSON-RPC 2.0 MCP server (estimate_cost,
                  check_endpoint, record_usage, budget_status)

Everything runs locally. The only network call this tool ever makes is the
endpoint *you* pass to ``check-endpoint``. No telemetry, no uploads, and API
keys are read from an environment variable you name — never printed, never
stored.

Prices below are list-price snapshots for estimation only. Providers change
pricing and free-tier limits often; verify against the provider before you
rely on a number for billing. Override any price at call time with
``--input-price`` / ``--output-price`` (USD per 1M tokens).
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

__version__ = "0.1.0"

# --------------------------------------------------------------------------
# Model catalogue: USD per 1M tokens (input, output). Estimation snapshot.
# "free" entries are free-tier / local routes: $0 list price, but subject to
# the provider's rate limits, quotas, and terms — they are not unlimited.
# --------------------------------------------------------------------------
MODELS = {
    # Anthropic
    "claude-opus-4-5":   {"provider": "Anthropic", "input": 5.00, "output": 25.00},
    "claude-sonnet-4-5": {"provider": "Anthropic", "input": 3.00, "output": 15.00},
    "claude-haiku-4-5":  {"provider": "Anthropic", "input": 1.00, "output": 5.00},
    # OpenAI
    "gpt-5":             {"provider": "OpenAI", "input": 1.25, "output": 10.00},
    "gpt-5-mini":        {"provider": "OpenAI", "input": 0.25, "output": 2.00},
    "gpt-4o":            {"provider": "OpenAI", "input": 2.50, "output": 10.00},
    "gpt-4o-mini":       {"provider": "OpenAI", "input": 0.15, "output": 0.60},
    # Google
    "gemini-2.5-pro":        {"provider": "Google", "input": 1.25, "output": 10.00},
    "gemini-2.5-flash":      {"provider": "Google", "input": 0.30, "output": 2.50},
    "gemini-2.5-flash-lite": {"provider": "Google", "input": 0.10, "output": 0.40},
    # xAI / DeepSeek / Groq-hosted open weights
    "grok-4":            {"provider": "xAI", "input": 3.00, "output": 15.00},
    "deepseek-chat":     {"provider": "DeepSeek", "input": 0.27, "output": 1.10},
    "llama-3.3-70b":     {"provider": "Groq", "input": 0.59, "output": 0.79},
    # Free alternatives ($0 list price; rate-limited / local)
    "gemini-2.5-flash-free": {
        "provider": "Google AI Studio (free tier)", "input": 0.0, "output": 0.0,
        "free": True, "note": "Free tier, daily request quota applies.",
    },
    "llama-3.3-70b-free": {
        "provider": "Groq (free tier)", "input": 0.0, "output": 0.0,
        "free": True, "note": "Free tier, tokens-per-minute/day limits apply.",
    },
    "openrouter-free": {
        "provider": "OpenRouter (:free models)", "input": 0.0, "output": 0.0,
        "free": True, "note": "Models suffixed :free; daily request cap applies.",
    },
    "ollama-local": {
        "provider": "Ollama (local)", "input": 0.0, "output": 0.0,
        "free": True, "note": "Runs on your hardware; cost is electricity only.",
    },
}

ALIASES = {
    "sonnet": "claude-sonnet-4-5",
    "opus": "claude-opus-4-5",
    "haiku": "claude-haiku-4-5",
    "flash": "gemini-2.5-flash",
    "llama": "llama-3.3-70b",
}

DEFAULT_DB = os.environ.get(
    "LLM_BUDGET_GUARD_DB",
    str(Path.home() / ".llm-budget-guard" / "spend.db"),
)


def resolve_model(name):
    """Return the canonical model id, or None if unknown."""
    if not name:
        return None
    key = name.strip().lower()
    if key in MODELS:
        return key
    return ALIASES.get(key)


def estimate_tokens(text):
    """Rough token estimate without a tokenizer dependency.

    Heuristic: ~4 chars/token for Latin text, ~1 token per CJK character,
    blended with a words-based estimate. Expect roughly +/-20% versus a
    real BPE tokenizer; use --input-tokens when you have exact counts.
    """
    if not text:
        return 0
    cjk = len(re.findall(r"[぀-ヿ㐀-鿿가-힯]", text))
    rest = len(text) - cjk
    by_chars = rest / 4.0
    by_words = len(text.split()) * 1.33
    return max(1, int(round(cjk + max(by_chars, by_words * 0.75))))


def cost_usd(model, input_tokens, output_tokens,
             input_price=None, output_price=None):
    """USD cost for one call. Unknown model + no override prices = error."""
    info = MODELS.get(model or "")
    if info is None and (input_price is None or output_price is None):
        raise ValueError(
            "unknown model %r (known: %s); or pass --input-price/--output-price"
            % (model, ", ".join(sorted(MODELS)))
        )
    pin = input_price if input_price is not None else info["input"]
    pout = output_price if output_price is not None else info["output"]
    return (input_tokens * pin + output_tokens * pout) / 1_000_000.0


def estimate(input_tokens, output_tokens, models=None):
    """Cost rows for the requested models (default: all), cheapest first."""
    names = models or list(MODELS)
    rows = []
    for name in names:
        canonical = resolve_model(name)
        if canonical is None:
            raise ValueError("unknown model %r" % (name,))
        info = MODELS[canonical]
        rows.append({
            "model": canonical,
            "provider": info["provider"],
            "free": bool(info.get("free")),
            "note": info.get("note", ""),
            "input_price_per_1m": info["input"],
            "output_price_per_1m": info["output"],
            "input_tokens": int(input_tokens),
            "output_tokens": int(output_tokens),
            "cost_usd": round(cost_usd(canonical, input_tokens, output_tokens), 6),
        })
    rows.sort(key=lambda r: (r["cost_usd"], r["model"]))
    return rows


# --------------------------------------------------------------------------
# Endpoint health check
# --------------------------------------------------------------------------
def models_url(base_url, path=None):
    base = base_url.rstrip("/")
    if path:
        return base + (path if path.startswith("/") else "/" + path)
    if base.endswith("/models"):
        return base
    if base.endswith("/v1"):
        return base + "/models"
    return base + "/v1/models"


def check_endpoint(base_url, api_key=None, timeout=10.0, path=None):
    """GET <base>/v1/models; report status, latency, and model ids seen."""
    url = models_url(base_url, path)
    headers = {"Accept": "application/json",
               "User-Agent": "llm-budget-guard/%s" % __version__}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, headers=headers, method="GET")
    started = time.monotonic()
    result = {"url": url, "ok": False, "status": None,
              "latency_ms": None, "models": [], "error": None}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(2_000_000)
            result["status"] = resp.status
    except urllib.error.HTTPError as exc:  # server answered, just not 2xx
        body = exc.read(2_000_000) if hasattr(exc, "read") else b""
        result["status"] = exc.code
        result["error"] = "HTTP %s %s" % (exc.code, exc.reason)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        result["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
        result["error"] = str(getattr(exc, "reason", exc))
        return result
    result["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
    result["ok"] = bool(result["status"] and 200 <= result["status"] < 300)
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            result["models"] = [str(m.get("id")) for m in data
                                if isinstance(m, dict) and m.get("id")][:50]
    except (ValueError, UnicodeDecodeError):
        if result["ok"]:
            result["error"] = "2xx response was not JSON (not OpenAI-shaped?)"
    result["model_count"] = len(result["models"])
    return result


# --------------------------------------------------------------------------
# Spend ledger (SQLite, local only)
# --------------------------------------------------------------------------
def open_db(db_path):
    path = Path(db_path).expanduser()
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS usage ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " ts_utc TEXT NOT NULL, day TEXT NOT NULL, model TEXT NOT NULL,"
        " input_tokens INTEGER NOT NULL DEFAULT 0,"
        " output_tokens INTEGER NOT NULL DEFAULT 0,"
        " cost_usd REAL NOT NULL, label TEXT NOT NULL DEFAULT '')"
    )
    conn.commit()
    return conn


def _today():
    return datetime.now(timezone.utc).date().isoformat()


def spent_on(conn, day):
    row = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0), COUNT(*) FROM usage WHERE day = ?",
        (day,),
    ).fetchone()
    return float(row[0]), int(row[1])


def record_usage(db_path, model, input_tokens=0, output_tokens=0,
                 cost=None, label="", cap=None,
                 input_price=None, output_price=None):
    """Record one call's spend. With a cap, fail closed: if today's total
    plus this cost would exceed the cap, nothing is recorded and the result
    has ``allowed: False``. Database errors raise — callers must treat any
    error as 'not allowed' (that is the fail-closed contract)."""
    canonical = resolve_model(model) or (model or "unknown")
    if cost is None:
        cost = cost_usd(canonical, input_tokens, output_tokens,
                        input_price, output_price)
    cost = float(cost)
    if cost < 0:
        raise ValueError("cost must be >= 0")
    conn = open_db(db_path)
    try:
        day = _today()
        spent, calls = spent_on(conn, day)
        if cap is not None and spent + cost > float(cap):
            return {"allowed": False, "recorded": False, "day": day,
                    "model": canonical, "cost_usd": round(cost, 6),
                    "spent_today_usd": round(spent, 6),
                    "cap_usd": float(cap),
                    "remaining_usd": round(max(0.0, float(cap) - spent), 6),
                    "calls_today": calls,
                    "reason": "daily cap would be exceeded; not recorded"}
        conn.execute(
            "INSERT INTO usage (ts_utc, day, model, input_tokens,"
            " output_tokens, cost_usd, label) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), day, canonical,
             int(input_tokens), int(output_tokens), cost, label or ""),
        )
        conn.commit()
        spent_after, calls_after = spent_on(conn, day)
        result = {"allowed": True, "recorded": True, "day": day,
                  "model": canonical, "cost_usd": round(cost, 6),
                  "spent_today_usd": round(spent_after, 6),
                  "calls_today": calls_after}
        if cap is not None:
            result["cap_usd"] = float(cap)
            result["remaining_usd"] = round(max(0.0, float(cap) - spent_after), 6)
        return result
    finally:
        conn.close()


def budget_status(db_path, cap=None):
    conn = open_db(db_path)
    try:
        day = _today()
        spent, calls = spent_on(conn, day)
    finally:
        conn.close()
    result = {"day": day, "spent_today_usd": round(spent, 6),
              "calls_today": calls, "cap_usd": cap,
              "remaining_usd": None, "exceeded": False}
    if cap is not None:
        result["remaining_usd"] = round(max(0.0, float(cap) - spent), 6)
        result["exceeded"] = spent > float(cap)
    return result


def report(db_path, days=7, since=None):
    if since is None:
        since = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
    conn = open_db(db_path)
    try:
        total, calls = conn.execute(
            "SELECT COALESCE(SUM(cost_usd),0), COUNT(*) FROM usage"
            " WHERE day >= ?", (since,)).fetchone()
        by_day = conn.execute(
            "SELECT day, SUM(cost_usd), COUNT(*) FROM usage WHERE day >= ?"
            " GROUP BY day ORDER BY day", (since,)).fetchall()
        by_model = conn.execute(
            "SELECT model, SUM(cost_usd), COUNT(*), SUM(input_tokens),"
            " SUM(output_tokens) FROM usage WHERE day >= ?"
            " GROUP BY model ORDER BY SUM(cost_usd) DESC", (since,)).fetchall()
    finally:
        conn.close()
    return {
        "since": since,
        "total_usd": round(float(total), 6),
        "calls": int(calls),
        "by_day": [{"day": d, "cost_usd": round(float(c), 6), "calls": int(n)}
                   for d, c, n in by_day],
        "by_model": [{"model": m, "cost_usd": round(float(c), 6),
                      "calls": int(n), "input_tokens": int(i or 0),
                      "output_tokens": int(o or 0)}
                     for m, c, n, i, o in by_model],
    }


def report_markdown(data):
    lines = ["# LLM spend report (since %s)" % data["since"], "",
             "**Total: $%.4f across %d call(s)**" % (data["total_usd"], data["calls"]),
             "", "## By day", "", "| Day | Cost (USD) | Calls |", "|---|---:|---:|"]
    lines += ["| %s | %.4f | %d |" % (r["day"], r["cost_usd"], r["calls"])
              for r in data["by_day"]] or ["| — | 0.0000 | 0 |"]
    lines += ["", "## By model", "",
              "| Model | Cost (USD) | Calls | Input tok | Output tok |",
              "|---|---:|---:|---:|---:|"]
    lines += ["| %s | %.4f | %d | %d | %d |" % (
        r["model"], r["cost_usd"], r["calls"], r["input_tokens"], r["output_tokens"])
        for r in data["by_model"]] or ["| — | 0.0000 | 0 | 0 | 0 |"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# MCP server (stdio, JSON-RPC 2.0, newline-delimited)
# --------------------------------------------------------------------------
MCP_TOOLS = [
    {
        "name": "estimate_cost",
        "description": "Estimate token/USD cost of a call across major models "
                       "plus free-tier alternatives. Pass text or token counts.",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string"},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
            "models": {"type": "array", "items": {"type": "string"}},
        }},
    },
    {
        "name": "check_endpoint",
        "description": "Health-check an OpenAI-compatible base URL "
                       "(GET /v1/models): status, latency, model ids. "
                       "api_key_env names an env var holding the key; "
                       "the key itself is never returned.",
        "inputSchema": {"type": "object", "required": ["url"], "properties": {
            "url": {"type": "string"},
            "api_key_env": {"type": "string"},
            "timeout_seconds": {"type": "number"},
        }},
    },
    {
        "name": "record_usage",
        "description": "Record one call's spend in the local SQLite ledger. "
                       "If cap_usd is given and today's spend plus this cost "
                       "would exceed it, nothing is recorded and the result "
                       "is an error (fail-closed).",
        "inputSchema": {"type": "object", "required": ["model"], "properties": {
            "model": {"type": "string"},
            "input_tokens": {"type": "integer", "minimum": 0},
            "output_tokens": {"type": "integer", "minimum": 0},
            "cost_usd": {"type": "number", "minimum": 0},
            "cap_usd": {"type": "number", "minimum": 0},
            "label": {"type": "string"},
            "db_path": {"type": "string"},
        }},
    },
    {
        "name": "budget_status",
        "description": "Today's recorded spend, call count, and remaining "
                       "budget under an optional daily cap (USD).",
        "inputSchema": {"type": "object", "properties": {
            "cap_usd": {"type": "number", "minimum": 0},
            "db_path": {"type": "string"},
        }},
    },
]


def _mcp_call(name, args):
    args = args or {}
    if name == "estimate_cost":
        in_tok = args.get("input_tokens")
        if in_tok is None:
            in_tok = estimate_tokens(args.get("text") or "")
        out_tok = args.get("output_tokens", 500)
        return {"input_tokens": int(in_tok), "output_tokens": int(out_tok),
                "estimates": estimate(int(in_tok), int(out_tok), args.get("models")),
                "note": "List-price snapshot; verify with the provider."}
    if name == "check_endpoint":
        key = os.environ.get(args["api_key_env"]) if args.get("api_key_env") else None
        return check_endpoint(args["url"], api_key=key,
                              timeout=float(args.get("timeout_seconds", 10)))
    if name == "record_usage":
        result = record_usage(
            args.get("db_path") or DEFAULT_DB, args["model"],
            input_tokens=int(args.get("input_tokens", 0)),
            output_tokens=int(args.get("output_tokens", 0)),
            cost=args.get("cost_usd"), label=args.get("label", ""),
            cap=args.get("cap_usd"))
        if not result["allowed"]:
            raise PermissionError(json.dumps(result))
        return result
    if name == "budget_status":
        return budget_status(args.get("db_path") or DEFAULT_DB,
                             cap=args.get("cap_usd"))
    raise ValueError("unknown tool %r" % (name,))


def run_mcp(stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout

    def send(payload):
        stdout.write(json.dumps(payload) + "\n")
        stdout.flush()

    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:  # notification, e.g. notifications/initialized
            continue
        if method == "initialize":
            result = {
                "protocolVersion": (msg.get("params") or {}).get(
                    "protocolVersion", "2024-11-05"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "llm-budget-guard",
                               "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            params = msg.get("params") or {}
            try:
                data = _mcp_call(params.get("name"), params.get("arguments"))
                result = {"content": [{"type": "text",
                                       "text": json.dumps(data, indent=2)}],
                          "structuredContent": data, "isError": False}
            except Exception as exc:  # fail-closed: errors are tool errors
                result = {"content": [{"type": "text", "text": str(exc)}],
                          "isError": True}
        else:
            send({"jsonrpc": "2.0", "id": msg_id,
                  "error": {"code": -32601,
                            "message": "method not found: %s" % method}})
            continue
        send({"jsonrpc": "2.0", "id": msg_id, "result": result})
    return 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _cap_from(args):
    if getattr(args, "cap", None) is not None:
        return args.cap
    env = os.environ.get("LLM_BUDGET_GUARD_DAILY_CAP_USD")
    return float(env) if env else None


def cmd_estimate(args):
    if args.file:
        text = Path(args.file).read_text(encoding="utf-8", errors="replace")
        in_tok = estimate_tokens(text)
    elif args.text is not None:
        in_tok = estimate_tokens(args.text)
    elif args.input_tokens is not None:
        in_tok = args.input_tokens
    else:
        in_tok = estimate_tokens(sys.stdin.read())
    out_tok = args.output_tokens if args.output_tokens is not None else 500
    rows = estimate(in_tok, out_tok, args.model)
    if args.json:
        print(json.dumps({"input_tokens": in_tok, "output_tokens": out_tok,
                          "estimates": rows,
                          "note": "List-price snapshot; verify with the provider."},
                         indent=2))
        return 0
    print("Estimated input tokens: %d   assumed output tokens: %d" % (in_tok, out_tok))
    print("%-26s %-28s %10s  %s" % ("MODEL", "PROVIDER", "COST USD", ""))
    for r in rows:
        tag = "FREE*" if r["free"] else ""
        print("%-26s %-28s %10.6f  %s" % (r["model"], r["provider"][:28],
                                           r["cost_usd"], tag))
    print("* Free tier / local: $0 list price, provider rate limits apply. "
          "Prices are a snapshot — verify before billing decisions.")
    return 0


def cmd_check_endpoint(args):
    key = os.environ.get(args.api_key_env) if args.api_key_env else None
    if args.api_key_env and not key:
        print("warning: env var %s is not set; checking without a key"
              % args.api_key_env, file=sys.stderr)
    result = check_endpoint(args.url, api_key=key, timeout=args.timeout,
                            path=args.path)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print("%s %s" % ("OK  " if result["ok"] else "FAIL", result["url"]))
        print("status: %s   latency: %s ms   models: %d"
              % (result["status"], result["latency_ms"],
                 result.get("model_count", 0)))
        if result["models"]:
            print("models: " + ", ".join(result["models"][:10]))
        if result["error"]:
            print("error: " + str(result["error"]))
    return 0 if result["ok"] else 1


def cmd_guard(args):
    """Exit 0 = allowed (and recorded, unless --check-only).
    Exit 2 = cap exceeded or ledger unreadable (fail-closed)."""
    cap = _cap_from(args)
    if cap is None:
        print("error: no daily cap given (--cap USD or "
              "LLM_BUDGET_GUARD_DAILY_CAP_USD); refusing to run unguarded",
              file=sys.stderr)
        return 2
    try:
        if args.check_only:
            status = budget_status(args.db, cap=cap)
            proposed = args.cost
            if proposed is None and args.model:
                proposed = cost_usd(resolve_model(args.model) or args.model,
                                    args.input_tokens, args.output_tokens,
                                    args.input_price, args.output_price)
            allowed = (status["spent_today_usd"] + (proposed or 0.0)) <= cap
            result = dict(status, allowed=allowed, recorded=False,
                          proposed_cost_usd=proposed)
        else:
            if args.cost is None and not args.model:
                print("error: pass --cost USD, or --model with token counts",
                      file=sys.stderr)
                return 2
            result = record_usage(
                args.db, args.model or "manual",
                input_tokens=args.input_tokens,
                output_tokens=args.output_tokens, cost=args.cost,
                label=args.label, cap=cap,
                input_price=args.input_price, output_price=args.output_price)
            allowed = result["allowed"]
    except Exception as exc:  # fail-closed on ANY ledger/pricing error
        print("error: guard failed closed: %s" % exc, file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    elif allowed:
        print("allowed: spent $%.4f of $%.2f today ($%.4f left)%s"
              % (result["spent_today_usd"], cap, result["remaining_usd"],
                 "" if result.get("recorded") else " [check only]"))
    else:
        print("BLOCKED: daily cap $%.2f would be exceeded "
              "(spent $%.4f today); nothing recorded"
              % (cap, result["spent_today_usd"]), file=sys.stderr)
    return 0 if allowed else 2


def cmd_report(args):
    data = report(args.db, days=args.days, since=args.since)
    if args.format == "markdown":
        sys.stdout.write(report_markdown(data))
    else:
        print(json.dumps(data, indent=2))
    return 0


def build_parser():
    p = argparse.ArgumentParser(
        prog="llm-budget-guard",
        description="Local-first LLM cost guard, token estimator, free-tier "
                    "endpoint health tester & hard daily budget cap enforcer "
                    "for AI agents. Stdlib only; no telemetry.")
    p.add_argument("--version", action="version",
                   version="llm-budget-guard " + __version__)
    sub = p.add_subparsers(dest="command", required=True)

    e = sub.add_parser("estimate", help="token/USD cost across models + free tiers")
    e.add_argument("--text", help="prompt text to estimate (default: read stdin)")
    e.add_argument("--file", help="file whose contents are the prompt")
    e.add_argument("--input-tokens", type=int, help="exact input token count")
    e.add_argument("--output-tokens", type=int, default=None,
                   help="assumed output tokens (default: 500)")
    e.add_argument("--model", action="append",
                   help="limit to this model (repeatable)")
    e.add_argument("--json", action="store_true")
    e.set_defaults(func=cmd_estimate)

    c = sub.add_parser("check-endpoint",
                       help="latency/HTTP health check for an OpenAI-compatible URL")
    c.add_argument("url", help="base URL, e.g. https://api.openai.com/v1 "
                               "or http://localhost:11434/v1 (Ollama)")
    c.add_argument("--api-key-env",
                   help="name of env var holding the API key (never printed)")
    c.add_argument("--timeout", type=float, default=10.0)
    c.add_argument("--path", help="override health path (default: /v1/models)")
    c.add_argument("--json", action="store_true")
    c.set_defaults(func=cmd_check_endpoint)

    g = sub.add_parser("guard", help="record spend; exit non-zero if the daily "
                                     "USD cap would be exceeded (fail-closed)")
    g.add_argument("--cap", type=float,
                   help="daily cap in USD (or LLM_BUDGET_GUARD_DAILY_CAP_USD)")
    g.add_argument("--db", default=DEFAULT_DB,
                   help="SQLite ledger path (default: %(default)s)")
    g.add_argument("--model", help="model id, for pricing the call")
    g.add_argument("--input-tokens", type=int, default=0)
    g.add_argument("--output-tokens", type=int, default=0)
    g.add_argument("--cost", type=float,
                   help="exact cost in USD (overrides model pricing)")
    g.add_argument("--input-price", type=float,
                   help="override input price, USD per 1M tokens")
    g.add_argument("--output-price", type=float,
                   help="override output price, USD per 1M tokens")
    g.add_argument("--label", default="", help="free-text label for the ledger")
    g.add_argument("--check-only", action="store_true",
                   help="check the cap without recording anything")
    g.add_argument("--json", action="store_true")
    g.set_defaults(func=cmd_guard)

    r = sub.add_parser("report", help="JSON/Markdown spend summary")
    r.add_argument("--db", default=DEFAULT_DB)
    r.add_argument("--days", type=int, default=7)
    r.add_argument("--since", help="start day YYYY-MM-DD (overrides --days)")
    r.add_argument("--format", choices=("json", "markdown"), default="json")
    r.set_defaults(func=cmd_report)

    m = sub.add_parser("mcp", help="stdio MCP server (estimate_cost, "
                                   "check_endpoint, record_usage, budget_status)")
    m.set_defaults(func=lambda args: run_mcp())
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (ValueError, OSError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
