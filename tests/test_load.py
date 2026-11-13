from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from punch.load import (
    DEFAULT,
    QUICK,
    VALUES,
    LoadError,
    Parameters,
    describe,
    environment_variables,
    parameters_from_config,
    parameters_from_environment,
    parse_parameters,
    parse_value,
    peak_vus,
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
