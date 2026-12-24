# llm-budget-guard

**Local-first LLM cost guard, token estimator, free-tier endpoint health
tester & hard budget cap enforcer for AI agents** (Claude Code, OpenClaw,
Hermes, Cursor, Gemini CLI).

Agents burn money quietly: a loop, a retry storm, one oversized context.
`llm-budget-guard` puts a meter and a circuit breaker in front of that —
one zero-dependency Python file, a local SQLite ledger, no telemetry, no
uploads, no API keys stored.

![llm-budget-guard 30-second live demo](https://www.chaladshop.store/demos/media/demo-llm-budget-guard.gif)

[Watch 30s HD Demo (MP4 with Audio)](https://www.chaladshop.store/demos/media/demo-llm-budget-guard.mp4) · [Pro Router Pack ($19 one-time)](https://buy.stripe.com/8x27sKarj3TG3Qe0hWcjS03) · [Storefront](https://www.chaladshop.store)

<!-- LIVE-MCP-START -->
## Try Live MCP (Zero Install)

Test the hosted Chaladshop MCP server directly in Claude Code, Cursor, or any Streamable HTTP MCP client — **no local install required** (listed in the [Official MCP Registry](https://registry.modelcontextprotocol.io/v0/servers?search=chaladshop) as `store.chaladshop.www/ai-tools`):

```bash
claude mcp add --transport http chaladshop https://www.chaladshop.store/mcp
```

Or add to your Cursor / MCP client config (`https://www.chaladshop.store/mcp`, Streamable HTTP):

```json
{
  "mcpServers": {
    "chaladshop": {
      "type": "http",
      "url": "https://www.chaladshop.store/mcp"
    }
  }
}
```

Hosted tools: `estimate_context_tokens`, `audit_skill_markdown`, `calculate_storefront_fees`, `list_chaladshop_mit_tools`.
<!-- LIVE-MCP-END -->

## What it does

| Command | What you get |
|---|---|
| `llm-budget-guard estimate --file prompt.txt` | Token + USD cost across Claude / GPT / Gemini / Grok / DeepSeek / Llama, cheapest-first, **including $0 free-tier and local alternatives** |
| `llm-budget-guard check-endpoint https://api.groq.com/openai/v1 --api-key-env GROQ_API_KEY` | Latency, HTTP status, and model list for any OpenAI-compatible URL (free tiers, Ollama, your own gateway) |
| `llm-budget-guard guard --cap 5.00 --model gpt-4o-mini --input-tokens 12000 --output-tokens 3000` | Records spend locally; **exits non-zero and records nothing if the daily cap would be exceeded** (fail-closed) |
| `llm-budget-guard report --days 7 --format markdown` | Spend summary by day and by model, JSON or Markdown |
| `llm-budget-guard mcp` | Stdio MCP server: `estimate_cost`, `check_endpoint`, `record_usage`, `budget_status` |

## Install

Requirements: Python 3.9+. Nothing else — stdlib only.

```bash
git clone https://github.com/chaladshop/llm-budget-guard.git
cd llm-budget-guard
pip install .            # installs the `llm-budget-guard` command
llm-budget-guard --help
```

No install? It is a single file: `python3 llm_budget_guard.py --help`

### As an Agent Skill

```bash
npx skills add chaladshop/llm-budget-guard
```

The canonical skill lives at
[`skills/llm-budget-guard/SKILL.md`](skills/llm-budget-guard/SKILL.md).
This repo also ships manifests for Claude Code (`.claude-plugin/`),
Cursor (`.cursor-plugin/`), Grok (`.grok-plugin/`), Gemini CLI
(`gemini-extension.json`), Glama (`glama.json`), and a local MCP
descriptor (`mcp.json`) — one repo, zero duplicate code.

## Quickstart

```bash
# 1. What would this prompt cost — and can a free tier do it?
llm-budget-guard estimate --file prompt.txt --output-tokens 2000

# 2. Is the free endpoint alive right now?
llm-budget-guard check-endpoint http://localhost:11434/v1        # Ollama
llm-budget-guard check-endpoint https://api.groq.com/openai/v1 --api-key-env GROQ_API_KEY

# 3. Wire the circuit breaker into your agent loop / cron / CI:
export LLM_BUDGET_GUARD_DAILY_CAP_USD=5.00
llm-budget-guard guard --check-only --model claude-sonnet-4-5 \
  --input-tokens 200000 --output-tokens 20000 || exit 1   # stop before spending
# ... run the agent ...
llm-budget-guard guard --model claude-sonnet-4-5 \
  --input-tokens 182340 --output-tokens 14110 --label "nightly-agent"

# 4. See where it went
llm-budget-guard report --days 7 --format markdown
```

## Fail-closed, on purpose

`guard` exits `2` — and records nothing — when the cap would be exceeded,
when no cap is configured, or when the ledger cannot be read or written.
A budget guard that fails *open* is just a log file. Blocked spend never
enters the ledger, so the report always reflects money actually spent.

## Honest limits

- Token counts from raw text are a heuristic (~±20% vs a real tokenizer);
  pass `--input-tokens` / `--output-tokens` when you have exact usage.
- Model prices are a list-price snapshot for estimation. Providers change
  pricing and free-tier quotas often — verify before billing decisions,
  and override any price with `--input-price` / `--output-price`
  (USD per 1M tokens).
- Free tiers are rate-limited, not unlimited. `check-endpoint` tells you
  an endpoint answers; it cannot tell you your remaining quota.
- The ledger is a local SQLite file (`~/.llm-budget-guard/spend.db`,
  override with `--db` / `LLM_BUDGET_GUARD_DB`). Days are UTC. It guards
  cooperating agents on one machine; it is not a provider-side hard limit.

## Docker

```bash
docker build -t llm-budget-guard .
docker run --rm llm-budget-guard estimate --input-tokens 50000 --output-tokens 10000
docker run --rm -i llm-budget-guard mcp    # stdio MCP server
```

## Development

```bash
python3 -m py_compile llm_budget_guard.py
python3 llm_budget_guard.py --help
python3 tests/test_smoke.py
```

## Pricing

Free and MIT-licensed, forever. A hosted Pro tier for teams (shared
budgets, alerts, dashboards) is planned — see [PRICING.md](PRICING.md).

## License

MIT — see [LICENSE](LICENSE).

## Landing Page & Pricing

- Live docs & checkout: **https://chaladshop.github.io/llm-budget-guard/**
- **Free Self-Hosted CLI + Skill + MCP:** `$0` forever (MIT)
- **Pro Router Pack ($19 one-time):** [Buy via Stripe](https://buy.stripe.com/8x27sKarj3TG3Qe0hWcjS03)
- **All-Access AI Agent Suite Bundle ($39 one-time):** [Get All Pro Packs via Stripe](https://buy.stripe.com/4gM7sK0QJ4XKbiG2q4cjS02) — includes `llm-budget-guard` + [`reelpack`](https://github.com/chaladshop/reelpack) + all future Chaladshop Pro Packs

<!-- CHALADSHOP-10-SUITE -->
---

## Part of the Chaladshop 11-Tool Local-First AI Agent Suite

Explore all **11 MIT open-core CLI tools & stdio MCP servers** plus our hosted Streamable HTTP MCP endpoint (`https://www.chaladshop.store/mcp`, Official MCP Registry: `store.chaladshop.www/ai-tools`):
- **GitHub Studio & All 11 Repos:** [github.com/chaladshop](https://github.com/chaladshop)
- **Full Directory & Live CLI Specimen:** [www.chaladshop.store](https://www.chaladshop.store)
- **All-Access Pro Suite Bundle ($39 one-time — use `LAUNCH20` for 20% off → $31.20):** [Unlock All-Access Suite](https://buy.stripe.com/4gM7sK0QJ4XKbiG2q4cjS02)
- **Free AI Agent Cheat Sheet:** [Get Free Kit](https://www.chaladshop.store/#free-kit)

If this saves you time or fees, a star helps other developers find it.
