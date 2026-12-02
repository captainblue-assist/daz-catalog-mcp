#!/usr/bin/env python3
"""
daz-catalog-mcp - Phase 3 re-scrape tool.

Scans the thumbnail directory, scrapes each product's vendor page (description +
gallery images), asks a local vision LLM (LM Studio, OpenAI-compatible API) to
classify and describe the product, then upserts the result into catalog.db.
Galleries larger than max_images_per_call are processed map-reduce style: one
vision call per image batch produces a text description, then a final text-only
call collates all descriptions into the metadata JSON. All images are validated
and downscaled before encoding so corrupt or huge files can't break LLM calls.
The upsert is idempotent, keyed on filename. Each row records which model generated its
metadata (metadata_model), so re-running with a better vision model updates rows
in place without duplicating them or losing data.

All normalization/upsert logic is reused from import_catalog.py (single source
of truth): scraper-written rows are identical in shape to markdown-imported ones.

Files that fail (or are set aside) are tracked in an `exceptions` table so batch
runs stop retrying files marked 'skip' and can apply vendor/SKU overrides for
names that cannot be parsed; list the backlog with --report.

Delisted products whose store pages are gone can still be cataloged: put images
(and an optional description.txt) in manual_galleries/<filename-stem>/ and the
file is processed fully offline, without any network access.

Usage:
    python scraper.py                                  # incremental: skip files already in DB
    python scraper.py --model <lm-studio-model-id>     # pick the vision model
    python scraper.py --force                          # reprocess even if already in DB
    python scraper.py --only FILE1.jpg FILE2.png       # process just these files
    python scraper.py --retry-log scraping_process.log # retry items that FAILED last run
    python scraper.py --limit 5                        # stop after N processed items
    python scraper.py --report [--status any]          # list the exception backlog

Config keys (config.json): lm_studio_url, model_name, offline_gallery_dir.
CLI --model/--url override.
"""

import argparse
import base64
import io
import logging
import os
import random
import re
import sys
import time

import requests
from bs4 import BeautifulSoup
from openai import OpenAI
from PIL import Image, ImageOps

from import_catalog import (
    extract_json, get_conn, load_config, load_exceptions, normalize_item,
    record_failure, set_exception, upsert_item,
)


# --------------------------------------------------------------------------- #
# Logging (file + console)
# --------------------------------------------------------------------------- #

LOG_FILE = "scraping_process.log"

logger = logging.getLogger("DazScraper")
logger.setLevel(logging.INFO)

_formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
_file_handler = logging.FileHandler(LOG_FILE, mode="a", encoding="utf-8")
_file_handler.setFormatter(_formatter)
_file_handler.setLevel(logging.INFO)

_stream_handler = logging.StreamHandler(sys.stdout)
_stream_handler.setFormatter(logging.Formatter("%(message)s"))  # uncluttered console output
_stream_handler.setLevel(logging.INFO)

logger.addHandler(_file_handler)
logger.addHandler(_stream_handler)


# --------------------------------------------------------------------------- #
# Configuration defaults
# --------------------------------------------------------------------------- #

DEFAULT_LM_STUDIO_URL = "http://localhost:1234/v1"

IMAGE_EXTS = (".png", ".jpg", ".jpeg")

# Vision payload limits (config.json keys, these are the defaults).
# Galleries above max_images_per_call are processed in batches of image_batch_size:
# one vision call per batch describes its images, then a final text-only call
# collates everything into the metadata JSON. Every image is validated and
# downscaled to image_max_dim px (JPEG quality image_jpeg_quality) before being
# encoded, so corrupt files are dropped and payloads stay small.
DEFAULT_MAX_IMAGES_PER_CALL = 10
DEFAULT_IMAGE_BATCH_SIZE = 8
DEFAULT_IMAGE_MAX_DIM = 1568
DEFAULT_IMAGE_JPEG_QUALITY = 85

# One failure line format per failed item; --retry-log parses these.
FAILED_RE = re.compile(r"FAILED (\S+):")

# Stable failure reason codes stored in the exceptions table (import_catalog).
REASON_UNPARSEABLE = "unparseable_filename"
REASON_WEB = "web_scrape_failed"
REASON_LLM_CALL = "llm_call_failed"
REASON_LLM_JSON = "llm_output_unparseable"
REASON_PROCESSING = "processing_error"


