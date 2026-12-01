const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const {
  LATEST_URL,
  ARCHIVE_URL,
  MAX_EXPERIMENTS,
  REQUEST_TIMEOUT_MS,
  REFRESH_MS,
  STORAGE_KEY,
  SNAPSHOT_MISSING_KEY,
  SNAPSHOT_MISSING_RECHECK_MS,
  STALE_AFTER_MS,
  isStaleArchive,
  RETRY_MS,
  createController,
  isUsableArchive
} = require("../cdn-preview/app.js");

function archive(name = "known baseline") {
  return [
    {
      time: "2026-11-07T04:00:02.916661+00:00",
      interpretation: "Flags indicate deviations worth replication, not discoveries. Multiple-testing corrections and independent validation are required.",
      experiments: [{
        name,
        observed: 0.5,
        expected: 0.5,
        z_score: 0,
        trials: 100000,
        flag: false
      }]
    },
    {
      time: "2026-11-07T03:00:00Z",
      interpretation: "Flags indicate deviations worth replication, not discoveries.",
      experiments: []
    }
  ];
}

function makeMemoryStorage() {
  const values = new Map();
  return {
    values,
    getItem(key) { return values.has(key) ? values.get(key) : null; },
    setItem(key, value) { values.set(key, String(value)); },
    removeItem(key) { values.delete(key); }
  };
}

function makeNode() {
  return {
    textContent: "",
    children: [],
    disabled: false,
    listeners: {},
    addEventListener(type, callback) { this.listeners[type] = callback; },
    appendChild(child) { this.children.push(child); },
    replaceChildren(...children) { this.children = children; }
  };
}

function makeDocument() {
  const nodes = {
    status: makeNode(),
    summary: makeNode(),
    experiments: makeNode(),
    note: makeNode(),
    refresh: makeNode()
  };
  const listeners = {};
  return {
    nodes,
    listeners,
    hidden: false,
    getElementById(id) { return nodes[id]; },
    createElement() { return makeNode(); },
    addEventListener(type, callback) { listeners[type] = callback; }
  };
}

function makeHarness(fetchImpl, start = 1000, storage = null, compactSnapshotEnabled = false) {
  const document = makeDocument();
  const calls = [];
  const timers = [];
  let clock = start;
  let timerId = 0;
  const wrappedFetch = async (url, options) => {
    calls.push({ url, options });
    return fetchImpl(url, options);
  };
  const controller = createController({
    document,
    fetchImpl: wrappedFetch,
    now: () => clock,
    setTimeoutImpl: (callback, delay) => {
      const id = ++timerId;
      timers.push({ id, callback, delay });
      return id;
    },
    clearTimeoutImpl: () => {},
    AbortControllerImpl: class {
      constructor() { this.signal = {}; this.aborted = false; }
      abort() { this.aborted = true; }
    },
    storage,
    compactSnapshotEnabled
  });
  return {
    controller,
    document,
    calls,
    timers,
    advance(ms) { clock += ms; }
  };
}

test("archive validation rejects empty, malformed, and undated data", () => {
  assert.equal(isUsableArchive([]), false);
  assert.equal(isUsableArchive(null), false);
  assert.equal(isUsableArchive([{ time: "not-a-date", experiments: [] }]), false);
  assert.equal(isUsableArchive([{
    time: "2026-11-07T04:00:00Z",
    interpretation: "Flags are not discoveries.",
    experiments: []
  }]), true);
  assert.equal(isUsableArchive([{ time: "2026-11-07T04:00:00Z", interpretation: "Missing experiments" }]), false);
});

test("archive freshness warning starts only after 90 minutes", () => {
  const data = archive();
  const timestamp = Date.parse(data[0].time);
  assert.equal(isStaleArchive(data, timestamp + STALE_AFTER_MS), false);
  assert.equal(isStaleArchive(data, timestamp + STALE_AFTER_MS + 1), true);
  assert.equal(isStaleArchive([], timestamp + 2 * 60 * 60 * 1000), false);
});

