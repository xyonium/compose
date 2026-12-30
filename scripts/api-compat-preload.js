"use strict";

const { isMainThread } = require("node:worker_threads");
if (!isMainThread) {
  return;
}

const fsp = require("node:fs/promises");
const path = require("node:path");

const EXTENSION_NAME = "fc-compat";
const DEFAULT_APP_ROOT = "/app";
// Firecrawl's PDF download / parse-upload cap is 50 MiB; the OCR adapter is
// still limited by its own 300s MinerU budget and the request scrapeTimeout.
const DEFAULT_OCR_MAX_BYTES = 50 * 1024 * 1024;
const DEFAULT_OCR_TIMEOUT_MS = 240_000;

const DEVELOPER_SEARCH_TIMEOUT_MS = 15_000;
const PAPER_SEARCH_TIMEOUT_MS = 30_000;
const PAPER_INSPECT_TIMEOUT_MS = 5_000;
const SIMILAR_PAPERS_TIMEOUT_MS = 10_000;
const PAPER_READ_TIMEOUT_MS = 120_000;
const GITHUB_SEARCH_TIMEOUT_MS = 12_000;
const PROTEIN_LOOKUP_TIMEOUT_MS = 15_000;

const OCR_ROLES = new Set([
  "api",
  "queue-worker",
  "nuq-worker",
  "nuq-fdb-worker",
]);

const FORWARDED_REQUEST_HEADERS = ["accept", "x-request-id"];
const FORWARDED_RESPONSE_HEADERS = ["content-type", "x-request-id"];

const DEVELOPER_SEARCH_QUERY_KEYS = [
  "query",
  "k",
  "types",
  "repos",
  "sources",
  "passages",
  "language",
  "topic",
  "license",
  "min_stars",
  "max_stars",
  "archived",
  "fork",
  "skills",
];

const LEGACY_SNAKE_CASE_ALIASES = Object.freeze({
  paperId: "paper_id",
  primaryId: "primary_id",
  createdDate: "created_date",
  updateDate: "update_date",
  articleRank: "article_rank",
  seedOverlap: "seed_overlap",
  poolSize: "pool_size",
  resultType: "result_type",
  pageType: "page_type",
  segmentCount: "segment_count",
  readmeUrl: "readme_url",
  contentMd: "content_md",
});

const GITHUB_CATEGORY_REMOVED =
  "The 'github' search category was removed. To search GitHub issues, pull requests and READMEs, send the 'developer' category on its own (it can't be combined with other categories), or call GET or POST /v2/search/developer (https://docs.firecrawl.dev/features/developer). To keep web results from github.com, use includeDomains: [\"github.com\"].";

// The self-hosted v2.11.989 API rejects `maxAge` on POST /v2/scrape. The
// official 3.47 MCP already strips it after a 400 on self-hosted deployments;
// old clients (e.g. DSH dsh-web-firecrawl 0.1.1) still send it, so ignore it
// here instead of turning every scrape into a 400.
const LEGACY_SCRAPE_OPTION_KEYS = Object.freeze(["maxAge"]);

const SERVICE_WRAP_FLAG = Symbol.for("fc-compat.service-wrapped");
const OCR_WRAP_FLAG = Symbol.for("fc-compat.ocr-wrapped");

function getAppRoot(override) {
  return path.resolve(override || process.env.FC_COMPAT_APP_ROOT || DEFAULT_APP_ROOT);
}

function appRequire(relPath, appRoot) {
  return require(path.join(getAppRoot(appRoot), relPath));
}

function resolveFromApp(pkgName, appRoot) {
  const root = getAppRoot(appRoot);
  return require(require.resolve(pkgName, { paths: [root] }));
}

function positiveIntEnv(name, fallback) {
  const raw = process.env[name];
  if (!raw) {
    return fallback;
  }
  const n = Number(raw);
  if (Number.isFinite(n) && n > 0) {
    return Math.floor(n);
  }
  return fallback;
}

function trimTrailingSlashes(url) {
  return String(url || "").trim().replace(/\/+$/, "");
}

