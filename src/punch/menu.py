"""Interactive picker for k6 job YAML files.

Generic over any directory of `punch/v1` `K6Job` YAMLs — a consumer
repo's own jobs directory, or Punch's own bundled `jobs/k6/`.
Reuses the same `punch.execution` machinery `punch run` uses; this is a
picker on top of it, not a replacement.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from rich.cells import cell_len, set_cell_size
from simple_term_menu import TerminalMenu

from punch.catalog import CatalogError, JobCatalog, load_catalog
from punch.data_plan import Choice, PickerUnavailable, PlanStop, plan_data, switch_hint
from punch.execution import (
    ExecutionResult,
    build_compose_run_command,
    confirm_delete_consumed,
    confirm_docker_run,
    data_environment,
    data_row_count,
    execute_job,
    print_metrics,
    used_data_paths,
)
from punch.job import JobError, K6Job, load_job, read_k6_config
from punch.load import DEFAULT_LOAD, LoadError, config_load
from punch.sizing import (
    SizingError,
    SizingPlan,
    input_warnings,
    next_hint,
    shortfall,
    size_producer,
    sizing_pairs,
    summary_lines,
)
from punch.workflow import (
    AUTO,
    StepLoad,
    WorkflowPlan,
    data_label,
    first_jobs,
    next_jobs,
    plan_workflow,
    run_workflow,
    step_label,
)

# Where a sized producer's generated k6 config is written (Punch's run state).
DEFAULT_STATE_DIR = Path(__file__).resolve().parents[2] / "reports" / "state"


def discover_jobs(jobs_dir: Path) -> List[Path]:
    return sorted(jobs_dir.glob("*.yaml"))


def discover_options(options_dir: Path) -> List[Path]:
    if not options_dir.is_dir():
        return []
    return sorted(options_dir.glob("*.json"))


def _prompt(question: str, default: Optional[str] = None) -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{question}{suffix}: ").strip()
    return answer or (default or "")


class _MenuCancelled(Exception):
    """An operator left a selection menu without choosing an action."""


class _MenuUnavailable(Exception):
    """The terminal menu could not acquire a controlling terminal."""


def _select(entries: List[str], title: str, cursor_index: int = 0) -> int:
    # Compose confirmation reads sys.stdin; never let the picker read /dev/tty
    # while redirected stdin silently disables that confirmation.
    if not sys.stdin.isatty():
        raise _MenuUnavailable
    try:
        selection = TerminalMenu(entries, title=title, cursor_index=cursor_index).show()
    except (OSError, NotImplementedError) as error:
        raise _MenuUnavailable from error
    if selection is None:
        raise _MenuCancelled
    return selection


def _required_input(job: K6Job) -> str:
    if job.data is None:
        return "—"
    names = [*job.data.requires, *(f"{d}?" for d in job.data.optional)]
    return ", ".join(names) or "—"


def _generated_output(job: K6Job) -> str:
    if job.data is None or not job.data.produces:
        return "—"
    return ", ".join(product.dataset for product in job.data.produces)


def _single_line(value: str) -> str:
    return " ".join(value.split())


def _terminal_columns() -> int:
    try:
        return os.get_terminal_size(sys.stdin.fileno()).columns
    except (AttributeError, OSError, ValueError):
        return shutil.get_terminal_size().columns


def _job_menu_rows(paths: List[Path], heading: str = "Available k6 jobs") -> tuple[List[str], str]:
    headers = ("Name", "Description", "In", "Out")
    records = []
    for path in paths:
        try:
            job = load_job(path)
        except JobError as error:
            records.append((_single_line(path.stem), _single_line(f"invalid: {error}"), "—", "—"))
            continue
        records.append(
            (
                _single_line(path.stem),
                _single_line(job.description) or "—",
                _single_line(_required_input(job)),
                _single_line(_generated_output(job)),
            )
        )

    desired_widths = [
        max(cell_len(header), *(cell_len(record[index]) for record in records))
        for index, header in enumerate(headers)
    ]
    separator = " │ "
    separator_width = cell_len(separator) * (len(headers) - 1)
    available_width = max(len(headers), _terminal_columns() - cell_len("> ") - separator_width)
    preferred_widths = [desired_widths[0], *(cell_len(header) for header in headers[1:])]
    widths = (
        preferred_widths.copy() if sum(preferred_widths) <= available_width else [1] * len(headers)
    )
    remaining_width = available_width - sum(widths)

    while remaining_width > 0:
        grew = False
        for index in range(len(widths)):
            if widths[index] < desired_widths[index]:
                widths[index] += 1
                remaining_width -= 1
                grew = True
                if remaining_width == 0:
                    break
        if not grew:
            break

    def format_row(values: tuple[str, str, str, str]) -> str:
        cells = []
        for value, width in zip(values, widths):
            if cell_len(value) > width:
                value = "…" if width == 1 else set_cell_size(value, width - 1).rstrip() + "…"
            cells.append(set_cell_size(value, width))
        return separator.join(cells)

    title = f"{heading}\n" + format_row(headers)
    rows = [format_row(record).replace("|", r"\|") for record in records]
    return rows, title


def _choose_job(paths: List[Path]) -> Path:
    rows, title = _job_menu_rows(paths)
    return paths[_select(rows, title)]


def choose(choice: Choice) -> Optional[int]:
    """Render a Choice with the shared arrow-key menu; Esc → None; no usable terminal → PickerUnavailable."""
    try:
        return _select(list(choice.options), choice.title, cursor_index=choice.cursor)
    except _MenuCancelled:
        return None
    except _MenuUnavailable as error:
        raise PickerUnavailable from error


def _read_base_url(path: Path) -> Optional[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = data.get("baseUrl")
    return value if isinstance(value, str) and value else None


def _default_base_url(compose_service: str) -> Optional[str]:
    # Different compose services usually target different processes (e.g. a
    # browser-driven job's service points at a web app, not the same
    # backend every other service targets), so docker-host.json alone can't
    # be a correct default for all of them. A same-named
    # environment/<service>-host.json takes precedence when present; every
    # job still falls back to the single docker-host.json otherwise.
    environment_dir = Path(__file__).resolve().parents[2] / "environment"
    for path in (
        environment_dir / f"{compose_service}-host.json",
        environment_dir / "docker-host.json",
    ):
        value = _read_base_url(path)
        if value is not None:
            return value
    return None


def _choose_base_url(job: K6Job) -> Optional[str]:
    if "BASE_URL" not in job.forward_environment:
        return None
    current = os.environ.get("BASE_URL") or _default_base_url(job.compose_service)
    choice = _select([f"Current ({current or 'unset'})", "Custom URL"], "Pick a target:")
    if choice == 1:
        return _prompt("Enter BASE_URL", default=current or "")
    return current or None


def _default_config_entry(job: K6Job) -> str:
    if job.k6_baseline is None:
        return "Job default (script options)"
    return f"Job default ({job.k6_baseline.stem})"


def _choose_options(
    job: K6Job, options_dir: Path, title: str = "Load an options preset:"
) -> Optional[Path]:
    """A preset to pass as `k6 run --config`; None keeps the job's spec.k6.baseline."""
    paths = discover_options(options_dir)
    if not paths:
        return None
    entries = [_default_config_entry(job)] + [path.stem for path in paths]
    choice = _select(entries, title)
    if choice == 0:
        return None
    path = paths[choice - 1]
    try:
        read_k6_config(path)
    except JobError as error:
        print(f"[punch] {error}; using the job default.", file=sys.stderr)
        return None
    return path


