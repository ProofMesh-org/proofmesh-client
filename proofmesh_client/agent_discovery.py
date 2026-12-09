"""Find local Agent clients without launching them or reading their credentials."""
from dataclasses import dataclass
import os
from pathlib import Path
import sys

from .clients import CLIENTS, Client


# IDs, executable spellings, and desktop application names are separate from
# the adapter's display label and MCP schema.
EXECUTABLES = {
    "codex": ("codex",), "claude-code": ("claude",), "claude-desktop": ("claude-desktop",),
    "antigravity": ("antigravity", "agy"), "gemini-cli": ("gemini",),
    "opencode": ("opencode",), "opencode-v1": ("opencode",), "cursor": ("cursor", "cursor-agent"),
    "hermes-agent": ("hermes",), "pi": ("pi",), "minimax-code": ("mcode",),
    "workbuddy": ("workbuddy",), "codebuddy": ("codebuddy",), "qoder": ("qoder", "qodercli"),
    "deepseek-harness": ("dsh", "dsh-desktop", "dsh-desktop-next"), "zcode": ("zcode",), "trae": ("trae",),
    "kimi-code": ("kimi",), "qwen-code": ("qwen",), "xiaomi-mimo-code": ("mimo",),
    "step-code": ("step",), "copilot-cli": ("copilot",), "vscode-copilot": ("code", "code-insiders"),
    "visual-studio": ("devenv",), "mistral-vibe": ("vibe",), "muse-code": ("muse",),
    "openclaw": ("openclaw",), "amazon-q": ("q",), "amp": ("amp",),
    "anythingllm": ("anythingllm",), "augment-code": ("auggie",), "comate": ("comate",),
    "cline": ("cline",), "continue": ("continue",), "crush": ("crush",), "devin": ("devin",),
    "factory-droid": ("droid",), "goose": ("goose",), "iflow": ("iflow",),
    "jan": ("jan",), "junie": ("junie",), "kilo-code": ("kilo",), "kiro": ("kiro",),
    "librechat": ("librechat",), "lm-studio": ("lmstudio", "lms"), "omp": ("omp",),
    "warp": ("warp", "warp-terminal"), "windsurf": ("windsurf",), "zed": ("zed",), "5ire": ("5ire",),
}

DESKTOP_NAMES = {
    "codex": ("Codex", "ChatGPT"), "claude-desktop": ("Claude", "Claude Desktop"),
    "antigravity": ("Antigravity",), "opencode": ("OpenCode",), "cursor": ("Cursor",),
    "workbuddy": ("WorkBuddy",), "codebuddy": ("CodeBuddy",), "qoder": ("Qoder",),
    "deepseek-harness": ("DeepSeek Harness", "DSH Desktop", "DSH NEXT"),
    "zcode": ("ZCode",), "trae": ("Trae", "Trae CN"), "xiaomi-mimo-code": ("MiMo Code",),
    "vscode-copilot": ("Visual Studio Code", "Visual Studio Code - Insiders", "Microsoft VS Code"),
    "visual-studio": ("Microsoft Visual Studio",), "anythingllm": ("AnythingLLM",),
    "goose": ("Goose",), "jan": ("Jan",), "kiro": ("Kiro",), "lm-studio": ("LM Studio",),
    "warp": ("Warp",), "windsurf": ("Windsurf",), "zed": ("Zed",), "5ire": ("5ire",),
}


EXTENSIONS = {
    "vscode-copilot": ("github.copilot-", "github.copilot-chat-"),
    "continue": ("continue.continue-",),
    "roo-code": ("rooveterinaryinc.roo-cline-",),
}


def _env_path(env, key, fallback):
    value = env.get(key)
    path = Path(value) if value else fallback
    return path if path.is_absolute() else fallback


@dataclass(frozen=True)
class Agent:
    client: Client
    evidence: str | None
    target: Path | None
    executable: str | None = None

    @property
    def can_merge(self):
        return self.target is not None and (
            self.client.id == "codex"
            or (self.client.stdio_entry is not None and self.target.suffix in (".json", ".jsonc"))
        )


