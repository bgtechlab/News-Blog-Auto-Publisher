"""Buffer social publisher for News Blog Auto Publisher.

Creates a separate 1080x1080 social image; the website's original featured
image is never modified. Buffer errors are intentionally non-fatal.
"""
import base64
import io
import logging
import os
import re
import textwrap
from urllib.parse import quote

import requests
from PIL import Image, ImageDraw, ImageFont

BUFFER_ACCESS_TOKEN = os.getenv("BUFFER_ACCESS_TOKEN", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.getenv("GITHUB_REPO", "bgnewswab/sgnewswab").strip()
SITE_BASE_URL = os.getenv("SITE_BASE_URL", "https://bgnewswab.github.io/sgnewswab").rstrip("/")
API_URL = "https://api.buffer.com"
SIZE = 1080


def _font(size, bold=True):
    """Load a real Devanagari font and enable Indic shaping (matras/ligatures)."""
    from pathlib import Path
    import subprocess

    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansDevanagariUI-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/noto/NotoSansDevanagariUI-Regular.ttf",
    ]
    candidates.extend(str(p) for p in Path("/usr/share/fonts").glob("**/*Devanagari*"))
    try:
        matched = subprocess.run(
            ["fc-match", "-f", "%{file}", "Noto Sans Devanagari:style=" + ("Bold" if bold else "Regular")],
            capture_output=True, text=True, timeout=5, check=False
        ).stdout.strip()
        if matched:
            candidates.insert(0, matched)
    except Exception:
        pass

    for path in dict.fromkeys(candidates):
        if path and os.path.isfile(path):
            try:
                # RAQM/HarfBuzz is needed to shape Hindi conjuncts and vowel marks correctly.
                return ImageFont.truetype(path, size=size, layout_engine=ImageFont.Layout.RAQM)
            except Exception:
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
    raise RuntimeError("Noto Sans Devanagari font unavailable; refusing to create unreadable square glyphs.")


def _text_bbox(draw, xy, text, font, **kwargs):
    try:
        return draw.textbbox(xy, text, font=font, language="hi", **kwargs)
    except TypeError:
        return draw.textbbox(xy, text, font=font, **kwargs)


def _draw_hindi(draw, xy, text, font, **kwargs):
    try:
        draw.text(xy, text, font=font, language="hi", **kwargs)
    except TypeError:
        draw.text(xy, text, font=font, **kwargs)


