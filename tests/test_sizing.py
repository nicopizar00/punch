from __future__ import annotations

import json
import sys
import unittest
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from punch.catalog import load_catalog
from punch.load import (
    DEFAULT_LOAD,
    config_load,
    parameters_load,
    parse_duration,
    parse_parameters,
    scenario,
)
from punch.sizing import (
    SizingError,
    dataset_shortfall_warnings,
    input_warnings,
    is_sizable_producer,
    next_hint,
    rows_for,
    rows_needed,
    shortfall,
    size_producer,
    sizing_evidence,
    sizing_pairs,
    summary_lines,
    written_rows_warning,
)

PRODUCER_SIZING = {"iterationSeconds": 1, "maxSeconds": 270}
TARGET_SIZING = {"iterationSeconds": 2, "margin": 0.15}


def iterations(count: int, vus: int = 1):
    return parameters_load(
        parse_parameters(
            "shared-iterations", {"vus": str(vus), "iterations": str(count), "maxDuration": "5m"}
        )
    )


def constant(vus: int, duration: str):
    return parameters_load(
        parse_parameters("constant-vus", {"vus": str(vus), "duration": duration})
    )


def job_yaml(
    name: str,
    *,
    produces: dict[str, list[str]] | None = None,
    requires: list[str] | None = None,
    sizing: dict | None = None,
    config: str | None = None,
    summary: bool = True,
) -> str:
    lines = [
        "apiVersion: punch/v1",
        "kind: K6Job",
        "metadata:",
        f"  name: {name}",
        "spec:",
        "  workingDirectory: .",
        "  compose:",
        "    file: docker-compose.yml",
        "    service: k6",
        "  k6:",
        f"    script: /scripts/{name}.js",
    ]
    if config is not None:
        lines.append(f"    baseline: {config}")
    if summary:
        lines += ["  outputs:", "    summary:", "      path: summary.json"]
    lines += ["  data:", "    directory: data", "    mountedAt: /scripts/data"]
    if produces:
        lines.append("    produces:")
        for dataset, targets in produces.items():
            lines += [
                f"      - dataset: {dataset}",
                "        columns: [id]",
                f"        targets: [{', '.join(targets)}]",
            ]
    if requires:
        lines.append(f"    requires: [{', '.join(requires)}]")
    if sizing is not None:
        lines.append("  sizing:" if sizing else "  sizing: {}")
        lines += [f"    {key}: {value}" for key, value in sizing.items()]
    return "\n".join(lines) + "\n"


class SizingCase(unittest.TestCase):
    """producer → carts → consumer; both sized."""

    def setUp(self) -> None:
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / "docker-compose.yml").touch()
        self.write_producer()
        self.write_consumer()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write(self, name: str, **kwargs) -> None:
        (self.root / f"{name}.yaml").write_text(job_yaml(name, **kwargs), encoding="utf-8")

    def write_config(self, name: str, config: dict) -> str:
        (self.root / f"{name}.json").write_text(json.dumps(config), encoding="utf-8")
        return f"{name}.json"

    def write_producer(
        self,
        *,
        sizing=PRODUCER_SIZING,
        targets=("consumer",),
        config: str | None = None,
        summary: bool = True,
    ) -> None:
        self.write(
            "producer",
            produces={"carts": list(targets)},
            sizing=sizing,
            config=config,
            summary=summary,
        )

    def write_consumer(self, *, sizing=TARGET_SIZING, name="consumer") -> None:
        self.write(name, requires=["carts"], sizing=sizing)

    def size(self, config, target="consumer", **kwargs):
        catalog = load_catalog(self.root)
        return size_producer(catalog.jobs["producer"], target, catalog, config, **kwargs)

    def assertNotEstimable(self, message: str, config, target="consumer") -> None:
        with self.assertRaisesRegex(SizingError, message):
            self.size(config, target)