def extract_failed_filenames(log_path):
    """Parse '  > FAILED <filename>: reason' lines from a previous run's log."""
    failed, seen = [], set()
    if not os.path.exists(log_path):
        logger.error(f"Log file {log_path} not found.")
        return failed
    with open(log_path, encoding="utf-8") as f:
        for line in f:
            m = FAILED_RE.search(line)
            if m and m.group(1) not in seen:
                seen.add(m.group(1))
                failed.append(m.group(1))
    return failed


# --------------------------------------------------------------------------- #
# Filename parsing (unchanged from the original scraper)
# --------------------------------------------------------------------------- #

def parse_filename(filename):
    """
    Parses: DAZ_3D_115306_Jason_for_Genesis_9  or  Renderotica_SKU_Name...
    Returns: (Vendor, SKU, Product_Name)
    """
    name_part = os.path.splitext(filename)[0]
    parts = name_part.split("_")

    if name_part.startswith("DAZ_3D"):
        if len(parts) < 3:  # e.g. DAZ_3D.jpg - no SKU part present
            return None, None, None
        vendor = "DAZ"
        sku = parts[2]  # index 2 is the number
        product_name = " ".join(parts[3:]).replace("_", " ")
        return vendor, sku, product_name

    elif name_part.startswith("Renderotica"):
        if len(parts) < 2:  # e.g. Renderotica.jpg - no SKU part present
            return None, None, None
        vendor = "RENDEROTICA"
        sku = parts[1]  # Renderotica_SKU_Name
        product_name = " ".join(parts[2:]).replace("_", " ")
        return vendor, sku, product_name

    return None, None, None


# --------------------------------------------------------------------------- #
# Web scraping (unchanged from the original scraper)
# --------------------------------------------------------------------------- #

# Browser-like UA for all vendor requests: Cloudflare-fronted CDNs (DAZ's
# included) may 403 the default python-requests user agent.
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def scrape_description(vendor, sku, product_name):
    """Fetches the vendor page; returns (description_text, [image_urls])."""
    try:
        if vendor == "DAZ":
            url = f"https://www.daz3d.com/catalog/product/view/id/{sku}"
        else:  # Renderotica
            url = f"https://www.renderotica.com/store/sku/{sku}_"

        response = requests.get(url, headers=REQUEST_HEADERS, timeout=10)

        # 1. Check standard HTTP status codes
        if response.status_code != 200:
            return "SCRAPE_FAILED", None

        # Redirect / home-page detection (soft 404 on DAZ)
        if response.url in ("https://www.daz3d.com/", "https://www.daz3d.com"):
            logger.info(f"  > Detected redirect to DAZ homepage for SKU {sku}. Item likely does not exist.")
            return "SCRAPE_FAILED", None

        soup = BeautifulSoup(response.text, "html.parser")

        # Content-based soft-404 detection (secondary safety net)
        title_text = soup.title.string.strip() if soup.title else ""
        body_preview = soup.get_text(separator=" ", strip=True)[:500]
        if any(kw in title_text or kw in body_preview for kw in ["404", "not found", "Not Found"]):
            return "SCRAPE_FAILED", None

        # --- DAZ LOGIC ---
        if vendor == "DAZ":
            description_li = soup.find("li", class_="description")
            if description_li:
                clean_text = description_li.get_text(separator=" ", strip=True).strip('" ')
                logger.debug(f"> Extracted Description: {clean_text[:100]}...")
            else:
                clean_text = None

            main_img = soup.find("img", id="main-image")
            main_url = main_img["src"] if main_img and main_img.get("src") else None

            thumbnails = soup.find_all("img", class_="zoomable")
            gallery_urls = []
            for thumb in thumbnails:
                t_src = thumb.get("src")
                if not t_src:
                    continue
                clean_thumb_url = t_src.split("?")[0]
                # Unwrap Cloudflare-resized URLs to the real image URL
                if "/cdn-cgi/image/" in clean_thumb_url:
                    parts = clean_thumb_url.split("https://")
                    if len(parts) > 1:
                        clean_thumb_url = "https://" + parts[1]
                if clean_thumb_url.startswith("http"):
                    gallery_urls.append(clean_thumb_url)
                else:
                    logger.warning(f"> Found thumbnail but couldn't resolve real URL: {t_src}")

            image_urls = [main_url] + gallery_urls
            return clean_text, [u for u in image_urls if u and u.startswith("http")]

        # --- RENDEROTICA LOGIC ---
        panes_div = soup.find("div", class_="product-panes")
        if panes_div:
            first_pane = panes_div.find("div", class_="pane")
            if first_pane:
                raw_text = first_pane.get_text(separator=" ", strip=True)
                clean_text = " ".join(raw_text.split())

                img_div = soup.find("div", class_="primary-image")
                primary_image_url = None
                if img_div:
                    img_tag = img_div.find("img")
                    if img_tag and img_tag.get("src"):
                        primary_image_url = img_tag["src"]
                        if not primary_image_url.startswith("http"):
                            if primary_image_url.startswith("//"):
                                primary_image_url = "https:" + primary_image_url
                            else:
                                primary_image_url = f"https://www.renderotica.com{primary_image_url}"

                gallery_urls = []
                nav_div = soup.find("div", class_="image-navigation")
                if nav_div:
                    for thumb in nav_div.find_all("img"):
                        t_src = thumb.get("src")
                        if not t_src:
                            continue
                        clean_t_src = t_src.split("?")[0]
                        if not clean_t_src.startswith("http"):
                            if clean_t_src.startswith("//"):
                                clean_t_src = "https:" + clean_t_src
                            else:
                                clean_t_src = f"https://www.renderotica.com{clean_t_src}"
                        gallery_urls.append(clean_t_src)

                all_images = [primary_image_url] + gallery_urls
                return clean_text, [u for u in all_images if u and u.startswith("http")]

        # Fallback if specific structures aren't found
        return product_name, None

    except Exception as e:
        logger.error(f"Error scraping {vendor} data for SKU {sku}: {str(e)}")
        return "SCRAPE_FAILED", None


