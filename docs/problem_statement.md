# Tomato Live: Order Dispatch and Live Tracking Backend

## Overview

Tomato does 50,000 orders a day in one city. When food is ready, the nearest free rider must be assigned within seconds. No order may go to two riders, no rider may take more than they can carry, and customers must see the rider move live with an ETA. Build the backend. A frontend is optional; the API is what we test.

---

## Architecture Expected

Order API, an async dispatch worker driven by a queue (never inside the HTTP request), rider location ingestion (pings every 5 seconds), and a realtime gateway (WebSocket or SSE) for tracking. One deployable with clear modules is fine.

---

## Required Contract

### Core Endpoints
* `POST /api/orders` *(with an `Idempotency-Key` header)*
* `POST /api/orders/:id/status`
* `POST /api/riders/:id/location`
* `POST /api/riders/:id/offers/:offerId/accept`
* `GET /api/orders/:id`
* `GET /api/orders/:id/track` *(SSE)* or a WebSocket channel documented in the `README`
* `GET /docs` *(OpenAPI documentation)*

### Automated Test Hooks *(Keep Exact Signatures)*

1. **Seed Actors:** `POST /api/eval/actors` *(enable via an environment flag on deployment)*
   * **Request Body:** `{"riders": n, "restaurants": n, "customers": n, "near": {"lat", "lng"}, "rider_capacity": 2}`
   * **Response Body:** `{"riders": [{"id", "token", "capacity"}], "restaurants": [{"id", "token"}], "customers": [{"id", "token"}]}`

2. **Fetch Rider Offers:** `GET /api/riders/:id/offers`
   * **Response Body:** `{"offers": [{"offer_id", "order_id"}]}`

3. **Payment Webhook:** `POST /api/payments/webhook`
   * **Header:** `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`
   * **Secret:** Set to `whsec_aiopen_r2_test` on your deployment so automated tests can sign events.
   * **Request Body:** `{"id", "type": "payment.succeeded", "data": {"order_id", "amount"}}`

4. **Order Payload:** Order JSON must include `id`, `status`, and `total`.

---

## Core Requirements

### Mandatory
* **M1 — Auth & Roles:** Support `customer`, `restaurant`, `rider`, and `admin` roles (JWT), strict input validation, and one consistent error format.
* **M2 — Order State Machine:** Enforce legal transitions (`PLACED` → `ACCEPTED` → `READY` → `PICKED_UP` → `DELIVERED`, plus cancellation rules) and idempotent order creation.
* **M3 — Rider Locations:** Store high-frequency pings efficiently (Redis GEO, PostGIS, or similar). Mark riders silent for **60 seconds** as offline.
* **M4 — Dispatch:** When an order is `READY`, offer it to the nearest available rider within a radius. Riders have **30 seconds** to accept before it moves to the next rider. Must be concurrency-safe: never two riders for one order, and never exceed a rider's capacity.
* **M5 — Live Tracking:** Customers subscribe to their order and receive rider location, order status, and dynamically updating ETAs in real time.
* **M6 — Payments:** Verify signed webhooks from a mock provider, process them idempotently, and only accept the order after payment succeeds.
* **M7 — AI Support:** `POST /api/support/ask` answers *"where is my order?"* and *"why is it late?"* using real order data via tool calls—never inventing a status. Also classify delay reasons for ops.

### Good to Have
* **G1:** Integration tests for dispatch race conditions.
* **G2:** A simulator script that generates 200 orders and 100 moving riders.

### Bonus
* Batching 2 orders on one route to one rider.
* Surge-aware assignment.
* Rate limiting.

---

## Evaluation Checklist

| Area | What we look for | Points |
| :--- | :--- | ---: |
| API design and auth | Roles, validation, errors, docs | 10 |
| State machine and idempotency | Illegal transitions rejected, no duplicate orders | 15 |
| Location store | Efficient writes, nearest-rider queries, offline detection | 10 |
| Dispatch under concurrency | Our simulator: 100 riders, 300 orders in 2 minutes, zero double assignment | 20 |
| Realtime tracking and ETA | Events arrive, ETA sensible | 15 |
| Payment webhook | Forged and replayed webhooks rejected | 10 |
| AI support | Grounded answers, no invented status | 10 |
| Engineering | Tests, deployment, docs | 10 |
| Bonus | Any bonus feature, working live | +30 |