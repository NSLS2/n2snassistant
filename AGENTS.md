# AGENTS.md

Instructions for coding agents working in this repository. The README
describes the design; `dev/README.md` describes the local test harness.

## Checks

- Unit tests: `pixi run test`. End-to-end harness: `pixi run e2e`.
- Lint: `pixi run -e dev lint` (pre-commit). Never skip a hook.

## Public repository

- **No secrets:** this repository is public. Never put credentials, tokens,
  client secrets, private keys or access-control bypasses in any file, test,
  commit message or pull request body. Client secrets reach the router only
  through environment variables and are never logged. Fakes in `dev/` and
  tests use obviously made-up values (`fake-gh-secret`).
- **No site facts, anywhere:** no internal host names, address ranges, Entra
  tenant, application or object IDs, Slack team or channel IDs, file system
  paths of the site, or real people, in code, tests, fixtures, docs, commit
  messages or pull request bodies. Use made-up values: `assistant.example.org`
  and other `example.org` names, the documentation address ranges
  (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, `2001:db8::/32`),
  `jdoe@example.org`, and IDs that are obvious placeholders. Site values belong
  in the deployment configuration (Ansible), not here.
- The `check-site-facts` hook (`scripts/check_site_facts.py`) refuses host
  names under `.bnl.gov` and `.bnl.local` that are not examples or on its
  allowlist and, where the deployed NSLS-II site files can be read, every
  address, host, ID and name they hold. Run it on an NSLS-II host before
  pushing: CI has no site files. Fix a finding by changing the value, never by
  widening the allowlist.
- **Secret scanning:** gitleaks runs in pre-commit and over the whole history
  in CI. Removing a fact or secret in a later commit does not remove it from
  the history, so keep it out of every commit.