function stripLegacyScrapeFields(req, res, next) {
  try {
    if (
      req &&
      req.method === "POST" &&
      req.body &&
      typeof req.body === "object" &&
      !Array.isArray(req.body)
    ) {
      for (const key of LEGACY_SCRAPE_OPTION_KEYS) {
        if (Object.prototype.hasOwnProperty.call(req.body, key)) {
          delete req.body[key];
        }
      }
    }
  } catch {
    // Never let compatibility cleanup turn a scrape into a middleware error.
  }
  if (typeof next === "function") {
    next();
  }
}

function isAbortErrorOrAborted(abortManager) {
  if (!abortManager) {
    return false;
  }
  if (typeof abortManager.isAborted === "function" && abortManager.isAborted()) {
    return true;
  }
  if (typeof abortManager.asSignal === "function") {
    try {
      return Boolean(abortManager.asSignal()?.aborted);
    } catch {
      return false;
    }
  }
  return false;
}

function rethrowIfAborted(abortManager) {
  if (!isAbortErrorOrAborted(abortManager)) {
    return;
  }
  if (typeof abortManager.throwIfAborted === "function") {
    abortManager.throwIfAborted();
  }
  const err = new Error("PDF OCR aborted");
  err.name = "AbortError";
  throw err;
}

function isTimeoutError(err) {
  if (!err || typeof err !== "object") {
    return false;
  }
  if (typeof DOMException !== "undefined" && err instanceof DOMException && err.name === "TimeoutError") {
    return true;
  }
  if (err.name === "TimeoutError" || err.name === "ConnectTimeoutError" || err.name === "AbortError") {
    return true;
  }
  if (err.cause && typeof err.cause === "object" && err.cause.name === "ConnectTimeoutError") {
    return true;
  }
  return false;
}

function fallbackGetPDFMode(parsers) {
  if (!Array.isArray(parsers)) {
    return "auto";
  }
  for (const parser of parsers) {
    if (parser === "pdf") {
      return "auto";
    }
    if (parser && typeof parser === "object" && parser.type === "pdf") {
      return parser.mode || "auto";
    }
  }
  return "auto";
}

function createGetPDFModeLoader(appRoot) {
  let cached;
  return (parsers) => {
    if (cached === undefined) {
      try {
        const typesMod = appRequire("dist/src/controllers/v2/types.js", appRoot);
        cached = typeof typesMod?.getPDFMode === "function" ? typesMod.getPDFMode : fallbackGetPDFMode;
      } catch (err) {
        console.error("[fc-compat] failed to load getPDFMode, using fallback:", err);
        cached = fallbackGetPDFMode;
      }
    }
    return cached(parsers);
  };
}

function safeLog(logger, level, msg, meta) {
  try {
    if (logger && typeof logger[level] === "function") {
      if (meta !== undefined) {
        logger[level](msg, meta);
      } else {
        logger[level](msg);
      }
      return;
    }
  } catch {
    // Ignore logger failures inside compat layer.
  }
  if (level === "warn" || level === "error") {
    if (meta !== undefined) {
      console[level]("[fc-compat] " + msg, meta);
    } else {
      console[level]("[fc-compat] " + msg);
    }
  }
}

function computeOcrTimeoutMs(meta) {
  const configured = positiveIntEnv("PDF_OCR_TIMEOUT_MS", DEFAULT_OCR_TIMEOUT_MS);
  if (typeof meta?.abort?.scrapeTimeout !== "function") {
    return configured;
  }
  const remaining = meta.abort.scrapeTimeout();
  if (typeof remaining === "number" && Number.isFinite(remaining)) {
    return Math.min(configured, Math.max(0, Math.floor(remaining)));
  }
  return configured;
}

function buildAbortSignal(meta, timeoutMs) {
  const timeoutSignal = AbortSignal.timeout(Math.max(1, timeoutMs));
  if (typeof meta?.abort?.asSignal === "function") {
    try {
      const parentSignal = meta.abort.asSignal();
      if (parentSignal) {
        return AbortSignal.any([parentSignal, timeoutSignal]);
      }
    } catch {
      // Fall back to timeout signal only.
    }
  }
  return timeoutSignal;
}