test("a valid stale compact snapshot is displayed with a warning without downloading the full archive", async () => {
  const staleSnapshot = archive("stale compact snapshot").slice(0, 1);
  const now = Date.parse(staleSnapshot[0].time) + 2 * 60 * 60 * 1000;
  const storage = makeMemoryStorage();
  const h = makeHarness(async (url) => {
    assert.equal(url, LATEST_URL);
    return { ok: true, status: 200, json: async () => staleSnapshot };
  }, now, storage, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL]);
  assert.equal(
    h.document.nodes.experiments.children[0].children[0].textContent,
    "stale compact snapshot"
  );
  assert.match(h.document.nodes.summary.textContent, /STALE$/);
  assert.match(h.document.nodes.status.textContent, /Archive is stale/);
  assert.equal(storage.getItem(SNAPSHOT_MISSING_KEY), null);

  // Keep checking the canonical snapshot on the normal five-minute cadence.
  h.advance(REFRESH_MS);
  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, LATEST_URL]);
});
test("a stale full-archive fallback remains visibly labeled when the compact snapshot is missing", async () => {
  const staleFullArchive = archive("stale full archive");
  const now = Date.parse(staleFullArchive[0].time) + 2 * 60 * 60 * 1000;
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) return { ok: false, status: 404 };
    assert.equal(url, ARCHIVE_URL);
    return { ok: true, status: 200, json: async () => staleFullArchive };
  }, now, null, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, ARCHIVE_URL]);
  assert.match(h.document.nodes.summary.textContent, /STALE$/);
  assert.match(h.document.nodes.status.textContent, /Archive is stale/);
});
test("staging preview reads the canonical main-branch compact snapshot", async () => {
  const payload = archive("current compact snapshot").slice(0, 1);
  const h = makeHarness(async (url) => {
    assert.equal(url, LATEST_URL, "staging should fetch the canonical main snapshot first");
    return { ok: true, status: 200, json: async () => payload };
  }, 1000, null, true);

  assert.equal(LATEST_URL, "https://raw.githubusercontent.com/youreejerry7-wq/aether-infinity/main/data/research-latest.json");
  assert.match(ARCHIVE_URL, /^https:\/\/raw\.githubusercontent\.com\/youreejerry7-wq\/aether-infinity\/main\/data\/research\.json$/);
  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL]);
  assert.equal(
    h.document.nodes.experiments.children[0].children[0].textContent,
    "current compact snapshot"
  );

  // The compact snapshot is published with the main-branch archive; the public
  // full archive remains a read-only fallback until that snapshot is available.
  const source = fs.readFileSync(path.join(__dirname, "../cdn-preview/app.js"), "utf8");
  const browserBootstrap = source.slice(source.lastIndexOf("if (root.document"));
  assert.match(browserBootstrap, /compactSnapshotEnabled\s*:\s*true/);
});
test("preview prefers the compact latest snapshot and renders untrusted text inertly", async () => {
  const payload = archive("<img src=x onerror=alert(1)>").slice(0, 1);
  const h = makeHarness(async () => ({ ok: true, status: 200, json: async () => payload }), 1000, null, true);
  assert.equal(await h.controller.refresh(false), true);

  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].url, LATEST_URL);
  assert.equal(h.calls[0].options.cache, "default");
  assert.match(h.document.nodes.summary.textContent, /^Latest archived cycle:/);
  assert.equal(h.document.nodes.status.textContent, "Latest archive record loaded");
  assert.equal(h.document.nodes.experiments.children.length, 1);
  assert.equal(
    h.document.nodes.experiments.children[0].children[0].textContent,
    "<img src=x onerror=alert(1)>"
  );
  assert.equal(h.document.nodes.experiments.children[0].children[1].textContent, "Simulated statistic");
  assert.match(h.document.nodes.note.textContent, /not discoveries/);

  const source = fs.readFileSync(path.join(__dirname, "../cdn-preview/app.js"), "utf8");
  assert.doesNotMatch(source, /\binnerHTML\b/);
  assert.doesNotMatch(source, /cache\s*:\s*["']no-store|\?t=/i);
  assert.doesNotMatch(source, /\/api\//);
});

test("a missing compact snapshot falls back to the full archive", async () => {
  const payload = archive("fallback archive");
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) return { ok: false, status: 404 };
    return { ok: true, status: 200, json: async () => payload };
  }, 1000, null, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, ARCHIVE_URL]);
  assert.match(h.document.nodes.summary.textContent, /2 archived cycles/);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "fallback archive");
});

