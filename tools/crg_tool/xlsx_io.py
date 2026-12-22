"""Zero-dependency OpenXML (.xlsx) reader & rich styled writer.

Supports native Excel / WPS / LibreOffice features:
  - Merged color-coded group headers & section banners (<mergeCells>)
  - Native dropdown pickers (<dataValidation type="list">)
  - Native interactive cell tooltips (promptTitle / prompt on headers & data cells)
  - Frozen header panes, auto-fitted column widths, zebra striping
"""

from __future__ import annotations

import posixpath
import re
import math
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _col_to_index(col_letters: str) -> int:
    idx = 0
    for ch in col_letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def index_to_col(idx: int) -> str:
    idx += 1
    chars: list[str] = []
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _xml_attr(val: str) -> str:
    return escape(val, {'"': "&quot;", "\n": "&#10;", "\r": ""})


@dataclass
class FormulaCell:
    """OpenXML formula cell (formula without leading '=', plus pre-evaluated cached value)."""

    formula: str
    cached: Any = ""


@dataclass
class DataValidationRule:
    """OpenXML dataValidation rule (dropdown list, custom formula, and/or input prompt)."""

    sqref: str                       # e.g. "D4:D200" or "N3:U3"
    options: list[str] | None = None # Inline dropdown list ("A,B,C")
    formula_ref: str = ""            # Cell/formula range list (e.g. OFFSET('_Mode_Calc'!$BK$3,...))
    custom_formula: str = ""         # type="custom" validation formula (Excel expression)
    prompt_title: str = ""
    prompt: str = ""
    allow_custom: bool = False       # True -> non-blocking dropdown (user can pick OR type custom MHz)
    allow_blank: bool = True         # False -> allowBlank="0" (required for conditional-disable custom rules)
    error_style: str = ""            # "stop" | "warning" | "information" (auto-set if empty)
    error_title: str = ""
    error_msg: str = ""


@dataclass
class ConditionalFormatRule:
    """OpenXML expression-based conditional formatting rule."""

    sqref: str
    formula: str
    dxf_id: int
    priority: int
    stop_if_true: bool = False


@dataclass
class RichSheet:
    """Flexible worksheet specification for rich human-friendly workbooks."""

    name: str
    rows: list[tuple[int, list[Any]]] = field(default_factory=list)  # (style_id, values)
    merges: list[str] = field(default_factory=list)                  # e.g. ["A1:G1", "H1:L1"]
    validations: list[DataValidationRule] = field(default_factory=list)
    freeze_row: int = 1
    row_heights: dict[int, float] = field(default_factory=dict)      # 1-based row -> height
    col_style_override: dict[tuple[int, int], int] = field(default_factory=dict)  # (row_1b, col_0b) -> style_id
    auto_filter: str = ""                                            # e.g. "A2:N200"
    hidden: bool = False                                             # True -> state="hidden" helper sheet
    min_col_widths: dict[int, float] = field(default_factory=dict)   # optional 0-based col -> min width
    na_cf_sqref: str = ""                                            # Conditional-formatting range dimming "NA" cells
    cf_rules: list[ConditionalFormatRule] = field(default_factory=list)


def _extract_rich_text(el: ET.Element) -> str:
    """Extract cell text from <si> or <is>, ignoring East-Asian <rPh> phonetic runs."""
    t_direct = el.find(f"{{{_MAIN_NS}}}t")
    if t_direct is not None:
        return t_direct.text or ""
    parts: list[str] = []
    for r_el in el.findall(f"{{{_MAIN_NS}}}r"):
        t_el = r_el.find(f"{{{_MAIN_NS}}}t")
        if t_el is not None and t_el.text:
            parts.append(t_el.text)
    return "".join(parts)


