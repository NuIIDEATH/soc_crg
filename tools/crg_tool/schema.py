"""Strongly-typed IR schema & 3-Sheet Excel Parser (`1_Overview`, `2_Clock_Tree`, `3_Reset_Tree`).

Clean separation of Clock and Reset trees (supporting 1:1, 1:N, N:1 topologies and
multi-ICG CBC) while preserving 1-row-per-channel clock chain lowering (MUX -> OCC -> DIV -> ICG).
"""

from __future__ import annotations

import copy
import difflib
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .xlsx_io import read_xlsx
from .yaml_io import dump_yaml, load_yaml

SCHEMA_VERSION = "2.0"

_IDENT_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_]*$")
_SV_RDL_KEYWORDS = frozenset({
    "reset", "resetsignal", "fieldwidth", "regwidth", "accesswidth",
    # Complete IEEE 1800-2017 Table B.1 SystemVerilog reserved keywords
    "accept_on", "alias", "always", "always_comb", "always_ff", "always_latch", "and", "assert",
    "assign", "assume", "automatic", "before", "begin", "bind", "bins", "binsof", "bit", "break",
    "buf", "bufif0", "bufif1", "byte", "case", "casex", "casez", "cell", "chandle", "checker",
    "class", "clocking", "cmos", "config", "const", "constraint", "context", "continue", "cover",
    "covergroup", "coverpoint", "cross", "deassign", "default", "defparam", "design", "disable",
    "dist", "do", "edge", "else", "end", "endcase", "endchecker", "endclass", "endclocking",
    "endconfig", "endfunction", "endgenerate", "endgroup", "endinterface", "endmodule",
    "endpackage", "endprimitive", "endprogram", "endproperty", "endsequence", "endspecify",
    "endtable", "endtask", "enum", "event", "eventually", "expect", "export", "extends", "extern",
    "final", "first_match", "for", "force", "foreach", "forever", "fork", "forkjoin", "function",
    "generate", "genvar", "global", "highz0", "highz1", "if", "iff", "ifnone", "ignore_bins",
    "illegal_bins", "implements", "implies", "import", "incdir", "include", "initial", "inout",
    "input", "inside", "instance", "int", "integer", "interconnect", "interface", "intersect",
    "join", "join_any", "join_none", "large", "let", "liblist", "library", "local", "localparam",
    "logic", "longint", "macromodule", "matches", "medium", "modport", "module", "nand",
    "negedge", "nettype", "new", "nexttime", "nmos", "nor", "noshowcancelled", "not", "notif0",
    "notif1", "null", "or", "output", "package", "packed", "parameter", "pmos", "posedge",
    "primitive", "priority", "program", "property", "protected", "pull0", "pull1", "pulldown",
    "pullup", "pulsestyle_ondetect", "pulsestyle_onevent", "pure", "rand", "randc", "randcase",
    "randsequence", "rcmos", "real", "realtime", "ref", "reg", "reject_on", "release", "repeat",
    "restrict", "return", "rnmos", "rpmos", "rtran", "rtranif0", "rtranif1", "s_always",
    "s_eventually", "s_nexttime", "s_until", "s_until_with", "scalared", "sequence", "shortint",
    "shortreal", "showcancelled", "signed", "small", "soft", "solve", "specify", "specparam",
    "static", "string", "strong", "strong0", "strong1", "struct", "super", "supply0", "supply1",
    "sync_accept_on", "sync_reject_on", "table", "tagged", "task", "this", "throughout", "time",
    "timeprecision", "timeunit", "tran", "tranif0", "tranif1", "tri", "tri0", "tri1", "triand",
    "trior", "trireg", "type", "typedef", "union", "unique", "unique0", "unsigned", "until",
    "until_with", "untyped", "use", "uwire", "var", "vectored", "virtual", "void", "wait",
    "wait_order", "wand", "weak", "weak0", "weak1", "while", "wildcard", "wire", "with", "within",
    "wor", "xnor", "xor",
    # Complete SystemRDL 2.0 ANTLR lexer keywords (74 tokens + property names)
    "abstract", "accesstype", "addressingtype", "addrmap", "alias", "all", "alternate", "bit",
    "boolean", "bothedge", "bridge", "byte", "compact", "component", "componentwidth", "constraint",
    "default", "desc", "encode", "enum", "external", "false", "field", "fullalign", "hw", "inside",
    "int", "internal", "level", "longint", "mem", "na", "name", "negedge", "nonsticky", "number",
    "onreadtype", "onwritetype", "parent", "posedge", "precedencetype", "property", "r", "rclr",
    "real", "ref", "reg", "regalign", "regfile", "rset", "ruser", "rw", "rw1", "shortint",
    "shortreal", "signal", "signed", "string", "struct", "sw", "this", "true", "type", "unsigned",
    "w", "w1", "wclr", "with", "within", "woclr", "woset", "wot", "wr", "wset", "wuser", "wzc",
    "wzs", "wzt",
})
_DIV_DYN_RE = re.compile(r"^(\d+)\s*[-~]\s*(\d+)\s*(?:\(\s*(\d+)\s*\)|\s+(\d+))?$")
_DIV_FIX_RE = re.compile(r"^/?(\d+)(?:\.0+)?$")

VALID_CRG_ROLES = {"TOP", "SUBSYS"}
VALID_CLK_SRC_TYPES = {"OSC", "PLL", "LOCAL_PLL", "TOP_IN", "PAD", "SCAN"}
VALID_CLK_CELL_TYPES = {"MUX", "GF_MUX", "OCC", "DIV", "SYNC_DIV", "CLKEN", "ICG", "BUF", "INV"}
VALID_DIV_TYPES = {"NONE", "INT", "ICG", "SYNC_ICG", "SYNC_50DUTY", "CLKEN", "CLKEN_ALIGN", "INV"}
VALID_RST_SRC_TYPES = {"POR", "WDT", "SW_GLB", "EXT", "DBG", "TOP_IN"}
VALID_RST_MODES = {"SYNC", "ASYNC_PASS", "CBC_ASYNC", "CBC_SYNC_CLKON"}
VALID_GROUP_RELATIONS = {"ASYNC", "LOGICAL_EXCL", "PHYSICAL_EXCL"}
VALID_DFT_OCC_MODES = {"PLACEHOLDER", "INTERNAL", "EXTERNAL"}
VALID_RST_MASK_MODES = {"ALWAYS", "DEBUG_GATED", "DISABLED"}
ASIL_RANK = {"QM": 0, "ASIL_A": 1, "ASIL_B": 2, "ASIL_C": 3, "ASIL_D": 4}
VALID_ASIL_LEVELS = set(ASIL_RANK)
VALID_CSR_CPUIFS = {"apb3-flat", "apb4-flat", "axi4-lite-flat"}
_CSR_CPUIF_ALIASES = {
    "apb3": "apb3-flat",
    "apb3-flat": "apb3-flat",
    "apb4": "apb4-flat",
    "apb4-flat": "apb4-flat",
    "axi4-lite": "axi4-lite-flat",
    "axi4-lite-flat": "axi4-lite-flat",
    "axil": "axi4-lite-flat",
    "axil-flat": "axi4-lite-flat",
}


class SpecValidationError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        msg = f"CRG Spec validation failed with {len(errors)} error(s):\n" + "\n".join(
            f"  [{i+1}] {e}" for i, e in enumerate(errors)
        )
        super().__init__(msg)


@dataclass
class GlobalConfig:
    schema_version: str = SCHEMA_VERSION
    module_name: str = "soc_crg"
    crg_role: str = "TOP"
    subsys_name: str = "TOP"
    block_hier: str = ""
    crg_hier: str = ""
    mount_scope: str = ""                   # Internal: parent mount_path for scoped stitching
    mount_id: str = ""                      # Internal: local mount_id in [SUB_CRGS]
    mount_path: str = ""                    # Internal: slash-separated mount_id chain (e.g. pcie0/lane0)
    mount_prefix: str = ""                  # Internal: accumulated container hier prefix (excluding block_hier/crg_hier)
    apb_base_addr: str = "0x0000_0000"
    apb_base_addr_explicit: bool = True
    csr_cpuif: str = "apb3-flat"            # apb3-flat | apb4-flat | axi4-lite-flat
    apb_addr_width: int = 12
    apb_data_width: int = 32
    apb_clk_name: str = "clk_apb"
    apb_rst_name: str = "rst_apb_n"
    por_rst_name: str = "por_rst_n"
    # Full industrial ASIC DFT signal suite
    dft_scan_mode: str = "dft_scan_mode"
    dft_atpg_mode: str = "dft_atpg_mode"
    dft_atspeed_mode: str = "dft_atspeed_mode"
    dft_scan_en: str = "dft_scan_en"
    dft_cg_en: str = "dft_cg_en"
    dft_rst_bypass: str = "dft_rst_bypass"
    dft_rst_n: str = "dft_rst_n"
    dft_scan_clk: str = "dft_scan_clk"
    dft_occ_bypass: str = "dft_occ_bypass"
    dft_pll_bypass: str = "dft_pll_bypass"
    default_rst_sync_stages: int = 2
    cdc_constraint_mode: str = 'layered'
    cdc_default_max_delay: float = 20.0
    cdc_sync_margin: float = 0.8
    cdc_target_flow: str = 'asic'
    cdc_sync_stages: int = 2                # 2 or 3 stages for crg_cdc_sync (MTBF hardening)
    occ_capture_pulses: int = 2
    cbc_pre_cycles: int = 2
    cbc_hold_cycles: int = 4
    cbc_post_cycles: int = 2
    enable_clk_obs: bool = False
    enable_clk_en_status: bool = True       # Auto-generate RO CLK_EN_STATUS_<SUBSYS> 1-cycle settled status regs
    enable_rst_status: bool = True          # Auto-generate RO RST_STATUS_<SUBSYS> 1-cycle settled reset status regs
    clk_obs_div_bits: int = 3
    default_mux_policy: str = "EXPAND"  # EXPAND | LOCK_MAX | LOCK_FIRST (for MUXes with blank MUX Policy)
    auto_clk_anchor: bool = True            # Auto-insert size_only crg_clk_buf anchors on DIV/INV/exported MUX outputs
    dft_occ_mode: str = "PLACEHOLDER"       # PLACEHOLDER | INTERNAL | EXTERNAL
    export_hw_status: bool = False          # Export pll_lock_sync_*, cbc_busy_*, rst_cause_* ports for PMU/GIC
    rst_mask_mode: str = "ALWAYS"           # ALWAYS | DEBUG_GATED | DISABLED (ISO 26262 Phase 1)
    asil_level: str = "QM"                  # QM | ASIL_A | ASIL_B | ASIL_C | ASIL_D (ISO 26262 FFI)

    @property
    def crg_id(self) -> str:
        """Unique SoC-level CRG instance identifier (equals module_name for single-instance CRGs)."""
        return self.mount_path.replace("/", "_") or self.module_name

    @property
    def hier_instance(self) -> str:
        """Full relative hierarchy path to the CRG instance (`<block_hier>/<crg_hier>`)."""
        b = self.block_hier.strip("/")
        c = self.crg_hier.strip("/")
        if b and c:
            return f"{b}/{c}"
        return b or c or f"u_{self.crg_id}"

    @hier_instance.setter
    def hier_instance(self, val: str) -> None:
        s = (val or "").strip("/")
        if "/" in s:
            b, c = s.rsplit("/", 1)
            self.block_hier = b
            self.crg_hier = c
        else:
            self.block_hier = ""
            self.crg_hier = s


@dataclass
class ClkSource:
    name: str
    src_type: str
    freq_mhz_max: float
    duty_cycle: float = 50.0
    async_group: str = ""
    from_crg: str = ""
    src_signal: str = ""                    # Optional upstream port alias when src_signal != name
    ref_clk: str = ""
    has_lock: bool = False
    source_pin: str = ""                    # Optional Source Pin override (port, macro pin, or CRG_PIN)
    allow_lower_asil: bool = False          # Optional ISO 26262 FFI waiver on TOP_IN (requires external CMU)
    description: str = ""
    excel_row: int = 0


@dataclass
class ClkNode:
    name: str
    parents: list[str]
    cell_type: str
    div_min: int = 1
    div_max: int = 1
    div_default: int = 1
    sw_ctrl: bool = False
    icg_sw_ctrl: bool = False          # Used by SYNC_DIV when branch also has SW enable
    hw_cg: bool = False                # True -> exposes hw_clk_req_<name> for HW auto-CG
    hw_clk_ack: bool = False           # True -> exposes hw_clk_ack_<name> synchronized active status
    hw_req_src_clk: str = ""           # Optional YAML-only launch clock for hw_clk_req_<name> CDC closure
    sync_group: str = ""               # Phase-aligned sync divider group name
    sync_div_mode: str = "SYNC_ICG"    # SYNC_ICG | SYNC_50DUTY
    clken_leading: bool = True         # True: ARM leading-edge CLKEN (cnt==div-1); False: aligned (cnt==0)
    default_en: int = 1
    dft_bypass: bool = True
    subsystem: str = "SYS"
    export_port: bool = False
    reg_offset: int | None = None
    en_bit_pos: int | None = None           # Optional ECO bit lock in CLK_EN_<SUBSYS>
    channel_name: str = ""
    sta_mux_policy: str = ""           # Optional MUX STA policy: '' | EXPAND | LOCK_MAX | LOCK:<p> | EXPAND:<p1>,<p2>
    async_group: str = ""              # Optional node-level async_group override (isolates independent dividers)
    description: str = ""
    excel_row: int = 0

    @property
    def div_width(self) -> int:
        if self.cell_type not in {"DIV", "SYNC_DIV", "CLKEN"}:
            return 1
        return max(2, math.ceil(math.log2(max(2, self.div_max) + 1)))

    @property
    def sel_width(self) -> int:
        if self.cell_type not in {"MUX", "GF_MUX"}:
            return 1
        return max(1, math.ceil(math.log2(max(2, len(self.parents)))))


@dataclass
class RstSource:
    name: str
    src_type: str
    active_low: bool = True
    from_crg: str = ""
    src_signal: str = ""                    # Optional upstream port alias when src_signal != name
    allow_lower_asil: bool = False          # Optional ISO 26262 FFI waiver on TOP_IN (requires external safety monitor)
    description: str = ""
    excel_row: int = 0


