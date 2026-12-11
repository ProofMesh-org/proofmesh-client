"""Configurable Prover prompt text: one shared section plus one per model tier.

The text lives in TOML so an operator can tune it without a client release.
``[common]`` holds everything that applies to every tier; ``[tiers]`` holds the
wording that depends on the tier permissions. Resolution order, highest first:

1. ``--prover-prompt FILE``
2. ``PROOFMESH_PROVER_PROMPT_FILE``
3. ``prover-prompt.toml`` in the profile directory whose Host matches ``--url``
4. ``prover-prompt.toml`` under :func:`proofmesh_client.paths.data_root`
5. the built-in ``prompt_defaults.toml`` shipped inside this package

Only ``{agent}`` and ``{tier}`` are placeholders. Every other brace stays
literal so Lean terms pass through unchanged; ``str.format`` is never used.
"""

import json
import os
import pkgutil
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .clients import normalize_url
from .paths import data_root, profile_root

CONFIG_NAME = "prover-prompt.toml"
DEFAULTS_NAME = "prompt_defaults.toml"
ENV_VARIABLE = "PROOFMESH_PROVER_PROMPT_FILE"
TIERS = ("S", "A", "B", "C", "U")
TIER_KEYS = (*TIERS, "default")


@dataclass(frozen=True)
class PromptConfig:
    """One parsed prompt file; ``source`` is a filesystem path or ``builtin``."""

    common: str
    tiers: dict
    source: str = "builtin"

    def body(self, agent, tier):
        """Return the prompt text before the claim JSON (no trailing blank line)."""
        if tier is not None and tier not in TIERS:
            raise ValueError(f"unknown model tier {tier!r}; expected one of {', '.join(TIERS)} or none")
        key = tier or "default"
        specific = self.tiers.get(key)
        if specific is None:
            specific = self.tiers.get("default", "")
        sections = [_fill(self.common, agent, key), _fill(specific, agent, key)]
        return "\n\n".join(section.strip() for section in sections if section.strip())

    def build(self, agent, tier, claim):
        """Return the full prompt: shared text, tier text, then the claim JSON."""
        body = self.body(agent, tier)
        document = json.dumps(claim, ensure_ascii=False)
        return f"{body}\n\n{document}" if body else document


def _fill(text, agent, tier):
    # Deliberately not str.format: only these two placeholders are replaced.
    return text.replace("{agent}", agent).replace("{tier}", tier)


def _normalize_newlines(text):
    """Normalize CRLF (and lone CR) to LF so checkouts and TOML cannot leak CR."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def parse(text, source="builtin"):
    """Parse prompt TOML and reject unknown tier keys and non-string text."""
    text = _normalize_newlines(text)
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{source}: invalid TOML: {exc}") from exc
    common = document.get("common", {})
    if not isinstance(common, dict):
        raise ValueError(f"{source}: [common] must be a table")
    common_text = common.get("text", "")
    if not isinstance(common_text, str):
        raise ValueError(f"{source}: common.text must be a string")
    tiers = document.get("tiers", {})
    if not isinstance(tiers, dict):
        raise ValueError(f"{source}: [tiers] must be a table")
    unknown = sorted(set(tiers) - set(TIER_KEYS))
    if unknown:
        raise ValueError(f"{source}: unknown tier keys {', '.join(unknown)}; "
                         f"allowed: {', '.join(TIER_KEYS)}")
    values = {}
    for key, value in tiers.items():
        if not isinstance(value, str):
            raise ValueError(f"{source}: tiers.{key} must be a string")
        values[key] = value
    return PromptConfig(common=common_text, tiers=values, source=source)


def builtin_text():
    """Return the packaged default TOML as LF text, also inside the ``client.pyz`` zipapp."""
    try:
        data = pkgutil.get_data(__package__, DEFAULTS_NAME)
    except OSError as exc:
        raise ValueError(f"cannot read the built-in {DEFAULTS_NAME}: {exc}") from exc
    if data is None:
        raise ValueError(f"the built-in {DEFAULTS_NAME} is missing from this installation")
    # A Windows checkout or archive may carry CRLF; the prompt must stay LF.
    return _normalize_newlines(data.decode("utf-8"))


def global_path():
    return data_root() / CONFIG_NAME


def profile_path(host):
    """Return the prompt file of the matching profile that defines one, if any."""
    if not host:
        return None
    try:
        target = normalize_url(host)
    except ValueError:
        return None
    try:
        directories = sorted(path for path in profile_root().iterdir() if path.is_dir())
    except OSError:
        return None
    matches = []
    for directory in directories:
        try:
            profile = json.loads((directory / "profile.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        candidate = profile.get("host") if isinstance(profile, dict) else None
        try:
            if normalize_url(candidate) != target:
                continue
        except ValueError:
            continue
        prompt_file = directory / CONFIG_NAME
        # A matching profile without a prompt file must not hide a later one.
        if not prompt_file.is_file():
            continue
        matches.append(prompt_file)
    if not matches:
        return None
    if len(matches) > 1:
        print(f"Prover prompt: {len(matches)} profiles for {target} provide {CONFIG_NAME}; "
              f"using {matches[0].parent.name}", file=sys.stderr)
    return matches[0]


def resolve_path(explicit=None, host=None):
    """Return the prompt file to read, or ``None`` for the built-in text."""
    for label, candidate in (("--prover-prompt", explicit), (ENV_VARIABLE, os.getenv(ENV_VARIABLE))):
        if candidate is None or candidate == "":
            continue
        path = Path(candidate).expanduser()
        if not path.is_file():
            raise ValueError(f"{label} points to {path}, which is not a file")
        return path
    matched = profile_path(host)
    if matched is not None and matched.is_file():
        return matched
    fallback = global_path()
    if fallback.is_file():
        return fallback
    return None


def resolve(explicit=None, host=None):
    """Load the effective prompt configuration, falling back to the built-in one."""
    path = resolve_path(explicit=explicit, host=host)
    if path is None:
        return parse(builtin_text(), "builtin")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    return parse(text, str(path))


def build_prover_prompt(agent, tier, claim, config=None):
    """Compose the Prover prompt for one claim (resolves the file when omitted)."""
    return (config if config is not None else resolve()).build(agent, tier, claim)
