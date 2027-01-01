"""
Deterministic regex-based receipt parser for Austrian, German, and English receipts.

Used as a reliable fallback/backfill (or standalone parser when OCR_SKIP_LLM=true)
after local OCR so core fields (amount, date, time, store_name, payment_method,
card_last_four) are extracted deterministically with clear debug logging.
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
    ("dm", re.compile(r"(?m)^\s*dm\s*$|\bdm(?:[\s-]*drogerie|\.(?:at|de)\b|\s+(?:fil|filiale|markt)\b|bio\b)|\bhier\s+bin\s+ich\s+mensch\b|\batu\s*35195908\b", re.IGNORECASE)),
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

# Dates:
# 0. Combined date+time where OCR omitted the space between year and HH:MM (e.g. "04-11-202617:21:19")
_DATE_DMY_GLUED_TIME = re.compile(
    r"(?<!\d)(\d{1,2})\s*([.,/-])\s*(\d{1,2})\s*([.,/-])\s*(20\d{2})\s*([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?"
)
_DATE_ISO_GLUED_TIME = re.compile(
    r"(?<!\d)(20\d{2})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{1,2})\s*([01]\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?"
)
# 1. ISO: YYYY-MM-DD or YYYY.MM.DD or YYYY/MM/DD
_DATE_ISO = re.compile(r"(?<!\d)(\d{4})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{1,2})(?!\d)")
# 2. European DMY: DD.MM.YYYY, DD-MM-YYYY, DD/MM/YYYY, DD.MM.YY, plus OCR comma/space typos like "29.12,2026" or "29. 12. 2026"
_DATE_DMY = re.compile(r"(?<!\d)(\d{1,2})\s*([.,/-])\s*(\d{1,2})\s*([.,/-])\s*(\d{2,4})(?!\d)")
# 3. German/English month names: e.g. "29. Dez 2026", "29. Dezember 2026", "29 Dec 2026"
_MONTH_MAP = {
    "jan": 1, "jän": 1, "jaen": 1, "januar": 1, "jänner": 1, "january": 1,
    "feb": 2, "februar": 2, "february": 2,
    "mär": 3, "maer": 3, "märz": 3, "maerz": 3, "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "mai": 5, "may": 5,
    "jun": 6, "juni": 6, "june": 6,
    "jul": 7, "juli": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dez": 12, "dezember": 12, "dec": 12, "december": 12,
}
_DATE_TEXT_MONTH = re.compile(
    r"(?<!\d)(\d{1,2})\.?\s+(" + "|".join(_MONTH_MAP.keys()) + r")\.?\s+(\d{2,4})(?!\d)",
    re.IGNORECASE,
)

# Time: HH:MM (optional :SS); negative lookbehind on ':' prevents matching MM:SS tail of HH:MM:SS
_TIME_RE = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?::[0-5]\d)?(?!\d)")

# Payment method & card last 4
_CARD_KEYWORDS = re.compile(
    r"\b(?:mastercard|visa|maestro|ec[- ]?karte|bankomat|kartenzahlung|"
    r"debit|credit|kontaktlos|contactless|nfc|apple\s*pay|google\s*pay|pan\s*:|terminal[- ]?id)\b",
    re.IGNORECASE,
)
_CASH_KEYWORDS = re.compile(
    r"\b(?:barzahlung|geg\.?\s*bar|gegeben\s+bar|bezahlt\s+bar|zahlung\s+bar|"
    r"bar\s+gegeben|wechselgeld|rückgeld|rueckgeld|retourgeld|cash)\b|"
    r"\bbar\s+(?:(?:eur|€)\s*)?\d{1,7}[.,]\d{2}\b|"
    r"(?:eur|€)\s+bar\b|"
    r"^\s*bar\b",
    re.IGNORECASE | re.MULTILINE,
)
_LOYALTY_CARD_LINE = re.compile(
    r"\b(?:kundenkarte|kunden[- ]?nr\.?|jö\s*karte|jö\s*bonus|bonuskarte|treuekarte|"
    r"clubkarte|vorteilscard|vorteilskarte|mitgliedskarte|sammelkarte|"
    r"payback|lidl\s*plus|loyalty|member(?:ship)?\s*(?:card|nr|no))\b",
    re.IGNORECASE,
)
_CARD_LAST4_PATTERNS = [
    # 1. Explicit masked card numbers first (e.g. XXXXXXXXXXXX9940, ############9940, **** 5678, ••••1234, ...1234)
    re.compile(r"(?:\*{3,}|[xX]{3,}|#{3,}|•{3,}|\.{3,})[ \t]*(\d{4})\b"),
    # 2. Labeled payment card numbers (require real mask chars, never plain spaces/single dot like "Fil.Nr. 0554")
    re.compile(r"\b(?:pan|karte|card|account)[ \t]*[:#]?[ \t]*(?:[*xX#•]{2,}|\.{3,})[ \t]*(\d{4})\b", re.IGNORECASE),
]
_ATM_KEYWORDS = re.compile(
    r"\b(?:barabhebung|geldautomat|atm\s+withdrawal|cash\s+withdrawal)\b",
    re.IGNORECASE,
)

# --- Line-item extraction patterns ---
_ITEM_STOP_LINE = re.compile(
    r"^\s*[*•=\- ]*(?:gesamt(?:summe|betrag|preis)?|summe|endsumme|endbetrag|"
    r"zahlbetrag|zu\s+zahlen|totale?|total(?:\s+amount|\s*-?\s*eft)?|betrag|"
    r"to\s+pay|bezahlt|kartenzahlung|karte\b|bar\b|barzahlung|gegeben|geg\.|"
    r"rückgeld|rueckgeld|wechselgeld|retourgeld|mwst|ust|vat|steuer|netto|brutto|"
    r"kundenbeleg|bezahlung|mastercard|visa|maestro|debit|ec[- ]?karte|bankomat|"
    r"gesamter\s+preisvorteil|sie\s+haben\s+gespart|ersparnis)\b",
    re.IGNORECASE,
)
_ITEM_IGNORE_LINE = re.compile(
    r"\b(?:mwst|ust|vat|netto|brutto|steuer|uid|atu\s*\d|filiale|fil\.?\s*nr|"
    r"kassa|kasse|kassier|bon[- ]?nr|beleg[- ]?nr|re[- ]?nr|trace[- ]?nr|"
    r"terminal[- ]?id|trm[- ]?id|akt[- ]?id|acq[- ]?id|auth\.?\s*code|aid\s*:|"
    r"trx\.|fiskale|efsta|payback|punkte|points|kundenhotline|www\.|http|"
    r"telefon|tel\.|fax|iban|bic|datum|uhrzeit|pos[- ]?info|as[- ]?zeit|"
    r"vu[- ]?nr|capt\.|verarbeitung|danke|vielen\s+dank|öffnungszeiten)\b",
    re.IGNORECASE,
)
_ITEM_DISCOUNT_LINE = re.compile(
    r"\b(?:preisvorteil|rabatt|aktion(?:srabatt)?|sofortrabatt|discount|"
    r"abzug|coupon|gutschein|ersparnis|vorteil|nachlass|minus)\b",
    re.IGNORECASE,
)
# Matches line ending with a price like "19,99B", "1,79 A", "2,45 1", "-0,50", "4,98 €", "4.86 EUR"
_ITEM_LINE_RE = re.compile(
    r"^(?P<name>.+?)\s+(?:(?:EUR|€)\s*)?(?P<sign>[−-])?\s*(?P<price>\d{1,5}[.,]\d{2})(?P<trail_sign>[−-])?\s*(?:EUR|€|[A-Z1-9])?\s*$",
    re.IGNORECASE,
)
# Matches a 2-line quantity/weight calculation line like "2 x 1,19  2,38 A" or "0,450 kg x 2,99  1,35 A"
_ITEM_QTY_SUBLINE_RE = re.compile(
    r"^\s*(?:\d+(?:[.,]\d+)?\s*(?:kg|g|l|ml|stk|st\.?)?\s*[x×*]\s*\d+[.,]\d{2})\s+(?:(?:EUR|€)\s*)?(?P<price>\d{1,5}[.,]\d{2})\s*(?:EUR|€|[A-Z1-9])?\s*$",
    re.IGNORECASE,
)
# Pure separator / metadata line (not a product title)
_NON_NAME_LINE_RE = re.compile(
    r"^[\d\s.,:/\-_=*#€$]+$|^(?:eur|chf|usd|sco|rechnung|kassenbon|beleg|receipt\b.*)$",
    re.IGNORECASE,
)
_GENERIC_HEADER = re.compile(
    r"\b(?:rechnung|kassa|kasse|kassenbon|kassabon|kopie|beleg|filiale|datum|zeit|sco|"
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


def extract_amount(text: str, trace: list[str] | None = None) -> float | None:
    """Extract the receipt total amount from OCR text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    candidates: list[tuple[float, str]] = []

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
                candidates.append((val, search_line))
                continue

        bare_matches = list(_BARE_AMOUNT.finditer(search_line))
        if bare_matches:
            val = _parse_number(bare_matches[-1].group(1))
            if val is not None:
                candidates.append((val, search_line))

    if candidates:
        val, src_line = candidates[-1]
        if trace is not None:
            trace.append(f"amount={val} (matched total line: {src_line!r})")
        return val

    # Fallback: if there is exactly one EUR-marked amount anywhere in the receipt
    all_eur = [
        (_parse_number(m.group(1) or m.group(2)), m.group(0))
        for m in _EUR_AMOUNT.finditer(text)
    ]
    all_eur = [(v, s) for v, s in all_eur if v is not None]
    if len(all_eur) == 1:
        val, raw_match = all_eur[0]
        if trace is not None:
            trace.append(f"amount={val} (single EUR amount fallback: {raw_match!r})")
        return val

    if trace is not None:
        trace.append("amount=None (no total line matched)")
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


