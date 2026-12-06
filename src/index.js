const BACKEND_ORIGIN = "https://instasave-backend-8a6v.onrender.com";
const FRONTEND_ORIGIN = "https://instasave.instasave-goutham.workers.dev";

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname.startsWith("/api/")) {
      // Never expose the Render API directly to browsers. The secret exists only
      // in Cloudflare Worker secrets and is added server-side to gateway requests.
      if (!env.GATEWAY_SECRET) {
        return Response.json(
          { success: false, message: "API gateway is not configured." },
          { status: 503 }
        );
      }

      const origin = request.headers.get("Origin");
      if (origin && origin !== FRONTEND_ORIGIN) {
        return Response.json(
          { success: false, message: "Request origin is not allowed." },
          { status: 403 }
        );
      }

      const upstreamUrl = new URL(url.pathname + url.search, BACKEND_ORIGIN);
      const headers = new Headers(request.headers);
      headers.delete("host");
      headers.set("X-InstaSave-Gateway", env.GATEWAY_SECRET);

      const upstreamRequest = new Request(upstreamUrl, {
        method: request.method,
        headers,
        body: request.method === "GET" || request.method === "HEAD" ? undefined : request.body,
        redirect: "manual"
      });

      const upstreamResponse = await fetch(upstreamRequest);
      const responseHeaders = new Headers(upstreamResponse.headers);
      responseHeaders.delete("access-control-allow-origin");
      responseHeaders.set("Cache-Control", "no-store");
      responseHeaders.set("X-Content-Type-Options", "nosniff");
      responseHeaders.set("Referrer-Policy", "no-referrer");
      responseHeaders.set("X-Frame-Options", "DENY");
      return new Response(upstreamResponse.body, {
        status: upstreamResponse.status,
        statusText: upstreamResponse.statusText,
        headers: responseHeaders
      });
    }

    return env.ASSETS.fetch(request);
  }
};
