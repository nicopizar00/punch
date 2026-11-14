from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class JobError(ValueError):
    pass


@dataclass(frozen=True)
class DataProduct:
    dataset: str
    columns: tuple[str, ...]
    targets: tuple[str, ...]
    recommended: bool = False


@dataclass(frozen=True)
class DataSpec:
    directory: Path
    mounted_at: str
    produces: tuple[DataProduct, ...]
    requires: tuple[str, ...]
    # Datasets used when their file has rows, skipped otherwise.
    optional: tuple[str, ...] = ()

    def host_path(self, dataset: str) -> Path:
        return self.directory / f"{dataset}.csv"

    def container_path(self, dataset: str) -> str:
        return f"{self.mounted_at.rstrip('/')}/{dataset}.csv"

    def product(self, dataset: str) -> DataProduct | None:
        return next((p for p in self.produces if p.dataset == dataset), None)


def data_env_name(dataset: str) -> str:
    return f"DATA_{dataset.upper().replace('-', '_')}_CSV"


@dataclass(frozen=True)
class SummaryOutput:
    path: Path


@dataclass(frozen=True)
class Sizing:
    """`spec.sizing`: pace and budget as a sized producer, margin as a sizing target."""

    iteration_seconds: float | None = None
    max_seconds: float | None = None
    margin: float = 0.0


@dataclass(frozen=True)
class K6Job:
    source_path: Path
    name: str
    working_directory: Path
    compose_file: Path
    compose_service: str
    k6_script: str
    forward_environment: tuple[str, ...]
    required_environment: tuple[str, ...]
    data: DataSpec | None
    summary_output: SummaryOutput | None
    description: str = ""
    sizing: Sizing | None = None
    # `spec.k6.baseline`: the k6 options JSON passed as `k6 run --config` by default.
    k6_baseline: Path | None = None


ROOT_KEYS = {"apiVersion", "kind", "metadata", "spec"}
METADATA_KEYS = {"name", "description"}
SPEC_KEYS = {"workingDirectory", "compose", "k6", "environment", "outputs", "data", "sizing"}
SIZING_KEYS = {"iterationSeconds", "maxSeconds", "margin"}
COMPOSE_KEYS = {"file", "service"}
K6_KEYS = {"script", "baseline"}
ENVIRONMENT_KEYS = {"forward", "required"}
# Punch sets PUNCH_LOAD and every PUNCH_LOAD_* variable from the load; a job cannot forward them.
LOAD_ENV_PREFIX = "PUNCH_LOAD"
OUTPUT_KEYS = {"summary"}
DATA_KEYS = {"directory", "mountedAt", "produces", "requires", "optional"}
PRODUCT_KEYS = {"dataset", "columns", "targets", "recommended"}
SUMMARY_KEYS = {"path"}
NAME_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
ENV_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]*$")
COLUMN_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _resolve_beneath(base: Path, raw: str, field: str) -> Path:
    candidate = (base / raw).resolve()
    if candidate != base and base not in candidate.parents:
        raise JobError(f"{field} escapes spec.workingDirectory")
    return candidate


