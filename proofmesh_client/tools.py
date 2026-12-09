"""Prover tool names advertised to a launched agent.

Pinned to Host contract version 1. The authoritative list is what
``tools/list`` returns at runtime; these names are only used to restrict the
tools a launched Codex/Claude session may call, so an unknown future tool is
ignored rather than granted.
"""

PROVER_TOOLS = frozenset({
    "get_decomposition_guide", "list_global_notices", "acknowledge_global_notice",
    "propose_replan", "list_replan_proposals", "get_model_tiers", "report_presence",
    "post_note", "list_notes", "get_allowed_import_signatures", "search_task_imports",
    "search_toolkit_catalog", "list_failure_history", "list_open_nodes", "list_active_leases",
    "claim_next_node", "claim_node", "verify_draft", "submit_proof", "get_verification_job",
    "submit_skeleton", "submit_refinement", "save_checkpoint", "report_failure",
    "renew_lease", "get_lease_status",
})

MAX_INSTANCES = 32