def read_xlsx(path: str | Path, *, include_hidden: bool = False) -> dict[str, list[tuple[int, list[str]]]]:
    """Read an .xlsx workbook into {sheet_name: [(excel_row_num, [cell_str, ...]), ...]}.

    Hidden helper sheets (state="hidden" / "veryHidden") are skipped by default for speed.
    """
    xlsx_path = Path(path)
    if not xlsx_path.is_file():
        raise FileNotFoundError(f"Excel file not found: {xlsx_path}")

    with zipfile.ZipFile(xlsx_path, "r") as zf:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            sst_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in sst_root.findall(f"{{{_MAIN_NS}}}si"):
                shared_strings.append(_extract_rich_text(si))

        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))

        rel_map: dict[str, str] = {}
        for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
            rid = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "")
            if target.startswith("/"):
                target = posixpath.normpath(target.lstrip("/"))
            elif not target.startswith("xl/"):
                target = posixpath.normpath(f"xl/{target}")
            else:
                target = posixpath.normpath(target)
            rel_map[rid] = target

        result: dict[str, list[tuple[int, list[str]]]] = {}
        sheets_el = wb_root.find(f"{{{_MAIN_NS}}}sheets")
        if sheets_el is None:
            return result

        for sheet_el in sheets_el.findall(f"{{{_MAIN_NS}}}sheet"):
            name = sheet_el.attrib["name"]
            if not include_hidden and sheet_el.attrib.get("state", "visible") in {"hidden", "veryHidden"}:
                continue
            rid = sheet_el.attrib.get(f"{{{_REL_NS}}}id", "")
            sheet_path = rel_map.get(rid)
            if not sheet_path or sheet_path not in zf.namelist():
                continue

            sheet_root = ET.fromstring(zf.read(sheet_path))
            sheet_data = sheet_root.find(f"{{{_MAIN_NS}}}sheetData")
            rows_out: list[tuple[int, list[str]]] = []
            if sheet_data is None:
                result[name] = rows_out
                continue

            headers = []
            last_row_num = 0
            for row_el in sheet_data.findall(f"{{{_MAIN_NS}}}row"):
                r_attr = row_el.attrib.get("r")
                row_num = int(r_attr) if r_attr else (last_row_num + 1)
                last_row_num = row_num
                cell_map: dict[int, str] = {}
                header_errors = []
                max_col = -1

                for c_el in row_el.findall(f"{{{_MAIN_NS}}}c"):
                    ref = c_el.attrib.get("r", "")
                    m = _CELL_REF_RE.match(ref)
                    col_idx = _col_to_index(m.group(1)) if m else (max_col + 1)
                    max_col = max(max_col, col_idx)

                    cell_type = c_el.attrib.get("t", "")
                    val = ""
                    v_el = c_el.find(f"{{{_MAIN_NS}}}v")
                    if (
                        cell_type != "e"
                        and c_el.find(f"{{{_MAIN_NS}}}f") is not None
                        and name in {"1_Overview", "2_Clock_Tree", "3_Reset_Tree"}
                        and not (col_idx < len(headers) and headers[col_idx].lower().startswith("default freq"))
                    ):
                        if v_el is None:
                            raise ValueError(f"Uncached formula in {xlsx_path.name} sheet '{name}' cell {ref or row_num}")
                        v_txt = (v_el.text or "").strip()
                        if cell_type == "b":
                            if v_txt not in {"0", "1"}:
                                raise ValueError(
                                    f"Uncached or invalid boolean formula value in {xlsx_path.name} sheet '{name}' cell "
                                    f"{ref or f'row {row_num}'}: open and re-save the workbook in Excel/LibreOffice to evaluate formulas."
                                )
                        elif cell_type not in {"str", "s", "inlineStr"}:
                            if not v_txt:
                                raise ValueError(
                                    f"Uncached or empty formula value in {xlsx_path.name} sheet '{name}' cell "
                                    f"{ref or f'row {row_num}'}: open and re-save the workbook in Excel/LibreOffice to evaluate formulas."
                                )
                    if cell_type == "s":
                        if v_el is not None and v_el.text is not None:
                            s_idx = int(v_el.text)
                            if 0 <= s_idx < len(shared_strings):
                                val = shared_strings[s_idx]
                    elif cell_type == "inlineStr":
                        is_el = c_el.find(f"{{{_MAIN_NS}}}is")
                        if is_el is not None:
                            val = _extract_rich_text(is_el)
                    elif cell_type == "b":
                        val = "TRUE" if (v_el is not None and (v_el.text or "").strip() == "1") else "FALSE"
                    elif cell_type == "e":
                        err_tok = v_el.text if (v_el is not None and v_el.text) else "#ERR"
                        if name not in {"1_Overview", "2_Clock_Tree", "3_Reset_Tree"}:
                            continue
                        if not headers:
                            header_errors.append((ref, err_tok))
                            continue
                        if headers and (col_idx >= len(headers) or not headers[col_idx] or
                                        headers[col_idx].lower().startswith("default freq")):
                            continue
                        raise ValueError(
                            f"Excel formula error '{err_tok}' in {xlsx_path.name} sheet '{name}' cell {ref or f'row {row_num}'}"
                        )
                    else:
                        if v_el is not None:
                            val = v_el.text or ""

                    cell_map[col_idx] = val.strip()

                if max_col >= 0:
                    row_vals = [cell_map.get(i, "") for i in range(max_col + 1)]
                    if row_vals and row_vals[0].startswith("["):
                        headers = []
                    elif not headers and ((name == "1_Overview" and (header_errors or any(row_vals)) and not row_vals[0].startswith("#"))
                                          or (header_errors and row_num == 2 and name in {"2_Clock_Tree", "3_Reset_Tree"})
                                          or any(cell.lower() == "subsystem" for cell in row_vals)):
                        if header_errors:
                            ref, err_tok = header_errors[0]
                            raise ValueError(f"Excel formula error '{err_tok}' in {xlsx_path.name} sheet '{name}' header cell {ref}")
                        headers = row_vals
                    if any(v != "" for v in row_vals):
                        rows_out.append((row_num, row_vals))

            result[name] = rows_out

    return result


