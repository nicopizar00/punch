// The load a k6 run applies. Twin of src/punch/load.py: both must produce the
// same scenario for every case in load-cases.json. No Node or k6 imports.

export interface LoadSettings {
  browser?: boolean;
}

export interface PunchLoad {
  source: "default" | "parameters" | "config";
  scenario: Record<string, unknown> | null;
}

type Scenario = Record<string, unknown>;
interface LoadOptions {
  scenarios?: { default: Scenario };
}

type Kind = "count" | "duration" | "stages";
interface Value {
  key: string;
  env: string;
  kind: Kind;
  minimum: number;
}

const ENV_PREFIX = "PUNCH_LOAD_";
const EXECUTOR_ENV = "PUNCH_LOAD_EXECUTOR";

const VALUES: Value[] = [
  { key: "vus", env: "PUNCH_LOAD_VUS", kind: "count", minimum: 1 },
  { key: "iterations", env: "PUNCH_LOAD_ITERATIONS", kind: "count", minimum: 1 },
  { key: "maxDuration", env: "PUNCH_LOAD_MAX_DURATION", kind: "duration", minimum: 0 },
  { key: "duration", env: "PUNCH_LOAD_DURATION", kind: "duration", minimum: 0 },
  { key: "startVUs", env: "PUNCH_LOAD_START_VUS", kind: "count", minimum: 0 },
  { key: "stages", env: "PUNCH_LOAD_STAGES", kind: "stages", minimum: 0 },
  { key: "rate", env: "PUNCH_LOAD_RATE", kind: "count", minimum: 1 },
  { key: "startRate", env: "PUNCH_LOAD_START_RATE", kind: "count", minimum: 0 },
  { key: "timeUnit", env: "PUNCH_LOAD_TIME_UNIT", kind: "duration", minimum: 0 },
  { key: "preAllocatedVUs", env: "PUNCH_LOAD_PRE_ALLOCATED_VUS", kind: "count", minimum: 1 },
  { key: "maxVUs", env: "PUNCH_LOAD_MAX_VUS", kind: "count", minimum: 1 },
];

const EXECUTOR_KEYS: Record<string, string[]> = {
  "shared-iterations": ["vus", "iterations", "maxDuration"],
  "per-vu-iterations": ["vus", "iterations", "maxDuration"],
  "constant-vus": ["vus", "duration"],
  "ramping-vus": ["startVUs", "stages"],
  "constant-arrival-rate": ["duration", "rate", "timeUnit", "preAllocatedVUs", "maxVUs"],
  "ramping-arrival-rate": ["stages", "startRate", "timeUnit", "preAllocatedVUs", "maxVUs"],
};

const REQUIRED_KEYS: Record<string, string[]> = {
  "shared-iterations": [],
  "per-vu-iterations": [],
  "constant-vus": ["duration"],
  "ramping-vus": ["stages"],
  "constant-arrival-rate": ["duration", "rate", "preAllocatedVUs"],
  "ramping-arrival-rate": ["stages", "preAllocatedVUs"],
};

const DURATION = /^(?:[0-9]+(?:\.[0-9]+)?(?:ms|s|m|h))+$/;
const DURATION_GROUP = /([0-9]+(?:\.[0-9]+)?)(?:ms|s|m|h)/g;
const DURATION_PART = /^([0-9]+)(?:\.([0-9]+))?(ms|s|m|h)$/;
const UNIT_MS: Record<string, number> = { ms: 1, s: 1000, m: 60000, h: 3600000 };
const COUNT = /^[0-9]+$/;
// Executors whose `duration` k6 requires to be at least 1s.
const AT_LEAST_ONE_SECOND = ["constant-vus", "constant-arrival-rate"];

function fail(message: string): never {
  throw new Error(message);
}

function count(text: string, minimum: number, name: string): number {
  if (!COUNT.test(text)) fail(`${name} must be a whole number, got ${JSON.stringify(text)}`);
  const number = Number(text);
  if (number < minimum) fail(`${name} must be at least ${minimum}, got ${number}`);
  return number;
}

// Zero is invalid unless allowZero: only a stage may last 0s.
function duration(text: string, name: string, allowZero = false): string {
  const valid =
    DURATION.test(text) &&
    (allowZero || (text.match(DURATION_GROUP) ?? []).some((g) => parseFloat(g) > 0));
  if (!valid && allowZero) fail(`${name} must be a duration such as 0s or 30s, got ${JSON.stringify(text)}`);
  if (!valid) fail(`${name} must be a positive duration such as 30s or 1m, got ${JSON.stringify(text)}`);
  return text;
}

// Whether a valid duration lasts at least 1s. Each part is scaled to whole
// units of 10^-places ms, so the comparison is exact, as Python's Fraction is.
function atLeastOneSecond(text: string): boolean {
  const parts = (text.match(DURATION_GROUP) ?? []).map((part) => DURATION_PART.exec(part) as RegExpExecArray);
  const places = Math.max(0, ...parts.map((part) => (part[2] ?? "").length));
  const total = parts.reduce((sum, [, whole, fraction = "", unit]) => {
    const scaled = Number(whole + fraction) * Math.pow(10, places - fraction.length);
    return sum + scaled * UNIT_MS[unit];
  }, 0);
  return total >= 1000 * Math.pow(10, places);
}

