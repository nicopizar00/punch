"""The load a k6 run applies: one executor and its parameters.

Standard-library only. A load is an executor name plus the parameters that
executor accepts. This module parses and validates them, reads them from the
`PUNCH_LOAD*` environment variables, writes them back, and builds the k6
scenario object. A TypeScript twin (`loadOptions`) must produce the same
scenario for every case in `src/tests/support/load-cases.json`.
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Mapping, Union

from punch.job import JobError, K6Job, read_k6_config

EXECUTORS = (
    "shared-iterations",
    "per-vu-iterations",
    "constant-vus",
    "ramping-vus",
    "constant-arrival-rate",
    "ramping-arrival-rate",
)

ENV_PREFIX = "PUNCH_LOAD_"
EXECUTOR_ENV = "PUNCH_LOAD_EXECUTOR"

# [0-9] and not \d: \d also matches non-ASCII digits, which the twin would not.
_DURATION = re.compile(r"(?:[0-9]+(?:\.[0-9]+)?(?:ms|s|m|h))+")
_DURATION_GROUP = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h)")
_COUNT = re.compile(r"[0-9]+")
_UNIT_SECONDS = {
    "ms": Fraction(1, 1000),
    "s": Fraction(1),
    "m": Fraction(60),
    "h": Fraction(3600),
}


class LoadError(ValueError):
    """Why a load cannot be used."""


Stage = tuple[str, int]


@dataclass(frozen=True)
class Value:
    """One load parameter: its k6 key, environment variable, and value kind."""

    key: str
    env: str
    kind: str  # "count", "duration", or "stages"
    minimum: int = 0

    @property
    def flag(self) -> str:
        return "--" + self.env[len(ENV_PREFIX) :].lower().replace("_", "-")


VALUES = (
    Value("vus", "PUNCH_LOAD_VUS", "count", 1),
    Value("iterations", "PUNCH_LOAD_ITERATIONS", "count", 1),
    Value("maxDuration", "PUNCH_LOAD_MAX_DURATION", "duration"),
    Value("duration", "PUNCH_LOAD_DURATION", "duration"),
    Value("startVUs", "PUNCH_LOAD_START_VUS", "count", 0),
    Value("stages", "PUNCH_LOAD_STAGES", "stages"),
    Value("rate", "PUNCH_LOAD_RATE", "count", 1),
    Value("startRate", "PUNCH_LOAD_START_RATE", "count", 0),
    Value("timeUnit", "PUNCH_LOAD_TIME_UNIT", "duration"),
    Value("preAllocatedVUs", "PUNCH_LOAD_PRE_ALLOCATED_VUS", "count", 1),
    Value("maxVUs", "PUNCH_LOAD_MAX_VUS", "count", 1),
)
_BY_KEY = {value.key: value for value in VALUES}
_BY_ENV = {value.env: value for value in VALUES}

EXECUTOR_KEYS: dict[str, tuple[str, ...]] = {
    "shared-iterations": ("vus", "iterations", "maxDuration"),
    "per-vu-iterations": ("vus", "iterations", "maxDuration"),
    "constant-vus": ("vus", "duration"),
    "ramping-vus": ("startVUs", "stages"),
    "constant-arrival-rate": ("duration", "rate", "timeUnit", "preAllocatedVUs", "maxVUs"),
    "ramping-arrival-rate": ("stages", "startRate", "timeUnit", "preAllocatedVUs", "maxVUs"),
}

REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "shared-iterations": (),
    "per-vu-iterations": (),
    "constant-vus": ("duration",),
    "ramping-vus": ("stages",),
    "constant-arrival-rate": ("duration", "rate", "preAllocatedVUs"),
    "ramping-arrival-rate": ("stages", "preAllocatedVUs"),
}

# What k6 applies to a key left unset. An unset maxVUs equals preAllocatedVUs.
K6_DEFAULTS: dict[str, Union[int, str]] = {
    "vus": 1,
    "iterations": 1,
    "maxDuration": "10m",
    "startVUs": 1,
    "startRate": 0,
    "timeUnit": "1s",
}

# Executors whose `duration` k6 requires to be at least 1s.
_AT_LEAST_ONE_SECOND = ("constant-vus", "constant-arrival-rate")

_BROWSER_OPTIONS = {"browser": {"type": "chromium"}}


@dataclass(frozen=True)
class Parameters:
    """An executor and the values given for it; unset keys are absent."""

    executor: str
    values: Mapping[str, Any]


def parse_duration(text: str, *, allow_zero: bool = False) -> Fraction:
    """Seconds in a k6 duration string such as `5m`, `1h30m`, or `500ms`.

    Zero is invalid unless `allow_zero`: only a stage may last `0s`.
    """
    if not _DURATION.fullmatch(text):
        raise ValueError(f"invalid duration {text!r}")
    seconds = sum(
        (Fraction(number) * _UNIT_SECONDS[unit] for number, unit in _DURATION_GROUP.findall(text)),
        Fraction(0),
    )
    if seconds == 0 and not allow_zero:
        raise ValueError(f"invalid duration {text!r}")
    return seconds


def _count(text: str, minimum: int, flag: str) -> int:
    if not _COUNT.fullmatch(text):
        raise LoadError(f"{flag} must be a whole number, got {text!r}")
    number = int(text)
    if number < minimum:
        raise LoadError(f"{flag} must be at least {minimum}, got {number}")
    return number


def _duration(text: str, flag: str, *, allow_zero: bool = False) -> str:
    try:
        parse_duration(text, allow_zero=allow_zero)
    except ValueError:
        expected = (
            "a duration such as 0s or 30s"
            if allow_zero
            else "a positive duration such as 30s or 1m"
        )
        raise LoadError(f"{flag} must be {expected}, got {text!r}")
    return text


def _stages(text: str, flag: str) -> tuple[Stage, ...]:
    stages: list[Stage] = []
    for item in text.split(","):
        duration, separator, target = item.strip().partition(":")
        if not separator:
            raise LoadError(f"{flag} must be <duration>:<target> pairs such as 30s:5, got {text!r}")
        stages.append(
            (_duration(duration.strip(), flag, allow_zero=True), _count(target.strip(), 0, flag))
        )
    return tuple(stages)


def _known(key: str) -> Value:
    if key not in _BY_KEY:
        flags = ", ".join(value.flag for value in VALUES)
        raise LoadError(f"unknown load parameter {key!r}; the flags are {flags}")
    return _BY_KEY[key]


def parse_value(key: str, text: str) -> int | str | tuple[Stage, ...]:
    """Check and convert the text of one parameter."""
    value = _known(key)
    if value.kind == "count":
        return _count(text, value.minimum, value.flag)
    if value.kind == "duration":
        return _duration(text, value.flag)
    return _stages(text, value.flag)


def _accepted(executor: str) -> str:
    return ", ".join(_BY_KEY[key].flag for key in EXECUTOR_KEYS[executor])


def parse_parameters(executor: str, raw: Mapping[str, str]) -> Parameters:
    """Validate raw text values (keyed by k6 key) against `executor`."""
    if executor not in EXECUTORS:
        raise LoadError(f"unknown executor {executor!r}; choose one of {', '.join(EXECUTORS)}")
    accepted = EXECUTOR_KEYS[executor]
    for key in raw:
        if key not in _BY_KEY:
            raise LoadError(
                f"unknown load parameter {key!r} for {executor}; it accepts {_accepted(executor)}"
            )
        if key not in accepted:
            raise LoadError(
                f"{_BY_KEY[key].flag} does not apply to {executor}; it accepts {_accepted(executor)}"
            )
    for key in REQUIRED_KEYS[executor]:
        if key not in raw:
            raise LoadError(
                f"{executor} requires {_BY_KEY[key].flag}; it accepts {_accepted(executor)}"
            )
    values = {key: parse_value(key, raw[key]) for key in accepted if key in raw}
    if "maxVUs" in values and values["maxVUs"] < values["preAllocatedVUs"]:
        raise LoadError(
            f"{_BY_KEY['maxVUs'].flag} must be at least {_BY_KEY['preAllocatedVUs'].flag}, "
            f"got {values['maxVUs']} below {values['preAllocatedVUs']}"
        )
    # k6 refuses these only after Docker starts (k6 v2.3.0, `k6 inspect`).
    if executor == "shared-iterations":
        iterations = values.get("iterations", K6_DEFAULTS["iterations"])
        vus = values.get("vus", K6_DEFAULTS["vus"])
        if iterations < vus:
            raise LoadError(
                f"{_BY_KEY['iterations'].flag} must be at least {_BY_KEY['vus'].flag} "
                f"for {executor}, got {iterations} below {vus}"
            )
    if executor in _AT_LEAST_ONE_SECOND and parse_duration(values["duration"]) < 1:
        raise LoadError(
            f"{_BY_KEY['duration'].flag} must be at least 1s for {executor}, "
            f"got {values['duration']!r}"
        )
    return Parameters(executor, values)


def parameters_from_environment(environ: Mapping[str, str]) -> Parameters | None:
    """The parameters `PUNCH_LOAD=parameters` selects, or None for default or config."""
    mode = environ.get("PUNCH_LOAD")
    if mode is None or mode == "config":
        return None
    if mode != "parameters":
        raise LoadError(f"PUNCH_LOAD must be parameters or config, got {mode!r}")
    for name in environ:
        if name.startswith(ENV_PREFIX) and name != EXECUTOR_ENV and name not in _BY_ENV:
            raise LoadError(f"unknown load variable {name}")
    executor = environ.get(EXECUTOR_ENV)
    if executor is None:
        raise LoadError(f"PUNCH_LOAD=parameters requires {EXECUTOR_ENV}")
    raw = {value.key: environ[value.env] for value in VALUES if value.env in environ}
    return parse_parameters(executor, raw)


def _text(value: Any) -> str:
    if isinstance(value, tuple):
        return ",".join(f"{duration}:{target}" for duration, target in value)
    return str(value)


def environment_variables(parameters: Parameters) -> dict[str, str]:
    """The `PUNCH_LOAD*` variables that select `parameters`."""
    variables = {"PUNCH_LOAD": "parameters", EXECUTOR_ENV: parameters.executor}
    for key, value in parameters.values.items():
        variables[_BY_KEY[key].env] = _text(value)
    return variables


def scenario(parameters: Parameters, *, browser: bool = False) -> dict[str, Any]:
    """The k6 scenario: the executor, the given values, and optionally the browser option."""
    built: dict[str, Any] = {"executor": parameters.executor}
    for key in EXECUTOR_KEYS[parameters.executor]:
        if key not in parameters.values:
            continue
        value = parameters.values[key]
        if key == "stages":
            value = [{"duration": duration, "target": target} for duration, target in value]
        built[key] = value
    if browser:
        built["options"] = {"browser": dict(_BROWSER_OPTIONS["browser"])}
    return built


def _whole(source: Mapping[str, Any], key: str, default: int | None = None) -> int:
    value = source.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise LoadError(f"{key} must be a whole number")
    return value


def _stages_peak(stages: Any, start: int) -> int:
    if not isinstance(stages, list) or not stages:
        raise LoadError("stages must be a non-empty list")
    if not all(isinstance(stage, dict) for stage in stages):
        raise LoadError("each stage must be an object")
    return max([start, *(_whole(stage, "target") for stage in stages)])


def _scenario_peak(name: str, config: Any) -> int:
    if not isinstance(config, dict):
        raise LoadError(f"scenario {name} must be an object")
    executor = config.get("executor")
    if executor in ("shared-iterations", "per-vu-iterations", "constant-vus"):
        return _whole(config, "vus", 1)
    if executor == "ramping-vus":
        return _stages_peak(config.get("stages"), _whole(config, "startVUs", 1))
    if executor in ("constant-arrival-rate", "ramping-arrival-rate"):
        return _whole(config, "maxVUs" if "maxVUs" in config else "preAllocatedVUs")
    raise LoadError(f"scenario {name} uses executor {executor!r}")


def peak_vus(config: Mapping[str, Any]) -> int:
    """The most VUs `config` can run at once; scenarios count as if concurrent."""
    scenarios = config.get("scenarios")
    if scenarios is not None:
        if not isinstance(scenarios, dict) or not scenarios:
            raise LoadError("scenarios must be a non-empty object")
        return sum(_scenario_peak(name, entry) for name, entry in scenarios.items())
    if "stages" in config:
        return _stages_peak(config["stages"], _whole(config, "vus", 1))
    return _whole(config, "vus", 1)


def _json_text(key: str, value: Any) -> str:
    """The text form of a JSON value, so Task 2's parsers validate it."""
    kind = _known(key).kind
    if kind == "count" and isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if kind == "duration" and isinstance(value, str):
        return value
    if kind == "stages" and isinstance(value, list):
        parts = []
        for stage in value:
            if not isinstance(stage, dict) or not isinstance(stage.get("target"), int):
                raise LoadError(f"each stage must be {{duration, target}}, got {stage!r}")
            if isinstance(stage["target"], bool) or not isinstance(stage.get("duration"), str):
                raise LoadError(f"each stage must be {{duration, target}}, got {stage!r}")
            parts.append(f"{stage['duration']}:{stage['target']}")
        return ",".join(parts)
    raise LoadError(f"{key} has an unusable value {value!r}")


