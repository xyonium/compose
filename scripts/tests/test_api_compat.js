"use strict";

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const Module = require("node:module");
const os = require("node:os");
const path = require("node:path");
const { test, describe, before, after, beforeEach, afterEach } = require("node:test");
const { Worker } = require("node:worker_threads");

const PRELOAD_PATH = path.resolve(__dirname, "..", "api-compat-preload.js");
const APP_ROOT = process.env.FC_COMPAT_APP_ROOT
  ? path.resolve(process.env.FC_COMPAT_APP_ROOT)
  : "";
const HAS_RUNTIME =
  Boolean(APP_ROOT) &&
  fs.existsSync(path.join(APP_ROOT, "dist", "src", "service", "service.js"));

let HAS_NATIVE = false;
if (HAS_RUNTIME) {
  try {
    require.resolve("@mendable/firecrawl-rs", { paths: [APP_ROOT] });
    HAS_NATIVE = true;
  } catch {
    HAS_NATIVE = false;
  }
}

// Only stub the missing native Rust addon inside this test runner when the
// extracted runtime lacks /app/native, so real JS modules (types.js, pdf/index.js)
// can still be loaded and verified end-to-end.
function withNativeStub(fn) {
  if (HAS_NATIVE) {
    return fn();
  }
  const origLoad = Module._load;
  Module._load = function (request, parent, isMain) {
    if (request === "@mendable/firecrawl-rs") {
      return {
        validateRegexes: (patterns) =>
          (Array.isArray(patterns) ? patterns : []).map((pattern) => ({
            pattern,
            error: null,
          })),
        processPdf: () => {
          throw new Error("native stub: processPdf");
        },
        detectPdf: () => {
          throw new Error("native stub: detectPdf");
        },
      };
    }
    return origLoad.apply(this, arguments);
  };
  try {
    return fn();
  } finally {
    Module._load = origLoad;
  }
}

// Prevent auto-install when the test file imports helper functions directly.
process.env.FC_COMPAT_NO_AUTO_INSTALL = "1";
const compat = require(PRELOAD_PATH);

function startMockServer(handler) {
  return new Promise((resolve, reject) => {
    const server = http.createServer(handler);
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({
        server,
        port: addr.port,
        url: `http://127.0.0.1:${addr.port}`,
        close: () => new Promise((r) => server.close(() => r())),
      });
    });
  });
}

function makeTempPdf(content = "%PDF-1.4\n%mock pdf\n", filename = "sample.pdf") {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "fc-compat-test-"));
  const filePath = path.join(dir, filename);
  fs.writeFileSync(filePath, content);
  return {
    dir,
    filePath,
    cleanup: () => fs.rmSync(dir, { recursive: true, force: true }),
  };
}

function makeLogger() {
  const entries = [];
  const log = (level) => (msg, meta) => entries.push({ level, msg, meta });
  return {
    entries,
    debug: log("debug"),
    info: log("info"),
    warn: log("warn"),
    error: log("error"),
    child() {
      return this;
    },
  };
}

function makeAbort(options = {}) {
  const controller = new AbortController();
  if (options.aborted) {
    controller.abort(options.reason || new Error("cancelled"));
  }
  const abortObj = {
    isAborted: () => controller.signal.aborted,
    asSignal: () => controller.signal,
    throwIfAborted: () => {
      if (controller.signal.aborted) {
        const err = new Error("AbortManagerThrownError: external");
        err.name = "AbortManagerThrownError";
        throw err;
      }
    },
    scrapeTimeout: () => options.scrapeTimeout,
    abort: (reason) => controller.abort(reason),
  };
  return abortObj;
}