def extract_date_and_time(
    text: str, trace: list[str] | None = None
) -> tuple[str | None, str | None]:
    """Extract purchase date (YYYY-MM-DD) and time (HH:MM) from OCR text."""
    found_date: str | None = None
    found_time: str | None = None
    date_src: str | None = None
    time_src: str | None = None

    for line in text.splitlines():
        line_date: str | None = None
        line_time: str | None = None
        matched_token: str | None = None

        m_iso_glued = _DATE_ISO_GLUED_TIME.search(line)
        if m_iso_glued:
            line_date = _valid_date(int(m_iso_glued.group(1)), int(m_iso_glued.group(2)), int(m_iso_glued.group(3)))
            if line_date:
                matched_token = m_iso_glued.group(0)
                line_time = f"{int(m_iso_glued.group(4)):02d}:{m_iso_glued.group(5)}"

        if not line_date:
            m_dmy_glued = _DATE_DMY_GLUED_TIME.search(line)
            if m_dmy_glued and not (m_dmy_glued.group(2) == "," and m_dmy_glued.group(4) == ","):
                line_date = _valid_date(int(m_dmy_glued.group(5)), int(m_dmy_glued.group(3)), int(m_dmy_glued.group(1)))
                if line_date:
                    matched_token = m_dmy_glued.group(0)
                    line_time = f"{int(m_dmy_glued.group(6)):02d}:{m_dmy_glued.group(7)}"

        if not line_date:
            m_iso = _DATE_ISO.search(line)
            if m_iso:
                line_date = _valid_date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
                if line_date:
                    matched_token = m_iso.group(0)

        if not line_date:
            for m_dmy in _DATE_DMY.finditer(line):
                sep1, sep2 = m_dmy.group(2), m_dmy.group(4)
                # Require at least one standard date separator (avoid matching e.g. "1,2,3")
                if sep1 == "," and sep2 == ",":
                    continue
                cand = _valid_date(int(m_dmy.group(5)), int(m_dmy.group(3)), int(m_dmy.group(1)))
                if cand:
                    line_date = cand
                    matched_token = m_dmy.group(0)
                    break

        if not line_date:
            m_txt = _DATE_TEXT_MONTH.search(line)
            if m_txt:
                month = _MONTH_MAP.get(m_txt.group(2).lower())
                if month:
                    cand = _valid_date(int(m_txt.group(3)), month, int(m_txt.group(1)))
                    if cand:
                        line_date = cand
                        matched_token = m_txt.group(0)

        if line_date and not found_date:
            found_date = line_date
            date_src = f"{matched_token!r} on line {line.strip()!r}"
            if line_time:
                found_time = line_time
                time_src = f"{line_time!r} glued to date"
            else:
                m_time = _TIME_RE.search(line)
                if m_time:
                    found_time = f"{int(m_time.group(1)):02d}:{m_time.group(2)}"
                    time_src = f"{m_time.group(0)!r} on date line"

    if not found_time:
        m_time = _TIME_RE.search(text)
        if m_time:
            found_time = f"{int(m_time.group(1)):02d}:{m_time.group(2)}"
            time_src = f"{m_time.group(0)!r}"

    if trace is not None:
        trace.append(
            f"date={found_date} (matched {date_src})"
            if found_date
            else "date=None (no valid date pattern matched)"
        )
        trace.append(
            f"time={found_time} (matched {time_src})"
            if found_time
            else "time=None (no HH:MM pattern matched)"
        )

    return found_date, found_time


