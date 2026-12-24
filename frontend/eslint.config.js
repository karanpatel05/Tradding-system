// Lint for names that don't exist (no-undef, the 12-23 Overview black screen) and for
// hooks called conditionally (rules-of-hooks, the 12-23 Details crash). Only these two:
// style is not enforced. Run by src/lint.test.mjs, which
// the existing CI step (node --test) already runs; ci.yml is unchanged.
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";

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
    plugins: { "react-hooks": reactHooks },
    // rules-of-hooks: a hook after an early return crashes the page when that branch
    // changes (React #300), as the Strategies "Details" button did on 12-23.
    rules: { "no-undef": "error", "react-hooks/rules-of-hooks": "error" },
  },
  {
    files: ["src/**/*.mjs", "*.{js,mjs}"],
    languageOptions: { ecmaVersion: "latest", sourceType: "module", globals: { ...globals.node, ...globals.es2025 } },
    rules: { "no-undef": "error" },
  },
];