def _from_keys(executor: str, source: Mapping[str, Any], renames: Mapping[str, str]) -> Parameters:
    raw = {}
    for key, value in source.items():
        target = renames.get(key, key)
        if target in EXECUTOR_KEYS[executor]:
            raw[target] = _json_text(target, value)
    return parse_parameters(executor, raw)


def parameters_from_config(config: Mapping[str, Any]) -> Parameters:
    """The load a k6 options object describes: one scenario, or k6's shortcut keys."""
    scenarios = config.get("scenarios")
    if scenarios is not None:
        if not isinstance(scenarios, dict) or len(scenarios) != 1:
            count = len(scenarios) if isinstance(scenarios, dict) else 0
            raise LoadError(f"a load takes exactly one scenario, got {count} scenarios")
        (entry,) = scenarios.values()
        if not isinstance(entry, dict):
            raise LoadError("the scenario must be an object")
        executor = entry.get("executor")
        if executor not in EXECUTORS:
            raise LoadError(f"unknown executor {executor!r}; choose one of {', '.join(EXECUTORS)}")
        return _from_keys(executor, entry, {})
    if "stages" in config:
        return _from_keys("ramping-vus", config, {"vus": "startVUs"})
    if "iterations" in config:
        return _from_keys("shared-iterations", config, {"duration": "maxDuration"})
    if "duration" in config:
        return _from_keys("constant-vus", config, {})
    return DEFAULT


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _stage_text(stages: tuple[Stage, ...]) -> str:
    return ", ".join(f"{duration}:{target}" for duration, target in stages)