test("a malformed compact snapshot falls back to the canonical archive", async () => {
  const storage = makeMemoryStorage();
  const payload = archive("valid full archive");
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) {
      return { ok: true, status: 200, json: async () => { throw new SyntaxError("invalid JSON"); } };
    }
    return { ok: true, status: 200, json: async () => payload };
  }, 1000, storage, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, ARCHIVE_URL]);
  assert.equal(storage.values.get(SNAPSHOT_MISSING_KEY), String(1000 + SNAPSHOT_MISSING_RECHECK_MS));
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "valid full archive");
});

test("a schema-invalid compact snapshot falls back to the canonical archive", async () => {
  const payload = archive("schema fallback");
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) {
      return {
        ok: true,
        status: 200,
        json: async () => [{ time: "2026-11-07T04:00:00Z", experiments: "not-an-array" }]
      };
    }
    return { ok: true, status: 200, json: async () => payload };
  }, 1000, null, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, ARCHIVE_URL]);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "schema fallback");
});

test("a transient compact-snapshot server error falls back and retries later", async () => {
  const storage = makeMemoryStorage();
  let snapshotAttempts = 0;
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) {
      snapshotAttempts += 1;
      if (snapshotAttempts === 1) return { ok: false, status: 503 };
      return { ok: true, status: 200, json: async () => archive("recovered compact snapshot").slice(0, 1) };
    }
    return { ok: true, status: 200, json: async () => archive("full archive fallback") };
  }, 1000, storage, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, ARCHIVE_URL]);
  assert.equal(storage.getItem(SNAPSHOT_MISSING_KEY), null);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "full archive fallback");

  h.advance(REFRESH_MS);
  assert.equal(await h.controller.refresh(false), true);
  assert.equal(snapshotAttempts, 2);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, ARCHIVE_URL, LATEST_URL]);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "recovered compact snapshot");
});

test("a missing compact snapshot is cached across page reloads", async () => {
  const storage = makeMemoryStorage();
  const first = makeHarness(async (url) => {
    if (url === LATEST_URL) return { ok: false, status: 404 };
    return { ok: true, json: async () => archive("full archive") };
  }, 1000, storage, true);

  assert.equal(await first.controller.refresh(false), true);
  assert.equal(storage.values.get(SNAPSHOT_MISSING_KEY), String(1000 + SNAPSHOT_MISSING_RECHECK_MS));

  const second = makeHarness(async (url) => {
    assert.equal(url, ARCHIVE_URL, "known-missing snapshot should be skipped");
    return { ok: true, json: async () => archive("cached fallback") };
  }, 1000 + REFRESH_MS, storage, true);

  assert.equal(await second.controller.refresh(false), true);
  assert.deepEqual(second.calls.map((call) => call.url), [ARCHIVE_URL]);
});

test("manual refresh bypasses the missing-snapshot cache", async () => {
  const storage = makeMemoryStorage();
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) return { ok: false, status: 404 };
    return { ok: true, json: async () => archive("manual fallback") };
  }, 1000, storage, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.equal(await h.controller.refresh(true), true);
  assert.deepEqual(h.calls.map((call) => call.url), [
    LATEST_URL, ARCHIVE_URL, LATEST_URL, ARCHIVE_URL
  ]);
});