# --------------------------------------------------------------------------- #
# Image handling (validated + downscaled before encoding)
# --------------------------------------------------------------------------- #

def image_bytes_to_data_uri(content, max_dim=DEFAULT_IMAGE_MAX_DIM, quality=DEFAULT_IMAGE_JPEG_QUALITY):
    """Validates + downscales raw image bytes; returns a base64 JPEG data URI.

    Returns None if the bytes are not a decodable image (e.g. a truncated
download or an HTML error page saved as .jpg) so bad files are dropped instead
of poisoning the whole LLM request.
    """
    try:
        img = Image.open(io.BytesIO(content))
        img.load()  # force full decode to catch truncated/corrupt files
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            rgba = img.convert("RGBA")
            bg.paste(rgba, mask=rgba.split()[-1])
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")
        w, h = img.size
        scale = min(1.0, max_dim / max(w, h))
        if scale < 1.0:
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception as e:
        logger.warning(f"> Dropping undecodable image ({type(e).__name__}: {e})")
        return None


def encode_image(image_path, max_dim=DEFAULT_IMAGE_MAX_DIM, quality=DEFAULT_IMAGE_JPEG_QUALITY):
    """Reads a local image and returns it as a validated/downscaled data URI."""
    with open(image_path, "rb") as image_file:
        return image_bytes_to_data_uri(image_file.read(), max_dim=max_dim, quality=quality)


def download_and_encode_remote_image(url, max_dim=DEFAULT_IMAGE_MAX_DIM, quality=DEFAULT_IMAGE_JPEG_QUALITY):
    """Downloads an image from a URL and returns it as a validated/downscaled data URI."""
    try:
        response = requests.get(url, headers=REQUEST_HEADERS, timeout=10)
        if response.status_code == 200:
            return image_bytes_to_data_uri(response.content, max_dim=max_dim, quality=quality)
    except Exception as e:
        logger.error(f"Error downloading remote image: {e}")
    return None


def process_image_list(urls, max_dim=DEFAULT_IMAGE_MAX_DIM, quality=DEFAULT_IMAGE_JPEG_QUALITY):
    """Takes a list of URLs, downloads them, returns base64 data URIs."""
    processed = []
    for url in urls or []:
        if not url:
            continue
        b64_data = download_and_encode_remote_image(url, max_dim=max_dim, quality=quality)
        if b64_data:
            processed.append(b64_data)
    return processed