# Style IDs in styles.xml (60-30-10 calm slate palette):
#   0: Normal data cell          1: Primary Slate Header (#334155)
#   2: Muted Note / Hint row     3: Ultra-Light Zebra (#F8FAFC)
#   4: Section Banner (#1E293B)  5: Clock Group Banner (#263547)
#   6: Reset Group Banner        7: CSR/Info Group Banner (#475569)
#   8: Dropdown Data Cell        9: Clock Sub-Header (#3B4F66)
#  10: Reset Sub-Header         11: CSR/Info Sub-Header (#475569)


def write_rich_xlsx(path: str | Path, sheets: list[RichSheet]) -> None:
    """Write a rich styled .xlsx with merged headers, dropdown validations, and tooltips."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    shared_strings: list[str] = []
    ss_index: dict[str, int] = {}
    ss_total_refs = 0

    def intern(text: str) -> int:
        nonlocal ss_total_refs
        ss_total_refs += 1
        if text not in ss_index:
            ss_index[text] = len(shared_strings)
            shared_strings.append(text)
        return ss_index[text]

    sheet_xmls: list[tuple[str, str, bool]] = []
    has_any_formula = False

    for sh_idx, sh in enumerate(sheets):
        num_cols = max((len(vals) for _, vals in sh.rows), default=1)
        num_rows = max(len(sh.rows), 1)
        col_widths = [12.0] * num_cols
        for c_i, mw in sh.min_col_widths.items():
            if 0 <= c_i < num_cols:
                col_widths[c_i] = max(col_widths[c_i], mw)
        for r_idx, (st_id, vals) in enumerate(sh.rows, start=1):
            if st_id in (2, 4, 5, 6, 7):
                continue
            for c_idx, val in enumerate(vals):
                if c_idx < num_cols and val is not None:
                    raw_disp = val.cached if isinstance(val, FormulaCell) else val
                    s = str(raw_disp) if raw_disp is not None else ""
                    # For wrapped headers use longest line + generous padding so headers never clip
                    longest = max(s.splitlines(), key=len) if s else ""
                    disp_w = sum(2 if ord(ch) > 127 else 1 for ch in longest)
                    pad = 6 if st_id in (1, 9, 10, 11) else 4
                    col_widths[c_idx] = min(max(col_widths[c_idx], disp_w + pad), 56)

        cols_xml = "<cols>" + "".join(
            f'<col min="{i+1}" max="{i+1}" width="{w:.1f}" customWidth="1"/>'
            for i, w in enumerate(col_widths)
        ) + "</cols>"

        row_xml_parts: list[str] = []
        for r_idx, (row_style, vals) in enumerate(sh.rows, start=1):
            cell_parts: list[str] = []
            for c_idx, val in enumerate(vals):
                st_id = sh.col_style_override.get((r_idx, c_idx), row_style)
                ref = f"{index_to_col(c_idx)}{r_idx}"
                if isinstance(val, FormulaCell):
                    has_any_formula = True
                    f_xml = escape(val.formula)
                    if isinstance(val.cached, (int, float)) and not isinstance(val.cached, bool):
                        if isinstance(val.cached, float) and not math.isfinite(val.cached):
                            raise ValueError("Non-finite Excel numeric value")
                        cell_parts.append(f'<c r="{ref}" s="{st_id}"><f>{f_xml}</f><v>{val.cached}</v></c>')
                    else:
                        c_str = "" if val.cached is None else str(val.cached)
                        cell_parts.append(f'<c r="{ref}" t="str" s="{st_id}"><f>{f_xml}</f><v>{escape(c_str)}</v></c>')
                elif val is None or val == "":
                    cell_parts.append(f'<c r="{ref}" s="{st_id}"/>')
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
                    if isinstance(val, float) and not math.isfinite(val):
                        raise ValueError("Non-finite Excel numeric value")
                    cell_parts.append(f'<c r="{ref}" s="{st_id}"><v>{val}</v></c>')
                else:
                    s_id = intern(str(val))
                    cell_parts.append(f'<c r="{ref}" t="s" s="{st_id}"><v>{s_id}</v></c>')
            ht_val = sh.row_heights.get(r_idx)
            ht = f' ht="{ht_val:.1f}" customHeight="1"' if ht_val else ""
            row_xml_parts.append(f'<row r="{r_idx}"{ht}>{"".join(cell_parts)}</row>')

        # Sheet view & freeze panes (ECMA-376 CT_SheetView)
        tab_sel = ' tabSelected="1"' if (sh_idx == 0 and not sh.hidden) else ""
        if sh.freeze_row > 0:
            active_cell = f"A{sh.freeze_row + 1}"
            pane_xml = (
                f'<pane ySplit="{sh.freeze_row}" topLeftCell="{active_cell}" '
                'activePane="bottomLeft" state="frozen"/>'
                f'<selection pane="bottomLeft" activeCell="{active_cell}" sqref="{active_cell}"/>'
            )
        else:
            pane_xml = '<selection activeCell="A1" sqref="A1"/>'

        # Dimension
        dim_ref = f"A1:{index_to_col(num_cols - 1)}{num_rows}"

        # AutoFilter (MUST precede mergeCells per ECMA-376 CT_Worksheet XSD!)
        af_xml = f'<autoFilter ref="{sh.auto_filter}"/>' if sh.auto_filter else ""

        # Merged cells (MUST follow autoFilter and precede dataValidations)
        merges_xml = ""
        if sh.merges:
            merges_xml = (
                f'<mergeCells count="{len(sh.merges)}">'
                + "".join(f'<mergeCell ref="{m}"/>' for m in sh.merges)
                + "</mergeCells>"
            )

        # Native Data Validations (Dropdown Lists, Custom Rules & Hover/Click Prompt Tooltips)
        dv_xml = ""
        if sh.validations:
            dv_parts: list[str] = []
            for dv in sh.validations:
                has_list = bool(dv.options or dv.formula_ref)
                has_custom = bool(dv.custom_formula)
                attrs: list[str] = []
                if has_custom:
                    attrs.append('type="custom"')
                elif has_list:
                    attrs.append('type="list"')
                attrs.append('allowBlank="1"' if dv.allow_blank else 'allowBlank="0"')
                if dv.prompt_title or dv.prompt:
                    attrs.append('showInputMessage="1"')
                eff_err_style = dv.error_style or (
                    "information" if (has_list and dv.allow_custom) else ("stop" if (has_list or has_custom) else "")
                )
                if eff_err_style and eff_err_style != "stop":
                    attrs.append(f'errorStyle="{eff_err_style}"')
                elif eff_err_style == "stop" and has_custom:
                    attrs.append('errorStyle="stop"')
                if has_list or has_custom:
                    attrs.append('showErrorMessage="1"')
                if dv.prompt_title:
                    attrs.append(f'promptTitle="{_xml_attr(dv.prompt_title[:32])}"')
                if dv.prompt:
                    attrs.append(f'prompt="{_xml_attr(dv.prompt[:250])}"')
                if dv.error_title:
                    attrs.append(f'errorTitle="{_xml_attr(dv.error_title[:32])}"')
                if dv.error_msg:
                    attrs.append(f'error="{_xml_attr(dv.error_msg[:225])}"')
                attrs.append(f'sqref="{_xml_attr(dv.sqref)}"')
                if dv.custom_formula:
                    dv_parts.append(
                        f'<dataValidation {" ".join(attrs)}><formula1>{escape(dv.custom_formula)}</formula1></dataValidation>'
                    )
                elif dv.formula_ref:
                    dv_parts.append(
                        f'<dataValidation {" ".join(attrs)}><formula1>{escape(dv.formula_ref)}</formula1></dataValidation>'
                    )
                elif dv.options:
                    formula = '"' + ",".join(dv.options) + '"'
                    if len(formula) > 255:
                        raise ValueError(
                            f"Excel inline DataValidation exceeds 255-char OpenXML limit on {sh.name} {dv.sqref}"
                        )
                    dv_parts.append(
                        f'<dataValidation {" ".join(attrs)}><formula1>{escape(formula)}</formula1></dataValidation>'
                    )
                else:
                    dv_parts.append(f'<dataValidation {" ".join(attrs)}/>')
            dv_xml = f'<dataValidations count="{len(dv_parts)}">{"".join(dv_parts)}</dataValidations>'

        # Conditional formatting (MUST follow mergeCells and precede dataValidations!)
        cf_parts: list[str] = []
        if sh.cf_rules:
            by_sqref: dict[str, list[ConditionalFormatRule]] = {}
            for r_cf in sh.cf_rules:
                by_sqref.setdefault(r_cf.sqref, []).append(r_cf)
            for sq, rlist in by_sqref.items():
                rule_xmls: list[str] = []
                for r_cf in sorted(rlist, key=lambda x: x.priority):
                    stop_attr = ' stopIfTrue="1"' if r_cf.stop_if_true else ""
                    rule_xmls.append(
                        f'<cfRule type="expression" dxfId="{r_cf.dxf_id}" priority="{r_cf.priority}"{stop_attr}>'
                        f"<formula>{escape(r_cf.formula)}</formula></cfRule>"
                    )
                cf_parts.append(f'<conditionalFormatting sqref="{_xml_attr(sq)}">{"".join(rule_xmls)}</conditionalFormatting>\n')
        if sh.na_cf_sqref:
            na_prio = max((r_cf.priority for r_cf in sh.cf_rules), default=0) + 1
            cf_parts.append(
                f'<conditionalFormatting sqref="{_xml_attr(sh.na_cf_sqref)}">'
                f'<cfRule type="cellIs" dxfId="0" priority="{na_prio}" operator="equal">'
                '<formula>&quot;NA&quot;</formula>'
                "</cfRule></conditionalFormatting>\n"
            )
        cf_xml = "".join(cf_parts)

        # Strict ECMA-376 CT_Worksheet child order (Python 3.10+ compatible: no backslash in f-string expr)
        rows_joined = "\n".join(row_xml_parts)
        ws_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<worksheet xmlns="{_MAIN_NS}">\n'
            f'<dimension ref="{dim_ref}"/>\n'
            f'<sheetViews><sheetView{tab_sel} workbookViewId="0">{pane_xml}</sheetView></sheetViews>\n'
            '<sheetFormatPr defaultRowHeight="21"/>\n'
            f"{cols_xml}\n"
            f"<sheetData>\n{rows_joined}\n</sheetData>\n"
            f"{af_xml}"
            f"{merges_xml}"
            f"{cf_xml}"
            f"{dv_xml}"
            "</worksheet>"
        )
        sheet_xmls.append((sh.name, ws_xml, sh.hidden))

    def _solid_fill(argb: str) -> str:
        return f'<fill><patternFill patternType="solid"><fgColor rgb="{argb}"/><bgColor indexed="64"/></patternFill></fill>'

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<styleSheet xmlns="{_MAIN_NS}">'
        '<fonts count="4">'
        '<font><sz val="10"/><color rgb="FF1E293B"/><name val="Calibri"/></font>'
        '<font><b/><sz val="10"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        '<font><i/><sz val="9"/><color rgb="FF475569"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="12">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        + _solid_fill("FF334155")  # 2: Primary Slate Header
        + _solid_fill("FFF1F5F9")  # 3: Muted Cool Gray Note
        + _solid_fill("FFF8FAFC")  # 4: Ultra-Light Zebra
        + _solid_fill("FF1E293B")  # 5: Deep Charcoal Section Banner
        + _solid_fill("FF263547")  # 6: Steel Slate Clock Banner
        + _solid_fill("FF2D3748")  # 7: Slate-Indigo Reset Banner
        + _solid_fill("FF475569")  # 8: Neutral Slate Info Sub-Header
        + _solid_fill("FFEEF2F6")  # 9: Subtle Ice-Gray Dropdown Cell
        + _solid_fill("FF3B4F66")  # 10: Calm Steel-Blue Clock Header
        + _solid_fill("FF4A5568")  # 11: Calm Cool-Slate Reset Header
        + "</fills>"
        '<borders count="2">'
        "<border><left/><right/><top/><bottom/><diagonal/></border>"
        "<border>"
        '<left style="thin"><color rgb="FFDCE3EC"/></left>'
        '<right style="thin"><color rgb="FFDCE3EC"/></right>'
        '<top style="thin"><color rgb="FFDCE3EC"/></top>'
        '<bottom style="thin"><color rgb="FFDCE3EC"/></bottom>'
        "<diagonal/>"
        "</border>"
        "</borders>"
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="13">'
        # 0: Normal
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
        # 1: Navy Header
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>'
        # 2: Hint / Comment row
        '<xf numFmtId="0" fontId="2" fillId="3" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf>'
        # 3: Zebra data
        '<xf numFmtId="0" fontId="0" fillId="4" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
        # 4: Section Banner
        '<xf numFmtId="0" fontId="3" fillId="5" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
        # 5: Group Banner Clock (Dark Blue)
        '<xf numFmtId="0" fontId="3" fillId="6" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
        # 6: Group Banner Reset (Dark Violet)
        '<xf numFmtId="0" fontId="3" fillId="7" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
        # 7: Group Banner CSR/Info (Dark Teal)
        '<xf numFmtId="0" fontId="3" fillId="8" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
        # 8: Dropdown Data Cell (Soft Sky)
        '<xf numFmtId="0" fontId="0" fillId="9" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
        # 9: Sub-Header Clock (Blue)
        '<xf numFmtId="0" fontId="1" fillId="10" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
        # 10: Sub-Header Reset (Violet)
        '<xf numFmtId="0" fontId="1" fillId="11" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
        # 11: Sub-Header CSR/Info (Teal)
        '<xf numFmtId="0" fontId="1" fillId="8" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
        # 12: Text-formatted data cell (@ / numFmtId=49 — prevents Excel converting "2-8" to Date!)
        '<xf numFmtId="49" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment vertical="center"/></xf>'
        "</cellXfs>"
        '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        '<dxfs count="3">'
        '<dxf><font><i/><color rgb="FF94A3B8"/></font><fill><patternFill patternType="solid"><fgColor rgb="FFF1F5F9"/><bgColor rgb="FFF1F5F9"/></patternFill></fill></dxf>'
        '<dxf><font><b/><color rgb="FFFFFFFF"/></font><fill><patternFill patternType="solid"><fgColor rgb="FFDC2626"/><bgColor rgb="FFDC2626"/></patternFill></fill></dxf>'
        '<dxf><fill><patternFill patternType="solid"><fgColor rgb="FFE6E6E6"/><bgColor rgb="FFE6E6E6"/></patternFill></fill></dxf>'
        '</dxfs>'
        '<tableStyles count="0" defaultTableStyle="TableStyleMedium2" defaultPivotStyle="PivotStyleLight16"/>'
        "</styleSheet>"
    )

    sst_items = "".join(f'<si><t xml:space="preserve">{escape(s)}</t></si>' for s in shared_strings)
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="{_MAIN_NS}" count="{ss_total_refs}" uniqueCount="{len(shared_strings)}">{sst_items}</sst>'
    )

    wb_sheets = "".join(
        f'<sheet name="{_xml_attr(name)}" sheetId="{i+1}"'
        + (' state="hidden"' if is_hid else "")
        + f' r:id="rId{i+1}"/>'
        for i, (name, _, is_hid) in enumerate(sheet_xmls)
    )
    calc_pr = '<calcPr calcId="191029" fullCalcOnLoad="1"/>' if has_any_formula else ""
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_MAIN_NS}" xmlns:r="{_REL_NS}">'
        '<bookViews><workbookView xWindow="0" yWindow="0" windowWidth="24000" windowHeight="15000"/></bookViews>'
        f"<sheets>{wb_sheets}</sheets>"
        f"{calc_pr}"
        "</workbook>"
    )

    wb_rels_parts = [
        f'<Relationship Id="rId{i+1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i+1}.xml"/>'
        for i in range(len(sheet_xmls))
    ]
    wb_rels_parts.append(
        f'<Relationship Id="rId{len(sheet_xmls)+1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    )
    wb_rels_parts.append(
        f'<Relationship Id="rId{len(sheet_xmls)+2}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">{"".join(wb_rels_parts)}</Relationships>'
    )
    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_PKG_REL_NS}">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
        'Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" '
        'Target="docProps/app.xml"/>'
        "</Relationships>"
    )
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties '
        'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        "<dc:creator>soc_crg</dc:creator>"
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>soc_crg</Application>"
        "</Properties>"
    )
    ct_overrides = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ] + [
        f'<Override PartName="/xl/worksheets/sheet{i+1}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(len(sheet_xmls))
    ]
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'{"".join(ct_overrides)}</Types>'
    )

    parts = {
        "[Content_Types].xml": content_types_xml,
        "_rels/.rels": root_rels_xml,
        "docProps/core.xml": core_xml,
        "docProps/app.xml": app_xml,
        "xl/workbook.xml": workbook_xml,
        "xl/_rels/workbook.xml.rels": wb_rels_xml,
        "xl/styles.xml": styles_xml,
        "xl/sharedStrings.xml": sst_xml,
    }
    for i, (_, xml, _) in enumerate(sheet_xmls, start=1):
        parts[f"xl/worksheets/sheet{i}.xml"] = xml

    # Hidden formula sheets are skipped by the spec reader. Validate them too.
    for name, xml in parts.items():
        try:
            ET.fromstring(xml)
        except ET.ParseError as exc:
            raise ValueError(f"Invalid XML in {out_path.name}, {name}: {exc}") from exc

    # Retry a failed compression round trip once, never a malformed source XML.
    with TemporaryDirectory(dir=out_path.parent) as staging:
        candidate = Path(staging) / out_path.name
        for attempt in range(2):
            try:
                with zipfile.ZipFile(candidate, "w", zipfile.ZIP_DEFLATED) as archive:
                    for name, xml in parts.items():
                        archive.writestr(name, xml)
                with zipfile.ZipFile(candidate) as archive:
                    for name, xml in parts.items():
                        if archive.read(name) != xml.encode("utf-8"):
                            raise zipfile.BadZipFile(f"Content mismatch in {name}")
            except (zipfile.BadZipFile, zlib.error) as exc:
                if attempt:
                    raise ValueError(f"Failed to verify {out_path.name}: {exc}") from exc
            else:
                candidate.replace(out_path)
                return
