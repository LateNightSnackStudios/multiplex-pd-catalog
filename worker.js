const PLAYLIST_URL = "https://LateNightSnackStudios.github.io/multiplex-pd-catalog/vrchat_playlist.json";

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const slotParam = url.searchParams.get("slot");
    const srcParam = url.searchParams.get("src");

    const slot = slotParam === null ? 0 : parseInt(slotParam, 10);
    const src = srcParam === null ? 0 : parseInt(srcParam, 10);

    if (Number.isNaN(slot) || slot < 0 || Number.isNaN(src) || src < 0) {
      return new Response("Invalid slot or src parameter", { status: 400 });
    }

    const res = await fetch(PLAYLIST_URL, { cf: { cacheTtl: 300 } });
    if (!res.ok) {
      return new Response("Playlist unavailable", { status: 502 });
    }

    const data = await res.json();
    const item = data?.items?.[slot];
    if (!item) {
      return new Response("Slot not found", { status: 404 });
    }

    let targetUrl = "";
    if (Array.isArray(item.sources) && item.sources.length > 0) {
      if (src < item.sources.length && item.sources[src]?.url) {
        targetUrl = item.sources[src].url;
      } else if (src === 0 && item.video_url) {
        targetUrl = item.video_url;
      } else {
        return new Response("Source index not found", { status: 404 });
      }
    } else if (src === 0 && item.video_url) {
      targetUrl = item.video_url;
    }

    if (!targetUrl) {
      return new Response("Stream URL not found", { status: 404 });
    }

    return Response.redirect(targetUrl, 302);
  },
};
