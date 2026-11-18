import tailwindcss from "@tailwindcss/vite";
import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

// The API is reached through /api on the same origin, so the browser sends the home-currency cookie
// and no CORS setup is needed. In dev, Vite forwards /api to the FastAPI server (VITE_API_TARGET).
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, ".", "");
  return {
    plugins: [react(), tailwindcss()],
    // MapLibre alone is ~800 kB (220 kB gzipped); it is its own chunk, loaded with the itinerary.
    build: { chunkSizeWarningLimit: 900 },
    server: {
      port: 5173,
      proxy: {
        "/api": {
          target: env.VITE_API_TARGET || "http://127.0.0.1:8000",
          changeOrigin: true,
          rewrite: (path) => path.replace(/^\/api/, ""),
        },
      },
    },
  };
});
