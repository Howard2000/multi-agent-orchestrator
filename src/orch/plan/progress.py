"""Derive project progress without changing plans or execution state."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from orch import open_issues
from orch.config import Config
from orch.plan.model import Milestone, PlanError, load_plan
from orch.states import State, TERMINAL
from orch.store import TaskStore
from orch.taskspec import TaskSpec, TaskSpecError, parse_task


@dataclass
class TaskProgress:
    id: str
    title: str
    milestone: str | None
    depends_on: list[str]
    state: str
    has_spec: bool
    planned_start: date | None
    planned_end: date | None
    actual_start: datetime | None
    actual_end: datetime | None
    blocked_by: list[str]
    ready: bool
    late: bool


@dataclass
class ProjectProgress:
    project: str
    milestones: list[Milestone]
    tasks: list[TaskProgress]
    warnings: list[str]


def collect_progress(config: Config, project_name: str, *, today: date | None = None) -> ProjectProgress:
    project = config.project(project_name)
    plan = load_plan(project.plan_path)
    if plan.project != project_name:
        raise PlanError(f"{project.plan_path}: project: expected {project_name!r}, got {plan.project!r}")
    today = today or date.today()
    warnings: list[str] = []
    specs: dict[str, TaskSpec] = {}
    for path in sorted(project.tasks_dir.glob("*.md")):
        try:
            parsed = parse_task(path)
        except TaskSpecError as exc:
            warnings.append(str(exc))
            continue
        if parsed.project != project_name:
            warnings.append(f"{path}: project {parsed.project!r} does not match {project_name!r}; skipped")
            continue
        if parsed.id in specs:
            warnings.append(f"{path}: duplicate spec id {parsed.id!r}; skipped")
            continue
        specs[parsed.id] = parsed
    records = {r.id: r for r in TaskStore(config.server.data_dir).list()
               if r.meta["project"] == project_name}
    items = {item.id: item for item in plan.items}
    ids = specs.keys() | records.keys() | items.keys()
    states = {task_id: records[task_id].state.value if task_id in records else "planned" for task_id in ids}
    for issue in open_issues.collect(records):
        target = issue.note.target
        if not issue.closure and target is not None and target not in ids:
            warnings.append(f"{issue.note.source}: open issue refers to unknown task {target}")
    tasks: list[TaskProgress] = []
    for task_id in sorted(ids):
        spec, record, item = specs.get(task_id), records.get(task_id), items.get(task_id)
        title = (spec.title if spec else None) or (record.meta.get("title") if record else None)
        title = title or (item.title if item else None) or task_id
        try:
            milestone = open_issues.milestone_for(item, record, spec)
        except TaskSpecError as exc:
            # Older records can have metadata and events without a saved task.md.
            if not isinstance(exc.__cause__, FileNotFoundError):
                warnings.append(str(exc))
            milestone = open_issues.milestone_for(item, None, spec)
        dependencies = list(spec.depends_on if spec else item.depends_on if item else [])
        if spec and item:
            for field in ("milestone", "depends_on"):
                planned, specified = getattr(item, field), getattr(spec, field)
                if planned and specified and planned != specified:
                    preferred = "plan" if field == "milestone" else "spec"
                    warnings.append(f"{task_id}: {field} differs between spec and plan; using {preferred}")
        for dependency in dependencies:
            if dependency not in ids:
                warnings.append(f"{task_id}: unknown dependency {dependency}")
        actual_start = actual_end = None
        if record:
            for event in record.events.read({"state", "merge"}):
                try:
                    timestamp = datetime.fromisoformat(event["ts"])
                except (KeyError, TypeError, ValueError):
                    continue
                if event.get("from") == "queued" and actual_start is None:
                    actual_start = timestamp
                if event["type"] == "merge" and event.get("migrated") and record.state == State.MERGED:
                    # Legacy approvals already had a terminal state event before the real merge.
                    actual_end = timestamp
                elif isinstance(event.get("to"), str) and event["to"] in TERMINAL and record.state in TERMINAL:
                    actual_end = timestamp
        start = item.start if item else None
        end = start + timedelta(days=item.days) if start is not None and item is not None and item.days is not None else None
        blocked = [dep for dep in dependencies if states.get(dep) != "merged"]
        state = states[task_id]
        tasks.append(TaskProgress(task_id, title, milestone, dependencies, state, spec is not None,
                                  start, end, actual_start, actual_end, blocked,
                                  state == "planned" and not blocked,
                                  end is not None and end <= today and state != "merged"))

    # Iterative DFS keeps long plans from hitting Python's recursion limit.
    graph = {task.id: task.depends_on for task in tasks}
    done: set[str] = set()
    for root in sorted(graph):
        if root in done:
            continue
        cycle_path = [root]
        active = {root: 0}
        stack = [iter(graph[root])]
        while stack:
            next_dep = next(stack[-1], None)
            if next_dep is None:
                node = cycle_path.pop()
                done.add(node)
                del active[node]
                stack.pop()
            elif next_dep in active:
                cycle = cycle_path[active[next_dep]:] + [next_dep]
                warnings.append("Dependency cycle: " + " -> ".join(cycle))
            elif next_dep in graph and next_dep not in done:
                active[next_dep] = len(cycle_path)
                cycle_path.append(next_dep)
                stack.append(iter(graph[next_dep]))
    order = {m.id: index for index, m in enumerate(plan.milestones)}
    tasks.sort(key=lambda task: (order.get(task.milestone or "", len(order)),
                                 task.planned_start is None, task.planned_start or date.max, task.id))
    return ProjectProgress(project_name, plan.milestones, tasks, warnings)
