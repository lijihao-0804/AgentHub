// Transpile in memory so Node 20 and 24 never load CommonJS output as native .mts.
const { runTests } = require("./test_evaluation_diagnostics.cjs");

// The combined gate already runs evaluation-results in test_evaluation_diagnostics.
runTests(process.argv.includes("--case-only")
  ? ["case-evidence-view"] : ["evaluation-results", "case-evidence-view"]);
