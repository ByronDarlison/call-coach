import js from "@eslint/js";
import globals from "globals";

export default [
  js.configs.recommended,
  {
    files: ["**/*.js", "**/*.mjs", "**/*.cjs"],
    ignores: ["callcoach/static/*.js"],
    languageOptions: { ecmaVersion: "latest", globals: globals.nodeBuiltin },
  },
  {
    files: ["**/*.cjs"],
    languageOptions: { sourceType: "commonjs", globals: globals.node },
  },
  {
    files: ["callcoach/static/*.js"],
    languageOptions: { globals: globals.browser },
  },
  {
    files: ["callcoach/static/actions.js"],
    languageOptions: { sourceType: "script" },
  },
  {
    files: ["callcoach/static/actions.js"],
    languageOptions: {
      globals: {
        $: "readonly",
        el: "readonly",
        state: "readonly",
        post: "readonly",
        renderHeader: "readonly",
      },
    },
  },
];
