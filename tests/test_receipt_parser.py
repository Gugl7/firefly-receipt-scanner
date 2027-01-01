import asyncio
import io
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

for mod in ["fastapi", "google", "google.genai", "httpx"]:
    try:
        __import__(mod)
    except (ImportError, AttributeError):
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

from PIL import Image
from app.config import Settings
from app.models import MultiReceiptModel, ReceiptModel
from app.receipt_parser import (
    backfill_receipt_from_ocr,
    extract_line_items,
    parse_receipt_text,
)
from app.receipt_processing import (
    build_extraction_prompt,
    clean_schema_for_gemini,
    extract_receipt_data,
)


def test_parse_austrian_receipt():
    print("Testing parse_receipt_text on Austrian supermarket receipt...")
    ocr_text = """
    BILLA PLUS
    Filiale 1234 Wien
    BIO VOLLMILCH 1L 1,49 A
    KORNSPITZ 4STK 2,49 A
    Rabatt -0,50
    Zwischensumme 3,98
    SUMME EUR 3,48
    MwSt 10% 0,32
    MASTERCARD KONTAKTLOS
    PAN: ************5678
    Datum: 24.12. 2025 14:32:10
    """
    parsed = parse_receipt_text(ocr_text)
    assert parsed["store_name"] == "BILLA PLUS", f"Got {parsed}"
    assert parsed["amount"] == 3.48, f"Got {parsed}"
    assert parsed["date"] == "2025-12-24", f"Got {parsed}"
    assert parsed["time"] == "14:32", f"Got {parsed}"
    assert parsed["payment_method"] == "card", f"Got {parsed}"
    assert parsed["card_last_four"] == "5678", f"Got {parsed}"
    assert parsed["transaction_type"] is None
    print("Austrian receipt parsing tests passed!")


def test_parse_cash_and_multiline_total():
    print("Testing cash receipt with amount on next line after GESAMT...")
    ocr_text = """
    Bäckerei Muster GmbH
    Semmel 0,90
    Kaffee 3,20
    GESAMT
    EUR 4,10
    Geg. Bar 10,00
    Rückgeld 5,90
    05.11.2025 08:15
    """
    parsed = parse_receipt_text(ocr_text)
    assert parsed["store_name"] == "Bäckerei Muster GmbH", f"Got {parsed}"
    assert parsed["amount"] == 4.10, f"Got {parsed}"
    assert parsed["date"] == "2025-11-05", f"Got {parsed}"
    assert parsed["time"] == "08:15", f"Got {parsed}"
    assert parsed["payment_method"] == "cash", f"Got {parsed}"
    assert parsed["card_last_four"] is None
    print("Cash & multiline total parsing tests passed!")


