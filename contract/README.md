# Contract fixtures

- `device-token-vectors.json` — **historical v1 (`proofmesh-device-v1`) fixture**
  containing fixed `setup token + role + name -> device token` derivation
  vectors for the legacy `POST /auth/github/device/activate` flow (retained for
  unit-test coverage of `proofmesh_client.device_login.enrollment_token()`).
  Current 4.x clients reject `device_token_version == 1` and do not call
  `/auth/github/device/activate`; instead, they consume per-role PATs (`pmt_...`)
  returned directly in `POST /auth/github/device/poll` (`issued`). See
  [docs/COMPATIBILITY.md](../docs/COMPATIBILITY.md).
- `client-bundle.json` (build artifact) — manifest `schema: 1`, `client_version`,
  supported `contract` range (`min: 1`, `max: 1`), and SHA-256/size for
  `client.pyz`, `install.sh`, and `install.ps1` (DEV bundles also record
  `channel: "dev"` and `engine_commit`).

All fixtures are public test data. Never add real tokens, leases, KProof or
member data.