def describe(parameters: Parameters) -> str:
    """A one-line summary of the load, with k6's defaults filled in."""
    values = {**K6_DEFAULTS, **parameters.values}
    executor = parameters.executor
    if executor == "shared-iterations":
        what = (
            f"{_plural(values['iterations'], 'iteration')} shared by "
            f"{_plural(values['vus'], 'VU')} (max {values['maxDuration']})"
        )
    elif executor == "per-vu-iterations":
        what = (
            f"{_plural(values['iterations'], 'iteration')} on each of "
            f"{_plural(values['vus'], 'VU')} (max {values['maxDuration']})"
        )
    elif executor == "constant-vus":
        what = f"{_plural(values['vus'], 'VU')} for {values['duration']}"
    elif executor == "ramping-vus":
        what = f"from {_plural(values['startVUs'], 'VU')} through {_stage_text(values['stages'])}"
    else:
        maximum = values.get("maxVUs", values["preAllocatedVUs"])
        sizing = f"(pre {values['preAllocatedVUs']}, max {_plural(maximum, 'VU')})"
        if executor == "constant-arrival-rate":
            rate = _plural(values["rate"], "iteration")
            what = f"{rate}/{values['timeUnit']} for {values['duration']}"
        else:
            what = (
                f"from {_plural(values['startRate'], 'iteration')}/{values['timeUnit']} "
                f"through {_stage_text(values['stages'])}"
            )
        what = f"{what} {sizing}"
    return f"{executor}: {what}"


