# k6-ts-docker

Punch (`bin/punch`, `src/punch/`) turns one declarative Punch job (a YAML
file) into one Docker Compose run of k6. This repository also carries TypeScript k6 tests and
a small reference app so the whole pipeline runs end to end, locally and in
GitHub Actions.

```
TypeScript source  →  esbuild (inside Docker)  →  k6 image  →  run  →  reports
```

## Quick start

Host needs Docker, Python 3.10+, and the pinned `requirements.txt`. No Node or
k6. `punch run` never installs dependencies or builds images.

```bash
python3 -m pip install -r requirements.txt
docker compose build
./bin/punch doctor
./bin/punch run smoke
```

## Commands

| Command | Does |
|---|---|
| `punch doctor` | Check Docker, Compose, Python, and the bundled jobs |
| `punch run <name\|path.yaml>` | Run one bundled job or any job YAML |
| `punch run all` | Run every bundled job in order; skips one whose required environment is unset |
| `punch menu [jobs-dir]` | Pick and run a job, or a Punch workflow of jobs, interactively (default: `jobs/k6/`) |
| `punch clean` | `docker compose down --volumes --remove-orphans` |

`punch run` flags:

| Flag | Effect |
|---|---|
| `--quick` | The `quick` load: 1 VU sharing 5 iterations, `maxDuration` 5m |
| `--baseline` | The job's `spec.k6.baseline` JSON |
| `--config <value>` | A named load (`default`, `quick`, `baseline`) or a k6 options JSON path |
| `--executor <name>` plus value flags | A load from parameters; see [Load](#load) |
| `--produce <dataset\|all>` | Write a declared dataset; repeatable. Without it nothing is written |
| `--data <dataset>=<path\|default>` | Read a dataset from another file beneath `spec.data.directory`, or use an optional dataset's built-in default |
| `--size-for <target>` | Size this producer run for `<target>`; implies `--produce` for the datasets it feeds |
| `--no-input` | Never open the data-source or producer pickers |
| `--collect-logs` | After the run, write service logs to `reports/logs/` |
| `--keep-going` | With `all`, continue after a failure |

`--produce`, `--data`, and `--size-for` apply to one job, not `all`.
`./bin/test-smoke`, `test-gate`, `test-journey`, `test-suite`, `build`, and
`clean` are thin wrappers over `punch run` and `docker compose`.

## Job YAML

```yaml
apiVersion: punch/v1
kind: K6Job
metadata:
  name: orders
  description: Create orders.
spec:
  workingDirectory: ../..                       # every path below resolves beneath it
  compose: { file: docker-compose.yml, service: k6 }
  k6:
    script: /scripts/orders.js
    baseline: options/baseline/orders.json      # optional: the job's own load, for --baseline
  environment: { forward: [BASE_URL], required: [BASE_URL] }
  sizing:                                       # optional
    iterationSeconds: 1.0                       # one iteration on one VU
    maxSeconds: 270                             # time budget when sized as a producer
    margin: 0.15                                # extra rows when sized for as a target
  data:                                         # optional
    directory: data                             # host dir
    mountedAt: /scripts/data                    # same dir inside the container
    produces:
      - { dataset: orders, columns: [orderId], targets: [order-status], recommended: true }
    requires: [carts]                           # must have rows before Docker starts
    optional: [extras]                          # used when present, skipped otherwise
```

Loading is strict: unknown or duplicate keys, bad names, missing files, and
paths escaping `workingDirectory` fail before any run. Every YAML in one
directory forms a catalog; Punch checks that targets exist and consume the
dataset, every required dataset has a producer, and producers of a dataset
agree on columns. Bundled jobs declare no data.

### Load

Every run applies exactly one load. Without a load flag it is `default`: one
iteration on one VU (`per-vu-iterations`, `maxDuration` 10m), the same as a
plain `k6 run`. The flags `--quick`, `--baseline`, `--config`, and
`--executor` are mutually exclusive.

| Load | Definition | Reaches k6 as |
|---|---|---|
| `default` | `per-vu-iterations`, 1 VU, 1 iteration, `maxDuration` 10m | No variables; the script's `loadOptions` returns it |
| `quick` | `shared-iterations`, 1 VU, 5 iterations, `maxDuration` 5m | `PUNCH_LOAD_*` variables |
| `baseline` | The JSON `spec.k6.baseline` names | `k6 run --config` |
| Parameters | `--executor <name>` plus the value flags that executor accepts | `PUNCH_LOAD_*` variables |
| Preset or custom config | A k6 options JSON, chosen with `--config` (a menu preset from `options/` beside the jobs directory) | `k6 run --config` |

`default`, `quick`, and `baseline` are reserved: the menu's preset list, and
`--config` resolved against an options directory, fail when that directory
holds a file named after one. A job without `spec.k6.baseline`
rejects `--baseline` with a message naming the key, and `spec.k6.config` fails
to load with a message naming `spec.k6.baseline`.

**Parameters.** `--executor` takes one of the six k6 executors. Each executor
accepts only its own value flags (`--vus`, `--iterations`, `--max-duration`,
`--duration`, `--start-vus`, `--stages`, `--rate`, `--start-rate`,
`--time-unit`, `--pre-allocated-vus`, `--max-vus`); Punch rejects any other
before Docker starts. It sets `PUNCH_LOAD=parameters`, `PUNCH_LOAD_EXECUTOR`,
and one `PUNCH_LOAD_*` variable per value. The shared function `loadOptions`
(`src/tests/support/load.ts`) reads them and builds the scenario, so a script
exports `options = loadOptions()` and no `scenarios`, `vus`, `iterations`,
`duration`, or `stages` of its own. `loadOptions` also records the applied
load as `punchLoad` in the summary.

**JSON loads.** Punch bind-mounts the JSON read-only at
`/punch/k6-config.json`, appends `--config /punch/k6-config.json`, and sets
`PUNCH_LOAD=config`, which makes `loadOptions` return `{}` so the JSON
applies. k6 lets script options override a config file, so a script must not
export its own load keys.

**Proof.** A run from parameters needs `outputs.summary` in the job. Punch
reads the summary afterward and fails the run with "the script did not apply
the load parameters" when `punchLoad` disagrees with what it passed.

**Menu.** `Run job` offers `Default`, `Quick check`, `Baseline` (when the job
declares one), the presets, and a step-by-step builder that asks only the
questions the chosen executor needs. A passed builder load can be saved as
`options/custom/<name>.json`.

### Datasets

- **Produce.** A producer prints `[DATA <dataset>] <csv row>` on stdout. Rows
  are written to `<directory>/<dataset>.csv` (header from `columns`) only with
  `--produce`, only after a successful run with ≥ 1 valid row, and atomically,
  so a failed run keeps the previous file. Stderr is never harvested.
- **Consume.** Each required dataset needs ≥ 1 row before Docker starts, or
  the run fails naming its producers. Punch injects
  `DATA_<DATASET>_CSV=<container path>`. An optional dataset with no rows is
  left unset and Punch prints
  `[punch] optional dataset "<name>" not used — scenario uses its default`.
  Interactive runs offer to delete consumed data; non-interactive runs keep it.
- **Pickers (terminal only).** Before Docker, each optional dataset with more
  than one source offers `default (built-in)` or its file. When a dataset the
  run reads has no rows, a list of its producers opens (the `recommended` one
  preselected, ones missing required environment tagged `needs <VAR>`);
  picking one runs that producer instead (`punch run` writes its dataset; the
  menu asks first), still one Compose run, and Punch names the job to run
  next. Esc cancels; `--no-input` skips pickers.
- **Sizing for a target.** A producer with `spec.sizing` can be sized for any
  `targets` job that also declares it. Punch reads the target's load (any
  single-scenario load: parameters, a named load, or a JSON), estimates the
  rows one target run reads, adds the target's `margin`, and runs the producer
  as `shared-iterations` load parameters with enough VUs to finish inside
  `maxSeconds` (its `maxDuration` is `maxSeconds` plus 30 s). Estimates use
  iteration counts, or `sizing.iterationSeconds` for `constant-vus` and
  `ramping-vus`, or the rate for the arrival-rate executors; an arrival-rate
  estimate is an upper bound. No JSON is written. Menu:
  `Size for a target job`; CLI: `--size-for <target>`, with the target's load from the same load
  flags (`default` when none). A load with more than one scenario is not
  sizable. Fewer rows than needed prints a warning; the exit code is
  unchanged.