def test_inline_bar_and_tolerant_dates():
    print("Testing inline 'Bar 50.00' (even with card footer) and OCR-garbled dates...")
    ocr_text = """
    BILLA
    Wurstsemmel 2,50
    SUMME EUR 2,50
    Gegeben Bar 50.00
    Wir akzeptieren VISA und Mastercard
    29-12-2026 14:23
    """
    parsed = parse_receipt_text(ocr_text, log_trace=True)
    assert parsed["payment_method"] == "cash", f"Expected cash, got {parsed}"
    assert parsed["date"] == "2026-12-29", f"Expected 2026-12-29, got {parsed}"
    assert parsed["time"] == "14:23", f"Expected 14:23, got {parsed}"

    # Also test comma typo in date and German month name
    assert parse_receipt_text("Datum: 29.12,2026")["date"] == "2026-12-29"
    assert parse_receipt_text("29. Dez 2026")["date"] == "2026-12-29"
    assert parse_receipt_text("Zahlung: Bar 50.00")["payment_method"] == "cash"
    # Loyalty card (Kundenkarte) must NOT override Bar / cash payment
    loyalty_cash_ocr = """
    BILLA
    Milch 1,49
    SUMME EUR 1,49
    Bar 50.00
    Rückgeld 48,51
    Kundenkarte
    xXxxxXxxX1097
    29.12.2026 14:20
    """
    loyalty_parsed = parse_receipt_text(loyalty_cash_ocr, log_trace=True)
    assert loyalty_parsed["payment_method"] == "cash", f"Got {loyalty_parsed}"
    assert loyalty_parsed["card_last_four"] is None, f"Got {loyalty_parsed}"
    # Glued date+time with no space between year and HH:MM:SS (e.g. "04-11-202617:21:19")
    glued = parse_receipt_text("04-11-202617:21:19", log_trace=True)
    assert glued["date"] == "2026-11-04", f"Got {glued}"
    assert glued["time"] == "17:21", f"Got {glued}"

    # Real Lidl receipt with Fil.Nr. 0554 AND masked Debit Mastercard XXXXXXXXXXXX9940
    lidl_ocr = """
    Lidl Osterreich GmbH
    Davidgasse 47
    1100 Wien
    zu zahlen 37,42
    Karte 37,42
    Debit Mastercard
    contactless
    XXXXXXXXXXXX9940
    14.12.2026 19:18:19
    Summe 5,18 32,24 37,42
    Wien,10.Bezirk (Fil.Nr. 0554)
    """
    lidl_parsed = parse_receipt_text(lidl_ocr, log_trace=True)
    assert lidl_parsed["store_name"] == "Lidl", f"Got {lidl_parsed}"
    assert lidl_parsed["amount"] == 37.42, f"Got {lidl_parsed}"
    assert lidl_parsed["date"] == "2026-12-14", f"Got {lidl_parsed}"
    assert lidl_parsed["time"] == "19:18", f"Got {lidl_parsed}"
    assert lidl_parsed["payment_method"] == "card", f"Got {lidl_parsed}"
    assert lidl_parsed["card_last_four"] == "9940", f"Got {lidl_parsed}"

    # Real dm digital PDF where top logo is an image and dm.at / dmBio appear in body/footer
    dm_ocr = """
    SCO
    28.10.2026 17:59 0199/2 126019/11 1541
    EUR
    Denkmit Farb&Schmutzfangtücher 2,45 1
    dmBio Dink.Vollk.Locken 500g 1,80 9
    ---------------------------- ------------
    SUMME 12,65
    Mastercard EUR -12,65
    1/2/4274************************00934740
    Buchung Debit Mastercard Contactless
    XXXXXXXXXXXX9940
    28.10.2026 18:00:00
    Total-EFT EUR: 12.65
    Öffnungszeiten auf dm.at
    Hier bin ich Mensch
    ATU 35195908
    """
    dm_parsed = parse_receipt_text(dm_ocr, log_trace=True)
    assert dm_parsed["store_name"] == "dm", f"Got {dm_parsed}"
    assert dm_parsed["amount"] == 12.65, f"Got {dm_parsed}"
    assert dm_parsed["date"] == "2026-10-28", f"Got {dm_parsed}"
    assert dm_parsed["time"] == "17:59", f"Got {dm_parsed}"
    assert dm_parsed["payment_method"] == "card", f"Got {dm_parsed}"
    assert dm_parsed["card_last_four"] == "9940", f"Got {dm_parsed}"

    # Real PENNY receipt with '#' masked PAN: "Nr. ############9940 0001"
    penny_ocr = """
    Gegeben MC 34.44
    Datum: 11.11.2026
    Uhrzeit: 18:04:58 Uhr
    Contactless
    Debit Mastercard
    Nr. ############9940 0001
    Betrag EUR 34,44
    PENNY GmbH
    1100 WIEN
    """
    penny_parsed = parse_receipt_text(penny_ocr, log_trace=True)
    assert penny_parsed["store_name"] == "PENNY", f"Got {penny_parsed}"
    assert penny_parsed["amount"] == 34.44, f"Got {penny_parsed}"
    assert penny_parsed["date"] == "2026-11-11", f"Got {penny_parsed}"
    assert penny_parsed["time"] == "18:04", f"Got {penny_parsed}"
    assert penny_parsed["payment_method"] == "card", f"Got {penny_parsed}"
    assert penny_parsed["card_last_four"] == "9940", f"Got {penny_parsed}"

    print("Inline Bar and tolerant date tests passed!")


def test_backfill_when_llm_returns_empty_defaults():
    print("Testing backfill_receipt_from_ocr when LLM returns empty defaults...")
    ocr_text = """
    HOFER KG
    Bananen 1,99
    GESAMTBETRAG 12,50 EUR
    Bankomatkarte **** 4321
    18.10.2025 17:45
    """
    empty_receipt = ReceiptModel()  # amount=0.0, store_name="Unknown Store", date=""
    filled = backfill_receipt_from_ocr(empty_receipt, ocr_text, llm_was_empty=True)
    assert filled.amount == 12.50
    assert filled.store_name == "HOFER"
    assert filled.date == "2025-10-18"
    assert filled.time == "17:45"
    assert filled.payment_method == "card"
    assert filled.card_last_four == "4321"
    assert filled.description == "Purchase at HOFER"

    # Non-empty LLM values must NOT be overwritten
    partial_receipt = ReceiptModel(
        date="2025-10-18",
        amount=12.50,
        store_name="Hofer Markt",
        description="Weekly groceries",
        category="Groceries",
        budget="Monthly",
    )
    preserved = backfill_receipt_from_ocr(partial_receipt, ocr_text)
    assert preserved.store_name == "Hofer Markt"
    assert preserved.description == "Weekly groceries"
    assert preserved.time == "17:45"  # missing field backfilled
    assert preserved.card_last_four == "4321"  # missing field backfilled
    print("backfill_receipt_from_ocr tests passed!")


