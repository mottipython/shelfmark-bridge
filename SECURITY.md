# Security

Report problems privately through GitHub's "Report a vulnerability" on this repository.

## Design

- Every request except `/health` needs the API key; it is compared in constant time.
- Uploaded NZBs are capped at 1 MiB and parsed only after rejecting any `DOCTYPE` or `ENTITY`,
  so entity-expansion attacks never reach the XML parser.
- Release ids must match `^[A-Za-z0-9._:-]{1,200}$` before they are used anywhere.
- Finished files are only moved if they resolve inside `INCOMING_DIR`, and deletes only touch
  folders inside `COMPLETE_DIR`. Job folder names are sanitised.
- The container runs as an unprivileged user with a read-only root, no capabilities and no new
  privileges. It is not published to the host; only containers on the same network reach it.
- No third-party Python packages.

CI runs the tests and fuzz tests, ruff, bandit and a Trivy image scan on every push and weekly.
Dependabot watches the base image and GitHub Actions. Bandit checks skipped on purpose: B104
(binding to all interfaces is the container's job), B310 (URLs come from fixed configuration),
B314/B405/B406 (XML is guarded as described above; `saxutils` is only used to escape output).
