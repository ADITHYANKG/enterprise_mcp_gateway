import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const backend = process.env.VITE_BACKEND_URL ?? "http://localhost:8000";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    // Same-origin in development: the browser only ever talks to Vite, which
    // forwards API calls to the gateway. No CORS needed for local work.
    proxy: {
      "/api": backend,
      "/health": backend,
    },
  },
});
