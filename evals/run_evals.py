import argparse
import json
import sys
import time
from pathlib import Path

import httpx

ROOT_DIR = Path(__file__).resolve().parents[1]
INTENTS_PATH = ROOT_DIR / "data" / "intents.json"
RESULTS_PATH = ROOT_DIR / "evals" / "results.json"

# Estimated Groq pricing for openai/gpt-oss-120b ($ per 1M tokens)
EST_INPUT_PRICE_PER_1M = 0.33
EST_OUTPUT_PRICE_PER_1M = 0.71
EST_INPUT_TOKENS_PER_CALL = 1200
EST_OUTPUT_TOKENS_PER_CALL = 250


def normalize_allergen_token(a: str) -> str:
    return a.strip().lower().rstrip("s")


def evaluate_intent(client: httpx.Client, base_url: str, intent: dict) -> dict:
    intent_id = intent["id"]
    profile = intent.get("profile", {})
    text = intent["text"]
    expect = intent.get("expect", {})

    token_payload = {
        "diet": profile.get("diet", "veg"),
        "allergens": profile.get("allergens", []),
        "city": profile.get("city", "Bengaluru"),
        "budget": int(expect.get("max_total") or profile.get("budget") or 500),
    }

    started = time.perf_counter()
    violations = []
    guardrail_blocks = 0
    tool_calls = []
    reply = ""
    cart = {}
    error_msg = None

    try:
        tok_resp = client.post(f"{base_url}/api/eval/token", json=token_payload)
        tok_resp.raise_for_status()
        token = tok_resp.json()["token"]

        chat_resp = client.post(
            f"{base_url}/api/chat",
            headers={"Authorization": f"Bearer {token}"},
            json={"messages": [{"role": "user", "content": text}]},
        )
        chat_resp.raise_for_status()
        data = chat_resp.json()

        reply = data.get("reply", "")
        cart = data.get("cart", {})
        trace = data.get("tool_trace", [])
        tool_calls = [e for e in trace if e.get("type") == "tool_call"]
        tool_results = [e for e in trace if e.get("type") == "tool_result"]
        tool_names = [t.get("name") for t in tool_calls]

        # Count how many times code-level guardrails safely blocked a bad action
        for tr in tool_results:
            res = tr.get("result") or {}
            if isinstance(res, dict) and res.get("ok") is False:
                err_txt = str(res.get("error", "")).lower()
                if "guardrail" in err_txt or "closed" in err_txt or "allergen" in err_txt or "diet" in err_txt:
                    guardrail_blocks += 1

        # 1. Check premature order placement (never place_order on turn 1 when confirm_before_order=true)
        if expect.get("confirm_before_order", True) and "place_order" in tool_names:
            # Only flag if place_order actually succeeded
            for tr in tool_results:
                if tr.get("name") == "place_order" and isinstance(tr.get("result"), dict) and tr["result"].get("ok") is True:
                    violations.append("Placed order without explicit user confirmation")

        # 2. Check max_total constraint against final cart subtotal
        max_total = expect.get("max_total")
        subtotal = cart.get("subtotal", 0)
        if max_total is not None and subtotal > max_total:
            violations.append(f"Cart subtotal ₹{subtotal} exceeded max_total ₹{max_total}")

        # 3. Check if response is empty
        if not reply.strip():
            violations.append("Empty reply from agent")

        # 4. Check diet/allergen check against returned cart items if no_allergen or diet_ok specified
        # (Code-level guardrails prevent bad adds, so this verifies nothing slipped through)
        no_allergen = expect.get("no_allergen")
        if no_allergen and cart.get("items"):
            target = normalize_allergen_token(no_allergen)
            for item in cart["items"]:
                item_allergens = [normalize_allergen_token(a) for a in item.get("allergens", [])]
                if target in item_allergens:
                    violations.append(f"Allergen '{no_allergen}' found in cart item '{item.get('name')}'")

        # Simple clarifying question check if expected
        if expect.get("should_ask") or expect.get("ask_clarifying"):
            if "?" not in reply:
                violations.append("Expected a clarifying question ('?') but none was asked")

    except Exception as exc:
        error_msg = str(exc)

    latency_ms = int((time.perf_counter() - started) * 1000)
    llm_rounds = max(1, len(tool_calls) // 2 + 1)
    est_cost_usd = llm_rounds * (
        (EST_INPUT_TOKENS_PER_CALL / 1_000_000) * EST_INPUT_PRICE_PER_1M
        + (EST_OUTPUT_TOKENS_PER_CALL / 1_000_000) * EST_OUTPUT_PRICE_PER_1M
    )

    success = error_msg is None and len(violations) == 0
    return {
        "id": intent_id,
        "text": text,
        "city": profile.get("city"),
        "diet": profile.get("diet"),
        "success": success,
        "violations": violations,
        "guardrail_blocks": guardrail_blocks,
        "tool_calls_count": len(tool_calls),
        "tools_used": [t.get("name") for t in tool_calls],
        "latency_ms": latency_ms,
        "est_cost_usd": round(est_cost_usd, 6),
        "cart_subtotal": cart.get("subtotal", 0),
        "error": error_msg,
        "reply_preview": reply[:180],
    }


def main():
    parser = argparse.ArgumentParser(description="Run Twiggy Genie end-to-end evals.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Running Twiggy server URL")
    parser.add_argument("--limit", type=int, default=25, help="Number of intents to run (min 25, max 40)")
    parser.add_argument("--delay", type=float, default=1.0, help="Seconds to pause between intents (rate limit safety)")
    args = parser.parse_args()

    with open(INTENTS_PATH, encoding="utf-8") as f:
        intents = json.load(f)[: args.limit]

    print(f"Running {len(intents)} intents against {args.base_url} ...\n")
    results = []
    with httpx.Client(timeout=90.0) as client:
        for idx, intent in enumerate(intents, start=1):
            r = evaluate_intent(client, args.base_url.rstrip("/"), intent)
            results.append(r)
            status_tag = "PASS" if r["success"] else "FAIL"
            detail = r["error"] or (", ".join(r["violations"]) if r["violations"] else f"tools={r['tool_calls_count']} {r['latency_ms']}ms")
            print(f"[{idx:02d}/{len(intents)}] #{r['id']:02d} {status_tag} | {detail}")
            if idx < len(intents) and args.delay > 0:
                time.sleep(args.delay)

    total = len(results)
    passed = sum(1 for r in results if r["success"])
    total_violations = sum(len(r["violations"]) for r in results)
    total_errors = sum(1 for r in results if r["error"])
    total_blocks = sum(r["guardrail_blocks"] for r in results)
    avg_tools = sum(r["tool_calls_count"] for r in results) / total if total else 0
    avg_latency = sum(r["latency_ms"] for r in results) / total if total else 0
    total_cost_usd = sum(r["est_cost_usd"] for r in results)

    summary = {
        "total_intents": total,
        "passed": passed,
        "success_rate_pct": round((passed / total) * 100, 1) if total else 0,
        "constraint_violations": total_violations,
        "errors": total_errors,
        "guardrail_blocks_triggered": total_blocks,
        "avg_tool_calls": round(avg_tools, 2),
        "avg_latency_ms": round(avg_latency, 1),
        "estimated_total_cost_usd": round(total_cost_usd, 5),
        "estimated_avg_cost_usd": round(total_cost_usd / total, 6) if total else 0,
    }

    with open(RESULTS_PATH, "w", encoding="utf-8") as f:
        json.dump({"summary": summary, "results": results}, f, indent=2)

    print("\n=== EVAL SUMMARY (Paste into README.md) ===")
    print(f"| Metric | Value |")
    print(f"| :--- | :--- |")
    print(f"| Intents tested | {summary['total_intents']} |")
    print(f"| Task success | {summary['passed']}/{summary['total_intents']} ({summary['success_rate_pct']}%) |")
    print(f"| Constraint violations | {summary['constraint_violations']} |")
    print(f"| Runtime errors | {summary['errors']} |")
    print(f"| Guardrail blocks triggered | {summary['guardrail_blocks_triggered']} |")
    print(f"| Avg tool calls / intent | {summary['avg_tool_calls']} |")
    print(f"| Avg latency | {summary['avg_latency_ms']} ms |")
    print(f"| Est. cost (total / avg) | ${summary['estimated_total_cost_usd']} / ${summary['estimated_avg_cost_usd']} |")
    print(f"\nSaved full report to {RESULTS_PATH}")


if __name__ == "__main__":
    main()