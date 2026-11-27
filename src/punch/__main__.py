"""punch CLI entry point.

Python orchestration with pinned PyYAML for job loading. Owns control
flow; delegates execution to Docker Compose. Writes a single evidence file at
reports/state/punch-run.json so automation can confirm a run happened without
parsing k6 output. Install the pinned requirements before invoking Punch.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from punch.data_plan import (
    DataPlan,
    PickerUnavailable,
    PlanStop,
    plan_data,
    switch_hint,
)
from punch.load import Load, LoadError, add_load_arguments, load_evidence, load_from_arguments

REPO_ROOT = Path(__file__).resolve().parents[2]
REPORTS_DIR = REPO_ROOT / "reports"
STATE_DIR = REPORTS_DIR / "state"
LOGS_DIR = REPORTS_DIR / "logs"
SERVICE_LOG_NAMES = ("gateway-api", "catalog-api", "orders-api", "postgres")

BUNDLED_JOB_DIR = REPO_ROOT / "jobs" / "k6"
BUNDLED_JOBS = {
    "smoke": BUNDLED_JOB_DIR / "smoke.yaml",
    "gate": BUNDLED_JOB_DIR / "gate.yaml",
    "journey": BUNDLED_JOB_DIR / "journey.yaml",
    "bff-checkout-journey": BUNDLED_JOB_DIR / "bff-checkout-journey.yaml",
}


def _ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


def _stream(cmd: list[str], log_path: Path | None = None) -> int:
    """Run a subprocess streaming stdout+stderr to terminal and optional log."""
    print(f"$ {' '.join(cmd)}", flush=True)
    log_fh = log_path.open("w", encoding="utf-8") if log_path else None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            if log_fh:
                log_fh.write(line)
        return proc.wait()
    finally:
        if log_fh:
            log_fh.close()


def _write_evidence(record: dict) -> None:
    _ensure_dirs()
    path = STATE_DIR / "punch-run.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(f"[punch] evidence written: {path.relative_to(REPO_ROOT)}", flush=True)


def cmd_doctor(_args: argparse.Namespace) -> int:
    checks: list[tuple[str, bool, str]] = []

    docker = shutil.which("docker")
    checks.append(("docker on PATH", docker is not None, docker or "missing"))

    compose_ok = False
    compose_version = ""
    if docker:
        try:
            out = subprocess.run(
                [docker, "compose", "version"],
                capture_output=True,
                text=True,
                check=False,
            )
            compose_ok = out.returncode == 0
            compose_version = (
                (out.stdout or out.stderr).strip().splitlines()[0]
                if out.stdout or out.stderr
                else ""
            )
        except OSError as e:
            compose_version = str(e)
    checks.append(("docker compose available", compose_ok, compose_version))

    compose_file = REPO_ROOT / "docker-compose.yml"
    checks.append(("docker-compose.yml present", compose_file.is_file(), str(compose_file)))

    py_ok = sys.version_info >= (3, 10)
    checks.append(("python >= 3.10", py_ok, sys.version.split()[0]))

    try:
        import yaml

        yaml_ok = True
        yaml_detail = getattr(yaml, "__version__", "available")
    except ModuleNotFoundError:
        yaml_ok = False
        yaml_detail = "missing"
    checks.append(("PyYAML available", yaml_ok, yaml_detail))

    job_ok = False
    job_detail = "PyYAML missing"
    if yaml_ok:
        try:
            from punch.job import JobError, load_job

            for path in BUNDLED_JOBS.values():
                load_job(path)
            job_ok = True
            job_detail = f"{len(BUNDLED_JOBS)} validated"
        except (ImportError, JobError) as error:
            job_detail = str(error)
    checks.append(("bundled jobs valid", job_ok, job_detail))

    for name, ok, detail in checks:
        mark = "OK  " if ok else "FAIL"
        print(f"  [{mark}] {name}: {detail}")

    return 0 if all(ok for _, ok, _ in checks) else 1


def _diagnose_target_connectivity() -> None:
    """Attempt a best-effort TCP connect to TARGET_BASE_URL to help diagnosis.

    This runs on the host (not inside the container) and is only advisory; it
    does not change orchestration behavior but helps the operator understand
    why a containerized k6 run might fail to reach a host-provided service.
    """
    target = os.environ.get("TARGET_BASE_URL")
    if not target:
        return
    try:
        p = urlparse(target)
        host = p.hostname
        port = p.port or (443 if p.scheme == "https" else 80)
        print(f"[punch] diagnosing TARGET_BASE_URL reachability: {host}:{port}", flush=True)
        try:
            with socket.create_connection((host, port), timeout=2):
                print(f"[punch] host reachable: {host}:{port}", flush=True)
        except OSError as e:
            print(f"[punch] host NOT reachable from host: {host}:{port} ({e})", flush=True)
    except Exception as e:
        print(f"[punch] could not parse TARGET_BASE_URL '{target}': {e}", flush=True)


def _collect_service_logs() -> None:
    for svc in SERVICE_LOG_NAMES:
        log = LOGS_DIR / f"{svc}.log"
        try:
            with log.open("w", encoding="utf-8") as fh:
                subprocess.run(
                    ["docker", "compose", "logs", svc],
                    cwd=REPO_ROOT,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    check=False,
                )
        except OSError as e:
            print(f"[punch] could not collect logs for {svc}: {e}", flush=True)


def _load_selected_jobs(selector: str):
    from punch.job import JobError, load_job

    paths = (
        list(BUNDLED_JOBS.values())
        if selector == "all"
        else [BUNDLED_JOBS.get(selector, Path(selector))]
    )
    jobs = []
    for path in paths:
        if not path.is_file():
            raise JobError(f"job file does not exist: {path}")
        jobs.append(load_job(path))
    return jobs


def _effective_exit_code(result) -> int:
    if result.passed:
        return result.child_exit_code or 0
    return result.child_exit_code or 1


def _evidence_result(
    job,
    result,
    *,
    skipped: bool = False,
    switched_from: tuple[str, ...] = (),
    data_sources: dict[str, str] | None = None,
    sizing: dict | None = None,
    load: Load | None = None,
) -> dict:
    return {
        "test": job.name,
        "job": str(job.source_path.relative_to(job.working_directory)),
        "exitCode": _effective_exit_code(result),
        "childExitCode": result.child_exit_code,
        "passed": result.passed,
        "failure": result.failure,
        "datasets": [
            {
                "dataset": dataset.dataset,
                "path": str(dataset.path.relative_to(job.working_directory)),
                "recordCount": dataset.record_count,
                "published": dataset.published,
            }
            for dataset in result.datasets
        ],
        **({"skipped": True} if skipped else {}),
        **({"switchedFrom": list(switched_from)} if switched_from else {}),
        **({"dataSources": data_sources} if data_sources else {}),
        **({"sizing": sizing} if sizing else {}),
        **({"load": load_evidence(load)} if load is not None else {}),
        **({"config": _evidence_path(job, load.config)} if load and load.config else {}),
    }


def _evidence_path(job, path: Path) -> str:
    try:
        return str(path.resolve().relative_to(job.working_directory))
    except ValueError:
        return str(path.resolve())


def cmd_run(args: argparse.Namespace) -> int:
    from punch.catalog import CatalogError, load_catalog
    from punch.execution import (
        ExecutionResult,
        confirm_delete_consumed,
        data_row_count,
        data_sources,
        execute_job,
        paths_collide,
        required_data_paths,
        resolve_data_args,
        used_data_paths,
        validate_produce,
    )
    from punch.job import JobError
    from punch.sizing import (
        SizingError,
        dataset_shortfall_warnings,
        input_warnings,
        next_hint,
        shortfall,
        size_producer,
        sizing_evidence,
        summary_lines,
    )

    started = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    if args.selector == "all" and (args.produce or args.data or args.size_for):
        print(
            "[punch] --produce, --data, and --size-for apply to one selected job, not 'all'",
            file=sys.stderr,
            flush=True,
        )
        return 1
    try:
        jobs = _load_selected_jobs(args.selector)
    except JobError as error:
        print(f"[punch] {error}", file=sys.stderr, flush=True)
        return 1

    results: list[dict] = []
    runnable = []
    for job in jobs:
        missing = [name for name in job.required_environment if not os.environ.get(name)]
        if args.selector == "all" and missing:
            failure = f"missing required environment: {', '.join(missing)}"
            print(f"[punch] SKIP {job.name}: {failure}", flush=True)
            results.append(
                _evidence_result(
                    job,
                    ExecutionResult(job.name, (), None, True, failure),
                    skipped=True,
                )
            )
            continue
        runnable.append(job)

    produce_args, data_args = list(args.produce), list(args.data)
    size_for: str | None = args.size_for
    plan: DataPlan | None = None
    stopped_rc = 0
    if args.selector != "all" and len(runnable) == 1 and not args.no_input and sys.stdin.isatty():
        from punch.menu import choose

        selected = runnable[0]
        try:
            catalog = load_catalog(selected.source_path.parent)
            overrides, preset = resolve_data_args(selected, data_args)
        except (CatalogError, ValueError):
            pass  # reported by the per-job loop below
        else:
            try:
                outcome = plan_data(
                    selected, catalog, overrides, preset, choose=choose, environment=os.environ
                )
            except PickerUnavailable:
                print(
                    "[punch] no interactive terminal for pickers; using automatic data sources",
                    flush=True,
                )
                outcome = None
            if outcome is None:
                pass
            elif isinstance(outcome, PlanStop):
                print(f"[punch] {outcome.reason}", file=sys.stderr, flush=True)
                results.append(
                    _evidence_result(
                        selected, ExecutionResult(selected.name, (), None, False, outcome.reason)
                    )
                )
                runnable, stopped_rc = [], 1
            else:
                plan = outcome
                if plan.switched_from:
                    ignored = [
                        flag
                        for flag, given in (
                            ("--produce", produce_args),
                            ("--data", data_args),
                            ("--size-for", size_for),
                        )
                        if given
                    ]
                    if ignored:
                        print(
                            f"[punch] ignoring {'/'.join(ignored)} for {selected.name}", flush=True
                        )
                    produce_args, data_args, size_for = list(plan.produce), [], None
                    jobs = runnable = [plan.job]
    switched_from = plan.switched_from if plan is not None else ()
    sizing_plan = None
    if size_for is not None and runnable:
        sized_job = runnable[0]
        try:
            catalog = load_catalog(sized_job.source_path.parent)
            # The load flags describe the target's load here; the producer runs sized.
            target_load = load_from_arguments(args, catalog.jobs.get(size_for, sized_job))
            sizing_plan = size_producer(sized_job, size_for, catalog, target_load)
        except (CatalogError, SizingError, JobError, LoadError) as error:
            print(f"[punch] {error}", file=sys.stderr, flush=True)
            results.append(
                _evidence_result(
                    sized_job,
                    ExecutionResult(sized_job.name, (), None, False, str(error)),
                )
            )
            runnable, stopped_rc = [], 1
        else:
            produce_args = list(dict.fromkeys([*produce_args, *sizing_plan.datasets]))

    protected_paths = [STATE_DIR / "punch-run.json"]
    protected_paths.extend(LOGS_DIR / f"k6-{job.name}.log" for job in runnable)
    if args.collect_logs:
        protected_paths.extend(LOGS_DIR / f"{service}.log" for service in SERVICE_LOG_NAMES)

    # A dataset aliasing a run artifact would be clobbered (or clobber it)
    # mid-run; refuse before any Docker call or evidence write.
    for job in runnable:
        if job.data is None:
            continue
        try:
            produce = validate_produce(job, produce_args)
        except ValueError:
            continue  # reported per job below
        for dataset in produce:
            destination = job.data.host_path(dataset)
            if any(paths_collide(destination, path) for path in protected_paths):
                print(
                    f"[punch] data output collides with another run artifact: {destination}",
                    file=sys.stderr,
                    flush=True,
                )
                return 1

    _ensure_dirs()

    overall_rc = 0
    for job in runnable:
        try:
            catalog = load_catalog(job.source_path.parent)
            produce = validate_produce(job, produce_args)
            overrides, preset = resolve_data_args(job, data_args)
        except (CatalogError, ValueError) as error:
            print(f"[punch] {error}", file=sys.stderr, flush=True)
            results.append(
                _evidence_result(
                    job,
                    ExecutionResult(job.name, (), None, False, str(error)),
                    switched_from=switched_from,
                )
            )
            overall_rc = overall_rc or 1
            if not args.keep_going:
                break
            continue
        choices = plan.optional_choices if plan is not None else preset
        try:
            load = sizing_plan.load if sizing_plan is not None else load_from_arguments(args, job)
        except LoadError as error:
            print(f"[punch] {error}", file=sys.stderr, flush=True)
            results.append(
                _evidence_result(
                    job,
                    ExecutionResult(job.name, (), None, False, str(error)),
                    switched_from=switched_from,
                )
            )
            overall_rc = overall_rc or 1
            if not args.keep_going:
                break
            continue
        if sizing_plan is not None:
            for line in summary_lines(sizing_plan):
                print(line, flush=True)
            row_counts = {
                dataset: data_row_count(path)
                for dataset, path in used_data_paths(job, overrides, choices).items()
            }
            for line in input_warnings(sizing_plan, row_counts):
                print(line, flush=True)
        else:
            # Absent or empty datasets fail the preflight inside execute_job instead.
            row_counts = {
                dataset: data_row_count(path)
                for dataset, path in required_data_paths(job, overrides).items()
            }
            existing = {dataset: rows for dataset, rows in row_counts.items() if rows > 0}
            for line in dataset_shortfall_warnings(job, load, existing):
                print(line, flush=True)

        result = execute_job(
            job,
            environment=os.environ,
            produce=produce,
            data_overrides=overrides,
            optional_choices=choices,
            producers_of=catalog.producers_of,
            log_path=LOGS_DIR / f"k6-{job.name}.log",
            load=load,
        )
        produced = {
            dataset.dataset: dataset.record_count
            for dataset in result.datasets
            if dataset.published
        }
        results.append(
            _evidence_result(
                job,
                result,
                switched_from=switched_from,
                data_sources=data_sources(job, overrides, choices),
                sizing=sizing_evidence(sizing_plan, produced) if sizing_plan is not None else None,
                load=load,
            )
        )
        if result.passed and switched_from:
            print(switch_hint(plan, catalog), flush=True)
        if result.passed and sizing_plan is not None:
            for line in shortfall(sizing_plan, produced):
                print(line, flush=True)
            print(next_hint(sizing_plan, produced), flush=True)
        if result.child_exit_code is not None:
            confirm_delete_consumed(
                used_data_paths(job, overrides, choices), stdin=sys.stdin, stdout=sys.stdout
            )
        effective_exit_code = _effective_exit_code(result)
        if not result.passed and overall_rc == 0:
            overall_rc = effective_exit_code
        if not result.passed and not args.keep_going:
            break

    if args.collect_logs:
        _collect_service_logs()

    overall_rc = overall_rc or stopped_rc
    _write_evidence(
        {
            "command": "run",
            "tests": [job.name for job in jobs],
            "results": results,
            "exitCode": overall_rc,
            "passed": overall_rc == 0,
            "startedAt": started,
            "durationSeconds": round(time.monotonic() - t0, 2),
        }
    )
    return overall_rc


def cmd_menu(args: argparse.Namespace) -> int:
    from punch.menu import run_menu

    jobs_dir = Path(args.jobs_dir) if args.jobs_dir else BUNDLED_JOB_DIR
    return run_menu(jobs_dir, state_dir=STATE_DIR)


def cmd_clean(_args: argparse.Namespace) -> int:
    return _stream(["docker", "compose", "down", "--volumes", "--remove-orphans"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="punch",
        description="Local orchestrator for the k6-ts-docker performance gate.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check host prerequisites (docker, compose, python).")

    run_p = sub.add_parser("run", help="Run a bundled k6 job, all jobs, or a YAML path.")
    run_p.add_argument("selector", help="Bundled job name, 'all', or a job YAML path.")
    run_p.add_argument(
        "--keep-going",
        action="store_true",
        help="With 'all', continue subsequent tests after a failure.",
    )
    run_p.add_argument(
        "--collect-logs",
        action="store_true",
        help="After the run, dump service logs to reports/logs/.",
    )
    run_p.add_argument(
        "--produce",
        action="append",
        default=[],
        metavar="DATASET",
        help="Write a declared dataset (repeatable, or 'all'). Without it no data file is written.",
    )
    run_p.add_argument(
        "--data",
        action="append",
        default=[],
        metavar="DATASET=PATH",
        help="Read a dataset from PATH (beneath spec.data.directory), or DATASET=default for an optional dataset's built-in data.",
    )
    run_p.add_argument(
        "--no-input", action="store_true", help="Never open the data-source or producer pickers."
    )
    add_load_arguments(run_p)
    run_p.add_argument(
        "--size-for",
        metavar="TARGET",
        default=None,
        help="Size this producer run for TARGET: rows from TARGET's load plus its margin; "
        "implies --produce for the datasets it feeds TARGET. The load flags describe "
        "TARGET's load; with no flag it is TARGET's default.",
    )

    menu_p = sub.add_parser("menu", help="Interactively pick and run a k6 job from a directory.")
    menu_p.add_argument(
        "jobs_dir",
        nargs="?",
        default=None,
        help="Directory of job YAML files (default: Punch's own bundled jobs/k6).",
    )

    sub.add_parser("clean", help="Tear down compose stack and volumes.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    dispatch = {
        "doctor": cmd_doctor,
        "run": cmd_run,
        "menu": cmd_menu,
        "clean": cmd_clean,
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
