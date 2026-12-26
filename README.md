# Twiggy Genie — AI Food Ordering over MCP

Twiggy Genie is a full-stack food-ordering platform with a **FastAPI Commerce API**, an authenticated **remote MCP server (Streamable HTTP)** at `/mcp`, and **Genie**, a streaming AI web agent that uses the exact same MCP tools.

## Features Status

| ID | Requirement | Status |
| :--- | :--- | :--- |
| M1 | Auth (signup/login) & profile (city, address, diet, allergens, budget) | Done |
| M2 | Commerce API (search, ETA = prep + distance, menus, carts, order lifecycle simulator, closed-restaurant blocking) | Done |
| M3 | Remote MCP server at `/mcp` (Streamable HTTP, per-user Bearer auth, 8 typed tools, confirmation ticket flow) | Done |
| M4 | Genie agent (multi-turn edits, clarifying questions, preview + explicit "yes" confirmation) | Done |
| M5 | Hard guardrails in code (diet, allergen w/ singular/plural normalization, closed restaurant, >₹2,000 re-confirmation, prompt-injection sanitization) | Done |
| M6 | Reproducible eval script (`evals/run_evals.py`) | Done |
| G1 | Streaming SSE replies with visible MCP tool-call trace | Done |
| G3 | Live order status tracking inside the web UI | Done |

## MCP Endpoint & Tools

* **Endpoint:** `POST /mcp` (Streamable HTTP, `Authorization: Bearer <token>`)
* **Tools:** `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`

## Getting a Test Token (Automated Eval Contract)

Create a fresh isolated user with any profile and receive a Bearer token usable on both the REST API and `/mcp`:

```bash
curl -X POST https://YOUR-LIVE-URL/api/eval/token \
  -H "Content-Type: application/json" \
  -d '{"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}'