function stages(text: string, name: string): { duration: string; target: number }[] {
  return text.split(",").map((item) => {
    const trimmed = item.trim();
    const at = trimmed.indexOf(":");
    if (at < 0) fail(`${name} must be <duration>:<target> pairs such as 30s:5, got ${JSON.stringify(text)}`);
    return {
      duration: duration(trimmed.slice(0, at).trim(), name, true),
      target: count(trimmed.slice(at + 1).trim(), 0, name),
    };
  });
}

function parseValue(value: Value, text: string): unknown {
  if (value.kind === "count") return count(text, value.minimum, value.env);
  if (value.kind === "duration") return duration(text, value.env);
  return stages(text, value.env);
}

function scenarioFrom(env: Record<string, string | undefined>, browser: boolean): Scenario {
  const names = Object.keys(env).filter((name) => env[name] !== undefined);
  for (const name of names) {
    if (
      name.startsWith(ENV_PREFIX) &&
      name !== EXECUTOR_ENV &&
      !VALUES.some((value) => value.env === name)
    ) {
      fail(`unknown load variable ${name}`);
    }
  }
  const executor = env[EXECUTOR_ENV];
  if (executor === undefined) fail(`PUNCH_LOAD=parameters requires ${EXECUTOR_ENV}`);
  const accepted = EXECUTOR_KEYS[executor];
  if (!accepted) fail(`unknown executor ${JSON.stringify(executor)}`);
  const given = VALUES.filter((value) => env[value.env] !== undefined);
  for (const value of given) {
    if (!accepted.includes(value.key)) fail(`${value.env} does not apply to ${executor}`);
  }
  for (const key of REQUIRED_KEYS[executor]) {
    const value = VALUES.find((v) => v.key === key) as Value;
    if (env[value.env] === undefined) fail(`${executor} requires ${value.env}`);
  }
  const parsed: Record<string, unknown> = {};
  for (const key of accepted) {
    const value = VALUES.find((v) => v.key === key) as Value;
    const text = env[value.env];
    if (text !== undefined) parsed[key] = parseValue(value, text);
  }
  if (
    typeof parsed.maxVUs === "number" &&
    typeof parsed.preAllocatedVUs === "number" &&
    parsed.maxVUs < parsed.preAllocatedVUs
  ) {
    fail(`PUNCH_LOAD_MAX_VUS must be at least PUNCH_LOAD_PRE_ALLOCATED_VUS`);
  }
  // k6 refuses these only after Docker starts (k6 v2.3.0, `k6 inspect`).
  if (executor === "shared-iterations") {
    const iterations = typeof parsed.iterations === "number" ? parsed.iterations : 1;
    const vus = typeof parsed.vus === "number" ? parsed.vus : 1;
    if (iterations < vus) {
      fail(`PUNCH_LOAD_ITERATIONS must be at least PUNCH_LOAD_VUS for ${executor}, got ${iterations} below ${vus}`);
    }
  }
  if (AT_LEAST_ONE_SECOND.includes(executor) && !atLeastOneSecond(parsed.duration as string)) {
    fail(`PUNCH_LOAD_DURATION must be at least 1s for ${executor}, got ${JSON.stringify(parsed.duration)}`);
  }
  return withBrowser({ executor, ...parsed }, browser);
}

function withBrowser(scenario: Scenario, browser: boolean): Scenario {
  return browser ? { ...scenario, options: { browser: { type: "chromium" } } } : scenario;
}

export function buildLoad(
  env: Record<string, string | undefined>,
  settings: LoadSettings = {},
): { options: LoadOptions; record: PunchLoad } {
  const mode = env.PUNCH_LOAD;
  if (mode === undefined) {
    const scenario = withBrowser(
      { executor: "per-vu-iterations", vus: 1, iterations: 1, maxDuration: "10m" },
      settings.browser === true,
    );
    return {
      options: { scenarios: { default: scenario } },
      record: { source: "default", scenario },
    };
  }
  if (mode === "config") return { options: {}, record: { source: "config", scenario: null } };
  if (mode !== "parameters") {
    fail(`PUNCH_LOAD must be parameters or config, got ${JSON.stringify(mode)}`);
  }
  const scenario = scenarioFrom(env, settings.browser === true);
  return { options: { scenarios: { default: scenario } }, record: { source: "parameters", scenario } };
}

let applied: PunchLoad | null = null;

export function loadOptions(settings: LoadSettings = {}): LoadOptions {
  const { options, record } = buildLoad(__ENV, settings);
  applied = record;
  return options;
}

export function appliedLoad(): PunchLoad | null {
  return applied;
}
