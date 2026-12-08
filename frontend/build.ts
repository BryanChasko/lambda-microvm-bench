// Build the static site into dist/. Bun reads index.html, bundles the
// TypeScript it links, and rewrites the script and CSS references to hashed
// files. dist/ has no config.json: deploy writes that next to index.html.
//
// Note: the xterm packages are bundled here, so the page needs no CDN. If you
// would rather load xterm from a CDN, drop the imports and add script tags to
// index.html. This build does not do that.

import { rm } from "node:fs/promises";

const outdir = "dist";
await rm(outdir, { recursive: true, force: true });

const result = await Bun.build({
  entrypoints: ["./index.html"],
  outdir,
  target: "browser",
  minify: true,
  // sourcemaps stay out of the public bundle
  sourcemap: "none",
});

if (!result.success) {
  for (const log of result.logs) console.error(log);
  process.exit(1);
}

for (const output of result.outputs) {
  console.log(`${output.kind.padEnd(12)} ${output.path} ${output.size} bytes`);
}
