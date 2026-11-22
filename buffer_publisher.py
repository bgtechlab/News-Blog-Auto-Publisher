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


def _load_font(size, script="latin", bold=True):
    """Load a font for the requested script; Hindi and Latin use separate fonts."""
    from pathlib import Path
    import subprocess

    if script == "devanagari":
        family = "Noto Sans Devanagari"
        candidates = ["/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf" if bold else
                      "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf"]
        candidates.extend(str(p) for p in Path("/usr/share/fonts").glob("**/*Devanagari*"))
    else:
        family = "Noto Sans"
        candidates = ["/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf" if bold else
                      "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
                      "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"]
    try:
        matched = subprocess.run(
            ["fc-match", "-f", "%{file}", f"{family}:style={'Bold' if bold else 'Regular'}"],
            capture_output=True, text=True, timeout=5, check=False
        ).stdout.strip()
        if matched:
            candidates.insert(0, matched)
    except Exception:
        pass
    for path in dict.fromkeys(candidates):
        if path and os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size, layout_engine=ImageFont.Layout.RAQM)
            except Exception:
                try:
                    return ImageFont.truetype(path, size=size)
                except Exception:
                    continue
    raise RuntimeError(f"Required {family} font is unavailable; refusing to render missing-glyph boxes.")


def _is_devanagari(char):
    code = ord(char)
    return (0x0900 <= code <= 0x097F) or (0xA8E0 <= code <= 0xA8FF) or (0x1CD0 <= code <= 0x1CFF)


def _script_runs(text):
    runs, active_script, active_text = [], None, ""
    for char in text:
        script = "devanagari" if _is_devanagari(char) else "latin"
        if script == active_script:
            active_text += char
        else:
            if active_text:
                runs.append((active_script, active_text))
            active_script, active_text = script, char
    if active_text:
        runs.append((active_script, active_text))
    return runs


def _text_width(text, size):
    width = 0
    for script, segment in _script_runs(text):
        font = _load_font(size, script)
        try:
            width += font.getlength(segment, language="hi" if script == "devanagari" else "en")
        except TypeError:
            width += font.getlength(segment)
    return width


def _text_height(text, size):
    heights = []
    for script, segment in _script_runs(text):
        font = _load_font(size, script)
        bbox = font.getbbox(segment)
        heights.append(bbox[3] - bbox[1])
    return max(heights or [size])


def _draw_mixed(draw, xy, text, size, fill, stroke_width=0):
    """Render Hindi and English with separate fonts, retaining Hindi shaping."""
    x, y = xy
    for script, segment in _script_runs(text):
        font = _load_font(size, script)
        kwargs = {"font": font, "fill": fill, "stroke_width": stroke_width}
        try:
            draw.text((x, y), segment, language="hi" if script == "devanagari" else "en", **kwargs)
        except TypeError:
            draw.text((x, y), segment, **kwargs)
        try:
            x += font.getlength(segment, language="hi" if script == "devanagari" else "en")
        except TypeError:
            x += font.getlength(segment)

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

    headline_size = 68
    # Wrap by Hindi word boundaries and fit headline into at most 3 lines.
    words = re.sub(r"\s+", " ", headline).strip().split()
    lines, current = [], ""
    max_width = 940
    for word in words:
        candidate = f"{current} {word}".strip()
        if _text_width(candidate, headline_size) <= max_width:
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

    line_heights = [_text_height(line, headline_size) for line in lines]
    y = SIZE - 110 - sum(line_heights) - max(12, (len(lines) - 1) * 18)
    for line, line_height in zip(lines, line_heights):
        _draw_mixed(draw, (75, y + 3), line, headline_size, fill=(0, 0, 0, 210), stroke_width=1)
        _draw_mixed(draw, (72, y), line, headline_size, fill=(255, 255, 255, 255), stroke_width=1)
        y += line_height + 18

    # Small publisher mark; separate from the original featured image.
    draw.rounded_rectangle((72, 72, 300, 126), radius=18, fill=(180, 20, 35, 235))
    _draw_mixed(draw, (91, 82), "SG NEWS", 30, fill="white")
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