describe("unit: helpers (no runtime required)", () => {
  test("addLegacySnakeCaseAliases recursively aliases known camelCase keys", () => {
    const input = {
      success: true,
      poolSize: 42,
      results: [
        {
          paperId: "p1",
          primaryId: "arXiv:1",
          createdDate: "2026-01-01",
          updateDate: "2026-02-01",
          articleRank: 1,
          seedOverlap: 0.5,
          resultType: "paper",
          pageType: "article",
          segmentCount: 3,
          readmeUrl: "https://example.invalid/readme",
          contentMd: "# hi",
          untouchedKey: "keep",
        },
      ],
    };
    const out = compat.addLegacySnakeCaseAliases(input);
    assert.equal(out.pool_size, 42);
    assert.equal(out.poolSize, 42);
    assert.equal(out.results[0].paper_id, "p1");
    assert.equal(out.results[0].primary_id, "arXiv:1");
    assert.equal(out.results[0].created_date, "2026-01-01");
    assert.equal(out.results[0].update_date, "2026-02-01");
    assert.equal(out.results[0].article_rank, 1);
    assert.equal(out.results[0].seed_overlap, 0.5);
    assert.equal(out.results[0].result_type, "paper");
    assert.equal(out.results[0].page_type, "article");
    assert.equal(out.results[0].segment_count, 3);
    assert.equal(out.results[0].readme_url, "https://example.invalid/readme");
    assert.equal(out.results[0].content_md, "# hi");
    assert.equal(out.results[0].untouchedKey, "keep");
    assert.equal(input.pool_size, undefined);
  });

  test("ensurePdfFilename appends .pdf for extensionless temp files without doubling", () => {
    assert.equal(
      compat.ensurePdfFilename("/tmp/tempFile-test--01234567-89ab-cdef"),
      "tempFile-test--01234567-89ab-cdef.pdf",
    );
    assert.equal(compat.ensurePdfFilename("/tmp/sample.pdf"), "sample.pdf");
    assert.equal(compat.ensurePdfFilename("/tmp/SAMPLE.PDF"), "SAMPLE.PDF");
    assert.equal(compat.ensurePdfFilename("/tmp/report.pdf.tmp"), "report.pdf.tmp.pdf");
    assert.equal(compat.ensurePdfFilename(""), "document.pdf");
    assert.equal(compat.ensurePdfFilename("   "), "document.pdf");
    assert.equal(compat.ensurePdfFilename(undefined), "document.pdf");
    assert.equal(compat.ensurePdfFilename("/"), "document.pdf");
    assert.equal(compat.ensurePdfFilename("."), "document.pdf");
  });

  test("stripLegacyScrapeFields removes maxAge from POST scrape bodies only", () => {
    const req = {
      method: "POST",
      body: {
        url: "https://example.com",
        formats: ["markdown"],
        maxAge: 172800000,
      },
    };
    let nextCalled = false;
    compat.stripLegacyScrapeFields(req, {}, () => {
      nextCalled = true;
    });
    assert.equal(req.body.maxAge, undefined);
    assert.equal(req.body.url, "https://example.com");
    assert.deepEqual(req.body.formats, ["markdown"]);
    assert.equal(nextCalled, true);

    const getReq = { method: "GET", body: { maxAge: 1 } };
    compat.stripLegacyScrapeFields(getReq, {}, () => {});
    assert.equal(getReq.body.maxAge, 1);
  });

  test("worker thread exits cleanly without installing service wrapper", async () => {
    const result = await new Promise((resolve, reject) => {
      const worker = new Worker(
        `
        const { parentPort, workerData } = require("node:worker_threads");
        delete process.env.FC_COMPAT_NO_AUTO_INSTALL;
        const mod = require(workerData.preloadPath);
        parentPort.postMessage({ keys: Object.keys(mod) });
        `,
        {
          eval: true,
          workerData: { preloadPath: PRELOAD_PATH },
        },
      );
      worker.once("message", resolve);
      worker.once("error", reject);
      worker.once("exit", (code) => {
        if (code !== 0) reject(new Error(`worker exited with ${code}`));
      });
    });
    assert.deepEqual(result.keys, []);
  });
});

const integrationDescribe = HAS_RUNTIME ? describe : describe.skip;

if (!HAS_RUNTIME) {
  console.log(
    "SKIP: Set FC_COMPAT_APP_ROOT to an extracted Firecrawl API runtime to run integration tests.",
  );
}

