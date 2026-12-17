# API and receiver contract

OpenAPI: `/docs` and `/openapi.json`. `/api` requires a bearer token. Loopback health
probes `/health/live` and `/health/ready` are unauthenticated. Reader/admin tokens
provide two roles; organization identity/SSO remains a commissioning item.

| Endpoint | Purpose / role |
| --- | --- |
| GET /api/status | Readiness, disk, CPU, memory / reader |
| GET /api/dashboard | Latest observations, state, service progress / reader |
| GET /api/events?kind=ocr&search=CSQU&offset=0&limit=12 | Filtered/paginated history / reader |
| GET /api/operations?offset=0&limit=50 | Operation history/evidence / reader |
| GET /api/export | Latest 10,000 event headers as CSV / reader |
| GET /api/captures | Capture job status, attempts, error type / reader |
| GET /api/images/{event_id} | Original authenticated PNG / reader |
| POST /api/captures | `{request_id: UUID, camera_id: string, fail_recognition: bool}` / admin, simulation only |
| POST /api/simulation/{action} | pick, drop, pause-gps, resume-gps, pause-sick, resume-sick / admin |
| POST /api/operations/reconcile | Close ambiguity as CLOSED_UNCONFIRMED / admin |
| WS /api/ws | Send `{token: string}` within 5 seconds; receive snapshots every 2 seconds |

Capture request IDs are idempotent. Reusing an ID with different options conflicts.
Events have UUIDs before recording. Source and receive UTC timestamps are separate.
Future timestamps beyond 30 seconds are rejected. Out-of-order observations remain
in history without replacing a newer last-known value.

## Required remote receiver contract

No central receiver is deployed here. Configure `RST_SYNC_ENDPOINT` (HTTPS only)
and `RST_SYNC_TOKEN` after the receiver implements and tests this contract:

1. PUT `/images/{event_id}` below the configured base endpoint, with raw PNG,
   bearer auth, `Idempotency-Key` and `X-Checksum-SHA256` headers.
2. Receiver verifies bytes and durably stores/reuses the original. Return 2xx JSON
   `{"checksum":"matching SHA256"}`. Same ID/different bytes must conflict.
3. POST `/events` with the event JSON and same idempotency key. Atomically persist
   and deduplicate by event ID. Return 2xx `{"event_id":"original UUID"}` only
   after durable commit; identical retries return the same acknowledgement.
4. Sender marks SYNCED only after image AND event acknowledgements. HTTP 200 alone,
   wrong IDs/checksums, timeouts or partial uploads cannot mark success.

TLS verification is enabled and redirects disabled. Requests time out at 15 seconds.
A 120-second lease recovers interrupted deliveries. Retries retain IDs and resend
the complete image safely (not byte-range resumable). Exponential backoff/jitter
caps at one hour; 20 failed attempts require operator attention. Stale lease holders
cannot complete a newer attempt. Each iteration drains up to 25 events within a
20-second loop budget; the first failed request ends the batch. Throughput tuning
remains a commissioning item. Multiple workers require PostgreSQL.

Event history also accepts timezone-aware `from_time`, `to_time` and a recognition
`status` filter. Operation history accepts `search`, `from_time`, `to_time`, `offset`
and `limit`, and includes delivery counts for associated transition/OCR events.
`GET /api/deliveries/failed` lists attention-required deliveries. Administrators can
retry one with `POST /api/deliveries/{event_id}/retry`; failed capture jobs use
`POST /api/captures/{job_id}/retry`. Both preserve original IDs and audit previous
attempt counts. Active or completed work cannot be reset through these endpoints.
