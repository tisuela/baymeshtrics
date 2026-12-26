import { defineConfig, type Plugin } from "vite";

// `pnpm dev` serves /api/metrics through the same handler Vercel runs.
// Needs AMP_ENDPOINT and AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY[/AWS_SESSION_TOKEN] in the shell.
function apiDev(): Plugin {
  return {
    name: "baymeshtrics-api-dev",
    configureServer(server) {
      server.middlewares.use("/api/metrics", async (req, res) => {
        try {
          const mod = await server.ssrLoadModule("/api/metrics.ts");
          const url = new URL(req.originalUrl ?? "/", "http://localhost");
          const response: Response = await mod.default.fetch(new Request(url, { method: req.method }));
          res.statusCode = response.status;
          response.headers.forEach((v, k) => res.setHeader(k, v));
          res.end(Buffer.from(await response.arrayBuffer()));
        } catch (e) {
          res.statusCode = 500;
          res.end(String(e));
        }
      });
    },
  };
}

export default defineConfig({ plugins: [apiDev()] });
