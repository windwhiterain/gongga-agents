"""Community language-server registry and manifest-based project discovery."""

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import LSPError


@dataclass(frozen=True)
class ServerCandidate:
    name: str
    command: tuple[str, ...]
    language_id: str | None = None


@dataclass(frozen=True)
class LanguageDefinition:
    name: str
    manifests: tuple[str, ...]
    servers: tuple[ServerCandidate, ...]


@dataclass(frozen=True)
class ProjectLocation:
    root: Path
    language: str
    definition: LanguageDefinition
    chosen: str | None
    registry_path: Path

    @property
    def candidates(self):
        if self.chosen is None:
            return self.definition.servers
        return tuple(
            server for server in self.definition.servers if server.name == self.chosen
        )

    @property
    def language_id(self):
        for server in self.candidates:
            if server.language_id:
                return server.language_id
        return self.language


def community_root():
    override = os.environ.get("GONGGA_AGENTS_DIR")
    if override:
        return Path(override).expanduser().resolve()
    source_root = Path(__file__).resolve().parent.parent
    if (source_root / "language-servers.toml").is_file():
        return source_root
    return Path.home() / ".agents" / "gongga-agents"


def default_registry_path():
    override = os.environ.get("GONGGA_LSP_REGISTRY")
    if override:
        return Path(override).expanduser().resolve()
    return community_root() / "language-servers.toml"


def load_registry(path=None):
    registry_path = (
        Path(path).expanduser().resolve() if path else default_registry_path()
    )
    try:
        with registry_path.open("rb") as stream:
            document = tomllib.load(stream)
    except FileNotFoundError as error:
        raise LSPError(
            f"language-server registry not found: {registry_path}"
        ) from error
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise LSPError(f"cannot read {registry_path}: {error}") from error
    languages = document.get("languages")
    if not isinstance(languages, dict):
        raise LSPError(f"{registry_path} has no [languages] table")
    definitions = {}
    for name, value in languages.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            raise LSPError(f"invalid language entry in {registry_path}")
        manifests = value.get("manifests")
        servers = value.get("ls")
        if not isinstance(manifests, list) or not all(
            isinstance(item, str) and item for item in manifests
        ):
            raise LSPError(f"{registry_path}: {name}.manifests must be a string list")
        if not isinstance(servers, list) or not servers:
            raise LSPError(f"{registry_path}: {name}.ls must be a non-empty list")
        candidates = []
        for entry in servers:
            if not isinstance(entry, dict):
                raise LSPError(f"{registry_path}: invalid server for {name}")
            server_name = entry.get("name")
            command = entry.get("command")
            language_id = entry.get("language_id")
            if not isinstance(server_name, str) or not server_name:
                raise LSPError(f"{registry_path}: a server for {name} has no name")
            if (
                not isinstance(command, list)
                or not command
                or not all(isinstance(item, str) and item for item in command)
            ):
                raise LSPError(
                    f"{registry_path}: {server_name}.command must be a non-empty string list"
                )
            if language_id is not None and not isinstance(language_id, str):
                raise LSPError(
                    f"{registry_path}: {server_name}.language_id must be a string"
                )
            candidates.append(ServerCandidate(server_name, tuple(command), language_id))
        definitions[name] = LanguageDefinition(
            name, tuple(manifests), tuple(candidates)
        )
    return registry_path, definitions


def _start_directory(project, cwd):
    base = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    path = Path(project).expanduser() if project else base
    if not path.is_absolute():
        path = base / path
    path = path.resolve()
    if path.is_file():
        path = path.parent
    if not path.is_dir():
        raise LSPError(f"project path is not a directory: {path}")
    return path


def discover_manifests(start, definitions):
    """Return the highest manifest root for each language up to the checkout root."""
    found = {}
    directory = start
    while True:
        for language, definition in definitions.items():
            if any(
                (directory / manifest).is_file() for manifest in definition.manifests
            ):
                found[language] = directory
        if (directory / ".git").exists():
            break
        parent = directory.parent
        if parent == directory:
            break
        directory = parent
    return found


def _project_server(root, language, definition):
    path = root / ".agents" / "lsp.toml"
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            document = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise LSPError(f"cannot read {path}: {error}") from error
    chosen = document.get(language)
    if chosen is None:
        return None
    if not isinstance(chosen, str):
        raise LSPError(f"{path}: {language} must name a server")
    if not any(server.name == chosen for server in definition.servers):
        names = ", ".join(server.name for server in definition.servers)
        raise LSPError(
            f"{path} names {chosen} for {language}, but that language's servers are {names}"
        )
    return chosen


def locate_project(project=None, language=None, cwd=None, registry_path=None):
    registry_file, definitions = load_registry(registry_path)
    start = _start_directory(project, cwd)
    found = discover_manifests(start, definitions)
    if language is None:
        if not found:
            manifests = "; ".join(
                f"{name}: {', '.join(definition.manifests)}"
                for name, definition in definitions.items()
            )
            raise LSPError(
                f"no language manifest is above {start}: the community file names {manifests}"
            )
        if len(found) > 1:
            raise LSPError(
                f"{start} speaks several languages ({', '.join(sorted(found))}): say which one"
            )
        language = next(iter(found))
    if language not in definitions:
        raise LSPError(f"the community file no longer names {language}")
    if language not in found:
        spoken = ", ".join(sorted(found)) or "none"
        raise LSPError(
            f"no manifest of {language} is above {start}: it speaks {spoken}"
        )
    root = found[language].resolve()
    definition = definitions[language]
    chosen = _project_server(root, language, definition)
    return ProjectLocation(root, language, definition, chosen, registry_file)
