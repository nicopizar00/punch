from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from rich.cells import cell_len

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from punch.load import DEFAULT_LOAD, load_summary
from punch.menu import discover_jobs, run_menu
from punch.workflow import plan_workflow

DEFAULT_BASE_URL = "http://host.docker.internal:3001"
ITERATIONS_5 = {
    "scenarios": {
        "default": {
            "executor": "shared-iterations",
            "vus": 1,
            "iterations": 5,
            "maxDuration": "5m",
        }
    }
}
CONSTANT_5_VUS_5M = {
    "scenarios": {
        "default": {
            "executor": "constant-vus",
            "vus": 5,
            "duration": "5m",
        }
    }
}
DEFAULT_BROWSER_BASE_URL = "http://host.docker.internal:3000"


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

by_script = json.loads(os.environ.get("FAKE_DOCKER_STDOUT_BY_SCRIPT", "{}"))
script = next((argument for argument in sys.argv[1:] if argument in by_script), None)
stdout = by_script[script] if script else os.environ.get("FAKE_DOCKER_STDOUT", "")
for line in stdout.split("|"):
    if line:
        print(line, flush=True)
raise SystemExit(int(os.environ.get("FAKE_DOCKER_EXIT_CODE", "0")))
"""

JOB_TEMPLATE = """\
apiVersion: punch/v1
kind: K6Job
metadata:
  name: {name}{description}
