import { pathToFileURL } from "node:url";
import path from "node:path";
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
function fail(message) { process.stderr.write(String(message).slice(0, 1000)); process.exitCode = 2; }
try {
  const root = path.resolve(process.argv[2] || "");
  const modulePath = path.join(root, "dist", "integrations", "core", "retrieval-tools.js");
  const { createRetrievalTools } = await import(pathToFileURL(modulePath).href);
  const tools = new Map(createRetrievalTools().map(t => [t.name, t]));
  const search = tools.get("openwiki_search"), read = tools.get("openwiki_read");
  if (!search || !read) throw new Error("OpenWiki read-only retrieval tools unavailable.");
  const result = await search.handle({root: input.root, query: input.query,
    ...(input.paths?.length ? {paths: input.paths} : {}), limit: input.limit});
  if (result?.status === "workspace_required")
    throw new Error("OpenWiki workspace is ambiguous; refusing implicit selection.");
  if (!result || !Array.isArray(result.results)) throw new Error("Unsupported OpenWiki search response.");
  const records = [];
  for (const item of result.results.slice(0, input.limit || 4)) {
    if (!Array.isArray(item?.ref)) continue;
    for (const ref of item.ref.slice(0, 2)) {
      if (typeof ref !== "string") continue;
      const i = ref.lastIndexOf("#");
      if (i <= 0 || i === ref.length - 1) continue;
      const page = ref.slice(0, i), section = ref.slice(i + 1);
      const request = {root: input.root, page, sections: [section], includeProvenance: true,
        ...(typeof item.wiki === "string" && item.wiki ? {wiki: item.wiki} : {})};
      const pageResult = await read.handle(request);
      const selected = pageResult?.sections?.find(s => s.section === section);
      if (!selected || typeof selected.content !== "string") continue;
      records.push({page: pageResult.page || page, section,
        content: selected.content.slice(0, input.maxSectionCharacters || 12000),
        ...(typeof pageResult.wiki === "string" ? {wiki: pageResult.wiki} : {}),
        ...(pageResult.provenance ? {provenance: pageResult.provenance} : {})});
      if (records.length >= (input.limit || 4)) break;
    }
    if (records.length >= (input.limit || 4)) break;
  }
  process.stdout.write(JSON.stringify({status: "ok", records}));
} catch (error) { fail(error instanceof Error ? error.message : String(error)); }