- **Workflows (menu only).** `Run workflow` builds a Punch workflow one step
  at a time: step 1 from the jobs that need no earlier step, then only jobs
  that read what the previous step writes, with `Done` from step 3 on. The
  last step runs the picked options. With data sizing on (the default), every
  earlier step is sized for the step after it, resolving from the last step
  back; with it off, every step runs the picked options. Each step is one
  Compose run that reads its data from the step that wrote it in this
  workflow, and the workflow stops at the first failure. Spec:
  [spec-menu-workflow.md](docs/specs/spec-menu-workflow.md).

A data file left from an earlier run is not evidence; read
`reports/state/punch-run.json`.

## Reference app and bundled jobs

| Service | Port | Role |
|---|---|---|
| `gateway-api` | 3000 | BFF: proxies catalog and orders |
| `catalog-api` | 3001 | Read-only in-memory catalog |
| `orders-api` | 3002 | Create/read orders in Postgres |
| `postgres` | 5432 | Persistence, seeded by `docker/postgres/init.sql` |

| Job | Script | Demonstrates |
|---|---|---|
| `smoke` | `smoke.ts` | Every service is reachable and healthy |
| `gate` | `catalog-gate.ts` | Latency, error-rate, and check thresholds on catalog reads |
| `journey` | `order-journey.ts` | Create an order, read it back; writes `state/test-context.json` |
| `bff-checkout-journey` | `bff-checkout-journey.ts` | Checkout through an external BFF; requires `TARGET_BASE_URL` |

