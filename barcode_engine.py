"""
barcode_engine.py — Zero-Dependency Linear Barcode (EAN-13 & Code-128B) SVG & Print Sheet Engine
------------------------------------------------------------------------------------------------
Generates authentic, physically scannable vector SVG barcodes (EAN-13 with full L/G/R parity
and Code-128B for arbitrary alphanumeric SKUs/batch numbers), thermal/A4 printable label sheets,
and physical hardware barcode scanner diagnostics.
"""

import html
import re

# ── EAN-13 Encoding Tables (ISO/IEC 15420) ───────────────────────────
_EAN_L = {
    "0": "0001101", "1": "0011001", "2": "0010011", "3": "0111101", "4": "0100011",
    "5": "0110001", "6": "0101111", "7": "0111011", "8": "0110111", "9": "0001011",
}
_EAN_G = {
    "0": "0100111", "1": "0110011", "2": "0011011", "3": "0100001", "4": "0011101",
    "5": "0111001", "6": "0000101", "7": "0010001", "8": "0001001", "9": "0010111",
}
_EAN_R = {
    "0": "1110010", "1": "1100110", "2": "1101100", "3": "1000010", "4": "1011100",
    "5": "1001110", "6": "1010000", "7": "1000100", "8": "1001000", "9": "1110100",
}
_EAN_FIRST_PARITY = {
    "0": "LLLLLL", "1": "LLGLGG", "2": "LLGGLG", "3": "LLGGGL", "4": "LGLLGG",
    "5": "LGGLLG", "6": "LGGGLL", "7": "LGLGLG", "8": "LGLGGL", "9": "LGGLGL",
}

# ── Code-128B Patterns (107 codes: bar/space widths summing to 11, Stop=13) ──
_CODE128_PATTERNS = [
    "212222", "222122", "222221", "121223", "121322", "131222", "122213", "122312",
    "132212", "221213", "221312", "231212", "112232", "122132", "122231", "113222",
    "123122", "123221", "223211", "221132", "221231", "213212", "223112", "312131",
    "311222", "321122", "321221", "312212", "322112", "322211", "212123", "212321",
    "232121", "111323", "131123", "131321", "112313", "132113", "132311", "211313",
    "231113", "231311", "112133", "112331", "132131", "113123", "113321", "133121",
    "313121", "211331", "231131", "213113", "213311", "213131", "311123", "311321",
    "331121", "312113", "312311", "332111", "314111", "221411", "431111", "111224",
    "111422", "121124", "121421", "141122", "141221", "112214", "112412", "122114",
    "122411", "142112", "142211", "241211", "221114", "413111", "241112", "134111",
    "111242", "121142", "121241", "114212", "124112", "124211", "411212", "421112",
    "421211", "212141", "214121", "412121", "111143", "111341", "131141", "114113",
    "114311", "411113", "411311", "113141", "114131", "311141", "411131",
    "211412",  # 103: Start A
    "211214",  # 104: Start B
    "211232",  # 105: Start C
    "2331112", # 106: Stop
]


def compute_ean13_check_digit(first_12_digits: str) -> str:
    """Compute ISO/IEC 15420 EAN-13 check digit from 12 numeric digits."""
    s = re.sub(r"\D", "", str(first_12_digits or ""))
    if len(s) != 12:
        raise ValueError("EAN-13 body must contain exactly 12 digits.")
    total = sum((3 if i % 2 else 1) * int(ch) for i, ch in enumerate(s))
    return str((10 - (total % 10)) % 10)


def is_valid_ean13(code: str) -> tuple[bool, str | None]:
    """Validate a 13-digit EAN-13 barcode and return (is_valid, expected_check_digit)."""
    clean = str(code or "").strip()
    if not clean.isdigit() or len(clean) != 13:
        return False, None
    expected = compute_ean13_check_digit(clean[:12])
    return (clean[-1] == expected), expected


def encode_ean13_bits(code: str) -> str:
    """Return 95-module binary bitstring ('1'=bar, '0'=space) for a valid 13-digit EAN-13."""
    valid, _ = is_valid_ean13(code)
    if not valid:
        raise ValueError(f"Invalid EAN-13 code: {code}")
    digits = code.strip()
    first = digits[0]
    parity = _EAN_FIRST_PARITY[first]
    bits = ["101"]  # Left guard
    for i in range(6):
        d = digits[1 + i]
        bits.append(_EAN_L[d] if parity[i] == "L" else _EAN_G[d])
    bits.append("01010")  # Center guard
    for i in range(6):
        d = digits[7 + i]
        bits.append(_EAN_R[d])
    bits.append("101")  # Right guard
    return "".join(bits)


