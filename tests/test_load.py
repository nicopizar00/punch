from __future__ import annotations

import argparse
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from punch.job import load_job
from punch.load import (
    APPLIED_MISMATCH,
    DEFAULT,
    DEFAULT_LOAD,
    QUICK,
    QUICK_LOAD,
    VALUES,
    Load,
    LoadError,
    Parameters,
    add_load_arguments,
    applied_load_failure,
    baseline_load,
    config_load,
    describe,
    discover_presets,
    environment_variables,
    load_environment,
    load_evidence,
    load_flags,
    load_from_arguments,
    load_parameters,
    load_summary,
    named_load,
    parameters_from_config,
    parameters_from_environment,
    parse_parameters,
    parse_value,
    peak_vus,
    resolve_config,
    scenario,
)

CASES = json.loads(
    (Path(__file__).resolve().parents[1] / "src/tests/support/load-cases.json").read_text()
)["cases"]


class SharedCaseTests(unittest.TestCase):
    def test_every_case_matches_the_python_model(self) -> None:
        for case in CASES:
            with self.subTest(case=case["name"]):
                if case.get("error"):
                    with self.assertRaises(LoadError):
                        parameters_from_environment(case["env"])
                    continue
                parameters = parameters_from_environment(case["env"])
                if case["source"] == "config":
                    self.assertIsNone(parameters)
                    continue
                expected_source = "default" if parameters is None else "parameters"
                self.assertEqual(case["source"], expected_source)
                built = scenario(parameters or DEFAULT, browser=case.get("browser", False))
                self.assertEqual(built, case["scenario"])

    def test_parameter_cases_round_trip_through_the_environment(self) -> None:
        for case in CASES:
            if case.get("error") or case["source"] != "parameters":
                continue
            if not case.get("canonical", True):
                continue
            with self.subTest(case=case["name"]):
                parameters = parameters_from_environment(case["env"])
                self.assertEqual(environment_variables(parameters), case["env"])


class ParameterTests(unittest.TestCase):
    def test_quick_and_default_are_the_named_shapes(self) -> None:
        self.assertEqual(
            scenario(QUICK),
            {"executor": "shared-iterations", "vus": 1, "iterations": 5, "maxDuration": "5m"},
        )
        self.assertEqual(
            scenario(DEFAULT),
            {"executor": "per-vu-iterations", "vus": 1, "iterations": 1, "maxDuration": "10m"},
        )

    def test_flags_follow_the_variable_names(self) -> None:
        self.assertEqual(
            [value.flag for value in VALUES],
            [
                "--vus",
                "--iterations",
                "--max-duration",
                "--duration",
                "--start-vus",
                "--stages",
                "--rate",
                "--start-rate",
                "--time-unit",
                "--pre-allocated-vus",
                "--max-vus",
            ],
        )
        self.assertTrue(all(value.env.startswith("PUNCH_LOAD_") for value in VALUES))

    def test_errors_name_the_flag(self) -> None:
        with self.assertRaisesRegex(LoadError, "--rate"):
            parse_parameters("constant-vus", {"duration": "1m", "rate": "2"})
        with self.assertRaisesRegex(LoadError, "--duration"):
            parse_parameters("constant-vus", {})
        with self.assertRaisesRegex(LoadError, "--max-vus"):
            parse_parameters(
                "constant-arrival-rate",
                {"duration": "1m", "rate": "1", "preAllocatedVUs": "4", "maxVUs": "2"},
            )

    def test_k6_executor_rules_name_the_flags(self) -> None:
        with self.assertRaisesRegex(LoadError, "--iterations must be at least --vus.*1 below 5"):
            parse_parameters("shared-iterations", {"vus": "5"})
        for executor, raw in (
            ("constant-vus", {"duration": "500ms"}),
            ("constant-arrival-rate", {"duration": "999ms", "rate": "1", "preAllocatedVUs": "1"}),
        ):
            with self.subTest(executor=executor):
                with self.assertRaisesRegex(LoadError, "--duration must be at least 1s"):
                    parse_parameters(executor, raw)
        self.assertEqual(
            parse_parameters("constant-vus", {"duration": "1s"}).values, {"duration": "1s"}
        )

    def test_only_a_stage_may_last_zero_seconds(self) -> None:
        self.assertEqual(parse_value("stages", "0s:5,30s:5"), (("0s", 5), ("30s", 5)))
        for key in ("maxDuration", "duration", "timeUnit"):
            with self.subTest(key=key), self.assertRaisesRegex(LoadError, "positive duration"):
                parse_value(key, "0s")

    def test_parse_value_checks_one_value(self) -> None:
        self.assertEqual(parse_value("vus", "5"), 5)
        self.assertEqual(parse_value("stages", "30s:5, 1m:0"), (("30s", 5), ("1m", 0)))
        with self.assertRaisesRegex(LoadError, "--vus"):
            parse_value("vus", "0")


