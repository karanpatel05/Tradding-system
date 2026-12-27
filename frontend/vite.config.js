import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  // The landing page comes from ../site, so the dev server may read there too.
  server: { host: true, port: 5173, fs: { allow: [".", "../site"] } },
});