def _make_square_image(image_url, headline):
    response = requests.get(
        image_url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=25,
    )
    response.raise_for_status()
    source = Image.open(io.BytesIO(response.content)).convert("RGB")

    # Center crop to square; preserve the original image file on the website.
    width, height = source.size
    side = min(width, height)
    left = max(0, (width - side) // 2)
    top = max(0, (height - side) // 2)
    source = source.crop((left, top, left + side, top + side))
    source = source.resize((SIZE, SIZE), Image.Resampling.LANCZOS).convert("RGBA")

    # Dark bottom gradient keeps the Hindi headline readable.
    overlay = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    pixels = overlay.load()
    gradient_start = 570
    for y in range(gradient_start, SIZE):
        alpha = int(205 * ((y - gradient_start) / (SIZE - gradient_start)))
        for x in range(SIZE):
            pixels[x, y] = (0, 0, 0, alpha)
    source = Image.alpha_composite(source, overlay)
    draw = ImageDraw.Draw(source)

    font = _font(68)
    # Wrap by Hindi word boundaries and fit headline into at most 3 lines.
    words = re.sub(r"\s+", " ", headline).strip().split()
    lines, current = [], ""
    max_width = 940
    for word in words:
        candidate = f"{current} {word}".strip()
        if _text_bbox(draw, (0, 0), candidate, font)[2] <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    lines = lines[:3]
    if len(lines) == 3 and words:
        used = " ".join(lines).split()
        if len(used) < len(words):
            lines[-1] = (lines[-1] + "…")[:80]

    line_heights = [_text_bbox(draw, (0, 0), line, font)[3] for line in lines]
    y = SIZE - 110 - sum(line_heights) - max(12, (len(lines) - 1) * 18)
    for line, line_height in zip(lines, line_heights):
        _draw_hindi(draw, (72 + 3, y + 3), line, font, fill=(0, 0, 0, 210), stroke_width=1)
        _draw_hindi(draw, (72, y), line, font, fill=(255, 255, 255, 255), stroke_width=1)
        y += line_height + 18

    # Small publisher mark; separate from the original featured image.
    brand_font = _font(30)
    draw.rounded_rectangle((72, 72, 300, 126), radius=18, fill=(180, 20, 35, 235))
    draw.text((91, 82), "SG NEWS", font=brand_font, fill="white")
    output = io.BytesIO()
    source.convert("RGB").save(output, format="JPEG", quality=90, optimize=True)
    return output.getvalue()


def _upload_public_image(image_bytes, slug):
    safe_slug = re.sub(r"[^a-zA-Z0-9-]+", "-", slug).strip("-").lower()[:70] or "latest-news"
    path = f"assets/social/{safe_slug}-square.jpg"
    api = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{quote(path, safe='/')}"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    body = {
        "message": f"Add social image: {safe_slug}",
        "content": base64.b64encode(image_bytes).decode("ascii"),
        "branch": "main",
    }
    # Update existing path on repeat run; otherwise create it.
    existing = requests.get(api, headers=headers, params={"ref": "main"}, timeout=20)
    if existing.status_code == 200:
        body["sha"] = existing.json().get("sha")
    elif existing.status_code != 404:
        existing.raise_for_status()
    uploaded = requests.put(api, headers=headers, json=body, timeout=30)
    uploaded.raise_for_status()
    return f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/{path}"


def _buffer_channels():
    query = """
    query { account { organizations { id name } } }
    """
    response = requests.post(
        API_URL,
        headers={"Authorization": f"Bearer {BUFFER_ACCESS_TOKEN}", "Content-Type": "application/json"},
        json={"query": query},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        raise RuntimeError(str(payload["errors"])[:400])
    orgs = payload.get("data", {}).get("account", {}).get("organizations", [])
    if not orgs:
        raise RuntimeError("Buffer organization nahi mili.")

    channel_query = """
    query GetChannels($input: ChannelsInput!) {
      channels(input: $input) { id service name }
    }
    """
    response = requests.post(
        API_URL,
        headers={"Authorization": f"Bearer {BUFFER_ACCESS_TOKEN}", "Content-Type": "application/json"},
        json={"query": channel_query, "variables": {"input": {"organizationId": orgs[0]["id"]}}},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        raise RuntimeError(str(payload["errors"])[:400])
    return [
        item for item in payload.get("data", {}).get("channels", [])
        if (item.get("service") or "").lower() in {"facebook", "instagram"}
    ]


def send_news_post_to_buffer(news_data, seo_data, post_url):
    """Queue a separate square news image to connected Facebook and Instagram channels."""
    if not BUFFER_ACCESS_TOKEN:
        logging.info("ℹ️ BUFFER_ACCESS_TOKEN missing — Buffer posting skip.")
        return False
    if not GITHUB_TOKEN:
        logging.warning("⚠️ GITHUB_TOKEN missing — social image upload skip.")
        return False

    try:
        original_image = news_data.get("image", "")
        if not original_image.startswith(("https://", "http://")):
            raise ValueError("News featured image URL valid nahi hai.")

        headline = (seo_data.get("seo_title") or news_data.get("title") or "ताजा खबर").strip()
        image_bytes = _make_square_image(original_image, headline)
        image_url = _upload_public_image(image_bytes, seo_data.get("url_slug", "latest-news"))

        caption = (
            f"📰 {headline}\n\n"
            f"{(seo_data.get('meta_description') or news_data.get('title') or '').strip()}\n\n"
            f"पूरी खबर पढ़ें: {post_url}\n\n"
            "#SGNews #HindiNews #LatestNews"
        )
        channels = _buffer_channels()
        if not channels:
            raise RuntimeError("Buffer mein Facebook/Instagram channel connected nahi mila.")

        mutation = """
        mutation CreatePost($input: CreatePostInput!) {
          createPost(input: $input) {
            ... on PostActionSuccess { post { id } }
            ... on MutationError { message }
          }
        }
        """
        success_count = 0
        for channel in channels:
            service = (channel.get("service") or "").lower()
            metadata = {}
            if service == "facebook":
                metadata = {"facebook": {"type": "post"}}
            elif service == "instagram":
                metadata = {"instagram": {"type": "post", "shouldShareToFeed": True}}
            variables = {
                "input": {
                    "channelId": channel["id"],
                    "text": caption,
                    "mode": "addToQueue",
                    "schedulingType": "automatic",
                    "assets": [{"image": {"url": image_url}}],
                    "metadata": metadata,
                }
            }
            response = requests.post(
                API_URL,
                headers={"Authorization": f"Bearer {BUFFER_ACCESS_TOKEN}", "Content-Type": "application/json"},
                json={"query": mutation, "variables": variables},
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("errors"):
                raise RuntimeError(str(payload["errors"])[:500])
            result = payload.get("data", {}).get("createPost", {})
            post_id = result.get("post", {}).get("id")
            if post_id:
                success_count += 1
                logging.info("✅ Buffer queue: %s (%s), post_id=%s", channel.get("name"), service, post_id)
            else:
                logging.error("❌ Buffer %s: %s", channel.get("name"), result.get("message") or payload)

        logging.info("📐 Social square image ready: %s (1080x1080)", image_url)
        return success_count > 0
    except Exception as exc:
        logging.exception("⚠️ Buffer social publishing failed (website article remains published): %s", exc)
        return False