function ensurePdfFilename(tempFilePath) {
  const base = path.basename(String(tempFilePath || "").trim());
  if (!base || base === "." || base === "/") {
    return "document.pdf";
  }
  return /\.pdf$/i.test(base) ? base : `${base}.pdf`;
}

function wrapScrapePDFWithParsePDF(original, options = {}) {
  if (typeof original !== "function") {
    return original;
  }
  if (original[OCR_WRAP_FLAG]) {
    return original;
  }
  const appRoot = getAppRoot(options.appRoot);
  const getPDFMode = createGetPDFModeLoader(appRoot);
  const fetchFn = options.fetchImpl || globalThis.fetch;

  let cachedSafeMarkdownToHtml;
  const loadSafeMarkdownToHtml = () => {
    if (cachedSafeMarkdownToHtml === undefined) {
      const mod = appRequire("dist/src/scraper/scrapeURL/engines/pdf/markdownToHtml.js", appRoot);
      cachedSafeMarkdownToHtml = mod?.safeMarkdownToHtml;
    }
    return cachedSafeMarkdownToHtml;
  };

  async function wrappedScrapePDFWithParsePDF(meta, tempFilePath, maxPages) {
    const ocrBaseUrl = trimTrailingSlashes(process.env.PDF_OCR_URL);
    if (!ocrBaseUrl) {
      return original.call(this, meta, tempFilePath, maxPages);
    }

    rethrowIfAborted(meta?.abort);

    const mode = getPDFMode(meta?.options?.parsers);
    if (mode === "fast") {
      return original.call(this, meta, tempFilePath, maxPages);
    }

    const maxBytes = positiveIntEnv("PDF_OCR_MAX_BYTES", DEFAULT_OCR_MAX_BYTES);
    let fileBuf;
    try {
      const st = await fsp.stat(tempFilePath);
      if (st.size <= 0 || st.size > maxBytes) {
        safeLog(meta?.logger, "debug", "Skipping PDF OCR due to file size", {
          size: st.size,
          maxBytes,
        });
        return original.call(this, meta, tempFilePath, maxPages);
      }
      fileBuf = await fsp.readFile(tempFilePath);
      if (fileBuf.length <= 0 || fileBuf.length > maxBytes) {
        return original.call(this, meta, tempFilePath, maxPages);
      }
    } catch (err) {
      rethrowIfAborted(meta?.abort);
      safeLog(meta?.logger, "warn", "PDF OCR failed to read temp file, falling back to pdf-parse", {
        error: err && err.message ? err.message : String(err),
      });
      return original.call(this, meta, tempFilePath, maxPages);
    }

    rethrowIfAborted(meta?.abort);

    const timeoutMs = computeOcrTimeoutMs(meta);
    if (timeoutMs <= 0) {
      rethrowIfAborted(meta?.abort);
      safeLog(meta?.logger, "warn", "PDF OCR skipped because remaining timeout is exhausted, falling back to pdf-parse", {
        timeoutMs,
      });
      return original.call(this, meta, tempFilePath, maxPages);
    }

    const podId = (process.env.RUNPOD_MU_POD_ID || "local").trim() || "local";
    const endpoint = `${ocrBaseUrl}/${encodeURIComponent(podId)}/runsync`;
    const headers = { "content-type": "application/json" };
    const apiKey = (process.env.RUNPOD_MU_API_KEY || "").trim();
    if (apiKey) {
      headers.authorization = `Bearer ${apiKey}`;
    }

    const input = {
      file_content: fileBuf.toString("base64"),
      filename: ensurePdfFilename(tempFilePath),
      id: meta?.id || "",
      timeout: timeoutMs,
    };
    if (Number.isInteger(maxPages) && maxPages > 0) {
      input.max_pages = maxPages;
    }

    const startedAt = Date.now();
    try {
      const resp = await fetchFn(endpoint, {
        method: "POST",
        headers,
        body: JSON.stringify({ input }),
        signal: buildAbortSignal(meta, timeoutMs),
      });

      rethrowIfAborted(meta?.abort);

      if (!resp || !resp.ok) {
        if (resp?.body?.cancel) {
          await resp.body.cancel().catch(() => {});
        }
        safeLog(meta?.logger, "warn", "PDF OCR HTTP error, falling back to pdf-parse", {
          status: resp?.status,
          endpoint,
        });
        return original.call(this, meta, tempFilePath, maxPages);
      }

      const data = await resp.json();
      const markdown = data && data.status === "COMPLETED" ? data.output?.markdown : undefined;
      if (typeof markdown !== "string" || markdown.trim().length === 0) {
        safeLog(meta?.logger, "warn", "PDF OCR returned invalid or empty output, falling back to pdf-parse", {
          status: data?.status,
          hasMarkdown: typeof markdown === "string" && markdown.length > 0,
        });
        return original.call(this, meta, tempFilePath, maxPages);
      }

      rethrowIfAborted(meta?.abort);

      const safeMarkdownToHtml = loadSafeMarkdownToHtml();
      if (typeof safeMarkdownToHtml !== "function") {
        throw new Error("safeMarkdownToHtml is not available");
      }
      const html = await safeMarkdownToHtml(
        markdown,
        meta?.logger || console,
        meta?.id,
      );

      safeLog(meta?.logger, "info", "PDF OCR succeeded", {
        durationMs: Date.now() - startedAt,
        markdownLength: markdown.length,
        endpoint,
      });

      return { markdown, html };
    } catch (err) {
      rethrowIfAborted(meta?.abort);
      if (err && err.name === "AbortManagerThrownError") {
        throw err;
      }
      safeLog(meta?.logger, "warn", "PDF OCR failed, falling back to pdf-parse", {
        error: err && err.message ? err.message : String(err),
        durationMs: Date.now() - startedAt,
      });
      return original.call(this, meta, tempFilePath, maxPages);
    }
  }

  wrappedScrapePDFWithParsePDF[OCR_WRAP_FLAG] = true;
  return wrappedScrapePDFWithParsePDF;
}