def extract_store_name(text: str, trace: list[str] | None = None) -> str | None:
    """Detect known store name (header first, then full text) or clean header line from OCR text."""
    heading = text[:800]
    for name, pattern in _KNOWN_STORES:
        m = pattern.search(heading)
        if m:
            if trace is not None:
                trace.append(f"store_name={name!r} (known store match in header: {m.group(0)!r})")
            return name

    # If the top logo was an image (common in digital PDFs like dm), check full text/footer
    if len(text) > 800:
        for name, pattern in _KNOWN_STORES:
            m = pattern.search(text)
            if m:
                if trace is not None:
                    trace.append(f"store_name={name!r} (known store match in body/footer: {m.group(0)!r})")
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
        if trace is not None:
            trace.append(f"store_name={line!r} (header line fallback)")
        return line

    if trace is not None:
        trace.append("store_name=None (no known store or clean header line)")
    return None


def _strip_loyalty_lines(text: str) -> str:
    """Remove loyalty/customer card lines (and the following masked-number line) before payment card detection."""
    lines = text.splitlines()
    kept: list[str] = []
    skip_next = False
    for line in lines:
        if _LOYALTY_CARD_LINE.search(line):
            skip_next = True
            continue
        if skip_next:
            skip_next = False
            # Skip immediately following line if it's just a masked loyalty card number
            if re.search(r"(?:\*{3,}|[xX]{3,}|#{3,}|•{3,}|\.{3,})[ \t]*\d{4}\b", line):
                continue
        kept.append(line)
    return "\n".join(kept)