class ConfigTests(unittest.TestCase):
    def test_single_scenario_config_reads_as_parameters(self) -> None:
        config = {
            "scenarios": {
                "x": {
                    "executor": "constant-arrival-rate",
                    "rate": 2,
                    "timeUnit": "1s",
                    "duration": "2m",
                    "preAllocatedVUs": 4,
                    "maxVUs": 10,
                }
            }
        }
        self.assertEqual(scenario(parameters_from_config(config)), config["scenarios"]["x"])

    def test_config_ignores_keys_that_are_not_load_values(self) -> None:
        config = {
            "scenarios": {
                "default": {
                    "executor": "shared-iterations",
                    "vus": 2,
                    "iterations": 10,
                    "maxDuration": "5m",
                    "gracefulStop": "30s",
                    "tags": {"a": "b"},
                    "options": {"browser": {"type": "chromium"}},
                }
            }
        }
        self.assertEqual(
            parameters_from_config(config),
            Parameters("shared-iterations", {"vus": 2, "iterations": 10, "maxDuration": "5m"}),
        )

    def test_shortcuts_follow_k6(self) -> None:
        self.assertEqual(parameters_from_config({}), DEFAULT)
        self.assertEqual(
            parameters_from_config({"vus": 3, "iterations": 6}).executor, "shared-iterations"
        )
        self.assertEqual(
            parameters_from_config({"vus": 3, "duration": "1m"}).executor, "constant-vus"
        )
        ramp = parameters_from_config({"vus": 2, "stages": [{"duration": "30s", "target": 5}]})
        self.assertEqual((ramp.executor, ramp.values["startVUs"]), ("ramping-vus", 2))

    def test_two_scenarios_are_rejected(self) -> None:
        with self.assertRaisesRegex(LoadError, "2 scenarios"):
            parameters_from_config(
                {
                    "scenarios": {
                        "a": {"executor": "shared-iterations"},
                        "b": {"executor": "shared-iterations"},
                    }
                }
            )

    def test_invalid_scenario_values_are_load_errors(self) -> None:
        with self.assertRaises(LoadError):
            parameters_from_config({"scenarios": {"a": {"executor": "constant-vus", "vus": 0}}})

    def test_peak_vus(self) -> None:
        ramping = {"executor": "ramping-vus", "startVUs": 0}
        ramping["stages"] = [{"duration": "30s", "target": 5}]
        self.assertEqual(peak_vus({"scenarios": {"d": ramping}}), 5)
        arrival = {"executor": "constant-arrival-rate", "preAllocatedVUs": 4, "maxVUs": 10}
        self.assertEqual(peak_vus({"scenarios": {"d": arrival}}), 10)
        pair = {
            "a": {"executor": "constant-vus", "vus": 2},
            "b": {"executor": "shared-iterations", "vus": 3},
        }
        self.assertEqual(peak_vus({"scenarios": pair}), 5)
        with self.assertRaises(LoadError):
            peak_vus({"scenarios": {}})


