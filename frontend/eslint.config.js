// Lint for names that don't exist (no-undef), the class of bug behind the 12-23 Overview
// black screen. Only that rule: style is not enforced. Run by src/lint.test.mjs, which
// the existing CI step (node --test) already runs; ci.yml is unchanged.
import globals from "globals";

export default [
  { ignores: ["dist/**", "node_modules/**"] },
  // The code has eslint-disable comments for react-hooks rules this config doesn't load;
  // inline comments are ignored so they neither error nor switch no-undef off.
  { linterOptions: { noInlineConfig: true, reportUnusedDisableDirectives: "off" } },
  {
    files: ["src/**/*.{js,jsx}"],
    languageOptions: {
      ecmaVersion: "latest",
      sourceType: "module",
      parserOptions: { ecmaFeatures: { jsx: true } },
      globals: { ...globals.browser, ...globals.es2025 },
    },
    rules: { "no-undef": "error" },
  },
  {
    files: ["src/**/*.mjs", "*.{js,mjs}"],
    languageOptions: { ecmaVersion: "latest", sourceType: "module", globals: { ...globals.node, ...globals.es2025 } },
    rules: { "no-undef": "error" },
  },
];