def read_k6_config(path: Path) -> dict[str, Any]:
    """A k6 options JSON file (`k6 run --config`): one JSON object."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise JobError(f"could not read k6 config {path}: {error}") from error
    if not isinstance(data, dict):
        raise JobError(f"k6 config {path} must be a JSON object")
    return data


def _load_yaml(text: str) -> Any:
    try:
        import yaml
    except ModuleNotFoundError as error:
        raise JobError(
            "PyYAML is required; install it with python3 -m pip install -r requirements.txt"
        ) from error

    try:
        for event in yaml.parse(text):
            if getattr(event, "anchor", None) is not None:
                raise JobError("YAML aliases and anchors are not supported")

        class StrictSafeLoader(yaml.SafeLoader):
            pass

        def construct_mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
            mapping: dict[Any, Any] = {}
            for key_node, value_node in node.value:
                key = loader.construct_object(key_node, deep=deep)
                if not isinstance(key, str):
                    raise JobError("YAML mapping keys must be strings")
                if key in mapping:
                    raise JobError(f"duplicate YAML key: {key}")
                mapping[key] = loader.construct_object(value_node, deep=deep)
            return mapping

        StrictSafeLoader.add_constructor(
            yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping
        )
        return yaml.load(text, Loader=StrictSafeLoader)
    except JobError:
        raise
    except yaml.YAMLError as error:
        raise JobError(str(error)) from error


def _mapping(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise JobError(f"{field} must be a mapping")
    if not all(isinstance(key, str) for key in value):
        raise JobError(f"{field} keys must be strings")
    return value


def _allowed_keys(value: Any, allowed: set[str], field: str) -> dict[str, Any]:
    mapping = _mapping(value, field)
    for key in mapping:
        if key not in allowed:
            raise JobError(f"unknown field {field}.{key}")
    return mapping


def _required(mapping: dict[str, Any], key: str, field: str) -> Any:
    if key not in mapping:
        raise JobError(f"{field}.{key} is required")
    return mapping[key]


def _string(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise JobError(f"{field} must be a non-empty string")
    return value


def _environment_names(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise JobError(f"{field} must be a list")
    names: list[str] = []
    for name in value:
        if not isinstance(name, str) or not ENV_PATTERN.fullmatch(name):
            raise JobError(f"{field} entries must match {ENV_PATTERN.pattern}")
        if name in names:
            raise JobError(f"{field} must not contain duplicate names")
        if name.startswith(LOAD_ENV_PREFIX):
            raise JobError(
                f"{field} must not list {name}: the {LOAD_ENV_PREFIX} variables are set by Punch "
                "from the run's load"
            )
        names.append(name)
    return tuple(names)


def _unique_names(value: Any, field: str, pattern: re.Pattern[str], kind: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise JobError(f"{field} must be a non-empty list")
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or not pattern.fullmatch(item):
            raise JobError(f"{field} entries must match {pattern.pattern}")
        if item in names:
            raise JobError(f"duplicate {kind} in {field}: {item}")
        names.append(item)
    return tuple(names)


def _dataset_list(data: dict[str, Any], key: str) -> list[str]:
    if key not in data:
        return []
    raw = data[key]
    if not isinstance(raw, list) or not raw:
        raise JobError(f"spec.data.{key} must be a non-empty list")
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not NAME_PATTERN.fullmatch(item):
            raise JobError(f"spec.data.{key} dataset must match {NAME_PATTERN.pattern}")
        if item in names:
            raise JobError(f"duplicate dataset in spec.data.{key}: {item}")
        names.append(item)
    return names


def _data_spec(value: Any, working_directory: Path) -> DataSpec:
    data = _allowed_keys(value, DATA_KEYS, "spec.data")
    directory = _resolve_beneath(
        working_directory,
        _string(_required(data, "directory", "spec.data"), "spec.data.directory"),
        "spec.data.directory",
    )
    mounted_at = _string(_required(data, "mountedAt", "spec.data"), "spec.data.mountedAt")
    if not mounted_at.startswith("/"):
        raise JobError("spec.data.mountedAt must be an absolute container path")
    if not any(key in data for key in ("produces", "requires", "optional")):
        raise JobError("spec.data must declare produces, requires, or optional")

    raw_produces = data.get("produces", [])
    if not isinstance(raw_produces, list):
        raise JobError("spec.data.produces must be a list")
    produces: list[DataProduct] = []
    for index, raw in enumerate(raw_produces):
        field = f"spec.data.produces[{index}]"
        product = _allowed_keys(raw, PRODUCT_KEYS, field)
        dataset = _string(_required(product, "dataset", field), f"{field}.dataset")
        if not NAME_PATTERN.fullmatch(dataset):
            raise JobError(f"{field}.dataset must match {NAME_PATTERN.pattern}")
        if any(existing.dataset == dataset for existing in produces):
            raise JobError(f"duplicate dataset in spec.data.produces: {dataset}")
        recommended = product.get("recommended", False)
        if not isinstance(recommended, bool):
            raise JobError(f"{field}.recommended must be a boolean")
        produces.append(
            DataProduct(
                dataset=dataset,
                columns=_unique_names(
                    _required(product, "columns", field),
                    f"{field}.columns",
                    COLUMN_PATTERN,
                    "column",
                ),
                targets=_unique_names(
                    _required(product, "targets", field), f"{field}.targets", NAME_PATTERN, "target"
                ),
                recommended=recommended,
            )
        )

    requires = _dataset_list(data, "requires")
    optional = _dataset_list(data, "optional")
    for dataset in optional:
        if dataset in requires:
            raise JobError(f"dataset {dataset} is both required and optional")

    return DataSpec(directory, mounted_at, tuple(produces), tuple(requires), tuple(optional))


def _sizing_number(sizing: dict[str, Any], key: str, *, allow_zero: bool) -> float | None:
    if key not in sizing:
        return None
    value = sizing[key]
    field = f"spec.sizing.{key}"
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise JobError(f"{field} must be a number")
    if allow_zero and value < 0:
        raise JobError(f"{field} must be 0 or greater")
    if not allow_zero and value <= 0:
        raise JobError(f"{field} must be greater than 0")
    return value


def _sizing(value: Any) -> Sizing:
    sizing = _allowed_keys(value, SIZING_KEYS, "spec.sizing")
    margin = _sizing_number(sizing, "margin", allow_zero=True)
    return Sizing(
        iteration_seconds=_sizing_number(sizing, "iterationSeconds", allow_zero=False),
        max_seconds=_sizing_number(sizing, "maxSeconds", allow_zero=False),
        margin=0.0 if margin is None else margin,
    )


def load_job(path: Path) -> K6Job:
    source_path = Path(path).resolve()
    try:
        text = source_path.read_text(encoding="utf-8")
    except OSError as error:
        raise JobError(f"could not read job file: {source_path}") from error

    root = _allowed_keys(_load_yaml(text), ROOT_KEYS, "root")
    if _required(root, "apiVersion", "root") != "punch/v1":
        raise JobError("apiVersion must be punch/v1")
    kind = _required(root, "kind", "root")
    if kind == "K6Workflow":
        raise JobError("kind K6Workflow was renamed to K6Job; change the kind line")
    if kind != "K6Job":
        raise JobError("kind must be K6Job")

    metadata = _allowed_keys(_required(root, "metadata", "root"), METADATA_KEYS, "metadata")
    name = _string(_required(metadata, "name", "metadata"), "metadata.name")
    if not NAME_PATTERN.fullmatch(name):
        raise JobError(f"metadata.name must match {NAME_PATTERN.pattern}")
    description = (
        _string(metadata["description"], "metadata.description")
        if "description" in metadata
        else ""
    )

    spec = _allowed_keys(_required(root, "spec", "root"), SPEC_KEYS, "spec")
    working_directory_raw = _string(
        _required(spec, "workingDirectory", "spec"), "spec.workingDirectory"
    )
    working_directory = (source_path.parent / working_directory_raw).resolve()
    if source_path != working_directory and working_directory not in source_path.parents:
        raise JobError("job file must be beneath spec.workingDirectory")

    compose = _allowed_keys(_required(spec, "compose", "spec"), COMPOSE_KEYS, "spec.compose")
    compose_file = _resolve_beneath(
        working_directory,
        _string(_required(compose, "file", "spec.compose"), "spec.compose.file"),
        "compose file",
    )
    if not compose_file.is_file():
        raise JobError("compose file does not exist")
    compose_service = _string(_required(compose, "service", "spec.compose"), "spec.compose.service")

    raw_k6 = _required(spec, "k6", "spec")
    if isinstance(raw_k6, dict) and "config" in raw_k6:
        raise JobError("spec.k6.config was renamed to spec.k6.baseline; rename the key")
    k6 = _allowed_keys(raw_k6, K6_KEYS, "spec.k6")
    k6_script = _string(_required(k6, "script", "spec.k6"), "spec.k6.script")
    if not k6_script.startswith("/"):
        raise JobError("spec.k6.script must be an absolute container path")
    k6_baseline = None
    if "baseline" in k6:
        k6_baseline = _resolve_beneath(
            working_directory, _string(k6["baseline"], "spec.k6.baseline"), "spec.k6.baseline"
        )
        if not k6_baseline.is_file():
            raise JobError("spec.k6.baseline does not exist")
        read_k6_config(k6_baseline)

    environment = _allowed_keys(spec.get("environment", {}), ENVIRONMENT_KEYS, "environment")
    forward_environment = _environment_names(environment.get("forward", []), "environment.forward")
    required_environment = _environment_names(
        environment.get("required", []), "environment.required"
    )
    if not set(required_environment).issubset(forward_environment):
        raise JobError("environment.required must also appear in environment.forward")

    outputs = _allowed_keys(spec.get("outputs", {}), OUTPUT_KEYS, "outputs")
    data = _data_spec(spec["data"], working_directory) if "data" in spec else None
    sizing = _sizing(spec["sizing"]) if "sizing" in spec else None

    summary_output = None
    if "summary" in outputs:
        summary = _allowed_keys(outputs["summary"], SUMMARY_KEYS, "outputs.summary")
        summary_output = SummaryOutput(
            _resolve_beneath(
                working_directory,
                _string(_required(summary, "path", "outputs.summary"), "outputs.summary.path"),
                "summary path",
            )
        )

    return K6Job(
        source_path=source_path,
        name=name,
        working_directory=working_directory,
        compose_file=compose_file,
        compose_service=compose_service,
        k6_script=k6_script,
        forward_environment=forward_environment,
        required_environment=required_environment,
        data=data,
        summary_output=summary_output,
        description=description,
        sizing=sizing,
        k6_baseline=k6_baseline,
    )