def encode_code128b_bits(text: str) -> str:
    """Return binary bitstring ('1'=bar, '0'=space) using Code-128 Set B."""
    clean = "".join(ch if 32 <= ord(ch) <= 126 else "_" for ch in str(text or "GP"))
    if not clean:
        clean = "GP"
    codes = [104]  # Start B
    checksum = 104
    for idx, ch in enumerate(clean, start=1):
        val = ord(ch) - 32
        codes.append(val)
        checksum += idx * val
    codes.append(checksum % 103)
    codes.append(106)  # Stop

    bits = []
    for sym in codes:
        pat = _CODE128_PATTERNS[sym]
        for pos, width_ch in enumerate(pat):
            bit = "1" if (pos % 2 == 0) else "0"
            bits.append(bit * int(width_ch))
    return "".join(bits)


def render_barcode_svg(code: str, width: int = 210, height: int = 56, show_text: bool = True) -> str:
    """
    Render a crisp, scannable vector SVG barcode.
    Uses ISO EAN-13 for valid 13-digit codes and Code-128B for SKUs, batch codes, or custom strings.
    """
    raw = str(code or "").strip() or "000000"
    ean_ok, _ = is_valid_ean13(raw)
    if ean_ok:
        bits = encode_ean13_bits(raw)
        symbology = "EAN-13"
    else:
        bits = encode_code128b_bits(raw)
        symbology = "CODE-128B"

    quiet_modules = 8
    total_modules = len(bits) + quiet_modules * 2
    module_w = max(width / total_modules, 1.0)
    bar_h = height - (14 if show_text else 4)

    # Merge adjacent '1' runs into single crisp <rect> elements
    rects = []
    i = 0
    while i < len(bits):
        if bits[i] == "1":
            j = i
            while j < len(bits) and bits[j] == "1":
                j += 1
            x = round((quiet_modules + i) * module_w, 2)
            rw = round((j - i) * module_w, 2)
            # Slightly taller guard bars for classic EAN-13 aesthetics
            h = bar_h + 4 if (ean_ok and (i < 3 or 45 <= i <= 49 or i >= 92)) else bar_h
            rects.append(f'<rect x="{x}" y="2" width="{rw}" height="{h:.1f}" fill="#0b1c30"/>')
            i = j
        else:
            i += 1

    text_el = ""
    if show_text:
        safe_txt = html.escape(raw)
        text_el = (
            f'<text x="{width / 2:.1f}" y="{height - 2}" text-anchor="middle" '
            f'font-family="Consolas,monospace" font-size="10.5" font-weight="700" '
            f'letter-spacing="1.2" fill="#0b1c30">{safe_txt}</text>'
        )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'width="{width}" height="{height}" data-symbology="{symbology}" role="img" aria-label="Barcode {html.escape(raw)}">'
        f'<rect width="{width}" height="{height}" fill="#ffffff"/>'
        f'{"".join(rects)}{text_el}</svg>'
    )


