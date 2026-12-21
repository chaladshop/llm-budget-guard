"""Smoke tests: CLI surface, estimate, guard fail-closed, report,
check-endpoint against a local stub, and the MCP stdio protocol.
No network, no API keys.

Run: python3 tests/test_smoke.py   (or python3 -m pytest tests/)
"""
import json
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLI = [sys.executable, str(ROOT / "llm_budget_guard.py")]
sys.path.insert(0, str(ROOT))
import llm_budget_guard as lbg  # noqa: E402


def run(*argv, **kw):
    return subprocess.run(CLI + list(argv), capture_output=True, text=True, **kw)


def test_help_exits_zero_and_lists_commands():
    r = run("--help")
    assert r.returncode == 0
    for cmd in ("estimate", "check-endpoint", "guard", "report", "mcp"):
        assert cmd in r.stdout, cmd


def test_each_subcommand_help_exits_zero():
    for cmd in ("estimate", "check-endpoint", "guard", "report", "mcp"):
        assert run(cmd, "--help").returncode == 0, cmd


def test_estimate_json_includes_free_alternatives():
    r = run("estimate", "--input-tokens", "1000000",
            "--output-tokens", "1000000", "--json")
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    by_model = {row["model"]: row for row in data["estimates"]}
    # 1M in + 1M out at $3/$15 per 1M = $18 exactly.
    assert by_model["claude-sonnet-4-5"]["cost_usd"] == 18.0
    free = [row for row in data["estimates"] if row["free"]]
    assert free and all(row["cost_usd"] == 0 for row in free)
    assert data["estimates"][0]["cost_usd"] == 0  # cheapest first


def test_token_estimator_is_sane():
    assert lbg.estimate_tokens("") == 0
    assert 5 <= lbg.estimate_tokens("hello world, this is a test") <= 15
    assert lbg.estimate_tokens("你好世界这是一个测试") >= 8  # CJK ~1 tok/char


def test_guard_records_then_fails_closed_over_cap():
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "spend.db")
        ok = run("guard", "--db", db, "--cap", "1.00",
                 "--model", "gpt-4o-mini", "--input-tokens", "100000",
                 "--output-tokens", "100000", "--json")
        assert ok.returncode == 0, ok.stderr
        assert json.loads(ok.stdout)["recorded"] is True

        over = run("guard", "--db", db, "--cap", "1.00",
                   "--cost", "5.00", "--json")
        assert over.returncode != 0, "over-cap spend must exit non-zero"
        assert json.loads(over.stdout)["allowed"] is False

        # The blocked $5 must NOT be in the ledger.
        rep = run("report", "--db", db, "--format", "json")
        assert rep.returncode == 0
        data = json.loads(rep.stdout)
        assert data["calls"] == 1 and data["total_usd"] < 1.00

        md = run("report", "--db", db, "--format", "markdown")
        assert md.returncode == 0 and "By model" in md.stdout

        check = run("guard", "--db", db, "--cap", "1.00",
                    "--cost", "5.00", "--check-only")
        assert check.returncode != 0


def test_guard_without_cap_refuses():
    with tempfile.TemporaryDirectory() as tmp:
        r = run("guard", "--db", str(Path(tmp) / "s.db"), "--cost", "0.01")
        assert r.returncode != 0


class _Stub(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "stub-model-1"},
                                    {"id": "stub-model-2"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_check_endpoint_against_local_stub():
    server = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = "http://127.0.0.1:%d/v1" % server.server_address[1]
        r = run("check-endpoint", url, "--json")
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["ok"] is True and data["status"] == 200
        assert data["latency_ms"] is not None
        assert "stub-model-1" in data["models"]
    finally:
        server.shutdown()


def test_check_endpoint_unreachable_fails():
    r = run("check-endpoint", "http://127.0.0.1:1/v1",
            "--timeout", "2", "--json")
    assert r.returncode != 0
    assert json.loads(r.stdout)["ok"] is False


def test_mcp_protocol():
    with tempfile.TemporaryDirectory() as tmp:
        db = str(Path(tmp) / "mcp.db")
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "estimate_cost",
                        "arguments": {"input_tokens": 1000,
                                      "output_tokens": 1000,
                                      "models": ["sonnet"]}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "record_usage",
                        "arguments": {"model": "gpt-4o-mini",
                                      "cost_usd": 0.50, "cap_usd": 1.00,
                                      "db_path": db}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
             "params": {"name": "record_usage",
                        "arguments": {"model": "gpt-4o-mini",
                                      "cost_usd": 5.00, "cap_usd": 1.00,
                                      "db_path": db}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
             "params": {"name": "budget_status",
                        "arguments": {"cap_usd": 1.00, "db_path": db}}},
        ]
        r = subprocess.run(
            CLI + ["mcp"],
            input="\n".join(json.dumps(q) for q in requests) + "\n",
            capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        replies = {json.loads(line)["id"]: json.loads(line)
                   for line in r.stdout.strip().splitlines()}
        assert replies[1]["result"]["serverInfo"]["name"] == "llm-budget-guard"
        tools = [t["name"] for t in replies[2]["result"]["tools"]]
        assert tools == ["estimate_cost", "check_endpoint",
                         "record_usage", "budget_status"]
        est = replies[3]["result"]["structuredContent"]
        assert est["estimates"][0]["model"] == "claude-sonnet-4-5"
        assert replies[4]["result"]["isError"] is False
        assert replies[5]["result"]["isError"] is True  # fail-closed over cap
        status = replies[6]["result"]["structuredContent"]
        assert status["spent_today_usd"] == 0.50
        assert status["remaining_usd"] == 0.50


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print("PASS", name)
    print("smoke ok (%d tests)" % len(tests))
