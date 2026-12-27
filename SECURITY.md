# Security Policy

Report vulnerabilities in the latest release privately via the [Security tab](https://github.com/gramps-project/gramps-web-api/security).

Include steps to reproduce the problem **against a running instance**, what access the attacker needs, and what they gain. Reports based only on code review or scanner or AI output may be closed without a detailed reply.

## Hardening is not a vulnerability

**If you can't demonstrate an attack, it is hardening. Do not report it as a vulnerability.** The same goes for problems that require prior access to the server, its logs, or a user's mailbox or device. Open a regular issue instead, following [CONTRIBUTING.md](CONTRIBUTING.md).

## Outdated packages in Docker images

**Please don't open issues or reports for image scanner results** (Trivy, Grype, etc.). Images pick up Debian security updates with the next release, and we release almost every week. The exception is a vulnerability you can show to be exploitable through Gramps Web: report that privately as described above.
