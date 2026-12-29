import io
import os
import shutil
import subprocess
import tempfile
from typing import Any, Iterable, Optional

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import pypdfium2 as pdfium
except ImportError:
    pdfium = None

try:
    import pytesseract
except ImportError:
    pytesseract = None

_rapidocr_import_error: Optional[str] = None
try:
    from rapidocr_onnxruntime import RapidOCR as _RapidOCRClass
except Exception as _e1:
    try:
        from rapidocr import RapidOCR as _RapidOCRClass
    except Exception as _e2:
        _RapidOCRClass = None
        _rapidocr_import_error = f"{_e1} / {_e2}"

from .image_utils import prepare_ocr_image

_rapidocr_engine: Any = None


def is_tesseract_installed() -> bool:
    """Check if the tesseract CLI binary is available on the system."""
    return shutil.which("tesseract") is not None


def is_rapidocr_installed() -> bool:
    """Check if RapidOCR is importable."""
    return _RapidOCRClass is not None


def _get_rapidocr_engine() -> Any:
    """Lazily initialize and cache the RapidOCR ONNX engine."""
    global _rapidocr_engine
    if _rapidocr_engine is not None:
        return _rapidocr_engine
    if _RapidOCRClass is None:
        return None
    # Explicit thread counts prevent ONNX Runtime from calling pthread_setaffinity_np
    # on cores outside Docker's cpuset (which spams error code 22 in containers).
    threads = max(1, min(4, os.cpu_count() or 2))
    try:
        _rapidocr_engine = _RapidOCRClass(
            intra_op_num_threads=threads,
            inter_op_num_threads=1,
        )
    except TypeError:
        _rapidocr_engine = _RapidOCRClass()
    return _rapidocr_engine


