# Phase 1 — audit, 19 October 2026

The selected workspace, `D:\RST_application`, was empty. No repository history,
AGENTS.md, source, deployment configuration, approved OCR model, device inventory,
wiring diagram or manuals were supplied in this workspace. The attached master
prompt is the requirements baseline, not a hardware protocol specification.

Confirmed from the request: target Ubuntu ArcStation, UC30-21416B, IME12-08NPSZC0S,
an unspecified IO Master, GPS and capture-only OCR. Actual device presence and
electrical interfaces have NOT been verified. No hardware IO is attempted.

Local environment: Windows, Python 3.11.9, Node 24.12.0, Docker client 29.5.3.
Docker's Linux engine pipe is missing even outside the sandbox. PostgreSQL
integration and Ubuntu/container startup cannot currently be exercised.
Python 3.11.9 is selected for the initial test environment; CPU-only operation.
Linux images, architecture, NVIDIA drivers/CUDA and device access remain unvalidated.

Follow-up: starting Docker Desktop produced an inference-manager socket/path error
reported by the user. No reset or Docker data removal was performed. Development
therefore proceeds with the explicitly labeled SQLite-backed local simulator.

Other documents were noticed at the drive root, including a Hyster blueprint,
an LSS manual and a docking protocol PDF. Their relationship to this project is
unconfirmed; they are not treated as approved specifications or copied into it.

## Required commissioning information

| Area | Required evidence |
| --- | --- |
| IO Master | Manufacturer/model, firmware, manual, transport, register/process-data map |
| SICK sensors | Wiring, input types, scaling/units, IO mapping, fault meanings |
| GPS | Device model, transport, protocol/sample messages, time semantics |
| Camera | Model, capture transport, authentication, trigger/exposure capabilities |
| OCR | Approved weights/runtime, sample captures, accuracy/latency acceptance criteria |
| Operations | Verified spreader/lift signals, pick/drop evidence and timing rules |
| Remote sync | Endpoint, authentication, idempotency and image-acknowledgement contract |
| ArcStation | Ubuntu release, CPU/RAM/disk/GPU, power-loss protection, networking |
| Security | VPN/TLS/identity provider, role policy, certificate and secret provisioning |

No MQTT or Redis is introduced. A PostgreSQL transactional outbox is the planned
delivery mechanism. Hardware adapters and state transitions must remain disabled
until their evidence and simulation acceptance tests exist.
