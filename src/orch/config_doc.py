"""A local, source-preserving editor for an orchestrator configuration."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import MISSING, fields
from datetime import datetime, timezone
from difflib import SequenceMatcher, unified_diff
from hashlib import sha256
from io import StringIO
from pathlib import Path
import os
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, TypeAlias, TypedDict

if TYPE_CHECKING:
    from ruamel.yaml import YAML
    from ruamel.yaml.nodes import MappingNode, Node, SequenceNode

from yaml import SafeLoader

from orch import programs
from orch.config import (AntigravityConfig, AutopilotConfig, BuildSpec, CheckSpec, ClaudeCodeConfig, CodexConfig, ConfigError, Limits,
                         PassIf, PlannerConfig, PrepareSpec, Profile, Project, ReviewerConfig, Routing, RoutingRule, ServerConfig, TestSpec,
                         load_config)
from orch.home import default_data_dir
from orch.locks import FileLock, LockError, read_bytes_with_retry

KeyPath = tuple[str | int, ...]
ConfigValue: TypeAlias = str | int | bool | None | list["ConfigValue"] | dict[str, "ConfigValue"]
_MISSING = object()


def _yaml() -> YAML:
    from ruamel.yaml import YAML
    from ruamel.yaml.resolver import VersionedResolver

    class _ConfigResolver(VersionedResolver):
        """Match load_config's implicit scalar types (including yes/no and octal)."""

        @property
        def versioned_resolver(self) -> dict:
            return SafeLoader.yaml_implicit_resolvers

    yaml = YAML(typ="rt")
    yaml.version = (1, 1)
    yaml.Resolver = _ConfigResolver
    yaml.preserve_quotes = True
    yaml.width = 2**31 - 1
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def _lookup(root: Any, path: KeyPath, default: Any) -> Any:
    for key in path:
        try:
            root = root[key]
        except (KeyError, IndexError, TypeError):
            return default
    return root


def _changes(before: Any, after: Any, path: KeyPath = ()) -> Iterator[KeyPath]:
    if before is _MISSING and isinstance(after, dict) and after:
        before = {}
    if after is _MISSING and isinstance(before, dict) and before:
        after = {}
    if isinstance(before, dict) and isinstance(after, dict):
        for key in dict.fromkeys([*before, *after]):
            yield from _changes(before.get(key, _MISSING), after.get(key, _MISSING), (*path, key))
    elif (isinstance(before, list) and isinstance(after, list) and len(before) == len(after)
          and any(isinstance(item, dict) for item in before)):
        for i, (old, new) in enumerate(zip(before, after)):
            yield from _changes(old, new, (*path, i))
    elif before != after or isinstance(before, bool) != isinstance(after, bool):
        yield path


def _end(node: Node) -> int:
    """Block collections' parser end marks include *following* comments/indentation."""
    if node.id == "mapping" and not node.flow_style and node.value:
        key, value = node.value[-1]
        return key.end_mark.index if _implicit_null(value) else _end(value)
    if node.id == "sequence" and not node.flow_style and node.value:
        return _end(node.value[-1])
    return node.end_mark.index


def _line_after(source: str, end: int) -> int:
    if end and source[end - 1] == "\n":
        return end
    newline = source.find("\n", end)
    return len(source) if newline < 0 else newline + 1


def _reindent(fragment: str, delta: int) -> str:
    lines = fragment.splitlines(keepends=True)
    for i in range(1, len(lines)):
        if lines[i].strip():
            spaces = len(lines[i]) - len(lines[i].lstrip(" "))
            lines[i] = " " * max(0, spaces + delta) + lines[i][spaces:]
    return "".join(lines)


def _block(node: Node) -> bool:
    return node.id in ("mapping", "sequence") and not node.flow_style


def _implicit_null(node: Node) -> bool:
    return node.id == "scalar" and node.value == "" and node.tag.endswith(":null")


def _entry_end(text: str, key: Node, value: Node) -> int:
    return _line_after(text, key.end_mark.index if _implicit_null(value) else _end(value))


def _sequence_start(text: str, item: Node, column: int) -> int:
    # A block item's dash may be on a line of its own before the first key.
    start = text.rfind("\n", 0, item.start_mark.index) + 1
    while start and text[start + column:start + column + 1] != "-":
        start = text.rfind("\n", 0, start - 1) + 1
    return start


def _item_identity(node: Node) -> str:
    if node.id == "mapping":
        for key, value in node.value:
            if key.value in ("name", "use"):
                return str(value.value)
    return str(node.value)


