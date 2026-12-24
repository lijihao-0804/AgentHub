// CI uses Node 20. Compile these pure, offline TS tests without changing the loader.
const { readFileSync } = require("node:fs");
const { createRequire } = require("node:module");
const path = require("node:path");
const lib = path.resolve(__dirname, "../apps/web/lib");
const ts = createRequire(path.resolve(lib, "../package.json"))("typescript");

function compile(name, requireModule) {
  const source = readFileSync(path.join(lib, name), "utf8");
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, esModuleInterop: true,
    },
  });
  const exports = {};
  new Function("exports", "require", outputText)(exports, requireModule);
  return exports;
}

const modules = new Map([
  ["node:assert/strict", require("node:assert/strict")],
  ["node:test", require("node:test")],
  ["./evaluation-results.ts", compile("evaluation-results.ts")],
  ["./voice-evaluation.ts", compile("voice-evaluation.ts")],
]);
for (const name of ["evaluation-results", "paired-diagnostics", "voice-evaluation"]) {
  compile(name + ".test.mts", spec => {
    if (!modules.has(spec)) throw new Error("Unexpected test dependency " + spec);
    return modules.get(spec);
  });
}
