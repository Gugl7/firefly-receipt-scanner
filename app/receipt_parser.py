"""
Deterministic regex-based receipt parser for Austrian, German, and English receipts.

Used as a reliable fallback/backfill after local OCR so core fields (amount, date,
time, store_name, payment_method, card_last_four) are still populated even if the
LLM returns empty or partial output.
"""

from datetime import datetime
import re
from typing import Any

from .models import ReceiptModel

# Known chains/merchants (order matters: more specific names first, e.g. BILLA PLUS before BILLA)
_KNOWN_STORES: list[tuple[str, re.Pattern[str]]] = [
    ("BILLA PLUS", re.compile(r"\bbilla\s*(?:plus\b|\+)", re.IGNORECASE)),
    ("BILLA", re.compile(r"\bbilla\b", re.IGNORECASE)),
    ("INTERSPAR", re.compile(r"\binterspar\b", re.IGNORECASE)),
    ("EUROSPAR", re.compile(r"\beurospar\b", re.IGNORECASE)),
    ("SPAR", re.compile(r"\bspar\b", re.IGNORECASE)),
    ("HOFER", re.compile(r"\bhofer\b", re.IGNORECASE)),
    ("Lidl", re.compile(r"\blidl\b", re.IGNORECASE)),
    ("BIPA", re.compile(r"\bbipa\b", re.IGNORECASE)),
    ("PENNY", re.compile(r"\bpenny\b", re.IGNORECASE)),
    ("ADEG", re.compile(r"\badeg\b", re.IGNORECASE)),
    ("Action", re.compile(r"\baction\b", re.IGNORECASE)),
    ("OBI", re.compile(r"\bobi\b", re.IGNORECASE)),
    ("HORNBACH", re.compile(r"\bhornbach\b", re.IGNORECASE)),
    ("IKEA", re.compile(r"\bikea\b", re.IGNORECASE)),
    ("Decathlon", re.compile(r"\bdecathlon\b", re.IGNORECASE)),
    ("MediaMarkt", re.compile(r"\bmedia\s?markt\b", re.IGNORECASE)),
    ("BAUHAUS", re.compile(r"\bbauhaus\b", re.IGNORECASE)),
    ("MPREIS", re.compile(r"\bmpreis\b", re.IGNORECASE)),
    ("H&M", re.compile(r"\bh\s?&\s?m\b", re.IGNORECASE)),
    ("Müller", re.compile(r"(?m)^\s*m(?:ü|ue)ller\s*$|\bm(?:ü|ue)ller[\s-]+(?:drogerie|handels|(?:markt|fil|filiale)\b|\d{3})", re.IGNORECASE)),
    ("dm", re.compile(r"(?m)^\s*dm\s*$|\bdm(?:[\s-]*drogerie|\s+(?:fil|filiale|markt)\b)", re.IGNORECASE)),
    ("REWE", re.compile(r"\brewe\b", re.IGNORECASE)),
    ("EDEKA", re.compile(r"\bedeka\b", re.IGNORECASE)),
    ("ALDI", re.compile(r"\baldi\b", re.IGNORECASE)),
    ("Rossmann", re.compile(r"\brossmann\b", re.IGNORECASE)),
    ("Kaufland", re.compile(r"\bkaufland\b", re.IGNORECASE)),
    ("Ströck", re.compile(r"\bstr(?:ö|oe)ck\b", re.IGNORECASE)),
    ("Anker", re.compile(r"\banker(?:brot)?\b", re.IGNORECASE)),
    ("Der Mann", re.compile(r"\bder\s+mann\b", re.IGNORECASE)),
    ("ÖBB", re.compile(r"\b(?:ö|oe)bb\b", re.IGNORECASE)),
    ("Wiener Linien", re.compile(r"\bwiener\s+linien\b", re.IGNORECASE)),
    ("McDonald's", re.compile(r"\bmcdonald'?s\b", re.IGNORECASE)),
    ("Burger King", re.compile(r"\bburger\s+king\b", re.IGNORECASE)),
    ("Starbucks", re.compile(r"\bstarbucks\b", re.IGNORECASE)),
    ("OMV", re.compile(r"\bomv\b", re.IGNORECASE)),
    ("Shell", re.compile(r"\bshell\b", re.IGNORECASE)),
    ("BP", re.compile(r"(?m)^\s*bp\b|\bbp\s+(?:tankstelle|austria|europa)\b", re.IGNORECASE)),
    ("JET", re.compile(r"(?m)^\s*jet\b|\bjet\s+tankstelle\b", re.IGNORECASE)),
    ("Eni", re.compile(r"\beni\s+(?:tankstelle|austria|shop)\b", re.IGNORECASE)),
]