integrationDescribe("integration: OCR wrapper", () => {
  let mockOcr;
  let ocrHandler;
  let savedEnv;

  before(async () => {
    savedEnv = {
      PDF_OCR_URL: process.env.PDF_OCR_URL,
      PDF_OCR_MAX_BYTES: process.env.PDF_OCR_MAX_BYTES,
      PDF_OCR_TIMEOUT_MS: process.env.PDF_OCR_TIMEOUT_MS,
      RUNPOD_MU_POD_ID: process.env.RUNPOD_MU_POD_ID,
      RUNPOD_MU_API_KEY: process.env.RUNPOD_MU_API_KEY,
      FC_COMPAT_APP_ROOT: process.env.FC_COMPAT_APP_ROOT,
    };
    mockOcr = await startMockServer((req, res) => ocrHandler(req, res));
  });

  beforeEach(() => {
    process.env.PDF_OCR_URL = mockOcr.url + "/runpod/v2/";
    delete process.env.PDF_OCR_MAX_BYTES;
    delete process.env.PDF_OCR_TIMEOUT_MS;
    process.env.RUNPOD_MU_POD_ID = "testpod";
    process.env.RUNPOD_MU_API_KEY = "testkey";
  });

  after(async () => {
    await mockOcr.close();
    for (const [k, v] of Object.entries(savedEnv)) {
      if (v === undefined) delete process.env[k];
      else process.env[k] = v;
    }
  });

  test("OCR success returns rendered markdown/html, omits original, keeps temp file", async () => {
    let seen;
    ocrHandler = (req, res) => {
      const chunks = [];
      req.on("data", (c) => chunks.push(c));
      req.on("end", () => {
        seen = {
          method: req.method,
          url: req.url,
          auth: req.headers.authorization,
          body: JSON.parse(Buffer.concat(chunks).toString("utf8")),
        };
        res.writeHead(200, { "content-type": "application/json" });
        res.end(
          JSON.stringify({
            id: "job-1",
            status: "COMPLETED",
            output: { markdown: "# OCR Title\n\nParagraph text." },
          }),
        );
      });
    };

    const pdf = makeTempPdf("%PDF-1.4\nhelloocr\n");
    try {
      let originalCalled = false;
      const wrapped = compat.wrapScrapePDFWithParsePDF(
        async () => {
          originalCalled = true;
          return { markdown: "fallback", html: "fallback" };
        },
        { appRoot: APP_ROOT },
      );

      const meta = {
        id: "scrape-123",
        options: { parsers: ["pdf"] },
        logger: makeLogger(),
        abort: makeAbort({ scrapeTimeout: 10_000 }),
      };

      const res = await wrapped(meta, pdf.filePath, 5);
      assert.equal(originalCalled, false);
      assert.equal(res.markdown, "# OCR Title\n\nParagraph text.");
      assert.match(res.html, /<h1[^>]*>OCR Title<\/h1>/);
      assert.equal(fs.existsSync(pdf.filePath), true);

      assert.equal(seen.method, "POST");
      assert.equal(seen.url, "/runpod/v2/testpod/runsync");
      assert.equal(seen.auth, "Bearer testkey");
      assert.equal(seen.body.input.id, "scrape-123");
      assert.equal(seen.body.input.filename, "sample.pdf");
      assert.equal(seen.body.input.max_pages, 5);
      assert.equal(
        Buffer.from(seen.body.input.file_content, "base64").toString("utf8"),
        "%PDF-1.4\nhelloocr\n",
      );
    } finally {
      pdf.cleanup();
    }
  });

  test("OCR appends .pdf suffix when temp file has no extension (upstream downloadFile)", async () => {
    let seen;
    ocrHandler = (req, res) => {
      const chunks = [];
      req.on("data", (c) => chunks.push(c));
      req.on("end", () => {
        seen = JSON.parse(Buffer.concat(chunks).toString("utf8"));
        res.writeHead(200, { "content-type": "application/json" });
        res.end(
          JSON.stringify({
            id: "job-noext",
            status: "COMPLETED",
            output: { markdown: "# Extensionless OK" },
          }),
        );
      });
    };

    const tempName = "tempFile-test--01234567-89ab-cdef-0123-456789abcdef";
    const pdf = makeTempPdf("%PDF-1.4\nnoext\n", tempName);
    try {
      const wrapped = compat.wrapScrapePDFWithParsePDF(
        async () => {
          throw new Error("should not fall back");
        },
        { appRoot: APP_ROOT },
      );

      const res = await wrapped(
        {
          id: "scrape-noext",
          options: { parsers: ["pdf"] },
          logger: makeLogger(),
          abort: makeAbort({ scrapeTimeout: 10_000 }),
        },
        pdf.filePath,
      );
      assert.equal(res.markdown, "# Extensionless OK");
      assert.equal(seen.input.filename, `${tempName}.pdf`);
      assert.match(seen.input.filename, /\.pdf$/i);
      assert.doesNotMatch(seen.input.filename, /\.pdf\.pdf$/i);
    } finally {
      pdf.cleanup();
    }
  });

  test("OCR falls back on 502, non-COMPLETED, empty markdown, and timeout", async () => {
    const cases = [
      {
        name: "http 502",
        handler: (_req, res) => {
          res.writeHead(502, { "content-type": "application/json" });
          res.end(JSON.stringify({ error: "mineru down" }));
        },
      },
      {
        name: "non-COMPLETED",
        handler: (_req, res) => {
          res.writeHead(200, { "content-type": "application/json" });
          res.end(JSON.stringify({ id: "j", status: "FAILED", output: {} }));
        },
      },
      {
        name: "empty markdown",
        handler: (_req, res) => {
          res.writeHead(200, { "content-type": "application/json" });
          res.end(
            JSON.stringify({ id: "j", status: "COMPLETED", output: { markdown: "   " } }),
          );
        },
      },
      {
        name: "timeout",
        timeoutMs: 80,
        handler: (_req, res) => {
          setTimeout(() => {
            if (!res.writableEnded) {
              res.writeHead(200, { "content-type": "application/json" });
              res.end(
                JSON.stringify({ id: "j", status: "COMPLETED", output: { markdown: "late" } }),
              );
            }
          }, 400);
        },
      },
    ];

    const pdf = makeTempPdf("%PDF-1.4\nfallback\n");
    try {
      for (const tc of cases) {
        ocrHandler = tc.handler;
        if (tc.timeoutMs) process.env.PDF_OCR_TIMEOUT_MS = String(tc.timeoutMs);
        else delete process.env.PDF_OCR_TIMEOUT_MS;

        let calls = 0;
        const wrapped = compat.wrapScrapePDFWithParsePDF(
          async () => {
            calls++;
            return { markdown: "from-pdf-parse", html: "from-pdf-parse" };
          },
          { appRoot: APP_ROOT },
        );

        const res = await wrapped(
          { id: "s1", options: { parsers: ["pdf"] }, logger: makeLogger(), abort: makeAbort() },
          pdf.filePath,
          undefined,
        );
        assert.equal(calls, 1, `expected fallback for ${tc.name}`);
        assert.equal(res.markdown, "from-pdf-parse", `wrong markdown for ${tc.name}`);
        assert.equal(fs.existsSync(pdf.filePath), true, `temp file deleted for ${tc.name}`);
      }
    } finally {
      pdf.cleanup();
    }
  });

  test("OCR skips on >maxBytes, empty file, fast mode, and unset PDF_OCR_URL", async () => {
    let ocrHits = 0;
    ocrHandler = (_req, res) => {
      ocrHits++;
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ status: "COMPLETED", output: { markdown: "should not hit" } }));
    };

    const bigPdf = makeTempPdf("%PDF-1.4\n" + "x".repeat(200));
    const emptyPdf = makeTempPdf("");
    try {
      let calls = 0;
      const wrapped = compat.wrapScrapePDFWithParsePDF(
        async () => {
          calls++;
          return { markdown: "orig", html: "orig" };
        },
        { appRoot: APP_ROOT },
      );

      // >maxBytes
      process.env.PDF_OCR_MAX_BYTES = "32";
      await wrapped({ id: "1", options: {}, logger: makeLogger(), abort: makeAbort() }, bigPdf.filePath);
      delete process.env.PDF_OCR_MAX_BYTES;

      // empty file
      await wrapped({ id: "2", options: {}, logger: makeLogger(), abort: makeAbort() }, emptyPdf.filePath);

      // fast mode
      await wrapped(
        { id: "3", options: { parsers: [{ type: "pdf", mode: "fast" }] }, logger: makeLogger(), abort: makeAbort() },
        bigPdf.filePath,
      );

      // unset PDF_OCR_URL
      delete process.env.PDF_OCR_URL;
      await wrapped({ id: "4", options: {}, logger: makeLogger(), abort: makeAbort() }, bigPdf.filePath);

      assert.equal(ocrHits, 0);
      assert.equal(calls, 4);
    } finally {
      bigPdf.cleanup();
      emptyPdf.cleanup();
    }
  });

  test("OCR propagates meta.abort before and during fetch without fallback", async () => {
    let ocrHits = 0;
    const pdf = makeTempPdf("%PDF-1.4\nabort\n");
    try {
      // Pre-aborted
      ocrHandler = (_req, res) => {
        ocrHits++;
        res.writeHead(200).end("{}");
      };
      let origCalls = 0;
      const wrapped = compat.wrapScrapePDFWithParsePDF(
        async () => {
          origCalls++;
          return { markdown: "orig", html: "orig" };
        },
        { appRoot: APP_ROOT },
      );

      await assert.rejects(
        () =>
          wrapped(
            { id: "a1", options: {}, logger: makeLogger(), abort: makeAbort({ aborted: true }) },
            pdf.filePath,
          ),
        (err) => err.name === "AbortManagerThrownError",
      );
      assert.equal(ocrHits, 0);
      assert.equal(origCalls, 0);

      // Aborted mid-request
      const abortCtrl = makeAbort();
      ocrHandler = (_req, res) => {
        ocrHits++;
        setTimeout(() => abortCtrl.abort(new Error("user cancel")), 30);
        setTimeout(() => {
          if (!res.writableEnded) {
            res.writeHead(200, { "content-type": "application/json" });
            res.end(JSON.stringify({ status: "COMPLETED", output: { markdown: "late" } }));
          }
        }, 300);
      };

      await assert.rejects(
        () =>
          wrapped(
            { id: "a2", options: {}, logger: makeLogger(), abort: abortCtrl },
            pdf.filePath,
          ),
        (err) => err.name === "AbortManagerThrownError",
      );
      assert.equal(ocrHits, 1);
      assert.equal(origCalls, 0);
      assert.equal(fs.existsSync(pdf.filePath), true);
    } finally {
      pdf.cleanup();
    }
  });

  test("installOcrWrapper patches pdfParse and is visible through pdf/index.js re-export", () => {
    withNativeStub(() => {
      const pdfParseMod = require(path.join(APP_ROOT, "dist/src/scraper/scrapeURL/engines/pdf/pdfParse.js"));
      const pdfIndexMod = require(path.join(APP_ROOT, "dist/src/scraper/scrapeURL/engines/pdf/index.js"));
      const beforeFn = pdfParseMod.scrapePDFWithParsePDF;
      assert.equal(compat.installOcrWrapper({ appRoot: APP_ROOT }), true);
      assert.notEqual(pdfParseMod.scrapePDFWithParsePDF, beforeFn);
      assert.equal(pdfIndexMod.scrapePDFWithParsePDF, pdfParseMod.scrapePDFWithParsePDF);
      // Idempotent second call
      const wrappedFn = pdfParseMod.scrapePDFWithParsePDF;
      assert.equal(compat.installOcrWrapper({ appRoot: APP_ROOT }), true);
      assert.equal(pdfParseMod.scrapePDFWithParsePDF, wrappedFn);
    });
  });
});