def discover(*, home=None, env=None, platform=None, project=None, system=None):
    """Return one candidate per adapter. Linux and WSL share Linux paths."""
    home = Path(home) if home is not None else Path.home()
    env = os.environ if env is None else env
    platform = sys.platform if platform is None else platform
    project = Path.cwd() if project is None else Path(project)
    system = Path("/") if system is None else Path(system)
    config = _env_path(env, "XDG_CONFIG_HOME", home / ".config")
    data = _env_path(env, "XDG_DATA_HOME", home / ".local/share")
    system_data = [Path(value) for value in env.get("XDG_DATA_DIRS", "").split(os.pathsep)
                   if Path(value).is_absolute()]
    if not system_data:
        system_data = [system / "usr/local/share", system / "usr/share", system / "var/lib/flatpak/exports/share"]
    roaming = _env_path(env, "APPDATA", home / "AppData/Roaming")
    local = _env_path(env, "LOCALAPPDATA", home / "AppData/Local")
    support = home / "Library/Application Support"
    desktop_paths = {
        "claude-desktop": ("Claude/claude_desktop_config.json", config),
        "anythingllm": ("anythingllm-desktop/storage/plugins/anythingllm_mcp_servers.json", config),
        "jan": ("Jan/data/mcp_config.json", data),
        "5ire": ("5ire/mcp.json", config),
    }
    overrides = {
        key: (roaming if platform == "win32" else support if platform == "darwin" else linux) / path
        for key, (path, linux) in desktop_paths.items()
    }
    overrides.update({
        "codex": _env_path(env, "CODEX_HOME", home / ".codex") / "config.toml",
        "claude-code": _env_path(env, "CLAUDE_CONFIG_DIR", home) / ".claude.json",
        "cursor": home / ".cursor/mcp.json",
        "copilot-cli": _env_path(env, "COPILOT_HOME", home / ".copilot") / "mcp-config.json",
        "hermes-agent": _env_path(env, "HERMES_HOME", home / ".hermes") / "config.yaml",
        "devin": (roaming if platform == "win32" else config) / "devin/mcp_config.json",
        "xiaomi-mimo-code": _env_path(env, "MIMOCODE_HOME",
                                     (local if platform == "win32" else config) / "mimocode") / "mimocode.jsonc",
    })
    packages = {}
    if platform == "win32":
        for key, families in (("claude-desktop", ("Claude_*", "AnthropicPBC.Claude_*")),
                              ("codex", ("OpenAI.Codex_*",))):
            packages[key] = [path for family in families
                             for path in sorted((local / "Packages").glob(family)) if path.is_dir()]
        claude_configs = [path / "LocalCache/Roaming/Claude/claude_desktop_config.json"
                          for path in packages["claude-desktop"]]
        if claude_configs:
            # Prefer an existing config. An unopened Store install uses the
            # package's redirected Roaming folder.
            overrides["claude-desktop"] = next(
                (path for path in [*claude_configs, overrides["claude-desktop"]] if path.is_file()),
                claude_configs[0],
            )
        programs = (local / "Programs", local, _env_path(env, "ProgramFiles", system / "Program Files"),
                    _env_path(env, "ProgramFiles(x86)", system / "Program Files (x86)"))
        local_bins = (home / ".local/bin", roaming / "npm", local / "Microsoft/WindowsApps",
                      local / "Programs/OpenAI/Codex/bin")
    else:
        local_bins = (home / ".local/bin", home / "bin", home / ".npm-global/bin",
                      home / ".bun/bin", home / ".volta/bin")
    search_dirs = [Path(value) for value in env.get("PATH", "").split(os.pathsep) if Path(value).is_absolute()]
    search_dirs.extend(local_bins)

    agents = []
    for client in CLIENTS:
        key = client.id
        if key in overrides:
            target = overrides[key]
        elif client.config_path.startswith("~/.config/"):
            target = config / client.config_path.removeprefix("~/.config/")
        elif client.config_path.startswith("~/"):
            target = home / client.config_path[2:]
        else:
            target = None
        executable = None
        for name in EXECUTABLES.get(key, ()):
            # Match native executables first for the background Provider, which
            # intentionally supports only native Codex and Claude Code.
            suffixes = (".exe", ".cmd", ".bat") if platform == "win32" else ("",)
            executable = next((str(path) for parent in search_dirs for suffix in suffixes
                               if (path := parent / (name + suffix)).is_file()
                               and (platform == "win32" or os.access(path, os.X_OK))), None)
            if executable:
                executable = str(Path(executable).absolute())
                break
        evidence = executable
        if not evidence and key == "codex":
            filename = "codex.exe" if platform == "win32" else "codex"
            native = target.parent / "packages/standalone/current/bin" / filename
            if native.is_file() and (platform == "win32" or os.access(native, os.X_OK)):
                evidence = executable = str(native)
        if not evidence:
            names = DESKTOP_NAMES.get(key, ())
            paths = []
            if platform == "darwin":
                paths = [root / (name + ".app") for root in (home / "Applications", system / "Applications")
                         for name in names]
            elif platform == "win32":
                paths = [root / name / (exe + ".exe") for root in programs for name in names
                         for exe in dict.fromkeys((name, *EXECUTABLES.get(key, ())))]
                if key == "claude-desktop":
                    paths.append(local / "AnthropicClaude/claude.exe")
                    paths.extend(sorted((local / "AnthropicClaude").glob("app-*/claude.exe")))
                if key == "visual-studio":
                    paths.extend(exe for root in programs for exe in sorted(
                        (root / "Microsoft Visual Studio").glob("*/*/Common7/IDE/devenv.exe")))
                paths.extend(packages.get(key, ()))
            else:
                launchers = {name.lower().replace(" ", "-") for name in names}
                if names:
                    launchers.update(EXECUTABLES.get(key, ()))
                roots = [data, *system_data, data / "flatpak/exports/share"]
                paths = [root / "applications" / (name + ".desktop")
                         for root in roots for name in sorted(launchers)]
            found = next((path for path in paths if
                          (path.is_dir() if path.suffix == ".app" else path.exists())), None)
            if found:
                evidence = str(found)
        if not evidence and key in EXTENSIONS:
            roots = (home / directory / "extensions" for directory in
                     (".vscode", ".vscode-insiders", ".vscode-server", ".vscode-server-insiders"))
            evidence = next((str(path) for root in roots for prefix in EXTENSIONS[key]
                             for path in sorted(root.glob(prefix + "*")) if path.is_dir()), None)
        if not evidence and target is not None and target.is_file():
            evidence = str(target)
        if not evidence and key in ("opencode", "opencode-v1"):
            opencode = config / "opencode"
            explicit = _env_path(env, "OPENCODE_CONFIG", opencode / "opencode.json")
            files = (explicit, opencode / "opencode.json", opencode / "opencode.jsonc", project / "opencode.jsonc")
            evidence = next((str(path) for path in files if path.is_file()), None)
        if not evidence and client.config_path and not client.config_path.startswith("~/"):
            # A shared .mcp.json says nothing about which client is installed.
            workspace = project / client.config_path
            if client.config_path != ".mcp.json" and workspace.is_file():
                evidence = str(workspace)
        agents.append(Agent(client, evidence, target, executable))
    return agents
