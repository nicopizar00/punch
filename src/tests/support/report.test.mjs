import assert from "node:assert/strict";
import test from "node:test";

import { build } from "esbuild";

const [{ text: bundledReport }] = (
  await build({
    entryPoints: ["src/tests/support/report.ts"],
    bundle: true,
    format: "esm",
    platform: "node",
    write: false,
  })
).outputFiles;
const { buildSummaryJson, buildHtml } = await import(
  `data:text/javascript;base64,${Buffer.from(bundledReport).toString("base64")}`
);

const httpMeta = {
  title: "Fixture",
  testType: "smoke",
  targetUrl: "http://target",
  channel: "http",
  percentile: 90,
};
const browserMeta = { ...httpMeta, testType: "browser", channel: "browser", percentile: 75 };

const httpData = {
  metrics: {
    http_req_duration: { values: { "p(90)": 106.98 } },
    http_req_failed: { values: { rate: 0 } },
    checks: { values: { rate: 1 } },
  },
};
const mixedData = {
  metrics: {
    ...httpData.metrics,
    http_reqs: { values: { count: 15, rate: 15 } },
    browser_http_req_duration: { values: { "p(75)": 50 } },
    browser_http_req_failed: { values: { rate: 0.2, passes: 1, fails: 4 } },
  },
  state: { testRunDurationMs: 1_000 },
};

test("http channel reports its declared percentile", () => {
  const summary = buildSummaryJson(httpData, httpMeta);
  assert.equal(summary.latencyPercentile, 90);
  assert.equal(summary.latencyMs, 106.98);
});

test("missing channel reads the HTTP duration", () => {
  const { channel, ...meta } = httpMeta;
  assert.equal(buildSummaryJson(httpData, meta).latencyMs, 106.98);
});

test("unknown channel reads the HTTP duration", () => {
  const meta = { ...httpMeta, channel: "unknown" };
  assert.equal(buildSummaryJson(mixedData, meta).latencyMs, 106.98);
});

test("browser channel reads browser_http_* even when http_* exists", () => {
  const summary = buildSummaryJson(mixedData, browserMeta);
  assert.equal(summary.latencyPercentile, 75);
  assert.equal(summary.latencyMs, 50);
  assert.equal(summary.totalRequests, 5);
  assert.equal(summary.errorRate, 0.2);
  assert.ok(buildHtml(mixedData, browserMeta).includes("<td>Request rate</td><td>5.00 req/s</td>"));
});

test("a missing percentile key is null, not zero", () => {
  const data = {
    metrics: { ...httpData.metrics, http_req_duration: { values: { avg: 9 } } },
  };
  const summary = buildSummaryJson(data, httpMeta);
  assert.equal(summary.latencyMs, null);
  assert.equal(summary.passed, true);
  assert.ok(buildHtml(data, httpMeta).includes("<td>p90 response time</td><td>n/a</td>"));
});

test("a browser run with no request samples is null", () => {
  assert.equal(buildSummaryJson({ metrics: {} }, browserMeta).latencyMs, null);
});

test("html shows one row named after the percentile", () => {
  const html = buildHtml(mixedData, browserMeta);
  assert.ok(html.includes("<td>p75 response time</td><td>50.00 ms</td>"));
  assert.doesNotMatch(html, /p90|p95/);
});

test("p90Ms is no longer written", () => {
  const json = JSON.parse(JSON.stringify(buildSummaryJson(httpData, httpMeta)));
  assert.ok(!("p90Ms" in json));
});

test("fallback fails when the declared percentile exceeds the latency limit", () => {
  const data = {
    metrics: {
      ...httpData.metrics,
      browser_http_req_failed: { values: { rate: 0 } },
      browser_http_req_duration: { values: { "p(75)": 1200 } },
    },
  };
  const summary = buildSummaryJson(data, browserMeta);
  assert.equal(summary.latencyMs, 1200);
  assert.equal(summary.passed, false);
});

test("fallback uses error and check rates when declared latency is null", () => {
  const data = {
    metrics: {
      ...httpData.metrics,
      http_req_duration: { values: { avg: 1200 } },
    },
  };
  const summary = buildSummaryJson(data, httpMeta);
  assert.equal(summary.latencyMs, null);
  assert.equal(summary.passed, true);
});

test("explicit threshold results take precedence over the fallback", () => {
  const duration = {
    values: { "p(90)": 1200 },
    thresholds: { "p(90)<2000": { ok: true } },
  };
  const data = {
    metrics: { ...httpData.metrics, http_req_duration: duration },
  };
  assert.equal(buildSummaryJson(data, httpMeta).passed, true);
  duration.thresholds["p(90)<2000"].ok = false;
  assert.equal(buildSummaryJson(data, httpMeta).passed, false);
});