integrationDescribe("integration: research & developer routes + Express 5 + Zod", () => {
  let mockUpstream;
  let upstreamHandler;
  let apiServer;
  let savedProxyUrl;

  before(async () => {
    savedProxyUrl = process.env.RESEARCH_PROXY_URL;
    mockUpstream = await startMockServer((req, res) => upstreamHandler(req, res));

    const express = require(require.resolve("express", { paths: [APP_ROOT] }));
    const app = express();
    app.use(express.json());
    const v2 = express.Router();
    compat.registerCompatRoutes({ v2 }, { appRoot: APP_ROOT });
    app.use("/v2", v2);
    apiServer = await new Promise((resolve) => {
      const s = app.listen(0, "127.0.0.1", () => {
        resolve({
          url: `http://127.0.0.1:${s.address().port}`,
          close: () => new Promise((r) => s.close(() => r())),
        });
      });
    });
  });

  beforeEach(() => {
    process.env.RESEARCH_PROXY_URL = mockUpstream.url;
  });

  after(async () => {
    await apiServer.close();
    await mockUpstream.close();
    if (savedProxyUrl === undefined) delete process.env.RESEARCH_PROXY_URL;
    else process.env.RESEARCH_PROXY_URL = savedProxyUrl;
  });

  test("maps papers search with multi-value query params and forwards headers", async () => {
    let seen;
    upstreamHandler = (req, res) => {
      seen = { method: req.method, url: req.url, headers: req.headers };
      res.writeHead(200, {
        "content-type": "application/json",
        "x-request-id": "req-abc",
      });
      res.end(
        JSON.stringify({
          success: true,
          results: [{ paperId: "p1", createdDate: "2026-01-01" }],
        }),
      );
    };

    const r = await fetch(
      `${apiServer.url}/v2/search/research/papers?query=llm&k=5&authors=Alice&authors=Bob&categories=cs.AI&categories=cs.CL&from=2025-01-01&to=2025-12-31&sort=relevance`,
      { headers: { accept: "application/json", "x-request-id": "req-abc" } },
    );
    assert.equal(r.status, 200);
    assert.equal(r.headers.get("x-request-id"), "req-abc");
    const json = await r.json();
    assert.equal(json.results[0].paperId, "p1");
    assert.equal(json.results[0].paper_id, undefined); // non-legacy

    const u = new URL(mockUpstream.url + seen.url);
    assert.equal(seen.method, "GET");
    assert.equal(u.pathname, "/v2/research/papers");
    assert.equal(u.searchParams.get("query"), "llm");
    assert.equal(u.searchParams.get("k"), "5");
    assert.deepEqual(u.searchParams.getAll("authors"), ["Alice", "Bob"]);
    assert.deepEqual(u.searchParams.getAll("categories"), ["cs.AI", "cs.CL"]);
    assert.equal(u.searchParams.get("from"), "2025-01-01");
    assert.equal(u.searchParams.get("to"), "2025-12-31");
    assert.equal(u.searchParams.get("sort"), "relevance");
    assert.equal(seen.headers["x-request-id"], "req-abc");
    assert.equal(seen.headers.accept, "application/json");
  });

  test("maps similar/inspect/read/github routes with DOI %2F encoding", async () => {
    const seenUrls = [];
    upstreamHandler = (req, res) => {
      seenUrls.push(req.url);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ success: true, paperId: "10.1000/xyz", poolSize: 2 }));
    };

    const doi = encodeURIComponent("10.1000/xyz");

    // similar must match before /:id
    const sim = await fetch(
      `${apiServer.url}/v2/search/research/papers/${doi}/similar?intent=scaling&mode=citers&k=3&rerank=true&anchor=a1&anchor=a2`,
    );
    assert.equal(sim.status, 200);

    // inspect (no query)
    const insp = await fetch(`${apiServer.url}/v2/search/research/papers/${doi}`);
    assert.equal(insp.status, 200);

    // read (with query + k + offset)
    const read = await fetch(
      `${apiServer.url}/v2/search/research/papers/${doi}?query=method&k=4&offset=0`,
    );
    assert.equal(read.status, 200);

    // github legacy
    const gh = await fetch(
      `${apiServer.url}/v2/search/research/github?query=firecrawl&k=7`,
    );
    assert.equal(gh.status, 200);

    assert.equal(
      seenUrls[0],
      `/v2/research/papers/${doi}/similar?intent=scaling&mode=citers&k=3&rerank=true&anchor=a1&anchor=a2`,
    );
    assert.equal(seenUrls[1], `/v2/research/papers/${doi}`);
    assert.equal(seenUrls[2], `/v2/research/papers/${doi}?query=method&k=4&offset=0`);
    assert.equal(seenUrls[3], "/v2/research/github?query=firecrawl&k=7");
  });

  test("maps protein lookup route and rejects invalid protein/organism queries", async () => {
    let seen;
    upstreamHandler = (req, res) => {
      seen = new URL(mockUpstream.url + req.url);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          success: true,
          release: "2026_04",
          match: "found",
          protein: { accession: "Q6P087", matchedBy: "gene" },
        }),
      );
    };

    const r = await fetch(
      `${apiServer.url}/v2/search/research/proteins?protein=RPUSD3&organism=Homo%20sapiens&origin=test`,
    );
    assert.equal(r.status, 200);
    const body = await r.json();
    assert.equal(body.match, "found");
    assert.equal(seen.pathname, "/v2/research/proteins");
    assert.equal(seen.searchParams.get("protein"), "RPUSD3");
    assert.equal(seen.searchParams.get("organism"), "Homo sapiens");
    assert.equal(seen.searchParams.get("origin"), "test");

    let upstreamCalls = 0;
    upstreamHandler = (_req, res) => {
      upstreamCalls += 1;
      res.writeHead(200).end("{}");
    };
    const tooLong = "x".repeat(201);
    const badUrls = [
      "/v2/search/research/proteins",
      `/v2/search/research/proteins?protein=${tooLong}`,
      "/v2/search/research/proteins?protein=RPUSD3&organism=",
      "/v2/search/research/proteins?protein=RPUSD3&unknown=1",
    ];
    for (const p of badUrls) {
      const bad = await fetch(apiServer.url + p);
      assert.equal(bad.status, 400, `expected 400 for ${p}`);
      const payload = await bad.json();
      assert.equal(payload.success, false);
      assert.equal(payload.error, "Invalid query parameters");
      assert.ok(Array.isArray(payload.details));
    }
    assert.equal(upstreamCalls, 0);
  });

  test("legacy /v2/research/* aliases add snake_case fields on 2xx JSON", async () => {
    upstreamHandler = (_req, res) => {
      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          success: true,
          poolSize: 10,
          results: [{ paperId: "p1", readmeUrl: "https://example.invalid/r", contentMd: "md" }],
        }),
      );
    };

    const r = await fetch(`${apiServer.url}/v2/research/papers?query=test`);
    assert.equal(r.status, 200);
    const body = await r.json();
    assert.equal(body.pool_size, 10);
    assert.equal(body.results[0].paper_id, "p1");
    assert.equal(body.results[0].readme_url, "https://example.invalid/r");
    assert.equal(body.results[0].content_md, "md");

    const gh = await fetch(`${apiServer.url}/v2/research/github?query=test`);
    assert.equal(gh.status, 200);
    const ghBody = await gh.json();
    assert.equal(ghBody.pool_size, 10);
  });

  test("developer GET/POST aliases map to /v2/code/search", async () => {
    const seen = [];
    upstreamHandler = (req, res) => {
      seen.push(req.url);
      res.writeHead(200, { "content-type": "application/json" });
      res.end(JSON.stringify({ results: [{ url: "https://example.invalid/repo" }] }));
    };

    const r1 = await fetch(
      `${apiServer.url}/v2/search/developer?query=retry&k=3&repos=a/b&repos=c/d&archived=false`,
    );
    assert.equal(r1.status, 200);

    const r2 = await fetch(`${apiServer.url}/v2/developer/search`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        query: "zod schema",
        k: 5,
        language: "typescript",
        passages: 2,
        archived: true,
      }),
    });
    assert.equal(r2.status, 200);

    const r3 = await fetch(`${apiServer.url}/v2/developer`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ query: "node worker", k: 2 }),
    });
    assert.equal(r3.status, 200);

    assert.equal(
      seen[0],
      "/v2/code/search?query=retry&k=3&repos=a%2Fb&repos=c%2Fd&archived=false",
    );
    assert.equal(
      seen[1],
      "/v2/code/search?query=zod+schema&k=5&passages=2&language=typescript&archived=true",
    );
    assert.equal(seen[2], "/v2/code/search?query=node+worker&k=2");
  });

  test("validates query/k/inspect constraints with 400 Invalid query parameters", async () => {
    upstreamHandler = (_req, res) => res.writeHead(200).end("{}");

    const badUrls = [
      "/v2/search/research/papers", // missing query
      "/v2/search/research/papers?query=ok&k=0",
      "/v2/search/research/papers?query=ok&k=501",
      "/v2/search/research/papers?query=ok&k=abc",
      "/v2/search/research/papers?query=ok&unknown=1",
      "/v2/search/research/papers/id1?k=5", // k without query on inspect
      "/v2/search/research/papers/id1?offset=0", // offset without query on inspect
      "/v2/search/research/papers/id1?query=ok&offset=-1", // negative offset
      "/v2/search/research/papers/id1/similar", // missing intent
      "/v2/search/research/proteins", // missing protein
      `/v2/search/research/proteins?protein=${"x".repeat(201)}`,
      "/v2/search/research/proteins?protein=RPUSD3&organism=",
      "/v2/search/developer", // missing query
      "/v2/search/developer?query=ok&k=101",
    ];
    for (const p of badUrls) {
      const r = await fetch(apiServer.url + p);
      assert.equal(r.status, 400, `expected 400 for ${p}`);
      const body = await r.json();
      assert.equal(body.success, false);
      assert.equal(body.error, "Invalid query parameters");
      assert.ok(Array.isArray(body.details));
    }
  });

  test("passes through 404/503, returns 504 on timeout, 502 on disconnect, 404 when unset", async () => {
    // 404 JSON passthrough
    upstreamHandler = (_req, res) => {
      res.writeHead(404, { "content-type": "application/json" });
      res.end(JSON.stringify({ detail: "paper not found: missing" }));
    };
    const r404 = await fetch(`${apiServer.url}/v2/search/research/papers/missing`);
    assert.equal(r404.status, 404);
    assert.deepEqual(await r404.json(), { detail: "paper not found: missing" });

    // 503 JSON passthrough
    upstreamHandler = (_req, res) => {
      res.writeHead(503, { "content-type": "application/json" });
      res.end(JSON.stringify({ detail: "github token missing" }));
    };
    const r503 = await fetch(`${apiServer.url}/v2/search/developer?query=abc`);
    assert.equal(r503.status, 503);
    assert.deepEqual(await r503.json(), { detail: "github token missing" });

    // 502 on connection refused
    const closedPort = mockUpstream.port;
    const dead = await startMockServer((_req, res) => res.end());
    const deadUrl = dead.url;
    await dead.close();
    assert.ok(closedPort > 0);
    process.env.RESEARCH_PROXY_URL = deadUrl;
    const r502 = await fetch(`${apiServer.url}/v2/search/research/papers?query=abc`);
    assert.equal(r502.status, 502);

    // 502 on invalid/unsupported RESEARCH_PROXY_URL (must not throw 500)
    for (const badUrl of ["research-proxy:3100", "://bad-url"]) {
      process.env.RESEARCH_PROXY_URL = badUrl;
      const rBadUrl = await fetch(`${apiServer.url}/v2/search/research/papers?query=abc`);
      assert.equal(rBadUrl.status, 502, `expected 502 for RESEARCH_PROXY_URL=${badUrl}`);
    }

    // 404 when RESEARCH_PROXY_URL unset
    delete process.env.RESEARCH_PROXY_URL;
    const rUnset = await fetch(`${apiServer.url}/v2/search/research/papers?query=abc`);
    assert.equal(rUnset.status, 404);
    const rUnsetNoQuery = await fetch(`${apiServer.url}/v2/search/developer`);
    assert.equal(rUnsetNoQuery.status, 404);

    // 504 on TimeoutError via custom fetchImpl
    process.env.RESEARCH_PROXY_URL = mockUpstream.url;
    const express = require(require.resolve("express", { paths: [APP_ROOT] }));
    const timeoutApp = express();
    const tv2 = express.Router();
    compat.registerCompatRoutes(
      { v2: tv2 },
      {
        appRoot: APP_ROOT,
        fetchImpl: async () => {
          throw new DOMException("timed out", "TimeoutError");
        },
      },
    );
    timeoutApp.use("/v2", tv2);
    const tServer = await new Promise((resolve) => {
      const s = timeoutApp.listen(0, "127.0.0.1", () =>
        resolve({
          url: `http://127.0.0.1:${s.address().port}`,
          close: () => new Promise((r) => s.close(() => r())),
        }),
      );
    });
    try {
      const r504 = await fetch(`${tServer.url}/v2/search/research/papers?query=slow`);
      assert.equal(r504.status, 504);
    } finally {
      await tServer.close();
    }
  });
});

