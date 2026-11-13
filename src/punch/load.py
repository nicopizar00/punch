"""The load a k6 run applies: one executor and its parameters.

Standard-library only. A load is an executor name plus the parameters that
executor accepts. This module parses and validates them, reads them from the
`PUNCH_LOAD*` environment variables, writes them back, and builds the k6
scenario object. A TypeScript twin (`loadOptions`) must produce the same
scenario for every case in `src/tests/support/load-cases.json`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Mapping, Union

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

_BROWSER_OPTIONS = {"browser": {"type": "chromium"}}


@dataclass(frozen=True)
class Parameters:
    """An executor and the values given for it; unset keys are absent."""

    executor: str
    values: Mapping[str, Any]


def parse_duration(text: str) -> Fraction:
    """Seconds in a k6 duration string such as `5m`, `1h30m`, or `500ms`."""
    if not _DURATION.fullmatch(text):
        raise ValueError(f"invalid duration {text!r}")
    seconds = sum(
        (Fraction(number) * _UNIT_SECONDS[unit] for number, unit in _DURATION_GROUP.findall(text)),
        Fraction(0),
    )
    if seconds <= 0:
        raise ValueError(f"invalid duration {text!r}")
    return seconds


def _count(text: str, minimum: int, flag: str) -> int:
    if not _COUNT.fullmatch(text):
        raise LoadError(f"{flag} must be a whole number, got {text!r}")
    number = int(text)
    if number < minimum:
        raise LoadError(f"{flag} must be at least {minimum}, got {number}")
    return number


def _duration(text: str, flag: str) -> str:
    try:
        parse_duration(text)
    except ValueError:
        raise LoadError(f"{flag} must be a positive duration such as 30s or 1m, got {text!r}")
    return text


def _stages(text: str, flag: str) -> tuple[Stage, ...]:
    stages: list[Stage] = []
    for item in text.split(","):
        duration, separator, target = item.strip().partition(":")
        if not separator:
            raise LoadError(f"{flag} must be <duration>:<target> pairs such as 30s:5, got {text!r}")
        stages.append((_duration(duration.strip(), flag), _count(target.strip(), 0, flag)))
    return tuple(stages)


def parse_value(key: str, text: str) -> int | str | tuple[Stage, ...]:
    """Check and convert the text of one parameter."""
    value = _BY_KEY[key]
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


QUICK = Parameters("shared-iterations", {"vus": 1, "iterations": 5, "maxDuration": "5m"})
DEFAULT = Parameters("per-vu-iterations", {"vus": 1, "iterations": 1, "maxDuration": "10m"})
