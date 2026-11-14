"""Size a producer run for the rows a target run reads.

Standard-library only. Pace, budget, and margin come from each job's
`spec.sizing`; producer → target links from `spec.data.produces[].targets`.
Punch reads a target's load (any single-scenario `Load`), counts the rows one
run reads or writes, and runs a sized producer as `shared-iterations`
parameters with the sized VUs and iterations.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Mapping

from punch.catalog import JobCatalog
from punch.job import K6Job
from punch.load import (
    K6_DEFAULTS,
    Load,
    LoadError,
    Parameters,
    load_evidence,
    load_flags,
    load_parameters,
    load_summary,
    parameters_load,
    parse_duration,
)


class SizingError(ValueError):
    """Why a producer cannot be sized for a target with this load."""


@dataclass(frozen=True)
class SizingPlan:
    producer: K6Job
    target: K6Job
    datasets: tuple[str, ...]
    target_load: Load
    rows_needed: int
    margin: float
    iterations: int
    vus: int
    estimated_seconds: float

    @property
    def parameters(self) -> Parameters:
        max_seconds = _exact(self.producer.sizing.max_seconds) + 30  # type: ignore[union-attr]
        return Parameters(
            "shared-iterations",
            {
                "vus": self.vus,
                "iterations": self.iterations,
                "maxDuration": f"{_decimal(max_seconds)}s",
            },
        )

    @property
    def load(self) -> Load:
        return parameters_load(self.parameters)


def _exact(value: float) -> Fraction:
    # str() first: Fraction(0.1) is the binary float, Fraction("0.1") is 1/10.
    return Fraction(str(value))


def is_sizable_producer(job: K6Job) -> bool:
    sizing = job.sizing
    return (
        sizing is not None
        and sizing.iteration_seconds is not None
        and sizing.max_seconds is not None
        # A sized producer is a load-parameters run; Punch rejects one without a summary.
        and job.summary_output is not None
    )


def sizing_pairs(producer: K6Job, catalog: JobCatalog) -> tuple[tuple[str, str], ...]:
    """(dataset, target) for every sized target of a sizable producer, in YAML order."""
    if producer.data is None or not is_sizable_producer(producer):
        return ()
    return tuple(
        (product.dataset, target)
        for product in producer.data.produces
        for target in product.targets
        if catalog.jobs[target].sizing is not None
    )


def _pace(job: K6Job) -> Fraction:
    if job.sizing is None or job.sizing.iteration_seconds is None:
        raise SizingError(f"{job.name} declares no sizing.iterationSeconds")
    return _exact(job.sizing.iteration_seconds)


def _curve_area(start: Fraction, stages: Any) -> Fraction:
    """Area under a piecewise-linear curve from `start` through each (duration, target) stage.

    A `0s` stage jumps to its target and adds no area.
    """
    area, level = Fraction(0), start
    for duration, target in stages:
        area += (level + target) / 2 * parse_duration(duration, allow_zero=True)
        level = Fraction(target)
    return area


def rows_for(job: K6Job, parameters: Parameters) -> int:
    """Rows one run of `job` with `parameters` reads or writes, one per iteration."""
    values = {**K6_DEFAULTS, **parameters.values}
    executor = parameters.executor
    if executor == "shared-iterations":
        return values["iterations"]
    if executor == "per-vu-iterations":
        return values["vus"] * values["iterations"]
    if executor == "constant-vus":
        return math.ceil(values["vus"] * parse_duration(values["duration"]) / _pace(job))
    if executor == "ramping-vus":
        return math.ceil(_curve_area(Fraction(values["startVUs"]), values["stages"]) / _pace(job))
    unit = parse_duration(values["timeUnit"])
    if executor == "constant-arrival-rate":
        return math.ceil(values["rate"] * parse_duration(values["duration"]) / unit)
    return math.ceil(_curve_area(Fraction(values["startRate"]), values["stages"]) / unit)


def rows_needed(target: K6Job, load: Load) -> int:
    """Rows one target run with `load` reads, or a SizingError reason."""
    try:
        return rows_for(target, load_parameters(load))
    except LoadError as error:
        raise SizingError(str(error)) from None


def size_producer(
    producer: K6Job, target_name: str, catalog: JobCatalog, target_load: Load
) -> SizingPlan:
    """Size `producer` for one `target_name` run with `target_load`."""
    if not is_sizable_producer(producer):
        raise SizingError(
            f"{producer.name} is not a sizable producer: needs sizing.iterationSeconds, "
            "sizing.maxSeconds, and outputs.summary"
        )
    assert producer.sizing is not None
    products = producer.data.produces if producer.data is not None else ()
    datasets = tuple(product.dataset for product in products if target_name in product.targets)
    if not datasets:
        raise SizingError(f"{producer.name} does not produce data for {target_name}")
    target = catalog.jobs[target_name]
    if target.sizing is None:
        raise SizingError(f"{target_name} declares no spec.sizing")
    needed = rows_needed(target, target_load)
    iterations = math.ceil(needed * (1 + _exact(target.sizing.margin)))
    pace = _exact(producer.sizing.iteration_seconds)
    budget = _exact(producer.sizing.max_seconds)
    vus = min(iterations, max(1, math.ceil(iterations * pace / budget)))
    return SizingPlan(
        producer=producer,
        target=target,
        datasets=datasets,
        target_load=target_load,
        rows_needed=needed,
        margin=target.sizing.margin,
        iterations=iterations,
        vus=vus,
        estimated_seconds=float(iterations * pace / vus),
    )


def written_rows_warning(
    producer: K6Job, producer_load: Load, reader: K6Job, reader_load: Load
) -> str | None:
    """A warning when `producer` under its load writes fewer rows than `reader` reads."""
    try:
        written = rows_for(producer, load_parameters(producer_load))
        needed = rows_for(reader, load_parameters(reader_load))
    except (SizingError, LoadError):
        return None
    if written >= needed:
        return None
    return (
        f"[punch] warning: {producer.name} ({producer_load.name}) writes {_rows(written)} "
        f"but {reader.name} ({reader_load.name}) reads {_rows(needed)}"
    )


def dataset_shortfall_warnings(job: K6Job, load: Load, row_counts: Mapping[str, int]) -> list[str]:
    """One warning per dataset `job` reads with fewer rows than one run with `load` reads.

    Silent when the load's rows cannot be counted.
    """
    try:
        needed = rows_for(job, load_parameters(load))
    except (SizingError, LoadError):
        return []
    return [
        f'[punch] warning: {job.name} reads "{dataset}" ({_rows(rows)}) '
        f"but its {load.name} load reads up to {needed}; rows repeat"
        for dataset, rows in row_counts.items()
        if rows < needed
    ]


def _rows(count: int) -> str:
    return f"{count} row" if count == 1 else f"{count} rows"


def _decimal(value: Fraction) -> str:
    return str(value.numerator) if value.denominator == 1 else str(float(value))


def summary_lines(plan: SizingPlan) -> list[str]:
    assert plan.producer.sizing is not None and plan.producer.sizing.max_seconds is not None
    budget = plan.producer.sizing.max_seconds
    budget_text = _decimal(_exact(budget))
    load = load_summary(plan.target_load)
    lines = [
        f"[punch] sizing {plan.producer.name} for {plan.target.name} ({load})",
        f"  rows needed   : {plan.rows_needed}  ({load})",
        f"  margin {_decimal(_exact(plan.margin) * 100)}%   : "
        f"{plan.iterations} producer iterations",
        f"  producer VUS  : {plan.vus}  "
        f"(~{math.ceil(plan.estimated_seconds)}s of {budget_text}s budget)",
    ]
    if plan.estimated_seconds > budget:
        lines.append(
            f"[punch] warning: one {plan.producer.name} iteration exceeds its "
            f"{budget_text}s budget"
        )
    return lines


def input_warnings(plan: SizingPlan, row_counts: Mapping[str, int]) -> list[str]:
    """One warning per dataset the producer reads with fewer rows than its iterations."""
    return [
        f'[punch] warning: {plan.producer.name} reads "{dataset}" ({_rows(rows)}) '
        f"but runs {plan.iterations} iterations; rows repeat"
        for dataset, rows in row_counts.items()
        if rows < plan.iterations
    ]


def shortfall(plan: SizingPlan, produced: Mapping[str, int]) -> list[str]:
    return [
        f'[punch] warning: "{dataset}" has {_rows(produced.get(dataset, 0))}; '
        f"{plan.target.name} needs {plan.rows_needed}"
        for dataset in plan.datasets
        if produced.get(dataset, 0) < plan.rows_needed
    ]


def next_hint(plan: SizingPlan, produced: Mapping[str, int]) -> str:
    ready = ", ".join(
        f"{dataset} ready ({_rows(produced.get(dataset, 0))})" for dataset in plan.datasets
    )
    flags = " ".join(load_flags(plan.target_load)) or "the default load"
    return f"[punch] {ready}; run {plan.target.name} next with {flags}."


def sizing_evidence(plan: SizingPlan, produced: Mapping[str, int]) -> dict:
    rows = {dataset: produced.get(dataset, 0) for dataset in plan.datasets}
    return {
        "target": plan.target.name,
        "datasets": list(plan.datasets),
        "targetLoad": load_evidence(plan.target_load),
        "rowsNeeded": plan.rows_needed,
        "margin": plan.margin,
        "producerIterations": plan.iterations,
        "producerVus": plan.vus,
        "producedRows": rows,
        "short": any(count < plan.rows_needed for count in rows.values()),
    }