def _flow_edits(old: MappingNode | SequenceNode, new: MappingNode | SequenceNode,
                before: str, after: str, old_data: Any, new_data: Any) -> Iterator[tuple[int, int, str]]:
    """Edit comma-delimited entries without re-emitting their neighbours."""
    def entries(node: MappingNode | SequenceNode) -> list[tuple[str, Node, Node]]:
        if node.id == "mapping":
            return [(key.value, key, value) for key, value in node.value]
        return [(_item_identity(item), item, item) for item in node.value]

    left, right = entries(old), entries(new)
    matches = SequenceMatcher(None, [e[0] for e in left], [e[0] for e in right], autojunk=False)
    for op, i, j, a, b in matches.get_opcodes():
        if op == "equal":
            for index in range(j - i):
                key, _, value = left[i + index]
                k, n = (key, key) if old.id == "mapping" else (i + index, a + index)
                yield from _source_edits(value, right[a + index][2], before, after, old_data[k], new_data[n])
            continue
        fragment = ", ".join(after[key.start_mark.index:_end(value)] for _, key, value in right[a:b])
        if i == j:
            if i < len(left):
                start = left[i][1].start_mark.index
                yield start, start, fragment + ", "
            else:
                start = _end(left[-1][2]) if left else old.start_mark.index + 1
                yield start, start, (", " if left else "") + fragment
        else:
            start, end = left[i][1].start_mark.index, _end(left[j - 1][2])
            if not fragment and j < len(left):
                end = left[j][1].start_mark.index
            elif not fragment and i:
                start = before.index(",", _end(left[i - 1][2]), start)
            elif not fragment:
                trailing = before.find(",", end, old.end_mark.index)
                if trailing >= 0:
                    end = trailing + 1
            yield start, end, fragment


def _sequence_edits(old: SequenceNode, new: SequenceNode, before: str,
                    after: str, old_data: list, new_data: list) -> Iterator[tuple[int, int, str]]:
    old_indent, new_indent = old.start_mark.column, new.start_mark.column
    old_starts = [_sequence_start(before, item, old_indent) for item in old.value]
    old_starts.append(_line_after(before, _end(old)))
    matches = SequenceMatcher(None, list(map(_item_identity, old.value)),
                              list(map(_item_identity, new.value)), autojunk=False)
    for operation, i, j, a, b in matches.get_opcodes():
        if operation == "equal":
            for offset in range(j - i):
                yield from _source_edits(old.value[i + offset], new.value[a + offset], before, after,
                                         old_data[i + offset], new_data[a + offset])
        else:
            fragment = ""
            if a < b:
                start = _sequence_start(after, new.value[a], new_indent)
                end = _line_after(after, _end(new.value[b - 1]))
                fragment = " " * old_indent + _reindent(after[start + new_indent:end], old_indent - new_indent)
            if fragment and old_starts[i] == len(before) and not before.endswith("\n"):
                fragment = "\n" + fragment
            end = _line_after(before, _end(old.value[j - 1])) if i < j else old_starts[i]
            yield old_starts[i], end, fragment


