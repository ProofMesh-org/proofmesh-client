"""ProofMesh member client: MCP transport, agent adapters and onboarding.

The client connects to a team Host over MCP and HTTP. It never owns the
blackboard: leases, proof state and verification live on the Host. Local engine
commands are delegated to an installed ``proofmesh`` package when present.
"""

__version__ = "2.16.0"

# Host interface contract consumed by this client (see the Engine repo's
# docs/INTERFACE_CONTRACT.md, issue #273).
CONTRACT_VERSION = 1

CLIENT_NAME = "proofmesh-client"