def extract_payment_info(
    text: str, trace: list[str] | None = None
) -> tuple[str | None, str | None]:
    """Extract payment_method ('card' | 'cash' | None) and card_last_four."""
    payment_text = _strip_loyalty_lines(text)

    last_four: str | None = None
    last4_match: str | None = None
    for pat in _CARD_LAST4_PATTERNS:
        m = pat.search(payment_text)
        if m:
            last_four = m.group(1)
            last4_match = m.group(0)
            break

    card_m = _CARD_KEYWORDS.search(payment_text)
    cash_m = _CASH_KEYWORDS.search(payment_text)

    method: str | None = None
    if last_four and (card_m or not cash_m):
        method = "card"
    elif cash_m:
        # Prefer explicit cash match (e.g. "Bar 50.00", "Rückgeld") over incidental card words
        # or loyalty/unattributed masked numbers when no payment card keyword was found.
        method = "cash"
        last_four = None
    elif card_m:
        method = "card"

    if trace is not None:
        cash_str = cash_m.group(0) if cash_m else None
        card_str = card_m.group(0) if card_m else None
        trace.append(
            f"payment_method={method!r}, card_last_four={last_four!r} "
            f"(cash_match={cash_str!r}, card_match={card_str!r}, last4_match={last4_match!r})"
        )

    return method, last_four


