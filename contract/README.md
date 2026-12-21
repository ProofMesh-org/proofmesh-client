# Contract fixtures

- `device-token-vectors.json` — fixed `setup token + role + name -> device token`
  vectors. The Host derives the same token during
  `POST /auth/github/device/activate`; a mismatch means the client and Host
  disagree about the enrollment contract.
- `client-bundle.json` (build artifact) — client version, supported contract
  range and SHA-256/size of `client.pyz`.

All fixtures are public test data. Never add real tokens, leases, KProof or
member data.