_TOTAL_LABEL = re.compile(
    r"^\s*[*•=\- ]*(?:gesamt(?:summe|betrag|preis)?|summe|endsumme|endbetrag|"
    r"zahlbetrag|zu\s+zahlen|totale?|total\s+amount|betrag|to\s+pay|bezahlt|kartenzahlung)\b",
    re.IGNORECASE,
)
_IGNORE_TOTAL_LINE = re.compile(
    r"\b(?:mwst|ust|vat|steuer|netto|ersparnis|gespart|rabatt|rabatte|erspart|"
    r"savings|discount|punkte|points|zwischensumme|subtotal|rückgeld|rueckgeld|"
    r"wechselgeld|retourgeld|change|gegeben|geg\.)\b",
    re.IGNORECASE,
)
_NUM_PATTERN = r"(?:\d{1,3}(?:[.,'\s]\d{3})+|\d{1,7})[.,]\d{2}"
_EUR_AMOUNT = re.compile(
    rf"(?:\bEUR|€)\s*[+−-]?\s*({_NUM_PATTERN})(?![\d.,]\d)|(?<![\d.,])({_NUM_PATTERN})\s*(?:EUR\b|€)",
    re.IGNORECASE,
)
_BARE_AMOUNT = re.compile(r"(?<![\d.,])(\d{1,7}[.,]\d{2})(?![\d.,])")
_STANDALONE_AMOUNT = re.compile(
    r"^\s*(?:€|EUR)?\s*[−-]?\s*(\d{1,7}[.,]\d{2})\s*(?:€|EUR)?\s*$",
    re.IGNORECASE,
)

# Dates: DD.MM.YYYY (tolerant of OCR spaces after dots), YYYY-MM-DD, DD/MM/YYYY, DD.MM.YY
_DATE_DMY_DOT = re.compile(r"(?<!\d)(\d{1,2})\s*\.\s*(\d{1,2})\s*\.\s*(\d{2,4})(?!\d)")
_DATE_ISO = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
_DATE_DMY_SLASH = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{2,4})(?!\d)")

