# Contributing to Vendor Receipts

Use Python 3.12+ on Linux or macOS, GNU Make and Git with `git hook run --to-stdin`.
No package install or provider credentials are needed for the checks.

1. Reproduce the problem with a small synthetic case under `tests/`.
2. Run `make check` from the repository root, then `REPLAY=1 make smoke`.
   The hook tests use temporary repositories and feed Git synthetic ref updates.
3. Include the failing case, the fix and the command output in your change.
   Keep the output contract in [SPEC.md](SPEC.md) intact.

Do not commit labelled inputs, credentials, caches or your runs. Leave the
event submission and traces unchanged. Only the maintainer can run the
private label scan. See [SECURITY.md](SECURITY.md) for private reports.
