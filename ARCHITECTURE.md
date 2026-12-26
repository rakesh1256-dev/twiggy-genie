# Architecture — Twiggy Genie

## System Overview

```mermaid
flowchart LR
  User["User (Web Browser)"] --> UI["Genie Web UI (frontend/index.html)"]
  Ext["External MCP Client (Claude / Cursor / Inspector)"] -->|"Bearer Token"| MCP["Remote MCP Server (/mcp)"]
  UI -->|"REST + SSE (/api/*)"| API["FastAPI Commerce API (main.py)"]
  API --> Agent["Genie Agent (agent.py + Groq LLM)"]
  Agent -->|"JSON-RPC tools/call + Bearer"| MCP
  MCP --> Svc["Shared Guardrails & Services (services.py)"]
  API --> Svc
  Svc --> DB["SQLAlchemy DB (SQLite / Postgres)"]