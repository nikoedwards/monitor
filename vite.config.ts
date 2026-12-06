import { defineConfig } from "vite";
import { brotliCompressSync, gzipSync } from "node:zlib";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
    {
      name: "precompress-frontend-assets",
      apply: "build",
      generateBundle: {
        order: "post",
        handler(_, bundle) {
          for (const [fileName, file] of Object.entries(bundle)) {
            if (!/\.(?:js|css)$/.test(fileName)) continue;
            const content = file.type === "chunk" ? file.code : file.source;
            this.emitFile({ type: "asset", fileName: fileName + ".gz", source: gzipSync(content, { level: 9 }) });
            this.emitFile({ type: "asset", fileName: fileName + ".br", source: brotliCompressSync(content) });
          }
        },
      },
    },
  ],
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8790",
      "/snapshots": "http://127.0.0.1:8790"
    }
  }
});