spec:
  workingDirectory: .
  compose:
    file: docker-compose.yml
    service: {service}
  k6:
    script: /scripts/{name}.js
{environment}{data}
"""


class MenuTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.root = Path(self.temporary_directory.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.args_path = self.root / "docker-arguments.jsonl"

        docker = self.bin_dir / "docker"
        docker.write_text(FAKE_DOCKER, encoding="utf-8")
        docker.chmod(0o755)

        import shutil

        shutil.copy(
            Path(__file__).resolve().parent / "fixtures" / "docker-compose.yml",
            self.root / "docker-compose.yml",
        )

        self.environment_patch = patch.dict(
            os.environ,
            {
                "PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_DOCKER_ARGS": str(self.args_path),
                "FAKE_DOCKER_SRC": str(Path(__file__).resolve().parents[1] / "src"),
            },
        )
        self.environment_patch.start()

    def tearDown(self) -> None:
        self.environment_patch.stop()
        self.temporary_directory.cleanup()

    def write_job(
        self,
        name: str,
        *,
        forward: list[str] | None = None,
        produces: dict[str, list[str]] | None = None,
        requires: list[str] | None = None,
        optional: list[str] | None = None,
        recommended: list[str] | None = None,
        service: str = "k6",
        description: str | None = None,
        sizing: dict | None = None,
        config: str | None = None,
    ) -> Path:
        environment = f"    baseline: {config}\n" if config else ""
        if forward:
            environment += "  environment:\n    forward: [" + ", ".join(forward) + "]\n"
        data = ""
        if produces or requires or optional:
            data = "  data:\n    directory: data\n    mountedAt: /scripts/data\n"
            if produces:
                data += "    produces:\n"
                for dataset, targets in produces.items():
                    data += (
                        f"      - dataset: {dataset}\n        columns: [id]\n"
                        f"        targets: [{', '.join(targets)}]\n"
                    )
                    if dataset in (recommended or []):
                        data += "        recommended: true\n"
            if requires:
                data += f"    requires: [{', '.join(requires)}]\n"
            if optional:
                data += f"    optional: [{', '.join(optional)}]\n"
        if sizing is not None:
            data += (
                "  sizing:\n" + "".join(f"    {key}: {value}\n" for key, value in sizing.items())
                if sizing
                else "  sizing: {}\n"
            )
        data += "  outputs:\n    summary:\n      path: summary.json\n"
        path = self.root / f"{name}.yaml"
        path.write_text(
            JOB_TEMPLATE.format(
                name=name,
                description=f"\n  description: {description}" if description else "",
                service=service,
                environment=environment,
                data=data,
            ),
            encoding="utf-8",
        )
        return path

    def write_options(self, name: str, content: dict | str) -> Path:
        options_dir = self.root_options_dir()
        options_dir.mkdir(exist_ok=True)
        path = options_dir / f"{name}.json"
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
        else:
            path.write_text(json.dumps(content), encoding="utf-8")
        return path

    def root_options_dir(self) -> Path:
        return self.root / "options"

    def fake_docker_calls(self) -> list[list[str]]:
        if not self.args_path.exists():
            return []
        return [
            json.loads(line) for line in self.args_path.read_text(encoding="utf-8").splitlines()
        ]

    @contextmanager
    def record_menus(self, *indices: int | None, answers: str = "yes\n"):
        calls: list[tuple[list[str], dict]] = []
        selections = iter(indices)

        def factory(entries, **kwargs):
            calls.append((list(entries), kwargs))
            return _SelectedMenu(next(selections))

        with patch("sys.stdin", _ScriptedTerminal(answers)):
            with patch("punch.menu.TerminalMenu", side_effect=factory):
                yield calls

    @contextmanager
    def select_menu(self, *indices: int | None):
        """Supply terminal selections while retaining the real job/execution path."""
        with patch("sys.stdin", _ConfirmedTerminal()):
            with patch(
                "punch.menu.TerminalMenu",
                side_effect=[_SelectedMenu(index) for index in indices],
            ):
                yield

    def test_discover_jobs_lists_yaml_files_sorted(self) -> None:
        self.write_job("beta")
        self.write_job("alpha")
        self.assertEqual([path.stem for path in discover_jobs(self.root)], ["alpha", "beta"])

    def test_no_jobs_reports_and_returns_1(self) -> None:
        empty_dir = self.root / "empty"
        empty_dir.mkdir()
        with self.select_menu(0):
            rc = run_menu(empty_dir)
        self.assertEqual(rc, 1)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_run_menu_executes_selected_job_once(self) -> None:
        self.write_job("fixture", forward=["BASE_URL"])
        with self.select_menu(0, 0, 0, 0):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.fake_docker_calls()), 1)

    def test_interrupt_during_job_reports_clean_exit(self) -> None:
        self.write_job("fixture")
        stderr = io.StringIO()
        with self.select_menu(0, 0, 0):
            with patch("punch.menu.execute_job", side_effect=KeyboardInterrupt):
                with patch("sys.stderr", stderr):
                    rc = run_menu(self.root)

        self.assertEqual(rc, 130)
        self.assertEqual(stderr.getvalue(), "[punch] job interrupted.\n")
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_custom_base_url_is_forwarded_to_compose_run(self) -> None:
        self.write_job("fixture", forward=["BASE_URL"])
        with self.select_menu(0, 0, 1, 0):
            with patch("builtins.input", return_value="http://example.invalid"):
                rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn("BASE_URL=http://example.invalid", call)

    def write_pair(self) -> None:
        self.write_job("producer", produces={"orders": ["consumer"]})
        self.write_job("consumer", requires=["orders"])

    def test_declining_produce_prompt_runs_without_writing_data(self) -> None:
        self.write_pair()
        with patch.dict(os.environ, {"FAKE_DOCKER_STDOUT": "[DATA orders] 1"}):
            with self.select_menu(0, 1, 0):
                with patch("builtins.input", return_value="n") as prompt:
                    rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.fake_docker_calls()), 1)
        self.assertFalse((self.root / "data" / "orders.csv").exists())
        self.assertIn('Write "orders" data for consumer?', prompt.call_args_list[0].args[0])

    def test_accepting_produce_prompt_writes_dataset(self) -> None:
        self.write_pair()
        with patch.dict(os.environ, {"FAKE_DOCKER_STDOUT": "[DATA orders] 1"}):
            with self.select_menu(0, 1, 0):
                with patch("builtins.input", return_value="y"):
                    rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual((self.root / "data" / "orders.csv").read_text(encoding="utf-8"), "id\n1\n")

    def test_esc_on_producer_picker_cancels_menu_before_docker(self) -> None:
        self.write_pair()
        output = io.StringIO()
        with self.record_menus(0, 0, None) as calls, patch("sys.stdout", output):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        # top-level, job, producer picker — no target/options menus after Esc
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.fake_docker_calls(), [])
        self.assertIn("[punch] menu canceled.", output.getvalue())

    def test_switch_asks_to_write_like_a_direct_pick(self) -> None:
        self.write_job("a-producer", produces={"orders": ["consumer"]})
        self.write_job("consumer", requires=["orders"])
        self.write_job(
            "producer",
            forward=["BASE_URL"],
            produces={"orders": ["consumer"]},
            recommended=["orders"],
        )
        output = io.StringIO()
        with patch.dict(os.environ, {"FAKE_DOCKER_STDOUT": "[DATA orders] 1"}):
            # top-level, job (consumer=1), producer picker (producer=1), base URL (0)
            with self.record_menus(0, 1, 1, 0, 0) as calls, patch("sys.stdout", output):
                with patch("builtins.input", return_value="y") as prompt:
                    rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 5)
        entries, kwargs = calls[2]
        self.assertEqual(entries, ["a-producer", "producer  (recommended)"])
        self.assertEqual(kwargs["cursor_index"], 1)
        self.assertEqual(calls[3][1]["title"], "Pick a target:")
        self.assertIn('Write "orders" data for consumer?', prompt.call_args_list[0].args[0])
        [call] = self.fake_docker_calls()
        self.assertIn("/scripts/producer.js", call)
        self.assertEqual((self.root / "data" / "orders.csv").read_text(encoding="utf-8"), "id\n1\n")
        text = output.getvalue()
        self.assertNotIn("[punch] writing", text)
        self.assertIn("[punch] orders ready; run consumer next.", text)

    def test_declined_switch_write_prints_no_ready_hint(self) -> None:
        self.write_pair()
        output = io.StringIO()
        with patch.dict(os.environ, {"FAKE_DOCKER_STDOUT": "[DATA orders] 1"}):
            # top-level, job (consumer=0), producer picker (0)
            with self.record_menus(0, 0, 0, 0), patch("sys.stdout", output):
                with patch("builtins.input", return_value="n"):
                    rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.fake_docker_calls()), 1)
        self.assertFalse((self.root / "data" / "orders.csv").exists())
        self.assertNotIn("ready", output.getvalue())

    def test_optional_source_picker_default_runs_without_data_env(self) -> None:
        self.write_job("producer", produces={"orders": ["consumer"]})
        self.write_job("consumer", optional=["orders"])
        (self.root / "data").mkdir()
        (self.root / "data" / "orders.csv").write_text("id\n1\n", encoding="utf-8")
        with self.record_menus(0, 0, 0, 0) as calls:
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        entries, kwargs = calls[2]
        self.assertEqual(entries, ["default (built-in)", "data/orders.csv (1 row)"])
        self.assertEqual(kwargs["cursor_index"], 0)
        [call] = self.fake_docker_calls()
        self.assertFalse(any(argument.startswith("DATA_ORDERS_CSV=") for argument in call))

    def test_unavailable_source_picker_reports_terminal_needed(self) -> None:
        self.write_job("producer", produces={"orders": ["consumer"]})
        self.write_job("consumer", optional=["orders"])
        (self.root / "data").mkdir()
        (self.root / "data" / "orders.csv").write_text("id\n1\n", encoding="utf-8")
        errors = io.StringIO()
        menus = [_SelectedMenu(0), _SelectedMenu(0), NotImplementedError("TERM unset")]
        with patch("sys.stdin", _ConfirmedTerminal()), patch("sys.stderr", errors):
            with patch("punch.menu.TerminalMenu", side_effect=menus):
                rc = run_menu(self.root)
        self.assertEqual(rc, 1)
        self.assertIn("interactive menu requires a terminal.", errors.getvalue())
        self.assertEqual(self.fake_docker_calls(), [])

    def test_optional_source_picker_file_injects_data_env(self) -> None:
        self.write_job("producer", produces={"orders": ["consumer"]})
        self.write_job("consumer", optional=["orders"])
        (self.root / "data").mkdir()
        (self.root / "data" / "orders.csv").write_text("id\n1\n", encoding="utf-8")
        with self.record_menus(0, 0, 1, 0):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn("DATA_ORDERS_CSV=/scripts/data/orders.csv", call)

    def test_present_required_data_opens_no_picker(self) -> None:
        self.write_pair()
        (self.root / "data").mkdir()
        (self.root / "data" / "orders.csv").write_text("id\n1\n", encoding="utf-8")
        with self.record_menus(0, 0, 0) as calls:
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        [call] = self.fake_docker_calls()
        self.assertIn("/scripts/consumer.js", call)

    def test_plan_stop_without_cancel_fails_before_docker(self) -> None:
        self.write_job("consumer", requires=["orders"])
        self.write_job("producer", produces={"orders": ["consumer"]}, requires=["orders"])
        stderr = io.StringIO()
        # consumer=0, producer picker → producer (0), producer needs orders → producer again (0)
        with self.record_menus(0, 0, 0, 0) as calls, patch("sys.stderr", stderr):
            rc = run_menu(self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.fake_docker_calls(), [])
        self.assertIn("[punch] producer cycle: consumer → producer → producer", stderr.getvalue())

    def test_broken_catalog_fails_before_docker(self) -> None:
        self.write_job("producer", produces={"orders": ["ghost"]})
        with self.select_menu(0, 0):
            rc = run_menu(self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_current_target_defaults_to_docker_host_json_when_base_url_unset(self) -> None:
        self.write_job("fixture", forward=["BASE_URL"])
        os.environ.pop("BASE_URL", None)
        with self.select_menu(0, 0, 0, 0):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn(f"BASE_URL={DEFAULT_BASE_URL}", call)

    def test_env_base_url_takes_precedence_over_docker_host_json(self) -> None:
        self.write_job("fixture", forward=["BASE_URL"])
        with patch.dict(os.environ, {"BASE_URL": "http://current.invalid"}):
            with self.select_menu(0, 0, 0, 0):
                rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn("BASE_URL=http://current.invalid", call)

    def test_current_target_defaults_to_a_service_specific_host_json(self) -> None:
        """A job on a non-'k6' compose service (e.g. a browser variant)
        must not default to docker-host.json's BASE_URL — that file is only
        ever a valid target for the plain 'k6' service."""
        self.write_job("fixture", forward=["BASE_URL"], service="k6-browser")
        os.environ.pop("BASE_URL", None)
        with self.select_menu(0, 0, 0, 0):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn(f"BASE_URL={DEFAULT_BROWSER_BASE_URL}", call)

    def test_current_target_falls_back_to_docker_host_json_for_unknown_service(self) -> None:
        self.write_job("fixture", forward=["BASE_URL"], service="k6-otel")
        os.environ.pop("BASE_URL", None)
        with self.select_menu(0, 0, 0, 0):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertIn(f"BASE_URL={DEFAULT_BASE_URL}", call)

    def test_job_table_rows_are_the_selectable_entries(self) -> None:
        self.write_job(
            "cart-fulfill", produces={"carts": ["place-order"]}, description="Fills carts."
        )
        self.write_job("place-order", requires=["carts"])
        self.write_job("smoke")
        calls: list[tuple[list[str], str]] = []
        results = [_SelectedMenu(0), _SelectedMenu(None)]

        def fake_terminal_menu(entries, *, title, cursor_index=0):
            calls.append((entries, title))
            return results[len(calls) - 1]

        output = io.StringIO()
        with patch("sys.stdin", _ConfirmedTerminal()), patch("sys.stdout", output):
            with patch("punch.menu.TerminalMenu", side_effect=fake_terminal_menu):
                rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        rows, title = calls[1]
        for header in ("Name", "Description", "In", "Out"):
            self.assertIn(header, title)
        self.assertNotIn("Required Input", title)
        self.assertIn("Fills carts.", rows[0])
        self.assertIn("carts", rows[0])
        self.assertNotIn("→", rows[0])
        self.assertNotIn("place-order", rows[0])
        self.assertIn("carts", rows[1])
        self.assertNotIn("←", rows[1])
        self.assertEqual(rows[2].split()[0], "smoke")
        self.assertNotIn("Fills carts.", output.getvalue())

    def test_job_table_rows_fit_an_80_column_terminal(self) -> None:
        self.write_job(
            "purchase-flow-browser",
            description="Full purchase journey through a real Chromium tab.",
        )
        self.write_job("producer", produces={"orders": ["consumer"]})
        self.write_job("consumer", requires=["orders"])
        calls: list[tuple[list[str], str]] = []
        results = [_SelectedMenu(0), _SelectedMenu(None)]

        def fake_terminal_menu(entries, *, title, cursor_index=0):
            calls.append((entries, title))
            return results[len(calls) - 1]

        with patch("sys.stdin", _ConfirmedTerminal()):
            with patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 24))):
                with patch("punch.menu.TerminalMenu", side_effect=fake_terminal_menu):
                    rc = run_menu(self.root)

        self.assertEqual(rc, 0)
        rows, title = calls[1]
        header = title.splitlines()[1]
        for column in ("Name", "Description", "In", "Out"):
            self.assertIn(column, header)
        self.assertLessEqual(max(cell_len(line) for line in [header, *rows]), 78)

    def test_job_table_marks_optional_inputs(self) -> None:
        self.write_job("producer", produces={"owned-orders": ["consumer"]})
        self.write_job("other", produces={"carts": ["consumer"]})
        self.write_job("consumer", requires=["carts"], optional=["owned-orders"])
        calls: list[tuple[list[str], str]] = []
        results = [_SelectedMenu(0), _SelectedMenu(None)]

        def fake_terminal_menu(entries, *, title, cursor_index=0):
            calls.append((entries, title))
            return results[len(calls) - 1]

        with patch("sys.stdin", _ConfirmedTerminal()):
            with patch("shutil.get_terminal_size", return_value=os.terminal_size((160, 24))):
                with patch("punch.menu.TerminalMenu", side_effect=fake_terminal_menu):
                    rc = run_menu(self.root)

        self.assertEqual(rc, 0)
        rows, _title = calls[1]
        consumer = next(row for row in rows if row.startswith("consumer"))
        self.assertIn("carts, owned-orders?", consumer)

    def test_job_table_rows_fit_a_narrow_controlling_terminal(self) -> None:
        self.write_job(
            "wide-unicode-job",
            description="東京でコーヒーを淹れる ☕️",
        )
        calls: list[tuple[list[str], str]] = []
        results = [_SelectedMenu(0), _SelectedMenu(None)]

        def fake_terminal_menu(entries, *, title, cursor_index=0):
            calls.append((entries, title))
            return results[len(calls) - 1]

        with patch("sys.stdin", _SizedTerminal(40)):
            with patch("os.get_terminal_size", return_value=os.terminal_size((40, 24))):
                with patch("shutil.get_terminal_size", return_value=os.terminal_size((120, 24))):
                    with patch("punch.menu.TerminalMenu", side_effect=fake_terminal_menu):
                        rc = run_menu(self.root)

        self.assertEqual(rc, 0)
        rows, title = calls[1]
        header = title.splitlines()[1]
        self.assertEqual(header.count("│"), 3)
        self.assertEqual(rows[0].count("│"), 3)
        self.assertLessEqual(max(cell_len(line) for line in [header, *rows]), 38)

    def test_job_menu_flattens_control_whitespace_and_escapes_pipes(self) -> None:
        self.write_job(
            "fixture",
            description='"Coffee | tea\\nsecond\\tline"',
        )
        calls: list[tuple[list[str], str]] = []
        results = [_SelectedMenu(0), _SelectedMenu(None)]

        def fake_terminal_menu(entries, *, title, cursor_index=0):
            calls.append((entries, title))
            return results[len(calls) - 1]

        with patch("sys.stdin", _ConfirmedTerminal()):
            with patch("punch.menu.TerminalMenu", side_effect=fake_terminal_menu):
                rc = run_menu(self.root)

        self.assertEqual(rc, 0)
        rows, _ = calls[1]
        self.assertIn(r"Coffee \| tea second line", rows[0])
        self.assertFalse(any(character in rows[0] for character in "\n\r\t"))

    def test_invalid_job_error_stays_on_one_selectable_row(self) -> None:
        (self.root / "broken.yaml").write_text("apiVersion: [", encoding="utf-8")
        calls: list[tuple[list[str], str]] = []
        results = [_SelectedMenu(0), _SelectedMenu(None)]

        def fake_terminal_menu(entries, *, title, cursor_index=0):
            calls.append((entries, title))
            return results[len(calls) - 1]

        with patch("sys.stdin", _ConfirmedTerminal()):
            with patch("shutil.get_terminal_size", return_value=os.terminal_size((300, 24))):
                with patch("punch.menu.TerminalMenu", side_effect=fake_terminal_menu):
                    rc = run_menu(self.root)

        self.assertEqual(rc, 0)
        rows, _ = calls[1]
        self.assertFalse(any(character in rows[0] for character in "\n\r\t"))

    def test_monitoring_setup_is_a_stub(self) -> None:
        self.write_job("fixture")
        with self.select_menu(2):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_second_job_is_selected_from_sorted_menu(self) -> None:
        self.write_job("alpha")
        self.write_job("beta")
        with self.select_menu(0, 1, 0):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        calls = self.fake_docker_calls()
        self.assertEqual(len(calls), 1)
        [call] = calls
        self.assertIn("/scripts/beta.js", call)

    def test_canceling_top_level_menu_does_not_run_job(self) -> None:
        self.write_job("fixture")
        with self.select_menu(None):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_canceling_job_menu_does_not_run_job(self) -> None:
        self.write_job("fixture")
        with self.select_menu(0, None):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_canceling_target_menu_does_not_run_job(self) -> None:
        self.write_job("fixture", forward=["BASE_URL"])
        with self.select_menu(0, 0, None):
            rc = run_menu(self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_menu_without_terminal_fails_cleanly_before_docker(self) -> None:
        self.write_job("fixture")
        with patch("sys.stdin", _ConfirmedTerminal()):
            with patch("punch.menu.TerminalMenu") as menu_class:
                menu_class.return_value.show.side_effect = OSError("no terminal")
                rc = run_menu(self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_unsupported_terminal_fails_cleanly_before_docker(self) -> None:
        self.write_job("fixture")
        with patch("sys.stdin", _ConfirmedTerminal()):
            with patch("punch.menu.TerminalMenu", side_effect=NotImplementedError("TERM unset")):
                rc = run_menu(self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_redirected_stdin_cannot_skip_docker_confirmation(self) -> None:
        self.write_job("fixture")
        with patch("sys.stdin", io.StringIO()):
            with patch("punch.menu.TerminalMenu", side_effect=[_SelectedMenu(0), _SelectedMenu(0)]):
                rc = run_menu(self.root)
        self.assertEqual(rc, 1)
        self.assertEqual(self.fake_docker_calls(), [])

    def mount(self, path: Path) -> str:
        return f"{path.resolve()}:/punch/k6-config.json:ro"

    def assertRunsWithConfig(self, call: list[str], path: Path) -> None:
        self.assertIn(self.mount(path), call)
        self.assertEqual(call[-2:], ["--config", "/punch/k6-config.json"])

    # Load picker entries without a baseline: Default 0, Quick 1, Preset file 2, Build 3.
    # With a baseline: Default 0, Quick 1, Baseline 2, Preset file 3, Build 4.

    def run_with_load(self, *indices: int | None, answers=(), stdout=None):
        """Run the job menu; `indices` are the selections, `answers` the typed lines."""
        with self.record_menus(*indices) as calls:
            with patch("builtins.input", side_effect=list(answers)) as prompt:
                with patch("sys.stdout", stdout or io.StringIO()):
                    rc = run_menu(self.root, options_dir=self.root_options_dir())
        return rc, calls, prompt

    def sent_load(self, call: list[str]) -> dict[str, str]:
        return dict(part.split("=", 1) for part in call if part.startswith("PUNCH_LOAD"))

    def test_enter_on_the_load_picker_runs_default(self) -> None:
        self.write_job("fixture")
        rc, calls, _ = self.run_with_load(0, 0, 0)
        self.assertEqual(rc, 0)
        entries, options = calls[2]
        self.assertEqual(
            entries,
            [
                "Default (1 iteration)",
                "Quick check (5 iterations)",
                "Preset file...",
                "Build step by step...",
            ],
        )
        self.assertEqual(options["title"], "Load for fixture:")
        self.assertEqual(options["cursor_index"], 0)
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call), {})
        self.assertNotIn("--config", call)

    def test_quick_check_sends_the_quick_parameters(self) -> None:
        self.write_job("fixture")
        rc, _, _ = self.run_with_load(0, 0, 1)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call)["PUNCH_LOAD_ITERATIONS"], "5")

    def test_summary_is_printed_before_docker(self) -> None:
        self.write_job("fixture")
        output = io.StringIO()
        self.run_with_load(0, 0, 1, stdout=output)
        self.assertIn("[punch] load: quick: shared-iterations: 5 iterations", output.getvalue())

    def test_baseline_entry_is_absent_without_a_baseline(self) -> None:
        self.write_job("fixture")
        _, calls, _ = self.run_with_load(0, 0, 0)
        self.assertFalse(any(entry.startswith("Baseline") for entry in calls[2][0]))

    def test_baseline_entry_runs_the_baseline_config(self) -> None:
        baseline = self.write_options("5-vu-5m", CONSTANT_5_VUS_5M)
        self.write_job("fixture", config="options/5-vu-5m.json")
        rc, calls, _ = self.run_with_load(0, 0, 2)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[2][0][2], "Baseline (constant-vus: 5 VUs for 5m)")
        self.assertEqual(calls[2][1]["cursor_index"], 0)
        [call] = self.fake_docker_calls()
        self.assertRunsWithConfig(call, baseline)

    def test_preset_list_includes_custom_files(self) -> None:
        self.write_options("5-iterations", ITERATIONS_5)
        custom = self.root_options_dir() / "custom"
        custom.mkdir()
        (custom / "mine.json").write_text(json.dumps(CONSTANT_5_VUS_5M), encoding="utf-8")
        self.write_job("fixture")
        rc, calls, _ = self.run_with_load(0, 0, 2, 1)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[3][0], ["5-iterations", "custom/mine"])
        [call] = self.fake_docker_calls()
        self.assertRunsWithConfig(call, custom / "mine.json")

    def test_preset_file_without_presets_asks_again(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, calls, _ = self.run_with_load(0, 0, 2, 0)
        self.assertEqual(rc, 0)
        self.assertIn("no preset files", errors.getvalue())
        self.assertEqual(len(calls), 4)

    def test_unreadable_preset_asks_again(self) -> None:
        self.write_options("broken", "not json")
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, _, _ = self.run_with_load(0, 0, 2, 0, 0)
        self.assertEqual(rc, 0)
        self.assertIn("could not read k6 config", errors.getvalue())
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call), {})

    def test_reserved_preset_name_is_reported_and_asks_again(self) -> None:
        self.write_options("quick", ITERATIONS_5)
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, _, _ = self.run_with_load(0, 0, 2, 0)
        self.assertEqual(rc, 0)
        self.assertIn("reserved load name", errors.getvalue())

    def test_canceling_the_load_picker_does_not_run_job(self) -> None:
        self.write_job("fixture")
        rc, _, _ = self.run_with_load(0, 0, None)
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_docker_calls(), [])

    def test_default_options_dir_is_sibling_of_jobs_dir(self) -> None:
        jobs_dir = self.root / "jobs"
        jobs_dir.mkdir()
        import shutil

        shutil.copy(self.root / "docker-compose.yml", jobs_dir / "docker-compose.yml")
        (jobs_dir / "fixture.yaml").write_text(
            JOB_TEMPLATE.format(
                name="fixture",
                description="",
                service="k6",
                environment="  environment:\n    forward: [BASE_URL]\n",
                data="",
            ),
            encoding="utf-8",
        )
        options_dir = self.root / "options"
        options_dir.mkdir()
        preset = options_dir / "5-iterations.json"
        preset.write_text(json.dumps(ITERATIONS_5), encoding="utf-8")
        with self.select_menu(0, 0, 0, 2, 0):
            rc = run_menu(jobs_dir)
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertRunsWithConfig(call, preset)

    # Builder: executor index 2 is constant-vus (vus, duration); 0 is shared-iterations.

    def test_builder_asks_only_the_executors_values(self) -> None:
        self.write_job("fixture")
        rc, calls, prompt = self.run_with_load(0, 0, 3, 2, answers=["3", "2m", ""])
        self.assertEqual(rc, 0)
        self.assertEqual(calls[3][0][2], "Constant VUs for a duration               (constant-vus)")
        self.assertEqual(calls[3][1]["title"], "Executor:")
        self.assertEqual(len(calls[3][0]), 6)
        self.assertEqual(prompt.call_count, 3)  # vus, duration, then the save offer
        [call] = self.fake_docker_calls()
        self.assertEqual(
            self.sent_load(call),
            {
                "PUNCH_LOAD": "parameters",
                "PUNCH_LOAD_EXECUTOR": "constant-vus",
                "PUNCH_LOAD_VUS": "3",
                "PUNCH_LOAD_DURATION": "2m",
            },
        )

    def test_enter_on_a_k6_default_leaves_the_key_unset(self) -> None:
        self.write_job("fixture")
        rc, _, _ = self.run_with_load(0, 0, 3, 0, answers=["", "7", "", ""])
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertEqual(
            self.sent_load(call),
            {
                "PUNCH_LOAD": "parameters",
                "PUNCH_LOAD_EXECUTOR": "shared-iterations",
                "PUNCH_LOAD_ITERATIONS": "7",
            },
        )

    def test_builder_defaults_come_from_a_matching_baseline(self) -> None:
        self.write_options("5-vu-5m", CONSTANT_5_VUS_5M)
        self.write_job("fixture", config="options/5-vu-5m.json")
        # constant-vus matches the baseline: Enter keeps vus 5 and duration 5m.
        rc, _, prompt = self.run_with_load(0, 0, 4, 2, answers=["", "", ""])
        self.assertEqual(rc, 0)
        self.assertIn("[5]", prompt.call_args_list[0].args[0])
        self.assertIn("[5m]", prompt.call_args_list[1].args[0])
        [call] = self.fake_docker_calls()
        load = self.sent_load(call)
        self.assertEqual((load["PUNCH_LOAD_VUS"], load["PUNCH_LOAD_DURATION"]), ("5", "5m"))

    def test_builder_ignores_a_baseline_with_another_executor(self) -> None:
        self.write_options("5-vu-5m", CONSTANT_5_VUS_5M)
        self.write_job("fixture", config="options/5-vu-5m.json")
        _, _, prompt = self.run_with_load(0, 0, 4, 0, answers=["", "", "", ""])
        self.assertIn("[1]", prompt.call_args_list[0].args[0])
        self.assertNotIn("[5]", prompt.call_args_list[0].args[0])

    def test_required_value_is_asked_again_until_valid(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, _, prompt = self.run_with_load(0, 0, 3, 2, answers=["", "", "2 minutes", "2m", ""])
        self.assertEqual(rc, 0)
        self.assertIn("--duration is required", errors.getvalue())
        self.assertIn("--duration must be a positive duration", errors.getvalue())
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call)["PUNCH_LOAD_DURATION"], "2m")

    def test_invalid_count_is_asked_again(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, _, _ = self.run_with_load(0, 0, 3, 2, answers=["zero", "4", "1m", ""])
        self.assertEqual(rc, 0)
        self.assertIn("--vus must be a whole number", errors.getvalue())
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call)["PUNCH_LOAD_VUS"], "4")

    def test_stages_are_entered_one_pair_at_a_time(self) -> None:
        self.write_job("fixture")
        # ramping-vus (index 3): startVUs, then stages 30s:5, 1m:0, empty.
        rc, _, _ = self.run_with_load(0, 0, 3, 3, answers=["", "30s:5", "1m:0", "", ""])
        self.assertEqual(rc, 0)
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call)["PUNCH_LOAD_STAGES"], "30s:5,1m:0")

    def test_a_bad_stage_pair_is_asked_again(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, _, _ = self.run_with_load(0, 0, 3, 3, answers=["", "30s", "30s:5", "", ""])
        self.assertEqual(rc, 0)
        self.assertIn("<duration>:<target>", errors.getvalue())
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call)["PUNCH_LOAD_STAGES"], "30s:5")

    def test_empty_stages_are_asked_again_when_required(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, _, _ = self.run_with_load(0, 0, 3, 3, answers=["", "", "30s:5", "", ""])
        self.assertEqual(rc, 0)
        self.assertIn("at least one stage is required", errors.getvalue())

    def test_max_vus_below_pre_allocated_asks_max_vus_again(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        answers = ["2m", "10", "", "20", "5", "30"]  # max VUs 5 fails, then 30
        # constant-arrival-rate (index 4): duration, rate, timeUnit, preAllocatedVUs, maxVUs.
        with patch("sys.stderr", errors):
            rc, _, _ = self.run_with_load(0, 0, 3, 4, answers=[*answers, ""])
        self.assertEqual(rc, 0)
        self.assertIn("--max-vus must be at least --pre-allocated-vus", errors.getvalue())
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call)["PUNCH_LOAD_MAX_VUS"], "30")

    def test_a_builder_load_k6_would_reject_returns_to_the_load_list(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        # shared-iterations (index 0): vus 5, iterations and maxDuration left unset.
        with patch("sys.stderr", errors):
            rc, calls, _ = self.run_with_load(0, 0, 3, 0, 0, answers=["5", "", ""])
        self.assertEqual(rc, 0)
        self.assertIn("--iterations must be at least --vus", errors.getvalue())
        self.assertEqual(calls[4][1]["title"], "Load for fixture:")
        [call] = self.fake_docker_calls()
        self.assertEqual(self.sent_load(call), {})

    def test_builder_run_without_a_summary_stops_before_docker(self) -> None:
        self.write_job("fixture")
        path = self.root / "fixture.yaml"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("  outputs:\n    summary:\n      path: summary.json\n", ""))
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, calls, _ = self.run_with_load(0, 0, 1)
        self.assertEqual(rc, 1)
        self.assertIn("needs outputs.summary", errors.getvalue())
        self.assertEqual(self.fake_docker_calls(), [])

    def test_default_load_runs_without_a_summary(self) -> None:
        self.write_job("fixture")
        path = self.root / "fixture.yaml"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("  outputs:\n    summary:\n      path: summary.json\n", ""))
        rc, _, _ = self.run_with_load(0, 0, 0)
        self.assertEqual(rc, 0)

    def custom_file(self, name: str) -> Path:
        return self.root_options_dir() / "custom" / f"{name}.json"

    def test_save_writes_the_recorded_scenario(self) -> None:
        self.write_job("fixture")
        output = io.StringIO()
        rc, _, _ = self.run_with_load(0, 0, 3, 2, answers=["3", "2m", "my-load"], stdout=output)
        self.assertEqual(rc, 0)
        recorded = json.loads((self.root / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(
            json.loads(self.custom_file("my-load").read_text(encoding="utf-8")),
            {"scenarios": {"default": recorded["punchLoad"]["scenario"]}},
        )
        self.assertEqual(
            recorded["punchLoad"]["scenario"],
            {"executor": "constant-vus", "vus": 3, "duration": "2m"},
        )
        self.assertIn("--config custom/my-load.json", output.getvalue())

    def test_save_keeps_the_browser_option_the_script_recorded(self) -> None:
        self.write_job("fixture")
        recorded = {"executor": "constant-vus", "vus": 1, "duration": "1m"}
        recorded["options"] = {"browser": {"type": "chromium"}}

        real = self.root / "summary.json"

        def write_summary(*args, **kwargs):
            real.write_text(
                json.dumps({"punchLoad": {"source": "parameters", "scenario": recorded}}),
                encoding="utf-8",
            )

        from punch import menu

        with patch.object(menu, "_recorded_scenario", return_value=recorded):
            self.run_with_load(0, 0, 3, 2, answers=["1", "1m", "browser-load"])
        saved = json.loads(self.custom_file("browser-load").read_text(encoding="utf-8"))
        self.assertEqual(
            saved["scenarios"]["default"]["options"], {"browser": {"type": "chromium"}}
        )

    def test_save_refuses_an_existing_name(self) -> None:
        self.write_job("fixture")
        custom = self.root_options_dir() / "custom"
        custom.mkdir(parents=True)
        existing = custom / "taken.json"
        existing.write_text("keep", encoding="utf-8")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            self.run_with_load(0, 0, 3, 2, answers=["3", "2m", "taken", ""])
        self.assertEqual(existing.read_text(encoding="utf-8"), "keep")
        self.assertIn("already exists", errors.getvalue())

    def test_save_refuses_an_invalid_name(self) -> None:
        self.write_job("fixture")
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            self.run_with_load(0, 0, 3, 2, answers=["3", "2m", "../Evil", "ok-name"])
        self.assertIn("use only a-z", errors.getvalue())
        self.assertTrue(self.custom_file("ok-name").exists())
        self.assertFalse((self.root_options_dir() / "Evil.json").exists())

    def test_empty_name_skips_the_save(self) -> None:
        self.write_job("fixture")
        self.run_with_load(0, 0, 3, 2, answers=["3", "2m", ""])
        self.assertFalse((self.root_options_dir() / "custom").exists())

    def test_no_save_offer_after_a_quick_run(self) -> None:
        self.write_job("fixture")
        _, _, prompt = self.run_with_load(0, 0, 1)
        prompt.assert_not_called()

    def test_no_save_offer_after_a_failed_run(self) -> None:
        self.write_job("fixture")
        with patch.dict(os.environ, {"FAKE_DOCKER_EXIT_CODE": "1"}):
            rc, _, prompt = self.run_with_load(0, 0, 3, 2, answers=["3", "2m"])
        self.assertEqual(rc, 1)
        self.assertEqual(prompt.call_count, 2)

    SIZED_PRODUCER = {"iterationSeconds": 1, "maxSeconds": 270}

    def write_sized_pair(self, *, presets: bool = True) -> None:
        self.write_job(
            "producer",
            forward=["BASE_URL"],
            produces={"orders": ["consumer"]},
            sizing=self.SIZED_PRODUCER,
        )
        self.write_job(
            "consumer",
            forward=["BASE_URL"],
            requires=["orders"],
            sizing={"margin": 0.15},
        )
        if presets:
            self.write_options("5-iterations", ITERATIONS_5)
            self.write_options("5-vu-5m", CONSTANT_5_VUS_5M)

    @staticmethod
    def orders_stdout(count: int) -> str:
        return "|".join(f"[DATA orders] {index}" for index in range(1, count + 1))

    def run_sized(self, *indices: int | None, rows: int = 6):
        output = io.StringIO()
        environment = {"FAKE_DOCKER_STDOUT": self.orders_stdout(rows)}
        with patch.dict(os.environ, environment):
            with self.record_menus(*indices) as calls, patch("sys.stdout", output):
                with patch("builtins.input", return_value="n") as prompt:
                    rc = run_menu(
                        self.root, options_dir=self.root_options_dir(), state_dir=self.state_dir
                    )
        return rc, calls, output.getvalue(), prompt

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    def assertSizedRun(self, call: list[str], iterations: int, vus: int = 1) -> None:
        self.assertNotIn("--config", call)
        variables = dict(part.split("=", 1) for part in call if part.startswith("PUNCH_LOAD"))
        self.assertEqual(
            variables,
            {
                "PUNCH_LOAD": "parameters",
                "PUNCH_LOAD_EXECUTOR": "shared-iterations",
                "PUNCH_LOAD_VUS": str(vus),
                "PUNCH_LOAD_ITERATIONS": str(iterations),
                "PUNCH_LOAD_MAX_DURATION": "300s",
            },
        )
        self.assertFalse((self.state_dir / "k6-config-producer.json").exists())

    def test_sized_run_passes_producer_parameters_without_asking(self) -> None:
        self.write_sized_pair()
        # top-level, job (producer=1), base URL (0), mode (size=1), preset (5-iterations=0)
        rc, calls, text, prompt = self.run_sized(0, 1, 0, 1, 1)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 5)
        self.assertEqual(calls[3][0], ["Options as usual", "Size for a target job"])
        self.assertEqual(calls[3][1]["title"], "Load options:")
        self.assertEqual(
            calls[4][0],
            [
                "Default (1 iteration)",
                "Quick check (5 iterations)",
                "Preset file...",
                "Build step by step...",
            ],
        )
        self.assertEqual(calls[4][1]["title"], "Load for consumer:")
        self.assertEqual(calls[4][1]["cursor_index"], 0)
        prompt.assert_not_called()
        [call] = self.fake_docker_calls()
        self.assertSizedRun(call, 6)
        self.assertEqual(
            (self.root / "data" / "orders.csv").read_text(encoding="utf-8"),
            "id\n1\n2\n3\n4\n5\n6\n",
        )
        for line in (
            '[punch] sizing for consumer ("orders")',
            "[punch] sizing producer for consumer (quick: shared-iterations: 5 iterations shared by 1 VU (max 5m))",
            "  rows needed   : 5  (quick: shared-iterations: 5 iterations shared by 1 VU (max 5m))",
            "  margin 15%   : 6 producer iterations",
            "  producer VUS  : 1  (~6s of 270s budget)",
            '[punch] writing "orders" (sized for consumer)',
            "[punch] orders ready (6 rows); run consumer next with --quick.",
        ):
            self.assertIn(line, text)
        self.assertNotIn("warning", text)

    def test_target_baseline_sizes_the_producer_for_it(self) -> None:
        self.write_sized_pair()
        self.write_job(
            "consumer",
            forward=["BASE_URL"],
            requires=["orders"],
            sizing={"iterationSeconds": 2, "margin": 0.15},
            config="options/5-vu-5m.json",
        )
        # target load picker: Default 0, Quick 1, Baseline 2
        rc, calls, _, _ = self.run_sized(0, 1, 0, 1, 2, rows=863)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[4][0][2], "Baseline (constant-vus: 5 VUs for 5m)")
        self.assertEqual(calls[4][1]["cursor_index"], 0)
        [call] = self.fake_docker_calls()
        self.assertSizedRun(call, 863, vus=4)

    def test_not_estimable_target_load_prints_the_reason_and_re_asks(self) -> None:
        self.write_sized_pair()
        self.write_job(
            "consumer",
            forward=["BASE_URL"],
            requires=["orders"],
            sizing={"margin": 0.15},
            config="options/5-vu-5m.json",
        )
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            rc, calls, _, _ = self.run_sized(0, 1, 0, 1, 2, 1)
        self.assertEqual(rc, 0)
        self.assertIn("consumer declares no sizing.iterationSeconds", errors.getvalue())
        self.assertEqual(len(calls), 6)
        self.assertEqual(calls[5][1]["title"], "Load for consumer:")
        [call] = self.fake_docker_calls()
        self.assertSizedRun(call, 6)

    def test_esc_on_target_preset_cancels_before_docker(self) -> None:
        self.write_sized_pair()
        rc, _, text, _ = self.run_sized(0, 1, 0, 1, None)
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_docker_calls(), [])
        self.assertIn("[punch] menu canceled.", text)

    def test_shortfall_warns_and_keeps_exit_code(self) -> None:
        self.write_sized_pair()
        rc, _, text, _ = self.run_sized(0, 1, 0, 1, 1, rows=3)
        self.assertEqual(rc, 0)
        self.assertIn('[punch] warning: "orders" has 3 rows; consumer needs 5', text)
        self.assertIn("[punch] orders ready (3 rows); run consumer next with --quick.", text)

    def test_options_as_usual_keeps_preset_and_produce_prompt(self) -> None:
        self.write_sized_pair()
        # mode (usual=0), load picker (Preset file = 2), preset (5-iterations = 0)
        rc, calls, text, prompt = self.run_sized(0, 1, 0, 0, 2, 0)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[4][1]["title"], "Load for producer:")
        self.assertEqual(calls[5][0], ["5-iterations", "5-vu-5m"])
        self.assertIn('Write "orders" data for consumer?', prompt.call_args_list[0].args[0])
        [call] = self.fake_docker_calls()
        self.assertRunsWithConfig(call, self.root_options_dir() / "5-iterations.json")
        self.assertNotIn("[punch] sizing", text)

    def test_switched_producer_gets_the_same_mode_picker(self) -> None:
        self.write_sized_pair()
        # top-level, job (consumer=0), producer picker (0), base URL (0), mode (1), preset (0)
        rc, calls, text, prompt = self.run_sized(0, 0, 0, 0, 1, 1)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[4][0], ["Options as usual", "Size for a target job"])
        prompt.assert_not_called()
        [call] = self.fake_docker_calls()
        self.assertIn("/scripts/producer.js", call)
        self.assertSizedRun(call, 6)
        self.assertIn("[punch] orders ready (6 rows); run consumer next with --quick.", text)
        self.assertNotIn("[punch] orders ready; run consumer next.", text)

    def test_target_picker_lists_each_sized_target(self) -> None:
        self.write_sized_pair()
        self.write_job(
            "producer",
            forward=["BASE_URL"],
            produces={"orders": ["consumer", "other"]},
            sizing=self.SIZED_PRODUCER,
        )
        self.write_job(
            "other",
            forward=["BASE_URL"],
            requires=["orders"],
            sizing={},
        )
        # jobs sorted: consumer, other, producer=2; target picker other=1; Quick check=1
        rc, calls, text, _ = self.run_sized(0, 2, 0, 1, 1, 1, rows=5)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[4][0], ['"orders" for consumer', '"orders" for other'])
        self.assertEqual(calls[4][1]["title"], "Size for which target?")
        [call] = self.fake_docker_calls()
        self.assertSizedRun(call, 5)  # other: margin 0
        self.assertIn("[punch] orders ready (5 rows); run other next with --quick.", text)

    def write_chain(self, *, options: bool = True) -> None:
        """cart writes carts for orders; orders writes orders for status."""
        self.write_job("cart", produces={"carts": ["orders"]}, sizing=self.SIZED_PRODUCER)
        self.write_job(
            "orders",
            requires=["carts"],
            produces={"orders": ["status"]},
            sizing={**self.SIZED_PRODUCER, "margin": 0.15},
        )
        self.write_job("status", forward=["BASE_URL"], requires=["orders"], sizing={"margin": 0.15})
        if options:
            self.write_options("5-iterations", ITERATIONS_5)
            self.write_options("5-vu-5m", CONSTANT_5_VUS_5M)

    def run_workflow_menu(self, *indices: int | None, inputs=("", "y"), build=()):
        output = io.StringIO()
        by_script = {
            "/scripts/cart.js": "|".join(f"[DATA carts] {n}" for n in range(1, 8)),
            "/scripts/orders.js": "|".join(f"[DATA orders] {n}" for n in range(1, 7)),
        }
        with patch.dict(os.environ, {"FAKE_DOCKER_STDOUT_BY_SCRIPT": json.dumps(by_script)}):
            # answers="": every delete prompt reads an empty line (no).
            with self.record_menus(*indices, answers="") as calls, patch("sys.stdout", output):
                with patch("builtins.input", side_effect=[*build, *inputs]):
                    rc = run_menu(
                        self.root, options_dir=self.root_options_dir(), state_dir=self.state_dir
                    )
        return rc, calls, output.getvalue()

    def read_state(self, name: str):
        return json.loads((self.state_dir / name).read_text(encoding="utf-8"))

    def test_workflow_menu_runs_a_sized_three_step_workflow(self) -> None:
        self.write_chain()
        # top-level (Run workflow=1), cart (0), orders (0), status (0), Quick check (1)
        rc, calls, text = self.run_workflow_menu(1, 0, 0, 0, 1)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], ["Run job", "Run workflow", "Monitoring setup"])
        self.assertTrue(calls[1][1]["title"].startswith("Step 1:\n"))
        self.assertEqual(len(calls[1][0]), 1)  # only cart starts a workflow
        self.assertEqual(calls[2][0], ["orders  reads carts"])
        self.assertEqual(calls[2][1]["title"], "Step 2, after cart:")
        self.assertEqual(calls[3][0], ["status  reads orders", "Done (2 steps)"])
        self.assertEqual(calls[3][1]["title"], "Step 3, after orders:")
        self.assertEqual(calls[4][0][:2], ["Default (1 iteration)", "Quick check (5 iterations)"])
        self.assertEqual(calls[4][1]["title"], "Load for status (last step):")
        self.assertEqual(calls[4][1]["cursor_index"], 0)
        self.assertIn("[punch] no job reads what status writes; the workflow has 3 steps", text)
        for line in (
            "Punch workflow plan",
            "  step 1  cart    auto: sized for step 2 (7 iterations, 1 VU)  (writes carts)",
            "  step 2  orders  auto: sized for step 3 (6 iterations, 1 VU)  "
            "(reads carts from step 1; writes orders)",
            "  step 3  status  quick: shared-iterations: 5 iterations shared "
            "by 1 VU (max 5m)  (reads orders from step 2)",
            f"  BASE_URL  k6: {DEFAULT_BASE_URL}",
        ):
            self.assertIn(line, text)
        cart, orders, status = self.fake_docker_calls()
        self.assertIn("/scripts/cart.js", cart)
        self.assertSizedRun(cart, 7)
        self.assertSizedRun(orders, 6)
        self.assertEqual(self.sent_load(status)["PUNCH_LOAD_ITERATIONS"], "5")
        self.assertNotIn("--config", status)
        self.assertIn(f"BASE_URL={DEFAULT_BASE_URL}", status)
        evidence = self.read_state("punch-workflow.json")
        self.assertTrue(evidence["passed"])
        self.assertEqual(
            [step["rows"] for step in evidence["steps"]], [{"carts": 7}, {"orders": 6}, {}]
        )

    def test_done_ends_the_workflow_after_two_steps(self) -> None:
        self.write_chain()
        # top-level (1), cart (0), orders (0), Done (1), 5-iterations (1)
        rc, calls, text = self.run_workflow_menu(1, 0, 0, 1, 1)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[4][1]["title"], "Load for orders (last step):")
        self.assertIn(
            "  step 1  cart    auto: sized for step 2 (6 iterations, 1 VU)  (writes carts)", text
        )
        self.assertEqual(len(self.fake_docker_calls()), 2)

    def test_without_data_sizing_every_step_runs_the_picked_load(self) -> None:
        self.write_chain()
        rc, _calls, _text = self.run_workflow_menu(1, 0, 0, 0, 1, inputs=("n", "y"))
        self.assertEqual(rc, 0)
        calls = self.fake_docker_calls()
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assertEqual(self.sent_load(call)["PUNCH_LOAD_ITERATIONS"], "5")
            self.assertNotIn("--config", call)
        self.assertFalse((self.state_dir / "k6-config-cart.json").exists())

    def test_workflow_sizing_off_passes_named_loads_by_name(self) -> None:
        self.write_options("5-vu-5m", CONSTANT_5_VUS_5M)
        self.write_job("cart", produces={"carts": ["orders"]}, config="options/5-vu-5m.json")
        self.write_job("orders", requires=["carts"], config="options/5-vu-5m.json")
        # top-level, cart, orders, Baseline (2 with a baseline)
        with patch("punch.menu.plan_workflow", wraps=plan_workflow) as planned:
            rc, _calls, _text = self.run_workflow_menu(1, 0, 0, 2, inputs=("n", "n"))
        self.assertEqual(rc, 0)
        self.assertEqual(planned.call_args.args[1], ["baseline", "baseline"])

    def test_workflow_sizing_off_shares_a_built_load_object(self) -> None:
        self.write_chain()
        with patch("punch.menu.plan_workflow", wraps=plan_workflow) as planned:
            # top-level, cart, orders, status, Build (3), executor constant-vus (2)
            self.run_workflow_menu(1, 0, 0, 0, 3, 2, inputs=("n", "n"), build=("2", "1m"))
        loads = planned.call_args.args[1]
        self.assertEqual(len(loads), 3)
        self.assertIs(loads[0], loads[2])
        self.assertEqual(loads[0].name, "parameters")

    def test_workflow_sizing_on_sizes_every_earlier_step(self) -> None:
        self.write_chain()
        with patch("punch.menu.plan_workflow", wraps=plan_workflow) as planned:
            self.run_workflow_menu(1, 0, 0, 0, 1, inputs=("", "n"))
        self.assertEqual(planned.call_args.args[1][:2], ["auto", "auto"])
        self.assertEqual(planned.call_args.args[1][2].name, "quick")

    def test_default_load_on_the_last_step_sizes_earlier_steps_for_it(self) -> None:
        self.write_chain(options=False)
        # top-level (1), cart (0), orders (0), status (0), Default (0)
        rc, calls, text = self.run_workflow_menu(1, 0, 0, 0, 0)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 5)
        self.assertIn(
            f"  step 3  status  {load_summary(DEFAULT_LOAD)}  (reads orders from step 2)", text
        )
        # status's script options run 1 iteration: orders ceil(1 x 1.15) = 2, cart 3.
        cart, orders, _ = self.fake_docker_calls()
        self.assertSizedRun(orders, 2)
        self.assertSizedRun(cart, 3)
        *_, status = self.fake_docker_calls()
        self.assertNotIn("--config", status)

    def test_declining_the_plan_runs_nothing(self) -> None:
        self.write_chain()
        rc, _calls, text = self.run_workflow_menu(1, 0, 0, 0, 1, inputs=("", "n"))
        self.assertEqual(rc, 0)
        self.assertEqual(self.fake_docker_calls(), [])
        self.assertIn("[punch] workflow not run.", text)
        self.assertFalse((self.state_dir / "punch-workflow.json").exists())

    def test_esc_on_a_step_picker_cancels_the_menu(self) -> None:
        self.write_chain()
        rc, calls, text = self.run_workflow_menu(1, 0, None)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.fake_docker_calls(), [])
        self.assertIn("[punch] menu canceled.", text)

    def test_a_catalog_without_links_offers_no_workflow(self) -> None:
        self.write_job("fixture")
        rc, calls, text = self.run_workflow_menu(1)
        self.assertEqual(rc, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn(f"[punch] no job in {self.root} writes data another job reads", text)

    def test_interrupt_during_a_workflow_step_exits_130_with_evidence(self) -> None:
        self.write_chain()
        with patch("punch.workflow.execute_job", side_effect=KeyboardInterrupt):
            with patch("sys.stderr", io.StringIO()):
                rc, _calls, _text = self.run_workflow_menu(1, 0, 0, 0, 1)
        self.assertEqual(rc, 130)
        evidence = self.read_state("punch-workflow.json")
        self.assertEqual(evidence["outcome"], "interrupted")
        self.assertEqual(
            [step["status"] for step in evidence["steps"]], ["interrupted", "skipped", "skipped"]
        )


class _SelectedMenu:
    def __init__(self, index: int | None) -> None:
        self.index = index

    def show(self) -> int | None:
        return self.index


class _ConfirmedTerminal(io.StringIO):
    def __init__(self) -> None:
        super().__init__("yes\n")

    def isatty(self) -> bool:
        return True


class _ScriptedTerminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class _SizedTerminal(_ConfirmedTerminal):
    def __init__(self, columns: int) -> None:
        super().__init__()
        self.columns = columns

    def fileno(self) -> int:
        return 123


if __name__ == "__main__":
    unittest.main()
