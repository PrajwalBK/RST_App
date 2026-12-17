# Architecture

```mermaid
flowchart LR
  Sensors[UC30 / IME12 / scenario signals] --> Typed[Typed UTC observations]
  GPS[GPS simulator] --> Typed
  Typed --> Tx[Atomic event + outbox + latest projection]
  Tx --> DB[(PostgreSQL deployment / SQLite development)]
  DB --> State[Debounced state engine]
  State --> Ops[Operation + transition transaction]
  Ops --> DB
  UI[Angular / FastAPI] --> Jobs[Durable capture jobs]
  Jobs --> Worker[Spawn process deadline / circuit breaker]
  Worker --> PNG[Original PNG + SHA256]
  Worker --> OCR[Independent inference interface]
  OCR --> Tx
  DB --> Sync[Leased retry worker]
  PNG --> Sync
  Sync --> Remote[HTTPS receiver contract]
  DB --> UI
```

Independent simulator loops run in one API process. Potentially hanging capture
and inference calls use spawned processes; timeout terminates/reaps only that
child, with bounded backoff and a circuit breaker. No thread termination or Docker
socket access occurs. Failures do not cancel unrelated loops. Database/HTTP calls
have deadlines; a progress monitor marks stalled iterations. Real vendor adapters
must implement confirmed transport/reconnect behavior within this process boundary.
This is not yet a fully isolated multi-container hardware deployment.

Alembic revisions 0001–0004 create events, outbox, operations, machine checkpoint,
capture jobs and durable latest observations. Event/outbox/projection commit together.
Only newer source timestamps advance current values. Operations and their transition
events commit together. Conflicting duplicate UUIDs are rejected.

Capture jobs persist before acknowledgement. PNG writes use temporary files,
fsync, atomic rename and Linux directory fsync. Stable request IDs reuse originals
after interruption. Result/job completion commit together. Failed recognition keeps
the image and emits REVIEW_REQUIRED. Repeated process exceptions retain jobs/images.
No retention cleanup deletes pending data.

`sim-lock` and `sim-load` are synthetic test signals, NOT actual SICK/PLC mappings.
Pick requires true lock and load above a configurable threshold. Drop requires
false lock and load below a separate threshold. Both must be fresh and stable
throughout debounce. Missing evidence produces SENSOR_FAULT; contradictory evidence
requires review. OCR/GPS alone cannot generate operations. Unsupported candidate
states such as ALIGNMENT remain disabled pending verified physical inputs.

Restart during an open operation clears its candidate and requires manual review.
Review never asserts a physical drop. Evidence references durable event IDs;
pick/drop locations carry their own timestamp/freshness. OCR associates with the
operation present when capture was requested.

Security: loopback bind, independent reader/admin credentials, rate limiting and
audited admin actions. Browser tokens stay in memory, headers or first WebSocket
message, never URLs. Production identity, VPN and TLS need organization provisioning.
