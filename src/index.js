
export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // API health check
    if (url.pathname === "/api/health") {
      return Response.json({
        success: true,
        message: "InstaSave API is running!"
      });
    }

    // Instagram URL validation
    if (url.pathname === "/api/inspect" && request.method === "POST") {
      try {
        const body = await request.json();
        const mediaUrl = body.url;

        if (typeof mediaUrl !== "string") {
          return Response.json(
            { success: false, message: "Please provide a valid URL." },
            { status: 400 }
          );
        }

        let parsedUrl;

        try {
          parsedUrl = new URL(mediaUrl);
        } catch {
          return Response.json(
            { success: false, message: "Invalid URL." },
            { status: 400 }
          );
        }

        const allowedHosts = [
          "instagram.com",
          "www.instagram.com"
        ];

        if (
          !["https:", "http:"].includes(parsedUrl.protocol) ||
          !allowedHosts.includes(parsedUrl.hostname) ||
          !/^\/(p|reel|reels|tv)\//.test(parsedUrl.pathname)
        ) {
          return Response.json(
            { success: false, message: "Unsupported Instagram link." },
            { status: 400 }
          );
        }

        return Response.json({
          success: true,
          message: "Instagram link accepted.",
          status: "processing_not_available",
          note: "Media extraction is not connected yet. Only authorized media access will be supported."
        });

      } catch {
        return Response.json(
          { success: false, message: "Unable to process the request." },
          { status: 400 }
        );
      }
    }

    // All other requests go to static assets
    return env.ASSETS.fetch(request);
  }
};