@dataclass
class RstNode:
    name: str
    parents: list[str]
    sync_clk: str
    sync_stages: int = 2
    sw_ctrl: bool = False
    default_deassert: int = 1
    dft_bypass: bool = True
    rst_mode: str = "SYNC"            # SYNC | ASYNC_PASS | CBC_ASYNC | CBC_SYNC_CLKON
    cbc_clks: list[str] = field(default_factory=list)  # One or more ICG clocks gated by CBC
    subsystem: str = "SYS"
    export_port: bool = False
    rst_bit_pos: int | None = None          # Optional ECO bit lock in SW_RST_<SUBSYS>
    active_low: bool = True                 # True: active-low reset output (default); False: active-high output
    description: str = ""
    excel_row: int = 0

    @property
    def is_cbc(self) -> bool:
        return self.rst_mode in {"CBC_ASYNC", "CBC_SYNC_CLKON"}


@dataclass
class ClockGroupRule:
    group_name: str
    relation: str
    groups: list[list[str]]
    comment: str = ""
    excel_row: int = 0


@dataclass
class OperatingMode:
    """Chip / subsystem operating mode & voltage corner (drives MMMC mode overlay SDCs & FW tables)."""

    name: str                    # e.g. "LP", "MID", "NOM", "TURBO"
    voltage_mv: int = 800
    sub_modes: dict[str, str] = field(default_factory=dict)  # mount_id -> child mode name
    description: str = ""
    excel_row: int = 0
    auto_registered: bool = False


@dataclass
class SubCrgMount:
    """Recursive sub-CRG / harden mount entry in `[SUB_CRGS]`."""

    mount_id: str
    spec_file: str
    hier_path: str = ""
    apb_offset: str = "0x0000_0000"
    port_map: dict[str, str] = field(default_factory=dict)
    excel_row: int = 0
    apb_offset_explicit: bool = True


@dataclass
class CrgSpec:
    source_file: str = ""
    config: GlobalConfig = field(default_factory=GlobalConfig)
    clk_sources: list[ClkSource] = field(default_factory=list)
    clk_nodes: list[ClkNode] = field(default_factory=list)
    rst_sources: list[RstSource] = field(default_factory=list)
    rst_nodes: list[RstNode] = field(default_factory=list)
    clock_groups: list[ClockGroupRule] = field(default_factory=list)
    modes: list[OperatingMode] = field(default_factory=list)
    channel_mode_specs: dict[str, dict[str, str]] = field(default_factory=dict)  # channel_name -> {MODE_NAME: raw_cell}
    sub_crgs: list[SubCrgMount] = field(default_factory=list)
    channel_map: dict[str, dict[str, str]] = field(default_factory=dict)
    raw_clk_rows: list[dict[str, str]] = field(default_factory=list)
    raw_rst_rows: list[dict[str, str]] = field(default_factory=list)


_HEADER_ALIASES: dict[str, str] = {
    # 1_Overview [CONFIG]
    "parameter": "key",
    "value": "value",
    "description": "description",
    # 1_Overview [CLK_SOURCES] & [RST_SOURCES]
    "source name": "name",
    "type": "src_type",
    "max mhz": "freq_mhz_max",
    "duty %": "duty_cycle",
    "async group": "async_group",
    "provider crg": "from_crg",
    "ref clock": "ref_clk",
    "lock gate": "has_lock",
    "source pin": "source_pin",
    "active low": "active_low",
    # 1_Overview [MODES]
    "mode name": "mode_name",
    "voltage (mv)": "voltage_mv",
    "sub modes": "sub_modes",
    # 1_Overview [SUB_CRGS]
    "mount id": "mount_id",
    "spec file": "spec_file",
    "hier path": "hier_path",
    "apb offset": "apb_offset",
    # 1_Overview [CLOCK_GROUPS]
    "group name": "group_name",
    "relation": "relation",
    "clock sets": "clocks",
    "comment": "comment",
    "port map": "port_map",
    # 2_Clock_Tree
    "subsystem": "subsystem",
    "clock name": "clk_name",
    "source clocks": "clk_src",
    "mux type": "mux_type",
    "div type": "div_type",
    "div ratio": "div_ratio",
    "sync group": "sync_group",
    "icg mode": "icg_mode",
    "dft occ": "occ",
    "export": "export_port",
    "reg offset": "reg_offset",
    "mux policy": "sta_mux_policy",
    "sta mux policy": "sta_mux_policy",
    "default freq": "default_freq",
    # 3_Reset_Tree
    "reset name": "rst_name",
    "source resets": "rst_src",
    "sync clock": "sync_clk",
    "sync stages": "sync_stages",
    "reset mode": "rst_mode",
    "cbc clocks": "cbc_clks",
    "sw reset": "sw_rst",
    "bit pos": "bit_pos",
}


_MODE_COL_RE = re.compile(r"^mode\s*:\s*([A-Za-z_][A-Za-z0-9_]*)(?:\s*\([^)]*\))?$", re.IGNORECASE)


def _norm_header(cell: str) -> str:
    s = " ".join(cell.strip().split())
    mm = _MODE_COL_RE.match(s)
    if mm:
        return f"mode:{mm.group(1).upper()}"
    low = s.lower()
    return _HEADER_ALIASES.get(low, low)


_NA_TOKENS = {"", "-", "NA", "N/A"}


def _is_na(val: str) -> bool:
    return val.strip().upper() in _NA_TOKENS


def _clean_opt(val: str) -> str:
    s = (val or "").strip()
    return "" if s.upper() in _NA_TOKENS else s


def _parse_bool(val: str, default: bool, ctx: str, errors: list[str]) -> bool:
    s = val.strip().upper()
    if s in _NA_TOKENS:
        return default
    if s in {"Y", "YES", "1", "TRUE"}:
        return True
    if s in {"N", "NO", "0", "FALSE"}:
        return False
    errors.append(f"{ctx}: invalid boolean '{val}' (expected Y/N)")
    return default


def _parse_int(val: str, default: int, ctx: str, errors: list[str]) -> int:
    s = val.strip()
    if s.upper() in _NA_TOKENS:
        return default
    try:
        if s.lower().startswith("0x"):
            return int(s.replace("_", ""), 16)
        f = float(s)
        if not math.isfinite(f) or f != math.trunc(f):
            errors.append(f"{ctx}: invalid integer '{val}' (non-integer or non-finite)")
            return default
        return int(f)
    except (ValueError, OverflowError):
        errors.append(f"{ctx}: invalid integer '{val}'")
        return default


def _parse_opt_offset(val: str, ctx: str, errors: list[str]) -> int | None:
    off, _ = _parse_opt_offset_and_bit(val, ctx, errors)
    return off


def _parse_opt_bit_pos(val: str, ctx: str, errors: list[str]) -> int | None:
    s = (val or "").strip()
    if s.upper() in _NA_TOKENS:
        return None
    m = re.match(r"^(?:bit\s*:\s*)?(\d+)$", s, re.IGNORECASE)
    if not m:
        errors.append(f"{ctx}: invalid bit position '{val}' (use integer e.g. '5' or 'bit:5')")
        return None
    b = int(m.group(1))
    if b < 0 or b > 1023:
        errors.append(f"{ctx}: bit position ({b}) must be in range 0..1023")
        return None
    return b


def _parse_opt_offset_and_bit(val: str, ctx: str, errors: list[str]) -> tuple[int | None, int | None]:
    """Parse `Reg Offset` supporting `0x0040`, `bit:5`, or `0x0040, bit:5`."""
    s = (val or "").strip()
    if s.upper() in _NA_TOKENS:
        return (None, None)
    off: int | None = None
    bit_pos: int | None = None
    for part in [p.strip() for p in s.split(",") if p.strip()]:
        m_bit = re.match(r"^bit\s*:\s*(\d+)$", part, re.IGNORECASE)
        if m_bit:
            b = int(m_bit.group(1))
            if bit_pos is not None:
                errors.append(f"{ctx}: duplicate bit:<N> in '{val}'")
            elif b < 0 or b > 1023:
                errors.append(f"{ctx}: bit position ({b}) must be in range 0..1023")
            else:
                bit_pos = b
            continue
        try:
            if part.lower().startswith("0x"):
                cand = int(part.replace("_", ""), 16)
            else:
                f = float(part)
                if not math.isfinite(f) or f != math.trunc(f):
                    errors.append(f"{ctx}: invalid reg_offset '{val}'")
                    return (off, bit_pos)
                cand = int(f)
            if cand < 0 or (cand % 4) != 0:
                errors.append(f"{ctx}: reg_offset '{val}' must be non-negative and 4-byte aligned")
            elif off is not None:
                errors.append(f"{ctx}: duplicate register offset in '{val}'")
            else:
                off = cand
        except (ValueError, OverflowError):
            errors.append(f"{ctx}: invalid reg_offset '{val}' (use 0x0040, bit:5, or 0x0040, bit:5)")
    return (off, bit_pos)


def _parse_sub_modes(raw: Any, ctx: str, errors: list[str]) -> dict[str, str]:
    """Parse `Sub Modes` mapping (`cpu=NOM, npu=TURBO` or YAML dict)."""
    out: dict[str, str] = {}
    if raw is None:
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k).strip()
            vs = str(v).strip().upper()
            if ks and vs:
                _check_ident(ks, f"{ctx}.sub_modes.{ks}", errors)
                _check_ident(vs, f"{ctx}.sub_modes.{ks}", errors)
                out[ks] = vs
        return out
    s = str(raw).strip()
    if s.upper() in _NA_TOKENS:
        return out
    for item in re.split(r"[;,]", s):
        tok = item.strip()
        if not tok:
            continue
        if "=" not in tok:
            errors.append(f"{ctx}: invalid sub_modes entry '{tok}' (expected 'mount_id=MODE')")
            continue
        k, v = [p.strip() for p in tok.split("=", 1)]
        vu = v.upper()
        _check_ident(k, f"{ctx}.sub_modes.{k}", errors)
        _check_ident(vu, f"{ctx}.sub_modes.{k}", errors)
        out[k] = vu
    return out


def _add_hex_offsets(a: str, b: str) -> str:
    va = int((a or "0x0").replace("_", ""), 0)
    vb = int((b or "0x0").replace("_", ""), 0)
    return f"0x{va + vb:08X}"


def _parse_float(val: str, default: float, ctx: str, errors: list[str]) -> float:
    s = val.strip()
    if s.upper() in _NA_TOKENS:
        return default
    try:
        f = float(s)
        if not math.isfinite(f):
            errors.append(f"{ctx}: non-finite float '{val}'")
            return default
        return f
    except ValueError:
        errors.append(f"{ctx}: invalid float '{val}'")
        return default


def _split_list(val: str) -> list[str]:
    if _is_na(val):
        return []
    return [item.strip() for item in val.split(",") if item.strip() and not _is_na(item)]


def _check_ident(name: str, ctx: str, errors: list[str]) -> None:
    if not name or not _IDENT_RE.match(name):
        errors.append(f"{ctx}: invalid SystemVerilog/SystemRDL identifier '{name}'")
    elif name.lower() in _SV_RDL_KEYWORDS:
        errors.append(f"{ctx}: identifier '{name}' is a reserved SystemVerilog/SystemRDL keyword")


_MAX_DIV_RATIO = (1 << 31) - 1


def _parse_div_ratio(
    div_type: str, ratio_str: str, ctx: str, errors: list[str]
) -> tuple[bool, int, int, int, bool]:
    """Parse canonical (div_type, div_ratio) -> (has_div, div_min, div_max, div_default, sw_ctrl)."""
    s = ratio_str.strip().upper()
    if div_type in {"NONE", "INV"}:
        if s and s not in _NA_TOKENS and s != "NONE" and not (div_type == "INV" and s in {"1", "/1"}):
            errors.append(f"{ctx}: div_ratio '{ratio_str}' set while div_type is {div_type}")
        return (False, 1, 1, 1, False)

    if not s or s in _NA_TOKENS or s == "NONE":
        errors.append(f"{ctx}: div_type '{div_type}' requires a Div Ratio (e.g. '3' or '2-8 4')")
        return (False, 1, 1, 1, False)

    m_dyn = _DIV_DYN_RE.match(s)
    if m_dyn:
        dmin = int(m_dyn.group(1))
        dmax = int(m_dyn.group(2))
        def_str = m_dyn.group(3) or m_dyn.group(4)
        ddef = int(def_str) if def_str else dmin
        if dmin < 1:
            errors.append(f"{ctx}: dynamic divider min ({dmin}) must be >= 1")
            dmin = 1
        if dmax < 2 or dmax < dmin:
            errors.append(f"{ctx}: dynamic divider max ({dmax}) must be >= max(2, min={dmin})")
        if dmax > _MAX_DIV_RATIO:
            errors.append(f"{ctx}: dynamic divider max ({dmax}) exceeds 31-bit signed int/CSR limit ({_MAX_DIV_RATIO})")
        if not (dmin <= ddef <= dmax):
            errors.append(f"{ctx}: divider default ({ddef}) must be within [{dmin}, {dmax}]")
        return (True, dmin, max(2, dmax), ddef, True)

    m_fix = _DIV_FIX_RE.match(s)
    if m_fix:
        dval = int(m_fix.group(1))
        if dval < 1:
            errors.append(f"{ctx}: divider ratio ({dval}) must be >= 1")
            return (False, 1, 1, 1, False)
        if dval > _MAX_DIV_RATIO:
            errors.append(
                f"{ctx}: fixed divider ratio ({dval}) exceeds 31-bit signed int limit ({_MAX_DIV_RATIO})"
            )
            return (False, 1, 1, 1, False)
        if dval < 2 and div_type not in {"CLKEN", "CLKEN_ALIGN", "SYNC_ICG", "SYNC_50DUTY"}:
            return (False, 1, 1, 1, False)
        return (True, dval, dval, dval, False)

    errors.append(f"{ctx}: invalid div_ratio '{ratio_str}' (use '2', '3', or '2-8 4')")
    return (False, 1, 1, 1, False)


def _parse_mode_voltage_mv(raw: Any, ctx: str, errors: list[str]) -> int:
    """Shared non-negative voltage_mv parser for Excel [MODES] and YAML modes[]."""
    s = _str_val(raw)
    if not s:
        return 800
    vmv = _parse_int(s, 800, f"{ctx}.voltage_mv", errors)
    if vmv < 0:
        errors.append(f"{ctx}.voltage_mv: voltage_mv ({vmv}) must be non-negative (>= 0)")
    return vmv


def _ensure_mode_registered(spec: CrgSpec, mname: str) -> None:
    mu = mname.strip().upper()
    if not mu:
        return
    if not any(m.name == mu for m in spec.modes):
        spec.modes.append(
            OperatingMode(
                name=mu,
                voltage_mv=0,
                description="Auto-registered from 2_Clock_Tree",
                auto_registered=True,
            )
        )


