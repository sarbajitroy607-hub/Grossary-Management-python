"""
xlsx_exporter.py — Zero-Dependency Native Excel (.xlsx) Workbook Generator
--------------------------------------------------------------------------
Builds standards-compliant Office Open XML (.xlsx) multi-sheet workbooks
using only Python's standard library (zipfile, io, xml.sax.saxutils).
Supports styled headers, currency formatting (INR), percentage formatting,
auto-column sizing, and multi-worksheet financial reporting.
"""

import io
import zipfile
from xml.sax.saxutils import escape


def _col_letter(col_idx: int) -> str:
    """Convert 1-based column index to Excel column letter (1 -> A, 27 -> AA)."""
    res = ""
    while col_idx > 0:
        col_idx, rem = divmod(col_idx - 1, 26)
        res = chr(65 + rem) + res
    return res


def _is_number(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def build_xlsx_workbook(sheets):
    """
    Build a multi-sheet .xlsx file in memory and return raw bytes.

    Each entry in `sheets` is a dict:
      {
        "title": "Sheet Name",          # <= 31 chars
        "headers": ["Col1", "Col2"],    # optional header row (styled bold)
        "rows": [[val1, val2], ...],    # data rows
        "currency_cols": [2, 3],        # optional 0-based column indices for INR currency format
        "percent_cols": [4],            # optional 0-based column indices for % format (expecting 0..100 values converted or numeric)
      }
    """
    if not sheets:
        sheets = [{"title": "Report", "headers": ["Notice"], "rows": [["No data"]]}]

    sanitized_sheets = []
    used_names = set()
    for idx, s in enumerate(sheets, start=1):
        raw_title = str(s.get("title") or f"Sheet{idx}").strip()
        for ch in ('\\', '/', '*', '?', ':', '[', ']'):
            raw_title = raw_title.replace(ch, '-')
        title = raw_title[:31] or f"Sheet{idx}"
        base = title
        suffix = 1
        while title in used_names:
            tag = f"_{suffix}"
            title = f"{base[:31 - len(tag)]}{tag}"
            suffix += 1
        used_names.add(title)
        sanitized_sheets.append({
            "title": title,
            "headers": s.get("headers") or [],
            "rows": s.get("rows") or [],
            "currency_cols": set(s.get("currency_cols") or []),
            "percent_cols": set(s.get("percent_cols") or []),
        })

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # 1. [Content_Types].xml
        sheet_overrides = "\n".join(
            f'  <Override PartName="/xl/worksheets/sheet{i}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sanitized_sheets) + 1)
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
            '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
            '  <Default Extension="xml" ContentType="application/xml"/>\n'
            '  <Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>\n'
            '  <Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>\n'
            f'{sheet_overrides}\n'
            '</Types>'
        )
        zf.writestr("[Content_Types].xml", content_types.encode("utf-8"))

        # 2. _rels/.rels
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            '  <Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>\n'
            '</Relationships>'
        )
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))

        # 3. xl/workbook.xml & xl/_rels/workbook.xml.rels
        sheets_xml = "\n".join(
            f'    <sheet name="{escape(sh["title"])}" sheetId="{i}" r:id="rId{i}"/>'
            for i, sh in enumerate(sanitized_sheets, start=1)
        )
        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">\n'
            '  <sheets>\n'
            f'{sheets_xml}\n'
            '  </sheets>\n'
            '</workbook>'
        )
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))

        wb_rels_items = [
            f'  <Relationship Id="rId{i}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sanitized_sheets) + 1)
        ]
        wb_rels_items.append(
            f'  <Relationship Id="rId{len(sanitized_sheets) + 1}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            f'Target="styles.xml"/>'
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
            + "\n".join(wb_rels_items) + "\n"
            '</Relationships>'
        )
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels.encode("utf-8"))

        # 4. xl/styles.xml
        # style 0: default text/number
        # style 1: header (bold white on #006D30 dark green)
        # style 2: INR currency (#,##0.00)
        # style 3: bold label / total
        # style 4: percentage 0.0"%"
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">\n'
            '  <numFmts count="2">\n'
            '    <numFmt numFmtId="164" formatCode="&#8377;#,##0.00"/>\n'
            '    <numFmt numFmtId="165" formatCode="0.00&quot;%&quot;"/>\n'
            '  </numFmts>\n'
            '  <fonts count="3">\n'
            '    <font><sz val="11"/><name val="Calibri"/></font>\n'
            '    <font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>\n'
            '    <font><b/><sz val="11"/><color rgb="FF0B1C30"/><name val="Calibri"/></font>\n'
            '  </fonts>\n'
            '  <fills count="3">\n'
            '    <fill><patternFill patternType="none"/></fill>\n'
            '    <fill><patternFill patternType="gray125"/></fill>\n'
            '    <fill><patternFill patternType="solid"><fgColor rgb="FF006D30"/></patternFill></fill>\n'
            '  </fills>\n'
            '  <borders count="2">\n'
            '    <border><left/><right/><top/><bottom/><diagonal/></border>\n'
            '    <border>\n'
            '      <left style="thin"><color rgb="FFD1D5DB"/></left>\n'
            '      <right style="thin"><color rgb="FFD1D5DB"/></right>\n'
            '      <top style="thin"><color rgb="FFD1D5DB"/></top>\n'
            '      <bottom style="thin"><color rgb="FFD1D5DB"/></bottom>\n'
            '    </border>\n'
            '  </borders>\n'
            '  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>\n'
            '  <cellXfs count="5">\n'
            '    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0"/>\n'
            '    <xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1"/>\n'
            '    <xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>\n'
            '    <xf numFmtId="0" fontId="2" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1"/>\n'
            '    <xf numFmtId="165" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>\n'
            '  </cellXfs>\n'
            '</styleSheet>'
        )
        zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))

        # 5. Worksheets
        for i, sh in enumerate(sanitized_sheets, start=1):
            all_rows = []
            has_header = bool(sh["headers"])
            if has_header:
                all_rows.append(sh["headers"])
            all_rows.extend(sh["rows"])

            max_cols = max((len(r) for r in all_rows), default=1)
            col_widths = [12] * max_cols
            for r in all_rows:
                for c_idx, val in enumerate(r):
                    if val is not None:
                        col_widths[c_idx] = min(46, max(col_widths[c_idx], len(str(val)) + 4))

            cols_xml = "\n".join(
                f'    <col min="{idx + 1}" max="{idx + 1}" width="{w}" customWidth="1"/>'
                for idx, w in enumerate(col_widths)
            )

            row_chunks = []
            for r_num, row_vals in enumerate(all_rows, start=1):
                cells = []
                is_hdr = has_header and r_num == 1
                for c_idx, val in enumerate(row_vals):
                    ref = f"{_col_letter(c_idx + 1)}{r_num}"
                    if is_hdr:
                        cells.append(f'<c r="{ref}" t="inlineStr" s="1"><is><t>{escape(str(val or ""))}</t></is></c>')
                    elif _is_number(val):
                        if c_idx in sh["currency_cols"]:
                            style_id = 2
                        elif c_idx in sh["percent_cols"]:
                            style_id = 4
                        else:
                            style_id = 0
                        cells.append(f'<c r="{ref}" s="{style_id}"><v>{val}</v></c>')
                    else:
                        txt = "" if val is None else str(val)
                        # Clean control chars invalid in XML 1.0
                        txt = "".join(ch for ch in txt if ch in ("\t", "\n", "\r") or ord(ch) >= 32)
                        cells.append(f'<c r="{ref}" t="inlineStr" s="0"><is><t>{escape(txt)}</t></is></c>')
                row_chunks.append(f'    <row r="{r_num}">{"".join(cells)}</row>')

            freeze_xml = (
                '  <sheetViews><sheetView tabSelected="1" workbookViewId="0">'
                '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                '</sheetView></sheetViews>\n'
            ) if has_header else ''

            sheet_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">\n'
                f'{freeze_xml}'
                f'  <cols>\n{cols_xml}\n  </cols>\n'
                '  <sheetData>\n'
                + "\n".join(row_chunks) + "\n"
                '  </sheetData>\n'
                '</worksheet>'
            )
            zf.writestr(f"xl/worksheets/sheet{i}.xml", sheet_xml.encode("utf-8"))

    return buf.getvalue()
