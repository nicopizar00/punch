from __future__ import annotations

import io
import json
import os
import shutil
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from punch.__main__ import main

FAKE_DOCKER = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

arguments = Path(os.environ["FAKE_DOCKER_ARGS"])
with arguments.open("a", encoding="utf-8") as file:
    file.write(json.dumps(sys.argv[1:]) + "\\n")

sys.path.insert(0, os.environ["FAKE_DOCKER_SRC"])
from punch.load import parameters_from_environment, scenario

# A parameters load is proved by the k6 summary; write what a faithful script would.
pairs = {}
for index, argument in enumerate(sys.argv):
    if argument == "-e" and sys.argv[index + 1].startswith("PUNCH_LOAD"):
        name, _, value = sys.argv[index + 1].partition("=")
        pairs[name] = value
if pairs.get("PUNCH_LOAD") == "parameters":
    parameters = parameters_from_environment(pairs)
    record = {"punchLoad": {"source": "parameters", "scenario": scenario(parameters)}}
    Path("summary.json").write_text(json.dumps(record), encoding="utf-8")

sequence_path = Path(os.environ["FAKE_DOCKER_EXIT_SEQUENCE"])
sequence = json.loads(sequence_path.read_text(encoding="utf-8"))
exit_code = sequence.pop(0) if sequence else 0
sequence_path.write_text(json.dumps(sequence), encoding="utf-8")
for line in os.environ.get("FAKE_DOCKER_STDOUT", "").split("|"):
    if line:
        print(line, flush=True)
raise SystemExit(exit_code)
"""


PLAIN_JOB = """\
apiVersion: punch/v1
kind: K6Job
metadata:
  name: plain-fixture
spec:
  workingDirectory: .
  compose:
    file: docker-compose.yml
    service: k6
  k6:
    script: /scripts/plain-fixture.js