def _choose_target_preset(job: K6Job, target: str, catalog, paths: List[Path]) -> SizingPlan:
    entries: List[str] = []
    plans: List[Optional[SizingPlan]] = []
    for path in paths:
        try:
            plan = size_producer(job, target, catalog, config_load(path))
        except (SizingError, LoadError) as error:
            entries.append(f"{path.stem}  (not estimable: {error})")
            plans.append(None)
        else:
            entries.append(path.stem)
            plans.append(plan)
    # The cursor starts on the target's own default config when it is a preset.
    baseline = catalog.jobs[target].k6_baseline
    cursor = next((index for index, path in enumerate(paths) if path.resolve() == baseline), 0)
    while True:
        cursor = _select(entries, f"Load options for {target}:", cursor_index=cursor)
        plan = plans[cursor]
        if plan is not None:
            return plan


def _choose_sizing(
    job: K6Job, catalog, options_dir: Path, optional_choices
) -> Optional[SizingPlan]:
    """Options mode for a producer with sized targets; None keeps today's options flow."""
    pairs = sizing_pairs(job, catalog)
    paths = discover_options(options_dir)
    if not pairs or not paths:
        return None
    if _select(["Options as usual", "Size for a target job"], "Load options:") == 0:
        return None
    datasets_by_target: dict = {}
    for dataset, target in pairs:
        datasets_by_target.setdefault(target, []).append(dataset)
    quoted = {
        target: ", ".join(f'"{dataset}"' for dataset in datasets)
        for target, datasets in datasets_by_target.items()
    }
    targets = list(datasets_by_target)
    if len(targets) == 1:
        target = targets[0]
        print(f"[punch] sizing for {target} ({quoted[target]})")
    else:
        target = targets[
            _select([f"{quoted[name]} for {name}" for name in targets], "Size for which target?")
        ]
    plan = _choose_target_preset(job, target, catalog, paths)
    for line in summary_lines(plan):
        print(line)
    row_counts = {
        dataset: data_row_count(path)
        for dataset, path in used_data_paths(job, {}, optional_choices).items()
    }
    for line in input_warnings(plan, row_counts):
        print(line)
    return plan


