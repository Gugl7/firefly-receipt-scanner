import asyncio
import io
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# Mock external dependencies if not installed in host python
for mod in ["fastapi", "google", "google.genai", "httpx"]:
    try:
        __import__(mod)
    except (ImportError, AttributeError):
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

from PIL import Image
from app.config import Settings
from app.image_utils import prepare_ocr_image, process_image
from app.models import MultiReceiptModel, ReceiptModel
from app.ocr import (
    extract_digital_text_from_pdf,
    order_ocr_lines,
    perform_rapidocr,
    perform_tesseract_ocr,
    run_local_ocr,
)
from app.receipt_processing import extract_receipt_data


def test_ocr_settings():
    print("Testing OCR Settings configuration & aliases...")
    # 1. Defaults
    s1 = Settings(
        firefly_iii_url="http://firefly.test",
        firefly_iii_token="tok",
    )
    assert s1.ocr_enabled is False
    assert s1.ocr_engine == "rapidocr"
    assert s1.ocr_language == "eng+deu"
    assert s1.llm_timeout == 180.0

    # 2. Configured via environment / constructor aliases
    s2 = Settings(
        firefly_iii_url="http://firefly.test",
        firefly_iii_token="tok",
        OCR_ENABLED=True,
        OCR_ENGINE="tesseract",
        OCR_LANGUAGE="deu",
        LLM_TIMEOUT=300,
    )
    assert s2.ocr_enabled is True
    assert s2.ocr_engine == "tesseract"
    assert s2.ocr_language == "deu"
    assert s2.llm_timeout == 300.0

    s3 = Settings(
        firefly_iii_url="http://firefly.test",
        firefly_iii_token="tok",
        LOCAL_OCR_ENABLED="true",
        LOCAL_OCR_ENGINE="rapidocr",
        TESSERACT_LANG="eng",
    )
    assert s3.ocr_enabled is True
    assert s3.ocr_engine == "rapidocr"
    assert s3.ocr_language == "eng"
    print("OCR Settings tests passed!")


def test_order_ocr_lines_tilt_rejoining():
    print("Testing order_ocr_lines with tilted receipt columns...")
    # Simulate a receipt tilted downward to the right with slope = 0.08.
    # Left column at x=50..250, right price column at x=550..650.
    # Because of the 0.08 tilt, a price at x=600 is 40px lower than an item at x=100,
    # which is larger than line height (24px) — without tilt compensation, prices would
    # drop onto the next row!
    slope = 0.08

    def tilted_box(x0: float, x1: float, y_base: float, h: float = 24.0):
        y0 = y_base + x0 * slope
        y1 = y_base + x1 * slope
        return [
            [x0, y0],
            [x1, y1],
            [x1, y1 + h],
            [x0, y0 + h],
        ]

    detections = [
        # Shuffled order to ensure sorting works
        (tilted_box(550, 650, 140), "2,49 A", 0.97),
        (tilted_box(50, 260, 100), "BIO VOLLMILCH 1L", 0.98),
        (tilted_box(50, 240, 140), "KORNSPITZ 4STK", 0.95),
        (tilted_box(550, 650, 100), "1,49 A", 0.99),
        (tilted_box(50, 220, 180), "SUMME EUR", 0.99),
        (tilted_box(550, 650, 180), "3,98", 0.99),
        # Low-confidence noise should be dropped
        (tilted_box(10, 40, 120), "~~~", 0.05),
    ]

    ordered = order_ocr_lines(detections)
    lines = ordered.splitlines()
    assert lines == [
        "BIO VOLLMILCH 1L 1,49 A",
        "KORNSPITZ 4STK 2,49 A",
        "SUMME EUR 3,98",
    ], f"Unexpected ordered lines: {lines}"
    print("order_ocr_lines tilt-rejoining tests passed!")