def test_clean_schema_enforces_required_fields():
    print("Testing clean_schema_for_gemini enforces required fields...")
    rx_schema = clean_schema_for_gemini(ReceiptModel)
    assert set(rx_schema.get("required", [])) >= {"date", "amount", "store_name", "description"}

    multi_schema = clean_schema_for_gemini(MultiReceiptModel)
    assert "transactions" in multi_schema.get("required", [])
    defs = multi_schema.get("$defs") or multi_schema.get("definitions") or {}
    assert "ReceiptModel" in defs
    assert set(defs["ReceiptModel"].get("required", [])) >= {"date", "amount", "store_name", "description"}
    print("clean_schema_for_gemini required fields tests passed!")


def test_single_receipt_ocr_prompt_and_backfill_integration():
    print("Testing single-receipt OCR prompt (multi=False) and end-to-end backfill...")
    prompt = build_extraction_prompt(
        ["Groceries"], ["Monthly"], receipt_text="SPAR\nSUMME 8,90", multi=False
    )
    assert "OCR receipt text below" in prompt
    assert '"transactions": [' not in prompt
    assert '"amount": 0.0' in prompt

    dummy_img = Image.new("RGB", (200, 200), color="white")
    buf = io.BytesIO()
    dummy_img.save(buf, format="JPEG")

    # Simulate LLM returning empty ReceiptModel defaults -> regex backfill fills the form!
    with patch(
        "app.receipt_processing.run_local_ocr",
        return_value="SPAR SUPERMARKT\nMilch 1,49\nSUMME EUR 8,90\nVISA **** 9988\n12.11.2025 11:20",
    ), patch(
        "app.receipt_processing._run_llm_extraction",
        new=AsyncMock(return_value=ReceiptModel()),
    ) as mock_llm, patch(
        "app.receipt_processing.get_firefly_categories",
        return_value=["Groceries"],
    ), patch(
        "app.receipt_processing.get_firefly_budgets",
        return_value=["Monthly"],
    ):
        res = asyncio.run(
            extract_receipt_data(buf.getvalue(), filename="spar.jpg", use_ocr=True)
        )
        _, kwargs = mock_llm.call_args
        assert kwargs.get("response_model") is ReceiptModel
        assert res["store_name"] == "SPAR"
        assert res["amount"] == 8.90
        assert res["date"] == "2025-11-12"
        assert res["time"] == "11:20"
        assert res["payment_method"] == "card"
        assert res["card_last_four"] == "9988"

    print("Single-receipt OCR prompt and backfill integration tests passed!")


def test_ocr_skip_llm_regex_only():
    print("Testing OCR_SKIP_LLM=true skips LLM and fills fields via regex...")
    dummy_img = Image.new("RGB", (200, 200), color="white")
    buf = io.BytesIO()
    dummy_img.save(buf, format="JPEG")

    skip_settings = Settings(
        firefly_iii_url="http://firefly.test",
        firefly_iii_token="tok",
        OCR_ENABLED=True,
        OCR_SKIP_LLM=True,
    )
    assert skip_settings.ocr_skip_llm is True

    with patch(
        "app.receipt_processing.get_settings",
        return_value=skip_settings,
    ), patch(
        "app.receipt_processing.run_local_ocr",
        return_value="BILLA\nBrot 2,50\nSUMME EUR 2,50\nBar 5,00\nRückgeld 2,50\n29.12.2026 14:10",
    ), patch(
        "app.receipt_processing._run_llm_extraction",
        new=AsyncMock(),
    ) as mock_llm, patch(
        "app.receipt_processing.get_firefly_categories",
        return_value=["Groceries"],
    ), patch(
        "app.receipt_processing.get_firefly_budgets",
        return_value=["Monthly"],
    ):
        res = asyncio.run(
            extract_receipt_data(buf.getvalue(), filename="billa.jpg", use_ocr=True)
        )
        mock_llm.assert_not_called()
        assert res["store_name"] == "BILLA"
        assert res["amount"] == 2.50
        assert res["date"] == "2026-12-29"
        assert res["time"] == "14:10"
        assert res["payment_method"] == "cash"
        assert res["category"] == ""
        assert res["budget"] == ""
        assert res["line_items"] == [{"name": "Brot", "price": 2.50}], res["line_items"]

    print("OCR_SKIP_LLM regex-only tests passed!")


