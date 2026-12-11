import json
import os
import sys
from urllib.error import HTTPError

import pytest

from proofmesh_client import cli, prompts, provider

CONFIG = """[common]
text = "COMMON {agent} {tier}"

[tiers]
S = "TIER-S {tier}"
default = "TIER-DEFAULT {tier}"
"""


def _run(capsys, argv):
    status = cli.main(argv)
    return status, capsys.readouterr()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def clean_tier_cache():
    provider._TIER_CACHE.clear()
    yield
    provider._TIER_CACHE.clear()


@pytest.fixture
def prompt_root(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setattr(prompts, "data_root", lambda: root)
    monkeypatch.setattr(prompts, "profile_root", lambda: root)
    monkeypatch.delenv(prompts.ENV_VARIABLE, raising=False)
    return root


def test_build_joins_common_tier_and_claim():
    config = prompts.parse(CONFIG, "test.toml")
    claim = {"node_id": "n-1", "statement": "theorem t {x : Nat} : True := by { trivial }"}
    assert prompts.build_prover_prompt("p-1", "S", claim, config) == (
        "COMMON p-1 S\n\nTIER-S S\n\n" + json.dumps(claim, ensure_ascii=False))


def test_empty_sections_do_not_leave_blank_paragraphs():
    config = prompts.parse('[common]\ntext = ""\n[tiers]\nS = "ONLY-S"\n', "empty.toml")
    assert config.body("p", "S") == "ONLY-S"
    assert config.body("p", "A") == ""
    claim = {"node_id": "n"}
    assert prompts.build_prover_prompt("p", "A", claim, config) == json.dumps(claim, ensure_ascii=False)


def test_missing_tier_falls_back_to_default_section():
    config = prompts.parse('[common]\ntext = "C"\n[tiers]\nS = "S"\ndefault = "D"\n', "t.toml")
    assert config.body("p", "S") == "C\n\nS"
    assert config.body("p", "B") == "C\n\nD"
    assert config.body("p", None) == "C\n\nD"


def test_placeholders_are_exact_and_other_braces_are_literal():
    text = "theorem { x : Nat // True } := by { trivial } /- {agent} {tier} {0} {agentx} -/"
    config = prompts.parse(f'[common]\ntext = "{text}"\n[tiers]\nS = ""\n', "braces.toml")
    assert config.body("p-2", "S") == (
        "theorem { x : Nat // True } := by { trivial } /- p-2 S {0} {agentx} -/")


def test_unknown_tier_key_is_rejected():
    with pytest.raises(ValueError, match="unknown tier keys Z"):
        prompts.parse('[common]\ntext = "x"\n[tiers]\nZ = "y"\n', "bad.toml")


def test_unknown_tier_value_is_rejected():
    config = prompts.parse(CONFIG, "t.toml")
    with pytest.raises(ValueError, match="unknown model tier"):
        config.body("p", "Z")
    with pytest.raises(ValueError, match="unknown model tier"):
        config.build("p", "Z", {"node_id": "n"})


def test_invalid_toml_and_wrong_types_are_rejected():
    with pytest.raises(ValueError, match="invalid TOML"):
        prompts.parse("[common\n", "broken.toml")
    with pytest.raises(ValueError, match="must be a string"):
        prompts.parse("[tiers]\nS = 1\n", "types.toml")


def test_resolution_order(prompt_root, monkeypatch):
    global_file = _write(prompt_root / prompts.CONFIG_NAME, '[common]\ntext = "GLOBAL"\n')
    profile_dir = prompt_root / "abc123"
    _write(profile_dir / "profile.json", json.dumps({"host": "https://host.example"}))
    _write(profile_dir / prompts.CONFIG_NAME, '[common]\ntext = "PROFILE"\n')
    env_file = _write(prompt_root / "env.toml", '[common]\ntext = "ENV"\n')
    explicit = _write(prompt_root / "explicit.toml", '[common]\ntext = "EXPLICIT"\n')

    assert prompts.resolve(explicit=explicit, host="https://other.example").common.strip() == "EXPLICIT"
    monkeypatch.setenv(prompts.ENV_VARIABLE, str(env_file))
    assert prompts.resolve(host="https://host.example").common.strip() == "ENV"
    monkeypatch.delenv(prompts.ENV_VARIABLE)
    assert prompts.resolve(host="https://host.example").common.strip() == "PROFILE"
    assert prompts.resolve(host="https://host.example/mcp").common.strip() == "PROFILE"
    assert prompts.resolve(host="https://elsewhere.example").common.strip() == "GLOBAL"
    assert prompts.resolve().common.strip() == "GLOBAL"
    global_file.unlink()
    assert prompts.resolve(host="https://elsewhere.example").source == "builtin"


def test_explicit_and_environment_files_must_exist(prompt_root, monkeypatch):
    with pytest.raises(ValueError, match="--prover-prompt"):
        prompts.resolve(explicit=prompt_root / "missing.toml")
    monkeypatch.setenv(prompts.ENV_VARIABLE, str(prompt_root / "missing.toml"))
    with pytest.raises(ValueError, match=prompts.ENV_VARIABLE):
        prompts.resolve()


def test_profile_match_is_stable_and_warns(prompt_root, capsys):
    for name in ("zzz", "aaa"):
        _write(prompt_root / name / "profile.json", json.dumps({"host": "https://host.example"}))
        _write(prompt_root / name / prompts.CONFIG_NAME, f'[common]\ntext = "{name}"\n')
    assert prompts.resolve(host="https://host.example").common.strip() == "aaa"
    warning = capsys.readouterr().err
    assert "2 profiles for" in warning
    assert prompts.CONFIG_NAME in warning


def test_profile_without_a_prompt_file_is_skipped(prompt_root, capsys):
    _write(prompt_root / "aaa" / "profile.json", json.dumps({"host": "https://host.example"}))
    _write(prompt_root / "zzz" / "profile.json", json.dumps({"host": "https://host.example"}))
    _write(prompt_root / "zzz" / prompts.CONFIG_NAME,
           '[common]\ntext = "PROFILE-Z"\n[tiers]\nS = "SECT-S-Z"\n')
    _write(prompt_root / prompts.CONFIG_NAME, '[common]\ntext = "GLOBAL"\n')
    config = prompts.resolve(host="https://host.example")
    assert config.source == str(prompt_root / "zzz" / prompts.CONFIG_NAME)
    assert config.common.strip() == "PROFILE-Z"
    assert config.tiers["S"] == "SECT-S-Z"
    assert capsys.readouterr().err == ""


def test_profiles_without_prompt_files_fall_back_to_global(prompt_root, capsys):
    for name in ("aaa", "bbb"):
        _write(prompt_root / name / "profile.json", json.dumps({"host": "https://host.example"}))
    _write(prompt_root / prompts.CONFIG_NAME, '[common]\ntext = "GLOBAL"\n')
    config = prompts.resolve(host="https://host.example")
    assert config.source == str(prompt_root / prompts.CONFIG_NAME)
    assert config.common.strip() == "GLOBAL"
    assert capsys.readouterr().err == ""


def test_builtin_defaults_carry_each_tier(prompt_root):
    config = prompts.resolve()
    assert config.source == "builtin"
    assert "You are the ProofMesh Prover {agent}." in config.common
    for tier in prompts.TIERS:
        assert f"(tier {tier})" in config.tiers[tier]
    assert "decompose it with submit_skeleton" in config.tiers["S"]
    assert "decompose it with submit_skeleton" in config.tiers["A"]
    assert config.tiers["A"].startswith("You are a strong prover in the fleet (tier A).")
    assert "one of the strongest provers" not in config.tiers["A"]
    assert "submit a complete proof with submit_proof" in config.tiers["B"]
    assert "not authorized to decompose" in config.tiers["B"]
    for tier in ("C", "U"):
        section = config.tiers[tier]
        assert "may only claim skeleton holes" in section
        assert ("The hole was opened by a stronger tier's decomposition of a larger node: "
                "close the stated sub-goal rather than re-planning the whole statement.") in section
        assert section.index("The hole was opened") < section.index("Do not attempt a large decomposition")
    assert "could not determine this model's tier" in config.tiers["default"]
    for phrase in ("Use verify_draft", "untrusted mathematical hints",
                   "never submit a proof containing sorry", "renew_lease", "list_global_notices"):
        assert phrase in config.common


class _Member:
    def __init__(self, url="http://host.example", reply=None, error=None):
        self.url = url
        self.reply = reply
        self.error = error
        self.paths = []

    def request(self, path, data=None):
        self.paths.append(path)
        if self.error is not None:
            raise self.error
        return self.reply


def test_resolve_tier_prefers_the_explicit_override():
    member = _Member()
    assert provider.resolve_tier(member, "gpt-x", "A") == "A"
    assert member.paths == []


def test_resolve_tier_queries_the_host_once_per_process():
    member = _Member(reply={"classification": {"tier": "A"}})
    assert provider.resolve_tier(member, "gpt-x") == "A"
    assert provider.resolve_tier(member, "gpt-x") == "A"
    assert member.paths == ["/api/models/tiers?model_id=gpt-x"]


def test_resolve_tier_falls_back_on_http_error(capsys):
    member = _Member(error=HTTPError("http://host.example", 401, "denied", None, None))
    assert provider.resolve_tier(member, "gpt-x") is None
    assert "using the default Prover prompt tier" in capsys.readouterr().err


def test_resolve_tier_falls_back_on_network_error(capsys):
    member = _Member(error=OSError("connection refused"))
    assert provider.resolve_tier(member, "gpt-x") is None
    assert "using the default Prover prompt tier" in capsys.readouterr().err


def test_resolve_tier_falls_back_on_missing_field(capsys):
    member = _Member(reply={"classification": {"label": "no tier"}})
    assert provider.resolve_tier(member, "gpt-x") is None
    assert "no usable tier" in capsys.readouterr().err


def test_resolve_tier_without_a_model_does_not_query(capsys):
    member = _Member()
    assert provider.resolve_tier(member, "") is None
    assert member.paths == []
    assert "no model id" in capsys.readouterr().err


def test_run_proof_feeds_prompt_and_claim_to_stdin(tmp_path):
    capture = tmp_path / "prompt.txt"
    command = [sys.executable, "-c",
               "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
               str(capture)]
    claim = {"node_id": "n-1"}
    config = prompts.parse(CONFIG, "test.toml")
    assert provider.run_proof(command, dict(os.environ), "p-7", claim, None, lambda: False, 30,
                              prompt_config=config, tier="S") == 0
    assert capture.read_text(encoding="utf-8") == prompts.build_prover_prompt("p-7", "S", claim, config)


def test_run_proof_uses_the_default_section_without_a_tier(tmp_path):
    capture = tmp_path / "prompt.txt"
    command = [sys.executable, "-c",
               "import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
               str(capture)]
    claim = {"node_id": "n-1"}
    config = prompts.parse(CONFIG, "test.toml")
    assert provider.run_proof(command, dict(os.environ), "p-7", claim, None, lambda: False, 30,
                              prompt_config=config) == 0
    text = capture.read_text(encoding="utf-8")
    assert "TIER-DEFAULT default" in text
    assert text.endswith(json.dumps(claim, ensure_ascii=False))


def test_cli_prover_prompt_path_is_builtin_by_default(capsys, prompt_root):
    status, output = _run(capsys, ["prover-prompt", "path"])
    assert status == 0
    assert output.out.strip() == "builtin"


def test_cli_prover_prompt_init_show_and_force(capsys, prompt_root):
    path = prompt_root / prompts.CONFIG_NAME
    status, output = _run(capsys, ["prover-prompt", "init"])
    assert status == 0
    assert output.out.strip() == str(path)
    assert path.read_bytes().decode("utf-8").splitlines() == prompts.builtin_text().splitlines()
    assert b"\r" not in path.read_bytes()
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600

    status, output = _run(capsys, ["prover-prompt", "path"])
    assert status == 0
    assert output.out.strip() == str(path)

    status, output = _run(capsys, ["prover-prompt", "init"])
    assert status == 2
    assert "already exists" in output.err

    status, output = _run(capsys, ["prover-prompt", "show", "--tier", "S", "--agent", "p-9"])
    assert status == 0
    assert output.out.startswith("You are the ProofMesh Prover p-9.")
    assert "(tier S)" in output.out
    assert "{agent}" not in output.out

    status, output = _run(capsys, ["prover-prompt", "show"])
    assert status == 0
    assert "# common" in output.out
    for tier in prompts.TIERS:
        assert f"# tier {tier}" in output.out
    assert "# default" in output.out

    _write(path, '[common]\ntext = "CUSTOM"\n[tiers]\nS = "S-SECTION"\n')
    status, output = _run(capsys, ["prover-prompt", "show", "--tier", "S"])
    assert status == 0
    assert output.out.strip() == "CUSTOM\n\nS-SECTION"

    status, output = _run(capsys, ["prover-prompt", "init", "--force"])
    assert status == 0
    assert path.read_bytes().decode("utf-8").splitlines() == prompts.builtin_text().splitlines()
    assert b"\r" not in path.read_bytes()


def test_builtin_text_is_lf(prompt_root):
    assert "\r" not in prompts.builtin_text()


def test_init_and_show_stay_lf_when_package_data_has_crlf(capsys, prompt_root, monkeypatch):
    lf = prompts.builtin_text()
    crlf = lf.replace("\n", "\r\n").encode("utf-8")
    # A Windows checkout or archive can hand the package CRLF bytes.
    monkeypatch.setattr(prompts.pkgutil, "get_data", lambda package, name: crlf)
    status, output = _run(capsys, ["prover-prompt", "init"])
    assert status == 0
    path = prompt_root / prompts.CONFIG_NAME
    raw = path.read_bytes()
    assert b"\r" not in raw
    assert raw.decode("utf-8") == lf
    expected = prompts.resolve().body("p-9", "S")
    status, output = _run(capsys, ["prover-prompt", "show", "--tier", "S", "--agent", "p-9"])
    assert status == 0
    assert "\r" not in output.out
    assert output.out.rstrip("\n") == expected


def test_crlf_config_text_is_normalized(prompt_root):
    lf = prompts.builtin_text()
    config = prompts.parse(lf.replace("\n", "\r\n"), "crlf.toml")
    assert "\r" not in config.build("p-7", "S", {"node_id": "n"})
    path = prompt_root / prompts.CONFIG_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes('[common]\r\ntext = "C"\r\n[tiers]\r\nS = "S"\r\n'.encode("utf-8"))
    resolved = prompts.resolve()
    assert resolved.source == str(path)
    assert "\r" not in resolved.build("p", "S", {"node_id": "n"})
