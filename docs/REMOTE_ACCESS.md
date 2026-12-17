# Remote maintenance

Use the organization's approved VPN and an administrator-managed TLS reverse proxy.
Neither is installed here because no VPN provider, certificate, domain or identity
policy was supplied. The API/Angular app stays bound to host loopback. Never publish
PostgreSQL, Docker socket, an MQTT broker or the raw admin API to the public internet.

Restrict SSH to approved administrators via keys and VPN firewall rules. For a
temporary maintenance session, a VPN/SSH tunnel can forward local port 8000 to
`127.0.0.1:8000` on the edge host. Use separate reader/admin tokens from protected
configuration. Rotate them after staff changes; restarting the API applies changes.
Production should replace shared role tokens with organization user identity and
per-user audit attribution. The current audit actor is the administrator role.

Remote tasks: inspect dashboards/logs, verify health, collect redacted diagnostics,
transfer verified encrypted backups, deploy reviewed versioned code/configuration,
and restart the affected service after diagnosis. Audit operating-system maintenance
through the organization's SSH/session-management system.

Physical tasks: wiring checks, sensor alignment, electrical diagnosis, camera
position/exposure calibration, safety validation, storage replacement and recovery
when VPN/host access is unavailable. No remote machine actuation is provided.

Internet loss does not stop local acquisition/persistence. Remote-delivery failure
is distinct from GPS/sensor connectivity. Pending delivery resumes when the receiver
returns. Do not make whole-stack restarts the response to a network outage.