def _parse_sectioned_overview(
    rows: list[tuple[int, list[str]]],
    errors: list[str] | None = None,
) -> dict[str, list[tuple[int, dict[str, str]]]]:
    sections: dict[str, list[tuple[int, dict[str, str]]]] = {}
    curr_sec: str | None = None
    header_map: dict[str, int] | None = None

    for row_num, vals in rows:
        first = vals[0].strip() if vals else ""
        if first.startswith("#"):
            continue
        if not first:
            if curr_sec is not None and header_map is not None and any(v.strip() for v in vals[1:]):
                if errors is not None:
                    errors.append(
                        f"Sheet '1_Overview' [{curr_sec}] row {row_num}: Column A (key/name) is blank "
                        "while other columns have data"
                    )
            continue
        m_sec = re.match(r"^\[([A-Z0-9_]+)\]", first)
        if m_sec:
            curr_sec = m_sec.group(1)
            sections.setdefault(curr_sec, [])
            header_map = None
            continue
        if curr_sec is None:
            continue
        if header_map is None:
            header_map = {_norm_header(h): idx for idx, h in enumerate(vals) if h.strip()}
            continue
        row_dict = {
            col_name: (vals[col_idx].strip() if col_idx < len(vals) else "")
            for col_name, col_idx in header_map.items()
        }
        if any(v != "" for v in row_dict.values()):
            sections[curr_sec].append((row_num, row_dict))
    return sections


def _extract_table(
    rows: list[tuple[int, list[str]]],
    sheet_name: str,
    required_cols: list[str],
    errors: list[str],
) -> list[tuple[int, dict[str, str]]]:
    header_map: dict[str, int] | None = None
    records: list[tuple[int, dict[str, str]]] = []

    for row_num, vals in rows:
        first = vals[0].strip() if vals else ""
        if first.startswith("#"):
            continue
        if header_map is None:
            cand = {_norm_header(h): idx for idx, h in enumerate(vals) if h.strip()}
            if all(c in cand for c in required_cols):
                header_map = cand
            continue
        row_dict = {
            col_name: (vals[col_idx].strip() if col_idx < len(vals) else "")
            for col_name, col_idx in header_map.items()
        }
        if any(v != "" for v in row_dict.values()):
            records.append((row_num, row_dict))

    if header_map is None:
        errors.append(f"Sheet '{sheet_name}': header row with required columns {required_cols} not found")
    return records


def _parse_from_crg_ref(raw_ref: str, explicit_sig: str, ctx: str, errors: list[str]) -> tuple[str, str]:
    """Parse `from_crg` with optional ':src_signal' port alias (e.g. 'top_crg:clk_cls0_ref')."""
    fc = (raw_ref or "").strip()
    sig = (explicit_sig or "").strip()
    if ":" in fc:
        left, right = [p.strip() for p in fc.split(":", 1)]
        fc = left
        if not sig:
            sig = right
    if fc:
        _check_ident(fc, f"{ctx}.from_crg", errors)
    if sig:
        _check_ident(sig, f"{ctx}.src_signal", errors)
    return fc, sig


def _parse_port_map_str(raw: str, ctx: str, errors: list[str]) -> dict[str, str]:
    """Parse semicolon/comma-separated 'dst_port=src_crg:src_sig' or 'dst_port=src_sig' pairs."""
    pmap: dict[str, str] = {}
    s = (raw or "").strip()
    if not s or s == "-":
        return pmap
    for item in re.split(r"[;,]", s):
        tok = item.strip()
        if not tok:
            continue
        if "=" not in tok:
            errors.append(f"{ctx}: invalid port_map entry '{tok}' (expected 'local_port=src_crg:src_sig' or 'local_port=src_sig')")
            continue
        k, v = [p.strip() for p in tok.split("=", 1)]
        _check_ident(k, f"{ctx}.port_map.{k}", errors)
        if not v:
            errors.append(f"{ctx}.port_map.{k}: mapping target cannot be empty")
            continue
        pmap[k] = v
    return pmap


def _build_global_config(cfg_kv: dict[str, str], errors: list[str]) -> GlobalConfig:
    schema_ver = (cfg_kv.get("schema_version", SCHEMA_VERSION) or SCHEMA_VERSION).strip()
    if not schema_ver.startswith("2."):
        errors.append(
            f"CONFIG.schema_version: unsupported '{schema_ver}' (expected '2.x', current '{SCHEMA_VERSION}')"
        )
    mod_name = cfg_kv.get("module_name", "soc_crg") or "soc_crg"
    role = (cfg_kv.get("crg_role", "TOP") or "TOP").upper()
    if role not in VALID_CRG_ROLES:
        errors.append(f"CONFIG.crg_role: invalid '{role}', expected {sorted(VALID_CRG_ROLES)}")
    subsys_name = (cfg_kv.get("subsys_name", role) or role).upper()
    raw_bh = (cfg_kv.get("block_hier", "") or "").strip("/")
    raw_ch = (cfg_kv.get("crg_hier", "") or "").strip("/")
    raw_hi = (cfg_kv.get("hier_instance", "") or "").strip("/")
    if not raw_bh and not raw_ch and raw_hi:
        if "/" in raw_hi:
            raw_bh, raw_ch = raw_hi.rsplit("/", 1)
        else:
            raw_ch = raw_hi
    if not raw_ch:
        raw_ch = f"u_{mod_name}"
    _check_ident(mod_name, "CONFIG.module_name", errors)
    _check_ident(subsys_name, "CONFIG.subsys_name", errors)

    raw_apb_base = str(cfg_kv.get("apb_base_addr", "") or "").strip()
    apb_base_explicit = bool(raw_apb_base)
    apb_base_str = raw_apb_base or "0x0000_0000"
    base_int = 0
    try:
        base_int = int(apb_base_str.replace("_", ""), 0)
        if base_int < 0 or (base_int % 4) != 0:
            errors.append(f"CONFIG.apb_base_addr: '{apb_base_str}' must be non-negative and 4-byte aligned")
    except ValueError:
        errors.append(f"CONFIG.apb_base_addr: invalid integer/hex address '{apb_base_str}'")

    raw_cpuif = str(cfg_kv.get("csr_cpuif", "apb3-flat") or "apb3-flat").strip().lower()
    csr_cpuif = _CSR_CPUIF_ALIASES.get(raw_cpuif, "")
    if csr_cpuif not in VALID_CSR_CPUIFS:
        errors.append(
            f"CONFIG.csr_cpuif: invalid '{raw_cpuif}' (use apb3-flat, apb4-flat, or axi4-lite-flat)"
        )
        csr_cpuif = "apb3-flat"

    apb_aw = _parse_int(cfg_kv.get("apb_addr_width", "12"), 12, "CONFIG.apb_addr_width", errors)
    apb_dw = _parse_int(cfg_kv.get("apb_data_width", "32"), 32, "CONFIG.apb_data_width", errors)
    if not (8 <= apb_aw <= 20):
        errors.append(f"CONFIG.apb_addr_width: {apb_aw} out of valid range [8, 20]")
        apb_aw = max(8, min(20, apb_aw))
    if base_int % (1 << apb_aw):
        errors.append(f"CONFIG.apb_base_addr: {apb_base_str} must be aligned to its {1 << apb_aw}-byte window")
    if apb_dw != 32:
        errors.append(f"CONFIG.apb_data_width: {apb_dw} unsupported (CRG APB CSR requires 32-bit data width)")

    rst_stages = _parse_int(
        cfg_kv.get("default_rst_sync_stages", "2"), 2, "CONFIG.default_rst_sync_stages", errors
    )
    if rst_stages < 2:
        errors.append(f"CONFIG.default_rst_sync_stages: {rst_stages} must be >= 2")
    occ_pulses = _parse_int(cfg_kv.get("occ_capture_pulses", "2"), 2, "CONFIG.occ_capture_pulses", errors)
    if occ_pulses < 1 or occ_pulses > 16:
        errors.append(f"CONFIG.occ_capture_pulses: {occ_pulses} must be in [1, 16]")
    cbc_pre = _parse_int(cfg_kv.get("cbc_pre_cycles", "2"), 2, "CONFIG.cbc_pre_cycles", errors)
    cbc_hold = _parse_int(cfg_kv.get("cbc_hold_cycles", "4"), 4, "CONFIG.cbc_hold_cycles", errors)
    cbc_post = _parse_int(cfg_kv.get("cbc_post_cycles", "2"), 2, "CONFIG.cbc_post_cycles", errors)
    if cbc_pre < 1 or cbc_hold < 1 or cbc_post < 0:
        errors.append(
            f"CONFIG.cbc_*_cycles: invalid ({cbc_pre}, {cbc_hold}, {cbc_post}); require pre>=1, hold>=1, post>=0"
        )
    obs_bits = _parse_int(cfg_kv.get("clk_obs_div_bits", "3"), 3, "CONFIG.clk_obs_div_bits", errors)
    if not (1 <= obs_bits <= 6):
        errors.append(f"CONFIG.clk_obs_div_bits: {obs_bits} must be in [1, 6]")

    sig_fields = {
        "apb_clk_name": cfg_kv.get("apb_clk_name", "clk_apb") or "clk_apb",
        "apb_rst_name": cfg_kv.get("apb_rst_name", "rst_apb_n") or "rst_apb_n",
        "por_rst_name": cfg_kv.get("por_rst_name", "por_rst_n") or "por_rst_n",
        "dft_scan_mode": cfg_kv.get("dft_scan_mode", "dft_scan_mode") or "dft_scan_mode",
        "dft_atpg_mode": cfg_kv.get("dft_atpg_mode", "dft_atpg_mode") or "dft_atpg_mode",
        "dft_atspeed_mode": cfg_kv.get("dft_atspeed_mode", "dft_atspeed_mode") or "dft_atspeed_mode",
        "dft_scan_en": cfg_kv.get("dft_scan_en", "dft_scan_en") or "dft_scan_en",
        "dft_cg_en": cfg_kv.get("dft_cg_en", "dft_cg_en") or "dft_cg_en",
        "dft_rst_bypass": cfg_kv.get("dft_rst_bypass", "dft_rst_bypass") or "dft_rst_bypass",
        "dft_rst_n": cfg_kv.get("dft_rst_n", "dft_rst_n") or "dft_rst_n",
        "dft_scan_clk": cfg_kv.get("dft_scan_clk", "dft_scan_clk") or "dft_scan_clk",
        "dft_occ_bypass": cfg_kv.get("dft_occ_bypass", "dft_occ_bypass") or "dft_occ_bypass",
        "dft_pll_bypass": cfg_kv.get("dft_pll_bypass", "dft_pll_bypass") or "dft_pll_bypass",
    }
    for k, v in sig_fields.items():
        _check_ident(v, f"CONFIG.{k}", errors)

    raw_occ_mode = str(cfg_kv.get("dft_occ_mode", "PLACEHOLDER") or "PLACEHOLDER").strip().upper()
    if raw_occ_mode not in VALID_DFT_OCC_MODES:
        errors.append(
            f"CONFIG.dft_occ_mode: invalid '{raw_occ_mode}' (use PLACEHOLDER, INTERNAL, or EXTERNAL)"
        )
        raw_occ_mode = "PLACEHOLDER"

    cdc_constraint_mode = cfg_kv.get("cdc_constraint_mode", "layered").strip().lower()
    cdc_target_flow = cfg_kv.get("cdc_target_flow", "asic").strip().lower()
    cdc_default_max_delay = _parse_float(cfg_kv.get("cdc_default_max_delay", ""), 20.0, "CONFIG.cdc_default_max_delay", errors)
    cdc_sync_margin = _parse_float(cfg_kv.get("cdc_sync_margin", ""), 0.8, "CONFIG.cdc_sync_margin", errors)
    if cdc_constraint_mode not in {"layered", "strict-async"}:
        errors.append("CONFIG.cdc_constraint_mode: expected layered or strict-async")
    if cdc_target_flow not in {"asic", "fpga"}:
        errors.append("CONFIG.cdc_target_flow: expected asic or fpga")
    if cdc_default_max_delay < 0:
        errors.append("CONFIG.cdc_default_max_delay: expected nonnegative ns")
    if not 0 < cdc_sync_margin <= 1:
        errors.append("CONFIG.cdc_sync_margin: expected (0, 1]")
    cdc_stages = _parse_int(cfg_kv.get("cdc_sync_stages", "2"), 2, "CONFIG.cdc_sync_stages", errors)
    if cdc_stages < 2 or cdc_stages > 4:
        errors.append(f"CONFIG.cdc_sync_stages: must be 2..4 (got {cdc_stages})")
        cdc_stages = 2
    export_hw_status = _parse_bool(cfg_kv.get("export_hw_status", "N"), False, "CONFIG.export_hw_status", errors)
    raw_rmask_mode = (cfg_kv.get("rst_mask_mode", "ALWAYS") or "ALWAYS").strip().upper()
    if raw_rmask_mode not in VALID_RST_MASK_MODES:
        errors.append(
            f"CONFIG.rst_mask_mode: invalid '{raw_rmask_mode}', expected {sorted(VALID_RST_MASK_MODES)}"
        )
        raw_rmask_mode = "ALWAYS"
    raw_asil = (cfg_kv.get("asil_level", "QM") or "QM").strip().upper().replace("-", "_")
    if raw_asil not in VALID_ASIL_LEVELS:
        errors.append(
            f"CONFIG.asil_level: invalid '{raw_asil}', expected {sorted(VALID_ASIL_LEVELS, key=lambda k: ASIL_RANK[k])}"
        )
        raw_asil = "QM"

    return GlobalConfig(
        schema_version=schema_ver,
        module_name=mod_name,
        crg_role=role,
        subsys_name=subsys_name,
        block_hier=raw_bh,
        crg_hier=raw_ch,
        apb_base_addr=apb_base_str,
        apb_base_addr_explicit=apb_base_explicit,
        csr_cpuif=csr_cpuif,
        apb_addr_width=apb_aw,
        apb_data_width=apb_dw,
        apb_clk_name=sig_fields["apb_clk_name"],
        apb_rst_name=sig_fields["apb_rst_name"],
        por_rst_name=sig_fields["por_rst_name"],
        dft_scan_mode=sig_fields["dft_scan_mode"],
        dft_atpg_mode=sig_fields["dft_atpg_mode"],
        dft_atspeed_mode=sig_fields["dft_atspeed_mode"],
        dft_scan_en=sig_fields["dft_scan_en"],
        dft_cg_en=sig_fields["dft_cg_en"],
        dft_rst_bypass=sig_fields["dft_rst_bypass"],
        dft_rst_n=sig_fields["dft_rst_n"],
        dft_scan_clk=sig_fields["dft_scan_clk"],
        dft_occ_bypass=sig_fields["dft_occ_bypass"],
        dft_pll_bypass=sig_fields["dft_pll_bypass"],
        default_rst_sync_stages=rst_stages,
        cdc_constraint_mode=cdc_constraint_mode,
        cdc_default_max_delay=cdc_default_max_delay,
        cdc_sync_margin=cdc_sync_margin,
        cdc_target_flow=cdc_target_flow,
        cdc_sync_stages=cdc_stages,
        occ_capture_pulses=occ_pulses,
        cbc_pre_cycles=cbc_pre,
        cbc_hold_cycles=cbc_hold,
        cbc_post_cycles=cbc_post,
        enable_clk_obs=_parse_bool(cfg_kv.get("enable_clk_obs", "N"), False, "CONFIG.enable_clk_obs", errors),
        enable_clk_en_status=_parse_bool(
            cfg_kv.get("enable_clk_en_status", "Y"), True, "CONFIG.enable_clk_en_status", errors
        ),
        enable_rst_status=_parse_bool(
            cfg_kv.get("enable_rst_status", "Y"), True, "CONFIG.enable_rst_status", errors
        ),
        clk_obs_div_bits=obs_bits,
        default_mux_policy=_parse_default_mux_policy(
            cfg_kv.get("default_mux_policy") or cfg_kv.get("default_mux_sta_policy", "EXPAND"),
            "CONFIG.default_mux_policy",
            errors,
        ),
        auto_clk_anchor=_parse_bool(cfg_kv.get("auto_clk_anchor", "Y"), True, "CONFIG.auto_clk_anchor", errors),
        dft_occ_mode=raw_occ_mode,
        export_hw_status=export_hw_status,
        rst_mask_mode=raw_rmask_mode,
        asil_level=raw_asil,
    )