integrationDescribe("integration: service wrapper, categories schema & search.plan hook", () => {
  let serviceIndex;
  let serviceMod;
  let planHookMod;
  let queryBuilderMod;
  let mockProxy;
  let proxyHandler;
  let savedProxyUrl;

  before(async () => {
    savedProxyUrl = process.env.RESEARCH_PROXY_URL;
    mockProxy = await startMockServer((req, res) => proxyHandler(req, res));
    serviceMod = require(path.join(APP_ROOT, "dist/src/service/service.js"));
    serviceIndex = require(path.join(APP_ROOT, "dist/src/service/index.js"));
    planHookMod = require(path.join(APP_ROOT, "dist/src/search/plan-hook.js"));
    queryBuilderMod = require(path.join(APP_ROOT, "dist/src/lib/search-query-builder.js"));
    compat.installServiceWrapper({ appRoot: APP_ROOT });
  });

  beforeEach(() => {
    process.env.RESEARCH_PROXY_URL = mockProxy.url;
  });

  afterEach(() => {
    serviceMod.replaceService(undefined);
  });

  after(async () => {
    await mockProxy.close();
    if (savedProxyUrl === undefined) delete process.env.RESEARCH_PROXY_URL;
    else process.env.RESEARCH_PROXY_URL = savedProxyUrl;
  });

  test("createService getter exposes fc-compat extension, hooks, schema, and routes", () => {
    const svc = serviceIndex.createService(
      { modules: serviceIndex.defaultModules() },
      serviceIndex.coreParts(),
    );
    const desc = svc.describe();
    assert.ok(desc.extensions.includes("fc-compat"));
    assert.deepEqual(desc.hooks["process.start"], ["fc-compat"]);
    assert.deepEqual(desc.hooks["search.plan"], ["fc-compat"]);
    assert.equal(desc.request.search.categories, "fc-compat");

    const paths = desc.routes
      .filter((r) => r.owner === "fc-compat" && r.router === "v2")
      .map((r) => `${r.method} ${r.path}`);
    assert.ok(paths.includes("GET /v2/search/research/papers"));
    assert.ok(paths.includes("GET /v2/search/research/papers/:id/similar"));
    assert.ok(paths.includes("GET /v2/search/research/papers/:id"));
    assert.ok(paths.includes("GET /v2/search/research/github"));
    assert.ok(paths.includes("GET /v2/search/research/proteins"));
    assert.ok(paths.includes("GET /v2/research/papers"));
    assert.ok(paths.includes("GET /v2/research/proteins"));
    assert.ok(paths.includes("GET /v2/search/developer"));
    assert.ok(paths.includes("POST /v2/search/developer"));
    assert.ok(paths.includes("GET /v2/developer/search"));
    assert.ok(paths.includes("POST /v2/developer/search"));
    assert.ok(paths.includes("GET /v2/developer"));
    assert.ok(paths.includes("POST /v2/developer"));

    // Verify /similar is registered before /:id
    assert.ok(
      paths.indexOf("GET /v2/search/research/papers/:id/similar") <
        paths.indexOf("GET /v2/search/research/papers/:id"),
    );
    assert.ok(
      paths.indexOf("GET /v2/research/papers/:id/similar") <
        paths.indexOf("GET /v2/research/papers/:id"),
    );
  });

  test("compiled v2 search schema accepts valid categories and rejects github/mixed", () => {
    const svc = serviceIndex.createService(
      { modules: serviceIndex.defaultModules() },
      serviceIndex.coreParts(),
    );
    const schema = withNativeStub(() => svc.schemas.search);

    const valid = [
      { query: "a" },
      { query: "a", categories: ["pdf"] },
      { query: "a", categories: ["research"] },
      { query: "a", categories: ["pdf", "research"] },
      { query: "a", categories: [{ type: "pdf" }, { type: "research", sites: ["arxiv.org"] }] },
      { query: "a", categories: ["developer"] },
      { query: "a", categories: [{ type: "developer" }] },
      { query: "a", categories: ["gov"] },
      { query: "a", categories: [{ type: "gov" }] },
    ];
    for (const body of valid) {
      const parsed = schema.safeParse(body);
      assert.equal(parsed.success, true, `expected valid: ${JSON.stringify(body)}`);
    }

    const gh = schema.safeParse({ query: "a", categories: ["github"] });
    assert.equal(gh.success, false);
    assert.match(gh.error.issues[0].message, /github.*removed/i);

    const ghObj = schema.safeParse({ query: "a", categories: [{ type: "github" }] });
    assert.equal(ghObj.success, false);

    const mixedCases = [
      { query: "a", categories: ["developer", "pdf"] },
      { query: "a", categories: ["developer", "research"] },
      { query: "a", categories: ["developer", "gov"] },
      { query: "a", categories: [{ type: "gov" }, { type: "pdf" }] },
      { query: "a", categories: ["news"] },
      { query: "a", categories: [{ type: "pdf", extra: true }] },
    ];
    for (const body of mixedCases) {
      const parsed = schema.safeParse(body);
      assert.equal(parsed.success, false, `expected invalid: ${JSON.stringify(body)}`);
    }
  });

  test("search.plan routes developer, zeroes gov, and passes through research/pdf", async () => {
    const svc = serviceIndex.createService(
      { modules: serviceIndex.defaultModules() },
      serviceIndex.coreParts(),
    );
    serviceMod.replaceService(svc);

    let seenUrl;
    proxyHandler = (req, res) => {
      seenUrl = req.url;
      res.writeHead(200, { "content-type": "application/json" });
      res.end(
        JSON.stringify({
          results: [
            {
              url: "https://example.invalid/doc1",
              title: "Doc One",
              passages: [{ text: "first passage" }],
            },
            {
              url: "https://example.invalid/doc2",
              title: "   ",
              passages: [],
            },
            {
              url: "",
              title: "Empty URL dropped",
            },
          ],
        }),
      );
    };

    // Developer success
    const devState = {};
    const devPlan = await planHookMod.applySearchPlanHook(
      { query: "async hooks", limit: 5, sources: [{ type: "web" }] },
      {
        ctx: { teamId: "local", zeroDataRetention: false },
        body: { categories: [{ type: "developer" }], timeout: 10_000 },
        state: devState,
        logger: makeLogger(),
      },
    );
    assert.equal(seenUrl, "/v2/code/search?query=async+hooks&k=5");
    assert.deepEqual(devPlan.sources, []);
    assert.equal(devState.indexResultsCount, 2);
    assert.deepEqual(devState.routedResults, [
      {
        url: "https://example.invalid/doc1",
        title: "Doc One",
        description: "first passage",
        position: 1,
        category: "developer",
      },
      {
        url: "https://example.invalid/doc2",
        title: "https://example.invalid/doc2",
        description: "",
        position: 2,
        category: "developer",
      },
    ]);

    // Developer upstream 503 -> safe empty array
    proxyHandler = (_req, res) => {
      res.writeHead(503, { "content-type": "application/json" });
      res.end(JSON.stringify({ detail: "down" }));
    };
    const devFailState = {};
    const devFailPlan = await planHookMod.applySearchPlanHook(
      { query: "x", limit: 3, sources: [{ type: "web" }] },
      {
        ctx: { teamId: "local" },
        body: { categories: [{ type: "developer" }] },
        state: devFailState,
        logger: makeLogger(),
      },
    );
    assert.deepEqual(devFailPlan.sources, []);
    assert.deepEqual(devFailState.routedResults, []);
    assert.equal(devFailState.indexResultsCount, 0);

    // Developer malformed/unsupported RESEARCH_PROXY_URL -> safe empty array (no throw/500)
    const savedUrlForDev = process.env.RESEARCH_PROXY_URL;
    try {
      for (const badUrl of ["research-proxy:3100", "://bad-url"]) {
        process.env.RESEARCH_PROXY_URL = badUrl;
        const devBadUrlState = {};
        const devBadUrlPlan = await planHookMod.applySearchPlanHook(
          { query: "x", limit: 3, sources: [{ type: "web" }] },
          {
            ctx: { teamId: "local" },
            body: { categories: [{ type: "developer" }] },
            state: devBadUrlState,
            logger: makeLogger(),
          },
        );
        assert.deepEqual(devBadUrlPlan.sources, [], `sources for ${badUrl}`);
        assert.deepEqual(devBadUrlState.routedResults, [], `routedResults for ${badUrl}`);
        assert.equal(devBadUrlState.indexResultsCount, 0, `count for ${badUrl}`);
      }
    } finally {
      process.env.RESEARCH_PROXY_URL = savedUrlForDev;
    }

    // Gov -> empty routedResults
    const govState = {};
    const govPlan = await planHookMod.applySearchPlanHook(
      { query: "statute", limit: 5, sources: [{ type: "web" }] },
      {
        ctx: { teamId: "local" },
        body: { categories: [{ type: "gov" }] },
        state: govState,
        logger: makeLogger(),
      },
    );
    assert.deepEqual(govPlan.sources, []);
    assert.deepEqual(govState.routedResults, []);
    assert.equal(govState.indexResultsCount, 0);

    // Research -> untouched plan, core buildSearchQuery adds 14 academic sites
    const resState = {};
    const resPlan = await planHookMod.applySearchPlanHook(
      { query: "transformer", limit: 5, sources: [{ type: "web" }] },
      {
        ctx: { teamId: "local" },
        body: { categories: [{ type: "research" }] },
        state: resState,
        logger: makeLogger(),
      },
    );
    assert.deepEqual(resPlan.sources, [{ type: "web" }]);
    assert.equal(resState.routedResults, undefined);
    const built = queryBuilderMod.buildSearchQuery(resPlan.query, [{ type: "research" }]);
    assert.equal(queryBuilderMod.getDefaultResearchSites().length, 14);
    assert.match(built.query, /site:arxiv\.org/);
    assert.match(built.query, /site:pubmed\.ncbi\.nlm\.nih\.gov/);
  });

  test("process.start role gate loads pdfParse only for OCR roles", () => {
    const out = execFileSync(
      process.execPath,
      [
        "-e",
        `
        const path = require("node:path");
        const appRoot = process.env.FC_COMPAT_APP_ROOT;
        const pdfParseFile = path.resolve(appRoot, "dist/src/scraper/scrapeURL/engines/pdf/pdfParse.js");
        const svc = require(path.join(appRoot, "dist/src/service/index.js"));
        const s = svc.createService({ modules: svc.defaultModules() }, svc.coreParts());
        (async () => {
          await s.hooks.run("process.start", { role: "harness" });
          await s.hooks.run("process.start", { role: "nuq-prefetch-worker" });
          await s.hooks.run("process.start", { role: "nuq-reconciler-worker" });
          const loadedBefore = Boolean(require.cache[pdfParseFile]);
          await s.hooks.run("process.start", { role: "api" });
          const loadedAfter = Boolean(require.cache[pdfParseFile]);
          console.log(JSON.stringify({ loadedBefore, loadedAfter, extensions: s.describe().extensions }));
        })();
        `,
      ],
      {
        env: {
          ...process.env,
          FC_COMPAT_APP_ROOT: APP_ROOT,
          NODE_OPTIONS: `--require ${PRELOAD_PATH}`,
          FC_COMPAT_NO_AUTO_INSTALL: "",
        },
        encoding: "utf8",
      },
    );
    const parsed = JSON.parse(out.trim().split("\n").pop());
    assert.equal(parsed.loadedBefore, false);
    assert.equal(parsed.loadedAfter, true);
    assert.ok(parsed.extensions.includes("fc-compat"));
  });
});
