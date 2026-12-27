import type { NextConfig } from "next";

const apiProxyTarget = (process.env.AGENTHUB_API_PROXY_TARGET ?? "http://127.0.0.1:8000").replace(
  /\/$/,
  "",
);

const development = process.env.NODE_ENV === "development";
const apiUrl = process.env.NEXT_PUBLIC_API_BASE_URL?.trim();
const apiOrigin = apiUrl && /^https?:\/\//i.test(apiUrl) ? new URL(apiUrl).origin : "";
// Statically generated App Router pages include inline hydration scripts.
const csp = [
  "default-src 'self'",
  "base-uri 'self'",
  "object-src 'none'",
  "frame-ancestors 'none'",
  "form-action 'self'",
  `script-src 'self' 'unsafe-inline'${development ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data:",
  ["connect-src 'self'", apiOrigin, development ? "ws: wss:" : ""].filter(Boolean).join(" "),
].join("; ");

const nextConfig: NextConfig = {
  // A verification build can use its own output without replacing a live dev server's files.
  distDir: process.env.AGENTHUB_NEXT_DIST_DIR ?? ".next",
  // Windows builds run with next start. Copying traced junctions into a
  // standalone tree requires symlink privileges unavailable to ordinary users.
  ...(process.platform === "win32" ? {} : { output: "standalone" as const }),
  async headers() {
    return [{
      source: "/:path*",
      headers: [
        { key: "Content-Security-Policy", value: csp },
        { key: "X-Frame-Options", value: "DENY" },
        { key: "X-Content-Type-Options", value: "nosniff" },
      ],
    }];
  },
  // Keep the framework's dev indicator (build status, route info, errors)
  // but park it bottom-right: the default bottom-left spot lands on the
  // sidebar footnote.
  devIndicators: { position: "bottom-right" },
  // The API streams SSE (agent runs, thread turns). Next's built-in response
  // compression buffers text/event-stream, which turns first-token latency
  // into a wall; gzip belongs to the reverse proxy in front of production
  // instead, where streams can be excluded by content type.
  compress: false,
  async rewrites() {
    return [
      { source: "/favicon.ico", destination: "/icon.svg" },
      {
        source: "/api/:path*",
        destination: `${apiProxyTarget}/api/:path*`,
      },
    ];
  },
};

export default nextConfig;