def _parse_default_mux_policy(val: str, ctx: str, errors: list[str]) -> str:
    s = (val or "EXPAND").strip().upper()
    if s in {"", "-", "NONE"}:
        return "EXPAND"
    if s not in {"EXPAND", "LOCK_MAX", "LOCK_FIRST"}:
        errors.append(f"{ctx}: invalid '{val}', expected EXPAND | LOCK_MAX | LOCK_FIRST")
        return "EXPAND"
    return s


def _parse_sta_mux_policy(
    raw_val: str,
    clk_srcs: list[str],
    is_mux: bool,
    ctx: str,
    errors: list[str],
) -> str:
    """Parse per-MUX `sta_mux_policy` cell into canonical form:
      - '' / '-' / 'AUTO' / 'DEFAULT' -> '' (inherit CONFIG.default_mux_policy)
      - 'EXPAND'                      -> 'EXPAND' (all branches)
      - 'LOCK_MAX'                    -> 'LOCK_MAX' (highest-frequency branch)
      - 'LOCK_FIRST'                  -> 'LOCK_FIRST' (first source clock branch)
      - 'LOCK:<p>' or '<p>'           -> 'LOCK:<p>' (single branch case_analysis lock)
      - 'EXPAND:<p1>,<p2>' or '<p1>,<p2>' -> 'EXPAND:<p1>,<p2>' (whitelist subset expand)
    """
    s = (raw_val or "").strip()
    if s.upper() in {"", "-", "NONE", "AUTO", "DEFAULT"}:
        return ""
    if not is_mux:
        errors.append(f"{ctx}: sta_mux_policy '{s}' is only valid on MUX/GF_MUX channels")
        return ""

    su = s.upper()
    if su in {"EXPAND", "LOCK_MAX", "LOCK_FIRST"}:
        return su

    if su.startswith("LOCK:"):
        target = s.split(":", 1)[1].strip()
        if target not in clk_srcs:
            errors.append(f"{ctx}: sta_mux_policy '{s}' references unknown parent '{target}' (valid: {clk_srcs})")
            return ""
        return f"LOCK:{target}"

    if su.startswith("EXPAND:"):
        raw_list = s.split(":", 1)[1].strip()
    else:
        raw_list = s

    chosen = _split_list(raw_list)
    if not chosen:
        errors.append(f"{ctx}: invalid empty sta_mux_policy '{s}'")
        return ""
    dedup: list[str] = []
    for p in chosen:
        if p not in clk_srcs:
            errors.append(
                f"{ctx}: sta_mux_policy '{s}' references unknown parent '{p}' "
                f"(valid parents: {clk_srcs}, or EXPAND / LOCK_MAX)"
            )
            return ""
        if p not in dedup:
            dedup.append(p)

    if len(dedup) == 1:
        return f"LOCK:{dedup[0]}"
    if len(dedup) == len(clk_srcs):
        return "EXPAND"
    return "EXPAND:" + ",".join(dedup)


def _lower_clock_row(row_num: int, r: dict[str, str], spec: CrgSpec, errors: list[str]) -> None:
    """Lower ONE channel row from `2_Clock_Tree` into atomic MUX -> DIV/SYNC_DIV -> ICG -> OCC nodes."""
    mod = spec.config.module_name
    ctx = f"{mod}:2_Clock_Tree row {row_num}"
    subsys = (r.get("subsystem", spec.config.subsys_name) or spec.config.subsys_name).upper()
    clk_name = r.get("clk_name", "").strip()
    clk_srcs = _split_list(r.get("clk_src", ""))
    mux_type = (_clean_opt(r.get("mux_type", "")) or "NONE").upper()
    occ_en = _parse_bool(r.get("occ", "N"), False, f"{ctx}.occ", errors)

    sync_grp = _clean_opt(r.get("sync_group", ""))
    if sync_grp.upper() == "NONE":
        sync_grp = ""
    if sync_grp:
        _check_ident(sync_grp, f"{ctx}.sync_group", errors)

    div_type = (_clean_opt(r.get("div_type", "")) or "NONE").upper()
    div_ratio = _clean_opt(r.get("div_ratio", ""))
    if div_type not in VALID_DIV_TYPES:
        errors.append(
            f"{ctx}: invalid div_type '{div_type}' "
            "(use NONE, INT, ICG, SYNC_ICG, SYNC_50DUTY, CLKEN, CLKEN_ALIGN, or INV)"
        )
        div_type = "NONE"

    has_div, div_min, div_max, div_def, div_sw = _parse_div_ratio(
        div_type, div_ratio, f"{ctx}.div_ratio", errors
    )
    if div_type in {"SYNC_ICG", "SYNC_50DUTY"} and not sync_grp:
        errors.append(f"{ctx} ({clk_name}): div_type '{div_type}' requires a Sync Group name")
    if sync_grp and div_type not in {"SYNC_ICG", "SYNC_50DUTY"}:
        errors.append(
            f"{ctx} ({clk_name}): sync_group '{sync_grp}' requires div_type SYNC_ICG or SYNC_50DUTY"
        )

    icg_mode = (_clean_opt(r.get("icg_mode", "")) or "NONE").upper()
    export_port = _parse_bool(r.get("export_port", "N"), False, f"{ctx}.export_port", errors)
    reg_off, en_bit_pos = _parse_opt_offset_and_bit(r.get("reg_offset", ""), f"{ctx}.reg_offset", errors)
    raw_sta_mux_pol = _clean_opt(r.get("sta_mux_policy", ""))
    node_async_grp = _clean_opt(r.get("async_group", ""))
    if node_async_grp.upper() == "NONE":
        node_async_grp = ""
    if node_async_grp:
        _check_ident(node_async_grp, f"{ctx}.async_group", errors)
    desc = r.get("description", "")

    _check_ident(subsys, f"{ctx}.subsystem", errors)
    _check_ident(clk_name, f"{ctx}.clk_name", errors)
    if not clk_srcs:
        errors.append(f"{ctx} ({clk_name}): clk_src cannot be empty")
        return
    if len(set(clk_srcs)) != len(clk_srcs):
        errors.append(f"{ctx} ({clk_name}): duplicate source clocks in clk_src '{r.get('clk_src', '')}'")
    if mux_type not in {"NONE", "GF_MUX", "MUX"}:
        errors.append(f"{ctx}: invalid mux_type '{mux_type}'")
    if icg_mode not in {"NONE", "SW_ON", "SW_OFF", "SW_ON_HW", "SW_OFF_HW", "FIXED_ON"}:
        errors.append(f"{ctx}: invalid icg_mode '{icg_mode}'")

    is_mux_row = len(clk_srcs) >= 2 or mux_type in {"GF_MUX", "MUX"}
    sta_mux_policy = _parse_sta_mux_policy(raw_sta_mux_pol, clk_srcs, is_mux_row, f"{ctx}.sta_mux_policy", errors)

    icg_has_sw = icg_mode in {"SW_ON", "SW_OFF", "SW_ON_HW", "SW_OFF_HW"}
    icg_has_hw = icg_mode in {"SW_ON_HW", "SW_OFF_HW"}
    icg_def_en = 0 if icg_mode in {"SW_OFF", "SW_OFF_HW"} else 1

    stages: list[tuple[str, dict[str, Any]]] = []
    if is_mux_row:
        eff_mux = mux_type if mux_type in {"GF_MUX", "MUX"} else "GF_MUX"
        if len(clk_srcs) < 2:
            errors.append(f"{ctx} ({clk_name}): {eff_mux} requires >=2 comma-separated clk_src")
        stages.append(
            ("MUX", {"cell_type": eff_mux, "parents": clk_srcs, "sw_ctrl": True, "sta_mux_policy": sta_mux_policy})
        )

    is_clken_row = has_div and div_type in {"CLKEN", "CLKEN_ALIGN"}
    if is_clken_row:
        if occ_en:
            errors.append(f"{ctx} ({clk_name}): CLKEN channel is a synchronous enable pulse, cannot insert OCC (occ=Y)")
        stages.append(
            (
                "CLKEN",
                {
                    "cell_type": "CLKEN",
                    "div_min": max(1, div_min),
                    "div_max": max(1, div_max),
                    "div_default": max(1, div_def),
                    "sw_ctrl": div_sw,
                    "icg_sw_ctrl": icg_has_sw,
                    "hw_cg": icg_has_hw,
                    "default_en": icg_def_en,
                    "clken_leading": (div_type == "CLKEN"),
                },
            )
        )
    elif div_type in {"SYNC_ICG", "SYNC_50DUTY", "ICG"} and has_div:
        eff_sync_grp = sync_grp if sync_grp else f"icgdiv_{clk_name}"
        eff_sync_mode = div_type if div_type in {"SYNC_ICG", "SYNC_50DUTY"} else "SYNC_ICG"
        stages.append(
            (
                "SYNC_DIV",
                {
                    "cell_type": "SYNC_DIV",
                    "div_min": max(1, div_min),
                    "div_max": max(1, div_max),
                    "div_default": max(1, div_def),
                    "sw_ctrl": div_sw,
                    "icg_sw_ctrl": icg_has_sw,
                    "hw_cg": icg_has_hw,
                    "default_en": icg_def_en,
                    "sync_group": eff_sync_grp,
                    "sync_div_mode": eff_sync_mode,
                },
            )
        )
    else:
        if div_type == "INV":
            stages.append(("INV", {"cell_type": "INV"}))
        if has_div:
            stages.append(
                (
                    "DIV",
                    {
                        "cell_type": "DIV",
                        "div_min": div_min,
                        "div_max": div_max,
                        "div_default": div_def,
                        "sw_ctrl": div_sw,
                    },
                )
            )
        if icg_mode != "NONE":
            stages.append(
                (
                    "ICG",
                    {
                        "cell_type": "ICG",
                        "sw_ctrl": icg_has_sw,
                        "hw_cg": icg_has_hw,
                        "default_en": icg_def_en,
                    },
                )
            )
    if occ_en and not is_clken_row:
        # OCC MUST be placed AFTER MUX & DIV (at the final channel output boundary)
        # so downstream dividers never swallow 2-pulse At-Speed capture bursts!
        stages.append(("OCC", {"cell_type": "OCC"}))
    if not stages:
        stages.append(("BUF", {"cell_type": "BUF"}))

    clock_stages = [tag for tag, _ in stages if tag in {"MUX", "DIV", "SYNC_DIV", "INV"}]
    if node_async_grp and not clock_stages:
        errors.append(f"{ctx} ({clk_name}): async_group requires a generated clock, not a pass-through or enable")
    ch_record: dict[str, str] = {}
    curr_parent = clk_srcs[0]
    pin_remaining = reg_off
    bit_remaining = en_bit_pos

    row_hw_ack = _parse_bool(r.get("hw_clk_ack", "N"), False, f"{ctx}.hw_clk_ack", errors)
    if row_hw_ack and (icg_mode in {"NONE", "FIXED_ON"} or not any(t == "ICG" for t, _ in stages)):
        errors.append(
            f"{ctx} ({clk_name}): hw_clk_ack=Y requires a standalone SW/HW ICG stage "
            f"(not supported on {icg_mode} or div_type '{div_type}' without standalone ICG)"
        )
    row_hw_req_src = _clean_opt(r.get("hw_req_src_clk", ""))
    if row_hw_req_src:
        if not any(cfg.get("hw_cg", False) for _, cfg in stages):
            errors.append(
                f"{ctx} ({clk_name}): hw_req_src_clk '{row_hw_req_src}' requires a HW auto-CG stage "
                f"(icg_mode SW_ON_HW or SW_OFF_HW)"
            )
        elif row_hw_req_src.upper() == "EXTERNAL":
            row_hw_req_src = "EXTERNAL"
        elif "." in row_hw_req_src:
            lhs, rhs = row_hw_req_src.split(".", 1)
            _check_ident(lhs.strip(), f"{ctx}.hw_req_src_clk(crg)", errors)
            _check_ident(rhs.strip(), f"{ctx}.hw_req_src_clk(clk)", errors)
            row_hw_req_src = f"{lhs.strip()}.{rhs.strip()}"
        else:
            _check_ident(row_hw_req_src, f"{ctx}.hw_req_src_clk", errors)

    for s_idx, (tag, cfg) in enumerate(stages):
        is_last = s_idx == len(stages) - 1
        node_name = clk_name if is_last else f"{clk_name}_{tag.lower()}"
        parents = cfg.get("parents", [curr_parent])
        node_pin: int | None = None
        if pin_remaining is not None and tag in {"MUX", "DIV", "SYNC_DIV", "CLKEN"} and cfg.get("sw_ctrl", False):
            node_pin = pin_remaining
            pin_remaining = None
        node_bit: int | None = None
        if bit_remaining is not None and (
            (tag == "ICG" and cfg.get("sw_ctrl", False))
            or (tag in {"SYNC_DIV", "CLKEN"} and cfg.get("icg_sw_ctrl", False))
        ):
            node_bit = bit_remaining
            bit_remaining = None

        spec.clk_nodes.append(
            ClkNode(
                name=node_name,
                parents=parents,
                cell_type=cfg["cell_type"],
                div_min=cfg.get("div_min", 1),
                div_max=cfg.get("div_max", 1),
                div_default=cfg.get("div_default", 1),
                sw_ctrl=cfg.get("sw_ctrl", False),
                icg_sw_ctrl=cfg.get("icg_sw_ctrl", False),
                hw_cg=cfg.get("hw_cg", False),
                hw_clk_ack=(row_hw_ack if tag == "ICG" else False),
                hw_req_src_clk=(row_hw_req_src if cfg.get("hw_cg", False) else ""),
                sync_group=cfg.get("sync_group", ""),
                sync_div_mode=cfg.get("sync_div_mode", "SYNC_ICG"),
                clken_leading=cfg.get("clken_leading", True),
                default_en=cfg.get("default_en", 1),
                dft_bypass=True,
                subsystem=subsys,
                export_port=export_port if is_last else False,
                reg_offset=node_pin,
                en_bit_pos=node_bit,
                channel_name=clk_name,
                sta_mux_policy=cfg.get("sta_mux_policy", ""),
                async_group=node_async_grp if clock_stages and tag == clock_stages[-1] else "",
                description=desc if is_last else f"{clk_name} internal {tag} stage",
                excel_row=row_num,
            )
        )
        ch_record[tag.lower()] = node_name
        curr_parent = node_name

    if pin_remaining is not None:
        errors.append(
            f"{ctx} ({clk_name}): reg_offset 0x{pin_remaining:03X} cannot be pinned on an ICG/BUF/fixed-only row "
            "(ICG enables are packed into subsystem CLK_EN_<SUBSYS> registers)"
        )
    if bit_remaining is not None:
        errors.append(
            f"{ctx} ({clk_name}): bit:{bit_remaining} requires a SW-controlled ICG (icg_mode SW_ON/SW_OFF/SW_ON_HW/SW_OFF_HW)"
        )

    spec.channel_map[clk_name] = ch_record
    # Capture per-mode frequency targets (`Mode: <NAME>` columns in Excel or `modes:` dict in YAML)
    row_modes: dict[str, str] = {}
    for k, v in r.items():
        if k.startswith("mode:") and v.strip():
            mname = k.split(":", 1)[1].strip().upper()
            _check_ident(mname, f"{ctx}.modes.{mname}", errors)
            _ensure_mode_registered(spec, mname)
            row_modes[mname] = v.strip()
    if row_modes:
        spec.channel_mode_specs[clk_name] = row_modes


