// LR-026 §2.4: what a PDF actually contains, read with poppler (pdfinfo, pdftotext).
// A missing tool is a red run naming it, never a skip.
import { execFileSync } from "node:child_process";
import { writeFileSync } from "node:fs";

function run(tool: string, args: string[]): string {
  try {
    return execFileSync(tool, args, { encoding: "utf8", maxBuffer: 32 * 1024 * 1024 });
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === "ENOENT") {
      throw new Error(`${tool} is not installed: the journeys need poppler-utils`);
    }
    throw err;
  }
}

export function readPdf(bytes: Buffer, path: string): { pages: number; text: string } {
  const head = bytes.subarray(0, 5).toString("latin1");
  if (head !== "%PDF-") throw new Error(`not a PDF: starts ${JSON.stringify(bytes.subarray(0, 40).toString("latin1"))}`);
  writeFileSync(path, bytes);
  const pages = Number(/^Pages:\s+(\d+)/m.exec(run("pdfinfo", [path]))?.[1] ?? 0);
  return { pages, text: run("pdftotext", ["-layout", path, "-"]) };
}