def test_perform_rapidocr_mock():
    print("Testing perform_rapidocr with rapidocr-onnxruntime and rapidocr v2 outputs...")
    img = Image.new("RGB", (400, 200), color="white")

    # 1. rapidocr-onnxruntime tuple format: ([[box, text, score], ...], elapse)
    onnx_result = (
        [
            [[[20, 20], [200, 20], [200, 44], [20, 44]], "BILLA PLUS", 0.99],
            [[[20, 60], [180, 60], [180, 84], [20, 84]], "SUMME", 0.98],
            [[[300, 60], [380, 60], [380, 84], [300, 84]], "12,90", 0.97],
        ],
        [0.1, 0.01, 0.05],
    )
    mock_engine = MagicMock(return_value=onnx_result)
    with patch("app.ocr._get_rapidocr_engine", return_value=mock_engine):
        text = perform_rapidocr(img)
        assert text == "BILLA PLUS\nSUMME 12,90", f"Got: {text!r}"

    # 2. rapidocr v2/v3 object format: .boxes, .txts, .scores
    v2_result = SimpleNamespace(
        boxes=[
            [[20, 20], [200, 20], [200, 44], [20, 44]],
            [[300, 20], [380, 20], [380, 44], [300, 44]],
        ],
        txts=["HOFER KG", "9,99"],
        scores=[0.99, 0.95],
    )
    mock_v2_engine = MagicMock(return_value=v2_result)
    with patch("app.ocr._get_rapidocr_engine", return_value=mock_v2_engine):
        text = perform_rapidocr(img)
        assert text == "HOFER KG 9,99", f"Got: {text!r}"

    print("perform_rapidocr mock tests passed!")


def test_exif_and_highres_ocr_image():
    print("Testing EXIF orientation fix and full-res OCR image handling...")
    # Create a landscape 300x100 image with EXIF Orientation=6 (90 deg CW -> 100x300 upright)
    base_img = Image.new("RGB", (300, 100), color="white")
    exif = base_img.getexif()
    exif[0x0112] = 6  # Orientation = Rotate 90 CW
    buf = io.BytesIO()
    base_img.save(buf, format="JPEG", exif=exif)
    rotated_bytes = buf.getvalue()

    ocr_img = prepare_ocr_image(rotated_bytes, filename="photo.jpg")
    assert ocr_img.size == (100, 300), f"Expected EXIF-transposed (100, 300), got {ocr_img.size}"

    preview_img, _ = asyncio.run(process_image(rotated_bytes, filename="photo.jpg"))
    assert preview_img.size == (100, 300), f"Expected EXIF-transposed preview (100, 300), got {preview_img.size}"

    # Tall receipt (1000 x 3000) should stay full-res for OCR, not crushed to 1600px height
    tall_img = Image.new("RGB", (1000, 3000), color="white")
    tall_buf = io.BytesIO()
    tall_img.save(tall_buf, format="JPEG")
    tall_bytes = tall_buf.getvalue()

    tall_ocr = prepare_ocr_image(tall_bytes, filename="tall.jpg")
    assert tall_ocr.size == (1000, 3000), f"Expected full-res (1000, 3000), got {tall_ocr.size}"

    # Oversized receipt (2000 x 6400) should be capped at 3200px longest side
    huge_img = Image.new("RGB", (2000, 6400), color="white")
    huge_buf = io.BytesIO()
    huge_img.save(huge_buf, format="JPEG")
    huge_ocr = prepare_ocr_image(huge_buf.getvalue(), filename="huge.jpg")
    assert huge_ocr.size == (1000, 3200), f"Expected capped (1000, 3200), got {huge_ocr.size}"

    print("EXIF and high-res OCR image tests passed!")


