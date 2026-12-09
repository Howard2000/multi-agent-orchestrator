"""Status lights, list ordering, overview formatting and viewer preferences."""

from dataclasses import asdict, dataclass, field
from datetime import datetime
from itertools import groupby
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from orch.config import Config
from orch.scheduler import RUNNING_STATES, WAITING_STATES
from orch.states import State
from orch.tui.data import Row


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"  # "dots"; also the default for running states
# One animation per running phase so a glance tells where a task is.
SPINNERS = {
    State.PREPARING: SPINNER,             # dots
    State.CODING: "⠋⠙⠚⠞⠖⠦⠴⠲⠳⠓",           # dots3
    State.BUILDING: "⡀⡄⡆⡇⣇⣧⣷⣿⣶⣤⣀",        # fill
    State.TESTING: "⠁⠂⠄⡀⢀⠠⠐⠈",             # bounce
    State.FIXING: "⣾⣽⣻⢿⡿⣟⣯⣷",              # dots2
}
SORTS = ("attention", "id", "updated", "created")
GROUPS = ("needs me", "running", "waiting", "failed", "draft", "approved", "done")
Mode = Literal["tasks", "gantt", "agents", "settings"]
LIGHTS = {
    "needs me": ("◆", "yellow"), "failed": ("✕", "red"), "running": ("●", "green"),
    "waiting": ("◐", "blue"), "draft": ("○", "grey50"), "merged": ("✓", "dim green"),
    "approved": ("◇", "cyan"), "abandoned": ("–", "dim grey50"),
}


def needs_me(task: Row) -> bool:
    # A finished task's historical alerts (e.g. it once went over budget) need no action.
    if task["state"] in {State.APPROVED, State.MERGED, State.ABANDONED}:
        return False
    return (task["state"] in {State.AWAITING_HUMAN, State.AWAITING_REVIEW}
            or bool(task.get("driver_dead") or task.get("over_budget") or task.get("audit_warnings"))
            or bool({"audit", "budget", "over_budget", "audit_warning", "driver_dead",
                     "needs_human"}.intersection(task.get("alerts", []))))


def light_group(task: Row) -> str:
    state = task["state"]
    if state == State.FAILED or (state in RUNNING_STATES and (
            task.get("driver_dead") or task.get("driver_alive") is False
            or "driver_dead" in task.get("alerts", []))):
        return "failed"
    if needs_me(task):
        return "needs me"
    if state in RUNNING_STATES:
        return "running"
    if state in WAITING_STATES or state == State.REVIEW_PASSED:
        return "waiting"
    return state


def spinner_frame(frame: int, animation: bool = True, state: str | None = None) -> str:
    if not animation:
        return LIGHTS["running"][0]
    frames = SPINNERS.get(state, SPINNER) if state is not None else SPINNER
    return frames[frame % len(frames)]


def light(task: Row, frame: int = 0, animation: bool = True) -> tuple[str, str]:
    if task["state"] == "planned":
        return LIGHTS["draft"]
    group = light_group(task)
    symbol, style = LIGHTS[group]
    return (spinner_frame(frame, animation, task["state"]) if group == "running" else symbol), style


@dataclass
class View:
    selected: str | None = None
    text: str = ""
    groups: list[str] = field(default_factory=list)
    show_done: bool = False
    sort: str = "attention"
    animation: bool = True
    mode: Mode = "tasks"
    sidebar_tasks: bool = True
    sidebar_gantt: bool = False
    sidebar_agents: bool = False
    sidebar_settings: bool = False

    @property
    def sidebar(self) -> bool:
        return getattr(self, f"sidebar_{self.mode}")

    @sidebar.setter
    def sidebar(self, visible: bool) -> None:
        setattr(self, f"sidebar_{self.mode}", visible)


def filter_tasks(tasks: list[Row], view: View) -> list[Row]:
    rows = []
    needle = view.text.casefold()
    for task in tasks:
        state = task["state"]
        done = state in {State.MERGED, State.ABANDONED}
        if done and not view.show_done:
            continue
        if needle not in task["id"].casefold() and needle not in (task.get("title") or "").casefold():
            continue
        groups = {light_group(task)}
        if needs_me(task):
            groups.add("needs me")
        if done:
            groups.add("done")
        if view.groups and groups.isdisjoint(view.groups):
            continue
        rows.append(task)
    return rows


def sort_tasks(tasks: list[Row], order: str) -> list[Row]:
    rows = sorted(tasks, key=lambda task: task["id"])
    if order != "id":
        key = "created" if order == "created" else "updated"
        rows.sort(key=lambda task: datetime.fromisoformat(task[key]).timestamp(), reverse=True)
    if order == "attention":
        ranks = list(LIGHTS)
        rows.sort(key=lambda task: ranks.index(light_group(task)))
    return rows


