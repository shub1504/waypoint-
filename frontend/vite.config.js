import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The UI talks to the FastAPI backend on :8000 (dev proxy) or same origin in production.
export default defineConfig({
  plugins: [react()],
  build: {
    sourcemap: false,
  },
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8000",
      "/ws": { target: "ws://127.0.0.1:8000", ws: true },
    },
  },
});
