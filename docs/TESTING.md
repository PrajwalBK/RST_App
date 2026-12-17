# Verification and outstanding fault matrix

Run `python -m pytest backend/tests -q` using the project virtual environment.
Run `npm run build` and `npm run test:e2e` inside frontend with the local API running.
Browser tests use Edge; adjust Playwright channel for another installed browser.

Latest local verification: **26 backend tests passed**; Angular production build
passed. The browser suite exercises two end-to-end workflows. A Starlette warning
about future TestClient HTTP transport migration remains; it is not a test failure.
Dependency trees are consistent. Latest npm and Python audit reports contain no
known advisories. `npm-audit-initial.json` records the superseded pre-patch findings.

| Required scenario | Current coverage |
| --- | --- |
| Service startup | API lifespan, simulator loops and live browser workflow |
| Sensor disconnect/reconnect | Browser pause, stale status, reconnect; stale-evidence unit test |
| GPS stops/resumes | Simulator control; ordered/stale last-known position unit test |
| OCR success/failure | Worker + image persistence + browser tests |
| Unresponsive worker | Real spawned process blocks; deadline terminates and recovers |
| Worker process crash | Real spawned process exits; circuit/backoff/recovery tested |
| Database restart | Unavailable dependency/liveness tested; real PostgreSQL restart outstanding |
| Internet/remote API unavailable | Mock connection failure/503, persisted retry then recovery |
| Backlog synchronizes | Exact ack and retry-state tests |
| Duplicate messages/operations | Duplicate/conflicting event tests; repeated state evaluation |
| Restart during operation | Checkpoint recovery requires review |
| ArcStation reboot with pending data | Lease/capture recovery code; actual reboot outstanding |
| Image upload fails/retries | Bad checksum prevents event POST; correct retry acknowledges both |
| Low disk | Readiness alarm; capture rejection path |
| Corrupt messages | Schema, coordinates, UUID and timestamp validation |
| Stale evidence cannot pick/drop | State-engine unit test |
| Unauthorized admin actions | Reader denied; admin audit and rate limit tests |
| Fault isolation | OCR process boundary; separate loops; full service-container fault drill outstanding |
| Repeated failures | Circuit-breaker test and bounded backoff |
| Backup/restore corruption | Local snapshot/restore and checksum failure tests |

PostgreSQL, actual device, Linux container, GPU and UPS tests are not claimed as
passed. SQLite and HTTP mocks do not validate real network or database concurrency.
Security audit reports are in `python-audit.json` and `npm-audit.json`; clean audits
describe the queried advisory databases at run time, not a guarantee of security.
