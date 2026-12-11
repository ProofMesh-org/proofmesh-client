"""The small ledger of installed client profiles and optional components."""

from datetime import datetime, timezone
import json
from pathlib import Path

from .paths import components_path
from .service import user_unit_status
from .util import atomic_write

SCHEMA = 1


def _empty():
    return {"schema": SCHEMA, "clients": [], "workers": []}


def load(root=None):
    path = Path(root) / "components.json" if root is not None else components_path()
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty()
    if not isinstance(document, dict) or document.get("schema") != SCHEMA:
        return _empty()
    document.setdefault("clients", [])
    document.setdefault("workers", [])
    if not isinstance(document["clients"], list) or not isinstance(document["workers"], list):
        return _empty()
    return document


def save(document, root=None):
    path = Path(root) / "components.json" if root is not None else components_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")


def _upsert(items, entry, key):
    for index, current in enumerate(items):
        if current.get(key) == entry.get(key):
            items[index] = entry
            return
    items.append(entry)


def upsert_client(entry, root=None):
    document = load(root)
    _upsert(document["clients"], entry, "profile")
    save(document, root)


def upsert_worker(entry, root=None, *, previous=None):
    document = load(root)
    workers = document["workers"]
    if previous is not None and previous not in workers:
        return
    _upsert(workers, entry, "name")
    save(document, root)


def remove_worker(name, root=None):
    document = load(root)
    document["workers"] = [item for item in document["workers"] if item.get("name") != name]
    save(document, root)


def remove_clients(host, root=None):
    document = load(root)
    document["clients"] = [item for item in document["clients"] if item.get("host") != host]
    save(document, root)


def describe(root=None):
    document = load(root)
    rows = []
    for entry in document["clients"]:
        rows.append({**entry, "type": "client",
                     "status": user_unit_status(entry["service"]) if entry.get("service") else "none"})
    for entry in document["workers"]:
        # Direct deployment is supervised by a user unit/planned task; a ledger
        # row without a service name starts manually and has nothing to probe.
        # `mode: docker` rows are leftovers from the removed installer Docker
        # line: the container is now managed by deploy/verifier/compose.yml, so
        # there is no unit to probe and worker.remove() only clears the row.
        if entry.get("mode") == "docker":
            status = "legacy"
        elif entry.get("service"):
            status = user_unit_status(entry["service"])
        else:
            status = "manual"
        rows.append({**entry, "type": "worker", "status": status})
    return rows


def record_client(host, role, profile, version, service=None, root=None):
    upsert_client({
        "host": host,
        "role": role,
        "profile": str(profile),
        "version": version,
        "service": service,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }, root)
