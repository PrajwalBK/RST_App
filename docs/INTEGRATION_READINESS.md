# RST integration and offline acceptance

The application can exercise a complete simulated approach → pickup → travel → drop
cycle without cameras, SICK hardware or GNSS. It also includes real network readers
for the ordered UC30-21416B via SIG200 and the existing RTK rover service. Physical
commissioning is still required; offline tests cannot establish wiring, camera
visibility, load thresholds, timing under real boom movement or RTK accuracy.

## Run the hardware-free demonstration

From the project root on Windows:

```powershell
.\.venv\Scripts\python.exe scripts/offline_acceptance.py
```

On Ubuntu with the project's dependencies installed:

```bash
.venv/bin/python scripts/offline_acceptance.py
```

The demonstration creates a new isolated directory under `data/offline-tests/`.
It never reads live sensor endpoints, changes the main database or sends cloud data.
Expect one completed operation and ten visibly simulated PNGs: six approach frames
(two cameras at three distances), two pickup-side frames and two drop-side frames.
The picked number remains associated through drop. `report.json` records the outcome.

Run automated tests with `python -m pytest backend/tests -q`. These include mocked
SIG200 REST replies and RTK rover responses; network mocks are not hardware tests.

## Implemented acquisition and operation logic

* **SIG200:** read-only POST `/iolink/sickv1/readPort`, with zero-based port numbering
  internally. Checks gateway status, `isValid`, four-byte layout, signed process
  value and expected scale byte. The raw-value-to-mm factor must be configured and
  checked against known distances. Out-of-range readings and communication errors
  produce explicit invalid observations, never simulated replacements.
* **RTK:** GET `/api/v1/position` from the existing `D:\RTK_base` rover service.
  Requires serial connection, NTRIP connection, RTK fixed, fresh position timestamp,
  correction age up to five seconds and configured horizontal accuracy for a valid
  precision fix. The rover timestamp is its receive time, not GNSS solution time.
  Disconnection yields no coordinates rather than a fictitious position at 0,0.
* **Approach:** a valid reading at or above 1800 mm arms capture. Downward crossings
  of 1500/1100/700 mm request top-camera pairs, once per threshold per approach.
  A skipped window cannot create a late approach capture. Failed/stale readings
  disarm capture; previously saved evidence can attach to a pick within 45 seconds.
  An abandoned approach re-arms only after moving clear. Thresholds are provisional.
* **Capture:** RTSP jobs from different cameras run concurrently, up to four; jobs on
  the same camera stay ordered. Automated jobs older than three seconds fail rather
  than capturing a different scene. This is a request deadline, not a guarantee that
  RTSP connection latency is below three seconds. Camera exposure/stream latency must
  be measured. There is not yet a continuously decoded pre-trigger video buffer.
* **Pick/drop:** independent lock-plus-load evidence, debounce, durable operation ID,
  stale-data fault handling and restart reconciliation. UC30 distance alone is never
  treated as proof of pickup or release. Physical mode can read explicitly mapped
  SIG200 Logic Editor outputs via `/api/crown/ac/GetRestDataOut`: `locked` (0/1),
  `load_kg`, and `valid` (1 only while both source signals are valid). No output or
  sensor parameter is written. A real source for load and confirmed lock must exist;
  the gateway cannot generate these measurements from distance alone. If your machine
  supplies different evidence, that rule/adapter must be implemented before enabling.
* **Identity:** associate approach tasks at pickup, capture side views at pick/drop,
  preserve picked number, and flag conflicting recognized numbers for review. Drop
  OCR does not replace or invent the picked identity. Missing pick OCR remains unresolved.
  No flat-rack/ODC classifier or tier estimator is claimed by this change.

## Real OCR handoff

Real camera tasks remain `WAITING_FOR_OCR` under
`data/ocr_images/snapshots/pending/<task-id>/` until the selected OCR engine supplies
a result. The engine/model itself is not installed or chosen here. An authenticated
integration can submit with the existing admin token:

```text
POST /api/captures/<task-id>/result
Authorization: Bearer <admin token>
Content-Type: application/json

{"checksum":"<original PNG SHA-256>","container_number":"CSQU3054383","confidence":0.98}
```

The checksum must match the saved image; confidence must be finite and in [0,1].
Valid ISO 6346 numbers with confidence >=0.90 are recognized, otherwise review is
required. An unreadable result uses `container_number: null`. Both completed cases
retain originals under `processed/<task-id>/` and persist the OCR event/outbox.
Camera failures remain pending/failed and are not passed off as OCR results.
Standalone `camera_test.py` tasks are filesystem-only; this API handles database jobs.
Use one API service process; camera concurrency is internal, not multiple API workers.

## When hardware arrives

1. Install/verify FFmpeg on the capture host; transfer this updated checkout to Jetson.
2. Set camera RTSP URLs, SIG200 IP/credentials, and the actual UC30 port in the private
   environment file. Configure its IO-Link port and correct UC30 IODD in SIG200.
3. Verify raw process data and scaling at known measured distances. Supply
   `RST_UC30_SCALE_MM` and `RST_UC30_EXPECTED_SCALE_BYTE`; no guessed scaling is used.
4. Run the existing RTK rover separately and point `RST_RTK_ENDPOINT` at it. Under
   Docker, loopback refers to the container, so use a reachable rover address.
5. Commission the confirmed-lock/load inputs, Logic Editor validity output and load
   thresholds. Enable automatic capture only after these are mapped. Manual camera
   captures and UC30/RTK monitoring can be commissioned separately.
6. Connect the selected OCR engine to the result API. Azure RST publishing still needs
   the team's actual API contract; the generic outbox is not that integration.
7. Run migrations (`python -m alembic upgrade head`) then launch the development API
   (`python scripts/dev.py`, which also migrates) and check distance, framing and
   end-to-end timing at actual machine speeds. Do controlled pickup/drop tests.

See `configs/commissioning.env.example`. Existing `.env`/`.env.local` credentials
were not changed by this work. Production/staging gates remain in place.

## Protocol references

* [SIG200 EtherNet/IP operating instructions / REST read methods](https://www.sick.com/media/docs/7/87/887/operating_instructions_sensor_integration_gateway_sig200_ethernet_iptm_r_en_im0090887.pdf)
* [UC30-21416B IO-Link process-data layout (document heading identifies 21416B)](https://www.sick.com/media/docs/7/87/487/additional_information_uc30_21516b_de_en_im0082487.pdf)
* Local rover contract: `D:\RTK_base\backend\ntrip_rover_client.py`, LocalAPI
  `/api/v1/position` and `snapshot()`. No serial access or NTRIP credentials copied.