def _source_edits(old: Node, new: Node, before: str, after: str,
                  old_data: Any, new_data: Any) -> Iterator[tuple[int, int, str]]:
    """Transfer edited YAML tokens into the original source, preserving gaps verbatim."""
    if next(_changes(old_data, new_data), None) is None:
        return
    if old.id == "mapping" and new.id == "mapping":
        left = {k.value: (k, v) for k, v in old.value}
        right = {k.value: (k, v) for k, v in new.value}
        if old.flow_style and new.flow_style and left.keys() != right.keys():
            yield from _flow_edits(old, new, before, after, old_data, new_data)
            return
        if left.keys() == right.keys() or (not old.flow_style and not new.flow_style and left and right):
            for key, (k, v) in left.items():
                if key in right:
                    nk, nv = right[key]
                    if not old.flow_style and (_block(v) != _block(nv) or _implicit_null(v) != _implicit_null(nv)
                            or (v.id == "scalar" and nv.id == "scalar"
                                and (v.style in ("|", ">")) != (nv.style in ("|", ">")))):
                        # Inline-to-block transitions also change the whitespace after the colon.
                        start = before.index(":", k.end_mark.index) + 1
                        nstart = after.index(":", nk.end_mark.index) + 1
                        fragment = after[nstart:_entry_end(after, nk, nv)]
                        end = _entry_end(before, k, v)
                        if nv.id == "scalar" and nv.style in ("|", ">") and v.id == "scalar":
                            comment = before[_end(v):end].rstrip("\n")
                            if comment.lstrip().startswith("#"):
                                header, separator, body = fragment.partition("\n")
                                if "#" not in header:
                                    fragment = header + comment + separator + body
                        yield start, end, _reindent(fragment, k.start_mark.column - nk.start_mark.column)
                    else:
                        yield from _source_edits(v, nv, before, after, old_data.get(key, _MISSING),
                                                 new_data.get(key, _MISSING))
                else:
                    yield k.start_mark.index - k.start_mark.column, _entry_end(before, k, v), ""
            insert = _line_after(before, _end(old))
            for key in (key for key in right if key not in left):
                k, v = right[key]
                indent = old.value[0][0].start_mark.column
                fragment = after[k.start_mark.index:_line_after(after, _end(v))]
                separator = "\n" if insert and before[insert - 1] != "\n" else ""
                yield insert, insert, separator + " " * indent + _reindent(fragment, indent - k.start_mark.column)
            return
    if old.id == "sequence" and new.id == "sequence":
        if len(old.value) == len(new.value):
            for i, (a, b) in enumerate(zip(old.value, new.value)):
                yield from _source_edits(a, b, before, after, old_data[i], new_data[i])
            return
        if _block(old) and _block(new):
            yield from _sequence_edits(old, new, before, after, old_data, new_data)
            return
        if old.flow_style and new.flow_style:
            yield from _flow_edits(old, new, before, after, old_data, new_data)
            return
    if old.id == "scalar" and new.id == "scalar" and (old.tag, old.value) == (new.tag, new.value):
        return
    start, end = old.start_mark.index, _end(old)
    fragment = after[new.start_mark.index:_end(new)]
    # Block content is indented relative to its enclosing line, not the value's column.
    def indentation(source: str, index: int) -> int:
        line = source[source.rfind("\n", 0, index) + 1:index]
        return len(line) - len(line.lstrip(" "))
    delta = indentation(before, start) - indentation(after, new.start_mark.index)
    fragment = _reindent(fragment, delta)
    if before[start:end].endswith("\n") and not fragment.endswith("\n"):
        fragment += "\n"
    yield start, end, fragment


@contextmanager
def _temporary(path: Path, text: str) -> Iterator[Path]:
    stream = NamedTemporaryFile(dir=path.parent, prefix=".orch-settings-", suffix=".yaml", delete=False)
    try:
        with stream:
            stream.write(text.encode("utf-8"))
        yield Path(stream.name)
    finally:
        Path(stream.name).unlink(missing_ok=True)