def _parse_reset_row(row_num: int, r: dict[str, str], spec: CrgSpec, errors: list[str]) -> None:
    """Parse ONE reset row from `3_Reset_Tree` (supports 1:1, 1:N, N:1 & multi-ICG cbc_clks)."""
    mod = spec.config.module_name
    ctx = f"{mod}:3_Reset_Tree row {row_num}"
    subsys = (r.get("subsystem", spec.config.subsys_name) or spec.config.subsys_name).upper()
    rst_name = r.get("rst_name", "").strip()
    rst_srcs = _split_list(r.get("rst_src", ""))
    rst_mode = (_clean_opt(r.get("rst_mode", "")) or "SYNC").upper()
    raw_sync_clk = _clean_opt(r.get("sync_clk", ""))
    sync_clk = "ASYNC" if (rst_mode == "ASYNC_PASS" and not raw_sync_clk) else raw_sync_clk
    sync_stages = _parse_int(
        r.get("sync_stages", str(spec.config.default_rst_sync_stages)),
        spec.config.default_rst_sync_stages,
        f"{ctx}.sync_stages",
        errors,
    )
    cbc_clks = _split_list(r.get("cbc_clks", ""))
    sw_rst = (_clean_opt(r.get("sw_rst", "")) or "NONE").upper()
    rst_bit_pos = _parse_opt_bit_pos(r.get("bit_pos", ""), f"{ctx}.bit_pos", errors)
    export_port = _parse_bool(r.get("export_port", "Y"), True, f"{ctx}.export_port", errors)
    active_low = _parse_bool(r.get("active_low", "Y"), True, f"{ctx}.active_low", errors)
    desc = r.get("description", "")

    _check_ident(subsys, f"{ctx}.subsystem", errors)
    _check_ident(rst_name, f"{ctx}.rst_name", errors)
    if not rst_srcs:
        errors.append(f"{ctx} ({rst_name}): rst_src cannot be empty")
    elif len(set(rst_srcs)) != len(rst_srcs):
        errors.append(f"{ctx} ({rst_name}): duplicate source resets in rst_src '{r.get('rst_src', '')}'")
    if rst_mode not in VALID_RST_MODES:
        errors.append(f"{ctx} ({rst_name}): invalid rst_mode '{rst_mode}', expected {sorted(VALID_RST_MODES)}")
    if sw_rst not in {"NONE", "SW_REL", "SW_HOLD"}:
        errors.append(f"{ctx} ({rst_name}): invalid sw_rst '{sw_rst}', expected NONE | SW_REL | SW_HOLD")
    if rst_bit_pos is not None and sw_rst == "NONE":
        errors.append(f"{ctx} ({rst_name}): bit_pos={rst_bit_pos} requires sw_rst in {{SW_REL, SW_HOLD}}")
    if rst_mode == "SYNC":
        if not sync_clk or sync_clk.upper() == "ASYNC":
            errors.append(
                f"{ctx} ({rst_name}): rst_mode 'SYNC' requires an explicit sync_clk "
                "(use rst_mode='ASYNC_PASS' if unsynchronized pass-through is intended)"
            )
            sync_clk = "ASYNC"
        elif sync_stages < 2:
            errors.append(f"{ctx} ({rst_name}): sync_stages must be >= 2 for SYNC mode")
    elif rst_mode in {"CBC_ASYNC", "CBC_SYNC_CLKON"}:
        if not sync_clk or sync_clk.upper() == "ASYNC":
            errors.append(f"{ctx} ({rst_name}): rst_mode '{rst_mode}' requires an explicit sync_clk")
            sync_clk = "ASYNC"
        elif not cbc_clks:
            cbc_clks = [sync_clk]
    elif rst_mode == "ASYNC_PASS":
        sync_clk = "ASYNC"

    spec.rst_nodes.append(
        RstNode(
            name=rst_name,
            parents=rst_srcs,
            sync_clk=sync_clk,
            sync_stages=sync_stages,
            sw_ctrl=(sw_rst in {"SW_REL", "SW_HOLD"}),
            default_deassert=(0 if sw_rst == "SW_HOLD" else 1),
            dft_bypass=True,
            rst_mode=rst_mode,
            cbc_clks=cbc_clks,
            subsystem=subsys,
            export_port=export_port,
            rst_bit_pos=rst_bit_pos,
            active_low=active_low,
            description=desc,
            excel_row=row_num,
        )
    )


def load_crg_spec(spec_path: str | Path) -> CrgSpec:
    """Parse either a 3-Sheet CRG Excel workbook (.xlsx) or a text-based YAML SSOT (.yaml/.yml)."""
    path_obj = Path(spec_path)
    if path_obj.suffix.lower() in {".yaml", ".yml"}:
        return load_crg_spec_yaml(path_obj)
    return _load_crg_spec_xlsx(path_obj)


def _load_crg_spec_xlsx(path_obj: Path) -> CrgSpec:
    """Parse 3-Sheet CRG Excel workbook (`1_Overview`, `2_Clock_Tree`, `3_Reset_Tree`)."""
    raw = read_xlsx(path_obj)
    errors: list[str] = []

    for req_sh in ("1_Overview", "2_Clock_Tree", "3_Reset_Tree"):
        if req_sh not in raw:
            errors.append(f"{path_obj.name}: Missing required worksheet '{req_sh}' (found {list(raw.keys())})")
    if errors:
        raise SpecValidationError(errors)

    spec = CrgSpec(source_file=str(path_obj))
    sections = _parse_sectioned_overview(raw["1_Overview"], errors)
    for section in sorted(sections.keys() - {"CONFIG", "SUB_CRGS", "CLK_SOURCES", "RST_SOURCES", "MODES", "CLOCK_GROUPS"}):
        errors.append(f"Unknown 1_Overview section [{section}]. Use [SUB_CRGS] for child instances.")
    if "CONFIG" not in sections:
        raise SpecValidationError([f"{path_obj.name}: Sheet '1_Overview' missing [CONFIG] section"])

    cfg_kv: dict[str, str] = {}
    for row_num, r in sections["CONFIG"]:
        raw_k = r.get("key", "").strip().lower()
        if not raw_k:
            continue
        if raw_k in cfg_kv:
            errors.append(f"{path_obj.name}:1_Overview[CONFIG] row {row_num}: duplicate parameter '{raw_k}'")
            continue
        cfg_kv[raw_k] = r.get("value", "").strip()
    if "instance_name" in cfg_kv:
        errors.append("Unknown CONFIG.instance_name. Set Mount ID in the parent [SUB_CRGS] table.")
    unknown_cfg = {k: v for k, v in cfg_kv.items() if k != "instance_name"}
    _check_unknown_keys(unknown_cfg, _YAML_CONFIG_KEYS, f"{path_obj.name}:1_Overview[CONFIG]", errors)
    spec.config = _build_global_config(cfg_kv, errors)
    mod = spec.config.module_name

    # [CLK_SOURCES]
    for row_num, r in sections.get("CLK_SOURCES", []):
        ctx = f"{mod}:CLK_SOURCES row {row_num}"
        name = r.get("name", "")
        _check_ident(name, ctx, errors)
        src_type = r.get("src_type", "").upper()
        if src_type not in VALID_CLK_SRC_TYPES:
            errors.append(f"{ctx} ({name}): invalid src_type '{src_type}'")
        f_max = _parse_float(r.get("freq_mhz_max", ""), 0.0, f"{ctx}.freq_mhz_max", errors)
        if f_max <= 0:
            errors.append(f"{ctx} ({name}): freq_mhz_max must be > 0")
        duty = _parse_float(r.get("duty_cycle", "50"), 50.0, f"{ctx}.duty_cycle", errors)
        if not (0.0 < duty < 100.0):
            errors.append(f"{ctx} ({name}): duty_cycle ({duty}) must be strictly within (0, 100)")
        async_grp = _clean_opt(r.get("async_group", "")) or f"grp_{name}"
        _check_ident(async_grp, f"{ctx}.async_group", errors)
        has_lock = _parse_bool(r.get("has_lock", ""), src_type in {"PLL", "LOCAL_PLL"}, f"{ctx}.has_lock", errors)
        if has_lock and src_type not in {"PLL", "LOCAL_PLL", "PAD"}:
            errors.append(f"{ctx} ({name}): has_lock=Y is only valid for PLL, LOCAL_PLL, or PAD sources (got '{src_type}')")
        fc, ssig = _parse_from_crg_ref(_clean_opt(r.get("from_crg", "")), _clean_opt(r.get("src_signal", "")), ctx, errors)
        if (fc or ssig) and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): from_crg/src_signal is only valid for TOP_IN clock sources (got '{src_type}')")
        ref_clk_v = _clean_opt(r.get("ref_clk", ""))
        if ref_clk_v and src_type not in {"PLL", "LOCAL_PLL"}:
            errors.append(f"{ctx} ({name}): ref_clk is only valid for PLL or LOCAL_PLL sources (got '{src_type}')")
        allow_lower_asil = _parse_bool(r.get("allow_lower_asil", "N"), False, f"{ctx}.allow_lower_asil", errors)
        if allow_lower_asil and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): allow_lower_asil=Y is only valid for TOP_IN clock sources (got '{src_type}')")
        spec.clk_sources.append(
            ClkSource(
                name=name, src_type=src_type, freq_mhz_max=f_max,
                duty_cycle=duty, async_group=async_grp, from_crg=fc, src_signal=ssig,
                ref_clk=ref_clk_v, has_lock=has_lock,
                source_pin=_clean_opt(r.get("source_pin", "")),
                allow_lower_asil=allow_lower_asil,
                description=r.get("description", ""),
                excel_row=row_num,
            )
        )

    # [RST_SOURCES]
    for row_num, r in sections.get("RST_SOURCES", []):
        ctx = f"{mod}:RST_SOURCES row {row_num}"
        name = r.get("name", "")
        _check_ident(name, ctx, errors)
        src_type = r.get("src_type", "").upper()
        if src_type not in VALID_RST_SRC_TYPES:
            errors.append(f"{ctx} ({name}): invalid src_type '{src_type}'")
        active_low = _parse_bool(r.get("active_low", "Y"), True, f"{ctx}.active_low", errors)
        fc, ssig = _parse_from_crg_ref(_clean_opt(r.get("from_crg", "")), _clean_opt(r.get("src_signal", "")), ctx, errors)
        if (fc or ssig) and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): from_crg/src_signal is only valid for TOP_IN reset sources (got '{src_type}')")
        allow_lower_asil = _parse_bool(r.get("allow_lower_asil", "N"), False, f"{ctx}.allow_lower_asil", errors)
        if allow_lower_asil and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): allow_lower_asil=Y is only valid for TOP_IN reset sources (got '{src_type}')")
        spec.rst_sources.append(
            RstSource(
                name=name, src_type=src_type, active_low=active_low,
                from_crg=fc, src_signal=ssig, allow_lower_asil=allow_lower_asil,
                description=r.get("description", ""), excel_row=row_num,
            )
        )

    # [SUB_CRGS] (optional recursive sub-CRG / harden mount table)
    for row_num, r in sections.get("SUB_CRGS", []):
        ctx = f"{mod}:SUB_CRGS row {row_num}"
        mid = r.get("mount_id", "").strip()
        _check_ident(mid, f"{ctx}.mount_id", errors)
        sfile = _clean_opt(r.get("spec_file", ""))
        if not sfile:
            errors.append(f"{ctx} ({mid}): spec_file cannot be empty")
        hpath = _clean_opt(r.get("hier_path", "")).strip("/")
        raw_aoff = _clean_opt(r.get("apb_offset", ""))
        aoff_explicit = bool(raw_aoff)
        aoff = raw_aoff or "0x0000_0000"
        try:
            ai = int(aoff.replace("_", ""), 0)
            if ai < 0 or (ai % 4) != 0:
                errors.append(f"{ctx}.apb_offset: '{aoff}' must be non-negative and 4-byte aligned")
        except ValueError:
            errors.append(f"{ctx}.apb_offset: invalid address '{aoff}'")
        pmap = _parse_port_map_str(r.get("port_map", ""), ctx, errors)
        spec.sub_crgs.append(
            SubCrgMount(
                mount_id=mid, spec_file=sfile, hier_path=hpath,
                apb_offset=aoff, apb_offset_explicit=aoff_explicit,
                port_map=pmap, excel_row=row_num,
            )
        )

    # [MODES] (optional operating modes & voltage corners — parsed before 2_Clock_Tree to preserve order)
    seen_modes: set[str] = set()
    for row_num, r in sections.get("MODES", []):
        ctx = f"{mod}:MODES row {row_num}"
        mname = (r.get("mode_name", "") or r.get("name", "")).strip().upper()
        _check_ident(mname, f"{ctx}.mode_name", errors)
        if mname in seen_modes:
            errors.append(f"{ctx}: duplicate mode '{mname}'")
            continue
        seen_modes.add(mname)
        vmv = _parse_mode_voltage_mv(r.get("voltage_mv", ""), ctx, errors)
        sub_m = _parse_sub_modes(r.get("sub_modes", ""), ctx, errors)
        spec.modes.append(OperatingMode(name=mname, voltage_mv=vmv, sub_modes=sub_m, description=r.get("description", ""), excel_row=row_num))

    # Sheet 2: `2_Clock_Tree`
    clk_records = _extract_table(raw["2_Clock_Tree"], "2_Clock_Tree", ["subsystem", "clk_name", "clk_src"], errors)
    for row_num, r in clk_records:
        spec.raw_clk_rows.append(dict(r))
        _lower_clock_row(row_num, r, spec, errors)

    # Sheet 3: `3_Reset_Tree`
    rst_records = _extract_table(raw["3_Reset_Tree"], "3_Reset_Tree", ["subsystem", "rst_name", "rst_src"], errors)
    for row_num, r in rst_records:
        spec.raw_rst_rows.append(dict(r))
        _parse_reset_row(row_num, r, spec, errors)

    # [CLOCK_GROUPS] (optional section in 1_Overview)
    for row_num, r in sections.get("CLOCK_GROUPS", []):
        ctx = f"{mod}:CLOCK_GROUPS row {row_num}"
        gname = r.get("group_name", "")
        _check_ident(gname, f"{ctx}.group_name", errors)
        rel = r.get("relation", "").upper()
        if rel not in VALID_GROUP_RELATIONS:
            errors.append(f"{ctx} ({gname}): invalid relation '{rel}'")
        raw_clk_str = r.get("clocks", "")
        raw_parts = raw_clk_str.split(";")
        if raw_clk_str.strip() and any(not part.strip() for part in raw_parts):
            errors.append(f"{ctx} ({gname}): clocks cannot contain empty subgroups")
        groups = [_split_list(part) for part in raw_parts if part.strip()]
        if len(groups) < 2:
            errors.append(f"{ctx} ({gname}): clocks requires >=2 ';'-separated groups")
        spec.clock_groups.append(
            ClockGroupRule(group_name=gname, relation=rel, groups=groups, comment=r.get("comment", ""), excel_row=row_num)
        )

    if errors:
        raise SpecValidationError(errors)
    return spec