class AppliedLoadTests(unittest.TestCase):
    def check(self, document) -> str | None:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "summary.json"
            if document is not None:
                path.write_text(json.dumps(document), encoding="utf-8")
            return applied_load_failure(path, QUICK)

    def test_extra_options_key_still_matches(self) -> None:
        record = {"source": "parameters", "scenario": scenario(QUICK, browser=True)}
        self.assertIsNone(self.check({"punchLoad": record}))

    def test_a_non_object_scenario_fails(self) -> None:
        record = {"source": "parameters", "scenario": [1]}
        self.assertIn(APPLIED_MISMATCH, self.check({"punchLoad": record}))

    def test_shared_parameter_cases_pass_their_own_record(self) -> None:
        for case in CASES:
            if case.get("error") or case["source"] != "parameters":
                continue
            with self.subTest(case=case["name"]):
                record = {"source": case["source"], "scenario": case["scenario"]}
                parameters = parameters_from_environment(case["env"])
                with TemporaryDirectory() as directory:
                    path = Path(directory) / "summary.json"
                    path.write_text(json.dumps({"punchLoad": record}), encoding="utf-8")
                    self.assertIsNone(applied_load_failure(path, parameters))

    def test_missing_file_fails(self) -> None:
        self.assertIn(APPLIED_MISMATCH, self.check(None))

    def test_absent_or_null_record_fails(self) -> None:
        self.assertIn(APPLIED_MISMATCH, self.check({}))
        self.assertIn(APPLIED_MISMATCH, self.check({"punchLoad": None}))

    def test_wrong_source_or_scenario_fails(self) -> None:
        self.assertIn(APPLIED_MISMATCH, self.check({"punchLoad": {"scenario": scenario(QUICK)}}))
        other = {"source": "parameters", "scenario": {**scenario(QUICK), "iterations": 6}}
        self.assertIn(APPLIED_MISMATCH, self.check({"punchLoad": other}))


class DescribeTests(unittest.TestCase):
    def test_one_line_per_executor(self) -> None:
        self.assertEqual(describe(QUICK), "shared-iterations: 5 iterations shared by 1 VU (max 5m)")
        per_vu = parse_parameters(
            "per-vu-iterations", {"vus": "2", "iterations": "10", "maxDuration": "5m"}
        )
        self.assertEqual(
            describe(per_vu), "per-vu-iterations: 10 iterations on each of 2 VUs (max 5m)"
        )
        constant = parse_parameters("constant-vus", {"vus": "5", "duration": "1m"})
        self.assertEqual(describe(constant), "constant-vus: 5 VUs for 1m")
        ramping = parse_parameters("ramping-vus", {"startVUs": "0", "stages": "30s:5,2m:5,30s:0"})
        self.assertEqual(describe(ramping), "ramping-vus: from 0 VUs through 30s:5, 2m:5, 30s:0")
        rate = parse_parameters(
            "constant-arrival-rate",
            {"rate": "20", "duration": "2m", "preAllocatedVUs": "10", "maxVUs": "50"},
        )
        self.assertEqual(
            describe(rate),
            "constant-arrival-rate: 20 iterations/1s for 2m (pre 10, max 50 VUs)",
        )
        one = parse_parameters(
            "constant-arrival-rate", {"rate": "1", "duration": "2m", "preAllocatedVUs": "1"}
        )
        self.assertEqual(
            describe(one), "constant-arrival-rate: 1 iteration/1s for 2m (pre 1, max 1 VU)"
        )
        one_start = parse_parameters(
            "ramping-arrival-rate",
            {"startRate": "1", "stages": "1m:10", "preAllocatedVUs": "5"},
        )
        self.assertEqual(
            describe(one_start),
            "ramping-arrival-rate: from 1 iteration/1s through 1m:10 (pre 5, max 5 VUs)",
        )
        ramp_rate = parse_parameters(
            "ramping-arrival-rate", {"stages": "30s:10,1m:10", "preAllocatedVUs": "5"}
        )
        self.assertEqual(
            describe(ramp_rate),
            "ramping-arrival-rate: from 0 iterations/1s through 30s:10, 1m:10 (pre 5, max 5 VUs)",
        )