function installOcrWrapper(options = {}) {
  try {
    const appRoot = getAppRoot(options.appRoot);
    const pdfParseMod = appRequire("dist/src/scraper/scrapeURL/engines/pdf/pdfParse.js", appRoot);
    if (!pdfParseMod || typeof pdfParseMod.scrapePDFWithParsePDF !== "function") {
      console.error("[fc-compat] pdfParse.scrapePDFWithParsePDF not found; OCR wrapper skipped");
      return false;
    }
    if (pdfParseMod.scrapePDFWithParsePDF[OCR_WRAP_FLAG]) {
      return true;
    }
    pdfParseMod.scrapePDFWithParsePDF = wrapScrapePDFWithParsePDF(
      pdfParseMod.scrapePDFWithParsePDF,
      { appRoot, fetchImpl: options.fetchImpl },
    );
    console.log(
      `[fc-compat] OCR wrapper installed (PDF_OCR_URL ${
        trimTrailingSlashes(process.env.PDF_OCR_URL) ? "configured" : "unset"
      })`,
    );
    return true;
  } catch (err) {
    console.error("[fc-compat] failed to install OCR wrapper:", err);
    return false;
  }
}

function addLegacySnakeCaseAliases(value) {
  if (Array.isArray(value)) {
    return value.map(addLegacySnakeCaseAliases);
  }
  if (!value || typeof value !== "object") {
    return value;
  }
  const out = {};
  for (const [key, item] of Object.entries(value)) {
    out[key] = addLegacySnakeCaseAliases(item);
  }
  for (const [camelKey, snakeKey] of Object.entries(LEGACY_SNAKE_CASE_ALIASES)) {
    if (Object.prototype.hasOwnProperty.call(value, camelKey)) {
      out[snakeKey] = out[camelKey];
    }
  }
  return out;
}

function appendQuery(url, params, allowedKeys) {
  for (const key of allowedKeys) {
    const value = params[key];
    if (Array.isArray(value)) {
      for (const item of value) {
        if (item !== undefined && item !== null) {
          url.searchParams.append(key, String(item));
        }
      }
    } else if (value !== undefined && value !== null) {
      url.searchParams.append(key, String(value));
    }
  }
}