def order_ocr_lines(
    detections: Iterable[tuple[Any, str] | tuple[Any, str, float]],
    min_confidence: float = 0.2,
) -> str:
    """
    Reconstruct receipt lines from OCR bounding boxes with tilt compensation.

    Receipt OCR often splits the left item-name column from the right price
    column into separate detections, and a slight camera tilt can shift the
    price column vertically by almost a full line height. This estimates the
    median horizontal line slope and groups detections at the same tilted level
    into a single row, ordered left-to-right.
    """
    parsed: list[dict[str, float | str]] = []
    slopes: list[float] = []

    for item in detections:
        if len(item) < 2:
            continue
        box = item[0]
        raw_text = item[1]
        score = float(item[2]) if len(item) >= 3 and item[2] is not None else 1.0

        text = str(raw_text).strip() if raw_text is not None else ""
        if not text or score < min_confidence:
            continue

        try:
            pts = [(float(p[0]), float(p[1])) for p in box]
        except Exception:
            continue
        if len(pts) < 4:
            continue

        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        left, right = min(xs), max(xs)
        top, bottom = min(ys), max(ys)
        height = max(1.0, bottom - top)
        center_x = (left + right) / 2.0
        center_y = (top + bottom) / 2.0

        # Estimate tilt from top edge (p0 -> p1) of reasonably wide lines
        dx = pts[1][0] - pts[0][0]
        if len(text) >= 5 and dx >= 40.0:
            s = (pts[1][1] - pts[0][1]) / dx
            if abs(s) < 0.25:
                slopes.append(s)

        parsed.append(
            {
                "text": text,
                "left": left,
                "center_x": center_x,
                "center_y": center_y,
                "height": height,
            }
        )

    if not parsed:
        return ""

    slopes.sort()
    slope = slopes[len(slopes) // 2] if len(slopes) >= 3 else 0.0

    for entry in parsed:
        entry["level"] = float(entry["center_y"]) - float(entry["center_x"]) * slope

    parsed.sort(key=lambda e: float(e["level"]))

    rows: list[list[dict[str, float | str]]] = []
    for entry in parsed:
        if not rows:
            rows.append([entry])
            continue
        first = rows[-1][0]
        threshold = min(float(first["height"]), float(entry["height"])) * 0.55
        if abs(float(first["level"]) - float(entry["level"])) > threshold:
            rows.append([entry])
        else:
            rows[-1].append(entry)

    lines = [
        " ".join(str(e["text"]) for e in sorted(row, key=lambda e: float(e["left"])))
        for row in rows
    ]
    return "\n".join(lines).strip()


def _extract_rapidocr_detections(raw_output: Any) -> list[tuple[Any, str, float]]:
    """
    Normalize outputs from both `rapidocr-onnxruntime` and `rapidocr` v2/v3.
    - rapidocr-onnxruntime returns `(result, elapse)` where `result` is `[[box, text, score], ...]`.
    - rapidocr v2/v3 returns an object with `.boxes`, `.txts`, `.scores`.
    """
    if raw_output is None:
        return []

    # rapidocr v2/v3 RapidOCROutput object
    if hasattr(raw_output, "boxes") and hasattr(raw_output, "txts"):
        boxes = raw_output.boxes
        txts = raw_output.txts
        scores = getattr(raw_output, "scores", None)
        if boxes is None or txts is None:
            return []
        detections: list[tuple[Any, str, float]] = []
        for idx, (box, txt) in enumerate(zip(boxes, txts)):
            score = float(scores[idx]) if scores is not None and idx < len(scores) else 1.0
            detections.append((box, str(txt), score))
        return detections

    # rapidocr-onnxruntime tuple `(result, elapse)`
    result = raw_output[0] if isinstance(raw_output, tuple) and len(raw_output) >= 1 else raw_output
    if not result:
        return []

    detections = []
    for entry in result:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            box = entry[0]
            txt = str(entry[1])
            score = float(entry[2]) if len(entry) >= 3 and entry[2] is not None else 1.0
            detections.append((box, txt, score))
    return detections


def perform_rapidocr(image) -> Optional[str]:
    """
    Run local RapidOCR (PP-OCR via ONNX Runtime) on a PIL Image and rejoin
    split item/price columns using tilt-aware row ordering.
    """
    if image is None:
        return None

    engine = _get_rapidocr_engine()
    if engine is None:
        if _rapidocr_import_error:
            print(f"RapidOCR is unavailable: {_rapidocr_import_error}")
        return None

    try:
        # Encode as lossless PNG bytes so RapidOCR/OpenCV decodes exact RGB->BGR channels
        buf = io.BytesIO()
        img_rgb = image.convert("RGB") if getattr(image, "mode", None) != "RGB" else image
        img_rgb.save(buf, format="PNG")
        raw_output = engine(buf.getvalue())
        detections = _extract_rapidocr_detections(raw_output)
        if not detections:
            return None
        ordered = order_ocr_lines(detections)
        return ordered or None
    except Exception as e:
        print(f"RapidOCR error: {e}")
        return None


def extract_digital_text_from_pdf(pdf_bytes: bytes) -> Optional[str]:
    """
    Extract digital / embedded text directly from a PDF without OCR if available.
    Returns combined text string if sufficient text is found, else None.
    """
    if pdfium is None or not pdf_bytes:
        return None

    try:
        pdf_idx = pdf_bytes[:1024].find(b"%PDF-")
        clean_bytes = pdf_bytes[pdf_idx:] if pdf_idx > 0 else pdf_bytes
        doc = pdfium.PdfDocument(clean_bytes)

        pages_text = []
        for page in doc:
            textpage = page.get_textpage()
            txt = textpage.get_text_range()
            if txt and txt.strip():
                pages_text.append(txt.strip())

        combined = "\n\n".join(pages_text).strip()
        # If we got at least 40 characters of digital text, use it
        if len(combined) >= 40:
            print(f"Extracted {len(combined)} characters of digital text directly from PDF.")
            return combined
    except Exception as e:
        print(f"Note: Could not extract digital text from PDF: {e}")

    return None


def perform_tesseract_ocr(
    image,
    language: str = "eng+deu",
) -> Optional[str]:
    """
    Run Tesseract OCR on a PIL Image.
    Prefers pytesseract if installed, otherwise calls tesseract CLI directly.
    """
    if image is None:
        return None

    # 1. Try pytesseract if available
    if pytesseract is not None:
        try:
            text = pytesseract.image_to_string(image, lang=language)
            cleaned = text.strip() if text else ""
            if cleaned:
                return cleaned
        except Exception as e:
            print(f"pytesseract error: {e}")
            # If language not found (e.g. deu missing), fallback to eng
            if "deu" in language:
                try:
                    text = pytesseract.image_to_string(image, lang="eng")
                    if text and text.strip():
                        return text.strip()
                except Exception:
                    pass

    # 2. Fallback: invoke tesseract CLI directly via subprocess
    tess_bin = shutil.which("tesseract")
    if tess_bin:
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                image.save(tmp.name, format="PNG")
                tmp_path = tmp.name

            # Try requested language first
            cmd = [tess_bin, tmp_path, "stdout", "-l", language]
            res = subprocess.run(
                cmd, capture_output=True, text=True, timeout=60
            )

            # If failed because language pack is missing, retry with 'eng'
            if res.returncode != 0 and "deu" in language:
                cmd = [tess_bin, tmp_path, "stdout", "-l", "eng"]
                res = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=60
                )

            if res.returncode == 0:
                out = res.stdout.strip()
                if out:
                    return out
            else:
                print(f"Tesseract CLI returned error {res.returncode}: {res.stderr[:200]}")
        except Exception as e:
            print(f"Tesseract CLI execution error: {e}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    return None


def run_local_ocr(
    image,
    raw_bytes: Optional[bytes] = None,
    is_pdf: bool = False,
    language: str = "eng+deu",
    engine: str = "rapidocr",
    filename: Optional[str] = None,
) -> Optional[str]:
    """
    Main entry point for local text extraction.
    1. If PDF: tries direct digital text extraction first.
    2. Decodes full-resolution (up to 3200px) EXIF-corrected image from raw_bytes when available.
    3. Runs the selected OCR engine (`rapidocr` by default, with automatic fallback to `tesseract`).
    Returns cleaned text string or None if OCR is unavailable/empty.
    """
    # Step 1: Check for digital PDF text
    if is_pdf and raw_bytes:
        digital_text = extract_digital_text_from_pdf(raw_bytes)
        if digital_text:
            return digital_text

    # Step 2: Prepare high-resolution, EXIF-corrected image for OCR
    ocr_image = image
    if raw_bytes:
        try:
            ocr_image = prepare_ocr_image(raw_bytes, filename=filename)
        except Exception as e:
            print(f"Note: Could not decode high-res OCR image, using preview image: {e}")
            ocr_image = image

    # Step 3: Dispatch to requested OCR engine
    selected = (engine or "rapidocr").lower().strip()
    if selected in ("rapidocr", "rapid", "onnx", "auto"):
        text = perform_rapidocr(ocr_image)
        if text:
            return text
        if is_tesseract_installed():
            print("RapidOCR unavailable or returned no text; falling back to Tesseract.")
            return perform_tesseract_ocr(ocr_image, language=language)
        return None

    # Explicit tesseract requested: fall back to RapidOCR if tesseract binary is absent
    if not is_tesseract_installed() and is_rapidocr_installed():
        print("Tesseract is not installed in this image; falling back to RapidOCR.")
        return perform_rapidocr(ocr_image)

    return perform_tesseract_ocr(ocr_image, language=language)