QUICK = Parameters("shared-iterations", {"vus": 1, "iterations": 5, "maxDuration": "5m"})
DEFAULT = Parameters("per-vu-iterations", {"vus": 1, "iterations": 1, "maxDuration": "10m"})


NAMED_LOADS = ("default", "quick", "baseline")


@dataclass(frozen=True)
class Load:
    """A chosen load: a named shape, explicit parameters, or a k6 options JSON."""

    name: str  # one of NAMED_LOADS, "parameters", or "config"
    parameters: Parameters | None = None
    config: Path | None = None

    @property
    def source(self) -> str:
        if self.name == "default":
            return "default"
        if self.name in ("quick", "parameters"):
            return "parameters"
        return "config"


DEFAULT_LOAD = Load("default", DEFAULT)
QUICK_LOAD = Load("quick", QUICK)


def config_load(path: Path) -> Load:
    try:
        read_k6_config(path)
    except JobError as error:
        raise LoadError(str(error)) from error
    return Load("config", config=Path(path).resolve())


def baseline_load(job: K6Job) -> Load:
    if job.k6_baseline is None:
        raise LoadError("this job has no baseline; set spec.k6.baseline to use --baseline")
    return Load("baseline", config=config_load(job.k6_baseline).config)


def parameters_load(parameters: Parameters) -> Load:
    return Load("parameters", parameters)


def named_load(name: str, job: K6Job) -> Load:
    if name == "default":
        return DEFAULT_LOAD
    if name == "quick":
        return QUICK_LOAD
    if name == "baseline":
        return baseline_load(job)
    raise LoadError(f"unknown load {name!r}; choose one of {', '.join(NAMED_LOADS)}")


def load_parameters(load: Load) -> Parameters:
    if load.parameters is not None:
        return load.parameters
    assert load.config is not None
    try:
        return parameters_from_config(read_k6_config(load.config))
    except JobError as error:
        raise LoadError(str(error)) from error


