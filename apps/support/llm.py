"""Provider-agnostic OpenAI-compatible tool-calling support agent (Groq default)."""

import json
import logging

import httpx
from django.conf import settings

from apps.orders.models import Order
from apps.support.tools import (
    TOOL_DEFINITIONS,
    classify_delay_reason,
    execute_tool,
    get_order_status,
    get_rider_eta,
)

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    "You are Tomato Live's order support assistant. "
    "Always call the provided tools to inspect the real order before answering. "
    "NEVER invent, guess, or fabricate an order status, ETA, or rider location. "
    "Quote the exact status returned by the tool, explain any delay concisely using "
    "the delay classification tool output, and keep your reply brief and helpful."
)


def _deterministic_answer(
    order: Order,
    question: str,
    *,
    status_data: dict | None = None,
    delay_data: dict | None = None,
) -> tuple[str, dict, list[dict]]:
    status_data = status_data or get_order_status(order)
    eta_data = get_rider_eta(order)
    delay_data = delay_data or classify_delay_reason(order)

    tool_calls = [
        {"tool": "get_order_status", "result": status_data},
        {"tool": "get_rider_eta", "result": eta_data},
        {"tool": "classify_delay_reason", "result": delay_data},
    ]

    status_str = status_data["status"]
    eta_min = eta_data["eta"]["eta_minutes"]
    if status_str in {"DELIVERED", "CANCELLED"}:
        answer = f"Your order {order.id} is currently {status_str}. {delay_data['explanation']}"
    else:
        rider_note = (
            "A rider is assigned and online."
            if eta_data["rider_online"]
            else (
                "A rider is assigned, though no live ping was received in the last 60s."
                if status_data["assigned_rider_id"]
                else "No rider is assigned yet."
            )
        )
        answer = (
            f"Your order {order.id} is currently {status_str} "
            f"(payment: {status_data['payment_status']}). "
            f"{rider_note} Estimated ETA: ~{eta_min} min. "
            f"{delay_data['explanation']}"
        )
    return answer, delay_data, tool_calls


def answer_support_question(order: Order, question: str) -> dict:
    """Answer a customer/ops question grounded strictly in tool call results."""
    api_key = (settings.LLM_API_KEY or "").strip()
    delay_data = classify_delay_reason(order)
    status_data = get_order_status(order)

    if not api_key:
        answer, delay_data, tool_calls = _deterministic_answer(
            order, question, status_data=status_data, delay_data=delay_data
        )
        return {
            "order_id": str(order.id),
            "status": status_data["status"],
            "answer": answer,
            "delay_reason": delay_data,
            "tool_calls": tool_calls,
            "mode": "deterministic_fallback",
        }

    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Order ID: {order.id}\nQuestion: {question}",
        },
    ]
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    tool_audit: list[dict] = []

    try:
        with httpx.Client(timeout=float(settings.LLM_TIMEOUT_SECONDS)) as client:
            for turn in range(3):
                body = {
                    "model": settings.LLM_MODEL,
                    "messages": messages,
                    "tools": TOOL_DEFINITIONS,
                    # Force at least one real tool call on the first turn
                    "tool_choice": "required" if turn == 0 else "auto",
                    "temperature": 0.0,
                }
                resp = client.post(settings.LLM_BASE_URL, headers=headers, json=body)
                resp.raise_for_status()
                data = resp.json()
                choice = data["choices"][0]["message"]
                requested_tools = choice.get("tool_calls") or []

                if not requested_tools:
                    final_text = (choice.get("content") or "").strip()
                    if not final_text or not tool_audit:
                        break
                    return {
                        "order_id": str(order.id),
                        "status": status_data["status"],
                        "answer": final_text,
                        "delay_reason": delay_data,
                        "tool_calls": tool_audit,
                        "mode": "llm_tool_calling",
                    }

                messages.append(choice)
                for tc in requested_tools:
                    fn_name = tc["function"]["name"]
                    result = execute_tool(fn_name, order)
                    tool_audit.append({"tool": fn_name, "result": result})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": json.dumps(result, default=str),
                        }
                    )
    except Exception as exc:
        logger.warning("LLM support call failed, using deterministic fallback: %s", exc)

    answer, delay_data, tool_calls = _deterministic_answer(
        order, question, status_data=status_data, delay_data=delay_data
    )
    return {
        "order_id": str(order.id),
        "status": status_data["status"],
        "answer": answer,
        "delay_reason": delay_data,
        "tool_calls": tool_calls,
        "mode": "deterministic_fallback",
    }