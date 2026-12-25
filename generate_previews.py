import base64
import json
import os
from pathlib import Path
from typing import List

import pypdfium2 as pdfium
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from PIL import Image

# --- Configuration ---
CATALOG_PATH = Path("catalog.json")
PREVIEWS_DIR = Path("assets/previews")
CDN_BASE = "https://cdn.jsdelivr.net/gh/doubtsolved/mulberry-catalog@main"

# Set your AES-256 key via environment variable (hex or base64)
# Example: export MULBERRY_AES_KEY="your_64_char_hex_key"
AES_KEY_ENV = os.environ.get("MULBERRY_AES_KEY", "")
NONCE_LENGTH = 12  # Standard 12-byte GCM nonce; adjust if your format uses a header

# Rendering / compression settings (~60–120 KB per page)
RENDER_SCALE = 1.5
MAX_WIDTH = 900
WEBP_QUALITY = 75
REQUEST_TIMEOUT = 120


def load_aes_key(raw_key: str) -> bytes:
    raw_key = raw_key.strip()
    if not raw_key:
        raise ValueError("MULBERRY_AES_KEY environment variable is not set.")
    # Supports 64-char hex or base64-encoded 32-byte key
    if len(raw_key) == 64:
        return bytes.fromhex(raw_key)
    key = base64.b64decode(raw_key)
    if len(key) != 32:
        raise ValueError(f"Expected 32-byte AES-256 key, got {len(key)} bytes.")
    return key


def decrypt_aes_gcm(blob: bytes, key: bytes) -> bytes:
    """
    Standard packed format: [12-byte nonce][ciphertext + 16-byte GCM tag]
    Adjust slice offsets here if your portal prepends a custom magic header.
    """
    nonce = blob[:NONCE_LENGTH]
    ciphertext_with_tag = blob[NONCE_LENGTH:]
    return AESGCM(key).decrypt(nonce, ciphertext_with_tag, None)


def pick_preview_indices(total_pages: int) -> List[int]:
    """Return sorted, unique 0-based indices for first 3 + middle 2 pages."""
    if total_pages <= 5:
        return list(range(total_pages))
    first_three = [0, 1, 2]
    mid = total_pages // 2
    mid_two = [mid - 1, mid]
    return sorted(set(first_three + mid_two))


def render_previews(pdf_bytes: bytes, book_id: str) -> tuple[list[str], list[int]]:
    out_dir = PREVIEWS_DIR / book_id
    out_dir.mkdir(parents=True, exist_ok=True)

    pdf = pdfium.PdfDocument(pdf_bytes)
    try:
        total_pages = len(pdf)
        indices = pick_preview_indices(total_pages)

        urls: list[str] = []
        page_numbers: list[int] = []

        for idx in indices:
            page = pdf[idx]
            try:
                bitmap = page.render(scale=RENDER_SCALE)
                img = bitmap.to_pil()
                if img.mode != "RGB":
                    img = img.convert("RGB")
                if img.width > MAX_WIDTH:
                    new_h = int(img.height * (MAX_WIDTH / img.width))
                    img = img.resize((MAX_WIDTH, new_h), Image.Resampling.LANCZOS)

                filename = f"p{idx + 1}.webp"
                img.save(out_dir / filename, "WEBP", quality=WEBP_QUALITY, method=6)
                urls.append(f"{CDN_BASE}/assets/previews/{book_id}/{filename}")
                page_numbers.append(idx + 1)
            finally:
                page.close()

        return urls, page_numbers
    finally:
        pdf.close()


def save_catalog(data: dict) -> None:
    tmp_path = CATALOG_PATH.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    tmp_path.replace(CATALOG_PATH)


def main() -> None:
    aes_key = load_aes_key(AES_KEY_ENV)
    with CATALOG_PATH.open("r", encoding="utf-8") as f:
        catalog = json.load(f)

    books = catalog.get("books", [])
    total = len(books)
    session = requests.Session()

    for i, book in enumerate(books, start=1):
        book_id = book["id"]
        if book.get("previewUrls"):
            print(f"[{i}/{total}] SKIP {book_id} (already has previews)")
            continue

        mirrors = book.get("download", {}).get("mirrors", [])
        if not mirrors:
            print(f"[{i}/{total}] SKIP {book_id} (no mirror URL)")
            continue

        mirror = mirrors[0]
        url = mirror.get("url")
        if not url:
            print(f"[{i}/{total}] SKIP {book_id} (empty URL)")
            continue

        print(f"[{i}/{total}] Downloading {book_id} ...")
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            payload = resp.content

            if mirror.get("isEncrypted", False):
                pdf_bytes = decrypt_aes_gcm(payload, aes_key)
            else:
                pdf_bytes = payload

            preview_urls, preview_pages = render_previews(pdf_bytes, book_id)
            book["previewUrls"] = preview_urls
            book["previewPages"] = preview_pages
            save_catalog(catalog)
            print(f"    OK -> {len(preview_urls)} previews (pages {preview_pages})")

        except Exception as exc:
            print(f"    ERROR {book_id}: {exc}")

    print("Done.")


if __name__ == "__main__":
    main()