def load_environment(load: Load) -> dict[str, str]:
    if load.source == "default":
        return {}
    if load.source == "parameters":
        return environment_variables(load_parameters(load))
    return {"PUNCH_LOAD": "config"}


def load_summary(load: Load) -> str:
    label = load.name if load.config is None else f"{load.name} {load.config.name}"
    try:
        return f"{label}: {describe(load_parameters(load))}"
    except LoadError:
        if load.config is None:
            raise
        return label


def load_flags(load: Load) -> list[str]:
    if load.name == "default":
        return []
    if load.name == "quick":
        return ["--quick"]
    if load.name == "baseline":
        return ["--baseline"]
    if load.name == "config":
        return ["--config", str(load.config)]
    parameters = load_parameters(load)
    flags = ["--executor", parameters.executor]
    for value in VALUES:
        if value.key in parameters.values:
            flags += [value.flag, _text(parameters.values[value.key])]
    return flags


def load_evidence(load: Load) -> dict[str, Any]:
    return {"name": load.name, "source": load.source, "summary": load_summary(load)}


def check_reserved(options_dir: Path) -> None:
    for name in NAMED_LOADS:
        if (options_dir / f"{name}.json").exists():
            raise LoadError(
                f"{options_dir / f'{name}.json'} uses the reserved load name {name}.json; "
                "rename the file"
            )


def discover_presets(options_dir: Path) -> list[Path]:
    if not options_dir.is_dir():
        return []
    check_reserved(options_dir)
    return sorted(options_dir.glob("*.json")) + sorted((options_dir / "custom").glob("*.json"))


def resolve_config(value: str, options_dir: Path | None) -> Path:
    candidates = [f"the file {value}"]
    if Path(value).is_file():
        return Path(value)
    if options_dir is not None:
        beneath = options_dir / value
        candidates.append(f"{beneath}")
        if beneath.is_file() and beneath.resolve().is_relative_to(options_dir.resolve()):
            return beneath
        suffixed = options_dir / f"{value}.json"
        candidates.append(f"{suffixed}")
        if suffixed.is_file() and suffixed.resolve().is_relative_to(options_dir.resolve()):
            return suffixed
    raise LoadError(f"no load config {value!r}; looked for {', '.join(candidates)}")


def add_load_arguments(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--quick", action="store_true", help="the quick load")
    group.add_argument("--baseline", action="store_true", help="the job's baseline load")
    group.add_argument("--config", metavar="VALUE", help="a named load, preset, or k6 options JSON")
    group.add_argument("--executor", metavar="NAME", choices=EXECUTORS, help="a parameters load")
    for value in VALUES:
        parser.add_argument(value.flag, default=None, help=f"{value.key} for --executor")


def _dest(flag: str) -> str:
    return flag[2:].replace("-", "_")


def load_from_arguments(
    args: argparse.Namespace, job: K6Job, options_dir: Path | None = None
) -> Load:
    given = {
        value.key: getattr(args, _dest(value.flag))
        for value in VALUES
        if getattr(args, _dest(value.flag), None) is not None
    }
    if args.executor is None and given:
        flags = ", ".join(_BY_KEY[key].flag for key in given)
        raise LoadError(f"{flags} requires --executor")
    if args.quick:
        return QUICK_LOAD
    if args.baseline:
        return baseline_load(job)
    if args.config is not None:
        if options_dir is not None:
            check_reserved(options_dir)
        if args.config in NAMED_LOADS:
            return named_load(args.config, job)
        return config_load(resolve_config(args.config, options_dir))
    if args.executor is not None:
        return parameters_load(parse_parameters(args.executor, given))
    return DEFAULT_LOAD


APPLIED_MISMATCH = "the script did not apply the load parameters"


def applied_load_failure(summary_path: Path, parameters: Parameters) -> str | None:
    """Why the summary does not prove the script applied `parameters`, or None if it does."""
    try:
        document = json.loads(summary_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return f"{APPLIED_MISMATCH}: cannot read {summary_path}: {error}"
    record = document.get("punchLoad") if isinstance(document, dict) else None
    if not isinstance(record, dict):
        return f"{APPLIED_MISMATCH}: {summary_path} has no punchLoad record"
    if record.get("source") != "parameters":
        return f"{APPLIED_MISMATCH}: the script reported source {record.get('source')!r}"
    reported = record.get("scenario")
    if not isinstance(reported, dict):
        return f"{APPLIED_MISMATCH}: the punchLoad record has no scenario"
    applied = {key: value for key, value in reported.items() if key != "options"}
    expected = scenario(parameters)
    if applied != expected:
        return f"{APPLIED_MISMATCH}: the script applied {applied}, expected {expected}"
    return None
