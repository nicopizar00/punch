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
    environment_variables,
    parameters_from_environment,
    parse_parameters,
    parse_value,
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


if __name__ == "__main__":
    unittest.main()