# --------------------------------------------------------------------------- #
# LLM metadata generation (prompt unchanged from the original scraper)
# --------------------------------------------------------------------------- #

PROMPT_TEMPLATE = """
Analyze the provided images and web description to catalog a 3D product asset for a searchable database.

### STEP 1: CLASSIFICATION
First, determine the primary category of the asset. You must choose exactly ONE from this list:
- Character (Human)
- Animal
- Environment (Full Scenes/Dioramas)
- Props (Objects/Weapons/Furniture)
- Clothes (Apparel/Armor)
- Hair (Wigs/Hair pieces)
- Poses (Action/Static poses)
- Vehicles (Cars/Ships/etc.)
- Accessories (Jewelry/Glasses/etc.)
- Anatomy (Body parts/Textures)
- Materials (Textures/Shaders/HDRI) 
- FX (Particles/Smoke/Magic)   
- Utilities (Software/Scripts/Tools)
- Other (Specify reason)

### STEP 2: ATTRIBUTE EXTRACTION
Extract specific attributes based on the category. 
**IMPORTANT:** Use the provided Web Description for technical details (compatibility, era, etc.). 
**DO NOT** include marketing fluff like "amazing" or "must-have".

**IF CHARACTER:**
- Gender: (Male/Female/Unisex)
- Age Group: (Child, Teen, Young Adult, Middle Aged, Elderly)
- Ethnicity/Style: (Caucasian, Asian, Afro-Caribbean, Stylized, etc.)
- Build: (Slim, Athletic, Heavy, Muscular, etc.)

**IF ANIMAL:**
- Species/Breed: 
- Era: (Prehistoric, Modern, Future, Mythical)
- Setting: (Sci-Fi, Fantasy, Realistic, Cartoon)
- Size: (Small, Medium, Large)
- Behaviour (Aggressive, Docile, Flying, Crawling, etc.)

**IF ENVIRONMENT or PROPS:**
- Era: (Ancient, Medieval, Victorian, Modern, Sci-Fi)
- Setting: (Interior, Exterior, Urban, Nature, Space)
- Mood/Atmosphere: (Dark, Bright, Cozy, Industrial, Magical)
- Material/Texture: (Stone, Wood, Metal, Organic, etc.)
- Condition: (Pristine, Weathered, Damaged, etc.)

**IF CLOTHES:**
- Target Gender: (Male/Female/Unisex)
- Style: (Casual, Formal, Armor, Fantasy, Sci-Fi)
- Setting Compatibility: (Modern, Fantasy, etc.)
- Era: 
- Material: (Leather, Cloth, Metal, etc.)
- Complexity: (Simple, Ornate, Intricate, Heavy, etc)

**IF HAIR:**
- Length: (Short, Medium, Long)
- Texture: (Straight, Curly, Wavy, Braided)
- Gender Suitability: (Male/Female/Unisex)
- Style: (Modern, Fantasy, etc.)

**IF POSES:**
- Type: (Standing, Sitting, Action, Relaxed, etc.)
- Target Gender: (Male/Female/Unisex)

**IF VEHICLES:**
- Type: (Car, Bike, Spaceship, Boat, etc.)
- Era: (Classic, Modern, Futuristic)
- Setting: (Urban, Off-road, Space, etc.)
- Condition: (Pristine, Weathered, Damaged, etc.)

**IF ACCESSORIES:**
- Type: (Jewelry, Glasses, Hats, etc.)
- Style: (Modern, Fantasy, Sci-Fi, etc.)
- Target Gender: (Male/Female/Unisex)
- Setting: (Modern, Fantasy, etc.)
- Material: (Leather, Cloth, Metal, etc.)
- Complexity: (Simple, Ornate, Intricate, Heavy, etc)
- Scale: (Handheld, Wearable, Large, etc.)

**IF ANATOMY:**
- Body Part: (Head, Torso, Arms, Legs, Hands, Feet, etc.)
- Style: (Realistic, Stylized, Fantasy, Sci-Fi)

**IF Utilities:**
- Compatibility: (Which software or models it is designed for)
- Problems Solved: (What specific issues or needs does this asset address?)

**IF MATERIALS or FX:**
- Type: (Metal, Wood, Skin, Fire, Smoke, Magic)
- Era/Setting: (Modern, Fantasy, Sci-Fi)
- Usage: (Texture, Overlay, Lighting)
- Opacity: (Transparent, Translucent, Opaque, etc.)
- Intensity: (Faint, Bright, Blinding, Glowing, etc.)

**IF BUNDLE/COLLECTION:**
- Contains: (List all items included in this pack)
- Theme: (e.s., Medieval, Cyberpunk)
- Primary Use: (e.s., Scene building, Character dressing)

### STEP 3: VISUAL ANALYSIS & RAG ENRICHMENT
This is the most important step for searchability.
1. **Product Focus**: Use the description and product name to determine the nature of the product. Ignore background details in the images that are unrelated to the core product.
2. **Visual_Summary**: Describe exactly what is visible in the images (e.g., "A weathered iron helmet with a red plume"). Use descriptive, evocative language.
3. **Search_Keywords**: Generate a comma-separated list of highly specific keywords. Include synonyms, related era terms, and material names (e.s., "medieval", "knight", "steel", "battle-worn").

### OUTPUT FORMAT
Return the result as a clean JSON object. Do not use markdown code blocks. 
The JSON must include all extracted attributes AND the 'Visual_Summary' and 'Search_Keywords'.


WEB DESCRIPTION CONTEXT:
    {web_text}
"""

