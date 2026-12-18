import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Dev: proxy the adapter (and its WebSocket) so the app is same-origin in the browser.
export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/chat": {
        target: "http://localhost:8002",
        changeOrigin: true,
        ws: true,
      },
    },
  },
  test: {
    environment: "node",
    include: ["src/**/*.test.ts"],
  },
});