function collectForwardedRequestHeaders(req) {
  const headers = {};
  for (const name of FORWARDED_REQUEST_HEADERS) {
    const value = req.headers && req.headers[name];
    if (typeof value === "string") {
      headers[name] = value;
    }
  }
  // Currently fc-compat routes mount before core auth, so req.auth is only
  // populated if explicit auth middleware is added ahead of these routes.
  if (req.auth && req.auth.team_id) {
    headers["firecrawl-team-id"] = String(req.auth.team_id);
  }
  return headers;
}

function createResearchSchemas(z) {
  const multiString = z
    .union([z.string(), z.array(z.string())])
    .optional()
    .transform((value) => {
      if (!value) {
        return undefined;
      }
      return Array.isArray(value) ? value : [value];
    });

  const kSchema = (max) => z.coerce.number().int().positive().max(max).optional();

  const dateSchema = z
    .string()
    .regex(/^\d{4}-\d{2}-\d{2}$/)
    .optional();

  const commonQuery = {
    origin: z.string().optional(),
    integration: z.string().optional(),
  };

  const searchPapersSchema = z.strictObject({
    query: z.string().min(1),
    k: kSchema(500),
    authors: multiString,
    categories: multiString,
    from: dateSchema,
    to: dateSchema,
    sort: z.enum(["relevance", "date_desc"]).optional(),
    ...commonQuery,
  });

  const paperSchema = z
    .strictObject({
      query: z.string().min(1).optional(),
      k: kSchema(50),
      offset: z.coerce.number().int().nonnegative().optional(),
      ...commonQuery,
    })
    .refine(
      (value) =>
        value.query !== undefined ||
        (value.k === undefined && value.offset === undefined),
      {
        message: "k and offset are only valid when query is present",
        path: ["k"],
      },
    );

  const similarPapersSchema = z.strictObject({
    intent: z.string().min(1),
    mode: z.enum(["similar", "citers", "references"]).optional(),
    k: kSchema(500),
    rerank: z
      .enum(["true", "false"])
      .optional()
      .transform((value) => (value === undefined ? undefined : value === "true")),
    anchor: multiString,
    ...commonQuery,
  });

  const githubLegacySchema = z.strictObject({
    query: z.string().min(1),
    k: kSchema(100),
    ...commonQuery,
  });

  const proteinLookupSchema = z.strictObject({
    protein: z.string().trim().min(1).max(200),
    organism: z.string().trim().min(1).optional(),
    ...commonQuery,
  });

  const starsSchema = z.coerce.number().int().nonnegative().optional();

  const booleanFlag = z
    .union([z.boolean(), z.enum(["true", "false"])])
    .optional()
    .transform((value) =>
      value === undefined ? undefined : value === true || value === "true",
    );

  const developerSearchSchema = z.strictObject({
    query: z.string().min(1),
    k: kSchema(100),
    types: multiString,
    repos: multiString,
    sources: multiString,
    passages: kSchema(5),
    language: z.string().min(1).optional(),
    topic: multiString,
    license: z.string().min(1).optional(),
    min_stars: starsSchema,
    max_stars: starsSchema,
    archived: booleanFlag,
    fork: booleanFlag,
    skills: z.enum(["only"]).optional(),
    ...commonQuery,
  });

  return {
    searchPapersSchema,
    paperSchema,
    similarPapersSchema,
    githubLegacySchema,
    proteinLookupSchema,
    developerSearchSchema,
  };
}