def test_extract_line_items():
    print("Testing deterministic regex line-item extraction on Lidl, dm, Action, and 2-line BILLA receipts...")

    # 1. Lidl receipt with trailing tax letters and Preisvorteil negative discounts
    lidl_text = """
    Lidl Osterreich GmbH
    Davidgasse 47
    1100 Wien
    ATU37893801
    EUR
    Chivas 12Y Sco. 19,99B
    Garten Salat 0,94 H
    Waffeln mit Schokoladenum. 1,99A
    Farmer Cookies Soft Triple Cho 1,79 A
    Protein Eis Riegel Cookies 2,99A
    Steinofenpizza Diavolo 3,69A
    Preisvorteil -0,05
    Rindersaftschinken Steakpfeffe 2,59A
    Preisvorteil -0,50
    Apfelteiler-0500488 3,99B
    zu zahlen 37,42
    Karte 37,42
    MWST% MWST + Netto Brutto
    Summe 5,18 32,24 37,42
    """
    lidl_items = extract_line_items(lidl_text, total_amount=37.42)
    assert len(lidl_items) == 8, f"Expected 8 Lidl items, got {lidl_items}"
    assert round(sum(i["price"] for i in lidl_items), 2) == 37.42, lidl_items
    assert lidl_items[0] == {"name": "Chivas 12Y Sco.", "price": 19.99}
    assert lidl_items[5]["price"] == 3.64  # 3.69 - 0.05 Preisvorteil folded in
    assert lidl_items[6]["price"] == 2.09  # 2.59 - 0.50 Preisvorteil folded in

    # 2. dm digital eBon with numeric tax codes (1 / 9)
    dm_text = """
    SCO
    28.10.2026 17:59 0199/2 126019/11 1541
    EUR
    Denkmit Farb&Schmutzfangtücher 2,45 1
    Dontodent MundsprayCo.Fr. 15ml 1,25 1
    Denkmit Bilds. Reinigungst. 1,95 1
    Mivolis Panthenol-Salbe 75ml 3,95 1
    Denkmit Geruchsneutr. 200ml 1,25 1
    dmBio Dink.Vollk.Locken 500g 1,80 9
    SUMME 12,65
    Mastercard EUR -12,65
    """
    dm_items = extract_line_items(dm_text, total_amount=12.65)
    assert len(dm_items) == 6, f"Expected 6 dm items, got {dm_items}"
    assert round(sum(i["price"] for i in dm_items), 2) == 12.65, dm_items

    # 3. Action structured poller ocr_text
    action_text = """
    Action · Wien - Hauptbahnhof
    Am Hauptbahnhof 1,1100 WIEN,ÖSTERREICH
    Receipt 47
    Freitag, 18. Dezember 2026 um 14:02
    lab31 bambus tablet-/smartphonehalter  0,99
    mais geröstet und gesalzen 150g  0,79
    arizona grüner tee honig 1l  1,39
    pistazien-croissants 5er-pack 225g  1,69
    Total 4.86 EUR
    """
    action_items = extract_line_items(action_text, total_amount=4.86)
    assert len(action_items) == 4, f"Expected 4 Action items, got {action_items}"
    assert round(sum(i["price"] for i in action_items), 2) == 4.86, action_items

    # 4. 2-line quantity subline (e.g. BILLA / SPAR)
    billa_text = """
    BILLA AG
    Vollmilch 1L
      2 x 1,19    2,38 A
    Semmel
      3 x 0,49    1,47 A
    SUMME EUR 3,85
    """
    billa_items = extract_line_items(billa_text, total_amount=3.85)
    assert billa_items == [
        {"name": "Vollmilch 1L", "price": 2.38},
        {"name": "Semmel", "price": 1.47},
    ], billa_items

    print("Line-item extraction tests passed!")


if __name__ == "__main__":
    test_parse_austrian_receipt()
    test_parse_cash_and_multiline_total()
    test_inline_bar_and_tolerant_dates()
    test_backfill_when_llm_returns_empty_defaults()
    test_clean_schema_enforces_required_fields()
    test_single_receipt_ocr_prompt_and_backfill_integration()
    test_ocr_skip_llm_regex_only()
    test_extract_line_items()
    print("\nAll receipt parser and OCR-LLM tests passed successfully!")