def _str_val(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "Y" if v else "N"
    if isinstance(v, list):
        return ",".join(str(x) for x in v)
    return str(v).strip()


_YAML_TOP_KEYS: frozenset[str] = frozenset({
    "schema_version", "config", "clk_sources", "rst_sources", "modes",
    "clock_tree", "reset_tree", "clock_groups", "sub_crgs",
})
_YAML_CONFIG_KEYS: frozenset[str] = frozenset({
    "schema_version", "module_name", "crg_role", "subsys_name",
    "block_hier", "crg_hier", "hier_instance", "apb_base_addr", "csr_cpuif", "apb_addr_width",
    "apb_data_width", "apb_clk_name", "apb_rst_name", "por_rst_name",
    "dft_scan_mode", "dft_atpg_mode", "dft_atspeed_mode", "dft_scan_en",
    "dft_cg_en", "dft_rst_bypass", "dft_rst_n", "dft_scan_clk",
    "dft_occ_bypass", "dft_pll_bypass", "default_rst_sync_stages",
    "cdc_constraint_mode",
    "cdc_default_max_delay",
    "cdc_sync_margin",
    "cdc_target_flow",
    "cdc_sync_stages", "occ_capture_pulses", "cbc_pre_cycles",
    "cbc_hold_cycles", "cbc_post_cycles", "enable_clk_obs",
    "enable_clk_en_status", "enable_rst_status", "clk_obs_div_bits",
    "default_mux_policy", "default_mux_sta_policy", "auto_clk_anchor",
    "dft_occ_mode", "export_hw_status", "rst_mask_mode", "asil_level",
})
_YAML_CLK_SRC_KEYS: frozenset[str] = frozenset({
    "name", "src_type", "freq_mhz_max", "duty_cycle", "async_group",
    "from_crg", "src_signal", "ref_clk", "has_lock", "source_pin",
    "allow_lower_asil", "description",
})
_YAML_RST_SRC_KEYS: frozenset[str] = frozenset({
    "name", "src_type", "active_low", "from_crg", "src_signal",
    "allow_lower_asil", "description",
})
_YAML_MODE_KEYS: frozenset[str] = frozenset({
    "name", "mode_name", "voltage_mv", "sub_modes", "description",
})
_YAML_CLK_TREE_KEYS: frozenset[str] = frozenset({
    "subsystem", "clk_name", "clk_src", "mux_type", "sta_mux_policy",
    "mux_policy", "div_type", "div_ratio", "sync_group", "icg_mode",
    "hw_clk_ack", "hw_req_src_clk", "occ", "export_port", "reg_offset",
    "async_group", "description", "modes",
})
_YAML_RST_TREE_KEYS: frozenset[str] = frozenset({
    "subsystem", "rst_name", "rst_src", "sync_clk", "sync_stages", "rst_mode",
    "cbc_clks", "sw_rst", "active_low", "bit_pos", "export_port", "description",
})
_YAML_CLK_GROUP_KEYS: frozenset[str] = frozenset({
    "group_name", "relation", "groups", "clocks", "comment",
})
_YAML_SUB_CRG_KEYS: frozenset[str] = frozenset({
    "mount_id", "spec_file", "hier_path", "apb_offset", "port_map",
})

def _check_unknown_keys(
    entry: dict[Any, Any],
    allowed: frozenset[str] | set[str],
    ctx: str,
    errors: list[str],
    *,
    allow_prefix: tuple[str, ...] = (),
) -> None:
    """Reject unknown YAML mapping keys with difflib spelling suggestions."""
    allowed_sorted = sorted(allowed)
    for raw_k in entry:
        k = str(raw_k).strip().lower()
        if k in allowed or (allow_prefix and any(k.startswith(p) for p in allow_prefix)):
            continue
        matches = difflib.get_close_matches(k, allowed_sorted, n=1, cutoff=0.5)
        if matches:
            errors.append(f"{ctx}: unknown key '{k}' (did you mean '{matches[0]}'?)")
        else:
            errors.append(f"{ctx}: unknown key '{k}' (allowed: {allowed_sorted})")


def load_crg_spec_yaml(yaml_path: str | Path) -> CrgSpec:
    """Parse a human-readable, Git-friendly YAML SSOT specification into CrgSpec."""
    path_obj = Path(yaml_path)
    try:
        doc = load_yaml(path_obj.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SpecValidationError([f"{path_obj.name}: {exc}"]) from exc
    if not isinstance(doc, dict):
        raise SpecValidationError([f"{path_obj.name}: top-level YAML document must be a mapping"])

    errors: list[str] = []
    _check_unknown_keys(doc, _YAML_TOP_KEYS, f"{path_obj.name}:yaml", errors)
    spec = CrgSpec(source_file=str(path_obj))

    cfg_raw = doc.get("config") or {}
    if not isinstance(cfg_raw, dict):
        raise SpecValidationError([f"{path_obj.name}: 'config' must be a mapping"])
    _check_unknown_keys(cfg_raw, _YAML_CONFIG_KEYS, f"{path_obj.name}:yaml:config", errors)
    cfg_kv = {str(k).strip().lower(): _str_val(v) for k, v in cfg_raw.items() if v is not None}
    if "schema_version" in doc and "schema_version" not in cfg_kv:
        cfg_kv["schema_version"] = _str_val(doc["schema_version"])
    spec.config = _build_global_config(cfg_kv, errors)
    mod = spec.config.module_name

    # clk_sources
    for idx, entry in enumerate(doc.get("clk_sources") or [], start=1):
        ctx = f"{mod}:yaml:clk_sources[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: expected mapping")
            continue
        _check_unknown_keys(entry, _YAML_CLK_SRC_KEYS, ctx, errors)
        name = _str_val(entry.get("name"))
        _check_ident(name, ctx, errors)
        src_type = _str_val(entry.get("src_type")).upper()
        if src_type not in VALID_CLK_SRC_TYPES:
            errors.append(f"{ctx} ({name}): invalid src_type '{src_type}'")
        f_max = _parse_float(_str_val(entry.get("freq_mhz_max")), 0.0, f"{ctx}.freq_mhz_max", errors)
        if f_max <= 0:
            errors.append(f"{ctx} ({name}): freq_mhz_max must be > 0")
        duty = _parse_float(_str_val(entry.get("duty_cycle", 50.0)), 50.0, f"{ctx}.duty_cycle", errors)
        if not (0.0 < duty < 100.0):
            errors.append(f"{ctx} ({name}): duty_cycle ({duty}) must be strictly within (0, 100)")
        async_grp = _clean_opt(_str_val(entry.get("async_group"))) or f"grp_{name}"
        _check_ident(async_grp, f"{ctx}.async_group", errors)
        has_lock = _parse_bool(
            _str_val(entry.get("has_lock")), src_type in {"PLL", "LOCAL_PLL"}, f"{ctx}.has_lock", errors
        )
        if has_lock and src_type not in {"PLL", "LOCAL_PLL", "PAD"}:
            errors.append(f"{ctx} ({name}): has_lock=true is only valid for PLL, LOCAL_PLL, or PAD sources (got '{src_type}')")
        fc, ssig = _parse_from_crg_ref(
            _clean_opt(_str_val(entry.get("from_crg"))), _clean_opt(_str_val(entry.get("src_signal"))), ctx, errors
        )
        if (fc or ssig) and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): from_crg/src_signal is only valid for TOP_IN clock sources (got '{src_type}')")
        ref_clk_v = _clean_opt(_str_val(entry.get("ref_clk")))
        if ref_clk_v and src_type not in {"PLL", "LOCAL_PLL"}:
            errors.append(f"{ctx} ({name}): ref_clk is only valid for PLL or LOCAL_PLL sources (got '{src_type}')")
        allow_lower_asil = _parse_bool(
            _str_val(entry.get("allow_lower_asil", False)), False, f"{ctx}.allow_lower_asil", errors
        )
        if allow_lower_asil and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): allow_lower_asil=true is only valid for TOP_IN clock sources (got '{src_type}')")
        spec.clk_sources.append(
            ClkSource(
                name=name, src_type=src_type, freq_mhz_max=f_max,
                duty_cycle=duty, async_group=async_grp, from_crg=fc, src_signal=ssig,
                ref_clk=ref_clk_v, has_lock=has_lock,
                source_pin=_clean_opt(_str_val(entry.get("source_pin"))),
                allow_lower_asil=allow_lower_asil,
                description=_str_val(entry.get("description")), excel_row=idx,
            )
        )

    # rst_sources
    for idx, entry in enumerate(doc.get("rst_sources") or [], start=1):
        ctx = f"{mod}:yaml:rst_sources[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: expected mapping")
            continue
        _check_unknown_keys(entry, _YAML_RST_SRC_KEYS, ctx, errors)
        name = _str_val(entry.get("name"))
        _check_ident(name, ctx, errors)
        src_type = _str_val(entry.get("src_type")).upper()
        if src_type not in VALID_RST_SRC_TYPES:
            errors.append(f"{ctx} ({name}): invalid src_type '{src_type}'")
        active_low = _parse_bool(_str_val(entry.get("active_low", True)), True, f"{ctx}.active_low", errors)
        fc, ssig = _parse_from_crg_ref(
            _clean_opt(_str_val(entry.get("from_crg"))), _clean_opt(_str_val(entry.get("src_signal"))), ctx, errors
        )
        if (fc or ssig) and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): from_crg/src_signal is only valid for TOP_IN reset sources (got '{src_type}')")
        allow_lower_asil = _parse_bool(
            _str_val(entry.get("allow_lower_asil", False)), False, f"{ctx}.allow_lower_asil", errors
        )
        if allow_lower_asil and src_type != "TOP_IN":
            errors.append(f"{ctx} ({name}): allow_lower_asil=true is only valid for TOP_IN reset sources (got '{src_type}')")
        spec.rst_sources.append(
            RstSource(
                name=name, src_type=src_type, active_low=active_low,
                from_crg=fc, src_signal=ssig, allow_lower_asil=allow_lower_asil,
                description=_str_val(entry.get("description")), excel_row=idx,
            )
        )

    # sub_crgs (optional recursive sub-CRG / harden mount table)
    for idx, entry in enumerate(doc.get("sub_crgs") or [], start=1):
        ctx = f"{mod}:yaml:sub_crgs[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: expected mapping")
            continue
        _check_unknown_keys(entry, _YAML_SUB_CRG_KEYS, ctx, errors)
        mid = _str_val(entry.get("mount_id"))
        _check_ident(mid, f"{ctx}.mount_id", errors)
        sfile = _clean_opt(_str_val(entry.get("spec_file")))
        if not sfile:
            errors.append(f"{ctx} ({mid}): spec_file cannot be empty")
        hpath = _clean_opt(_str_val(entry.get("hier_path"))).strip("/")
        raw_aoff = _clean_opt(_str_val(entry.get("apb_offset")))
        aoff_explicit = bool(raw_aoff)
        aoff = raw_aoff or "0x0000_0000"
        try:
            ai = int(aoff.replace("_", ""), 0)
            if ai < 0 or (ai % 4) != 0:
                errors.append(f"{ctx}.apb_offset: '{aoff}' must be non-negative and 4-byte aligned")
        except ValueError:
            errors.append(f"{ctx}.apb_offset: invalid address '{aoff}'")
        pmap: dict[str, str] = {}
        raw_pm = entry.get("port_map")
        if isinstance(raw_pm, dict):
            for pk, pv in raw_pm.items():
                pks = str(pk).strip()
                _check_ident(pks, f"{ctx}.port_map.{pks}", errors)
                pvs = _str_val(pv)
                if not pvs:
                    errors.append(f"{ctx}.port_map.{pks}: mapping target cannot be empty")
                pmap[pks] = pvs
        elif isinstance(raw_pm, str):
            pmap = _parse_port_map_str(raw_pm, ctx, errors)
        spec.sub_crgs.append(
            SubCrgMount(
                mount_id=mid, spec_file=sfile, hier_path=hpath,
                apb_offset=aoff, apb_offset_explicit=aoff_explicit,
                port_map=pmap, excel_row=idx,
            )
        )

    # modes (parsed before clock_tree to preserve mode ordering)
    seen_yaml_modes: set[str] = set()
    for idx, entry in enumerate(doc.get("modes") or [], start=1):
        ctx = f"{mod}:yaml:modes[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: expected mapping")
            continue
        _check_unknown_keys(entry, _YAML_MODE_KEYS, ctx, errors)
        mname = _str_val(entry.get("name") or entry.get("mode_name")).upper()
        _check_ident(mname, f"{ctx}.name", errors)
        if mname in seen_yaml_modes:
            errors.append(f"{ctx}: duplicate mode '{mname}'")
            continue
        seen_yaml_modes.add(mname)
        vmv = _parse_mode_voltage_mv(entry.get("voltage_mv"), ctx, errors)
        sub_m = _parse_sub_modes(entry.get("sub_modes"), ctx, errors)
        spec.modes.append(OperatingMode(name=mname, voltage_mv=vmv, sub_modes=sub_m, description=_str_val(entry.get("description")), excel_row=idx))

    # clock_tree (channel-level entries -> identical lowering as 2_Clock_Tree)
    for idx, entry in enumerate(doc.get("clock_tree") or [], start=1):
        if not isinstance(entry, dict):
            errors.append(f"{mod}:yaml:clock_tree[{idx}]: expected mapping")
            continue
        _check_unknown_keys(entry, _YAML_CLK_TREE_KEYS, f"{mod}:yaml:clock_tree[{idx}]", errors, allow_prefix=("mode:",))
        row: dict[str, str] = {}
        for k, v in entry.items():
            kl = str(k).strip().lower()
            if kl == "modes":
                if v is not None and not isinstance(v, dict):
                    errors.append(f"{mod}:yaml:clock_tree[{idx}].modes: expected mapping (e.g. {{LP: \"100\"}})")
                elif isinstance(v, dict):
                    for mk, mv in v.items():
                        mvs = _str_val(mv)
                        if mvs:
                            row[f"mode:{str(mk).strip().upper()}"] = mvs
            elif kl.startswith("mode:"):
                if not kl[5:].strip():
                    errors.append(f"{mod}:yaml:clock_tree[{idx}]: empty mode suffix in key '{k}'")
                else:
                    row[f"mode:{kl[5:].strip().upper()}"] = _str_val(v)
            elif kl == "mux_policy" and "sta_mux_policy" not in row:
                row["sta_mux_policy"] = _str_val(v)
            else:
                row[kl] = _str_val(v)
        spec.raw_clk_rows.append(dict(row))
        _lower_clock_row(idx, row, spec, errors)

    # reset_tree (identical parsing as 3_Reset_Tree)
    for idx, entry in enumerate(doc.get("reset_tree") or [], start=1):
        if not isinstance(entry, dict):
            errors.append(f"{mod}:yaml:reset_tree[{idx}]: expected mapping")
            continue
        _check_unknown_keys(entry, _YAML_RST_TREE_KEYS, f"{mod}:yaml:reset_tree[{idx}]", errors)
        row = {str(k).strip().lower(): _str_val(v) for k, v in entry.items()}
        spec.raw_rst_rows.append(dict(row))
        _parse_reset_row(idx, row, spec, errors)

    # clock_groups
    for idx, entry in enumerate(doc.get("clock_groups") or [], start=1):
        ctx = f"{mod}:yaml:clock_groups[{idx}]"
        if not isinstance(entry, dict):
            errors.append(f"{ctx}: expected mapping")
            continue
        _check_unknown_keys(entry, _YAML_CLK_GROUP_KEYS, ctx, errors)
        gname = _str_val(entry.get("group_name"))
        _check_ident(gname, f"{ctx}.group_name", errors)
        rel = _str_val(entry.get("relation")).upper()
        if rel not in VALID_GROUP_RELATIONS:
            errors.append(f"{ctx} ({gname}): invalid relation '{rel}'")
        raw_grps = entry.get("groups")
        if isinstance(raw_grps, list):
            if any(not isinstance(g, list) or not [str(c).strip() for c in g if str(c).strip()] for g in raw_grps):
                errors.append(f"{ctx} ({gname}): clock_groups cannot contain empty subgroups")
            groups = [[str(c).strip() for c in g if str(c).strip()] for g in raw_grps if isinstance(g, list) and [str(c).strip() for c in g if str(c).strip()]]
        else:
            raw_parts = _str_val(entry.get("clocks")).split(";")
            if any(not part.strip() for part in raw_parts if _str_val(entry.get("clocks"))):
                errors.append(f"{ctx} ({gname}): clock_groups cannot contain empty subgroups")
            groups = [_split_list(part) for part in raw_parts if part.strip()]
        if len(groups) < 2:
            errors.append(f"{ctx} ({gname}): clock_groups requires >=2 groups")
        spec.clock_groups.append(
            ClockGroupRule(
                group_name=gname, relation=rel, groups=groups,
                comment=_str_val(entry.get("comment")), excel_row=idx,
            )
        )

    if errors:
        raise SpecValidationError(errors)
    return spec


