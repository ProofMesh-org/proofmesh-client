# Client split status

Baseline: Engine `main@e38cc46` (`docs/INTERFACE_CONTRACT.md` merged in #279),
client repo initialized from `b4c2010`. Tracking: Engine #271, #272, #275.

## Landed in this repository

- `proofmesh_client` package with the member CLI, remote stdio proxy, agent
  registry/discovery, Agent config merge + journal rollback, Prover runner,
  device credential derivation, profile/onboarding flow, local environment
  discovery and bundle updater.
- Remote stdio path is Engine-free: importing `proofmesh_client.stdio` does not
  load `proofmesh.db`, `service`, `verifier`, `server` or `worker`. `--db`
  delegates lazily to an installed Engine and fails with a readable message when
  Engine is absent.
- `client.pyz` builder (`python -m proofmesh_client.bundle dist`) producing
  `client.pyz`, SHA-256, `install.sh`, `install.ps1`, `client-catalog.json` and
  `client-bundle.json`.
- Contract fixtures: device-token golden vectors and adapter catalog.
- CI on Linux/Windows, bundle digest verification, zipapp smoke test and the
  Engine-import isolation check.
- Opt-in real-Host smoke (`scripts/e2e_engine.py`): Engine `2.14.0` in mock mode
  returns 46 tools, initialize/tools/list/list_tasks pass through the proxy.

## Deferred to the Engine / Host side

These are intentionally not implemented here because they belong to the Engine
repository or require a coordinated release:

- Engine #272: move the local `--db` entry and the host CLI behind lazy imports.
  This repository already treats them as an optional installed dependency.
- Host bundle serving: `/client-bundle.json`, active/previous bundle groups and
  replacement of the on-demand `client_download` archive builder.
- Engine consumption of `client-catalog.json`; until Web (#276) moves, the
  Engine dashboard keeps its vendored registry with a conformance test.
- Verifier Worker artifact (#274). The wizard can register a verifier profile,
  but `run` delegates to `proofmesh verifier-worker` from an installed Engine.
- Cross-repo compatibility CI and old-path cleanup (#277).

## Compatibility decisions

- Distribution/import name: `proofmesh-client` / `proofmesh_client`, so it can
  coexist with the Engine's `proofmesh` package.
- Console scripts: `proofmesh-client` and `proofmesh-mcp-stdio`. The bare
  `proofmesh` command stays Engine-owned to avoid a script collision.
- First client version is `2.15.0` to keep the old `is_newer_version` behaviour
  sane during the transition; later releases may diverge.
- `client.pyz` keeps the setup actions `install/register/run/mcp`; the old
  profile layout, keyring slots, DPAPI payloads and service names are unchanged.

## Follow-ups

1. Engine PR for lazy `--db` / Host CLI imports (#272).
2. Host PR for bundle serving and `client` fields in `/api/health` (#275).
3. Add a contract-conformance job against a pinned Engine tag (#277).
4. Add the Verifier Worker installer after #274.
5. Decide whether to add a stable `proofmesh` shim for zipapp installs (#227).