def test_run_local_ocr_dispatch_and_fallback():
    print("Testing run_local_ocr engine dispatch, full-res decoding, and fallback...")
    tall_img = Image.new("RGB", (900, 2800), color="white")
    buf = io.BytesIO()
    tall_img.save(buf, format="JPEG")
    raw_bytes = buf.getvalue()
    small_preview = Image.new("RGB", (514, 1600), color="white")

    # 1. RapidOCR receives full-res image decoded from raw_bytes
    seen_sizes = []

    def fake_rapid(im):
        seen_sizes.append(im.size)
        return "SPAR\nSUMME 14,20"

    with patch("app.ocr.perform_rapidocr", side_effect=fake_rapid) as mock_rapid, patch(
        "app.ocr.perform_tesseract_ocr"
    ) as mock_tess:
        out = run_local_ocr(small_preview, raw_bytes=raw_bytes, engine="rapidocr")
        assert out == "SPAR\nSUMME 14,20"
        assert seen_sizes == [(900, 2800)]
        mock_rapid.assert_called_once()
        mock_tess.assert_not_called()

    # 2. RapidOCR returns None -> falls back to Tesseract when installed
    with patch("app.ocr.perform_rapidocr", return_value=None), patch(
        "app.ocr.is_tesseract_installed", return_value=True
    ), patch(
        "app.ocr.perform_tesseract_ocr", return_value="FALLBACK TESSERACT"
    ) as mock_tess:
        out = run_local_ocr(small_preview, raw_bytes=raw_bytes, engine="rapidocr")
        assert out == "FALLBACK TESSERACT"
        mock_tess.assert_called_once()

    # 3. Explicit engine="tesseract" skips RapidOCR when Tesseract is installed
    with patch("app.ocr.perform_rapidocr") as mock_rapid, patch(
        "app.ocr.is_tesseract_installed", return_value=True
    ), patch(
        "app.ocr.perform_tesseract_ocr", return_value="DIRECT TESSERACT"
    ) as mock_tess:
        out = run_local_ocr(small_preview, raw_bytes=raw_bytes, engine="tesseract")
        assert out == "DIRECT TESSERACT"
        mock_rapid.assert_not_called()
        mock_tess.assert_called_once()

    # 4. Explicit engine="tesseract" falls back to RapidOCR if Tesseract is not installed
    with patch("app.ocr.is_tesseract_installed", return_value=False), patch(
        "app.ocr.is_rapidocr_installed", return_value=True
    ), patch(
        "app.ocr.perform_rapidocr", return_value="FALLBACK RAPIDOCR"
    ) as mock_rapid, patch("app.ocr.perform_tesseract_ocr") as mock_tess:
        out = run_local_ocr(small_preview, raw_bytes=raw_bytes, engine="tesseract")
        assert out == "FALLBACK RAPIDOCR"
        mock_rapid.assert_called_once()
        mock_tess.assert_not_called()

    print("run_local_ocr dispatch and fallback tests passed!")


def test_perform_tesseract_ocr_mock():
    print("Testing perform_tesseract_ocr with mock...")
    img = Image.new("RGB", (100, 100), color="white")

    # Mock pytesseract returning text
    mock_pytesseract = MagicMock()
    mock_pytesseract.image_to_string.return_value = "BILLA PLUS\nTotal: 45.90 EUR\nDatum: 2026-10-28"

    with patch("app.ocr.pytesseract", mock_pytesseract):
        text = perform_tesseract_ocr(img, language="eng+deu")
        assert "BILLA PLUS" in text
        assert "45.90" in text

    # Mock direct CLI subprocess when pytesseract is None
    mock_sub = MagicMock()
    mock_sub.return_code = 0
    mock_sub.stdout = "SPAR SUPERMARKT\nTotal: 18.50 EUR"
    mock_sub.returncode = 0

    with patch("app.ocr.pytesseract", None), patch(
        "app.ocr.shutil.which", return_value="/usr/bin/tesseract"
    ), patch("app.ocr.subprocess.run", return_value=mock_sub):
        text = perform_tesseract_ocr(img, language="eng+deu")
        assert "SPAR SUPERMARKT" in text

    print("perform_tesseract_ocr mock tests passed!")