def _choose_produce(job: K6Job, sized: Optional[SizingPlan] = None) -> tuple[str, ...]:
    if job.data is None:
        return ()
    chosen = []
    for product in job.data.produces:
        if sized is not None and product.dataset in sized.datasets:
            print(f'[punch] writing "{product.dataset}" (sized for {sized.target.name})')
            chosen.append(product.dataset)
            continue
        answer = _prompt(
            f'Write "{product.dataset}" data for {", ".join(product.targets)}? (y/N)',
            default="n",
        )
        if answer.lower().startswith("y"):
            chosen.append(product.dataset)
    return tuple(chosen)


def _report(job: K6Job, result: ExecutionResult) -> int:
    if result.passed:
        print(f"[punch] {job.name} completed.")
        return result.child_exit_code or 0
    if result.child_exit_code:
        print(f"[punch] {job.name} failed (exit code {result.child_exit_code}).", file=sys.stderr)
        return result.child_exit_code
    print(f"[punch] {job.name} failed: {result.failure}", file=sys.stderr)
    return 1


def _choose_top_level_action() -> int:
    return _select(["Run job", "Run workflow", "Monitoring setup"], "[punch] Punch orchestrator.")


def _monitoring_setup() -> int:
    print("[punch] monitoring setup: not implemented yet.")
    return 0


def run_menu(
    jobs_dir: Path,
    options_dir: Optional[Path] = None,
    state_dir: Path = DEFAULT_STATE_DIR,
) -> int:
    try:
        action = _choose_top_level_action()
        if action == 1:
            return _run_workflow_menu(jobs_dir, options_dir, state_dir)
        if action == 2:
            return _monitoring_setup()
        return _run_job_menu(jobs_dir, options_dir, state_dir)
    except _MenuCancelled:
        print("[punch] menu canceled.")
        return 0
    except _MenuUnavailable:
        print("[punch] interactive menu requires a terminal.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[punch] job interrupted.", file=sys.stderr)
        return 130


def _run_job_menu(jobs_dir: Path, options_dir: Optional[Path], state_dir: Path) -> int:
    resolved_options_dir = options_dir if options_dir is not None else jobs_dir.parent / "options"
    paths = discover_jobs(jobs_dir)
    if not paths:
        print(f"[punch] no job YAMLs found under {jobs_dir}")
        return 1

    print()
    selected = _choose_job(paths)
    try:
        job = load_job(selected)
        catalog = load_catalog(jobs_dir)
    except (JobError, CatalogError) as error:
        print(f"[punch] could not load job {selected.stem}: {error}", file=sys.stderr)
        return 1

    try:
        outcome = plan_data(job, catalog, {}, {}, choose=choose, environment=os.environ)
    except PickerUnavailable:
        raise _MenuUnavailable from None
    if isinstance(outcome, PlanStop):
        if outcome.canceled:
            raise _MenuCancelled
        print(f"[punch] {outcome.reason}", file=sys.stderr)
        return 1
    plan = outcome
    job, choices = plan.job, plan.optional_choices

    base_url = _choose_base_url(job)
    sized = _choose_sizing(job, catalog, resolved_options_dir, choices)
    config = _choose_options(job, resolved_options_dir) if sized is None else None
    produce = _choose_produce(job, sized)

    environment = dict(os.environ)
    if base_url is not None:
        environment["BASE_URL"] = base_url

    if sized is not None:
        load = sized.load
    elif config is not None:
        load = config_load(config)
    elif job.k6_baseline is not None:
        load = config_load(job.k6_baseline)
    else:
        load = DEFAULT_LOAD
    command = build_compose_run_command(
        job, environment, data_env=data_environment(job, {}, choices), load=load
    )
    docker_run_confirmed = confirm_docker_run(
        command, assume_yes=False, stdin=sys.stdin, stdout=sys.stdout
    )

    print()
    result = execute_job(
        job,
        environment=environment,
        produce=produce,
        optional_choices=choices,
        producers_of=catalog.producers_of,
        docker_run_confirmed=docker_run_confirmed,
        load=load,
    )
    rc = _report(job, result)
    if result.child_exit_code is not None:
        confirm_delete_consumed(
            used_data_paths(job, {}, choices), stdin=sys.stdin, stdout=sys.stdout
        )
    if result.passed:
        print_metrics(job)
        if sized is not None:
            produced = {dataset.dataset: dataset.record_count for dataset in result.datasets}
            for line in shortfall(sized, produced):
                print(line)
            print(next_hint(sized, produced))
        elif plan.switched_from and plan.produce[0] in produce:
            print(switch_hint(plan, catalog))
    print()
    return rc