test("the missing-snapshot cache expires and retries publication checks", async () => {
  const storage = makeMemoryStorage();
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) return { ok: false, status: 404 };
    return { ok: true, json: async () => archive("expiry fallback") };
  }, 1000, storage, true);

  assert.equal(await h.controller.refresh(false), true);
  h.advance(SNAPSHOT_MISSING_RECHECK_MS);
  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [
    LATEST_URL, ARCHIVE_URL, LATEST_URL, ARCHIVE_URL
  ]);
});

test("publishing the compact snapshot clears the negative cache", async () => {
  const storage = makeMemoryStorage();
  storage.setItem(SNAPSHOT_MISSING_KEY, String(1000 + SNAPSHOT_MISSING_RECHECK_MS));
  const h = makeHarness(async (url) => {
    assert.equal(url, LATEST_URL);
    return { ok: true, json: async () => archive("new compact snapshot").slice(0, 1) };
  }, 1000, storage, true);

  assert.equal(await h.controller.refresh(true), true);
  assert.equal(storage.getItem(SNAPSHOT_MISSING_KEY), null);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL]);
});

test("successful refreshes are throttled for five minutes unless manually forced", async () => {
  const h = makeHarness(async () => ({ ok: true, json: async () => archive() }));
  await h.controller.refresh(false);
  await h.controller.refresh(false);
  h.advance(REFRESH_MS - 1);
  await h.controller.refresh(false);
  assert.equal(h.calls.length, 1);

  h.advance(1);
  await h.controller.refresh(false);
  assert.equal(h.calls.length, 2);

  await h.controller.refresh(true);
  assert.equal(h.calls.length, 3);
  assert.equal(h.calls[2].options.cache, "reload");
});

test("manual cache-bypass refreshes have a bounded cooldown", async () => {
  const h = makeHarness(async () => ({ ok: true, json: async () => archive() }));

  assert.equal(await h.controller.refresh(true), true);
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].options.cache, "reload");

  assert.equal(await h.controller.refresh(true), false);
  assert.equal(h.calls.length, 1);
  assert.match(h.document.nodes.status.textContent, /wait before refreshing again/i);

  h.advance(RETRY_MS - 1);
  assert.equal(await h.controller.refresh(true), false);
  assert.equal(h.calls.length, 1);

  h.advance(1);
  assert.equal(await h.controller.refresh(true), true);
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls[1].options.cache, "reload");
});

test("failed archive reads show a generic message and retry after a bounded delay", async () => {
  let attempt = 0;
  const h = makeHarness(async () => {
    attempt += 1;
    if (attempt === 1) throw new Error("private transport detail");
    return { ok: true, json: async () => archive() };
  });

  assert.equal(await h.controller.refresh(false), false);
  assert.match(h.document.nodes.status.textContent, /temporarily unavailable/);
  assert.doesNotMatch(h.document.nodes.status.textContent, /private transport detail/);
  await h.controller.refresh(false);
  assert.equal(h.calls.length, 1);

  h.advance(RETRY_MS);
  assert.equal(await h.controller.refresh(false), true);
  assert.equal(h.calls.length, 2);
});

test("saved public archive renders immediately and remains visible when refresh fails", async () => {
  const saved = archive("saved public cycle");
  const storage = {
    getItem(key) {
      if (key === SNAPSHOT_MISSING_KEY) return null;
      assert.equal(key, STORAGE_KEY);
      return JSON.stringify(saved);
    },
    setItem() { throw new Error("storage should not be written on a failed fetch"); }
  };
  const h = makeHarness(async () => {
    throw new Error("private transport detail");
  }, 1000, storage);

  // The last successful public archive is rendered before any network request.
  assert.match(h.document.nodes.status.textContent, /saved archive while checking for updates/i);
  assert.match(h.document.nodes.summary.textContent, /2 archived cycles/);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "saved public cycle");

  assert.equal(await h.controller.refresh(false), false);
  assert.match(h.document.nodes.status.textContent, /showing last good copy \(may be stale\)/i);
  assert.equal(h.document.nodes.experiments.children.length, 1);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "saved public cycle");
  assert.doesNotMatch(h.document.nodes.status.textContent, /private transport detail/);
});

