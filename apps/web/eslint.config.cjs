const next = require("@next/eslint-plugin-next");
const hooks = require("eslint-plugin-react-hooks");
const parser = require("@typescript-eslint/parser");

module.exports = [
  { ignores: [".next*/**", "out/**", "node_modules/**"] },
  {
    // Next 15 inspects the rules calculated for the config file itself.
    files: ["**/*.{ts,tsx}", "eslint.config.cjs"],
    plugins: { "@next/next": next, "react-hooks": hooks },
    languageOptions: { parser },
    rules: {
      ...next.configs.recommended.rules,
      ...next.configs["core-web-vitals"].rules,
      ...hooks.configs.recommended.rules,
      "no-dupe-else-if": "error",
      "no-unreachable": "error",
      "no-unsafe-finally": "error",
    },
  },
];
