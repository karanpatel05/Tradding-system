// Vite dev server (port 5173) must reach the API on :8000; a production build is
// served by the backend itself (packaged desktop app), so it's same-origin ("").
// `import.meta.env.DEV` is statically replaced at build time, so the dev URL is
// dead-code-eliminated from the bundle.
export const API_BASE = import.meta.env?.DEV ? "http://localhost:8000" : "";
