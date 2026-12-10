# Client split status

Target: Engine `dev` (headless API, PostgreSQL Host). Tracking: Engine #271, #272,
#275. The client is remote-only and never imports the Engine package.

## Landed

- `proofmesh_client`: remote MCP proxy, member CLI, agent registry/discovery,
  Agent config merge + journal rollback, Prover runner, device credential
  derivation, profile/onboarding, catalog, release bundle and updater.
- `proofmesh-mcp-stdio` accepts `--url` only. No SQLite/PostgreSQL blackboard, no
  Host, no Verifier, no Worker. `import proofmesh_client.stdio` is Engine-free.
- `client.pyz` builder plus `client.pyz.sha256`, `install.sh`, `install.ps1`,
  `client-catalog.json`, `client-bundle.json`.
- Hot update: `/api/runtime` capability check, `/client.pyz.sha256` content hash,
  archive validation, atomic replace and optional `--restart`. A Host may also
  serve `client-bundle.json` for semantic versions.
- Contract fixtures and fake Host tests, including device token vectors and
  manifest-less hash updates.
- `components.json` ledger and optional `worker` component manager: install/update/
  remove a `worker-bundle.json` release as an independent systemd user service with
  its own token file; the Worker executable stays an Engine artifact.

## Host integration (Engine dev)

- `--client-artifacts-dir` serves `/install.sh`, `/install.ps1`, `/client.pyz`,
  `/client.pyz.sha256`. `client-bundle.json` is optional release metadata.
- Caddy/static deployments need per-origin `__ORIGIN__` rendering for
  `install.sh`/`install.ps1`; Host serving does it at request time.
- `/api/runtime.client_artifacts_hosted` is the capability flag used by `upgrade`.
- `GET /auth/github/account` JSON and `POST` account actions are compatible;
  device start/poll/activate are unchanged.

## Deferred / owned elsewhere

- Verifier Worker artifact (#274): separate Engine release; Client installs
  Prover/Planner roles only.
- Web migration (#276): separate repository.
- Cross-version compatibility matrix and old-path cleanup (#277).
- Engine CLI host commands remain in Engine; Client never ships `proofmesh`.

## Follow-ups

1. Keep the pinned dev-Host smoke current when `origin/dev` moves.
2. Port remaining Engine client tests (`test_http_transport`, `test_clients`,
   selected setup cases).
3. Installer origin rendering contract with Caddy/static deploy.
4. `doctor --url`/uninstall polish and #227 absolute-path shim.
