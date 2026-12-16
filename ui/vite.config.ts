import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// `npm run dev` serves the front end on :5173 and passes /api to `t2pbi ui` on :8765.
export default defineConfig({
  plugins: [react()],
  build: { outDir: "dist", emptyOutDir: true },
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8765",
        changeOrigin: true,
        // The server answers only its own page: present the proxied requests as coming from it.
        headers: { origin: "http://127.0.0.1:8765" },
      },
    },
  },
});