def load_preferences(path: Path) -> tuple[str, dict[str, View], bool]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        views = {}
        for name, values in data["views"].items():
            gantt = values.pop("gantt", False)
            if type(gantt) is not bool:
                raise ValueError("invalid gantt preference")
            values.setdefault("mode", "gantt" if gantt else "tasks")
            views[name] = View(**values)
        for view in views.values():
            if (not isinstance(view.text, str) or not isinstance(view.groups, list)
                    or not set(view.groups).issubset(GROUPS) or view.sort not in SORTS
                    or view.mode not in ("tasks", "gantt", "agents", "settings")
                    or any(type(v) is not bool for v in (view.show_done, view.animation, view.sidebar_tasks,
                                                         view.sidebar_gantt, view.sidebar_agents,
                                                         view.sidebar_settings))
                    or not isinstance(view.selected, (str, type(None)))):
                raise ValueError("invalid view")
        return data["project"], views, data.get("commit_after_save") is True
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "", {}, False


def load_views(path: Path) -> tuple[str, dict[str, View]]:
    project, views, _ = load_preferences(path)
    return project, views


def save_views(path: Path, project: str, views: dict[str, View], *, commit_after_save: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        temp.write_text(json.dumps({"project": project, "commit_after_save": commit_after_save,
                                    "views": {key: asdict(v) for key, v in views.items()}},
                                   ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def overview(config: Config, task: Row, detail: Row, tasks: list[Row]) -> str:
    meta = detail["meta"]
    events = detail["events"]
    profile = config.profiles.get(meta.get("profile"))
    project = config.projects.get(meta["project"])
    base = meta.get("base_branch") or (f"{project.base_branch} (project default)" if project else "—")
    total = meta.get("tokens_billable", 0)
    budget = meta.get("token_budget_per_task", config.limits.token_budget_per_task)
    reviews = [e for e in events if e["type"] == "review"]
    verdict = reviews[-1].get("verdict", "—") if reviews else "—"
    states = {row["id"]: row["state"] for row in tasks}
    deps = ", ".join(f"{dep} ({states.get(dep, 'unsubmitted')})" for dep in detail["depends_on"])
    lines = [
        f"{task['id']} · {meta['title']}", "",
        f"Project   {meta['project']}",
        f"Branch    {meta.get('branch') or '—'} → {base}",
        f"Profile   {meta.get('profile') or '—'}" + (f" ({profile.model} / {profile.effort})" if profile else ""),
        f"Round     {meta['round']}",
        f"Reviews   {len(reviews)} · last verdict {verdict}",
        f"Tokens    {total} total · {total - meta.get('budget_base', 0)} / {budget} this cycle",
        f"Depends on   {deps or '—'}", "",
    ]
    if task["state"] == State.APPROVED:
        lines.extend(("Approved, not merged — press m to merge", ""))
    for kind in ("build", "test", "audit"):
        outcomes = []
        for event in events:
            if event["type"] != kind or event.get("round") != meta["round"]:
                continue
            status = event.get("warning") or ", ".join(event.get("violations", []))
            status = status or ("passed" if event.get("ok", True) else "failed")
            outcomes.append(" ".join(filter(None, (event.get("name") or event.get("check"), status))))
        lines.append(f"{kind.title()}   {', '.join(outcomes) or '—'}")
    error = next((e for e in reversed(events) if e["type"] == "error"), {})
    reason = next((e["reason"] for e in reversed(events) if e["type"] == "state" and e.get("reason")), None)
    if error or reason:
        lines.append("Last error / hint   " + " · ".join(filter(None, (
            error.get("message") or error.get("reason") or reason, error.get("hint")))))
    changed = next((e["changed"] for e in reversed(events) if e["type"] == "audit" and "changed" in e), None)
    if changed is not None:
        lines.append(f"Changed files ({len(changed)})   " + ", ".join(changed))
    lines.append(f"Worktree   {meta.get('worktree') or '—'}")
    lines.extend(("", "Sessions"))
    sessions = detail.get("sessions", [])
    for session in sessions:
        spans = []
        for _, group in groupby(enumerate(session["rounds"]), key=lambda pair: pair[1] - pair[0]):
            rounds = [number for _, number in group]
            spans.append(f"r{rounds[0]}–r{rounds[-1]}" if len(rounds) > 1 else f"r{rounds[0]}")
        profiles = ", ".join(session["profiles"]) or "—"
        marker = (" · restarted" if session["restarted"] else "") + (" · running" if session.get("running") else "")
        lines.append(f"  {session['session'][:8]} · {', '.join(spans) or '—'} · {profiles}{marker}")
    if not sessions:
        lines.append("  No sessions recorded")
    if len(sessions) > 1:
        lines.append("  Context was not carried over between these sessions")
    return "\n".join(lines)
