import base64
import io
import os
import re
import textwrap

try:
    from fastapi import UploadFile
except ImportError:
    UploadFile = object
from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    import pypdfium2 as pdfium
except ImportError:
    pdfium = None


def sanitize_filename(name: str) -> str:
    """Make a string safe to use as an attachment filename."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")
    return name[:50] or "receipt"


def detect_file_extension(
    filename: str | None = None, file_bytes: bytes | None = None
) -> str:
    """Detect file extension (.pdf, .png, .jpg, .webp, etc.) from magic bytes or filename."""
    if file_bytes:
        # Check PDF signature anywhere in the first 1024 bytes (ISO 32000-1)
        if file_bytes[:1024].find(b"%PDF-") != -1:
            return ".pdf"
        if file_bytes[:8] == b"\x89PNG\r\n\x1a\n":
            return ".png"
        if file_bytes[:3] == b"\xff\xd8\xff":
            return ".jpg"
        if file_bytes[:4] == b"RIFF" and len(file_bytes) >= 12 and file_bytes[8:12] == b"WEBP":
            return ".webp"
        if file_bytes[:4] in (b"GIF87a", b"GIF89a"):
            return ".gif"

    if filename and "." in filename:
        ext = os.path.splitext(filename)[1].lower()
        if ext in [".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff"]:
            return ".jpg" if ext == ".jpeg" else ext

    return ".jpg"


def build_attachment_filename(
    store_name: str,
    date_str: str,
    original_filename: str | None = None,
    file_bytes: bytes | None = None,
) -> str:
    """Build a sanitized attachment filename preserving the original extension (.pdf, .png, .jpg, etc.)."""
    clean_store = sanitize_filename(store_name)
    clean_date = sanitize_filename(date_str)
    ext = detect_file_extension(original_filename, file_bytes)
    return f"receipt_{clean_store}_{clean_date}{ext}"


async def process_image(
    file: UploadFile | bytes,
    max_size: tuple[int, int] = (1280, 1600),
    filename: str | None = None,
):
    """
    Process an uploaded image or PDF by converting/resizing it and compressing to JPEG.

    Args:
        file: The uploaded file or raw image/PDF bytes
        max_size: Maximum dimensions (width, height) for the resized image
        filename: Optional filename to assist in format detection

    Returns:
        A tuple containing (PIL.Image, resized_jpeg_bytes)
    """
    # Read the uploaded file or use bytes directly
    if isinstance(file, bytes):
        contents = file
        fname = filename or ""
    else:
        contents = await file.read()
        fname = filename or getattr(file, "filename", "") or ""

    # Check if the content is a PDF:
    # 1. Signature anywhere in the first 1024 bytes (per PDF spec ISO 32000-1)
    # 2. Or filename ending in .pdf
    # 3. Or content_type header 'application/pdf'
    pdf_idx = contents[:1024].find(b"%PDF-")
    is_pdf = (
        pdf_idx != -1
        or fname.lower().endswith(".pdf")
        or (hasattr(file, "content_type") and getattr(file, "content_type", "") == "application/pdf")
    )

    if is_pdf:
        if pdfium is None:
            raise RuntimeError(
                "PDF receipt uploaded, but 'pypdfium2' is not installed in the container environment. "
                "Please rebuild the container by running: docker-compose up -d --build"
            )
        # Ensure buffer begins at %PDF- marker if there was leading garbage/BOM
        pdf_data = contents[pdf_idx:] if pdf_idx > 0 else contents
        try:
            pdf = pdfium.PdfDocument(pdf_data)
        except Exception as e:
            raise ValueError(f"Failed to open PDF document: {e}") from e

        if len(pdf) == 0:
            raise ValueError("The uploaded PDF contains no pages.")

        if len(pdf) == 1:
            img = pdf[0].render(scale=2).to_pil()
        else:
            # Multi-page PDF: render up to 3 pages and stitch vertically
            max_pages = min(len(pdf), 3)
            rendered = [pdf[i].render(scale=2).to_pil() for i in range(max_pages)]
            total_w = max(p.width for p in rendered)
            total_h = sum(p.height for p in rendered)
            stitched = Image.new("RGB", (total_w, total_h), (255, 255, 255))
            y = 0
            for p in rendered:
                stitched.paste(p, (0, y))
                y += p.height
            img = stitched
    else:
        # Open the image using PIL
        try:
            img = Image.open(io.BytesIO(contents))
            img = ImageOps.exif_transpose(img)
        except Exception as e:
            raise ValueError(
                f"Could not identify image or document format for '{fname or 'receipt'}'. "
                "Please ensure you are uploading a valid image (JPEG, PNG, WebP) or PDF receipt."
            ) from e

    # Convert to RGB if necessary (in case of RGBA or other formats)
    if img.mode != "RGB":
        img = img.convert("RGB")

    # Resize the image while maintaining aspect ratio
    img.thumbnail(max_size, Image.LANCZOS)

    # Re-encode the resized image so callers get a small JPEG payload
    # instead of the original, potentially multi-MB upload
    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=85)

    return img, buffer.getvalue()


def prepare_ocr_image(
    raw_bytes: bytes,
    filename: str | None = None,
    max_dimension: int = 3200,
) -> Image.Image:
    """
    Decode raw image or PDF bytes at high resolution for local OCR.

    Unlike `process_image` (which downscales to a small preview/vision JPEG),
    this preserves up to `max_dimension` px on the longest side and applies
    EXIF orientation transposition so rotated phone photos are read upright.
    """
    fname = filename or ""
    pdf_idx = raw_bytes[:1024].find(b"%PDF-")
    is_pdf = pdf_idx != -1 or fname.lower().endswith(".pdf")

    if is_pdf:
        if pdfium is None:
            raise RuntimeError("pypdfium2 is required to render PDF receipts for OCR.")
        pdf_data = raw_bytes[pdf_idx:] if pdf_idx > 0 else raw_bytes
        pdf = pdfium.PdfDocument(pdf_data)
        if len(pdf) == 0:
            raise ValueError("The uploaded PDF contains no pages.")

        max_pages = min(len(pdf), 3)
        rendered = []
        for i in range(max_pages):
            page = pdf[i]
            longest = max(page.get_width(), page.get_height(), 1)
            scale = min(3.0, max_dimension / longest)
            rendered.append(page.render(scale=scale).to_pil())

        if len(rendered) == 1:
            img = rendered[0]
        else:
            total_w = max(p.width for p in rendered)
            total_h = sum(p.height for p in rendered)
            stitched = Image.new("RGB", (total_w, total_h), (255, 255, 255))
            y = 0
            for p in rendered:
                stitched.paste(p, (0, y))
                y += p.height
            img = stitched
    else:
        img = Image.open(io.BytesIO(raw_bytes))
        img = ImageOps.exif_transpose(img)

    if img.mode != "RGB":
        img = img.convert("RGB")

    longest = max(img.width, img.height)
    if longest > max_dimension:
        scale = max_dimension / longest
        new_size = (max(1, round(img.width * scale)), max(1, round(img.height * scale)))
        img = img.resize(new_size, Image.LANCZOS)

    return img


def _load_receipt_font(size: int = 18):
    """Load a crisp monospace font if available, falling back to Pillow's default font."""
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
        "/usr/share/fonts/truetype/freefont/FreeMono.ttf",
    ):
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render_receipt_text_image(ocr_text: str) -> tuple[str, str]:
    """
    Render structured receipt text (from Action, OBI, Lidl, Revolut JSON pollers)
    into a clean thermal-style receipt preview image using Pillow (no Chromium needed).

    Returns:
        (preview_jpeg_base64, attachment_png_base64)
    """
    raw_lines = (ocr_text or "").splitlines()
    wrapped: list[str] = []
    for ln in raw_lines:
        ln = ln.rstrip()
        if not ln:
            wrapped.append("")
        else:
            wrapped.extend(textwrap.wrap(ln, width=48) or [""])
    if not wrapped:
        wrapped = ["Receipt"]

    font = _load_receipt_font(size=18)
    bold_font = _load_receipt_font(size=20)

    pad_x = 28
    pad_y = 26
    line_gap = 7

    dummy = Image.new("RGB", (10, 10), "white")
    draw_m = ImageDraw.Draw(dummy)
    max_w = 460
    line_heights: list[int] = []
    for idx, line in enumerate(wrapped):
        fnt = bold_font if idx == 0 else font
        bbox = draw_m.textbbox((0, 0), line or "Ag", font=fnt)
        w = int(bbox[2] - bbox[0])
        h = max(16, int(bbox[3] - bbox[1]))
        if w > max_w:
            max_w = w
        line_heights.append(h)

    img_w = int(min(900, max_w + pad_x * 2))
    img_h = int(sum(line_heights) + line_gap * max(0, len(wrapped) - 1) + pad_y * 2 + 12)

    img = Image.new("RGB", (img_w, img_h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    # Subtle paper border
    draw.rectangle([(4, 4), (img_w - 5, img_h - 5)], outline=(215, 220, 228), width=2)

    y = pad_y
    for idx, line in enumerate(wrapped):
        fnt = bold_font if idx == 0 else font
        color = (15, 23, 42) if idx == 0 else (30, 41, 59)
        if line:
            draw.text((pad_x, int(y)), line, fill=color, font=fnt)
        y += line_heights[idx] + line_gap
        if idx == 0:
            draw.line([(pad_x, int(y - 2)), (img_w - pad_x, int(y - 2))], fill=(203, 213, 225), width=1)
            y += 6

    jpg_buf = io.BytesIO()
    img.save(jpg_buf, format="JPEG", quality=90)
    png_buf = io.BytesIO()
    img.save(png_buf, format="PNG")

    return (
        base64.b64encode(jpg_buf.getvalue()).decode("ascii"),
        base64.b64encode(png_buf.getvalue()).decode("ascii"),
    )
