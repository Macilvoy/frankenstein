import { pathToFileURL } from "node:url";
import path from "node:path";
import { createInterface } from "node:readline";

function fail(message) {
  return {status: "error", error: String(message).slice(0, 1000)};
}

async function main() {
  const root = path.resolve(process.argv[2] || "");
  const modulePath = path.join(
    root, "dist", "integrations", "core", "retrieval-tools.js"
  );
  const { createRetrievalTools } = await import(pathToFileURL(modulePath).href);
  const tools = new Map(createRetrievalTools().map(tool => [tool.name, tool]));
  const search = tools.get("openwiki_search");
  const read = tools.get("openwiki_read");
  if (!search || !read) {
    throw new Error("OpenWiki read-only retrieval tools unavailable.");
  }

  // The module and tool registry are initialized once per Frankenstein
  // application session. Each request receives exactly one JSONL response.
  process.stdout.write(JSON.stringify({status: "ready"}) + "\n");
  const input = createInterface({input: process.stdin, crlfDelay: Infinity});
  for await (const line of input) {
    let response;
    try {
      const request = JSON.parse(line);
      const result = await search.handle({
        root: request.root,
        query: request.query,
        ...(request.paths?.length ? {paths: request.paths} : {}),
        limit: request.limit
      });
      if (result?.status === "workspace_required") {
        throw new Error(
          "OpenWiki workspace is ambiguous; refusing implicit selection."
        );
      }
      if (!result || !Array.isArray(result.results)) {
        throw new Error("Unsupported OpenWiki search response.");
      }

      const records = [];
      for (const item of result.results.slice(0, request.limit || 4)) {
        if (!Array.isArray(item?.ref)) continue;
        for (const ref of item.ref.slice(0, 2)) {
          if (typeof ref !== "string") continue;
          const separator = ref.lastIndexOf("#");
          if (separator <= 0 || separator === ref.length - 1) continue;
          const page = ref.slice(0, separator);
          const section = ref.slice(separator + 1);
          const readRequest = {
            root: request.root,
            page,
            sections: [section],
            includeProvenance: true,
            ...(typeof item.wiki === "string" && item.wiki
              ? {wiki: item.wiki}
              : {})
          };
          const pageResult = await read.handle(readRequest);
          const selected = pageResult?.sections?.find(
            value => value.section === section
          );
          if (!selected || typeof selected.content !== "string") continue;
          records.push({
            page: pageResult.page || page,
            section,
            content: selected.content.slice(
              0, request.maxSectionCharacters || 12000
            ),
            ...(typeof pageResult.wiki === "string"
              ? {wiki: pageResult.wiki}
              : {}),
            ...(pageResult.provenance
              ? {provenance: pageResult.provenance}
              : {})
          });
          if (records.length >= (request.limit || 4)) break;
        }
        if (records.length >= (request.limit || 4)) break;
      }
      response = {status: "ok", records};
    } catch (error) {
      response = fail(error instanceof Error ? error.message : String(error));
    }
    process.stdout.write(JSON.stringify(response) + "\n");
  }
}

main().catch(error => {
  process.stdout.write(JSON.stringify(
    fail(error instanceof Error ? error.message : String(error))
  ) + "\n");
  process.exitCode = 2;
});
