"""Home project registration, inert proposals and review of effective project settings."""

from collections.abc import Callable
from dataclasses import MISSING, asdict, dataclass, fields, is_dataclass
from difflib import ndiff
import json
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from typing import Any

import yaml

from orch import home, programs, project_setup, runner
from orch.config import CheckSpec, Config, ConfigError, PrepareSpec, Project, load_config, parse_config
from orch.config_doc import ConfigDoc, ConfigFile
from orch.locks import FileLock, LockError, read_bytes_with_retry


COVERED = ("repo", "prepare", "checks", "build", "tests", "exclusive_tests", "sandbox", "isolation",
           "forbidden_paths", "artifact_paths", "max_changed_files")
_NOTICE = "These commands run outside the sandbox as your user."


class CommandsNotApproved(ConfigError):
    """The effective settings do not match the last human review."""

    def __init__(self, message: str, *, stale_config: bool = False) -> None:
        super().__init__(message)
        self.stale_config = stale_config


def _plain(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


def values(project: Project) -> dict[str, Any]:
    return {key: _plain(getattr(project, key)) for key in COVERED}


def _with_defaults(saved: Any, current: Any) -> Any:
    """Supply only schema defaults, never a missing required field or list item."""
    if isinstance(saved, list) and isinstance(current, list):
        return [_with_defaults(item, current[i]) if i < len(current) else item
                for i, item in enumerate(saved)]
    if isinstance(saved, dict) and is_dataclass(current) and not isinstance(current, type):
        result = saved.copy()
        for field in fields(current):
            key = field.name
            if isinstance(current, Project) and key not in COVERED:
                continue
            if key in saved:
                result[key] = _with_defaults(saved[key], getattr(current, key))
            elif field.default is not MISSING:
                result[key] = _plain(field.default)
            elif field.default_factory is not MISSING:
                result[key] = _plain(field.default_factory())
        return result
    return saved


def _read(path: Path) -> bytes | None:
    try:
        return read_bytes_with_retry(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _write(path: Path, raw: bytes) -> None:
    temp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(raw)
        temp.replace(path)
    except OSError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def setup_directory(config: Config, project: Project) -> Path:
    """Keep single-project layouts stable even when projects are added or removed."""
    root = project.planning_dir.resolve()
    owner = _read(root / ".setup-owner")
    name = project.name.encode("utf-8")
    if owner == name:
        return root
    shared = root / ".orch-setup"
    if owner is not None or shared.is_dir() or any(
            other.name != project.name and other.planning_dir.resolve() == root
            for other in config.projects.values()):
        # A component safe even for hand-written names and case-insensitive filesystems.
        directory = shared / name.hex()
        if _read(directory / ".setup-owner") not in (None, name):
            raise ConfigError(f"{directory}: setup directory belongs to another project. Choose a different planning_dir.")
        return directory
    return root


def _claim_directory(directory: Path, project: Project) -> None:
    # Never overwrite another project's claim if the configuration changes
    # while setup is being saved.
    owner = directory / ".setup-owner"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with owner.open("xb") as stream:
            stream.write(project.name.encode("utf-8"))
    except FileExistsError:
        if _read(owner) != project.name.encode("utf-8"):
            raise ConfigError(f"{directory}: setup owner changed. Reload the configuration.") from None
    except OSError as exc:
        raise ConfigError(f"{owner}: {exc}") from exc


def _approved(config: Config, project: Project) -> dict[str, Any]:
    path = setup_directory(config, project) / "approved.json"
    raw = _read(path)
    if raw is None:
        return {}
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("expected a mapping")
        return _with_defaults(data, project)
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def _changes(previous: dict[str, Any], project: Project) -> list[str]:
    changed: list[str] = []

    def compare(old: Any, new: Any, path: str) -> None:
        if isinstance(old, dict) and isinstance(new, dict):
            for key in dict.fromkeys([*old, *new]):
                compare(old.get(key, MISSING), new.get(key, MISSING), f"{path}.{key}")
        elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
            for index, (left, right) in enumerate(zip(old, new)):
                compare(left, right, f"{path}[{index}]")
        elif type(old) is not type(new) or old != new:
            changed.append(path)

    for key, value in values(project).items():
        compare(previous.get(key, MISSING), value, key)
    return changed


def require_approved(config: Config, project: Project) -> None:
    if not home.is_home_config(config.path):
        return
    try:
        current = load_config(config.path)
        disk = current.project(project.name)
        previous = _approved(current, disk)
        changed = _changes(previous, disk)
    except (ConfigError, OSError) as exc:
        raise CommandsNotApproved(f"commands_not_approved: {project.name}: {exc}. "
                                  f"Run orch approve --setup {project.name}") from exc
    if changed:
        reason = "changed " + ", ".join(changed) if previous else "no approved setup"
        raise CommandsNotApproved(f"commands_not_approved: {project.name}: {reason}. "
                                  f"Run orch approve --setup {project.name}")

    # The current file is approved, but a long-running process can still hold
    # the old commands. Never authorize those from the new file's approval.
    stale = _changes(previous, project)
    if disk.planning_dir.resolve() != project.planning_dir.resolve():
        stale.append("planning_dir")
    if stale:
        raise CommandsNotApproved(
            f"commands_not_approved: {project.name}: this process has outdated settings ({', '.join(stale)}). "
            "The file on disk is already approved. Restart the server or resume the Autopilot run.",
            stale_config=True,
        )


def record_approval(config: Config, project: Project) -> None:
    """Persist the reviewed object, never a later reload from disk."""
    if home.is_home_config(config.path):
        from orch.doctor import capabilities_path

        capabilities_path(config, project.name).unlink(missing_ok=True)
        raw = json.dumps(values(project), ensure_ascii=False, indent=2) + "\n"
        directory = setup_directory(config, project)
        _claim_directory(directory, project)
        _write(directory / "approved.json", raw.encode("utf-8"))


def _display(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _summary(config: Config, project: Project) -> str:
    def settings(data: dict[str, Any]) -> list[str]:
        ordered = {key: data[key] for key in COVERED if key in data}
        if not ordered:
            return []
        return yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True, width=2**31 - 1).splitlines()

    previous = _approved(config, project)
    lines = [f"Project {project.name} · last approved (-) and resulting settings (+)", _NOTICE]
    if not previous:
        lines.append("No previous approval.")
    lines.extend(line for line in ndiff(settings(previous), settings(values(project))) if not line.startswith("? "))
    return "\n".join(lines)


@dataclass
class ReviewedEdits:
    diff: str
    config: Config | None = None
    projects: tuple[Project, ...] = ()

    def approve(self) -> None:
        if self.config:
            for project in self.projects:
                record_approval(self.config, project)


def reviewed_edits(doc: ConfigFile, text: str) -> ReviewedEdits:
    """Only include projects actually edited by this settings or wizard save."""
    diff = doc.diff(text)
    if not home.is_home_config(doc.path):
        return ReviewedEdits(diff)
    before = yaml.safe_load(doc.source).get("projects") or {}
    data = yaml.safe_load(text)
    config = parse_config(data, doc.path)
    projects = tuple(p for name, p in config.projects.items() if before.get(name) != data["projects"][name])
    for project in projects:
        diff += "\n\n" + _summary(config, project)
    return ReviewedEdits(diff, config, projects)


def _document(path: Path) -> ConfigFile:
    if not home.is_home_config(path):
        raise ConfigError(f"{path}: project setup approval requires the home configuration")
    try:
        return ConfigDoc.load(path)
    except ImportError:
        return ConfigFile(path, read_bytes_with_retry(path))


def init(name: str | None, base: str | None) -> Project:
    info = project_setup.inspect_repo(Path.cwd())
    if not info.is_git:
        raise ConfigError(f"{info.root}: expected a Git work tree")
    if home.home_dir().is_relative_to(info.root):
        raise ConfigError("ORCH_HOME must be outside the repository")
    path = home.create_home_config()
    doc = _document(path)
    data = yaml.safe_load(doc.source)
    config = parse_config(data, path)
    matches = home.matching_projects(config)
    if matches:
        project = config.project(matches[0])
        if len(matches) != 1 or (name is not None and name != project.name) or (
                base is not None and base != project.base_branch):
            raise ConfigError(f"{info.root}: already registered as {', '.join(matches)}")
        return project
    if name is None:
        name = info.root.name
    project_setup.validate_name(name, config.projects)
    base = info.default_branch if base is None else base
    if base is None:
        raise ConfigError(f"{info.root}: no local base branch")
    snippet = project_setup.project_snippet(name, info.root, base, project_setup.BuildGuess("none"), config_path=path)
    planning = path.parent / snippet["planning_dir"]
    if any(location.resolve().is_relative_to(info.root) for location in (planning, config.server.data_dir / "backups")):
        raise ConfigError("Planning and configuration backups must be outside the repository")
    if (planning / "approved.json").exists() or (planning / "proposal.yaml").exists():
        raise ConfigError(f"{planning}: previous project setup already exists")
    if isinstance(doc, ConfigDoc):
        text = project_setup.preview_project(doc, name, snippet)
    else:
        data["projects"] = {**(data.get("projects") or {}), name: snippet}
        text = doc.render_data(data)
    project_setup.save_project(doc, text, name, info.root, base, initial_branch=None)
    return load_config(path).project(name)


class _ProposalLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise ConfigError("proposal: duplicate key")
        return result


def _string(entry: dict, key: str, location: str) -> str:
    value = entry.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ConfigError(f"{location}.{key}: expected a nonempty string")
    return value


def _proposal(raw: bytes, path: Path) -> tuple[dict[str, Any], list[str]]:
    try:
        data = yaml.load(raw.decode("utf-8-sig"), Loader=_ProposalLoader)
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    if not isinstance(data, dict) or not data:
        raise ConfigError(f"{path}: expected a nonempty proposal mapping")
    allowed = {"prepare", "checks", "forbidden_paths", "decisions", "base_branch", "sandbox",
               "artifact_paths", "max_changed_files"}
    for key in data:
        if key not in allowed:
            raise ConfigError(f"{path}: unknown proposal key {key!r}")
    changes = data.copy()
    notes = []
    for key in ("prepare", "checks", "forbidden_paths", "decisions"):
        if key not in data:
            continue
        if not isinstance(data[key], list):
            raise ConfigError(f"{path}: {key} must be a list")
        entries: list[Any] = []
        for i, entry in enumerate(data[key]):
            loc = f"{key}[{i}]"
            if not isinstance(entry, dict):
                raise ConfigError(f"{loc}: expected a mapping")
            if key == "decisions":
                if set(entry) != {"question", "answer"}:
                    raise ConfigError(f"{loc}: expected question and answer")
                question = _string(entry, "question", loc)
                answer = _string(entry, "answer", loc)
                notes.append(f"Decision: {_display(question)} → {_display(answer)}")
                continue
            source = _string(entry, "source", loc).strip()
            guess = source.lower().startswith("guess:")
            if guess and not source.partition(":")[2].strip():
                raise ConfigError(f"{loc}.source: guess requires a reason")
            if key == "forbidden_paths":
                if set(entry) != {"path", "source"}:
                    raise ConfigError(f"{loc}: expected path and source")
                label = _string(entry, "path", loc)
                entries.append(label)
            else:
                label = _string(entry, "cmd", loc)
                entries.append({k: v for k, v in entry.items() if k != "source"})
            marker = " [GUESS]" if guess else ""
            notes.append(f"{loc} {_display(label)} source{marker}: {_display(source)}")
        changes[key] = entries
    changes.pop("decisions", None)
    if not changes:
        raise ConfigError(f"{path}: proposal contains no settings")
    artifacts = changes.get("artifact_paths", [])
    if not isinstance(artifacts, list) or any(not isinstance(item, str) or not item.strip() for item in artifacts):
        raise ConfigError(f"{path}: artifact_paths must be a list of nonempty strings")
    return changes, notes


def _warnings(project: Project) -> list[str]:
    warnings = []
    steps: list[CheckSpec | PrepareSpec] = [*project.prepare, *project.check_list()]
    for step in steps:
        try:
            name = runner.split_command(runner.expand(step.cmd, project.repo), project.repo / step.cwd)[0]
            program = programs.resolve(name)
            if program is None or not program.is_file():
                warnings.append(f"program not found: {name}")
        except (OSError, ValueError, runner.RunnerError) as exc:
            warnings.append(f"cannot locate program for {step.cmd}: {exc}")
    for prepare in project.prepare:
        if not prepare.inputs:
            warnings.append(f"prepare {prepare.cmd} has no inputs; dependency changes will go unnoticed")
        for item in prepare.inputs:
            if not (project.repo / PureWindowsPath(item).as_posix()).is_file():
                warnings.append(f"prepare input not found: {item}")
    return [f"Warning: {_display(message)}" for message in warnings]


def _result(data: dict, name: str, changes: dict[str, Any], path: Path) -> Config:
    if name not in (data.get("projects") or {}):
        raise ConfigError(f"{path}: project {name!r} is no longer registered")
    entry = data["projects"][name].copy()
    if "checks" in changes:
        for key in ("build", "tests", "exclusive_tests"):
            entry.pop(key, None)
    entry.update(changes)
    data["projects"][name] = entry
    return parse_config(data, path)


def propose(config: Config, name: str, file: Path) -> list[str]:
    doc = _document(config.path)
    raw = read_bytes_with_retry(file)
    changes, _ = _proposal(raw, file)
    result = _result(yaml.safe_load(doc.source), name, changes, doc.path)
    project = result.project(name)
    warnings = _warnings(project)
    directory = setup_directory(result, project)
    with FileLock(directory / ".setup.lock", timeout=5) as lock:
        if not lock.acquired or doc.changed_on_disk():
            raise ConfigError(f"{doc.path}: setup changed, retry proposal")
        _claim_directory(directory, project)
        _write(directory / "proposal.yaml", raw)
    return warnings


@dataclass
class Review:
    doc: ConfigFile
    text: str
    config: Config
    project: Project
    proposal: bytes | None
    summary: str

    def apply(self, begin: Callable[[], None] | None = None) -> bool:
        """Return False to require another review if either input changed."""
        directory = setup_directory(self.config, self.project)
        path = directory / "proposal.yaml"
        try:
            with FileLock(directory / ".setup.lock", timeout=5) as lock:
                if not lock.acquired:
                    raise ConfigError(f"{path}: another approval is in progress")
                if self.doc.changed_on_disk() or _read(path) != self.proposal:
                    return False
                if begin:
                    begin()
                if self.text != self.doc.original:
                    try:
                        self.doc.save(self.text, backup_dir=self.config.server.data_dir / "backups")
                    except ConfigError:
                        if self.doc.changed_on_disk():
                            return False
                        raise
                record_approval(self.config, self.project)
                if self.proposal is not None and _read(path) == self.proposal:
                    path.replace(directory / "proposal-approved.yaml")
                return True
        except (LockError, OSError) as exc:
            raise ConfigError(f"{path}: {exc}") from exc


def review(path: Path, name: str) -> Review:
    doc = _document(path)
    data = yaml.safe_load(doc.source)
    config = parse_config(data, path)
    original = config.project(name)
    pending = setup_directory(config, original) / "proposal.yaml"
    raw = _read(pending)
    notes: list[str] = []
    changes: dict[str, Any] = {}
    text = doc.original
    if raw is not None:
        changes, notes = _proposal(raw, pending)
        config = _result(data, name, changes, path)
        if isinstance(doc, ConfigDoc):
            prefix = ("projects", name)
            if "checks" in changes:
                for key in ("build", "tests", "exclusive_tests"):
                    if key in doc.data["projects"][name]:
                        doc.remove((*prefix, key))
            for key, value in changes.items():
                doc.set((*prefix, key), value)
            text = doc.render()
        else:
            text = doc.render_data(data)
        try:
            if parse_config(yaml.safe_load(text), path) != config:
                raise ConfigError(f"{path}: rendered settings do not match the proposal")
        except yaml.YAMLError as exc:
            raise ConfigError(f"{path}: {exc}") from exc
    project = config.project(name)
    for key in ("prepare", "checks", "build", "tests"):
        if key not in changes and getattr(project, key):
            notes.append(f"{key} source: {path} (existing configuration)")
    base = f"base_branch: {_display(original.base_branch)} → {_display(project.base_branch)}"
    summary = "\n".join([_summary(config, project), base, *notes, *_warnings(project)])
    return Review(doc, text, config, project, raw, summary)


def proposal_project(config: Config) -> str:
    """Find the checkout without spawning even Git during proposal validation."""
    def common(root: Path) -> Path | None:
        dot = root / ".git"
        if dot.is_dir():
            return dot.resolve()
        if dot.is_file():
            pointer = dot.read_text(encoding="utf-8-sig").strip()
            if pointer.startswith("gitdir: "):
                gitdir = root / pointer.removeprefix("gitdir: ")
                shared = gitdir / "commondir"
                if shared.is_file():
                    return (gitdir / shared.read_text(encoding="utf-8-sig").strip()).resolve()
                return gitdir.resolve()
        return None

    cwd = Path.cwd()
    root = next((parent for parent in (cwd, *cwd.parents) if (parent / ".git").exists()), cwd)
    directory = common(root)
    matches = [p.name for p in config.projects.values()
               if directory is not None and common(p.repo) == directory]
    if len(matches) != 1:
        raise ConfigError(f"{cwd}: expected one registered repository. Run orch init first.")
    return matches[0]
