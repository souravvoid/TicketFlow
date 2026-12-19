# Security policy

TicketFlow is a local-testing MVP, not a production service. It has no
authentication, no authorization beyond a client-supplied header, no CORS
policy and no rate limiting. Do not expose it to untrusted networks.

## Reporting a vulnerability

Open an issue in this repository with:

- affected file and function,
- steps to reproduce,
- observed versus expected behaviour,
- impact limited to this MVP's scope.

Do not include real credentials or personal data in a report. If the repository
owner has published a private contact channel, prefer it for sensitive findings.

## Supported versions

Only the current `main` branch is considered. There are no released versions.

## Scope notes

The following are known and accepted for this MVP, not vulnerabilities to be
reported as new findings:

- `X-User-Id` is trusted as identity.
- `payment_scenario` is a client-controlled test switch.
- The webhook secret default is a development placeholder.
- Redis and PostgreSQL are exposed on host ports in the local compose file.

See `docs/security.md` for the technical assessment and gaps.