def extract_line_items(
    text: str,
    total_amount: float | None = None,
    log_trace: bool = False,
) -> list[dict[str, Any]]:
    """
    Deterministically extract individual line items `[{"name": ..., "price": ...}]`
    from Austrian/German/English receipt OCR text or structured poller text.

    - Handles trailing tax letters/digits (e.g. `19,99B`, `1,79 A`, `2,45 1`).
    - Handles 2-line quantity items (product name on line N, `2 x 1,19  2,38 A` on line N+1).
    - Folds immediately-following negative discount lines (`Preisvorteil -0,50`, `Rabatt -0,20`)
      into the preceding item so discounts travel with that item when splitting.
    - Stops at receipt total / payment / VAT summary sections.
    """
    if not text or not text.strip():
        return []

    items: list[dict[str, Any]] = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    prev_orphan_name: str | None = None
    max_price = (total_amount * 1.5 + 1.0) if (total_amount and total_amount > 0) else 50000.0

    for line in lines:
        # Once we have started collecting items, stop at total/payment/VAT sections
        if _ITEM_STOP_LINE.search(line):
            if items:
                break
            prev_orphan_name = None
            continue

        # Skip dates, store headers, tax/terminal metadata, pure separator lines
        if (
            _ITEM_IGNORE_LINE.search(line)
            or _DATE_ISO.search(line)
            or _DATE_DMY.search(line)
            or _DATE_TEXT_MONTH.search(line)
            or _TIME_RE.search(line)
        ):
            prev_orphan_name = None
            continue

        # Check 2-line quantity calculation subline (e.g. "2 x 1,19  2,38 A")
        m_qty = _ITEM_QTY_SUBLINE_RE.match(line)
        if m_qty and prev_orphan_name:
            val = _parse_number(m_qty.group("price"))
            if val is not None and 0.01 <= val <= max_price:
                items.append({"name": prev_orphan_name, "price": round(val, 2)})
                prev_orphan_name = None
                continue

        m = _ITEM_LINE_RE.match(line)
        if m:
            raw_name = m.group("name").strip(" *•-=|_:\t")
            raw_price = m.group("price")
            is_negative = bool(m.group("sign") or m.group("trail_sign"))
            val = _parse_number(raw_price)

            if val is None or val <= 0 or val > max_price:
                prev_orphan_name = None
                continue

            # Ignore lines whose "name" has almost no letters (e.g. "10% 1,14 11,36 12,50" or street/zip)
            letter_count = sum(1 for ch in raw_name if ch.isalpha())
            if letter_count < 2 or _NON_NAME_LINE_RE.match(raw_name):
                prev_orphan_name = None
                continue

            # Ignore address / postal lines like "1100 Wien"
            if re.match(r"^\d{4,5}\s+[A-Za-zÄÖÜäöüß]", raw_name):
                prev_orphan_name = None
                continue

            signed_val = round(-val if is_negative else val, 2)

            # Fold immediately-following negative discount line into the previous item
            if is_negative and items and _ITEM_DISCOUNT_LINE.search(raw_name):
                prev_item = items[-1]
                new_price = round(prev_item["price"] + signed_val, 2)
                if new_price >= 0:
                    prev_item["price"] = new_price
                    prev_item["name"] = f"{prev_item['name']} ({signed_val:.2f})"
                    prev_orphan_name = None
                    continue

            # Strip trailing unit-price fragments if OCR put "2 x 1,19" at end of name
            clean_name = re.sub(r"\s{2,}", " ", raw_name).strip()
            items.append({"name": clean_name, "price": signed_val})
            prev_orphan_name = None
            continue

        # Remember a clean text line in case the very next line is a quantity/price subline
        letters = sum(1 for ch in line if ch.isalpha())
        digits = sum(1 for ch in line if ch.isdigit())
        if (
            letters >= 3
            and digits <= letters
            and len(line) <= 60
            and not _GENERIC_HEADER.search(line)
            and not _NON_NAME_LINE_RE.match(line)
            and not re.match(r"^\d{4,5}\s+", line)
        ):
            prev_orphan_name = line
        else:
            prev_orphan_name = None

    if log_trace:
        item_sum = round(sum(it["price"] for it in items), 2)
        print(f"[RegexParser] line_items={len(items)} (sum={item_sum:.2f})")

    return items


def parse_receipt_text(text: str, log_trace: bool = False) -> dict[str, Any]:
    """Deterministically parse core fields from OCR receipt text."""
    if not text or not text.strip():
        return {}

    trace: list[str] | None = [] if log_trace else None
    amount = extract_amount(text, trace=trace)
    date_str, time_str = extract_date_and_time(text, trace=trace)
    store_name = extract_store_name(text, trace=trace)
    payment_method, card_last_four = extract_payment_info(text, trace=trace)
    tx_type = "transfer" if _ATM_KEYWORDS.search(text) else None

    if trace is not None:
        if tx_type:
            trace.append(f"transaction_type={tx_type!r}")
        for entry in trace:
            print(f"[RegexParser] {entry}")

    return {
        "amount": amount,
        "date": date_str,
        "time": time_str,
        "store_name": store_name,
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
    parsed = parse_receipt_text(ocr_text, log_trace=True)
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
