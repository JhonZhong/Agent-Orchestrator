import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import * as esbuild from "esbuild";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const outDir = path.resolve(__dirname, "../src/agent_orchestrator/ui_dist");
fs.mkdirSync(outDir, { recursive: true });

const css = fs.readFileSync(path.join(__dirname, "src/styles.css"), "utf8");
const bundled = await esbuild.build({
  entryPoints: [path.join(__dirname, "src/app.ts")],
  bundle: true,
  format: "esm",
  platform: "browser",
  target: ["es2022"],
  charset: "utf8",
  minify: true,
  write: false,
});

const js = bundled.outputFiles[0].text;
const html = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>智能体编排看板</title>
  <style>${css}</style>
</head>
<body>
  <div id="app"></div>
  <script type="module">${js}</script>
</body>
</html>
`;

const outPath = path.join(outDir, "board.html");
fs.writeFileSync(outPath, html, "utf8");
console.log(`Built ${outPath} (${Buffer.byteLength(html, "utf8")} bytes)`);