function createResearchProxyHandler(schema, queryKeys, endpointConfig, options = {}) {
  const fetchFn = options.fetchImpl || globalThis.fetch;
  const legacy = Boolean(options.legacy);

  return async function researchProxyHandler(req, res) {
    const base = trimTrailingSlashes(process.env.RESEARCH_PROXY_URL);
    if (!base) {
      return res.status(404).end();
    }

    const source = req.method === "POST" ? (req.body ?? {}) : req.query;
    const parsed = schema.safeParse(source);
    if (!parsed.success) {
      return res.status(400).json({
        success: false,
        error: "Invalid query parameters",
        details: parsed.error.issues,
      });
    }

    const params = parsed.data;
    const upstreamPath =
      typeof endpointConfig.upstreamPath === "function"
        ? endpointConfig.upstreamPath(params, req)
        : endpointConfig.upstreamPath;
    const timeoutMs =
      typeof endpointConfig.timeoutMs === "function"
        ? endpointConfig.timeoutMs(params, req)
        : endpointConfig.timeoutMs;

    try {
      const url = new URL(base + upstreamPath);
      appendQuery(url, params, queryKeys);

      const upstream = await fetchFn(url, {
        method: "GET",
        headers: collectForwardedRequestHeaders(req),
        signal: AbortSignal.timeout(timeoutMs),
      });

      const statusCode = upstream.status;
      for (const h of FORWARDED_RESPONSE_HEADERS) {
        const value = upstream.headers.get(h);
        if (value) {
          res.setHeader(h, value);
        }
      }

      const text = await upstream.text();
      let responseBody;
      try {
        responseBody = text ? JSON.parse(text) : null;
      } catch {
        responseBody = text;
      }

      if (responseBody === null || typeof responseBody === "string") {
        return res.status(statusCode).send(responseBody ?? "");
      }

      const payload =
        legacy && upstream.ok
          ? addLegacySnakeCaseAliases(responseBody)
          : responseBody;
      return res.status(statusCode).json(payload);
    } catch (err) {
      if (isTimeoutError(err)) {
        return res.status(504).end();
      }
      console.error("[fc-compat] research proxy error:", err && err.message ? err.message : err);
      return res.status(502).end();
    }
  };
}

function registerCompatRoutes(routers, options = {}) {
  const v2 = routers && routers.v2;
  if (!v2) {
    console.error("[fc-compat] routers.v2 missing; skipping compat routes");
    return;
  }

  const z = options.z || resolveFromApp("zod", options.appRoot).z;
  const schemas = createResearchSchemas(z);
  const fetchImpl = options.fetchImpl;

  // Mount before the core router (the contributed router runs before it) so
  // legacy body fields are removed before the strict v2 schema sees them.
  v2.use("/scrape", stripLegacyScrapeFields);

  const mountResearchGroup = (prefix, legacy) => {
    const opts = { legacy, fetchImpl };

    v2.get(
      `${prefix}/papers`,
      createResearchProxyHandler(
        schemas.searchPapersSchema,
        ["query", "k", "authors", "categories", "from", "to", "sort"],
        {
          upstreamPath: () => "/v2/research/papers",
          timeoutMs: PAPER_SEARCH_TIMEOUT_MS,
        },
        opts,
      ),
    );

    // Must be registered before /:id so Express routes .../similar here.
    v2.get(
      `${prefix}/papers/:id/similar`,
      createResearchProxyHandler(
        schemas.similarPapersSchema,
        ["intent", "mode", "k", "rerank", "anchor"],
        {
          upstreamPath: (_params, req) =>
            `/v2/research/papers/${encodeURIComponent(req.params.id)}/similar`,
          timeoutMs: SIMILAR_PAPERS_TIMEOUT_MS,
        },
        opts,
      ),
    );

    v2.get(
      `${prefix}/papers/:id`,
      createResearchProxyHandler(
        schemas.paperSchema,
        ["query", "k", "offset"],
        {
          upstreamPath: (_params, req) =>
            `/v2/research/papers/${encodeURIComponent(req.params.id)}`,
          timeoutMs: (params) =>
            params.query !== undefined
              ? PAPER_READ_TIMEOUT_MS
              : PAPER_INSPECT_TIMEOUT_MS,
        },
        opts,
      ),
    );

    v2.get(
      `${prefix}/github`,
      createResearchProxyHandler(
        schemas.githubLegacySchema,
        ["query", "k"],
        {
          upstreamPath: () => "/v2/research/github",
          timeoutMs: GITHUB_SEARCH_TIMEOUT_MS,
        },
        opts,
      ),
    );

    v2.get(
      `${prefix}/proteins`,
      createResearchProxyHandler(
        schemas.proteinLookupSchema,
        ["protein", "organism", "origin", "integration"],
        {
          upstreamPath: () => "/v2/research/proteins",
          timeoutMs: PROTEIN_LOOKUP_TIMEOUT_MS,
        },
        opts,
      ),
    );
  };

  mountResearchGroup("/search/research", false);
  mountResearchGroup("/research", true);

  const developerHandler = createResearchProxyHandler(
    schemas.developerSearchSchema,
    DEVELOPER_SEARCH_QUERY_KEYS,
    {
      upstreamPath: () => "/v2/code/search",
      timeoutMs: DEVELOPER_SEARCH_TIMEOUT_MS,
    },
    { legacy: false, fetchImpl },
  );

  for (const devPath of ["/search/developer", "/developer/search", "/developer"]) {
    v2.get(devPath, developerHandler);
    v2.post(devPath, developerHandler);
  }
}