class ConfigFile:
    """Validate and atomically save changes against the exact bytes reviewed."""

    def __init__(self, path: Path, raw: bytes) -> None:
        self.path = path
        self.sha256 = sha256(raw).hexdigest()
        self.original = raw.decode("utf-8")
        self.bom = self.original.startswith("\ufeff")
        self.encoding = "utf-8-sig" if self.bom else "utf-8"
        self.newline = "\r\n" if b"\r\n" in raw else "\n"
        self.source = self.original.removeprefix("\ufeff").replace("\r\n", "\n")

    def render_data(self, data: dict[str, Any]) -> str:
        """Use PyYAML nodes for core-only installs. Transfer only changed tokens."""
        import yaml

        def match_style(old: yaml.Node, new: yaml.Node) -> None:
            if isinstance(old, yaml.MappingNode) and isinstance(new, yaml.MappingNode):
                new.flow_style = old.flow_style
                original = {k.value: v for k, v in old.value}
                for key, child in new.value:
                    if key.value in original:
                        match_style(original[key.value], child)
            elif isinstance(old, yaml.SequenceNode) and isinstance(new, yaml.SequenceNode):
                new.flow_style = old.flow_style
                for left, right in zip(old.value, new.value):
                    match_style(left, right)

        old = yaml.compose(self.source, Loader=SafeLoader)
        new = yaml.compose(yaml.safe_dump(data, sort_keys=False), Loader=SafeLoader)
        match_style(old, new)
        dumped = yaml.serialize(new, allow_unicode=True, width=2**31 - 1)
        return self._apply(_source_edits(old, yaml.compose(dumped, Loader=SafeLoader),
                                         self.source, dumped, yaml.safe_load(self.source), data))

    def _apply(self, edits: Iterator[tuple[int, int, str]]) -> str:
        result = self.source
        # YAML aliases can point to the same source token from several paths.
        for start, end, value in reversed(sorted(dict.fromkeys(edits), key=lambda edit: edit[0])):
            result = result[:start] + value + result[end:]
        return ("\ufeff" if self.bom else "") + result.replace("\n", self.newline)

    def validate(self, text: str) -> list[str]:
        try:
            with _temporary(self.path, text) as tmp:
                try:
                    load_config(tmp)
                except ConfigError as exc:
                    return [str(exc).replace(str(tmp), str(self.path))]
        except OSError as exc:
            return [f"{self.path}: {exc}"]
        return []

    def diff(self, text: str) -> str:
        return "\n".join(unified_diff(self.original.splitlines(), text.splitlines(),
                                      "a/" + self.path.name, "b/" + self.path.name, lineterm=""))

    def changed_on_disk(self) -> bool:
        try:
            return sha256(read_bytes_with_retry(self.path)).hexdigest() != self.sha256
        except FileNotFoundError:
            return True

    def save(self, text: str, *, backup_dir: Path) -> None:
        try:
            with FileLock(self.path.with_name("." + self.path.name + ".lock"), timeout=2) as lock:
                if not lock.acquired:
                    raise ConfigError(f"{self.path}: another save is in progress")
                self._save_locked(text, backup_dir)
        except LockError as exc:
            raise ConfigError(str(exc)) from exc

    def _save_locked(self, text: str, backup_dir: Path) -> None:
        def check_disk() -> None:
            if self.changed_on_disk():
                raise ConfigError(f"{self.path}: changed on disk — reload")
        check_disk()
        errors = self.validate(text)
        if errors:
            raise ConfigError("\n".join(errors))
        saved = type(self)(self.path, text.encode("utf-8"))
        with _temporary(self.path, text) as tmp:
            shutil.copymode(self.path, tmp)
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            backup = backup_dir / f"orch.yaml.{stamp}"
            check_disk()
            backup.write_bytes(self.original.encode("utf-8"))
            check_disk()
            os.replace(tmp, self.path)
        self.__dict__.update(vars(saved))
        backups = sorted(p for p in backup_dir.glob("orch.yaml.*")
                         if re.fullmatch(r"orch\.yaml\.\d{8}T\d{6}\.\d{6}Z", p.name))
        for old in backups[:-20]:
            old.unlink(missing_ok=True)