test("invalid or unavailable local storage never blocks a fresh archive response", async () => {
  const writes = [];
  const storage = {
    getItem() { return "{invalid json"; },
    setItem(key, value) { writes.push({ key, value }); }
  };
  const h = makeHarness(async () => ({ ok: true, json: async () => archive("fresh archive") }), 1000, storage);
  assert.equal(h.document.nodes.summary.textContent, "");
  assert.equal(await h.controller.refresh(false), true);
  assert.match(h.document.nodes.summary.textContent, /2 archived cycles/);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].key, STORAGE_KEY);
  assert.equal(JSON.parse(writes[0].value)[0].experiments[0].name, "fresh archive");

  const throwingStorage = {
    getItem() { throw new Error("storage blocked"); },
    setItem() { throw new Error("storage quota"); }
  };
  const fallback = makeHarness(async () => ({ ok: true, json: async () => archive("network still works") }), 1000, throwingStorage);
  assert.equal(await fallback.controller.refresh(false), true);
  assert.equal(fallback.document.nodes.experiments.children[0].children[0].textContent, "network still works");
});

test("a failed refresh retains the last good copy in memory", async () => {
  let fail = false;
  const h = makeHarness(async () => {
    if (fail) throw new Error("private transport detail");
    return { ok: true, json: async () => archive("last good cycle") };
  });

  assert.equal(await h.controller.refresh(false), true);
  assert.equal(h.document.nodes.experiments.children.length, 1);
  assert.match(h.document.nodes.summary.textContent, /archived cycles/);

  fail = true;
  h.advance(REFRESH_MS);
  assert.equal(await h.controller.refresh(false), false);
  assert.match(h.document.nodes.summary.textContent, /archived cycles/);
  assert.equal(h.document.nodes.experiments.children.length, 1);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "last good cycle");
  assert.match(h.document.nodes.status.textContent, /last good copy \(may be stale\)/i);
  assert.doesNotMatch(h.document.nodes.status.textContent, /private transport detail/);
});

test("last good copy remains visible when browser storage writes fail", async () => {
  let attempt = 0;
  const storage = {
    getItem() { return null; },
    setItem() { throw new Error("storage quota"); }
  };
  const h = makeHarness(async () => {
    attempt += 1;
    if (attempt === 1) return { ok: true, json: async () => archive("in-memory last good") };
    throw new Error("private transport detail");
  }, 1000, storage);

  assert.equal(await h.controller.refresh(false), true);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "in-memory last good");

  h.advance(REFRESH_MS);
  assert.equal(await h.controller.refresh(false), false);
  assert.match(h.document.nodes.status.textContent, /last good copy \(may be stale\)/i);
  assert.match(h.document.nodes.summary.textContent, /archived cycles/);
  assert.equal(h.document.nodes.experiments.children[0].children[0].textContent, "in-memory last good");
});

test("hidden tabs do not fetch; visibility can resume a due refresh", async () => {
  const h = makeHarness(async () => ({ ok: true, json: async () => archive() }));
  h.document.hidden = true;
  assert.equal(await h.controller.refresh(false), false);
  assert.equal(h.calls.length, 0);

  h.document.hidden = false;
  h.controller.bind();
  await h.document.listeners.visibilitychange();
  assert.equal(h.calls.length, 1);
});

test("rendering is bounded even if a cycle contains many experiment rows", async () => {
  const large = archive();
  large[0].experiments = Array.from({ length: MAX_EXPERIMENTS + 10 }, (_, index) => ({
    name: "experiment " + index,
    category: "candidate",
    observed: index,
    expected: 0,
    z_score: 0,
    flag: false
  }));
  const h = makeHarness(async () => ({ ok: true, json: async () => large }));
  await h.controller.refresh(false);
  assert.equal(h.document.nodes.experiments.children.length, MAX_EXPERIMENTS);
  assert.match(h.document.nodes.note.textContent, /Showing 50 of 60/);
});