function createCategoriesSchema(z) {
  const categoryEntry = z.union([
    z.enum(["pdf", "research", "developer", "gov", "github"]),
    z.strictObject({ type: z.literal("pdf") }),
    z.strictObject({
      type: z.literal("research"),
      sites: z.array(z.string().min(1)).optional(),
    }),
    z.strictObject({ type: z.literal("developer") }),
    z.strictObject({ type: z.literal("gov") }),
    z.strictObject({ type: z.literal("github") }),
  ]);

  return z
    .array(categoryEntry)
    .optional()
    .superRefine((categories, ctx) => {
      if (!categories || categories.length === 0) {
        return;
      }
      const types = categories.map((entry) =>
        typeof entry === "string" ? entry : entry.type,
      );
      if (types.includes("github")) {
        ctx.addIssue({
          code: "custom",
          message: GITHUB_CATEGORY_REMOVED,
          params: { code: "CATEGORY_REMOVED" },
        });
        return;
      }
      if (types.includes("developer") && types.some((t) => t !== "developer")) {
        ctx.addIssue({
          code: "custom",
          message:
            "The 'developer' search category cannot be combined with other categories.",
        });
      }
      if (types.includes("gov") && types.some((t) => t !== "gov")) {
        ctx.addIssue({
          code: "custom",
          message:
            "The 'gov' search category cannot be combined with other categories.",
        });
      }
    });
}

function hasCategory(categories, target) {
  if (!Array.isArray(categories)) {
    return false;
  }
  return categories.some((entry) => {
    if (typeof entry === "string") {
      return entry === target;
    }
    return entry && typeof entry === "object" && entry.type === target;
  });
}

async function handleSearchPlan(plan, info, options = {}) {
  const categories = info?.body?.categories;
  const state = info?.state;
  const logger = info?.logger;
  const fetchFn = options.fetchImpl || globalThis.fetch;

  const setEmptyRouted = () => {
    if (state && typeof state === "object") {
      state.routedResults = [];
      state.indexResultsCount = 0;
    }
  };

  if (hasCategory(categories, "developer")) {
    const base = trimTrailingSlashes(process.env.RESEARCH_PROXY_URL);
    if (!base) {
      setEmptyRouted();
      return { ...plan, sources: [] };
    }

    const requestedTimeout = Number(info?.body?.timeout);
    const timeoutMs =
      Number.isFinite(requestedTimeout) && requestedTimeout > 0
        ? Math.min(DEVELOPER_SEARCH_TIMEOUT_MS, Math.floor(requestedTimeout))
        : DEVELOPER_SEARCH_TIMEOUT_MS;

    const headers = {
      "firecrawl-team-id": String(info?.ctx?.teamId ?? ""),
      "firecrawl-zero-data-retention": String(Boolean(info?.ctx?.zeroDataRetention)),
    };

    try {
      const url = new URL(base + "/v2/code/search");
      url.searchParams.append("query", String(plan?.query ?? ""));
      if (plan?.limit !== undefined && plan?.limit !== null) {
        url.searchParams.append("k", String(plan.limit));
      }

      const upstream = await fetchFn(url, {
        method: "GET",
        headers,
        signal: AbortSignal.timeout(timeoutMs),
      });

      if (!upstream || !upstream.ok) {
        if (upstream?.body?.cancel) {
          await upstream.body.cancel().catch(() => {});
        }
        safeLog(logger, "warn", "Developer category upstream failed", {
          status: upstream?.status,
        });
        setEmptyRouted();
        return { ...plan, sources: [] };
      }

      const body = await upstream.json();
      const results = Array.isArray(body?.results) ? body.results : [];
      const limit =
        Number.isInteger(plan?.limit) && plan.limit > 0
          ? plan.limit
          : results.length;

      const mapped = results
        .slice(0, limit)
        .map((result) => ({
          url: typeof result?.url === "string" ? result.url : "",
          title:
            typeof result?.title === "string" && result.title.trim().length > 0
              ? result.title
              : typeof result?.url === "string"
                ? result.url
                : "",
          description:
            typeof result?.passages?.[0]?.text === "string"
              ? result.passages[0].text
              : "",
          position: 0,
          category: "developer",
        }))
        .filter((result) => result.url.length > 0)
        .map((result, index) => ({ ...result, position: index + 1 }));

      if (state && typeof state === "object") {
        state.routedResults = mapped;
        state.indexResultsCount = mapped.length;
      }
      return { ...plan, sources: [] };
    } catch (err) {
      safeLog(logger, "warn", "Developer category upstream error", {
        error: err && err.message ? err.message : String(err),
      });
      setEmptyRouted();
      return { ...plan, sources: [] };
    }
  }

  if (hasCategory(categories, "gov")) {
    setEmptyRouted();
    return { ...plan, sources: [] };
  }

  return plan;
}