"""


SUMMARY_JOB = PLAIN_JOB + "  outputs:\n    summary:\n      path: summary.json\n"


class TtyInput(io.StringIO):
    def isatty(self) -> bool:
        return True


class SelectedMenu:
    def __init__(self, index: int | None) -> None:
        self.index = index

    def show(self) -> int | None:
        return self.index


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.root = Path(self.temporary_directory.name)
        self.state_dir = self.root / "state"
        self.logs_dir = self.root / "logs"
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.args_path = self.root / "docker-arguments.jsonl"
        self.exit_sequence_path = self.root / "docker-exit-sequence.json"
        self.configure_fake_exit_sequence([])

        docker = self.bin_dir / "docker"
        docker.write_text(FAKE_DOCKER, encoding="utf-8")
        docker.chmod(0o755)

        fixtures = Path(__file__).resolve().parent / "fixtures"
        shutil.copy(fixtures / "docker-compose.yml", self.root / "docker-compose.yml")
        self.job_path = self.root / "job.yaml"
        self.job_path.write_text(PLAIN_JOB, encoding="utf-8")

        # A separate directory is one catalog: producer + consumer of "carts".
        self.flows = self.root / "flows"
        self.flows.mkdir()
        shutil.copy(fixtures / "docker-compose.yml", self.flows / "docker-compose.yml")
        shutil.copy(fixtures / "data-output.yaml", self.flows / "data-output.yaml")
        shutil.copy(fixtures / "data-input.yaml", self.flows / "data-input.yaml")
        self.producer_path = self.flows / "data-output.yaml"
        self.consumer_path = self.flows / "data-input.yaml"
        self.carts_path = self.flows / "data" / "carts.csv"

        self.environment = {
            **os.environ,
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DOCKER_ARGS": str(self.args_path),
            "FAKE_DOCKER_EXIT_SEQUENCE": str(self.exit_sequence_path),
            "FAKE_DOCKER_SRC": str(Path(__file__).resolve().parents[1] / "src"),
        }
        self.module_patch = patch.multiple(
            "punch.__main__", STATE_DIR=self.state_dir, LOGS_DIR=self.logs_dir
        )
        self.module_patch.start()
        self.environment_patch = patch.dict(os.environ, self.environment, clear=True)
        self.environment_patch.start()
        self.stdin_patch = patch("sys.stdin", io.StringIO())
        self.stdin_patch.start()

    def tearDown(self) -> None:
        self.stdin_patch.stop()
        self.environment_patch.stop()
        self.module_patch.stop()
        self.temporary_directory.cleanup()

    def configure_fake_exit_sequence(self, exit_codes: list[int]) -> None:
        self.exit_sequence_path.write_text(json.dumps(exit_codes), encoding="utf-8")

    def evidence(self) -> dict:
        return json.loads((self.state_dir / "punch-run.json").read_text(encoding="utf-8"))

    def fake_docker_arguments(self) -> list[str]:
        if not self.args_path.exists():
            return []
        return [
            argument
            for line in self.args_path.read_text(encoding="utf-8").splitlines()
            for argument in json.loads(line)
        ]

    def compose_run_count(self) -> int:
        return sum(arguments.count("run") == 2 for arguments in self.fake_docker_calls())

    def fake_docker_calls(self) -> list[list[str]]:
        if not self.args_path.exists():
            return []
        return [
            json.loads(line) for line in self.args_path.read_text(encoding="utf-8").splitlines()
        ]

    def test_named_selector_resolves_bundled_yaml_and_runs_once(self) -> None:
        rc = main(["run", "smoke"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.compose_run_count(), 1)
        self.assertNotIn("build", self.fake_docker_arguments())

    def test_direct_yaml_path_is_accepted(self) -> None:
        rc = main(["run", str(self.job_path)])
        self.assertEqual(rc, 0)

    def test_produce_flag_publishes_dataset_noninteractively(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        os.environ["FAKE_DOCKER_STDOUT"] = "[DATA carts] c,p,s"
        rc = main(["run", str(self.producer_path), "--produce", "carts"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.compose_run_count(), 1)
        self.assertEqual(
            self.carts_path.read_text(encoding="utf-8"), "cartId,productId,sid\nc,p,s\n"
        )
        self.assertEqual(
            self.evidence()["results"][0]["datasets"],
            [{"dataset": "carts", "path": "data/carts.csv", "recordCount": 1, "published": True}],
        )

    def test_run_without_produce_writes_no_dataset(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        os.environ["FAKE_DOCKER_STDOUT"] = "[DATA carts] c,p,s"
        rc = main(["run", str(self.producer_path)])
        self.assertEqual(rc, 0)
        self.assertFalse(self.carts_path.exists())
        self.assertEqual(self.evidence()["results"][0]["datasets"], [])

    def test_produce_without_records_fails_with_punch_exit_code(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        rc = main(["run", str(self.producer_path), "--produce", "all"])
        self.assertEqual(rc, 1)
        result = self.evidence()["results"][0]
        self.assertEqual(result["childExitCode"], 0)
        self.assertIn("no [DATA carts] records", result["failure"])
        self.assertFalse(self.carts_path.exists())

    def test_unknown_produce_dataset_fails_before_docker(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        rc = main(["run", str(self.producer_path), "--produce", "orders"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertIn('does not produce "orders"', self.evidence()["results"][0]["failure"])

    def test_evidence_distinguishes_nonzero_child_exit_code(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        self.configure_fake_exit_sequence([17])
        rc = main(["run", str(self.producer_path), "--produce", "carts"])
        self.assertEqual(rc, 17)
        result = self.evidence()["results"][0]
        self.assertEqual(result["exitCode"], 17)
        self.assertEqual(result["childExitCode"], 17)

    def test_consumer_without_data_names_producer_before_docker(self) -> None:
        rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertIn(
            "produce it with: data-producer (--produce carts)",
            self.evidence()["results"][0]["failure"],
        )

    def test_consumer_with_data_gets_container_path(self) -> None:
        self.carts_path.parent.mkdir(parents=True)
        self.carts_path.write_text("cartId,productId,sid\nc,p,s\n", encoding="utf-8")
        rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 0)
        self.assertIn("DATA_CARTS_CSV=/scripts/data/carts.csv", self.fake_docker_arguments())
        self.assertTrue(self.carts_path.exists())  # non-interactive never deletes

    def test_consumer_warns_before_docker_when_its_load_reads_more_rows(self) -> None:
        self.carts_path.parent.mkdir(parents=True)
        self.carts_path.write_text("cartId,productId,sid\nc,p,s\n", encoding="utf-8")
        config = self.flows / "five.json"
        config.write_text('{"iterations": 5}', encoding="utf-8")
        warning = (
            '[punch] warning: data-consumer reads "carts" (1 row) but its config load '
            "reads up to 5; rows repeat"
        )
        with patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(main(["run", str(self.consumer_path), "--config", str(config)]), 0)
        self.assertIn(warning, out.getvalue())
        with patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(main(["run", str(self.consumer_path)]), 0)
        self.assertNotIn("rows repeat", out.getvalue())

    def test_data_override_flag_is_forwarded(self) -> None:
        alt = self.flows / "data" / "alt.csv"
        alt.parent.mkdir(parents=True)
        alt.write_text("cartId,productId,sid\nc,p,s\n", encoding="utf-8")
        rc = main(["run", str(self.consumer_path), "--data", "carts=data/alt.csv"])
        self.assertEqual(rc, 0)
        self.assertIn("DATA_CARTS_CSV=/scripts/data/alt.csv", self.fake_docker_arguments())

    def test_data_override_outside_directory_fails_before_docker(self) -> None:
        rc = main(["run", str(self.consumer_path), "--data", "carts=../x.csv"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)

    def test_catalog_error_fails_before_docker(self) -> None:
        text = self.producer_path.read_text(encoding="utf-8")
        self.producer_path.write_text(text.replace("[data-consumer]", "[ghost]"), encoding="utf-8")
        rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertIn('targets unknown job "ghost"', self.evidence()["results"][0]["failure"])

    def test_dataset_aliasing_the_state_artifact_is_rejected_before_writing(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        state_path = self.state_dir / "punch-run.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text("previous state\n", encoding="utf-8")
        self.carts_path.parent.mkdir(parents=True)
        self.carts_path.symlink_to(state_path)
        rc = main(["run", str(self.producer_path), "--produce", "carts"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertEqual(state_path.read_text(encoding="utf-8"), "previous state\n")

    def test_produce_and_data_are_rejected_with_all(self) -> None:
        self.assertEqual(main(["run", "all", "--produce", "carts"]), 1)
        self.assertEqual(main(["run", "all", "--data", "carts=data/x.csv"]), 1)
        self.assertEqual(self.compose_run_count(), 0)

    def test_confirm_output_data_flag_is_gone(self) -> None:
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            main(["run", "smoke", "--confirm-output-data"])

    def test_direct_external_job_requires_target_before_run(self) -> None:
        rc = main(["run", "bff-checkout-journey"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)

    def test_direct_external_job_rejects_an_empty_target_before_run(self) -> None:
        os.environ["TARGET_BASE_URL"] = ""
        rc = main(["run", "bff-checkout-journey"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)

    def test_all_skips_external_job_without_target(self) -> None:
        rc = main(["run", "all"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.compose_run_count(), 3)

    def test_keep_going_and_child_exit_code_behavior_is_preserved(self) -> None:
        self.configure_fake_exit_sequence([0, 9, 0])
        rc = main(["run", "all", "--keep-going"])
        self.assertEqual(rc, 9)
        self.assertEqual(self.compose_run_count(), 3)

    def test_evidence_records_job_and_dataset_fields(self) -> None:
        self.assertEqual(main(["run", "smoke"]), 0)
        result = self.evidence()["results"][0]
        self.assertIn("job", result)
        self.assertNotIn("workflow", result)
        self.assertEqual(result["datasets"], [])
        self.assertNotIn("csvRecordCount", result)

    @contextmanager
    def picker(self, *indices: int | None):
        calls: list[tuple[list[str], dict]] = []
        selections = iter(indices)

        def factory(entries, **kwargs):
            calls.append((list(entries), kwargs))
            return SelectedMenu(next(selections))

        output = io.StringIO()
        with patch("sys.stdin", TtyInput("")), patch("sys.stdout", output):
            with patch("punch.menu.TerminalMenu", side_effect=factory):
                yield calls, output

    def add_recommended_browser_producer(self) -> None:
        text = self.producer_path.read_text(encoding="utf-8")
        (self.flows / "data-browser.yaml").write_text(
            text.replace("name: data-producer", "name: data-browser").replace(
                "/scripts/data-producer.js", "/scripts/data-browser.js"
            ),
            encoding="utf-8",
        )
        self.producer_path.write_text(
            text.replace(
                "targets: [data-consumer]", "targets: [data-consumer]\n        recommended: true"
            ),
            encoding="utf-8",
        )

    def make_consumer_optional(self) -> None:
        text = self.consumer_path.read_text(encoding="utf-8")
        self.consumer_path.write_text(
            text.replace("requires: [carts]", "optional: [carts]"), encoding="utf-8"
        )

    def write_carts_rows(self) -> None:
        self.carts_path.parent.mkdir(parents=True, exist_ok=True)
        self.carts_path.write_text("cartId,productId,sid\nc,p,s\n", encoding="utf-8")

    def test_producer_picker_switch_runs_producer_once(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        os.environ["FAKE_DOCKER_STDOUT"] = "[DATA carts] c,p,s"
        self.add_recommended_browser_producer()
        with self.picker(1) as (calls, output):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 0)
        [(entries, kwargs)] = calls
        self.assertEqual(entries, ["data-browser", "data-producer  (recommended)"])
        self.assertEqual(kwargs["cursor_index"], 1)
        self.assertIn('"data-consumer" needs "carts"', kwargs["title"])
        [call] = self.fake_docker_calls()
        self.assertIn("/scripts/data-producer.js", call)
        self.assertEqual(
            self.carts_path.read_text(encoding="utf-8"), "cartId,productId,sid\nc,p,s\n"
        )
        evidence = self.evidence()
        self.assertEqual(evidence["tests"], ["data-producer"])
        self.assertEqual(evidence["results"][0]["switchedFrom"], ["data-consumer"])
        self.assertIn("[punch] carts ready; run data-consumer next.", output.getvalue())

    def test_arrow_keys_can_pick_a_non_recommended_producer(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        os.environ["FAKE_DOCKER_STDOUT"] = "[DATA carts] c,p,s"
        self.add_recommended_browser_producer()
        with self.picker(0):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn("/scripts/data-browser.js", call)

    def test_cancelled_producer_picker_fails_with_reason(self) -> None:
        stderr = io.StringIO()
        with self.picker(None), patch("sys.stderr", stderr):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        evidence = self.evidence()
        self.assertEqual(evidence["tests"], ["data-consumer"])
        result = evidence["results"][0]
        self.assertTrue(result["failure"].startswith("data selection canceled;"))
        self.assertIn("produce it with: data-producer (--produce carts)", result["failure"])
        self.assertNotIn("switchedFrom", result)
        self.assertIn(f"[punch] {result['failure']}", stderr.getvalue())

    def test_switched_dataset_aliasing_the_state_artifact_is_rejected(self) -> None:
        # The collision check must run against the producer picked by the switch.
        os.environ["RUN_ID"] = "run-1"
        state_path = self.state_dir / "punch-run.json"
        state_path.parent.mkdir(parents=True)
        state_path.write_text("previous state\n", encoding="utf-8")
        self.carts_path.parent.mkdir(parents=True)
        self.carts_path.symlink_to(state_path)
        with self.picker(0):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertEqual(state_path.read_text(encoding="utf-8"), "previous state\n")

    def test_optional_source_default_runs_without_data_env(self) -> None:
        self.make_consumer_optional()
        self.write_carts_rows()
        with self.picker(0) as (calls, _):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 0)
        [(entries, kwargs)] = calls
        self.assertEqual(entries, ["default (built-in)", "data/carts.csv (1 row)"])
        self.assertEqual(kwargs["cursor_index"], 0)
        [call] = self.fake_docker_calls()
        self.assertFalse(any(argument.startswith("DATA_CARTS_CSV=") for argument in call))
        self.assertEqual(self.evidence()["results"][0]["dataSources"], {"carts": "default"})

    def test_optional_source_file_injects_data_env(self) -> None:
        self.make_consumer_optional()
        self.write_carts_rows()
        with self.picker(1):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn("DATA_CARTS_CSV=/scripts/data/carts.csv", call)
        self.assertEqual(self.evidence()["results"][0]["dataSources"], {"carts": "data/carts.csv"})

    def test_unusable_terminal_falls_back_to_automatic_rule(self) -> None:
        self.make_consumer_optional()
        self.write_carts_rows()
        output = io.StringIO()
        with patch("sys.stdin", TtyInput("")), patch("sys.stdout", output):
            with patch("punch.menu.TerminalMenu", side_effect=NotImplementedError("TERM unset")):
                rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(self.compose_run_count(), 1)
        [call] = self.fake_docker_calls()
        self.assertIn("DATA_CARTS_CSV=/scripts/data/carts.csv", call)
        self.assertIsNone(self.evidence()["results"][0]["failure"])
        self.assertIn(
            "[punch] no interactive terminal for pickers; using automatic data sources",
            output.getvalue(),
        )

    def test_two_level_chain_switches_through_consumer_to_producer(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        os.environ["FAKE_DOCKER_STDOUT"] = "[DATA carts] c,p,s"
        text = self.consumer_path.read_text(encoding="utf-8")
        self.consumer_path.write_text(
            text.replace(
                "    requires: [carts]",
                "    produces:\n      - dataset: orders\n        columns: [orderId]\n"
                "        targets: [data-status]\n    requires: [carts]",
            ),
            encoding="utf-8",
        )
        status = text.replace("name: data-consumer", "name: data-status")
        status = status.replace("requires: [carts]", "requires: [orders]")
        status_path = self.flows / "data-status.yaml"
        status_path.write_text(status, encoding="utf-8")
        with self.picker(0, 0) as (calls, output):
            rc = main(["run", str(status_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.compose_run_count(), 1)
        [call] = self.fake_docker_calls()
        self.assertIn("/scripts/data-producer.js", call)
        evidence = self.evidence()
        self.assertEqual(evidence["results"][0]["switchedFrom"], ["data-status", "data-consumer"])
        self.assertIn("run data-status next (still missing: orders)", output.getvalue())

    def test_cancelled_source_picker_fails_before_docker(self) -> None:
        self.make_consumer_optional()
        self.write_carts_rows()
        with self.picker(None):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertEqual(self.evidence()["results"][0]["failure"], "data selection canceled")

    def test_no_input_in_tty_opens_no_picker(self) -> None:
        self.make_consumer_optional()
        self.write_carts_rows()
        with self.picker() as (calls, _):
            rc = main(["run", str(self.consumer_path), "--no-input"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
        [call] = self.fake_docker_calls()
        self.assertIn("DATA_CARTS_CSV=/scripts/data/carts.csv", call)

    def test_data_default_skips_picker_in_tty(self) -> None:
        self.make_consumer_optional()
        self.write_carts_rows()
        with self.picker() as (calls, _):
            rc = main(["run", str(self.consumer_path), "--data", "carts=default"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
        [call] = self.fake_docker_calls()
        self.assertFalse(any(argument.startswith("DATA_CARTS_CSV=") for argument in call))

    def test_data_default_applies_without_tty(self) -> None:
        self.make_consumer_optional()
        self.write_carts_rows()
        rc = main(["run", str(self.consumer_path), "--data", "carts=default"])
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertFalse(any(argument.startswith("DATA_CARTS_CSV=") for argument in call))

    def test_data_default_on_required_fails_before_docker(self) -> None:
        rc = main(["run", str(self.consumer_path), "--data", "carts=default"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertIn("is not an optional dataset", self.evidence()["results"][0]["failure"])

    def test_switch_drops_consumer_flags_with_note(self) -> None:
        os.environ["RUN_ID"] = "run-1"
        os.environ["FAKE_DOCKER_STDOUT"] = "[DATA carts] c,p,s"
        empty = self.flows / "data" / "empty.csv"
        empty.parent.mkdir(parents=True)
        empty.write_text("cartId,productId,sid\n", encoding="utf-8")
        with self.picker(0) as (_, output):
            rc = main(["run", str(self.consumer_path), "--data", "carts=data/empty.csv"])
        self.assertEqual(rc, 0)
        self.assertIn("[punch] ignoring --data for data-consumer", output.getvalue())
        [call] = self.fake_docker_calls()
        self.assertFalse(any(argument.startswith("DATA_CARTS_CSV=") for argument in call))

    def test_switched_producer_missing_env_reports_switch(self) -> None:
        with self.picker(0) as (calls, _):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(calls[0][0], ["data-producer  (needs RUN_ID)"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        result = self.evidence()["results"][0]
        self.assertIn("missing required environment: RUN_ID", result["failure"])
        self.assertEqual(result["switchedFrom"], ["data-consumer"])

    def test_present_required_data_opens_no_picker(self) -> None:
        self.write_carts_rows()
        with self.picker() as (calls, _):
            rc = main(["run", str(self.consumer_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
        result = self.evidence()["results"][0]
        self.assertNotIn("switchedFrom", result)
        self.assertEqual(result["dataSources"], {"carts": "data/carts.csv"})

    def test_job_without_data_records_no_data_sources(self) -> None:
        self.assertEqual(main(["run", str(self.job_path)]), 0)
        self.assertNotIn("dataSources", self.evidence()["results"][0])

    def test_non_tty_never_plans(self) -> None:
        with patch("punch.__main__.plan_data") as plan:
            main(["run", str(self.consumer_path)])
        plan.assert_not_called()

    def test_all_selector_never_plans(self) -> None:
        with patch("sys.stdin", TtyInput("")), patch("punch.__main__.plan_data") as plan:
            main(["run", "all"])
        plan.assert_not_called()

    def write_config(self, name: str, config: dict) -> Path:
        path = self.flows / f"{name}.json"
        path.write_text(json.dumps(config), encoding="utf-8")
        return path

    @staticmethod
    def iterations(count: int, vus: int = 1) -> dict:
        return {
            "scenarios": {
                "default": {
                    "executor": "shared-iterations",
                    "vus": vus,
                    "iterations": count,
                }
            }
        }

    def make_sizable(
        self,
        target_sizing: str = "  sizing:\n    iterationSeconds: 2\n    margin: 0.15\n",
        target_config: dict | None = None,
    ) -> None:
        self.producer_path.write_text(
            self.producer_path.read_text(encoding="utf-8")
            + "  sizing:\n    iterationSeconds: 1\n    maxSeconds: 270\n"
            + "  outputs:\n    summary:\n      path: summary.json\n",
            encoding="utf-8",
        )
        consumer = self.consumer_path.read_text(encoding="utf-8")
        if target_config is not None:
            self.write_config("consumer-default", target_config)
            consumer = consumer.replace(
                "    script: /scripts/data-consumer.js\n",
                "    script: /scripts/data-consumer.js\n    baseline: consumer-default.json\n",
            )
        self.consumer_path.write_text(consumer + target_sizing, encoding="utf-8")

    def run_size_for(
        self,
        target: str = "data-consumer",
        config: dict | None = None,
        extra: list[str] | None = None,
        **environment: str,
    ):
        os.environ.update({"RUN_ID": "run-1", **environment})
        arguments = ["run", str(self.producer_path), "--size-for", target]

        if config is not None:
            arguments += ["--config", str(self.write_config("target-shape", config))]
        arguments += extra or []
        output = io.StringIO()
        with patch("sys.stdout", output), patch("sys.stderr", output):
            rc = main(arguments)
        return rc, output.getvalue()

    def sized_load(self) -> dict[str, str]:
        """The PUNCH_LOAD variables the one compose run passed."""
        [call] = self.fake_docker_calls()
        return dict(
            argument.split("=", 1) for argument in call if argument.startswith("PUNCH_LOAD")
        )

    def sized_variables(self, iterations: int, vus: int) -> dict[str, str]:
        return {
            "PUNCH_LOAD": "parameters",
            "PUNCH_LOAD_EXECUTOR": "shared-iterations",
            "PUNCH_LOAD_VUS": str(vus),
            "PUNCH_LOAD_ITERATIONS": str(iterations),
            "PUNCH_LOAD_MAX_DURATION": "300s",
        }

    def assertSizingStop(self, rc: int, reason: str) -> None:
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        result = self.evidence()["results"][0]
        self.assertIn(reason, result["failure"])
        self.assertNotIn("sizing", result)

    def test_config_flag_mounts_the_file_and_passes_it_to_k6(self) -> None:
        config = self.write_config("five", self.iterations(5))
        rc = main(["run", str(self.job_path), "--config", str(config)])
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn(f"{config.resolve()}:/punch/k6-config.json:ro", call)
        self.assertEqual(
            call[-4:], ["run", "/scripts/plain-fixture.js", "--config", "/punch/k6-config.json"]
        )
        self.assertEqual(self.evidence()["results"][0]["config"], "flows/five.json")

    def test_baseline_flag_selects_the_job_baseline(self) -> None:
        config = self.write_config("default", self.iterations(5))
        self.job_path.write_text(PLAIN_JOB + "    baseline: flows/default.json\n", encoding="utf-8")
        self.assertEqual(main(["run", str(self.job_path), "--baseline"]), 0)
        [call] = self.fake_docker_calls()
        self.assertIn(f"{config.resolve()}:/punch/k6-config.json:ro", call)
        self.assertEqual(call[-2:], ["--config", "/punch/k6-config.json"])

    def test_without_config_k6_gets_no_config_flag(self) -> None:
        self.assertEqual(main(["run", str(self.job_path)]), 0)
        [call] = self.fake_docker_calls()
        self.assertNotIn("--config", call)
        self.assertNotIn("config", self.evidence()["results"][0])

    def test_unreadable_config_fails_before_docker(self) -> None:
        broken = self.flows / "broken.json"
        broken.write_text("[1, 2]", encoding="utf-8")
        for path in (broken, self.flows / "missing.json"):
            with self.subTest(path=path.name), patch("sys.stderr", io.StringIO()):
                self.assertEqual(main(["run", str(self.job_path), "--config", str(path)]), 1)
        self.assertEqual(self.compose_run_count(), 0)

    def test_quick_reaches_compose_as_parameters(self) -> None:
        self.job_path.write_text(SUMMARY_JOB, encoding="utf-8")
        self.assertEqual(main(["run", str(self.job_path), "--quick"]), 0)
        [call] = self.fake_docker_calls()
        self.assertIn("PUNCH_LOAD=parameters", call)
        self.assertIn("PUNCH_LOAD_ITERATIONS=5", call)
        load = self.evidence()["results"][0]["load"]
        self.assertEqual((load["name"], load["source"]), ("quick", "parameters"))

    def test_bare_run_is_the_default_load(self) -> None:
        self.assertEqual(main(["run", str(self.job_path)]), 0)
        result = self.evidence()["results"][0]
        self.assertEqual(result["load"]["name"], "default")
        self.assertNotIn("config", result)

    def test_bundled_fixture_with_quick_fails_before_docker(self) -> None:
        with patch("sys.stderr", io.StringIO()):
            rc = main(["run", str(self.job_path), "--quick"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertIn("outputs.summary", self.evidence()["results"][0]["failure"])

    def test_size_for_reads_the_target_load_from_flags(self) -> None:
        self.make_sizable()
        os.environ.update({"RUN_ID": "run-1", "FAKE_DOCKER_STDOUT": "[DATA carts] c,p,s"})
        arguments = ["run", str(self.producer_path), "--size-for", "data-consumer"]
        arguments += ["--executor", "shared-iterations", "--iterations", "4", "--vus", "2"]
        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(main(arguments), 0)
        self.assertEqual(self.sized_load(), self.sized_variables(5, 1))
        result = self.evidence()["results"][0]
        self.assertEqual(result["sizing"]["targetLoad"]["name"], "parameters")
        self.assertEqual(result["sizing"]["rowsNeeded"], 4)
        self.assertEqual(result["load"]["name"], "parameters")

    def test_stray_value_flag_fails_before_docker(self) -> None:
        arguments = ["run", str(self.job_path), "--executor", "constant-vus"]
        arguments += ["--duration", "1m", "--rate", "2"]
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(main(arguments), 1)
        self.assertEqual(self.compose_run_count(), 0)
        self.assertIn("--rate", self.evidence()["results"][0]["failure"])

    def test_size_for_runs_the_producer_as_sized_parameters(self) -> None:
        self.make_sizable()
        rows = "|".join(f"[DATA carts] c{index},p,s" for index in range(5))
        rc, text = self.run_size_for(config=self.iterations(4, vus=2), FAKE_DOCKER_STDOUT=rows)
        self.assertEqual(rc, 0)
        self.assertEqual(self.sized_load(), self.sized_variables(5, 1))
        self.assertFalse((self.state_dir / "k6-config-data-producer.json").exists())
        self.assertEqual(len(self.carts_path.read_text(encoding="utf-8").splitlines()), 6)
        result = self.evidence()["results"][0]
        self.assertNotIn("config", result)
        self.assertEqual(
            result["sizing"],
            {
                "target": "data-consumer",
                "datasets": ["carts"],
                "targetLoad": {
                    "name": "config",
                    "source": "config",
                    "summary": "config target-shape.json: shared-iterations: "
                    "4 iterations shared by 2 VUs (max 10m)",
                },
                "rowsNeeded": 4,
                "margin": 0.15,
                "producerIterations": 5,
                "producerVus": 1,
                "producedRows": {"carts": 5},
                "short": False,
            },
        )
        self.assertIn(
            "[punch] sizing data-producer for data-consumer "
            "(config target-shape.json: shared-iterations: 4 iterations shared by 2 VUs "
            "(max 10m))",
            text,
        )
        self.assertIn("[punch] carts ready (5 rows); run data-consumer next with --config ", text)

    def test_size_for_baseline_reads_the_target_baseline(self) -> None:
        self.make_sizable(target_config=self.iterations(8))
        rc, text = self.run_size_for(extra=["--baseline"], FAKE_DOCKER_STDOUT="[DATA carts] c,p,s")
        self.assertEqual(rc, 0)
        self.assertEqual(self.sized_load(), self.sized_variables(10, 1))
        self.assertIn(
            "[punch] sizing data-producer for data-consumer (baseline consumer-default.json", text
        )

    def test_size_for_without_any_config_sizes_one_iteration(self) -> None:
        self.make_sizable()
        rc, text = self.run_size_for(FAKE_DOCKER_STDOUT="[DATA carts] c,p,s")
        self.assertEqual(rc, 0)
        self.assertEqual(self.sized_load(), self.sized_variables(2, 1))
        self.assertIn(
            "[punch] sizing data-producer for data-consumer "
            "(default: per-vu-iterations: 1 iteration on each of 1 VU (max 10m))",
            text,
        )

    def test_size_for_duration_shape_and_shortfall(self) -> None:
        self.make_sizable()
        constant = {
            "scenarios": {
                "default": {
                    "executor": "constant-vus",
                    "vus": 5,
                    "duration": "5m",
                }
            }
        }
        rc, text = self.run_size_for(config=constant, FAKE_DOCKER_STDOUT="[DATA carts] c,p,s")
        self.assertEqual(rc, 0)
        self.assertEqual(self.sized_load(), self.sized_variables(863, 4))
        self.assertIn("  producer VUS  : 4  (~216s of 270s budget)", text)
        self.assertIn('[punch] warning: "carts" has 1 row; data-consumer needs 750', text)
        sizing = self.evidence()["results"][0]["sizing"]
        self.assertEqual((sizing["producedRows"], sizing["short"]), ({"carts": 1}, True))

    def test_size_for_explicit_produce_is_not_duplicated(self) -> None:
        self.make_sizable()
        os.environ.update({"RUN_ID": "run-1", "FAKE_DOCKER_STDOUT": "[DATA carts] c,p,s"})
        with patch("sys.stdout", io.StringIO()):
            rc = main(
                [
                    "run",
                    str(self.producer_path),
                    "--produce",
                    "carts",
                    "--size-for",
                    "data-consumer",
                ]
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            [dataset["dataset"] for dataset in self.evidence()["results"][0]["datasets"]], ["carts"]
        )

    def test_size_for_non_sizable_producer_fails_before_docker(self) -> None:
        rc, _ = self.run_size_for(config=self.iterations(5))
        self.assertSizingStop(rc, "data-producer is not a sizable producer")

    def test_size_for_unknown_target_fails_before_docker(self) -> None:
        self.make_sizable()
        rc, _ = self.run_size_for("nope", config=self.iterations(5))
        self.assertSizingStop(rc, "data-producer does not produce data for nope")

    def test_size_for_unsized_target_fails_before_docker(self) -> None:
        self.make_sizable(target_sizing="")
        rc, _ = self.run_size_for(config=self.iterations(5))
        self.assertSizingStop(rc, "data-consumer declares no spec.sizing")

    def test_size_for_non_estimable_shape_fails_before_docker(self) -> None:
        self.make_sizable()
        rc, _ = self.run_size_for(config={"scenarios": {"a": {}, "b": {}}})
        self.assertSizingStop(rc, "a load takes exactly one scenario, got 2 scenarios")

    def test_size_for_is_rejected_with_all(self) -> None:
        self.assertEqual(main(["run", "all", "--size-for", "data-consumer"]), 1)
        self.assertEqual(self.compose_run_count(), 0)

    def test_switch_drops_size_for_with_note(self) -> None:
        os.environ.update({"RUN_ID": "run-1", "FAKE_DOCKER_STDOUT": "[DATA carts] c,p,s"})
        with self.picker(0) as (_, output):
            rc = main(["run", str(self.consumer_path), "--size-for", "data-status"])
        self.assertEqual(rc, 0)
        self.assertIn("[punch] ignoring --size-for for data-consumer", output.getvalue())
        self.assertNotIn("sizing", self.evidence()["results"][0])
        self.assertEqual(
            self.carts_path.read_text(encoding="utf-8"), "cartId,productId,sid\nc,p,s\n"
        )

    def test_size_for_producer_without_data_fails_before_docker(self) -> None:
        path = self.flows / "no-data.yaml"
        path.write_text(
            PLAIN_JOB.replace("name: plain-fixture", "name: no-data")
            + "  outputs:\n    summary:\n      path: summary.json\n"
            + "  sizing:\n    iterationSeconds: 1\n    maxSeconds: 270\n",
            encoding="utf-8",
        )
        with patch("sys.stdout", io.StringIO()), patch("sys.stderr", io.StringIO()):
            rc = main(["run", str(path), "--size-for", "data-consumer"])
        self.assertSizingStop(rc, "no-data does not produce data for data-consumer")

    def test_size_for_failed_run_counts_no_unpublished_rows(self) -> None:
        self.make_sizable()
        self.configure_fake_exit_sequence([99])
        rows = "|".join(f"[DATA carts] c{index},p,s" for index in range(6))
        rc, _ = self.run_size_for(config=self.iterations(5), FAKE_DOCKER_STDOUT=rows)
        self.assertEqual(rc, 99)
        result = self.evidence()["results"][0]
        self.assertFalse(result["datasets"][0]["published"])
        self.assertEqual(
            (result["sizing"]["producedRows"], result["sizing"]["short"]), ({"carts": 0}, True)
        )
        self.assertFalse(self.carts_path.exists())


if __name__ == "__main__":
    unittest.main()