class UnknownKeyTests(unittest.TestCase):
    def test_unknown_key_is_a_load_error(self) -> None:
        with self.assertRaisesRegex(LoadError, "bogus.*--vus, --duration"):
            parse_parameters("constant-vus", {"bogus": "1"})
        with self.assertRaisesRegex(LoadError, "bogus.*--vus"):
            parse_value("bogus", "1")


if __name__ == "__main__":
    unittest.main()


JOB_YAML = """\
apiVersion: punch/v1
kind: K6Job
metadata:
  name: {name}
spec:
  workingDirectory: .
  compose:
    file: docker-compose.yml
    service: k6
  k6:
    script: /scripts/x.js
{extra}"""


class LoadArgumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        root = Path(self.temporary_directory.name).resolve()
        self.root = root
        (root / "docker-compose.yml").touch()
        (root / "baseline.json").write_text('{"iterations": 3}', encoding="utf-8")
        self.options_dir = root / "options"
        (self.options_dir / "custom").mkdir(parents=True)
        (self.options_dir / "custom" / "x.json").write_text('{"duration": "1m"}', encoding="utf-8")
        (self.options_dir / "ramp.json").write_text('{"duration": "2m"}', encoding="utf-8")
        with_baseline = root / "with.yaml"
        with_baseline.write_text(
            JOB_YAML.format(name="with", extra="    baseline: baseline.json\n"), encoding="utf-8"
        )
        without = root / "without.yaml"
        without.write_text(JOB_YAML.format(name="without", extra=""), encoding="utf-8")
        self.job = load_job(with_baseline)
        self.job_without_baseline = load_job(without)

    def parse(self, *argv: str) -> argparse.Namespace:
        parser = argparse.ArgumentParser()
        add_load_arguments(parser)
        return parser.parse_args(list(argv))

    def test_no_flag_is_the_default_load(self) -> None:
        self.assertEqual(load_from_arguments(self.parse(), self.job), DEFAULT_LOAD)

    def test_config_names_a_named_load(self) -> None:
        self.assertEqual(load_from_arguments(self.parse("--config", "quick"), self.job), QUICK_LOAD)
        self.assertEqual(
            load_from_arguments(self.parse("--config", "default"), self.job), DEFAULT_LOAD
        )
        self.assertEqual(
            load_from_arguments(self.parse("--config", "baseline"), self.job).name, "baseline"
        )

    def test_config_resolves_a_custom_path_beneath_the_options_dir(self) -> None:
        load = load_from_arguments(
            self.parse("--config", "custom/x.json"), self.job, self.options_dir
        )
        self.assertEqual(load.config, (self.options_dir / "custom/x.json").resolve())

    def test_value_flag_needs_executor(self) -> None:
        with self.assertRaisesRegex(LoadError, "--executor"):
            load_from_arguments(self.parse("--vus", "5"), self.job)

    def test_named_loads_and_executor_are_exclusive(self) -> None:
        with self.assertRaises(SystemExit):
            self.parse("--quick", "--baseline")
        with self.assertRaises(SystemExit):
            self.parse("--quick", "--executor", "constant-vus")

    def test_baseline_without_spec_names_the_key(self) -> None:
        with self.assertRaisesRegex(LoadError, "spec.k6.baseline"):
            baseline_load(self.job_without_baseline)

    def test_reserved_preset_names_are_refused(self) -> None:
        (self.options_dir / "quick.json").write_text("{}")
        with self.assertRaisesRegex(LoadError, "quick.json"):
            discover_presets(self.options_dir)

    def test_config_refuses_a_reserved_preset_in_the_options_dir(self) -> None:
        (self.options_dir / "5-iterations.json").write_text('{"iterations": 5}')
        (self.options_dir / "baseline.json").write_text("{}")
        for value in ("5-iterations", "quick"):
            with self.subTest(config=value), self.assertRaisesRegex(LoadError, "baseline.json"):
                load_from_arguments(self.parse("--config", value), self.job, self.options_dir)

    def test_discover_presets_lists_top_level_then_custom(self) -> None:
        self.assertEqual(
            discover_presets(self.options_dir),
            [self.options_dir / "ramp.json", self.options_dir / "custom" / "x.json"],
        )
        self.assertEqual(discover_presets(self.root / "missing"), [])

    def test_resolve_config_tries_path_then_options_dir_then_json_suffix(self) -> None:
        self.assertEqual(
            resolve_config(str(self.root / "baseline.json"), self.options_dir),
            self.root / "baseline.json",
        )
        self.assertEqual(resolve_config("ramp", self.options_dir), self.options_dir / "ramp.json")
        self.assertEqual(
            resolve_config("ramp.json", self.options_dir), self.options_dir / "ramp.json"
        )
        with self.assertRaisesRegex(LoadError, "nope"):
            resolve_config("nope", self.options_dir)
        with self.assertRaisesRegex(LoadError, "nope"):
            resolve_config("nope", None)

    def test_resolve_config_refuses_escaping_the_options_dir(self) -> None:
        with self.assertRaises(LoadError):
            resolve_config("../baseline.json", self.options_dir)

    def test_config_load_wraps_job_errors(self) -> None:
        with self.assertRaises(LoadError):
            config_load(self.root / "missing.json")

    def test_flags_reproduce_a_parameters_load(self) -> None:
        load = load_from_arguments(
            self.parse("--executor", "constant-vus", "--vus", "5", "--duration", "2m"), self.job
        )
        self.assertEqual(
            load_flags(load), ["--executor", "constant-vus", "--vus", "5", "--duration", "2m"]
        )
        self.assertEqual(load_environment(load)["PUNCH_LOAD"], "parameters")
        self.assertEqual(load_environment(QUICK_LOAD)["PUNCH_LOAD_ITERATIONS"], "5")
        self.assertEqual(load_environment(DEFAULT_LOAD), {})

    def test_flags_summary_and_evidence_for_each_source(self) -> None:
        baseline = named_load("baseline", self.job)
        self.assertEqual(load_flags(DEFAULT_LOAD), [])
        self.assertEqual(load_flags(QUICK_LOAD), ["--quick"])
        self.assertEqual(load_flags(baseline), ["--baseline"])
        custom = config_load(self.options_dir / "ramp.json")
        self.assertEqual(load_flags(custom), ["--config", str(custom.config)])
        self.assertEqual(load_environment(custom), {"PUNCH_LOAD": "config"})
        self.assertEqual(baseline.source, "config")
        self.assertEqual(QUICK_LOAD.source, "parameters")
        self.assertEqual(DEFAULT_LOAD.source, "default")
        self.assertEqual(load_summary(QUICK_LOAD), f"quick: {describe(QUICK)}")
        self.assertEqual(
            load_summary(baseline), f"baseline baseline.json: {describe(load_parameters(baseline))}"
        )
        self.assertEqual(
            load_evidence(QUICK_LOAD),
            {"name": "quick", "source": "parameters", "summary": load_summary(QUICK_LOAD)},
        )

    def test_multi_scenario_summary_omits_the_description(self) -> None:
        path = self.root / "multi.json"
        path.write_text(
            json.dumps(
                {
                    "scenarios": {
                        "a": {"executor": "constant-vus", "duration": "1m"},
                        "b": {"executor": "constant-vus", "duration": "1m"},
                    }
                }
            ),
            encoding="utf-8",
        )
        self.assertEqual(load_summary(config_load(path)), "config multi.json")
        self.assertIsInstance(Load("default", DEFAULT), Load)