# Map step for large galleries: one vision call per batch, extraction only.
# The final collation reuses PROMPT_TEMPLATE (text-only) with the batch
# descriptions appended to the web description context.
BATCH_DESCRIBE_PROMPT = """
You are helping catalog a 3D product asset. These are gallery images (batch {batch} of {total}) for the product "{product_name}".

WEB DESCRIPTION CONTEXT:
    {web_text}

Describe ONLY what is visible in these images, focused on the product itself (ignore unrelated background details):
- Which product pieces/parts are shown
- Materials, colors, textures and construction details
- Notable features or variants implied by the renders, and any text/labels visible

Be factual and concise (3-8 sentences). Do NOT classify the product; just report what you see.
"""


def generate_metadata(client, model, image_payloads, web_text):
    """Ask the vision LLM for product metadata JSON. Returns raw text or None."""
    prompt = PROMPT_TEMPLATE.format(web_text=web_text)
    content_list = [{"type": "text", "text": prompt}]
    if image_payloads:
        for img in image_payloads:
            content_list.append({"type": "image_url", "image_url": {"url": img}})

    try:
        response = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": content_list}],
        )
        return (response.choices[0].message.content or "").strip() or None
    except Exception as e:
        logger.error(f"LLM Error: {str(e)}")
        return None


def describe_image_batches(client, model, payloads, web_text, product_name, batch_size):
    """Map step for large galleries: one vision call per image batch.

    Returns a list of descriptions aligned with the batches; an entry is None
    if that batch failed both attempts (the caller degrades gracefully).
    """
    batches = [payloads[i : i + batch_size] for i in range(0, len(payloads), batch_size)]
    notes = []
    for idx, batch in enumerate(batches, 1):
        prompt = BATCH_DESCRIBE_PROMPT.format(
            batch=idx, total=len(batches), product_name=product_name, web_text=web_text
        )
        content_list = [{"type": "text", "text": prompt}]
        content_list += [{"type": "image_url", "image_url": {"url": u}} for u in batch]
        desc = None
        for attempt in (1, 2):
            try:
                response = client.chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": content_list}],
                )
                desc = (response.choices[0].message.content or "").strip() or None
                break
            except Exception as e:
                logger.error(f"Batch {idx}/{len(batches)} attempt {attempt} failed: {str(e)}")
        if desc is None:
            logger.warning(f"> Batch {idx}/{len(batches)} unavailable; continuing without it.")
        else:
            logger.info(f"> Batch {idx}/{len(batches)} described ({len(desc)} chars).")
        notes.append(desc)
    return notes


# --------------------------------------------------------------------------- #
# Offline galleries (manual material for delisted / unscrapeable products)
# --------------------------------------------------------------------------- #

