/**
 * Cloudflare Worker reverse-proxy + keepalive cron for The Morning Stand.
 *
 * Set `ORIGIN` in wrangler.toml (or via Cloudflare Dashboard -> Variables and Secrets)
 * to your Render web service URL, e.g. https://morning-stand.onrender.com
 */

export default {
  async fetch(request, env) {
    const origin = (env.ORIGIN || "").trim().replace(/\/+$/, "");
    if (!origin) {
      return new Response(
        "Worker ORIGIN env var is not set. Configure ORIGIN in wrangler.toml or Cloudflare Dashboard.",
        { status: 500, headers: { "Content-Type": "text/plain; charset=utf-8" } },
      );
    }

    const reqUrl = new URL(request.url);
    const upstream = new URL(reqUrl.pathname + (reqUrl.search || ""), origin);

    const reqHeaders = new Headers(request.headers);
    reqHeaders.delete("host");

    const isImmutablePdf =
      reqUrl.pathname.startsWith("/api/pdfs/") && reqUrl.searchParams.has("v");
    const isFavicon = reqUrl.pathname === "/favicon.ico";

    const init = {
      method: request.method,
      headers: reqHeaders,
      redirect: "manual",
    };

    // Never serve stale HTML/JSON from Cloudflare's edge across deploys or morning syncs
    if (!isImmutablePdf && !isFavicon) {
      init.cf = { cacheTtl: -1 };
    }
    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = request.body;
    }

    const resp = await fetch(upstream.toString(), init);
    const headers = new Headers(resp.headers);

    if (
      reqUrl.pathname.startsWith("/admin/") ||
      reqUrl.pathname === "/health" ||
      request.method !== "GET"
    ) {
      headers.set("Cache-Control", "no-store");
    } else if (isImmutablePdf) {
      headers.set("Cache-Control", "public, max-age=86400, immutable");
    } else if (isFavicon) {
      headers.set("Cache-Control", "public, max-age=604800");
    } else {
      headers.set("Cache-Control", "no-cache, must-revalidate");
    }

    return new Response(resp.body, {
      status: resp.status,
      statusText: resp.statusText,
      headers,
    });
  },

  // Keeps Render's Free web service awake (avoids 15-min sleep & /tmp wipe)
  async scheduled(_controller, env, ctx) {
    const origin = (env.ORIGIN || "").trim().replace(/\/+$/, "");
    if (!origin) return;
    ctx.waitUntil(
      (async () => {
        const resp = await fetch(`${origin}/health`, {
          method: "GET",
          headers: { "User-Agent": "Cloudflare-Worker-KeepAlive" },
        });
        await resp.text();
      })(),
    );
  },
};