def render_label_sheet_html(
    label_items: list[dict],
    layout: str = "grid",
    store_name: str = "GroceryPro Enterprise",
    show_price: bool = True,
    show_batch: bool = True,
    show_expiry: bool = True,
) -> str:
    """
    Build a print-ready HTML barcode sticker sheet supporting:
    - layout='grid' (A4 3-column shelf & sticker label sheet)
    - layout='thermal' (50x25mm single-column roll printer)
    """
    is_thermal = str(layout or "grid").strip().lower() == "thermal"
    cards_html = []

    for item in label_items:
        copies = min(max(int(item.get("copies", 1) or 1), 1), 60)
        name = html.escape(str(item.get("display_name") or item.get("name") or "Product").strip())
        sku = html.escape(str(item.get("sku") or "").strip())
        code = str(item.get("barcode") or item.get("sku") or item.get("name") or "000000").strip()
        price = float(item.get("price") or 0.0)
        batch_no = html.escape(str(item.get("batch_number") or "").strip())
        expiry = html.escape(str(item.get("expiry_date") or "").strip())
        cat = html.escape(str(item.get("category") or "General").strip())

        svg = render_barcode_svg(code, width=196 if is_thermal else 206, height=50 if is_thermal else 54, show_text=True)
        meta_parts = []
        if sku:
            meta_parts.append(f"SKU: {sku}")
        if show_batch and batch_no:
            meta_parts.append(f"Lot: {batch_no}")
        if show_expiry and expiry:
            meta_parts.append(f"Exp: {expiry}")
        meta_line = " &middot; ".join(meta_parts) if meta_parts else cat

        price_html = f'<div class="lbl-price">MRP ₹{price:,.2f}</div>' if show_price else ""
        card = (
            f'<div class="label-card">'
            f'  <div class="lbl-head"><span class="lbl-store">{html.escape(store_name)}</span>{price_html}</div>'
            f'  <div class="lbl-name">{name}</div>'
            f'  <div class="lbl-svg">{svg}</div>'
            f'  <div class="lbl-meta">{meta_line}</div>'
            f'</div>'
        )
        for _ in range(copies):
            cards_html.append(card)

    total_labels = len(cards_html)
    grid_css = (
        "display:flex;flex-direction:column;align-items:center;gap:8px;"
        if is_thermal
        else "display:grid;grid-template-columns:repeat(3,minmax(220px,1fr));gap:12px;"
    )
    card_w = "width:230px;page-break-after:always;" if is_thermal else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Barcode Labels Print Sheet ({total_labels} labels)</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ font-family: Arial, Helvetica, sans-serif; margin: 0; padding: 18px; background: #f3f6f4; color: #0b1c30; }}
    .toolbar {{ max-width: 960px; margin: 0 auto 16px; background: #064e3b; color: #fff; padding: 12px 18px; border-radius: 10px; display: flex; align-items: center; justify-content: space-between; gap: 12px; }}
    .toolbar-btn {{ background: #95f8a7; color: #05381b; border: none; border-radius: 8px; padding: 8px 16px; font-weight: 700; cursor: pointer; font-size: 13px; }}
    .sheet {{ max-width: 960px; margin: 0 auto; {grid_css} }}
    .label-card {{ background: #fff; border: 1px dashed #94a3b8; border-radius: 8px; padding: 10px 12px; display: flex; flex-direction: column; align-items: center; {card_w} }}
    .lbl-head {{ width: 100%; display: flex; justify-content: space-between; align-items: center; font-size: 10px; color: #475569; margin-bottom: 3px; }}
    .lbl-store {{ font-weight: 700; text-transform: uppercase; letter-spacing: .04em; }}
    .lbl-price {{ font-weight: 800; font-size: 12px; color: #006d30; }}
    .lbl-name {{ width: 100%; font-size: 12.5px; font-weight: 700; text-align: center; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-bottom: 4px; }}
    .lbl-svg {{ display: flex; justify-content: center; width: 100%; }}
    .lbl-meta {{ font-size: 9.5px; color: #475569; margin-top: 3px; text-align: center; font-family: Consolas, monospace; }}
    @media print {{
      body {{ background: #fff; padding: 0; }}
      .toolbar {{ display: none; }}
      .label-card {{ border: 1px solid #cbd5e1; break-inside: avoid; }}
    }}
  </style>
</head>
<body>
  <div class="toolbar">
    <div>
      <strong>GroceryPro Barcode Label Print Sheet</strong> &bull; {total_labels} Label(s) &bull; Mode: {'Thermal 50x25mm Roll' if is_thermal else 'A4 Sticky Grid'}
    </div>
    <button class="toolbar-btn" onclick="window.print()">Print Labels</button>
  </div>
  <div class="sheet">{"".join(cards_html)}</div>
</body>
</html>"""


def analyze_scanner_input(code: str, intervals_ms=None, scan_duration_ms=None) -> dict:
    """Analyze scanned payload symbology, EAN-13 checksum integrity, and HID burst telemetry."""
    clean = str(code or "").strip()
    ean_ok, expected_chk = is_valid_ean13(clean)
    if clean.isdigit() and len(clean) == 13:
        symbology = "EAN-13"
        checksum_status = "VALID" if ean_ok else f"INVALID_CHECKSUM (expected {expected_chk})"
    elif clean.isdigit() and len(clean) == 12:
        symbology = "UPC-A (12-digit)"
        checksum_status = "NUMERIC_12"
    else:
        symbology = "CODE-128 / SKU"
        checksum_status = "ALPHANUMERIC"

    clean_intervals = []
    if isinstance(intervals_ms, list):
        for val in intervals_ms:
            try:
                f = float(val)
                if 0 <= f <= 5000:
                    clean_intervals.append(f)
            except (TypeError, ValueError):
                pass

    avg_interval = round(sum(clean_intervals) / len(clean_intervals), 2) if clean_intervals else None
    max_interval = round(max(clean_intervals), 2) if clean_intervals else None
    is_hardware_burst = bool(avg_interval is not None and avg_interval <= 80.0)
    try:
        dur = float(scan_duration_ms) if scan_duration_ms is not None else (sum(clean_intervals) if clean_intervals else None)
    except (TypeError, ValueError):
        dur = None

    return {
        "code": clean,
        "length": len(clean),
        "symbology": symbology,
        "checksum_valid": True if symbology != "EAN-13" else ean_ok,
        "checksum_status": checksum_status,
        "expected_check_digit": expected_chk,
        "is_hardware_burst": is_hardware_burst,
        "avg_keystroke_interval_ms": avg_interval,
        "max_keystroke_interval_ms": max_interval,
        "scan_duration_ms": round(dur, 2) if dur is not None else None,
    }