def offline_gallery_dir(cfg, filename):
    """Return the offline gallery folder for this file's stem, or None.

    Convention: <offline_gallery_dir>/<filename-without-extension>/ containing
    any number of images and an optional description.txt. When present, the
    file is processed fully offline (no network) so delisted products whose
    store pages redirect to the vendor homepage can still be cataloged.
    """
    base = cfg.get("offline_gallery_dir") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "manual_galleries"
    )
    path = os.path.join(base, os.path.splitext(filename)[0])
    if not os.path.isdir(path):
        return None
    has_images = any(f.lower().endswith(IMAGE_EXTS) for f in os.listdir(path))
    has_desc = os.path.isfile(os.path.join(path, "description.txt"))
    return path if (has_images or has_desc) else None


def load_offline_gallery(path):
    """Read an offline gallery folder. Returns (web_text, [image paths])."""
    desc_path = os.path.join(path, "description.txt")
    web_text = ""
    if os.path.isfile(desc_path):
        with open(desc_path, encoding="utf-8") as f:
            web_text = f.read().strip()
    images = sorted(
        os.path.join(path, f) for f in os.listdir(path)
        if f.lower().endswith(IMAGE_EXTS) and os.path.isfile(os.path.join(path, f))
    )
    return web_text, images


# --------------------------------------------------------------------------- #
# Per-item pipeline: scrape -> images -> LLM -> normalize -> upsert
# --------------------------------------------------------------------------- #

