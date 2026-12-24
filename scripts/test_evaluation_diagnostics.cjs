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

function runTests(testNames, helpers = testNames) {
  const modules = new Map([
    ["node:assert/strict", require("node:assert/strict")],
    ["node:test", require("node:test")],
  ]);
  for (const name of helpers) modules.set(`./${name}.ts`, compile(name + ".ts"));
  for (const name of testNames) {
    compile(name + ".test.mts", spec => {
      if (!modules.has(spec)) throw new Error("Unexpected test dependency " + spec);
      return modules.get(spec);
    });
  }
}

module.exports = { runTests };
if (require.main === module) {
  runTests(["evaluation-results", "paired-diagnostics", "voice-evaluation"], ["evaluation-results", "voice-evaluation"]);
  require("../apps/web/execution-coverage.test.cjs");
}
