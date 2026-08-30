import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Served by FastAPI as static assets under /v2 (side-by-side with the legacy
// HUD at /). `base` must match that mount path so asset URLs resolve.
export default defineConfig({
  base: "/v2/",
  plugins: [react()],
  build: {
    outDir: "dist",
    emptyOutDir: true,
  },
  server: {
    // `npm run dev` proxies API + WebSocket to the live FastAPI server so the
    // React app can be developed against real backend state.
    proxy: {
      "/api": "http://localhost:8000",
      "/ws": { target: "ws://localhost:8000", ws: true },
    },
  },
});