def process_file(conn, cfg, client, model, filename, exc=None):
    """Scrape + describe one product and upsert it into the DB.

    Returns None on success, or a failure reason code (REASON_*) otherwise.
    `exc` is an optional exceptions-table row for this file; its vendor/sku
    overrides take precedence over the filename parsing.
    """
    vendor, sku, prod_name = parse_filename(filename)
    if exc:
        vendor = exc.get("vendor_override") or vendor
        sku = exc.get("sku_override") or sku
    if not vendor or not sku:
        logger.info(f"  > FAILED {filename}: cannot parse vendor/SKU from filename (no override set)")
        return REASON_UNPARSEABLE
    if not str(sku).isdigit():
        # Both vendors use numeric SKUs; anything else is a bad filename/override.
        logger.info(f"  > FAILED {filename}: SKU '{sku}' is not numeric (unparseable)")
        return REASON_UNPARSEABLE
    if not prod_name:
        prod_name = os.path.splitext(filename)[0].replace("_", " ")

    max_images = cfg.get("max_images_per_call", DEFAULT_MAX_IMAGES_PER_CALL)
    batch_size = cfg.get("image_batch_size", DEFAULT_IMAGE_BATCH_SIZE)
    img_max_dim = cfg.get("image_max_dim", DEFAULT_IMAGE_MAX_DIM)
    img_quality = cfg.get("image_jpeg_quality", DEFAULT_IMAGE_JPEG_QUALITY)

    # 1. Web data (description + gallery image URLs) — unless an offline gallery
    #    folder exists for this file, in which case we skip the network entirely
    #    (delisted products redirect to the vendor homepage and can't be scraped).
    remote_image_urls = None
    offline_images = []
    og_dir = offline_gallery_dir(cfg, filename)
    if og_dir:
        web_desc, offline_images = load_offline_gallery(og_dir)
        logger.info(
            f"  > Offline gallery in use ({len(offline_images)} image(s)); skipping web scrape."
        )
    else:
        web_desc, remote_image_urls = scrape_description(vendor, sku, prod_name)
        if web_desc == "SCRAPE_FAILED":
            logger.info(f"  > FAILED {filename}: web scrape failed (item may not exist)")
            return REASON_WEB
    web_desc = (web_desc or "").strip()

    # 2. Prepare image payloads: offline gallery, else vendor gallery, else local thumbnail.
    #    Every image is validated + downscaled so corrupt/huge files can't break the LLM call.
    if offline_images:
        payloads = [
            p for p in (
                encode_image(pth, max_dim=img_max_dim, quality=img_quality)
                for pth in offline_images
            )
            if p
        ]
    else:
        payloads = (
            process_image_list(remote_image_urls, max_dim=img_max_dim, quality=img_quality)
            if remote_image_urls else []
        )
        if not payloads and cfg.get("thumbnail_dir"):
            img_path = os.path.join(cfg["thumbnail_dir"], filename)
            if os.path.exists(img_path) and os.path.getsize(img_path) > 0:
                logger.info("  > Encoding local image fallback...")
                uri = encode_image(img_path, max_dim=img_max_dim, quality=img_quality)
                if uri:
                    payloads = [uri]

    # 3. Generate metadata with the vision LLM (text-only if no images survived).
    #    Galleries above max_images are processed map-reduce style: one vision call
    #    per batch describes its images, then a final text-only call collates all
    #    descriptions into the metadata JSON.
    if len(payloads) <= max_images:
        if payloads:
            logger.info(f"  > Generating metadata with {len(payloads)} image(s)...")
        else:
            logger.info("  > No image available. Generating text-only metadata.")
        raw = generate_metadata(client, model, payloads or None, web_desc)
    else:
        logger.info(
            f"  > {len(payloads)} images exceeds limit ({max_images}); "
            f"running batched vision passes (batch size {batch_size})..."
        )
        notes = describe_image_batches(client, model, payloads, web_desc, prod_name, batch_size)
        enriched = web_desc
        if any(notes):
            parts = []
            for i, note in enumerate(notes, 1):
                parts.append(f"[Batch {i}] {note}" if note else f"[Batch {i}] (unavailable - vision pass failed)")
            enriched += (
                "\n\n--- GALLERY IMAGE BATCH DESCRIPTIONS ---\n"
                "No images are attached to this request; the descriptions below ARE your view of the product gallery. "
                "Use them for Visual_Summary and any image-derived attributes.\n" + "\n".join(parts)
            )
        raw = generate_metadata(client, model, None, enriched)
    if raw is None:
        logger.info(f"  > FAILED {filename}: LLM call failed")
        return REASON_LLM_CALL

    meta = extract_json(raw)
    if not isinstance(meta, dict):
        logger.info(f"  > FAILED {filename}: LLM output was not parseable JSON")
        return REASON_LLM_JSON

    # 4. Normalize (shared with the markdown importer) and upsert into the DB
    item = normalize_item(
        {
            "product_name": prod_name,
            "filename": filename,
            "vendor": vendor,
            "sku": sku,
            "description": web_desc.strip(),
            "meta": meta,
        },
        source_file="scraper",
        thumbnail_dir=cfg["thumbnail_dir"],
    )
    item["metadata_model"] = model
    upsert_item(conn, item)
    conn.commit()  # durable progress: safe to interrupt / crash mid-run

    logger.info(f"  > Done. ({item['classification']})")
    return None


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def run_report(config_path, status=None, reason=None):
    """Print the exception backlog grouped by failure reason. Returns exit code."""
    cfg = load_config(config_path)
    conn = get_conn(cfg["db_path"])
    sql, params = "SELECT * FROM exceptions", []
    st = (status or "unresolved").strip().lower()
    if st != "any":
        if st not in ("unresolved", "skip", "resolved"):
            logger.error(f"Unknown --status '{status}' (use unresolved/skip/resolved/any).")
            conn.close()
            return 2
        sql += " WHERE status = ?"
        params.append(st)
    if reason:
        sql += ((" AND " if st != "any" else " WHERE ") + "failure_reason = ?")
        params.append(reason)
    sql += " ORDER BY failure_reason, filename"
    rows = conn.execute(sql, params).fetchall()
    conn.close()

    logger.info(f"Exception backlog (status={st}" + (f", reason={reason})" if reason else ")"))
    if not rows:
        logger.info("  (empty)")
        return 0
    by_reason = {}
    for r in rows:
        by_reason.setdefault(r["failure_reason"] or "(none)", []).append(r)
    for key, items_ in sorted(by_reason.items(), key=lambda kv: -len(kv[1])):
        logger.info(f"\n[{key}] x{len(items_)}")
        for r in items_:
            extra = []
            if r["vendor_override"] or r["sku_override"]:
                extra.append(f"override {r['vendor_override']}/{r['sku_override']}")
            if r["linked_to"]:
                extra.append(f"linked to {r['linked_to']}")
            if r["note"]:
                extra.append(r["note"])
            logger.info(f"  {r['filename']}" + (f"   ({'; '.join(extra)})" if extra else ""))
    logger.info(f"\nTotal: {len(rows)} item(s)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="daz-catalog-mcp Phase 3 re-scrape tool")
    ap.add_argument("--config", default="config.json", help="path to config.json")
    ap.add_argument("--model", default=None,
                    help="LM Studio model id (overrides config \"model_name\")")
    ap.add_argument("--url", default=None,
                    help=f"OpenAI-compatible API base URL (default {DEFAULT_LM_STUDIO_URL})")
    ap.add_argument("--force", action="store_true",
                    help="reprocess files even if they are already in the DB")
    ap.add_argument("--only", nargs="+", metavar="FILE", default=None,
                    help="process only these thumbnail filenames (bypasses skip logic)")
    ap.add_argument("--retry-log", dest="retry_log", default=None, metavar="PATH",
                    help="parse a previous run's log and retry its FAILED items")
    ap.add_argument("--limit", type=int, default=None,
                    help="stop after N processed items (for test runs)")
    ap.add_argument("--report", action="store_true",
                    help="list the exception backlog and exit (no scraping)")
    ap.add_argument("--status", default=None, metavar="STATUS",
                    help="with --report: unresolved (default) / skip / resolved / any")
    ap.add_argument("--reason", default=None, metavar="REASON",
                    help="with --report: filter by failure_reason code")
    args = ap.parse_args(argv)

    if args.only and args.retry_log:
        logger.error("Use either --only or --retry-log, not both.")
        return 2

    if args.report:
        return run_report(args.config, args.status, args.reason)

    cfg = load_config(args.config)
    model = args.model or cfg.get("model_name")
    if not model:
        logger.error('No model set. Pass --model <id> or set "model_name" in config.json.')
        return 2
    url = args.url or cfg.get("lm_studio_url", DEFAULT_LM_STUDIO_URL)

    if not cfg.get("thumbnail_dir"):
        logger.error("config.json has no thumbnail_dir; nothing to scan.")
        return 2

    # Determine which files to process.
    only = None
    if args.retry_log:
        only = extract_failed_filenames(args.retry_log)
        logger.info(f"Retry mode: {len(only)} failed item(s) found in {args.retry_log}")
        if not only:
            return 0
    elif args.only:
        only = args.only

    images = only or [f for f in os.listdir(cfg["thumbnail_dir"]) if f.lower().endswith(IMAGE_EXTS)]

    conn = get_conn(cfg["db_path"])
    existing = {r[0] for r in conn.execute("SELECT filename FROM items")}
    exceptions = load_exceptions(conn)
    client = OpenAI(base_url=url, api_key="lm-studio")

    mode = "FORCE (reprocess all)" if args.force else ("explicit list" if only else "incremental (skip existing)")
    logger.info(f"Model: {model}")
    logger.info(f"API:   {url}")
    logger.info(f"DB:    {cfg['db_path']} ({len(existing)} rows)")
    logger.info(f"Mode:  {mode} - {len(images)} candidate file(s)\n")

    ok = failed = skipped = processed = 0
    for filename in images:
        if not only and not args.force and filename in existing:
            logger.info(f"--- Skipping {filename} (already in DB) ---")
            skipped += 1
            continue

        exc = exceptions.get(filename)
        if not args.only and exc and exc["status"] == "skip":
            logger.info(f"--- Skipping {filename} (marked 'skip' in exceptions table) ---")
            skipped += 1
            continue

        delay = random.uniform(0.5, 2.0)
        time.sleep(delay)

        logger.info(f"--- Processing {filename} ---")
        try:
            reason = process_file(conn, cfg, client, model, filename, exc)
        except Exception as e:
            # Never let one bad file kill the batch: record it and move on.
            logger.exception(f"Unexpected error processing {filename}: {type(e).__name__}: {e}")
            reason = REASON_PROCESSING
        if reason is None:
            ok += 1
            if exc is not None:
                set_exception(conn, filename, status="resolved")
                conn.commit()
        else:
            failed += 1
            record_failure(conn, filename, reason)
            conn.commit()
        processed += 1

        if args.limit and processed >= args.limit:
            logger.info(f"--limit {args.limit} reached; stopping.")
            break
        if processed % 100 == 0:
            logger.info("  > Taking a long 'human' break (15s)...")
            time.sleep(15)

    conn.close()
    logger.info(f"\nScrape complete: {ok} upserted, {failed} failed, {skipped} skipped.")
    if failed:
        logger.info(f"Re-run with --retry-log {LOG_FILE} to retry the failures.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