test("a stalled archive request is aborted after the timeout", async () => {
  const document = makeDocument();
  const timers = [];
  let rejectFetch;
  let signal;
  let abortCalled = false;

  const controller = createController({
    document,
    fetchImpl: (_url, options) => {
      signal = options.signal;
      return new Promise((_resolve, reject) => {
        rejectFetch = reject;
      });
    },
    now: () => 1000,
    setTimeoutImpl: (callback, delay) => {
      const id = timers.length + 1;
      timers.push({ id, callback, delay });
      return id;
    },
    clearTimeoutImpl: () => {},
    AbortControllerImpl: class {
      constructor() {
        this.signal = { aborted: false };
      }
      abort() {
        abortCalled = true;
        this.signal.aborted = true;
        if (rejectFetch) rejectFetch(new Error("aborted"));
      }
    }
  });

  const pending = controller.refresh(false);
  await Promise.resolve();
  const timeout = timers.find((timer) => timer.delay === REQUEST_TIMEOUT_MS);
  assert.ok(timeout, "request timeout should be scheduled");
  assert.equal(signal.aborted, false);

  timeout.callback();
  assert.equal(await pending, false);
  assert.equal(abortCalled, true);
  assert.equal(signal.aborted, true);
  assert.match(document.nodes.status.textContent, /temporarily unavailable/);
  assert.ok(timers.some((timer) => timer.delay === RETRY_MS));
});

