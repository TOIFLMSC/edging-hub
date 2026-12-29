import js from "@eslint/js";
import globals from "globals";

export default [
  { ignores: ["edging_hub/web/engine/**"] },
  js.configs.recommended,
  { files: ["edging_hub/web/**/*.js"], languageOptions: { globals: globals.browser } },
  { files: ["tests/**/*.cjs", "eslint.config.mjs"], languageOptions: { globals: globals.node } },
];