class ParseDurationTests(unittest.TestCase):
    def test_parses_k6_durations(self) -> None:
        cases = {
            "5m": 300,
            "1h30m": 5400,
            "90s": 90,
            "1m30s": 90,
            "1.5m": 90,
            "500ms": Fraction(1, 2),
        }
        for text, seconds in cases.items():
            with self.subTest(text=text):
                self.assertEqual(parse_duration(text), seconds)

    def test_rejects_other_strings(self) -> None:
        for text in ("", "5", "5x", "m", "0s", "5m ", "-5m", "5 m"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_duration(text)

    def test_zero_only_when_allowed(self) -> None:
        self.assertEqual(parse_duration("0s", allow_zero=True), 0)
        self.assertEqual(parse_duration("0m0s", allow_zero=True), 0)
        with self.assertRaises(ValueError):
            parse_duration("0x", allow_zero=True)


class SizingMathTests(SizingCase):
    def test_iterations_shape_is_rows_needed(self) -> None:
        plan = self.size(iterations(50))
        self.assertEqual(plan.datasets, ("carts",))
        self.assertEqual((plan.rows_needed, plan.iterations, plan.vus), (50, 58, 1))
        self.assertEqual(plan.margin, 0.15)
        self.assertEqual(plan.estimated_seconds, 58.0)

    def test_per_vu_iterations_multiply(self) -> None:
        load = parameters_load(
            parse_parameters("per-vu-iterations", {"vus": "2", "iterations": "3"})
        )
        self.assertEqual(self.size(load).rows_needed, 6)

    def test_duration_shape_uses_target_pace(self) -> None:
        plan = self.size(constant(5, "5m"))
        # ceil(5 × 300 / 2) = 750; ceil(750 × 1.15) = 863; ceil(863 × 1 / 270) = 4
        self.assertEqual((plan.rows_needed, plan.iterations, plan.vus), (750, 863, 4))
        self.assertEqual(plan.estimated_seconds, 215.75)

    def test_ceilings_use_exact_decimals(self) -> None:
        self.write_consumer(sizing={"margin": 0.1})
        # 20 × 1.1 is 22.000000000000004 in binary floats
        self.assertEqual(self.size(iterations(20)).iterations, 22)

    def test_vus_never_exceed_iterations(self) -> None:
        self.write_producer(sizing={"iterationSeconds": 600, "maxSeconds": 270})
        self.write_consumer(sizing={"margin": 0})
        plan = self.size(iterations(2))
        self.assertEqual((plan.iterations, plan.vus), (2, 2))
        self.assertEqual(plan.estimated_seconds, 600.0)

    def test_duration_needs_target_pace(self) -> None:
        self.write_consumer(sizing={"margin": 0.15})
        self.assertNotEstimable("consumer declares no sizing.iterationSeconds", constant(5, "5m"))
        self.assertEqual(self.size(iterations(5)).rows_needed, 5)

    def test_unreadable_config_load_is_a_reason_not_a_crash(self) -> None:
        path = self.root / "two.json"
        path.write_text(json.dumps({"scenarios": {"a": {}, "b": {}}}), encoding="utf-8")
        self.assertNotEstimable("exactly one scenario", config_load(path))

    def test_rows_needed_ignores_unrelated_options(self) -> None:
        target = load_catalog(self.root).jobs["consumer"]
        config = {
            "scenarios": {"s": {"executor": "shared-iterations", "iterations": 7}},
            "thresholds": {"checks": ["rate>0.9"]},
            "tags": {"x": "y"},
        }
        path = self.write_config("with-options", config)
        self.assertEqual(rows_needed(target, config_load(self.root / path)), 7)

    def test_default_load_needs_one_row(self) -> None:
        self.assertEqual(self.size(DEFAULT_LOAD).rows_needed, 1)

    def test_target_load_is_carried(self) -> None:
        self.assertEqual(self.size(iterations(5)).target_load.name, "parameters")


class SizingEligibilityTests(SizingCase):
    def test_producer_needs_pace_and_budget(self) -> None:
        catalog = load_catalog(self.root)
        self.assertTrue(is_sizable_producer(catalog.jobs["producer"]))
        for sizing in ({"iterationSeconds": 1}, {"maxSeconds": 270}, None):
            with self.subTest(sizing=str(sizing)):
                self.write_producer(sizing=sizing)
                self.assertNotEstimable(
                    "producer is not a sizable producer: needs sizing.iterationSeconds, "
                    "sizing.maxSeconds, and outputs.summary",
                    iterations(5),
                )

    def test_unknown_and_unsized_targets(self) -> None:
        self.assertNotEstimable("producer does not produce data for nope", iterations(5), "nope")
        self.write_consumer(sizing=None)
        self.assertNotEstimable("consumer declares no spec.sizing", iterations(5))

    def test_sizing_pairs_skip_unsized_targets(self) -> None:
        self.write_producer(targets=("consumer", "other"))
        self.write_consumer(name="other", sizing=None)
        catalog = load_catalog(self.root)
        self.assertEqual(sizing_pairs(catalog.jobs["producer"], catalog), (("carts", "consumer"),))
        self.assertEqual(sizing_pairs(catalog.jobs["consumer"], catalog), ())

    def test_non_sizable_producer_has_no_pairs(self) -> None:
        self.write_producer(sizing=None)
        catalog = load_catalog(self.root)
        self.assertEqual(sizing_pairs(catalog.jobs["producer"], catalog), ())

    def test_producer_without_a_summary_is_not_sizable(self) -> None:
        # A sized producer is a load-parameters run, which needs outputs.summary.
        self.write_producer(summary=False)
        catalog = load_catalog(self.root)
        self.assertFalse(is_sizable_producer(catalog.jobs["producer"]))
        self.assertEqual(sizing_pairs(catalog.jobs["producer"], catalog), ())


class RowsForTests(SizingCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_consumer(sizing={"iterationSeconds": 1.1, "margin": 0.15})
        self.target = load_catalog(self.root).jobs["consumer"]

    def test_rows_per_executor(self) -> None:
        cases = [
            (parse_parameters("shared-iterations", {"iterations": "7"}), 7),
            (parse_parameters("per-vu-iterations", {"vus": "2", "iterations": "10"}), 20),
            (parse_parameters("constant-vus", {"vus": "5", "duration": "1m"}), 273),
            (
                parse_parameters("ramping-vus", {"startVUs": "0", "stages": "30s:5,2m:5,30s:0"}),
                682,
            ),
            (
                parse_parameters(
                    "constant-arrival-rate",
                    {"rate": "1", "duration": "2m", "preAllocatedVUs": "2"},
                ),
                120,
            ),
            (
                parse_parameters(
                    "ramping-arrival-rate", {"stages": "1m:10", "preAllocatedVUs": "5"}
                ),
                300,
            ),
        ]
        for parameters, rows in cases:
            with self.subTest(executor=parameters.executor):
                self.assertEqual(rows_for(self.target, parameters), rows)

    def test_zero_length_stage_adds_no_rows(self) -> None:
        # startVUs defaults to 1: the 0s stage jumps to 5 with no area; 5 × 30 / 1.1 = 137
        ramping = parse_parameters("ramping-vus", {"stages": "0s:5,30s:5"})
        self.assertEqual(rows_for(self.target, ramping), 137)
        arrival = parse_parameters(
            "ramping-arrival-rate", {"stages": "0s:10,1m:10", "preAllocatedVUs": "5"}
        )
        self.assertEqual(rows_for(self.target, arrival), 600)
        only_zero = parse_parameters("ramping-vus", {"stages": "0s:5"})
        self.assertEqual(rows_for(self.target, only_zero), 0)

    def test_duration_loads_need_iteration_seconds(self) -> None:
        self.write_consumer(sizing={"margin": 0.15})
        target = load_catalog(self.root).jobs["consumer"]
        for parameters in (
            parse_parameters("constant-vus", {"vus": "5", "duration": "1m"}),
            parse_parameters("ramping-vus", {"stages": "1m:5"}),
        ):
            with self.subTest(executor=parameters.executor):
                with self.assertRaisesRegex(SizingError, "sizing.iterationSeconds"):
                    rows_for(target, parameters)
        arrival = parse_parameters(
            "constant-arrival-rate", {"rate": "1", "duration": "2m", "preAllocatedVUs": "2"}
        )
        self.assertEqual(rows_for(target, arrival), 120)

    def test_sized_producer_runs_shared_iterations_with_max_seconds_plus_30(self) -> None:
        self.write_producer(sizing={"iterationSeconds": 1, "maxSeconds": 270})
        arrival = parse_parameters(
            "constant-arrival-rate", {"rate": "1", "duration": "2m", "preAllocatedVUs": "2"}
        )
        plan = self.size(parameters_load(arrival))
        self.assertEqual((plan.rows_needed, plan.iterations), (120, 138))
        self.assertEqual(
            scenario(plan.parameters),
            {
                "executor": "shared-iterations",
                "vus": plan.vus,
                "iterations": 138,
                "maxDuration": "300s",
            },
        )
        self.assertEqual(plan.load.source, "parameters")

    def test_written_rows_warning_names_both_counts(self) -> None:
        catalog = load_catalog(self.root)
        producer = catalog.jobs["producer"]
        written = iterations(10)
        warning = written_rows_warning(producer, written, self.target, iterations(120))
        self.assertEqual(
            warning,
            "[punch] warning: producer (parameters) writes 10 rows "
            "but consumer (parameters) reads 120 rows",
        )

    def test_written_rows_warning_is_silent_when_enough_or_uncountable(self) -> None:
        producer = load_catalog(self.root).jobs["producer"]
        self.assertIsNone(
            written_rows_warning(producer, iterations(120), self.target, iterations(120))
        )
        self.write_consumer(sizing={"margin": 0.15})
        bare = load_catalog(self.root).jobs["consumer"]
        self.assertIsNone(written_rows_warning(producer, iterations(1), bare, constant(5, "1m")))
        self.assertIsNone(written_rows_warning(producer, DEFAULT_LOAD, bare, iterations(1)))

    def test_dataset_shortfall_warnings_name_the_dataset_and_the_load(self) -> None:
        self.assertEqual(
            dataset_shortfall_warnings(self.target, iterations(120), {"carts": 5, "users": 1}),
            [
                '[punch] warning: consumer reads "carts" (5 rows) but its parameters load '
                "reads up to 120; rows repeat",
                '[punch] warning: consumer reads "users" (1 row) but its parameters load '
                "reads up to 120; rows repeat",
            ],
        )

    def test_dataset_shortfall_warnings_are_silent_when_enough_or_uncountable(self) -> None:
        self.assertEqual(dataset_shortfall_warnings(self.target, iterations(5), {"carts": 5}), [])
        self.assertEqual(dataset_shortfall_warnings(self.target, DEFAULT_LOAD, {"carts": 1}), [])
        self.write_consumer(sizing={"margin": 0.15})
        bare = load_catalog(self.root).jobs["consumer"]
        self.assertEqual(dataset_shortfall_warnings(bare, constant(5, "1m"), {"carts": 1}), [])
        path = self.root / "two.json"
        path.write_text(json.dumps({"scenarios": {"a": {}, "b": {}}}), encoding="utf-8")
        self.assertEqual(dataset_shortfall_warnings(bare, config_load(path), {"carts": 1}), [])


class SizingTextTests(SizingCase):
    def test_summary_lines_name_the_target_load(self) -> None:
        plan = self.size(iterations(5))
        load = "parameters: shared-iterations: 5 iterations shared by 1 VU (max 5m)"
        self.assertEqual(
            summary_lines(plan),
            [
                f"[punch] sizing producer for consumer ({load})",
                f"  rows needed   : 5  ({load})",
                "  margin 15%   : 6 producer iterations",
                "  producer VUS  : 1  (~6s of 270s budget)",
            ],
        )

    def test_summary_lines_for_a_duration_load(self) -> None:
        lines = summary_lines(self.size(constant(5, "5m")))
        self.assertEqual(
            lines[0],
            "[punch] sizing producer for consumer " "(parameters: constant-vus: 5 VUs for 5m)",
        )
        self.assertEqual(lines[3], "  producer VUS  : 4  (~216s of 270s budget)")

    def test_fractional_margin_and_budget(self) -> None:
        self.write_producer(sizing={"iterationSeconds": 1, "maxSeconds": 90.5})
        self.write_consumer(sizing={"margin": 0.125})
        lines = summary_lines(self.size(iterations(8)))
        self.assertEqual(lines[2], "  margin 12.5%   : 9 producer iterations")
        self.assertEqual(lines[3], "  producer VUS  : 1  (~9s of 90.5s budget)")

    def test_budget_warning_when_one_iteration_exceeds_it(self) -> None:
        self.assertEqual(len(summary_lines(self.size(iterations(5)))), 4)
        self.write_producer(sizing={"iterationSeconds": 600, "maxSeconds": 270})
        self.assertEqual(
            summary_lines(self.size(iterations(5)))[-1],
            "[punch] warning: one producer iteration exceeds its 270s budget",
        )

    def test_input_warnings_name_small_inputs(self) -> None:
        plan = self.size(iterations(5))  # 6 producer iterations
        self.assertEqual(
            input_warnings(plan, {"carts": 5, "users": 6, "x": 1}),
            [
                '[punch] warning: producer reads "carts" (5 rows) but runs 6 iterations; rows repeat',
                '[punch] warning: producer reads "x" (1 row) but runs 6 iterations; rows repeat',
            ],
        )

    def test_shortfall_compares_against_rows_needed(self) -> None:
        plan = self.size(iterations(5))
        self.assertEqual(
            shortfall(plan, {"carts": 4}), ['[punch] warning: "carts" has 4 rows; consumer needs 5']
        )
        self.assertEqual(shortfall(plan, {"carts": 5}), [])
        self.assertEqual(
            shortfall(plan, {}), ['[punch] warning: "carts" has 0 rows; consumer needs 5']
        )

    def test_next_hint_names_target_and_shape(self) -> None:
        self.assertEqual(
            next_hint(self.size(iterations(5)), {"carts": 6}),
            "[punch] carts ready (6 rows); run consumer next with "
            "--executor shared-iterations --vus 1 --iterations 5 --max-duration 5m.",
        )
        self.assertEqual(
            next_hint(self.size(DEFAULT_LOAD), {"carts": 1}),
            "[punch] carts ready (1 row); run consumer next with the default load.",
        )

    def test_sizing_evidence(self) -> None:
        plan = self.size(iterations(5))
        self.assertEqual(
            sizing_evidence(plan, {"carts": 4}),
            {
                "target": "consumer",
                "datasets": ["carts"],
                "targetLoad": {
                    "name": "parameters",
                    "source": "parameters",
                    "summary": "parameters: shared-iterations: 5 iterations shared by 1 VU (max 5m)",
                },
                "rowsNeeded": 5,
                "margin": 0.15,
                "producerIterations": 6,
                "producerVus": 1,
                "producedRows": {"carts": 4},
                "short": True,
            },
        )
        self.assertFalse(sizing_evidence(plan, {"carts": 6})["short"])


if __name__ == "__main__":
    unittest.main()