class ConfigDoc(ConfigFile):
    """Source-preserving YAML edits for existing settings and projects."""

    def __init__(self, path: Path, raw: bytes) -> None:
        from ruamel.yaml.comments import CommentedMap

        super().__init__(path, raw)
        self.data = _yaml().load(self.source)
        if not isinstance(self.data, CommentedMap):
            raise ConfigError(f"{path}: config must be a mapping")
        self._original_data = deepcopy(self.data)
        self._original_node = _yaml().compose(self.source)

    @classmethod
    def load(cls, path: Path) -> ConfigDoc:
        from ruamel.yaml import YAMLError

        path = Path(path).resolve()
        try:
            return cls(path, read_bytes_with_retry(path))
        except (OSError, UnicodeError, YAMLError) as exc:
            raise ConfigError(f"{path}: {exc}") from exc

    def get(self, path: KeyPath, default: ConfigValue = None) -> ConfigValue:
        return _lookup(self.data, path, default)

    def _default(self, path: KeyPath) -> Any:
        """Schema defaults in their on-disk representation (before path expansion)."""
        match path:
            case ("server", "data_dir"):
                return default_data_dir(self.path)
            case ("server", _):
                schema = ServerConfig
            case ("autopilot", _):
                schema = AutopilotConfig
            case ("planner", _):
                schema = PlannerConfig
            case ("limits", _):
                schema = Limits
            case ("roles", "reviewer", _):
                schema = ReviewerConfig
            case ("profiles", _, _):
                schema = Profile
            case ("workers", _, "common_args") | ("codex", "common_args") | ("routing", "rules", _, "tags"):
                return []
            case ("codex", _):
                schema = CodexConfig
            case ("workers", name, _):
                kind = self.get(("workers", name, "type"))
                schema = (ClaudeCodeConfig if kind == "claude-code"
                          else AntigravityConfig if kind == "antigravity"
                          else CodexConfig)
            case ("routing", "default"):
                profiles = self.get(("profiles",), {})
                return "default" if "default" in profiles else next(iter(profiles), None)
            case ("routing", "escalate", "after_fix_rounds"):
                return Routing.__dataclass_fields__["escalate_after_fix_rounds"].default
            case ("routing", "escalate", "ladder") | ("routing", "rules"):
                return []
            case ("routing", "rules", _, _):
                schema = RoutingRule
            case ("projects", _, "build", _):
                schema = BuildSpec
            case ("projects", _, "tests" | "checks", _, "pass_if", _):
                schema = PassIf
            case ("projects", _, "tests", _, _):
                schema = TestSpec
            case ("projects", _, "prepare", _, _):
                schema = PrepareSpec
            case ("projects", _, "checks", _, _):
                schema = CheckSpec
            case ("projects", _, "planning_dir"):
                return "."
            case ("projects", _, _):
                schema = Project
            case _:
                return _MISSING
        for field in fields(schema):
            if field.name == path[-1]:
                return field.default_factory() if field.default_factory is not MISSING else field.default
        return _MISSING

    def set(self, path: KeyPath, value: ConfigValue, default: Any = _MISSING) -> None:
        """Set a leaf or collection, preserving explicit defaults in the source."""
        from ruamel.yaml.comments import CommentedMap, CommentedSeq
        from ruamel.yaml.scalarstring import LiteralScalarString

        if not path:
            raise ConfigError(f"{self.path}: a field path is required")
        if default is _MISSING:
            default = self._default(path)
        # Explicit null disables the failure cap. Omitting it restores the default.
        omit_null = value is None and path != ("autopilot", "max_failures")
        if (omit_null or value == default) and _lookup(self._original_data, path, _MISSING) is _MISSING:
            if _lookup(self.data, path, _MISSING) is not _MISSING:
                self.remove(path)
            return
        parent = self.data
        for key, next_key in zip(path, path[1:]):
            child = CommentedSeq if isinstance(next_key, int) else CommentedMap
            if isinstance(parent, list) and key == len(parent):
                parent.append(child())
            if isinstance(parent, dict) and parent.get(key) is None:
                parent[key] = child()
            parent = parent[key]
        current = self.get(path)
        if isinstance(value, list) and isinstance(current, CommentedSeq):
            # Keep collection style and comments on surviving items.
            for i, item in enumerate(value):
                if i >= len(current):
                    current.append(item)
                elif item != current[i]:
                    current[i] = item
            while len(current) > len(value):
                current.pop()
        else:
            if isinstance(value, str) and "\n" in value and type(current) is str:
                value = LiteralScalarString(value)
            if isinstance(parent, list) and path[-1] == len(parent):
                parent.append(value)
            else:
                parent[path[-1]] = value

    def remove(self, path: KeyPath) -> None:
        del self.get(path[:-1])[path[-1]]
        for i in range(len(path) - 1, 0, -1):
            prefix = path[:i]
            original = _lookup(self._original_data, prefix, _MISSING)
            if self.get(prefix):
                break
            if original is None:
                self.get(prefix[:-1])[prefix[-1]] = None
                break
            if original is not _MISSING:
                break
            del self.get(prefix[:-1])[prefix[-1]]

    @property
    def changed_paths(self) -> list[KeyPath]:
        return list(_changes(self._original_data, self.data))

    def render(self) -> str:
        if not self.changed_paths:
            return self.original
        stream = StringIO()
        _yaml().dump(self.data, stream)
        dumped = stream.getvalue()
        node = _yaml().compose(dumped)
        edits = list(_source_edits(self._original_node, node, self.source, dumped, self._original_data, self.data))
        return self._apply(edits)


class GitStatus(TypedDict):
    repo: Path
    dirty: bool


def _git(path: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    git = programs.require("git.exe" if os.name == "nt" else "git")
    return subprocess.run([git, "--literal-pathspecs", *args],
                          cwd=path.parent, encoding="utf-8", errors="replace", capture_output=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def git_status(path: Path) -> GitStatus | None:
    try:
        root = _git(path, ["rev-parse", "--show-toplevel"])
    except FileNotFoundError:
        return None
    if root.returncode:
        return None
    status = _git(path, ["status", "--porcelain", "--", path.name])
    if status.returncode:
        raise ConfigError(f"{path}: {status.stderr.strip()}")
    return GitStatus(repo=Path(root.stdout.strip()), dirty=bool(status.stdout.strip()))


def commit(path: Path, message: str) -> None:
    for args in (["add", "--", path.name], ["commit", "-m", message, "--", path.name]):
        result = _git(path, args)
        if result.returncode:
            raise ConfigError(f"{path}: {result.stderr.strip() or result.stdout.strip()}")