# Time: HH:MM (optional :SS)
_TIME_RE = re.compile(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?(?!\d)")

# Payment method & card last 4
_CARD_KEYWORDS = re.compile(
    r"\b(?:mastercard|visa|maestro|ec[- ]?karte|bankomat|kartenzahlung|"
    r"debit|credit|kontaktlos|contactless|nfc|apple\s*pay|google\s*pay|pan\s*:|terminal[- ]?id)\b",
    re.IGNORECASE,
)
_CASH_KEYWORDS = re.compile(
    r"\b(?:barzahlung|geg\.?\s*bar|bar\s+gegeben|wechselgeld|rückgeld|rueckgeld|retourgeld|cash)\b|"
    r"^\s*bar\b",
    re.IGNORECASE | re.MULTILINE,
)
_CARD_LAST4_PATTERNS = [
    re.compile(r"(?:pan|karte|card|nr\.?|account)\s*[:#]?\s*(?:[*xX•.\- ]{2,})(\d{4})\b", re.IGNORECASE),
    re.compile(r"(?:\*{3,}|[xX]{3,}|•{3,}|\.{3,})\s*(\d{4})\b"),
]
_ATM_KEYWORDS = re.compile(
    r"\b(?:barabhebung|geldautomat|atm\s+withdrawal|cash\s+withdrawal)\b",
    re.IGNORECASE,
)
_GENERIC_HEADER = re.compile(
    r"\b(?:rechnung|kassa|kasse|kassenbon|kassabon|kopie|beleg|filiale|datum|zeit|"
    r"willkommen|danke|quittung|duplicate|invoice|receipt|www\.|http|steuer|uid|atu\d|"
    r"pos|branch|tel\.?|telefon|fax|eur|summe|gesamt|total|str\.|straße|strasse|gasse|platz)\b",
    re.IGNORECASE,
)


def _parse_number(raw: str) -> float | None:
    cleaned = re.sub(r"[^\d.,]", "", raw.strip())
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        val = float(cleaned)
        return val if val > 0 else None
    except ValueError:
        return None


def extract_amount(text: str) -> float | None:
    """Extract the receipt total amount from OCR text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    candidates: list[float] = []

    for idx, line in enumerate(lines):
        if not _TOTAL_LABEL.search(line) or _IGNORE_TOTAL_LINE.search(line):
            continue
        search_line = line
        if not _EUR_AMOUNT.search(line) and not _BARE_AMOUNT.search(line):
            if idx + 1 < len(lines) and _STANDALONE_AMOUNT.match(lines[idx + 1]):
                search_line = f"{line} {lines[idx + 1]}"

        eur_matches = list(_EUR_AMOUNT.finditer(search_line))
        if eur_matches:
            m = eur_matches[-1]
            raw = m.group(1) or m.group(2)
            val = _parse_number(raw)
            if val is not None:
                candidates.append(val)
                continue

        bare_matches = list(_BARE_AMOUNT.finditer(search_line))
        if bare_matches:
            val = _parse_number(bare_matches[-1].group(1))
            if val is not None:
                candidates.append(val)

    if candidates:
        return candidates[-1]

    # Fallback: if there is exactly one EUR-marked amount anywhere in the receipt
    all_eur = [
        _parse_number(m.group(1) or m.group(2))
        for m in _EUR_AMOUNT.finditer(text)
    ]
    all_eur = [v for v in all_eur if v is not None]
    if len(all_eur) == 1:
        return all_eur[0]

    return None


def _valid_date(year: int, month: int, day: int) -> str | None:
    if year < 100:
        year += 2000
    max_year = datetime.now().year + 1
    if not (2015 <= year <= max_year):
        return None
    try:
        return datetime(year, month, day).strftime("%Y-%m-%d")
    except ValueError:
        return None


def extract_date_and_time(text: str) -> tuple[str | None, str | None]:
    """Extract purchase date (YYYY-MM-DD) and time (HH:MM) from OCR text."""
    found_date: str | None = None
    found_time: str | None = None

    for line in text.splitlines():
        line_date: str | None = None

        m_iso = _DATE_ISO.search(line)
        if m_iso:
            line_date = _valid_date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))

        if not line_date:
            m_dot = _DATE_DMY_DOT.search(line)
            if m_dot:
                line_date = _valid_date(int(m_dot.group(3)), int(m_dot.group(2)), int(m_dot.group(1)))

        if not line_date:
            m_slash = _DATE_DMY_SLASH.search(line)
            if m_slash:
                line_date = _valid_date(int(m_slash.group(3)), int(m_slash.group(2)), int(m_slash.group(1)))

        if line_date and not found_date:
            found_date = line_date
            m_time = _TIME_RE.search(line)
            if m_time:
                found_time = f"{int(m_time.group(1)):02d}:{m_time.group(2)}"

    if not found_time:
        m_time = _TIME_RE.search(text)
        if m_time:
            found_time = f"{int(m_time.group(1)):02d}:{m_time.group(2)}"

    return found_date, found_time


def extract_store_name(text: str) -> str | None:
    """Detect known store name or clean header line from OCR text."""
    heading = text[:800]
    for name, pattern in _KNOWN_STORES:
        if pattern.search(heading):
            return name

    # Fallback: check the first 3 non-empty lines for a clean merchant title
    lines = [ln.strip(" *•-=|_") for ln in text.splitlines() if ln.strip()]
    for line in lines[:3]:
        if not (3 <= len(line) <= 60):
            continue
        letter_count = sum(1 for ch in line if ch.isalpha())
        digit_count = sum(1 for ch in line if ch.isdigit())
        if letter_count < 3 or digit_count > letter_count:
            continue
        if _GENERIC_HEADER.search(line):
            continue
        return line

    return None


def extract_payment_info(text: str) -> tuple[str | None, str | None]:
    """Extract payment_method ('card' | 'cash' | None) and card_last_four."""
    last_four: str | None = None
    for pat in _CARD_LAST4_PATTERNS:
        m = pat.search(text)
        if m:
            last_four = m.group(1)
            break

    has_card = bool(last_four or _CARD_KEYWORDS.search(text))
    has_cash = bool(_CASH_KEYWORDS.search(text))

    if has_card and not has_cash:
        return "card", last_four
    if has_cash and not has_card:
        return "cash", None
    if has_card:
        return "card", last_four
    return None, None


def parse_receipt_text(text: str) -> dict[str, Any]:
    """Deterministically parse core fields from OCR receipt text."""
    if not text or not text.strip():
        return {}

    date_str, time_str = extract_date_and_time(text)
    payment_method, card_last_four = extract_payment_info(text)
    tx_type = "transfer" if _ATM_KEYWORDS.search(text) else None

    return {
        "amount": extract_amount(text),
        "date": date_str,
        "time": time_str,
        "store_name": extract_store_name(text),
        "payment_method": payment_method,
        "card_last_four": card_last_four,
        "transaction_type": tx_type,
    }


def backfill_receipt_from_ocr(
    receipt: ReceiptModel,
    ocr_text: str,
    llm_was_empty: bool = False,
) -> ReceiptModel:
    """
    Fill missing or default fields on a ReceiptModel using deterministic OCR parsing.
    Never overwrites valid non-default values already extracted by the LLM.
    """
    parsed = parse_receipt_text(ocr_text)
    if not parsed:
        return receipt

    today_str = datetime.now().strftime("%Y-%m-%d")
    is_empty_llm = llm_was_empty or (
        (receipt.amount or 0.0) <= 0.0
        and (not receipt.store_name or receipt.store_name == "Unknown Store")
    )

    if (receipt.amount or 0.0) <= 0.0 and parsed.get("amount"):
        receipt.amount = float(parsed["amount"])

    if (not receipt.store_name or receipt.store_name == "Unknown Store") and parsed.get("store_name"):
        receipt.store_name = str(parsed["store_name"])

    if parsed.get("date") and (
        not receipt.date
        or (is_empty_llm and receipt.date == today_str)
    ):
        receipt.date = str(parsed["date"])

    if not receipt.time and parsed.get("time"):
        receipt.time = str(parsed["time"])

    if not receipt.payment_method and parsed.get("payment_method"):
        receipt.payment_method = str(parsed["payment_method"])

    if not receipt.card_last_four and parsed.get("card_last_four"):
        receipt.card_last_four = str(parsed["card_last_four"])

    if receipt.transaction_type == "withdrawal" and parsed.get("transaction_type") == "transfer":
        receipt.transaction_type = "transfer"

    if (not receipt.description or receipt.description == "Receipt") and receipt.store_name and receipt.store_name != "Unknown Store":
        receipt.description = f"Purchase at {receipt.store_name}"

    return receipt