def test_extract_digital_text_from_pdf():
    print("Testing extract_digital_text_from_pdf...")
    # Mock pdfium
    mock_pdfium = MagicMock()
    mock_page = MagicMock()
    mock_textpage = MagicMock()
    mock_textpage.get_text_range.return_value = "INVOICE #12345\nMerchant: Amazon EU S.a.r.l.\nTotal: 129.00 EUR\nDate: 2026-10-25"
    mock_page.get_textpage.return_value = mock_textpage
    mock_doc = [mock_page]
    mock_pdfium.PdfDocument.return_value = mock_doc

    with patch("app.ocr.pdfium", mock_pdfium):
        res = extract_digital_text_from_pdf(b"%PDF-1.4 dummy content")
        assert res is not None
        assert "INVOICE #12345" in res

    print("extract_digital_text_from_pdf tests passed!")


def test_extract_receipt_data_with_ocr():
    print("Testing extract_receipt_data with OCR enabled vs fallback...")
    dummy_img = Image.new("RGB", (200, 200), color="white")
    buf = io.BytesIO()
    dummy_img.save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()

    mock_receipt = ReceiptModel(
        date="2026-10-28",
        amount=32.50,
        store_name="Billa Plus",
        description="Groceries from OCR",
        category="Groceries",
        budget="Monthly",
    )
    mock_multi = MultiReceiptModel(transactions=[mock_receipt])

    # Case A: Local OCR is enabled and succeeds -> sends text prompt (image=None)
    with patch(
        "app.receipt_processing.run_local_ocr",
        return_value="Billa Plus\nTotal: EUR 32.50\nDate: 2026-10-28",
    ), patch(
        "app.receipt_processing._run_llm_extraction",
        new=AsyncMock(return_value=mock_multi),
    ) as mock_llm, patch(
        "app.receipt_processing.get_firefly_categories",
        return_value=["Groceries", "Dining"],
    ), patch(
        "app.receipt_processing.get_firefly_budgets",
        return_value=["Monthly"],
    ):
        res = asyncio.run(
            extract_receipt_data(
                jpeg_bytes,
                filename="receipt.jpg",
                use_ocr=True,
            )
        )
        assert res["store_name"] == "Billa Plus"
        assert res["amount"] == 32.50
        assert res["category"] == "Groceries"
        assert res["image_base64"] != ""  # Preview is still preserved!

        # Verify LLM was called with text prompt only (image=None, image_base64=None)
        _, kwargs = mock_llm.call_args
        assert kwargs.get("image") is None
        assert kwargs.get("image_base64") is None

    # Case B: Local OCR returns None / fails -> falls back to vision (image is provided)
    with patch(
        "app.receipt_processing.run_local_ocr",
        return_value=None,
    ), patch(
        "app.receipt_processing._run_llm_extraction",
        new=AsyncMock(return_value=mock_receipt),
    ) as mock_llm, patch(
        "app.receipt_processing.get_firefly_categories",
        return_value=["Groceries", "Dining"],
    ), patch(
        "app.receipt_processing.get_firefly_budgets",
        return_value=["Monthly"],
    ):
        res = asyncio.run(
            extract_receipt_data(
                jpeg_bytes,
                filename="receipt.jpg",
                use_ocr=True,
            )
        )
        assert res["store_name"] == "Billa Plus"
        _, kwargs = mock_llm.call_args
        # In fallback, visual image is passed to LLM
        assert kwargs.get("image") is not None
        assert kwargs.get("image_base64") is not None

    print("extract_receipt_data OCR and fallback tests passed!")


if __name__ == "__main__":
    test_ocr_settings()
    test_order_ocr_lines_tilt_rejoining()
    test_perform_rapidocr_mock()
    test_exif_and_highres_ocr_image()
    test_run_local_ocr_dispatch_and_fallback()
    test_perform_tesseract_ocr_mock()
    test_extract_digital_text_from_pdf()
    test_extract_receipt_data_with_ocr()
    print("\nAll OCR unit tests passed successfully!")