## Artifacts

Each run writes `reports/state/punch-run.json` (the run evidence),
`reports/logs/k6-<job>.log`, and each script's `<script>-report.html`
and `<script>.json`. CI uploads `reports/` as `performance-suite-reports`. Schema and
evidence rules: [validation.md](docs/jobs/validation.md).
A menu workflow writes `reports/state/punch-workflow.json` instead.

### Summary fields

- `latencyPercentile` is the declared request latency percentile. The examples
  use 90 for HTTP and 75 for browser.
- `latencyMs` is that percentile in milliseconds, or `null` if k6 emits no
  value for it. The HTML report and console show `n/a` for a missing value.

## Docs

| Doc | For |
|---|---|
| [Reference architecture](docs/architecture/reference-architecture-and-implementation-guide.md) | Components, contracts, design decisions, reproducing the core |
| [Boundaries](docs/architecture/punch-boundaries.md) | Layer ownership and anti-patterns |
| [Validation](docs/jobs/validation.md) | Evidence contract |
| [Decisions](docs/decisions/) | ADRs |
| [Specs](docs/specs/) | Feature specs: data pickers, target sizing, native k6 config, menu workflows |
| [CLAUDE.md](CLAUDE.md) | Project rules |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Branches, PRs |

## Kubernetes runtime

`k8s/` runs the same jobs natively on Argo Workflows — no Python in the
cluster, datasets and evidence in S3. The contract, the consumer image and
cluster prerequisites, the mapping from a job YAML to a thin template,
running a job or a Punch workflow, Argo CD, AWS, the CI design, and
troubleshooting: [`k8s/README.md`](k8s/README.md). Step mapping from the
local orchestrator, the CI design (GitHub workflows for jobs and Punch
workflows), dataset lifetime, design gaps, weak points against k6 practice, and other clouds:
[`docs/architecture/orchestrator-to-kubernetes.md`](docs/architecture/orchestrator-to-kubernetes.md).