function createCompatExtension(options = {}) {
  const appRoot = getAppRoot(options.appRoot);
  const z = options.z || resolveFromApp("zod", appRoot).z;

  return {
    name: EXTENSION_NAME,
    routes: (routers) => {
      try {
        registerCompatRoutes(routers, { appRoot, z, fetchImpl: options.fetchImpl });
      } catch (err) {
        console.error("[fc-compat] failed to register compat routes:", err);
      }
    },
    request: {
      search: {
        categories: createCategoriesSchema(z),
      },
    },
    hooks: {
      "process.start": ({ role }) => {
        if (OCR_ROLES.has(role)) {
          installOcrWrapper({ appRoot, fetchImpl: options.fetchImpl });
        }
      },
      "search.plan": (plan, info) => handleSearchPlan(plan, info, { fetchImpl: options.fetchImpl }),
    },
  };
}

function installServiceWrapper(options = {}) {
  try {
    const appRoot = getAppRoot(options.appRoot);
    const serviceMod = appRequire("dist/src/service/service.js", appRoot);
    if (!serviceMod || typeof serviceMod.createService !== "function") {
      console.error("[fc-compat] service.createService not found; compat extension skipped");
      return false;
    }
    if (serviceMod.createService[SERVICE_WRAP_FLAG]) {
      return true;
    }

    const originalCreateService = serviceMod.createService;
    function wrappedCreateService(config, parts) {
      let nextConfig = config;
      try {
        const existing = Array.isArray(config?.extensions) ? config.extensions : [];
        if (!existing.some((ext) => ext && ext.name === EXTENSION_NAME)) {
          const ext = createCompatExtension({ appRoot, fetchImpl: options.fetchImpl });
          nextConfig = {
            ...config,
            extensions: [...existing, ext],
          };
        }
      } catch (err) {
        console.error("[fc-compat] failed to build compat extension; falling back to core:", err);
        nextConfig = config;
      }
      return originalCreateService.call(this, nextConfig, parts);
    }

    wrappedCreateService[SERVICE_WRAP_FLAG] = true;
    serviceMod.createService = wrappedCreateService;
    return true;
  } catch (err) {
    console.error("[fc-compat] failed to wrap service.createService:", err);
    return false;
  }
}

if (process.env.FC_COMPAT_NO_AUTO_INSTALL !== "1") {
  installServiceWrapper();
}

module.exports = {
  EXTENSION_NAME,
  OCR_ROLES,
  LEGACY_SNAKE_CASE_ALIASES,
  GITHUB_CATEGORY_REMOVED,
  getAppRoot,
  LEGACY_SCRAPE_OPTION_KEYS,
  stripLegacyScrapeFields,
  addLegacySnakeCaseAliases,
  createResearchSchemas,
  createCategoriesSchema,
  registerCompatRoutes,
  handleSearchPlan,
  ensurePdfFilename,
  wrapScrapePDFWithParsePDF,
  installOcrWrapper,
  createCompatExtension,
  installServiceWrapper,
};