def _apply_port_map_to_spec(
    spec: CrgSpec,
    port_map: dict[str, str],
    inst_label: str,
    errors: list[str],
) -> None:
    if not port_map:
        return
    clk_map = {s.name: s for s in spec.clk_sources if s.src_type == "TOP_IN"}
    rst_map = {s.name: s for s in spec.rst_sources if s.src_type == "TOP_IN"}
    for local_port, target_ref in port_map.items():
        if local_port in clk_map:
            fc, ssig = _parse_from_crg_ref(target_ref, "", f"{inst_label}.port_map.{local_port}", errors)
            if ":" in target_ref:
                clk_map[local_port].from_crg = fc
                clk_map[local_port].src_signal = ssig
            else:
                clk_map[local_port].src_signal = target_ref.strip()
        elif local_port in rst_map:
            fc, ssig = _parse_from_crg_ref(target_ref, "", f"{inst_label}.port_map.{local_port}", errors)
            if ":" in target_ref:
                rst_map[local_port].from_crg = fc
                rst_map[local_port].src_signal = ssig
            else:
                rst_map[local_port].src_signal = target_ref.strip()
        else:
            errors.append(
                f"{spec.config.module_name}/{inst_label}: port_map key '{local_port}' "
                "does not match any TOP_IN clock or reset source"
            )


def _apply_mux_policy_override(spec: CrgSpec, mux_policy: str) -> None:
    if mux_policy in {"LOCK_MAX", "LOCK_FIRST", "EXPAND"}:
        spec.config.default_mux_policy = mux_policy
    elif mux_policy in {"FORCE_LOCK_MAX", "FORCE_LOCK_FIRST", "FORCE_EXPAND"}:
        base_pol = mux_policy.removeprefix("FORCE_")
        spec.config.default_mux_policy = base_pol
        for cn in spec.clk_nodes:
            if cn.cell_type in {"MUX", "GF_MUX"}:
                cn.sta_mux_policy = base_pol


def expand_sub_crgs(
    root_path: str | Path,
    *,
    mux_policy: str = "",
    recurse: bool = True,
) -> tuple[CrgSpec, list[CrgSpec], dict[str, CrgSpec]]:
    """Recursively load & expand `[SUB_CRGS]` mounts starting from `root_path`.

    Returns `(root_spec, expanded_specs, raw_specs_by_mod)`.
    """
    rp = Path(root_path).resolve()
    root_spec = load_crg_spec(rp)
    _apply_mux_policy_override(root_spec, mux_policy)
    raw_by_mod: dict[str, CrgSpec] = {root_spec.config.module_name: root_spec}
    if not recurse or not root_spec.sub_crgs:
        return root_spec, [copy.deepcopy(root_spec)], raw_by_mod

    expanded: list[CrgSpec] = [copy.deepcopy(root_spec)]
    errors: list[str] = []

    def _walk(
        parent_spec: CrgSpec,
        parent_dir: Path,
        parent_mount_path: str,
        parent_mount_prefix: str,
        parent_apb_off: str,
        parent_apb_off_explicit: bool,
        visiting: set[Path],
    ) -> None:
        seen_mids: set[str] = set()
        for m in parent_spec.sub_crgs:
            if m.mount_id in seen_mids:
                errors.append(f"{parent_spec.config.crg_id}: duplicate mount_id '{m.mount_id}' in [SUB_CRGS]")
                continue
            seen_mids.add(m.mount_id)
            sub_p = (parent_dir / m.spec_file).resolve()
            if sub_p in visiting:
                errors.append(f"{parent_spec.config.crg_id}: circular [SUB_CRGS] reference to '{m.spec_file}'")
                continue
            if not sub_p.exists():
                errors.append(f"{parent_spec.config.crg_id}: missing [SUB_CRGS] spec_file '{sub_p}'")
                continue
            child_raw = load_crg_spec(sub_p)
            if int(m.apb_offset.replace("_", ""), 0) % (1 << child_raw.config.apb_addr_width):
                errors.append(f"{m.mount_id}: apb_offset must be naturally aligned to the child window")
            _apply_mux_policy_override(child_raw, mux_policy)
            key = child_raw.config.module_name
            if key in raw_by_mod and Path(raw_by_mod[key].source_file).resolve() != sub_p.resolve():
                key = str(sub_p.resolve())
            raw_by_mod.setdefault(key, child_raw)

            child_mount_path = f"{parent_mount_path}/{m.mount_id}" if parent_mount_path else m.mount_id
            child_mp = "/".join(p for p in [parent_mount_prefix, m.hier_path.strip("/")] if p)
            child_apb_off = _add_hex_offsets(parent_apb_off, m.apb_offset)

            child_spec = copy.deepcopy(child_raw)
            child_spec.sub_crgs = []
            child_spec.config.mount_scope = parent_mount_path
            child_spec.config.mount_id = m.mount_id
            child_spec.config.mount_path = child_mount_path
            child_spec.config.mount_prefix = child_mp
            orig_bh = child_raw.config.block_hier.strip("/")
            child_spec.config.block_hier = "/".join(p for p in [child_mp, orig_bh] if p)
            if not child_raw.config.crg_hier:
                child_spec.config.crg_hier = f"u_{child_raw.config.module_name}"
            _apply_port_map_to_spec(child_spec, m.port_map, child_spec.config.crg_id, errors)

            next_mp = child_spec.config.block_hier
            child_apb_off_explicit = parent_apb_off_explicit or m.apb_offset_explicit
            if m.apb_offset_explicit or child_raw.config.apb_base_addr_explicit:
                child_spec.config.apb_base_addr = _add_hex_offsets(child_apb_off, child_raw.config.apb_base_addr)
                child_spec.config.apb_base_addr_explicit = True
            else:
                child_spec.config.apb_base_addr = "0x0000_0000"
                child_spec.config.apb_base_addr_explicit = False
            expanded.append(child_spec)

            if child_raw.sub_crgs:
                _walk(
                    child_raw,
                    sub_p.parent,
                    child_mount_path,
                    next_mp,
                    child_apb_off,
                    child_apb_off_explicit,
                    visiting | {sub_p},
                )

    _walk(root_spec, rp.parent, "", root_spec.config.block_hier.strip("/"), "0x0000_0000", False, {rp})
    if errors:
        raise SpecValidationError(errors)
    return root_spec, expanded, raw_by_mod