def _pick_workflow(catalog: JobCatalog) -> List[str]:
    """Step 1 from first_jobs, then each next step from next_jobs, until Done or
    no job can follow."""
    first = first_jobs(catalog)
    rows, title = _job_menu_rows([catalog.jobs[name].source_path for name in first], "Step 1:")
    chosen = [first[_select(rows, title)]]
    while True:
        candidates = next_jobs(chosen, catalog)
        if not candidates:
            print(
                f"[punch] no job reads what {chosen[-1]} writes; "
                f"the workflow has {len(chosen)} steps"
            )
            return chosen
        entries = [f"{name}  reads {', '.join(datasets)}" for name, datasets in candidates]
        if len(chosen) >= 2:
            entries.append(f"Done ({len(chosen)} steps)")
        choice = _select(entries, f"Step {len(chosen) + 1}, after {chosen[-1]}:")
        if choice == len(candidates):
            return chosen
        chosen.append(candidates[choice][0])


def _workflow_base_urls(plan: WorkflowPlan) -> dict[str, str]:
    """BASE_URL per compose service, resolved as Run job resolves it, without a prompt."""
    urls: dict[str, str] = {}
    for step in plan.steps:
        service = step.job.compose_service
        if "BASE_URL" not in step.job.forward_environment or service in urls:
            continue
        url = os.environ.get("BASE_URL") or _default_base_url(service)
        if url is not None:
            urls[service] = url
    return urls


def _print_plan(plan: WorkflowPlan, base_urls: dict[str, str]) -> None:
    width = max(len(step.name) for step in plan.steps)
    print()
    print("Punch workflow plan")
    for step in plan.steps:
        print(
            f"  step {step.number}  {step.name:<{width}}  {step_label(step)}  "
            f"({data_label(step)})"
        )
    for service, url in base_urls.items():
        print(f"  BASE_URL  {service}: {url}")
    for warning in plan.warnings:
        print(f"[punch] warning: {warning}")


def _run_workflow_menu(jobs_dir: Path, options_dir: Optional[Path], state_dir: Path) -> int:
    resolved_options_dir = options_dir if options_dir is not None else jobs_dir.parent / "options"
    try:
        catalog = load_catalog(jobs_dir)
    except CatalogError as error:
        print(f"[punch] could not load the jobs in {jobs_dir}: {error}", file=sys.stderr)
        return 1
    if not first_jobs(catalog):
        print(f"[punch] no job in {jobs_dir} writes data another job reads")
        return 1

    print()
    jobs = _pick_workflow(catalog)
    last = catalog.jobs[jobs[-1]]
    picked = _choose_options(
        last, resolved_options_dir, f"Load options for {last.name} (last step):"
    )
    answer = _prompt("Data sizing (each earlier step is sized for the next)? (Y/n)", default="y")
    sizing = not answer.lower().startswith("n")
    # Task 11 rewrites this menu: a path becomes a config load, None the job baseline.
    last_load: StepLoad = (
        config_load(picked)
        if picked is not None
        else "baseline"
        if last.k6_baseline is not None
        else "default"  # a job without a baseline would be a plan error
    )
    earlier: StepLoad = AUTO if sizing else last_load
    loads: List[StepLoad] = [*([earlier] * (len(jobs) - 1)), last_load]
    plan = plan_workflow(jobs, loads, catalog)
    if plan.errors:
        for error in plan.errors:
            print(f"[punch] {error}", file=sys.stderr)
        return 1
    base_urls = _workflow_base_urls(plan)
    _print_plan(plan, base_urls)
    answer = _prompt(f"Run these {len(plan.steps)} steps? (y/N)", default="n")
    if not answer.lower().startswith("y"):
        print("[punch] workflow not run.")
        return 0
    print()
    return run_workflow(
        plan, catalog, environment=os.environ, base_urls=base_urls, state_dir=state_dir
    )
