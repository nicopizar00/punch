# ADR 0008: Load parameters beside k6 options JSON

- Status: Accepted
- Date: 2026-11-13
- Implementation: built. The [README load section](../../README.md#load) describes the flags and variables; `src/punch/load.py` and `src/tests/support/load.ts` hold the two implementations.

This decision partly reverses the 2026-10-09 "config file only" decision in
[`spec-native-k6-config.md`](../specs/spec-native-k6-config.md). That spec
keeps its text under a banner; its `--config` mechanism stays.

## Context

A job had one load input, a k6 options JSON, and every job pointed
`spec.k6.config` at the same shared preset. Three problems followed:

- Sizing edited JSON. It copied the producer's config, replaced the executor
  with `shared-iterations`, and wrote `k6-config-<producer>.json`. It could
  read a target's shape only for three executors, so an arrival-rate or
  ramping target failed as not estimable.
- Browser jobs needed a twin of every preset, because k6 starts Chromium only
  when the scenario carries the browser option.
- A load no preset covered needed a new committed JSON, and the menu could not
  build one step by step.

## Decision

Every run applies exactly one load, chosen in one of three ways:

1. **A named load.** `default` is `per-vu-iterations`, 1 VU, 1 iteration,
   `maxDuration` 10m, equal to k6's own default. `quick` is
   `shared-iterations`, 1 VU, 5 iterations, `maxDuration` 5m. `baseline` is
   the job's own JSON, named by `spec.k6.baseline`, which replaces
   `spec.k6.config`. The three names are reserved: the menu's preset list,
   and `--config` resolved against an options directory, fail when that
   directory holds a file named after one.
2. **Load parameters.** An executor plus its values travel as
   `PUNCH_LOAD`, `PUNCH_LOAD_EXECUTOR`, and `PUNCH_LOAD_*` variables, set by
   the shared flag group (`--quick`, `--baseline`, `--config`, `--executor`,
   and the value flags). One function, `loadOptions`, reads them in k6 and
   builds the scenario, including the browser option for browser jobs.
3. **A k6 options JSON**, through `k6 run --config` as before. The runner sets
   `PUNCH_LOAD=config`, and `loadOptions` then returns `{}` so the JSON
   applies. The Kubernetes step does the same.

A run from parameters must prove the script applied them. It needs
`outputs.summary`, `loadOptions` records `punchLoad` in the summary, and Punch
fails the run with "the script did not apply the load parameters" when the two
disagree.

Sizing reads any single-scenario load, from parameters or from JSON, and runs
the producer as `shared-iterations` parameters with `maxDuration` equal to
`maxSeconds` plus 30 s. It writes no JSON. `constant-arrival-rate`,
`ramping-arrival-rate`, and `ramping-vus` targets become estimable.

## Why the config-only decision is partly reversed

The 2026-10-09 decision removed per-script reads of `VUS`, `ITERATIONS`, and
`DURATION` because scenarios drifted apart. Three costs of config-only
outweigh that risk once one shared function owns the reads:

- Sizing is a JSON editor, with a generated file to keep and a limit to three
  executors.
- Browser twins duplicate every preset for one key.
- No step-by-step load exists, so the menu cannot offer a load that no file
  describes.

One implementation of the environment contract, a Python mirror checked by a
parity test, and the applied-load check keep the drift from returning.

## Alternatives rejected

- **Generate a JSON from the menu answers.** It is the editing step this
  decision removes, and every generated file must carry the browser option.
- **k6 shortcut flags or `K6_*` variables.** They cannot express the
  arrival-rate executors, and k6 documents that they can replace the script's
  scenarios with a `default` scenario, dropping browser options.
- **One JSON-encoded variable.** Flat variables map one-to-one to flags and
  menu questions, show plainly in the printed compose command, and need no
  JSON parsing in k6 init code.
- **Per-script `__ENV` reads.** This is the drift the 2026-10-09 decision
  fixed; the shared function is its replacement.

## Consequences

- Two implementations build the scenario: `loadOptions` in TypeScript and
  `punch.load` in Python. A shared case file and a parity test keep them
  aligned. The TypeScript half runs in the consumer's k6 package, since
  Punch's Python suite never starts Node.
- Scripts take load from the environment again, through `loadOptions` only.
- The bare command changes meaning: a run with no load input applies one
  iteration, where the shared preset applied five. A caller who relied on five
  passes `--quick`.
- A job YAML that still uses `spec.k6.config` fails to load with a message
  naming `spec.k6.baseline`. Consumers rename the key and add a baseline JSON
  per job.
- The Kubernetes runtime keeps named presets through its `config` parameter.
  It takes no load parameters.
- Arrival-rate sizing over-produces when the target drops iterations, because
  the estimate is an upper bound.
- A load with more than one scenario still needs a JSON, and sizing still
  rejects it.
