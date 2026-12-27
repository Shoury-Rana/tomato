# Tomato Live — AI Support Subsystem

Covers [apps/support/views.py](../apps/support/views.py), [apps/support/llm.py](../apps/support/llm.py), [apps/support/tools.py](../apps/support/tools.py), and [apps/support/serializers.py](../apps/support/serializers.py).

---

## 1. Purpose and Supported Use Cases

`POST /api/support/ask` answers customer and ops questions such as *"Where is my order?"* and *"Why is it late?"* using **real order state from PostgreSQL and Redis** via tool calls. It also returns a deterministic, structured `delay_reason` classification for operations.

Authorization strictly limits access to the **owning `CUSTOMER`** of the referenced order or an **`ADMIN`** (`403 FORBIDDEN` otherwise).

---

## 2. Read-Only Tools (`apps/support/tools.py`)

Every tool receives the already-authorized `Order` instance from the backend (the LLM never passes arbitrary `order_id`s or accesses other customers' orders):

| Tool Name | Data Source | Returned Data |
| :--- | :--- | :--- |
| `get_order_status` | PostgreSQL `Order` | `order_id`, `status`, `payment_status`, `total`, `assigned_rider_id`, all lifecycle timestamps |
| `get_order_timeline` | PostgreSQL `OrderEvent` | Chronological list of `{from_status, to_status, actor_role, timestamp, metadata}` |
| `get_rider_eta` | Redis `rider:hb:<id>` + `compute_order_eta` | `rider_online`, `rider_location`, `eta` |
| `classify_delay_reason` | PostgreSQL `Order`/`DispatchOffer` + Redis + ETA | `{reason_code, severity, explanation}` |

---

## 3. Deterministic Delay Classification (`classify_delay_reason`)

Evaluates real timestamps, offer history, rider heartbeat, and remaining distance to return one of **11 reason codes**:

| Reason Code | Severity | Trigger Condition |
| :--- | :--- | :--- |
| `CANCELLED` | `info` | `status == CANCELLED` |
| `DELIVERED` | `info` | `status == DELIVERED` |
| `PAYMENT_PENDING` | `info` / `warning` (`>5m`) | `status == PLACED` and `payment_status != SUCCEEDED` |
| `RESTAURANT_PREP_DELAY` | `high` | `status == ACCEPTED` and elapsed since accepted/created `> avg_prep_minutes + 5` |
| `OFFER_TIMEOUT_REASSIGN` | `high` | `status == READY`, unassigned, and `DispatchOffer(status=EXPIRED)` count `> 0` |
| `WAITING_FOR_RIDER_ACCEPTANCE` | `medium` | `status == READY`, unassigned, unexpired `PENDING` offer exists |
| `WAITING_FOR_RIDER` | `high` | `status == READY`, unassigned, no pending or expired offers |
| `RIDER_PICKUP_DELAY` | `medium` | `status == READY`, assigned, ready for `> 10m` |
| `RIDER_OFFLINE` | `high` | `status == PICKED_UP` and Redis heartbeat missing (`>60s` silent) |
| `LONG_ROUTE` | `medium` | `status == PICKED_UP` and remaining `eta.distance_km > 5.0` |
| `ON_TIME` | `info` | Default for in-progress orders within normal thresholds |

---

## 4. Provider-Agnostic LLM Tool-Calling Workflow (`apps/support/llm.py`)

Configuration uses standard OpenAI-compatible Chat Completions over `httpx` (no vendor SDK):

- `LLM_BASE_URL` (default: `https://api.groq.com/openai/v1/chat/completions`)
- `LLM_API_KEY` (empty by default; when unset, fallback runs directly)
- `LLM_MODEL` (default: `openai/gpt-oss-20b`)
- `LLM_TIMEOUT_SECONDS` (default: `15`)

Execution loop in `answer_support_question(order, question)`:
1. Pre-fetches real `status_data` and `delay_data` from Postgres/Redis (always returned directly in the response JSON regardless of LLM behavior).
2. If `LLM_API_KEY` is blank, skips HTTP and returns `_deterministic_answer(...)` with `mode="deterministic_fallback"`.
3. Otherwise sends `SYSTEM_PROMPT` + `Order ID: <id>\nQuestion: <question>` + `TOOL_DEFINITIONS` with `temperature=0.0`:
   - **Turn 1 (`turn == 0`):** `tool_choice="required"` — forces the LLM to invoke at least one real tool.
   - **Turns 2–3 (`turn < 3`):** `tool_choice="auto"`.
4. For each requested tool call, executes `execute_tool(fn_name, order)`, appends `{tool, result}` to `tool_audit`, and sends the JSON tool result back as a `role: "tool"` message.
5. Once the model replies with non-empty text (and `tool_audit` is non-empty), returns `mode="llm_tool_calling"`.
6. On any exception, timeout, empty text, or missing tool call, logs a warning and falls back to `_deterministic_answer(...)` (`mode="deterministic_fallback"`).

---

## 5. How Hallucinated Order Data Is Prevented

1. **Forced tool execution:** `tool_choice="required"` on turn 1 prevents answering directly from memory/prompt.
2. **Authoritative top-level fields:** Response `status` and `delay_reason` come straight from PostgreSQL/Redis, never parsed out of LLM text.
3. **Scoped tool inputs:** Tools take the authorized `Order` object server-side, eliminating cross-order leakage or prompt-injected IDs.
4. **Zero temperature & explicit system prompt:** `temperature=0.0` and strict instructions never to invent statuses, ETAs, or locations.
5. **Audit trail:** Every response includes `tool_calls` showing the exact facts retrieved.

---

## 6. Verification Status & Limitations

- **Verified locally:** Deterministic fallback, `403` ownership check, all 11 delay classification branches, mocked 2-turn `httpx` tool-calling (confirming `tool_choice="required"`), and API-failure fallback ([tests_audit.py](../apps/dispatch/tests_audit.py)).
- **Verified live:** Confirmed live on the current Azure VM deployment (`https://tomato.shouryrana.com`) via `scripts/test_suite.py`, as well as historically on the retired Render deployment (`mode=llm_tool_calling`, `status=DELIVERED`, `3145ms`).
- **Limitations:** No conversational memory (single-turn Q&A per request). No post-generation regex check asserting the LLM's prose matches `status_data["status"]`. Live LLM tool-calling can fail/timeout if Groq rate limits are hit (handled gracefully by deterministic fallback).