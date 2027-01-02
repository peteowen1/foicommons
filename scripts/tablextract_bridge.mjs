#!/usr/bin/env node
/**
 * Local Node bridge for @context-dot-dev/tablextract (born-digital PDFs & HTML tables).
 *
 * Includes the Windows pdfjs-dist cMapUrl / standardFontDataUrl trailing-slash fix so
 * extractPdf() works reliably on Windows as well as Linux/macOS.
 *
 * Usage:
 *   node scripts/tablextract_bridge.mjs <path-to-pdf-or-html> [--max-pages N]
 */
import { readFileSync, existsSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { createRequire } from "node:module";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..");

function parseArgs(argv) {
  let filePath = null;
  let maxPages = 0;
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === "--max-pages" && i + 1 < argv.length) {
      maxPages = Math.max(0, Number.parseInt(argv[++i], 10) || 0);
    } else if (!arg.startsWith("--") && !filePath) {
      filePath = arg;
    }
  }
  return { filePath, maxPages };
}

function resolvePackageDirs() {
  const candidates = [
    process.env.TABLEXTRACT_NODE_PATH,
    path.join(repoRoot, "tools", "tablextract", "node_modules"),
  ].filter(Boolean);

  for (const base of candidates) {
    const txDir = path.join(base, "@context-dot-dev", "tablextract");
    const pdfjsDir = path.join(base, "pdfjs-dist");
    if (existsSync(txDir)) {
      return { base, txDir, pdfjsDir: existsSync(pdfjsDir) ? pdfjsDir : null };
    }
  }
  throw new Error(
    "Could not find @context-dot-dev/tablextract. Run `npm --prefix tools/tablextract install` or set TABLEXTRACT_NODE_PATH."
  );
}

function ensureTrailingSlash(fileUrl) {
  return fileUrl.endsWith("/") ? fileUrl : `${fileUrl}/`;
}

function normalizeTable(raw, idx) {
  const records = Array.isArray(raw?.records) ? raw.records : [];
  const rowDicts = records.map((rec) =>
    rec && typeof rec === "object" && rec.cells && typeof rec.cells === "object" ? rec.cells : rec
  );
  let headers = Array.isArray(raw?.headers) && raw.headers.length
    ? raw.headers.map((h) => String(h ?? ""))
    : [];
  if (!headers.length && rowDicts.length && typeof rowDicts[0] === "object" && rowDicts[0] !== null) {
    const seen = new Set();
    for (const d of rowDicts) {
      if (!d || typeof d !== "object") continue;
      for (const k of Object.keys(d)) {
        if (!seen.has(k)) {
          seen.add(k);
          headers.push(String(k));
        }
      }
    }
  }
  const rows = rowDicts.map((rec) =>
    headers.map((h) => {
      const v = rec?.[h];
      return v === null || v === undefined ? "" : String(v).trim();
    })
  );
  return {
    index: idx,
    kind: raw?.kind ?? "data",
    page: raw?.page ?? raw?.pageNumber ?? null,
    headers,
    rows,
    n_rows: rows.length,
    n_cols: headers.length,
  };
}

async function main() {
  const { filePath, maxPages } = parseArgs(process.argv.slice(2));
  if (!filePath) {
    process.stderr.write("Usage: node scripts/tablextract_bridge.mjs <pdf-or-html> [--max-pages N]\n");
    process.exit(2);
  }
  const absPath = path.resolve(filePath);
  if (!existsSync(absPath)) {
    process.stderr.write(`File not found: ${absPath}\n`);
    process.exit(2);
  }

  const { base, pdfjsDir } = resolvePackageDirs();
  const req = createRequire(path.join(base, "_resolver.cjs"));
  const ext = path.extname(absPath).toLowerCase();
  const t0 = performance.now();

  let rawTables = [];
  let mode = "pdf";

  if (ext === ".html" || ext === ".htm") {
    mode = "html";
    const modPath = req.resolve("@context-dot-dev/tablextract");
    const mod = await import(pathToFileURL(modPath).href);
    const extractFn = mod.extract ?? mod.extractHtml ?? mod.default;
    const html = readFileSync(absPath, "utf8");
    const res = await extractFn(html);
    rawTables = Array.isArray(res) ? res : (res?.tables ?? []);
  } else {
    mode = "pdf";
    const pdfModPath = req.resolve("@context-dot-dev/tablextract/pdf");
    const mod = await import(pathToFileURL(pdfModPath).href);
    const extractPdf = mod.extractPdf ?? mod.default;
    const bytes = new Uint8Array(readFileSync(absPath));

    // Windows fix: pdfjs-dist requires file:// URLs ending with a trailing '/'.
    const opts = {};
    if (pdfjsDir) {
      const cmapsDir = path.join(pdfjsDir, "cmaps");
      const fontsDir = path.join(pdfjsDir, "standard_fonts");
      if (existsSync(cmapsDir)) {
        opts.cMapUrl = ensureTrailingSlash(pathToFileURL(cmapsDir).href);
        opts.cMapPacked = true;
      }
      if (existsSync(fontsDir)) {
        opts.standardFontDataUrl = ensureTrailingSlash(pathToFileURL(fontsDir).href);
      }
    }
    if (maxPages > 0) {
      opts.maxPages = maxPages;
    }

    const res = await extractPdf(bytes, opts);
    rawTables = (Array.isArray(res) ? res : (res?.tables ?? [])).filter(
      (t) => !t?.kind || t.kind === "data"
    );
  }

  const elapsedMs = Math.round(performance.now() - t0);
  const tables = rawTables.map(normalizeTable);
  process.stdout.write(
    JSON.stringify({
      mode,
      file: absPath.replaceAll("\\", "/"),
      elapsed_ms: elapsedMs,
      tables,
    })
  );
}

main().catch((err) => {
  process.stderr.write(`${err?.stack || err}\n`);
  process.exit(1);
});