def spec_to_yaml_dict(spec: CrgSpec) -> dict[str, Any]:
    """Convert CrgSpec into a clean, human-readable YAML SSOT dict (1 entry per channel)."""
    cfg = spec.config
    cfg_d: dict[str, Any] = {
        "module_name": cfg.module_name,
        "crg_role": cfg.crg_role,
        "subsys_name": cfg.subsys_name,
        "block_hier": cfg.block_hier,
        "crg_hier": cfg.crg_hier,
        "apb_addr_width": cfg.apb_addr_width,
        "apb_data_width": cfg.apb_data_width,
        "apb_clk_name": cfg.apb_clk_name,
        "apb_rst_name": cfg.apb_rst_name,
        "por_rst_name": cfg.por_rst_name,
        "default_rst_sync_stages": cfg.default_rst_sync_stages,
        "occ_capture_pulses": cfg.occ_capture_pulses,
        "cbc_pre_cycles": cfg.cbc_pre_cycles,
        "cbc_hold_cycles": cfg.cbc_hold_cycles,
        "cbc_post_cycles": cfg.cbc_post_cycles,
        "enable_clk_obs": cfg.enable_clk_obs,
        "enable_clk_en_status": cfg.enable_clk_en_status,
        "enable_rst_status": cfg.enable_rst_status,
        "clk_obs_div_bits": cfg.clk_obs_div_bits,
        "default_mux_policy": cfg.default_mux_policy,
        "auto_clk_anchor": cfg.auto_clk_anchor,
        "dft_occ_mode": cfg.dft_occ_mode,
    }
    if cfg.apb_base_addr_explicit:
        cfg_d["apb_base_addr"] = cfg.apb_base_addr
    if cfg.csr_cpuif != "apb3-flat":
        cfg_d["csr_cpuif"] = cfg.csr_cpuif
    if cfg.cdc_constraint_mode != 'layered':
        cfg_d["cdc_constraint_mode"] = cfg.cdc_constraint_mode
    if cfg.cdc_default_max_delay != 20.0:
        cfg_d["cdc_default_max_delay"] = cfg.cdc_default_max_delay
    if cfg.cdc_sync_margin != 0.8:
        cfg_d["cdc_sync_margin"] = cfg.cdc_sync_margin
    if cfg.cdc_target_flow != 'asic':
        cfg_d["cdc_target_flow"] = cfg.cdc_target_flow
    if cfg.cdc_sync_stages != 2:
        cfg_d["cdc_sync_stages"] = cfg.cdc_sync_stages
    if cfg.export_hw_status:
        cfg_d["export_hw_status"] = True
    if cfg.rst_mask_mode != "ALWAYS":
        cfg_d["rst_mask_mode"] = cfg.rst_mask_mode
    if cfg.asil_level != "QM":
        cfg_d["asil_level"] = cfg.asil_level
    _def_cfg = GlobalConfig()
    for _dft_k in (
        "dft_scan_mode", "dft_atpg_mode", "dft_atspeed_mode", "dft_scan_en",
        "dft_cg_en", "dft_rst_bypass", "dft_rst_n", "dft_scan_clk",
        "dft_occ_bypass", "dft_pll_bypass",
    ):
        if getattr(cfg, _dft_k) != getattr(_def_cfg, _dft_k):
            cfg_d[_dft_k] = getattr(cfg, _dft_k)

    clk_srcs: list[dict[str, Any]] = []
    for s in spec.clk_sources:
        d: dict[str, Any] = {
            "name": s.name,
            "src_type": s.src_type,
            "freq_mhz_max": s.freq_mhz_max,
            "duty_cycle": s.duty_cycle,
            "async_group": s.async_group,
        }
        if s.from_crg:
            d["from_crg"] = s.from_crg
        if s.src_signal:
            d["src_signal"] = s.src_signal
        if s.ref_clk:
            d["ref_clk"] = s.ref_clk
        if s.src_type in {"PLL", "LOCAL_PLL"}:
            d["has_lock"] = s.has_lock
        elif s.has_lock:
            d["has_lock"] = True
        if s.source_pin:
            d["source_pin"] = s.source_pin
        if s.allow_lower_asil:
            d["allow_lower_asil"] = True
        if s.description:
            d["description"] = s.description
        clk_srcs.append(d)

    rst_srcs: list[dict[str, Any]] = []
    for r in spec.rst_sources:
        d = {
            "name": r.name,
            "src_type": r.src_type,
            "active_low": r.active_low,
        }
        if r.from_crg:
            d["from_crg"] = r.from_crg
        if r.src_signal:
            d["src_signal"] = r.src_signal
        if r.allow_lower_asil:
            d["allow_lower_asil"] = True
        if r.description:
            d["description"] = r.description
        rst_srcs.append(d)

    clk_tree: list[dict[str, Any]] = []
    for row in spec.raw_clk_rows:
        d = {}
        row_m: dict[str, str] = {}
        for k, v in row.items():
            if k == "default_freq" or _is_na(v):
                continue
            if k.startswith("mode:"):
                row_m[k.split(":", 1)[1].upper()] = v
            elif k in _YAML_CLK_TREE_KEYS:
                d[k] = v
        if row_m:
            d["modes"] = row_m
        clk_tree.append(d)

    rst_tree: list[dict[str, Any]] = []
    for row in spec.raw_rst_rows:
        d = {k: v for k, v in row.items() if k in _YAML_RST_TREE_KEYS and not _is_na(v)}
        rst_tree.append(d)

    doc: dict[str, Any] = {
        "schema_version": cfg.schema_version,
        "config": cfg_d,
    }
    if spec.sub_crgs:
        sub_list: list[dict[str, Any]] = []
        for m in spec.sub_crgs:
            md: dict[str, Any] = {
                "mount_id": m.mount_id,
                "spec_file": m.spec_file,
                "hier_path": m.hier_path,
            }
            if m.apb_offset_explicit:
                md["apb_offset"] = m.apb_offset
            if m.port_map:
                md["port_map"] = dict(m.port_map)
            sub_list.append(md)
        doc["sub_crgs"] = sub_list
    if spec.modes:
        doc["modes"] = [
            {
                "name": m.name,
                "voltage_mv": m.voltage_mv,
                **({"sub_modes": dict(m.sub_modes)} if m.sub_modes else {}),
                **({"description": m.description} if m.description else {}),
            }
            for m in spec.modes
        ]
    doc["clk_sources"] = clk_srcs
    doc["rst_sources"] = rst_srcs
    doc["clock_tree"] = clk_tree
    doc["reset_tree"] = rst_tree

    if spec.clock_groups:
        doc["clock_groups"] = [
            {
                "group_name": g.group_name,
                "relation": g.relation,
                "groups": g.groups,
                "comment": g.comment,
            }
            for g in spec.clock_groups
        ]

    return doc


def spec_to_yaml(spec: CrgSpec) -> str:
    """Export CrgSpec to clean, Git-diff-friendly YAML SSOT text."""
    header = (
        f"SoC CRG Specification (YAML SSOT v{spec.config.schema_version})\n"
        f"Module: {spec.config.module_name} ({spec.config.crg_role}/{spec.config.subsys_name})\n"
        "Editable in Git; bidirectional with 3-sheet Excel via `crg_gen.py --export-xlsx`."
    )
    return dump_yaml(spec_to_yaml_dict(spec), header_comment=header)


def export_spec_to_xlsx(spec: CrgSpec, out_xlsx: str | Path) -> Path:
    """Export a CrgSpec (e.g., loaded from YAML SSOT) to a formatted 3-sheet Excel workbook."""
    from .excel_template import write_crg_excel

    cfg = spec.config
    config_rows: list[list[Any]] = [
        ["schema_version", cfg.schema_version, "CRG specification schema version"],
        ["module_name", cfg.module_name, "CRG RTL module name"],
        ["crg_role", cfg.crg_role, "CRG hierarchy role: TOP or SUBSYS"],
        ["subsys_name", cfg.subsys_name, "Owner subsystem name"],
        ["block_hier", cfg.block_hier, "Container RTL path inside physical block (blank = CRG at block root)"],
        ["crg_hier", cfg.crg_hier, "CRG instance name inside container"],
        ["apb_base_addr", cfg.apb_base_addr if cfg.apb_base_addr_explicit else "", "CSR base address (optional; leave blank if managed by top-level SoC Map)"],
        ["csr_cpuif", cfg.csr_cpuif, "CSR bus interface: apb3-flat | apb4-flat | axi4-lite-flat"],
        ["apb_addr_width", cfg.apb_addr_width, "APB address bus width (bits)"],
        ["apb_clk_name", cfg.apb_clk_name, "APB CSR clock"],
        ["apb_rst_name", cfg.apb_rst_name, "APB CSR reset"],
        ["por_rst_name", cfg.por_rst_name, "Chip hard power-on reset"],
        ["default_rst_sync_stages", cfg.default_rst_sync_stages, "Default reset synchronizer FF stages"],
        ["cdc_constraint_mode", cfg.cdc_constraint_mode, "layered or strict-async"],
        ["cdc_default_max_delay", cfg.cdc_default_max_delay, "Async ceiling in ns (0 for audit)"],
        ["cdc_sync_margin", cfg.cdc_sync_margin, "Handshake fraction (0, 1]"],
        ["cdc_target_flow", cfg.cdc_target_flow, "asic or fpga"],
        ["cdc_sync_stages", cfg.cdc_sync_stages, "Global crg_cdc_sync FF stages (2..4)"],
        ["occ_capture_pulses", cfg.occ_capture_pulses, "At-Speed OCC capture burst pulses"],
        ["cbc_pre_cycles", cfg.cbc_pre_cycles, "CBC pre-reset clock-off guard cycles"],
        ["cbc_hold_cycles", cfg.cbc_hold_cycles, "CBC reset assertion hold cycles"],
        ["cbc_post_cycles", cfg.cbc_post_cycles, "CBC post-release clock-off guard cycles"],
        ["enable_clk_obs", "Y" if cfg.enable_clk_obs else "N", "Enable clock observation debug pin"],
        ["enable_clk_en_status", "Y" if cfg.enable_clk_en_status else "N", "Enable RO CLK_EN_STATUS_<SUBSYS> settled status regs"],
        ["enable_rst_status", "Y" if cfg.enable_rst_status else "N", "Enable RO RST_STATUS_<SUBSYS> settled reset status regs"],
        ["export_hw_status", "Y" if cfg.export_hw_status else "N", "Export PMU/GIC hardware status pins"],
        ["clk_obs_div_bits", cfg.clk_obs_div_bits, "Clock observation prescaler bit width"],
        ["default_mux_policy", cfg.default_mux_policy, "Default MUX policy: LOCK_MAX | LOCK_FIRST | EXPAND"],
        ["auto_clk_anchor", "Y" if cfg.auto_clk_anchor else "N", "Auto-insert size_only crg_clk_buf anchors"],
        ["dft_occ_mode", cfg.dft_occ_mode, "DFT OCC mode: PLACEHOLDER | INTERNAL | EXTERNAL"],
    ]
    _def_cfg = GlobalConfig()
    if any(n.hw_clk_ack for n in spec.clk_nodes):
        print(f"[WARN] {cfg.crg_id}: export_spec_to_xlsx omits YAML-only field 'hw_clk_ack' (keep YAML as SSOT).", file=sys.stderr)
    if any(n.hw_req_src_clk for n in spec.clk_nodes):
        print(f"[WARN] {cfg.crg_id}: export_spec_to_xlsx omits YAML-only field 'hw_req_src_clk' (keep YAML as SSOT).", file=sys.stderr)
    if any(not rn.active_low for rn in spec.rst_nodes):
        print(f"[WARN] {cfg.crg_id}: export_spec_to_xlsx omits YAML-only field 'active_low=N' on reset_tree (keep YAML as SSOT).", file=sys.stderr)
    if cfg.apb_data_width != _def_cfg.apb_data_width:
        config_rows.append(["apb_data_width", cfg.apb_data_width, "APB data bus width (bits)"])
    if cfg.rst_mask_mode != _def_cfg.rst_mask_mode:
        config_rows.append(["rst_mask_mode", cfg.rst_mask_mode, "RST_MASK mode: ALWAYS | DEBUG_GATED | DISABLED"])
    if cfg.asil_level != _def_cfg.asil_level:
        config_rows.append(["asil_level", cfg.asil_level, "ISO 26262 safety integrity level: QM | ASIL_A..ASIL_D"])
    for _dft_k in (
        "dft_scan_mode", "dft_atpg_mode", "dft_atspeed_mode", "dft_scan_en",
        "dft_cg_en", "dft_rst_bypass", "dft_rst_n", "dft_scan_clk",
        "dft_occ_bypass", "dft_pll_bypass",
    ):
        if getattr(cfg, _dft_k) != getattr(_def_cfg, _dft_k):
            config_rows.append([_dft_k, getattr(cfg, _dft_k), f"Custom DFT port name ({_dft_k})"])

    clk_source_rows: list[list[Any]] = []
    for s in spec.clk_sources:
        if s.from_crg and s.src_signal:
            fc = f"{s.from_crg}:{s.src_signal}"
        elif s.src_signal:
            fc = f":{s.src_signal}"
        else:
            fc = s.from_crg
        lock_cell = "Y" if s.has_lock else ("N" if s.src_type in {"PLL", "LOCAL_PLL", "PAD"} else "")
        clk_source_rows.append([
            s.name, s.src_type, s.freq_mhz_max, s.duty_cycle,
            s.async_group, fc, s.ref_clk, lock_cell, s.source_pin, s.description,
        ])

    rst_source_rows: list[list[Any]] = []
    for r in spec.rst_sources:
        if r.from_crg and r.src_signal:
            fc = f"{r.from_crg}:{r.src_signal}"
        elif r.src_signal:
            fc = f":{r.src_signal}"
        else:
            fc = r.from_crg
        rst_source_rows.append([r.name, r.src_type, "Y" if r.active_low else "N", fc, r.description])

    mode_names = [m.name for m in spec.modes]
    clk_rows: list[list[Any]] = []
    for r in spec.raw_clk_rows:
        raw_mux = _clean_opt(r.get("mux_type", ""))
        if not raw_mux or raw_mux.upper() == "NONE":
            mux_cell = "GF_MUX" if len(_split_list(r.get("clk_src", ""))) >= 2 else "NONE"
        else:
            mux_cell = raw_mux
        clk_rows.append([
            r.get("subsystem", ""),
            r.get("clk_name", ""),
            r.get("clk_src", ""),
            mux_cell,
            _clean_opt(r.get("sta_mux_policy", "")),
            (_clean_opt(r.get("div_type", "")) or "NONE").upper(),
            _clean_opt(r.get("div_ratio", "")),
            _clean_opt(r.get("sync_group", "")),
            _clean_opt(r.get("icg_mode", "")) or "NONE",
            _clean_opt(r.get("occ", "")) or "N",
            _clean_opt(r.get("export_port", "")) or "N",
            _clean_opt(r.get("reg_offset", "")),
            _clean_opt(r.get("async_group", "")),
            r.get("description", ""),
            *[r.get(f"mode:{mn}", "") for mn in mode_names],
        ])

    rst_cols = [
        "subsystem", "rst_name", "rst_src", "sync_clk", "sync_stages",
        "rst_mode", "cbc_clks", "sw_rst", "bit_pos", "export_port", "description",
    ]
    rst_rows = [["" if _is_na(r.get(c, "")) else r.get(c, "") for c in rst_cols] for r in spec.raw_rst_rows]

    mode_rows: list[list[Any]] = [
        [m.name, m.voltage_mv, ", ".join(f"{k}={v}" for k, v in m.sub_modes.items()), m.description]
        for m in spec.modes
    ]

    sub_rows: list[list[Any]] = []
    for m in spec.sub_crgs:
        pm_s = "; ".join(f"{k}={v}" for k, v in m.port_map.items())
        sub_rows.append([m.mount_id, m.spec_file, m.hier_path, m.apb_offset if m.apb_offset_explicit else "", pm_s])

    grp_rows: list[list[Any]] = []
    for g in spec.clock_groups:
        clks_s = "; ".join(",".join(part) for part in g.groups)
        grp_rows.append([g.group_name, g.relation, clks_s, g.comment])

    out_p = Path(out_xlsx)
    if any(s.allow_lower_asil for s in spec.clk_sources) or any(r.allow_lower_asil for r in spec.rst_sources):
        print(
            f"[WARN] {cfg.module_name}: export_spec_to_xlsx omits YAML-only field 'allow_lower_asil=true' on TOP_IN sources (keep YAML as SSOT).",
            file=sys.stderr,
        )
    write_crg_excel(
        out_p,
        config_rows=config_rows,
        clk_source_rows=clk_source_rows,
        rst_source_rows=rst_source_rows,
        clk_rows=clk_rows,
        rst_rows=rst_rows,
        mode_rows=mode_rows or None,
        clock_group_rows=grp_rows or None,
        sub_crg_rows=sub_rows or None,
    )
    return out_p
