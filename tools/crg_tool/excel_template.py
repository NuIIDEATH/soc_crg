"""Clean English 3-Sheet CRG Excel Workbook Builder with Native Dropdowns, Auto-NA & Live Mode Engine.

3 crisp, executive-styled worksheets (zero parenthetical header clutter; data starts at Row 3):
  - Sheet 1: `1_Overview`   — [CONFIG], [CLK_SOURCES], [RST_SOURCES], [MODES], [CLOCK_GROUPS]
  - Sheet 2: `2_Clock_Tree` — 1 row = 1 Clock channel (Div Type + Div Ratio + Default Freq + 8 Live Mode cols)
  - Sheet 3: `3_Reset_Tree` — 1 row = 1 Reset node (1:1, 1:N, N:1 clock/reset & multi-ICG CBC)
  - Hidden `_MC` / `_MD`    — Pure Excel formula engine (zero VBA) driving Default Freq & live per-mode dropdowns
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .xlsx_io import ConditionalFormatRule, DataValidationRule, FormulaCell, RichSheet, index_to_col, write_rich_xlsx

MAX_MODE_SLOTS = 8
DEFAULT_CLK_TREE_SLOTS = 64
DEFAULT_RST_TREE_SLOTS = 128

# Column tuple: (Header Text, Style ID, Dropdown Options or None, Multi-Line Tooltip: each line <=34 chars, total <=240 chars)
CLK_TREE_HEADERS: list[tuple[str, int, list[str] | None, str]] = [
    (
        "Subsystem",
        1,
        None,
        "Logical group name (e.g. CPU).\n- Packs CLK_EN_<SUB> CSRs\n- Groups RTL, docs & diagrams",
    ),
    (
        "Clock Name",
        9,
        None,
        "Unique clock channel name.\nUsed as RTL net/port name\nand by downstream rows.",
    ),
    (
        "Source Clocks",
        9,
        None,
        "Upstream clock source(s).\n- Single: pll_sys\n- Multi (MUX): osc_24m,pll_sys",
    ),
    (
        "MUX Type",
        9,
        ["NONE", "GF_MUX", "MUX"],
        "NONE: no MUX (1 source)\nGF_MUX: glitch-free (prefer)\nMUX: static combo MUX",
    ),
    (
        "MUX Policy",
        11,
        None,
        "Disabled (gray) if MUX=NONE.\nBlank: CONFIG.default_mux_policy\nLOCK_MAX: fastest input\nLOCK_FIRST: 1st source clock\nEXPAND: all inputs\nOr name(s): pll_cpu,clk_sys",
    ),
    (
        "Div Type",
        9,
        ["NONE", "INT", "ICG", "SYNC_ICG", "SYNC_50DUTY", "CLKEN", "CLKEN_ALIGN", "INV"],
        "NONE: no divider\nINT: 50% duty FF divider\nICG: single-ch pulse div\nSYNC_ICG / SYNC_50DUTY:\n  phase-aligned divider group\nCLKEN / _ALIGN: sync enable\nINV: 180-deg clock inverter",
    ),
    (
        "Div Ratio",
        9,
        None,
        "Disabled (gray) if Div=NONE/INV.\nFixed integer: 3 (or /3)\nDynamic range + default:\n  2-8 3 (min=2, max=8, def=3)\n  2-8   (def=min=2)",
    ),
    (
        "Sync Group",
        9,
        None,
        "Phase-aligned group name.\nRequired for SYNC_ICG and\nSYNC_50DUTY.\nDisabled (gray) otherwise.",
    ),
    (
        "ICG Mode",
        9,
        ["NONE", "SW_ON", "SW_OFF", "SW_ON_HW", "SW_OFF_HW", "FIXED_ON"],
        "NONE: ungated\nFIXED_ON: always enabled\nSW_ON / SW_OFF: CSR gated\n  (boot 1 / 0)\n*_HW: CSR + hw_clk_req",
    ),
    (
        "DFT OCC",
        9,
        ["N", "Y"],
        "Y: insert At-Speed DFT OCC\n  (placed after MUX & DIV)\nN: no OCC",
    ),
    (
        "Export",
        9,
        ["Y", "N"],
        "Y: export top-level port\nN: internal clock net only",
    ),
    (
        "Reg Offset",
        11,
        None,
        "Optional CSR/bit lock:\n0x0040 | bit:5 | 0x0040, bit:5.\nBlank: auto-allocate.",
    ),
    (
        "Async Group",
        11,
        None,
        "Optional async domain override.\nBlank: inherit root clock\ndomain automatically.",
    ),
    (
        "Description",
        11,
        None,
        "Short functional note.\nCarried into RDL, docs,\nand diagrams.",
    ),
]

RST_TREE_HEADERS: list[tuple[str, int, list[str] | None, str]] = [
    (
        "Subsystem",
        1,
        None,
        "Logical group name (e.g. CPU).\n- Packs SW_RST_<SUB> CSRs\n- Groups RTL, docs & diagrams",
    ),
    (
        "Reset Name",
        10,
        None,
        "Active-low reset name\n(e.g. rst_spi0_n).",
    ),
    (
        "Source Resets",
        10,
        None,
        "Upstream reset source(s).\nComma-separated sources are\nANDed (active-low).",
    ),
    (
        "Sync Clock",
        10,
        None,
        "Clock for sync release.\nUse ASYNC for unsynced\npass-through.",
    ),
    (
        "Sync Stages",
        10,
        None,
        "Sync FF stages (>= 2).\nBlank: CONFIG default.\nDisabled (gray) when\nReset Mode=ASYNC_PASS.",
    ),
    (
        "Reset Mode",
        10,
        ["SYNC", "ASYNC_PASS", "CBC_ASYNC", "CBC_SYNC_CLKON"],
        "SYNC: 2-FF sync release\nASYNC_PASS: IP-internal sync\nCBC_ASYNC: gate clk in reset\nCBC_SYNC_CLKON: keep clk on",
    ),
    (
        "CBC Clocks",
        10,
        None,
        "Clock(s) gated by CBC.\nComma-separated for multi-ICG.\nBlank: uses Sync Clock.\nDisabled (gray) if non-CBC.",
    ),
    (
        "SW Reset",
        10,
        ["NONE", "SW_REL", "SW_HOLD"],
        "NONE: HW reset only\nSW_REL: CSR reset (boot 1)\nSW_HOLD: CSR reset (boot 0)",
    ),
    (
        "Bit Pos",
        10,
        None,
        "Optional ECO bit lock in\nSW_RST_<SUBSYS> (e.g. 5 or bit:5).\nDisabled (gray) if SW Reset=NONE.",
    ),
    (
        "Export",
        10,
        ["Y", "N"],
        "Y: export top-level port\nN: internal reset net only",
    ),
    (
        "Description",
        11,
        None,
        "Short functional note.\nCarried into RDL, docs,\nand diagrams.",
    ),
]


def _fmt_mhz(v: float) -> str:
    if abs(v - round(v)) < 1e-3:
        return str(int(round(v)))
    return f"{v:.1f}"


def _parse_div_bounds_quick(div_type: str, div_ratio: str) -> tuple[int, int, int]:
    """Quick divider bounds extractor for generating Excel mode-frequency dropdowns."""
    dt = (div_type or "").strip().upper()
    s = (div_ratio or "").strip()
    if dt in {"NONE", "INV", "NA", "N/A"} or not s or s.upper() in {"NONE", "-", "NA", "N/A", "/1", "1"}:
        return (1, 1, 1)
    m_fix = re.match(r"^/?(\d+)$", s)
    if m_fix:
        d = max(1, int(m_fix.group(1)))
        return (d, d, d)
    m_rng = re.match(r"^(\d+)\s*[~-]\s*(\d+)\s*(?:\(\s*(\d+)\s*\)|\s+(\d+))?$", s)
    if m_rng:
        dmin = max(1, int(m_rng.group(1)))
        dmax = max(dmin, int(m_rng.group(2)))
        def_str = m_rng.group(3) or m_rng.group(4)
        ddef = int(def_str) if def_str else dmin
        return (dmin, dmax, ddef)
    return (1, 1, 1)


_MAX_MUX_PARENTS = 8

_MC_P_START = 0
_MC_BF_START = _MAX_MUX_PARENTS
_MC_CORE_COL_IDX = 2 * _MAX_MUX_PARENTS
_MC_DMIN_COL_IDX = _MC_CORE_COL_IDX + 1
_MC_DMAX_COL_IDX = _MC_CORE_COL_IDX + 2
_MC_DDEF_COL_IDX = _MC_CORE_COL_IDX + 3
_MC_DMHZ_COL_IDX = _MC_CORE_COL_IDX + 4
_MC_DLBL_COL_IDX = _MC_CORE_COL_IDX + 5
_MC_MODE_START_COL = _MC_CORE_COL_IDX + 6

_MC_P_START_COL = index_to_col(_MC_P_START)                        # "A"
_MC_P_END_COL = index_to_col(_MAX_MUX_PARENTS - 1)                 # "H"
_MC_BF_START_COL = index_to_col(_MC_BF_START)                      # "I"
_MC_BF_END_COL = index_to_col(_MC_BF_START + _MAX_MUX_PARENTS - 1) # "P"
_MC_CORE_COL = index_to_col(_MC_CORE_COL_IDX)                      # "Q"
_MC_DMIN_COL = index_to_col(_MC_DMIN_COL_IDX)                      # "R"
_MC_DMAX_COL = index_to_col(_MC_DMAX_COL_IDX)                      # "S"
_MC_DDEF_COL = index_to_col(_MC_DDEF_COL_IDX)                      # "T"
_MC_DMHZ_COL = index_to_col(_MC_DMHZ_COL_IDX)                      # "U"
_MC_DLBL_COL = index_to_col(_MC_DLBL_COL_IDX)                      # "V"

_MODE_DD_SEC_PAIRS: tuple[tuple[int, int], ...] = (
    (0, 2), (0, 3), (0, 4), (0, 6), (0, 8),
    (1, 2), (1, 3), (1, 4), (1, 6), (1, 8),
    (2, 2), (2, 4),
)
_MODE_DD_N_SLOTS = _MAX_MUX_PARENTS + len(_MODE_DD_SEC_PAIRS) + 1
_MODE_DD_RAW_START = _MAX_MUX_PARENTS
_MODE_DD_CNT_START = _MODE_DD_RAW_START + _MODE_DD_N_SLOTS
_MODE_DD_PACK_START = _MODE_DD_CNT_START + _MODE_DD_N_SLOTS
_MODE_DD_CNT_END_COL = index_to_col(_MODE_DD_PACK_START - 1)
_MODE_DD_PACK_START_COL = index_to_col(_MODE_DD_PACK_START)

_CLK_DEF_FREQ_COL = len(CLK_TREE_HEADERS)     # O (col 14): live Default Freq (MHz)
_CLK_MODE_START_COL = _CLK_DEF_FREQ_COL + 1   # P (col 15): Mode 0..7 (P..W)


def _eval_mode_cell_freq(raw_val: str, par_freq: float, ddef: int, parents: dict[str, float] | None = None, dmin: int = 1) -> float:
    """Mirror the `_MC` Excel formula in Python to pre-populate exact cached values."""
    s = (raw_val or "").strip()
    if not s or s.upper() in {"NA", "N/A"}:
        return par_freq / max(1, ddef)
    if s.upper() == "OFF":
        return 0.0
    s = re.sub(r"\s*/\s*", "/", s)
    if "/" in s and not s.startswith("/") and " " not in s:
        source, divisor = s.split("/", 1)
        name, _, override = source.partition("@")
        try:
            freq = float(override) if override else (parents or {})[name]
            return freq / max(1, int(divisor))
        except (ValueError, KeyError):
            return par_freq / max(1, ddef)
    if s.startswith("/"):
        try:
            d = max(1, int(s[1:].strip()))
            return par_freq / d
        except ValueError:
            return par_freq / max(1, ddef)
    tok = s.split()[0]
    name, _, override = tok.partition("@")
    try:
        if override or name in (parents or {}):
            freq = float(override) if override else parents[name]
            return freq / (1 if override and dmin <= 1 else max(1, ddef))
        return float(tok.upper().removesuffix("MHZ"))
    except ValueError:
        return par_freq / max(1, ddef)


def _build_mode_calc_and_dd_sheets(
    cs_start: int,
    cs_end: int,
    clk_source_rows: list[list[Any]],
    clk_rows: list[list[Any]],
    data_end: int,
    num_mode_slots: int,
) -> tuple[RichSheet, RichSheet, list[str]]:
    """Build hidden `_MC` & `_MD` helper sheets with pure classic Excel formulas (zero VBA).

    - `_MC` (rows 3..data_end): parses P1..P8, BaseF1..BaseF8, DivMin/DivMax/DivDef,
      Default Freq (MHz) label, and live active MHz across all 8 Modes.
    - `_MD` (1 row per (clk_row, mode_slot)): computes exact per-mode achievable
      `<freq> MHz (<source>/<div_ratio>)` + `OFF` options packed with zero blank lines.
    """
    cs_rng = f"'1_Overview'!$A${cs_start}:$C${cs_end}"
    raw_c0 = index_to_col(_MODE_DD_RAW_START)
    raw_c1 = index_to_col(_MODE_DD_RAW_START + _MODE_DD_N_SLOTS - 1)
    cnt_c0 = index_to_col(_MODE_DD_CNT_START)
    cnt_c1 = _MODE_DD_CNT_END_COL

    src_max: dict[str, float] = {}
    for sr in clk_source_rows:
        if len(sr) >= 3 and str(sr[0]).strip():
            try:
                src_max[str(sr[0]).strip()] = float(sr[2])
            except (TypeError, ValueError):
                pass
    node_def_mhz: dict[str, float] = dict(src_max)
    node_mode_mhz: list[dict[str, float]] = [dict(src_max) for _ in range(num_mode_slots)]

    calc_hdr = (
        [f"P{k + 1}" for k in range(_MAX_MUX_PARENTS)]
        + [f"BaseF{k + 1}" for k in range(_MAX_MUX_PARENTS)]
        + ["DivCore", "DivMin", "DivMax", "DivDef", "DefMHz", "DefLabel"]
        + [f"ModeMHz_{m}" for m in range(num_mode_slots)]
    )
    calc_rows: list[tuple[int, list[Any]]] = [
        (0, ["Auto-computed Default & Mode frequency engine (hidden — do not edit)"]),
        (1, calc_hdr),
    ]

    dd_hdr = (
        [f"MF{k + 1}" for k in range(_MAX_MUX_PARENTS)]
        + [f"Raw{i+1}" for i in range(_MODE_DD_N_SLOTS)]
        + [f"Cnt{i+1}" for i in range(_MODE_DD_N_SLOTS)]
        + [f"Opt{i+1}" for i in range(_MODE_DD_N_SLOTS)]
    )
    dd_rows: list[tuple[int, list[Any]]] = [
        (0, ["Auto-computed per-(row, mode) dropdown options (hidden — do not edit)"]),
        (1, dd_hdr),
    ]

    cached_def_labels: list[str] = []
    base_in_len = len(CLK_TREE_HEADERS)

    for r in range(3, data_end + 1):
        row_idx = r - 3
        src_row = clk_rows[row_idx] if row_idx < len(clk_rows) else None

        c_cname = ""
        c_parents = [""] * _MAX_MUX_PARENTS
        c_base_f = [0.0] * _MAX_MUX_PARENTS
        c_div_core = ""
        c_dmin, c_dmax, c_ddef = 1, 1, 1
        c_def_mhz = 0.0
        c_def_lbl = ""
        c_gate = ""
        c_mode_inputs = [""] * num_mode_slots

        if src_row is not None and len(src_row) >= 9:
            c_cname = str(src_row[1]).strip()
            ps = [p.strip() for p in str(src_row[2]).split(",") if p.strip()]
            for k in range(min(_MAX_MUX_PARENTS, len(ps))):
                c_parents[k] = ps[k]
                c_base_f[k] = float(node_def_mhz.get(ps[k], 0.0))
            raw_dt = str(src_row[5]).strip().upper()
            raw_dr = str(src_row[6]).strip()
            if raw_dt not in {"NONE", "INV", "NA", "N/A"} and raw_dr.upper() not in {"", "NA", "N/A", "NONE"}:
                c_div_core = " ".join(
                    raw_dr.replace("/", "").replace("~", "-").replace("(", " ").replace(")", "").split()
                )
            c_dmin, c_dmax, c_ddef = _parse_div_bounds_quick(raw_dt, raw_dr)
            max_bf = max(c_base_f)
            if ps and max_bf > 0:
                best_k = c_base_f.index(max_bf)
                c_def_mhz = max_bf / max(1, c_ddef)
                if c_cname:
                    node_def_mhz[c_cname] = c_def_mhz
                sfx = f"/{c_ddef}" if (c_dmax > c_dmin or c_ddef > 1) else ""
                c_def_lbl = f"{_fmt_mhz(round(c_def_mhz, 2))} MHz ({c_parents[best_k]}{sfx})"
            c_gate = str(src_row[8]).strip().upper()
            for m_i in range(num_mode_slots):
                if base_in_len + m_i < len(src_row):
                    c_mode_inputs[m_i] = str(src_row[base_in_len + m_i]).strip()

        cached_def_labels.append(c_def_lbl)

        # --- Build `_MC` row r ---
        cells: list[Any] = []
        for k in range(_MAX_MUX_PARENTS):
            f_p = f'TRIM(MID(SUBSTITUTE(\'2_Clock_Tree\'!$C{r},",",REPT(" ",200)),{k * 200 + 1},200))'
            cells.append(FormulaCell(f_p, c_parents[k]))

        for k in range(_MAX_MUX_PARENTS):
            pcol = index_to_col(k)
            if r == 3:
                f_bf = f'IF({pcol}{r}="",0,IFERROR(VALUE(VLOOKUP({pcol}{r},{cs_rng},3,FALSE)),0))'
            else:
                f_bf = (
                    f'IF({pcol}{r}="",0,IFERROR(VALUE(VLOOKUP({pcol}{r},{cs_rng},3,FALSE)),'
                    f'IFERROR(INDEX(${_MC_DMHZ_COL}$3:${_MC_DMHZ_COL}${r - 1},MATCH({pcol}{r},\'2_Clock_Tree\'!$B$3:$B${r - 1},0)),0)))'
                )
            cells.append(FormulaCell(f_bf, round(c_base_f[k], 6) if c_base_f[k] else 0))

        # On 2_Clock_Tree: $F = Div Type, $G = Div Ratio, $I = ICG Mode
        f_core = (
            f'IF(OR(UPPER(TRIM(\'2_Clock_Tree\'!$F{r}))="NONE",UPPER(TRIM(\'2_Clock_Tree\'!$F{r}))="INV",UPPER(TRIM(\'2_Clock_Tree\'!$G{r}))="NA"),"",'
            f'TRIM(SUBSTITUTE(SUBSTITUTE(SUBSTITUTE(SUBSTITUTE(TRIM(\'2_Clock_Tree\'!$G{r}),"/",""),"~","-"),"("," "),")","")))'
        )
        f_dmin = f'IF({_MC_CORE_COL}{r}="",1,IFERROR(VALUE(LEFT({_MC_CORE_COL}{r},FIND("-",${_MC_CORE_COL}{r})-1)),IFERROR(VALUE({_MC_CORE_COL}{r}),1)))'
        f_dmax = (
            f'IF({_MC_CORE_COL}{r}="",1,IF(ISNUMBER(FIND("-",${_MC_CORE_COL}{r})),'
            f'IFERROR(VALUE(TRIM(LEFT(MID({_MC_CORE_COL}{r},FIND("-",${_MC_CORE_COL}{r})+1,20),IFERROR(FIND(" ",TRIM(MID({_MC_CORE_COL}{r},FIND("-",${_MC_CORE_COL}{r})+1,20)))-1,20)))),{_MC_DMIN_COL}{r}),{_MC_DMIN_COL}{r}))'
        )
        f_ddef = (
            f'IF(ISNUMBER(FIND(" ",{_MC_CORE_COL}{r})),'
            f'IFERROR(VALUE(TRIM(MID({_MC_CORE_COL}{r},FIND(" ",{_MC_CORE_COL}{r})+1,10))),{_MC_DMIN_COL}{r}),{_MC_DMIN_COL}{r})'
        )
        f_dmhz = f'IF(A{r}="",0,MAX({_MC_BF_START_COL}{r}:{_MC_BF_END_COL}{r})/MAX(1,{_MC_DDEF_COL}{r}))'
        f_dlbl = (
            f'IF({_MC_DMHZ_COL}{r}<=0,"",ROUND({_MC_DMHZ_COL}{r},2)&" MHz ("&INDEX({_MC_P_START_COL}{r}:{_MC_P_END_COL}{r},1,MATCH(MAX({_MC_BF_START_COL}{r}:{_MC_BF_END_COL}{r}),{_MC_BF_START_COL}{r}:{_MC_BF_END_COL}{r},0))'
            f'&IF(OR({_MC_DMAX_COL}{r}>{_MC_DMIN_COL}{r},{_MC_DDEF_COL}{r}>1),"/"&{_MC_DDEF_COL}{r},"")&")")'
        )
        cells.append(FormulaCell(f_core, c_div_core))
        cells.append(FormulaCell(f_dmin, c_dmin))
        cells.append(FormulaCell(f_dmax, c_dmax))
        cells.append(FormulaCell(f_ddef, c_ddef))
        cells.append(FormulaCell(f_dmhz, round(c_def_mhz, 6) if c_def_mhz else 0))
        cells.append(FormulaCell(f_dlbl, c_def_lbl))

        # ModeMHz_0..num_mode_slots-1 on `_MC` (reading `2_Clock_Tree!P..W`)
        c_row_mode_mhz = [0.0] * num_mode_slots
        c_par_mode_f: list[list[float]] = []
        for m_i in range(num_mode_slots):
            ct_mc_col = index_to_col(_CLK_MODE_START_COL + m_i)
            calc_mc_col = index_to_col(_MC_MODE_START_COL + m_i)
            cin = f"'2_Clock_Tree'!{ct_mc_col}{r}"
            dd_idx = len(dd_rows) + 1 + m_i
            parents = f"_MD!$A{dd_idx}:$H{dd_idx}"
            par_expr = f"MAX({parents})"
            token = f'SUBSTITUTE(SUBSTITUTE(TRIM({cin})," /","/"),"/ ","/")'
            slash = f'FIND("/",{token}&"/")'
            at = f'FIND("@",{token})'
            named = (f'IFERROR(VALUE(MID({token},{at}+1,{slash}-{at}-1)),'
                     f'INDEX({parents},1,MATCH(LEFT({token},{slash}-1),$A{r}:$H{r},0)))')
            fallback = f'{par_expr}/MAX(1,${_MC_DDEF_COL}{r})'
            f_mm = (
                f'IF($A{r}="",0,IF({token}="",{fallback},IF(UPPER({token})="OFF",0,'
                f'IFERROR(VALUE(SUBSTITUTE(UPPER(LEFT({token},FIND(" ",{token}&" ")-1)),"MHZ","")),'
                f'IFERROR(IF(LEFT({token},1)="/",{par_expr},{named})/'
                f'MAX(1,IF({slash}>LEN({token}),IF(AND(ISNUMBER({at}),${_MC_DMIN_COL}{r}<=1),1,${_MC_DDEF_COL}{r}),'
                f'VALUE(MID({token},{slash}+1,32)))),{fallback})))))'
            )
            pf_m = [
                float(node_mode_mhz[m_i].get(c_parents[k], c_base_f[k])) if c_parents[k] else 0.0
                for k in range(_MAX_MUX_PARENTS)
            ]
            c_par_mode_f.append(pf_m)
            if c_parents[0]:
                par0_eff = pf_m[0] if not c_parents[1] else max(pf_m)
                fm_val = _eval_mode_cell_freq(c_mode_inputs[m_i], par0_eff, c_ddef, dict(zip(c_parents, pf_m)), c_dmin)
                c_row_mode_mhz[m_i] = fm_val
                if c_cname:
                    node_mode_mhz[m_i][c_cname] = fm_val
            cells.append(FormulaCell(f_mm, round(c_row_mode_mhz[m_i], 6) if c_row_mode_mhz[m_i] else 0))

        calc_rows.append((0, cells))

        # --- Build `_MD` rows for this clk_row across all num_mode_slots modes ---
        is_mux_c = bool(c_parents[1])
        is_dyn_c = c_dmax > c_dmin
        is_gated_c = c_gate.startswith("SW_")
        mc_ref = "_MC"

        for m_i in range(num_mode_slots):
            dd_r = len(dd_rows) + 1
            calc_mc_col = index_to_col(_MC_MODE_START_COL + m_i)
            pf_m = c_par_mode_f[m_i]
            dd_cells: list[Any] = []

            for k in range(_MAX_MUX_PARENTS):
                pcol = index_to_col(k)
                fcol = index_to_col(_MC_BF_START + k)
                if r == 3:
                    f_mf = f"{mc_ref}!{fcol}3"
                else:
                    f_mf = (
                        f'IF({mc_ref}!{pcol}{r}="",0,'
                        f'IFERROR(INDEX({mc_ref}!{calc_mc_col}$3:{calc_mc_col}${r - 1},'
                        f'MATCH({mc_ref}!{pcol}{r},\'2_Clock_Tree\'!$B$3:$B${r - 1},0)),{mc_ref}!{fcol}{r}))'
                    )
                dd_cells.append(FormulaCell(f_mf, round(pf_m[k], 6) if pf_m[k] else 0))

            c_raws: list[str] = []
            for slot in range(_MODE_DD_N_SLOTS):
                if slot < _MAX_MUX_PARENTS:
                    pcol = index_to_col(slot)
                    mfcol = index_to_col(slot)
                    mux_expr = (
                        f'IF({mfcol}{dd_r}>0,ROUND({mfcol}{dd_r}/{mc_ref}!${_MC_DMIN_COL}{r},1)&" MHz ("&{mc_ref}!{pcol}{r}'
                        f'&"/"&{mc_ref}!${_MC_DMIN_COL}{r}&")","")'
                    )
                    dyn_expr = (
                        f'IF(AND($A{dd_r}>0,{mc_ref}!${_MC_DMIN_COL}{r}+{slot}<={mc_ref}!${_MC_DMAX_COL}{r}),'
                        f'ROUND($A{dd_r}/({mc_ref}!${_MC_DMIN_COL}{r}+{slot}),1)&" MHz ("&{mc_ref}!$A{r}'
                        f'&"/"&({mc_ref}!${_MC_DMIN_COL}{r}+{slot})&")","")'
                    )
                    if slot == 0:
                        else_expr = (
                            f'IF(AND(LEFT(UPPER(TRIM(\'2_Clock_Tree\'!$I{r})),3)="SW_",$A{dd_r}>0),'
                            f'ROUND($A{dd_r}/{mc_ref}!${_MC_DMIN_COL}{r},1)&" MHz ("&{mc_ref}!$A{r}'
                            f'&IF({mc_ref}!${_MC_DMIN_COL}{r}>1,"/"&{mc_ref}!${_MC_DMIN_COL}{r},"")&")","")'
                        )
                    elif slot == 1:
                        else_expr = f'IF(LEFT(UPPER(TRIM(\'2_Clock_Tree\'!$I{r})),3)="SW_","OFF","")'
                    else:
                        else_expr = '""'
                    f_raw = (
                        f'IF({mc_ref}!$B{r}<>"",{mux_expr},'
                        f'IF({mc_ref}!${_MC_DMAX_COL}{r}>{mc_ref}!${_MC_DMIN_COL}{r},{dyn_expr},{else_expr}))'
                    )

                    if is_mux_c:
                        pf = pf_m[slot]
                        c_val = (
                            f"{_fmt_mhz(round(pf / c_dmin, 1))} MHz ({c_parents[slot]}/{c_dmin})"
                            if pf > 0
                            else ""
                        )
                    elif is_dyn_c:
                        d_cur = c_dmin + slot
                        c_val = (
                            f"{_fmt_mhz(round(pf_m[0] / d_cur, 1))} MHz ({c_parents[0]}/{d_cur})"
                            if (pf_m[0] > 0 and d_cur <= c_dmax)
                            else ""
                        )
                    elif is_gated_c:
                        if slot == 0 and pf_m[0] > 0:
                            sfx = f"/{c_dmin}" if c_dmin > 1 else ""
                            c_val = f"{_fmt_mhz(round(pf_m[0] / c_dmin, 1))} MHz ({c_parents[0]}{sfx})"
                        elif slot == 1:
                            c_val = "OFF"
                        else:
                            c_val = ""
                    else:
                        c_val = ""
                elif slot < _MODE_DD_N_SLOTS - 1:
                    pk, dv = _MODE_DD_SEC_PAIRS[slot - _MAX_MUX_PARENTS]
                    pcol = index_to_col(pk)
                    mfcol = index_to_col(pk)
                    mux_expr = (
                        f'IF(AND({mfcol}{dd_r}>=50,{dv}>{mc_ref}!${_MC_DMIN_COL}{r},{dv}<={mc_ref}!${_MC_DMAX_COL}{r}),'
                        f'ROUND({mfcol}{dd_r}/{dv},1)&" MHz ("&{mc_ref}!{pcol}{r}&"/{dv})","")'
                    )
                    dyn_expr = (
                        f'IF(AND($A{dd_r}>0,{mc_ref}!${_MC_DMIN_COL}{r}+{slot}<={mc_ref}!${_MC_DMAX_COL}{r}),'
                        f'ROUND($A{dd_r}/({mc_ref}!${_MC_DMIN_COL}{r}+{slot}),1)&" MHz ("&{mc_ref}!$A{r}'
                        f'&"/"&({mc_ref}!${_MC_DMIN_COL}{r}+{slot})&")","")'
                    )
                    f_raw = f'IF({mc_ref}!$B{r}<>"",{mux_expr},IF({mc_ref}!${_MC_DMAX_COL}{r}>{mc_ref}!${_MC_DMIN_COL}{r},{dyn_expr},""))'

                    if is_mux_c:
                        pf = pf_m[pk]
                        c_val = (
                            f"{_fmt_mhz(round(pf / dv, 1))} MHz ({c_parents[pk]}/{dv})"
                            if (pf >= 50 and c_dmin < dv <= c_dmax)
                            else ""
                        )
                    elif is_dyn_c:
                        d_cur = c_dmin + slot
                        c_val = (
                            f"{_fmt_mhz(round(pf_m[0] / d_cur, 1))} MHz ({c_parents[0]}/{d_cur})"
                            if (pf_m[0] > 0 and d_cur <= c_dmax)
                            else ""
                        )
                    else:
                        c_val = ""
                else:
                    f_raw = f'IF(AND(LEFT(UPPER(TRIM(\'2_Clock_Tree\'!$I{r})),3)="SW_",OR({mc_ref}!$B{r}<>"",{mc_ref}!${_MC_DMAX_COL}{r}>{mc_ref}!${_MC_DMIN_COL}{r})),"OFF","")'
                    c_val = "OFF" if is_gated_c and (is_mux_c or is_dyn_c) else ""

                c_raws.append(c_val)
                dd_cells.append(FormulaCell(f_raw, c_val))

            running = 0
            for slot in range(_MODE_DD_N_SLOTS):
                rcol = index_to_col(_MODE_DD_RAW_START + slot)
                if c_raws[slot]:
                    running += 1
                if slot == 0:
                    f_cnt = f'IF({rcol}{dd_r}="",0,1)'
                else:
                    prev_cnt = index_to_col(_MODE_DD_CNT_START + slot - 1)
                    f_cnt = f'{prev_cnt}{dd_r}+IF({rcol}{dd_r}="",0,1)'
                dd_cells.append(FormulaCell(f_cnt, running))

            packed_c = [v for v in c_raws if v]
            for j in range(1, _MODE_DD_N_SLOTS + 1):
                f_pk = f'IFERROR(INDEX(${raw_c0}{dd_r}:${raw_c1}{dd_r},MATCH({j},${cnt_c0}{dd_r}:${cnt_c1}{dd_r},0)),"")'
                c_pk = packed_c[j - 1] if (j - 1) < len(packed_c) else ""
                dd_cells.append(FormulaCell(f_pk, c_pk))

            dd_rows.append((0, dd_cells))

    sh_calc = RichSheet(name="_MC", rows=calc_rows, freeze_row=2, hidden=True)
    sh_dd = RichSheet(name="_MD", rows=dd_rows, freeze_row=2, hidden=True)
    return sh_calc, sh_dd, cached_def_labels


def _build_table_sheet(
    name: str,
    banner_title: str,
    banner_style: int,
    headers: list[tuple[str, int, list[str] | None, str]],
    data_rows: list[list[Any]],
    *,
    header_cells_override: dict[int, Any] | None = None,
    default_freq_col: int | None = None,
    default_freq_cached: list[str] | None = None,
    mode_slot_start_col: int | None = None,
    mode_slot_count: int = 0,
    data_end_override: int | None = None,
    cond_disable_specs: list[tuple[int, str]] | None = None,
    text_cols: set[int] | None = None,
) -> RichSheet:
    num_cols = len(headers)
    last_col = index_to_col(num_cols - 1)
    rows: list[tuple[int, list[Any]]] = []
    col_ov: dict[tuple[int, int], int] = {}
    vals: list[DataValidationRule] = []
    cf_rules: list[ConditionalFormatRule] = []
    heights: dict[int, float] = {1: 26.0, 2: 28.0}
    hdr_ov = header_cells_override or {}
    min_widths: dict[int, float] = {}
    disable_map: dict[int, str] = dict(cond_disable_specs or [])

    # Row 1: Full-width banner
    rows.append((banner_style, [banner_title] + [""] * (num_cols - 1)))
    merges = [f"A1:{last_col}1"]

    # Row 2: Crisp single-line column headers
    hdr_row: list[Any] = []
    for c_idx, h in enumerate(headers):
        hdr_row.append(hdr_ov[c_idx] if c_idx in hdr_ov else h[0])
        col_ov[(2, c_idx)] = h[1]
    rows.append((1, hdr_row))

    data_start = 3
    mode_col_set = (
        set(range(mode_slot_start_col, mode_slot_start_col + mode_slot_count))
        if mode_slot_start_col is not None and mode_slot_count > 0
        else set()
    )
    if default_freq_col is not None:
        min_widths[default_freq_col] = 24.0
    for mc in mode_col_set:
        min_widths[mc] = 22.0

    data_end = data_end_override or max(
        data_start + DEFAULT_RST_TREE_SLOTS - 1,
        data_start + len(data_rows) + 19,
    )
    total_emit_rows = (data_end - data_start + 1) if (default_freq_col is not None or disable_map) else len(data_rows)
    def_cached = default_freq_cached or []

    for idx in range(total_emit_rows):
        rnum = data_start + idx
        is_existing = idx < len(data_rows)
        rdata = list(data_rows[idx]) if is_existing else [""] * num_cols
        padded = (rdata + [""] * max(0, num_cols - len(rdata)))[:num_cols]

        if default_freq_col is not None:
            c_lbl = def_cached[idx] if idx < len(def_cached) else ""
            padded[default_freq_col] = FormulaCell(
                formula=f'IF(_MC!$A{rnum}="","",_MC!${_MC_DLBL_COL}{rnum})',
                cached=c_lbl,
            )

        rows.append((3 if idx % 2 else 0, padded))
        t_cols = text_cols or set()
        for c_idx, h in enumerate(headers):
            if c_idx in t_cols:
                col_ov[(rnum, c_idx)] = 12
            elif h[2] is not None or c_idx in mode_col_set:
                col_ov[(rnum, c_idx)] = 8
            elif c_idx == default_freq_col:
                col_ov[(rnum, c_idx)] = 3 if idx % 2 else 0

    cf_prio = 1
    for c_idx, (htitle, _, opts, prompt_txt) in enumerate(headers):
        col_let = index_to_col(c_idx)
        # Keep rich tooltips on Row 2 column headers ONLY (avoid noisy popups on every data cell)
        vals.append(
            DataValidationRule(
                sqref=f"{col_let}2:{col_let}2",
                options=None,
                prompt_title=htitle[:32],
                prompt=prompt_txt[:250],
            )
        )
        if c_idx in mode_col_set:
            continue
        col_sqref = f"{col_let}{data_start}:{col_let}{data_end}"
        if c_idx in disable_map:
            cond_expr = disable_map[c_idx]
            tl_cell = f"{col_let}{data_start}"
            vals.append(
                DataValidationRule(
                    sqref=col_sqref,
                    custom_formula=f'OR(NOT({cond_expr}),{tl_cell}="",UPPER(TRIM({tl_cell}))="N/A",UPPER(TRIM({tl_cell}))="NA")',
                    allow_blank=False,
                    error_style="stop",
                    error_title="Input Disabled",
                    error_msg="Cell disabled under current Type; leave blank or enter N/A.",
                )
            )
            # High priority (stopIfTrue=True): disabled & illegal non-empty value -> red bg + white bold
            cf_rules.append(
                ConditionalFormatRule(
                    sqref=col_sqref,
                    formula=f'AND({cond_expr},{tl_cell}<>"",UPPER(TRIM({tl_cell}))<>"N/A",UPPER(TRIM({tl_cell}))<>"NA")',
                    dxf_id=1,
                    priority=cf_prio,
                    stop_if_true=True,
                )
            )
            # Low priority: disabled -> #E6E6E6 light gray fill
            cf_rules.append(
                ConditionalFormatRule(
                    sqref=col_sqref,
                    formula=cond_expr,
                    dxf_id=2,
                    priority=cf_prio + 1,
                    stop_if_true=False,
                )
            )
            cf_prio += 2
        elif opts is not None:
            vals.append(
                DataValidationRule(
                    sqref=col_sqref,
                    options=opts,
                )
            )

    if mode_slot_start_col is not None and mode_slot_count > 0:
        for rnum in range(data_start, data_end + 1):
            for m_i in range(mode_slot_count):
                mc_let = index_to_col(mode_slot_start_col + m_i)
                dd_r = 3 + (rnum - data_start) * mode_slot_count + m_i
                vals.append(
                    DataValidationRule(
                        sqref=f"{mc_let}{rnum}:{mc_let}{rnum}",
                        formula_ref=(
                            f"OFFSET(_MD!${_MODE_DD_PACK_START_COL}${dd_r},"
                            f"0,0,1,MAX(1,_MD!${_MODE_DD_CNT_END_COL}${dd_r}))"
                        ),
                        allow_custom=True,
                    )
                )

    return RichSheet(
        name=name,
        rows=rows,
        merges=merges,
        validations=vals,
        freeze_row=2,
        row_heights=heights,
        col_style_override=col_ov,
        auto_filter=f"A2:{last_col}{max(len(data_rows) + 2, 3)}",
        min_col_widths=min_widths,
        na_cf_sqref=f"A{data_start}:{last_col}{data_end}" if disable_map else "",
        cf_rules=cf_rules,
    )


def write_crg_excel(
    out_path: str | Path,
    *,
    config_rows: list[list[Any]],
    clk_source_rows: list[list[Any]],
    rst_source_rows: list[list[Any]],
    clk_rows: list[list[Any]],
    rst_rows: list[list[Any]],
    mode_rows: list[list[Any]] | None = None,
    clock_group_rows: list[list[Any]] | None = None,
    sub_crg_rows: list[list[Any]] | None = None,
) -> None:
    """Write a clean English 3-Sheet CRG Excel workbook (`1_Overview`, `2_Clock_Tree`, `3_Reset_Tree`) + hidden `_MC`/`_MD`."""
    mode_rows = mode_rows or []
    clock_group_rows = clock_group_rows or []
    sub_crg_rows = sub_crg_rows or []

    norm_clk_sources: list[list[Any]] = []
    for sr in clk_source_rows:
        srl = list(sr)
        if len(srl) == 9:
            norm_clk_sources.append(srl[:8] + [""] + [srl[8]])
        else:
            norm_clk_sources.append((srl + [""] * 10)[:10])

    # =========================================================================
    # Sheet 1: 1_Overview
    # =========================================================================
    ov_rows: list[tuple[int, list[Any]]] = []
    ov_merges: list[str] = []
    ov_vals: list[DataValidationRule] = []
    ov_heights: dict[int, float] = {}
    ov_col_ov: dict[tuple[int, int], int] = {}

    def _add_ov(style: int, vals: list[Any], height: float | None = None) -> int:
        ov_rows.append((style, vals))
        rnum = len(ov_rows)
        if height:
            ov_heights[rnum] = height
        return rnum

    # [CONFIG]
    r_sec = _add_ov(4, ["[CONFIG] Module & Feature Settings"] + [""] * 9, 25)
    ov_merges.append(f"A{r_sec}:J{r_sec}")
    _add_ov(1, ["Parameter", "Value", "Description"], 26)
    for idx, cr in enumerate(config_rows):
        rnum = _add_ov(3 if idx % 2 else 0, cr)
        key_l = str(cr[0]).strip().lower() if cr else ""
        if key_l == "crg_role":
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["TOP", "SUBSYS"]))
        elif key_l in {"enable_clk_obs", "enable_clk_en_status", "enable_rst_status", "export_hw_status"}:
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["Y", "N"]))
        elif key_l in {"cdc_constraint_mode", "cdc_target_flow"}:
            options = ["layered", "strict-async"] if key_l == "cdc_constraint_mode" else ["asic", "fpga"]
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=options))
        elif key_l in {"default_mux_policy", "default_mux_sta_policy"}:
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["LOCK_MAX", "LOCK_FIRST", "EXPAND"]))
        elif key_l == "auto_clk_anchor":
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["Y", "N"]))
        elif key_l == "dft_occ_mode":
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["PLACEHOLDER", "INTERNAL", "EXTERNAL"]))
        elif key_l == "rst_mask_mode":
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["ALWAYS", "DEBUG_GATED", "DISABLED"]))
        elif key_l == "asil_level":
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["QM", "ASIL_A", "ASIL_B", "ASIL_C", "ASIL_D"]))
        elif key_l == "csr_cpuif":
            ov_col_ov[(rnum, 1)] = 8
            ov_vals.append(DataValidationRule(sqref=f"B{rnum}:B{rnum}", options=["apb3-flat", "apb4-flat", "axi4-lite-flat"]))
    # Reserve the same editing space on parent and leaf sheets. Larger tables grow.
    for _ in range(len(config_rows), 32):
        _add_ov(0, [""])
    _add_ov(0, [""])
    r_sec = _add_ov(4, ["[SUB_CRGS] One row per instance. Repeat Spec File with a unique Mount ID for each copy."] + [""] * 9, 25)
    ov_merges.append(f"A{r_sec}:J{r_sec}")
    _add_ov(1, ["Mount ID", "Spec File", "Hier Path", "APB Offset", "Port Map"], 26)
    for idx in range(max(8, len(sub_crg_rows))):
        _add_ov(3 if idx % 2 else 0, sub_crg_rows[idx] if idx < len(sub_crg_rows) else [""] * 5)
    _add_ov(0, [""])

    # [CLK_SOURCES] — 10 clean columns (conditional-disable via custom DV + 2-tier CF, zero cell formulas)
    ov_cf_rules: list[ConditionalFormatRule] = []
    ov_cf_prio = 1
    r_sec = _add_ov(4, ["[CLK_SOURCES] Root Clock Sources"] + [""] * 9, 25)
    ov_merges.append(f"A{r_sec}:J{r_sec}")
    r_cs_hdr = _add_ov(
        9,
        [
            "Source Name", "Type", "Max MHz", "Duty %",
            "Async Group", "Provider CRG", "Ref Clock", "Lock Gate", "Source Pin", "Description",
        ],
        26,
    )
    ov_vals.extend([
        DataValidationRule(sqref=f"B{r_cs_hdr}:B{r_cs_hdr}", prompt_title="Source Type", prompt="OSC: crystal\nPLL / LOCAL_PLL: on-chip PLL\nTOP_IN: from upstream CRG\nPAD: ext pin | SCAN: DFT clk"),
        DataValidationRule(sqref=f"F{r_cs_hdr}:F{r_cs_hdr}", prompt_title="Provider CRG", prompt="Upstream CRG module/instance\n(e.g. top_crg).\nDisabled (gray) unless TOP_IN."),
        DataValidationRule(sqref=f"G{r_cs_hdr}:G{r_cs_hdr}", prompt_title="Ref Clock", prompt="PLL reference clock name.\nDisabled (gray) unless\nType is PLL or LOCAL_PLL."),
        DataValidationRule(sqref=f"H{r_cs_hdr}:H{r_cs_hdr}", prompt_title="Lock / Clock-Valid Gate", prompt="Y: gate source until <src>_lock=1\nN: no lock gate\nValid for PLL, LOCAL_PLL, or PAD."),
        DataValidationRule(sqref=f"I{r_cs_hdr}:I{r_cs_hdr}", prompt_title="Source Pin", prompt="Optional create_clock anchor:\nBlank: default Port or CRG pin\ni_clk: top port | u_pll/OUT: pin\nCRG_PIN: force CRG boundary pin"),
    ])
    cs_start = len(ov_rows) + 1
    total_cs_rows = max(16, len(norm_clk_sources) + 4)
    for idx in range(total_cs_rows):
        is_ex = idx < len(norm_clk_sources)
        sr = list(norm_clk_sources[idx]) if is_ex else [""] * 10
        rnum = len(ov_rows) + 1
        _add_ov(3 if idx % 2 else 0, sr)
        ov_col_ov[(rnum, 1)] = 8
        ov_col_ov[(rnum, 7)] = 8
    cs_end = len(ov_rows)
    ov_vals.append(DataValidationRule(sqref=f"B{cs_start}:B{cs_end}", options=["OSC", "PLL", "LOCAL_PLL", "TOP_IN", "PAD", "SCAN"]))
    ov_vals.append(DataValidationRule(sqref=f"H{cs_start}:H{cs_end}", options=["Y", "N"], allow_custom=True))
    for col_let, cond_cs in [
        ("F", f'OR($A{cs_start}="",UPPER(TRIM($B{cs_start}))<>"TOP_IN")'),
        ("G", f'OR($A{cs_start}="",AND(UPPER(TRIM($B{cs_start}))<>"PLL",UPPER(TRIM($B{cs_start}))<>"LOCAL_PLL"))'),
    ]:
        sq_cs = f"{col_let}{cs_start}:{col_let}{cs_end}"
        tl_cs = f"{col_let}{cs_start}"
        ov_vals.append(DataValidationRule(
            sqref=sq_cs,
            custom_formula=f'OR(NOT({cond_cs}),{tl_cs}="",UPPER(TRIM({tl_cs}))="N/A",UPPER(TRIM({tl_cs}))="NA")',
            allow_blank=False,
            error_style="stop",
            error_title="Input Disabled",
            error_msg="Cell disabled under current Type; leave blank or enter N/A.",
        ))
        ov_cf_rules.append(ConditionalFormatRule(sqref=sq_cs, formula=f'AND({cond_cs},{tl_cs}<>"",UPPER(TRIM({tl_cs}))<>"N/A",UPPER(TRIM({tl_cs}))<>"NA")', dxf_id=1, priority=ov_cf_prio, stop_if_true=True))
        ov_cf_rules.append(ConditionalFormatRule(sqref=sq_cs, formula=cond_cs, dxf_id=2, priority=ov_cf_prio + 1, stop_if_true=False))
        ov_cf_prio += 2
    cond_h_cs = f'OR($A{cs_start}="",AND(UPPER(TRIM($B{cs_start}))<>"PLL",UPPER(TRIM($B{cs_start}))<>"LOCAL_PLL",UPPER(TRIM($B{cs_start}))<>"PAD"))'
    ov_cf_rules.append(ConditionalFormatRule(sqref=f"H{cs_start}:H{cs_end}", formula=f'AND({cond_h_cs},H{cs_start}<>"",UPPER(TRIM(H{cs_start}))<>"N/A",UPPER(TRIM(H{cs_start}))<>"NA")', dxf_id=1, priority=ov_cf_prio, stop_if_true=True))
    ov_cf_rules.append(ConditionalFormatRule(sqref=f"H{cs_start}:H{cs_end}", formula=cond_h_cs, dxf_id=2, priority=ov_cf_prio + 1, stop_if_true=False))
    ov_cf_prio += 2
    _add_ov(0, [""])

    # [RST_SOURCES]
    r_sec = _add_ov(4, ["[RST_SOURCES] Root Reset Sources"] + [""] * 9, 25)
    ov_merges.append(f"A{r_sec}:J{r_sec}")
    r_rs_hdr = _add_ov(10, ["Source Name", "Type", "Active Low", "Provider CRG", "Description"], 26)
    ov_vals.extend([
        DataValidationRule(sqref=f"B{r_rs_hdr}:B{r_rs_hdr}", prompt_title="Reset Type", prompt="POR / WDT / SW_GLB / EXT / DBG\nTOP_IN: from upstream CRG"),
        DataValidationRule(sqref=f"C{r_rs_hdr}:C{r_rs_hdr}", prompt_title="Active Low", prompt="Y: active-low (rst_n)\nN: active-high (auto-inverted)"),
        DataValidationRule(sqref=f"D{r_rs_hdr}:D{r_rs_hdr}", prompt_title="Provider CRG", prompt="Upstream CRG module/instance.\nDisabled (gray) unless TOP_IN."),
    ])
    rs_start = len(ov_rows) + 1
    total_rs_rows = max(8, len(rst_source_rows) + 2)
    for idx in range(total_rs_rows):
        is_ex = idx < len(rst_source_rows)
        rr = (list(rst_source_rows[idx]) + [""] * 5)[:5] if is_ex else [""] * 5
        rnum = len(ov_rows) + 1
        _add_ov(3 if idx % 2 else 0, rr)
        ov_col_ov[(rnum, 1)] = 8
        ov_col_ov[(rnum, 2)] = 8
    rs_end = len(ov_rows)
    ov_vals.append(DataValidationRule(sqref=f"B{rs_start}:B{rs_end}", options=["POR", "WDT", "SW_GLB", "EXT", "DBG", "TOP_IN"]))
    ov_vals.append(DataValidationRule(sqref=f"C{rs_start}:C{rs_end}", options=["Y", "N"]))
    cond_rs_d = f'OR($A{rs_start}="",UPPER(TRIM($B{rs_start}))<>"TOP_IN")'
    ov_vals.append(DataValidationRule(
        sqref=f"D{rs_start}:D{rs_end}",
        custom_formula=f'OR(NOT({cond_rs_d}),D{rs_start}="",UPPER(TRIM(D{rs_start}))="N/A",UPPER(TRIM(D{rs_start}))="NA")',
        allow_blank=False,
        error_style="stop",
        error_title="Input Disabled",
        error_msg="Cell disabled under current Type; leave blank or enter N/A.",
    ))
    ov_cf_rules.append(ConditionalFormatRule(sqref=f"D{rs_start}:D{rs_end}", formula=f'AND({cond_rs_d},D{rs_start}<>"",UPPER(TRIM(D{rs_start}))<>"N/A",UPPER(TRIM(D{rs_start}))<>"NA")', dxf_id=1, priority=ov_cf_prio, stop_if_true=True))
    ov_cf_rules.append(ConditionalFormatRule(sqref=f"D{rs_start}:D{rs_end}", formula=cond_rs_d, dxf_id=2, priority=ov_cf_prio + 1, stop_if_true=False))
    ov_cf_prio += 2
    _add_ov(0, [""])

    # [MODES] (Fixed 8 Operating Mode slots — live-linked to `2_Clock_Tree` Mode headers!)
    num_mode_slots = max(MAX_MODE_SLOTS, len(mode_rows))
    r_sec = _add_ov(4, [f"[MODES] Operating Modes (Up to {num_mode_slots} — Auto-Linked to 2_Clock_Tree)"] + [""] * 9, 25)
    ov_merges.append(f"A{r_sec}:J{r_sec}")
    r_md_hdr = _add_ov(11, ["Mode Name", "Voltage (mV)", "Sub Modes", "Description"], 26)
    md_start = len(ov_rows) + 1
    for idx in range(num_mode_slots):
        if idx < len(mode_rows):
            mrl = list(mode_rows[idx])
            mr = [mrl[0], mrl[1], "", mrl[2]] if len(mrl) == 3 else (mrl + [""] * 4)[:4]
        else:
            mr = [""] * 4
        _add_ov(3 if idx % 2 else 0, mr)
    md_end = len(ov_rows)
    ov_vals.append(
        DataValidationRule(
            sqref=f"A{r_md_hdr}:A{r_md_hdr}",
            options=None,
            prompt_title="Mode Name",
            prompt="Add or rename modes below.\n2_Clock_Tree headers & dropdowns\nupdate automatically.",
        )
    )
    ov_vals.append(
        DataValidationRule(
            sqref=f"C{r_md_hdr}:C{r_md_hdr}",
            options=None,
            prompt_title="Sub Modes",
            prompt="Map top mode to sub-CRGs:\ncpu_crg=TURBO, npu=NOM\nKeys: crg_id / mount_id / subsys\nBlank: match same name or inherit",
        )
    )
    _add_ov(0, [""])

    # [CLOCK_GROUPS] (Optional SDC Overrides)
    r_sec = _add_ov(4, ["[CLOCK_GROUPS] Custom SDC Clock Group Overrides"] + [""] * 9, 25)
    ov_merges.append(f"A{r_sec}:J{r_sec}")
    _add_ov(1, ["Group Name", "Relation", "Clock Sets", "Comment"], 26)
    cg_start = len(ov_rows) + 1
    for idx, gr in enumerate(clock_group_rows):
        rnum = _add_ov(3 if idx % 2 else 0, gr)
        ov_col_ov[(rnum, 1)] = 8
    for extra in range(3):
        rnum = _add_ov(3 if (len(clock_group_rows) + extra) % 2 else 0, [""] * 4)
        ov_col_ov[(rnum, 1)] = 8
    cg_end = len(ov_rows)
    ov_vals.append(
        DataValidationRule(
            sqref=f"B{cg_start}:B{cg_end}",
            options=["ASYNC", "LOGICAL_EXCL", "PHYSICAL_EXCL"],
            prompt_title="Group Relation",
            prompt="ASYNC: asynchronous domains\nLOGICAL_EXCL: logical excl\nPHYSICAL_EXCL: physical excl",
        )
    )

    sh_overview = RichSheet(
        name="1_Overview",
        rows=ov_rows,
        merges=ov_merges,
        validations=ov_vals,
        freeze_row=0,
        row_heights=ov_heights,
        col_style_override=ov_col_ov,
        na_cf_sqref=f"D{cs_start}:H{cs_end} D{rs_start}:D{rs_end}",
        cf_rules=ov_cf_rules,
    )

    # =========================================================================
    # Sheet 2: 2_Clock_Tree
    # =========================================================================
    base_len = len(CLK_TREE_HEADERS)
    clk_headers = list(CLK_TREE_HEADERS)
    clk_headers.append(
        (
            "Default Freq",
            9,
            None,
            "Auto-calculated MHz (source/div).\nUpdates live on edit.",
        )
    )
    header_ov: dict[int, Any] = {}
    for m_i in range(num_mode_slots):
        mr = mode_rows[m_i] if m_i < len(mode_rows) else []
        mname = str(mr[0]).strip().upper() if mr and str(mr[0]).strip() else ""
        ov_row = md_start + m_i
        c_idx = _CLK_MODE_START_COL + m_i
        cached_hdr = f"Mode: {mname}" if mname else ""
        header_ov[c_idx] = FormulaCell(
            formula=f'IF(\'1_Overview\'!$A${ov_row}="","","Mode: "&\'1_Overview\'!$A${ov_row})',
            cached=cached_hdr,
        )
        clk_headers.append(
            (
                cached_hdr or f"Mode Slot {m_i + 1}",
                11,
                None,
                f"Linked to 1_Overview!A{ov_row}.\nPick MHz from dropdown or type\ncustom MHz / OFF (blank=inherit).",
            )
        )

    norm_clk_rows_raw: list[list[Any]] = []
    sheet_clk_rows: list[list[Any]] = []
    for row in clk_rows:
        r_list = list(row)
        norm_clk_rows_raw.append(r_list)
        base_part = (r_list + [""] * base_len)[:base_len]
        mode_part = r_list[base_len:]
        sheet_clk_rows.append(base_part + [""] + mode_part)

    clk_data_end = max(3 + DEFAULT_CLK_TREE_SLOTS - 1, 3 + len(norm_clk_rows_raw) + 19)
    sh_mode_calc, sh_mode_dd, cached_def_labels = _build_mode_calc_and_dd_sheets(
        cs_start=cs_start,
        cs_end=cs_end,
        clk_source_rows=norm_clk_sources,
        clk_rows=norm_clk_rows_raw,
        data_end=clk_data_end,
        num_mode_slots=num_mode_slots,
    )

    # Conditional-disable rules for 2_Clock_Tree (top-left row = 3, locked control cols):
    #   Col 4 (E, MUX Policy): disabled when Clk Name blank or MUX Type not in {GF_MUX, MUX}
    #   Col 6 (G, Div Ratio):  disabled when Clk Name blank or Div Type == NONE/INV/blank
    #   Col 7 (H, Sync Group): disabled when Clk Name blank or Div Type not in {SYNC_ICG, SYNC_50DUTY}
    clk_cond_disables = [
        (4, 'OR($B3="",AND(UPPER(TRIM($D3))<>"GF_MUX",UPPER(TRIM($D3))<>"MUX"))'),
        (6, 'OR($B3="",UPPER(TRIM($F3))="NONE",UPPER(TRIM($F3))="INV",TRIM($F3)="")'),
        (7, 'OR($B3="",AND(UPPER(TRIM($F3))<>"SYNC_ICG",UPPER(TRIM($F3))<>"SYNC_50DUTY"))'),
    ]

    sh_clk = _build_table_sheet(
        name="2_Clock_Tree",
        banner_title="Clock Tree Specification — 1 Row per Clock Channel (Default MHz & Live Mode Dropdowns)",
        banner_style=5,
        headers=clk_headers,
        data_rows=sheet_clk_rows,
        header_cells_override=header_ov,
        default_freq_col=_CLK_DEF_FREQ_COL,
        default_freq_cached=cached_def_labels,
        mode_slot_start_col=_CLK_MODE_START_COL,
        mode_slot_count=num_mode_slots,
        data_end_override=clk_data_end,
        cond_disable_specs=clk_cond_disables,
        text_cols={6},
    )

    # =========================================================================
    # Sheet 3: 3_Reset_Tree (Conditional-disable for Sync Stages & CBC Clocks)
    # =========================================================================
    rst_cond_disables = [
        (4, 'OR($B3="",UPPER(TRIM($F3))="ASYNC_PASS")'),
        (6, 'OR($B3="",LEFT(UPPER(TRIM($F3)),3)<>"CBC")'),
        (8, 'OR($B3="",UPPER(TRIM($H3))="NONE",TRIM($H3)="")'),
    ]

    rst_norm = []
    for rr in rst_rows:
        rrl = list(rr)
        if len(rrl) == 10:
            r_l = rrl[:8] + [""] + rrl[8:10]
        else:
            r_l = (rrl + [""] * 11)[:11]
        if str(r_l[5]).strip().upper() == "ASYNC_PASS":
            r_l[4] = ""  # Keep disabled Sync Stages blank (no formula overwrite!)
        if str(r_l[7]).strip().upper() == "NONE":
            r_l[8] = ""  # Keep disabled Bit Pos blank
        rst_norm.append(r_l)

    rst_data_end = max(3 + DEFAULT_RST_TREE_SLOTS - 1, 3 + len(rst_norm) + 19)
    sh_rst = _build_table_sheet(
        name="3_Reset_Tree",
        banner_title="Reset Tree & Clock-Branch Control Specification",
        banner_style=6,
        headers=RST_TREE_HEADERS,
        data_rows=rst_norm,
        data_end_override=rst_data_end,
        cond_disable_specs=rst_cond_disables,
    )

    write_rich_xlsx(out_path, [sh_overview, sh_clk, sh_rst, sh_mode_calc, sh_mode_dd])
