// Transpile in memory so Node 20 and 24 never load CommonJS output as native .mts.
const { runTests } = require("./test_evaluation_diagnostics.cjs");

runTests(["evaluation-results", "case-evidence-view"]);
