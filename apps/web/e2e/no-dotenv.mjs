// Test-harness preload only: Next must use explicit process configuration, never
// read developer dotenv files. Inherited by Next's build workers as well.
import nextEnv from "@next/env";
import { createRequire } from "node:module";

const loader = createRequire(import.meta.url);
loader.cache[loader.resolve("@next/env")].exports = {
  ...nextEnv,
  loadEnvConfig: () => ({ combinedEnv: process.env, parsedEnv: {}, loadedEnvFiles: [] }),
};