test("initial HTML stays lightweight and avoids third-party render-blocking assets", () => {
  const htmlPath = path.join(__dirname, "../cdn-preview/index.html");
  const html = fs.readFileSync(htmlPath, "utf8");

  // A small document and one deferred local script keep first paint independent
  // of third-party JavaScript, font, stylesheet, or iframe requests.
  assert.ok(Buffer.byteLength(html, "utf8") <= 4096, "initial HTML must stay under 4 KiB");
  assert.match(html, /<script\s+src=["']\.\/app\.js\?v=[a-f0-9]{12}["']\s+defer\s*>\s*<\/script>/i);
  assert.doesNotMatch(html, /<script\b[^>]*\bsrc=["']https?:\/\//i);
  const linkTags = html.split("<link").slice(1).map((part) => "<link" + part.slice(0, part.indexOf(">") + 1));
  const externalLinks = linkTags.filter((tag) => tag.includes('href="https://'));
  const preconnects = linkTags.filter((tag) => /\brel=["']preconnect["']/i.test(tag));
  const preloads = linkTags.filter((tag) => /\brel=["']preload["']/i.test(tag));
  assert.equal(externalLinks.length, 1, "only the public GitHub Raw origin is preconnected");
  assert.equal(preconnects.length, 1);
  assert.equal(preloads.length, 0);
  assert.match(preconnects[0], /href=["']https:\/\/raw\.githubusercontent\.com["']/i);
  assert.match(preconnects[0], /\bcrossorigin\b/i);
  assert.doesNotMatch(html, /<iframe\b|<img\b/i);
  const policy = html.match(/<meta http-equiv="Content-Security-Policy" content="([^"]+)">/i);
  assert.ok(policy, "static preview must declare a restrictive Content Security Policy");
  assert.ok(policy[1].includes("default-src 'none'"));
  assert.ok(policy[1].includes("script-src 'self'"));
  assert.ok(policy[1].includes("connect-src 'self' https://raw.githubusercontent.com"));
  assert.ok(policy[1].includes("object-src 'none'"));
  assert.ok(!policy[1].includes("unsafe-eval"));
  assert.match(html, /<meta name="referrer" content="no-referrer">/i);
  assert.match(html, /<meta name="robots" content="noindex, nofollow">/i);
  assert.doesNotMatch(html, /@import\s+url|url\(\s*["']?https?:/i);
});


test("static preview transfer budget and external data dependency stay bounded", () => {
  const html = fs.readFileSync(path.join(__dirname, "../cdn-preview/index.html"));
  const script = fs.readFileSync(path.join(__dirname, "../cdn-preview/app.js"));
  const htmlBytes = html.byteLength;
  const scriptBytes = script.byteLength;
  const totalBytes = htmlBytes + scriptBytes;

  // Raw source bytes are a conservative bound before HTTP compression.
  // Keep the local snapshot path small; the full archive is a fallback only.
  assert.ok(scriptBytes <= 11 * 1024, `app.js is ${scriptBytes} bytes; budget is 11264`);
  assert.ok(totalBytes <= 14 * 1024, `HTML + JS are ${totalBytes} bytes; budget is 14336`);

  const source = script.toString("utf8");
  const absoluteUrls = [...source.matchAll(/https?:\/\/[^"'\s]+/g)].map((match) => match[0]);
  assert.equal(LATEST_URL, "https://raw.githubusercontent.com/youreejerry7-wq/aether-infinity/main/data/research-latest.json");
  assert.deepEqual(absoluteUrls, [LATEST_URL, ARCHIVE_URL], "only the compact snapshot and full-archive fallback may be external");
  assert.equal(source.split("fetchImpl(LATEST_URL").length - 1, 1);
  assert.equal(source.split("fetchImpl(ARCHIVE_URL").length - 1, 1);
});

test("concurrent refresh attempts do not start duplicate archive requests", async () => {
  let resolveResponse;
  const h = makeHarness(() => new Promise((resolve) => {
    resolveResponse = resolve;
  }));

  const first = h.controller.refresh(false);
  const second = h.controller.refresh(true);

  assert.equal(h.calls.length, 1, "only one archive request may be in flight");
  assert.equal(await second, false, "the concurrent refresh should be ignored");

  resolveResponse({ ok: true, json: async () => archive() });
  assert.equal(await first, true);
  assert.equal(h.calls.length, 1);
  assert.equal(h.document.nodes.status.textContent, "Latest archive record loaded");
});



test("static preview keeps its dependency surface small and main-branch data source", () => {
  const html = fs.readFileSync(path.join(__dirname, "../cdn-preview/index.html"), "utf8");
  const scriptSources = [...html.matchAll(/<script\b[^>]*\bsrc=["']([^"']+)["'][^>]*>/gi)]
    .map((match) => match[1]);
  const stylesheetLinks = [...html.matchAll(/<link\b[^>]*\brel=["']stylesheet["'][^>]*>/gi)];
  const preconnects = [...html.matchAll(/<link\b[^>]*\brel=["']preconnect["'][^>]*>/gi)]
    .map((match) => match[0]);
  const preloads = [...html.matchAll(/<link\b[^>]*\brel=["']preload["'][^>]*>/gi)]
    .map((match) => match[0]);

  // Pin the script URL to its Git blob so CDN edges cannot serve a stale app.js after deploy.
  const script = fs.readFileSync(path.join(__dirname, "../cdn-preview/app.js"));
  const blobHeader = Buffer.from(`blob ${script.length}\0`);
  const blobSha = crypto.createHash("sha1").update(Buffer.concat([blobHeader, script])).digest("hex");
  assert.deepEqual(scriptSources, [`./app.js?v=${blobSha.slice(0, 12)}`]);
  assert.ok(html.includes(`<script src="./app.js?v=${blobSha.slice(0, 12)}" defer></script>`));

  // Keep first paint independent of third-party scripts, fonts, and stylesheets.
  assert.equal(stylesheetLinks.length, 0);
  assert.equal(preconnects.length, 1);
  assert.equal(preloads.length, 0);
  assert.match(preconnects[0], /href=["']https:\/\/raw\.githubusercontent\.com["']/i);
  assert.match(preconnects[0], /\bcrossorigin\b/i);

  // Cross-origin data access is limited to the two public GitHub Raw feeds.
  assert.match(html, /Content-Security-Policy/);
  assert.match(html, /default-src 'none'/);
  assert.match(html, /script-src 'self'/);
  assert.match(html, /connect-src 'self' https:\/\/raw\.githubusercontent\.com/);
  assert.doesNotMatch(html, /fonts\.googleapis|fonts\.gstatic|googletagmanager|doubleclick/i);
});


test("a compact-snapshot network failure falls back to the full archive", async () => {
  const h = makeHarness(async (url) => {
    if (url === LATEST_URL) throw new Error("temporary network failure");
    return { ok: true, status: 200, json: async () => archive("network fallback") };
  }, 1000, null, true);

  assert.equal(await h.controller.refresh(false), true);
  assert.deepEqual(h.calls.map((call) => call.url), [LATEST_URL, ARCHIVE_URL]);
  assert.equal(
    h.document.nodes.experiments.children[0].children[0].textContent,
    "network fallback"
  );
});



test("default controller skips the unpublished compact snapshot", async () => {
  const document = makeDocument();
  const calls = [];
  const controller = createController({
    document,
    fetchImpl: async (url) => {
      calls.push(url);
      assert.equal(url, ARCHIVE_URL, "do not add a 404 request before the snapshot is published");
      return {
        ok: true,
        status: 200,
        json: async () => archive("default full archive")
      };
    },
    now: () => 1000,
    setTimeoutImpl: () => 1,
    clearTimeoutImpl: () => {},
    AbortControllerImpl: class {
      constructor() { this.signal = {}; }
      abort() {}
    },
    storage: null
  });

  assert.equal(await controller.refresh(false), true);
  assert.deepEqual(calls, [ARCHIVE_URL]);
  assert.equal(
    document.nodes.experiments.children[0].children[0].textContent,
    "default full archive"
  );
});

test("a cached stale archive is labeled before the refresh request", () => {
  const payload = archive("cached stale archive").slice(0, 1);
  const now = Date.parse(payload[0].time) + 2 * 60 * 60 * 1000;
  const storage = makeMemoryStorage();
  storage.setItem(STORAGE_KEY, JSON.stringify(payload));
  const h = makeHarness(async () => {
    throw new Error("cached rendering must not need a network request");
  }, now, storage, true);

  assert.match(h.document.nodes.summary.textContent, /STALE$/);
  assert.match(
    h.document.nodes.status.textContent,
    /Showing saved archive while checking for updates\. Archive is stale \(>90m\)/
  );
  assert.equal(h.calls.length, 0);
});

test("compact snapshot follows the main-branch feed and no stale static copy is bundled", () => {
  const snapshotPath = path.join(__dirname, "../cdn-preview/research-latest.json");
  assert.equal(LATEST_URL, "https://raw.githubusercontent.com/youreejerry7-wq/aether-infinity/main/data/research-latest.json");
  assert.equal(ARCHIVE_URL, "https://raw.githubusercontent.com/youreejerry7-wq/aether-infinity/main/data/research.json");
  assert.equal(fs.existsSync(snapshotPath), false, "the static site must not bundle an hourly snapshot that can go stale");
});



test("staging cache guidance revalidates HTML and preserves positive CDN shared caching", () => {
  const readme = fs.readFileSync(path.join(__dirname, "../cdn-preview/README.md"), "utf8");
  assert.match(readme, /\| \x60\/app\.js\x60 \| \x60Cache-Control\x60 \| \x60public, max-age=31536000, immutable, s-maxage=31536000\x60 \|/);
  assert.match(readme, /\| \x60\/\x60 and \x60\/index\.html\x60 \| \x60Cache-Control\x60 \| \x60public, max-age=0, s-maxage=300\x60 \|/);
  assert.match(readme, /HTML is revalidated by browsers/i);
  assert.match(readme, /Render invalidates the CDN on deploy/i);
  assert.match(readme, /does not change Render settings/i);
});
