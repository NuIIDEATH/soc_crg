"""Generate compile-time static 3-dialect SDC/XDC, Manifest v1.2, static DFT mode SDCs,
and structural CDC SDCs (`*_vc_cdc.sdc`).
"""

from __future__ import annotations

import re
import sys
from collections import Counter, defaultdict
from itertools import chain, combinations
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .script_io import (
    compute_soc_provenance,
    compute_spec_sha256,
    get_active_spec_sha256,
    provenance_context,
    write_script,
)
from .graph import AnalyzedCrg, ResolvedMode
from .soc_stitch import StitchedSoc

SdcDialect = Literal["synopsys", "cadence", "vivado"]
SDC_DIALECTS: tuple[SdcDialect, ...] = ("synopsys", "cadence", "vivado")
DFT_MODES: tuple[str, ...] = (
    "stuckat_shift",
    "stuckat_capture",
    "atspeed_shift",
    "atspeed_capture",
    "mbist",
)

_STOP_SENTINEL = "__CRG_STOP__"

_DIALECT_SPEC: dict[SdcDialect, dict[str, Any]] = {
    "synopsys": {
        # Modern PrimeTime/FC also supports SDC 2.x `set_sense -type clock -stop_propagation`;
        # `set_clock_sense -stop_propagation` is emitted here for broad DC/PT/FC/ICC2 compatibility.
        "stop_cmd": "set_clock_sense -stop_propagation",
        "sync_in_filter": "pin_direction == in && is_clock_pin == false",
        "seq_filter": "is_sequential == true",
        "count_fn": "sizeof_collection",
        "l1_async_layered": True,
        "l1_hold_false_path": True,
        "max_delay_opt": "-ignore_clock_latency",
        "vclk_others": "[remove_from_collection [all_clocks] [get_clocks vclk_async_rst]]",
        "run_cmd": "read_sdc",
    },
    "cadence": {
        "stop_cmd": "set_sense -type clock -stop_propagation",
        "sync_in_filter": "direction == in && is_clock == false",
        "seq_filter": "is_sequential == true",
        "count_fn": "sizeof_collection",
        "l1_async_layered": True,
        "l1_hold_false_path": True,
        "max_delay_opt": "-ignore_clock_latency",
        "vclk_others": "[remove_from_collection [all_clocks] [get_clocks vclk_async_rst]]",
        "run_cmd": "read_sdc",
    },
    "vivado": {
        "stop_cmd": "",
        "sync_in_filter": "DIRECTION == IN && !IS_CLOCK",
        "seq_filter": "IS_SEQUENTIAL",
        "count_fn": "llength",
        "l1_async_layered": False,
        "l1_hold_false_path": False,
        "max_delay_opt": "-datapath_only",
        "vclk_others": "[get_clocks -filter {NAME != vclk_async_rst} *]",
        "run_cmd": "read_xdc -unmanaged",
    },
}


# =============================================================================
# Lineage & MUX Policy Helpers (consumed by gen_diagram.py & SDC emitters)
# =============================================================================

@dataclass
class _SdcLineage:
    """Resolved SDC clock lineage (for SDC emission & diagram annotations)."""

    sdc_clk_name: str
    root_source: str
    async_group: str
    freq_max: float
    mux_tags: dict[tuple[str, str], int] = field(default_factory=dict)


def _fmt_period(freq_mhz: float) -> float:
    return round(1000.0 / freq_mhz, 4)


def _fmt_waveform(period: float, duty_pct: float) -> str:
    rise = round(period * (duty_pct / 100.0), 4)
    return f"{{0.0000 {rise:.4f}}}"


def _esc_tcl_pin(rel_pin: str) -> str:
    """Escape Verilog bus brackets `[0]` -> `\\[0\\]` inside Tcl double quotes."""
    return rel_pin.replace("[", r"\[").replace("]", r"\]")


def _pub_name(crg: AnalyzedCrg, cname: str) -> str:
    n = crg.clk_nodes_map.get(cname)
    if n is None:
        return cname
    return n.channel_name or n.name


def _make_gen_clk_names(
    pub_base: str,
    incoming: list[_SdcLineage],
    used_names: set[str],
    is_inv: bool = False,
) -> list[str]:
    base = f"{pub_base}_inv" if is_inv else pub_base
    if len(incoming) == 1:
        suffix = incoming[0].root_source or incoming[0].sdc_clk_name
        cand = base if base not in used_names else f"{base}__{suffix}"
        while cand in used_names:
            cand = f"{cand}_g"
        used_names.add(cand)
        return [cand]

    out: list[str] = []
    for idx, lin in enumerate(incoming):
        suffix = lin.root_source or lin.sdc_clk_name
        cand = f"{base}__{suffix}"
        if cand in used_names:
            cand = f"{cand}_{idx}"
        while cand in used_names:
            cand = f"{cand}_g"
        used_names.add(cand)
        out.append(cand)
    return out


def _resolve_mux_sta_policy(
    crg: AnalyzedCrg,
    node,
    lineages: dict[str, list[_SdcLineage]] | None = None,
) -> tuple[str, list[int], list[int]]:
    """Resolve effective STA policy for a MUX/GF_MUX node -> ('LOCK'|'SUBSET'|'EXPAND', active, excl)."""
    n_p = len(node.parents)
    all_idxs = list(range(n_p))
    pol = (node.sta_mux_policy or "").strip() or (crg.spec.config.default_mux_policy or "EXPAND").strip()
    pu = pol.upper()

    if pu == "EXPAND":
        return ("EXPAND", all_idxs, [])

    if pu == "LOCK_FIRST":
        return ("LOCK", [0], [i for i in all_idxs if i != 0])

    if pu == "LOCK_MAX":
        best_idx = 0
        best_score = (-1.0, -1)
        for idx, p in enumerate(node.parents):
            if lineages is not None and p in lineages and lineages[p]:
                fmax = max(l.freq_max for l in lineages[p])
            else:
                fmax = crg.clk_freq_max.get(p, 0.0)
            is_pll = 1 if (p in crg.clk_sources_map and crg.clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}) else 0
            score = (fmax, is_pll)
            if score > best_score:
                best_score = score
                best_idx = idx
        return ("LOCK", [best_idx], [i for i in all_idxs if i != best_idx])

    if pu.startswith("LOCK:"):
        target = pol.split(":", 1)[1].strip()
        if target in node.parents:
            idx = node.parents.index(target)
            return ("LOCK", [idx], [i for i in all_idxs if i != idx])
        return ("EXPAND", all_idxs, [])

    raw = pol.split(":", 1)[1].strip() if pu.startswith("EXPAND:") else pol
    chosen = [p.strip() for p in raw.split(",") if p.strip() in node.parents]
    if chosen:
        active: list[int] = []
        for p in chosen:
            idx = node.parents.index(p)
            if idx not in active:
                active.append(idx)
        excl = [i for i in all_idxs if i not in active]
        if len(active) == 1:
            return ("LOCK", active, excl)
        return ("EXPAND", active, []) if not excl else ("SUBSET", active, excl)

    return ("EXPAND", all_idxs, [])


def _compute_sdc_lineages(
    crg: AnalyzedCrg,
    external_top_in_lineages: dict[str, list[_SdcLineage]] | None = None,
    used_clk_names: set[str] | None = None,
) -> dict[str, list[_SdcLineage]]:
    """Compute resolved SDC clock lineages (1:1 with generated SDC clock names)."""
    cfg = crg.spec.config
    mod = cfg.crg_id
    is_multi_inst = bool(cfg.mount_path)
    ext_map = external_top_in_lineages or {}
    used = used_clk_names if used_clk_names is not None else set()
    lineages: dict[str, list[_SdcLineage]] = {}

    for s in crg.spec.clk_sources:
        if s.src_type == "SCAN":
            continue
        if s.src_type == "TOP_IN" and s.name in ext_map:
            lineages[s.name] = list(ext_map[s.name])
        else:
            cname = f"{mod}_{s.name}" if (is_multi_inst and s.src_type != "TOP_IN") else s.name
            if cname in used and s.src_type != "TOP_IN":
                cname = f"{mod}_{s.name}"
            used.add(cname)
            dom = f"{mod}__{s.async_group}" if (is_multi_inst and s.src_type != "TOP_IN") else s.async_group
            lineages[s.name] = [
                _SdcLineage(
                    sdc_clk_name=cname,
                    root_source=cname,
                    async_group=dom,
                    freq_max=s.freq_mhz_max,
                )
            ]

    for cname in crg.clk_topo_order:
        node = crg.clk_nodes_map[cname]
        incoming: list[_SdcLineage] = []

        if node.cell_type in {"MUX", "GF_MUX"}:
            mux_mode, active_idxs, _ = _resolve_mux_sta_policy(crg, node, lineages)
            seen: set[str] = set()
            if mux_mode == "LOCK":
                for b_idx in active_idxs:
                    p = node.parents[b_idx]
                    for lin in lineages[p]:
                        if lin.sdc_clk_name in seen:
                            continue
                        seen.add(lin.sdc_clk_name)
                        incoming.append(
                            _SdcLineage(
                                sdc_clk_name=lin.sdc_clk_name,
                                root_source=lin.root_source,
                                async_group=lin.async_group,
                                freq_max=lin.freq_max,
                                mux_tags=dict(lin.mux_tags),
                            )
                        )
            else:
                pub = _pub_name(crg, cname)
                mux_base = f"{mod}_{pub}_mux" if is_multi_inst else f"{pub}_mux"
                flat_lins: list[_SdcLineage] = []
                for b_idx in active_idxs:
                    p = node.parents[b_idx]
                    for lin in lineages[p]:
                        if lin.sdc_clk_name in seen:
                            continue
                        seen.add(lin.sdc_clk_name)
                        new_tags = dict(lin.mux_tags)
                        new_tags[(mod, cname)] = b_idx
                        dom = (f"{mod}__{node.async_group}" if is_multi_inst else node.async_group) if node.async_group else lin.async_group
                        flat_lins.append(
                            _SdcLineage(
                                sdc_clk_name=lin.sdc_clk_name,
                                root_source=lin.root_source,
                                async_group=dom,
                                freq_max=lin.freq_max,
                                mux_tags=new_tags,
                            )
                        )
                gen_names = _make_gen_clk_names(mux_base, flat_lins, used, is_inv=False)
                for lin, gname in zip(flat_lins, gen_names):
                    incoming.append(
                        _SdcLineage(
                            sdc_clk_name=gname,
                            root_source=lin.root_source,
                            async_group=lin.async_group,
                            freq_max=lin.freq_max,
                            mux_tags=dict(lin.mux_tags),
                        )
                    )
            lineages[cname] = incoming
            continue

        for p in node.parents:
            incoming.extend(lineages[p])

        if node.cell_type in {"DIV", "SYNC_DIV"}:
            eff_div = node.div_min if node.sw_ctrl else node.div_default
            pub = _pub_name(crg, cname)
            pub_base = f"{mod}_{pub}" if is_multi_inst else pub
            gen_names = _make_gen_clk_names(pub_base, incoming, used, is_inv=False)
            out_lins: list[_SdcLineage] = []
            for lin, gname in zip(incoming, gen_names):
                dom = (f"{mod}__{node.async_group}" if is_multi_inst else node.async_group) if node.async_group else lin.async_group
                out_lins.append(
                    _SdcLineage(
                        sdc_clk_name=gname,
                        root_source=lin.root_source,
                        async_group=dom,
                        freq_max=lin.freq_max / eff_div,
                        mux_tags=dict(lin.mux_tags),
                    )
                )
            lineages[cname] = out_lins
        elif node.cell_type == "INV":
            pub = _pub_name(crg, cname)
            pub_base = f"{mod}_{pub}" if is_multi_inst else pub
            gen_names = _make_gen_clk_names(pub_base, incoming, used, is_inv=True)
            out_lins = []
            for lin, gname in zip(incoming, gen_names):
                dom = (f"{mod}__{node.async_group}" if is_multi_inst else node.async_group) if node.async_group else lin.async_group
                out_lins.append(
                    _SdcLineage(
                        sdc_clk_name=gname,
                        root_source=lin.root_source,
                        async_group=dom,
                        freq_max=lin.freq_max,
                        mux_tags=dict(lin.mux_tags),
                    )
                )
            lineages[cname] = out_lins
        else:
            out_lins = []
            for lin in incoming:
                dom = (f"{mod}__{node.async_group}" if is_multi_inst else node.async_group) if node.async_group else lin.async_group
                out_lins.append(
                    _SdcLineage(
                        sdc_clk_name=lin.sdc_clk_name,
                        root_source=lin.root_source,
                        async_group=dom,
                        freq_max=lin.freq_max,
                        mux_tags=dict(lin.mux_tags),
                    )
                )
            lineages[cname] = out_lins

    return lineages


def _atspeed_sel_for_mux(crg: AnalyzedCrg, parents: list[str]) -> int:
    best_idx = 0
    best_score = (-1, -1.0)
    for idx, p in enumerate(parents):
        is_pll = 1 if (p in crg.clk_sources_map and crg.clk_sources_map[p].src_type in {"PLL", "LOCAL_PLL"}) else 0
        freq = crg.clk_freq_max.get(p, 0.0)
        score = (is_pll, freq)
        if score > best_score:
            best_score = score
            best_idx = idx
    return best_idx


# =============================================================================
# Pin, Clock-Token & List Formatting Helpers (SDC 2.2)
# =============================================================================

@dataclass(frozen=True)
class _ClkExpr:
    """Clock expression item for list formatting in static SDC."""

    token: str            # Static clock name token, e.g. `"clk_a"`


def _node_out_pin_rel(crg: AnalyzedCrg, cname: str) -> str:
    """Return block-relative output pin path for `cname`."""
    if cname in crg.clk_anchor_inst:
        return f"{crg.clk_anchor_inst[cname]}/clk_out"
    node = crg.clk_nodes_map[cname]
    if node.cell_type == "SYNC_DIV" and cname in crg.sync_div_by_clk:
        grp, idx = crg.sync_div_by_clk[cname]
        return f"u_clk_tree/u_sync_grp_{grp.group_name}/clk_out[{idx}]"
    return f"u_clk_tree/u_{cname}/clk_out"


def _pin_variants(rel_pin: str) -> list[str]:
    """Cadence joins generate scopes with dots. Keep slash paths for other readers."""
    dotted = re.sub(r"/(gen_gf_n|gen_sync_50duty|gen_sync_icg)/(gen_ch\[\d+\])/", r"/\1.\2.", rel_pin)
    return [_esc_tcl_pin(pin) for pin in dict.fromkeys((dotted, rel_pin))]


def _mux_stop(node, bi):
    base = f"u_clk_tree/u_{node.name}"
    if node.cell_type == "GF_MUX":
        return f"{base}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/clk_in"
    return f"{base}/clk_in[{bi}]"


def _sync_stop(grp, idx):
    leaf = ("gen_sync_icg/gen_ch[{idx}]/u_sync_icg" if grp.mode_icg else
            "gen_sync_50duty/gen_ch[{idx}]/u_sync_out_icg")
    return f"u_clk_tree/u_sync_grp_{grp.group_name}/{leaf.format(idx=idx)}/clk_in"


def _pin_get(p_var: str, rel_pin: str) -> str:
    paths = [f'"{p_var}{pin}"' for pin in _pin_variants(rel_pin)]
    if len(paths) == 1:
        return f"[get_pins {paths[0]}]"
    return f"[get_pins -quiet [list {' '.join(paths)}]]"


def _case_port_or_pin(val: int, sig: str, h_var: str, p_var: str, always_hier: bool) -> str:
    if always_hier and h_var:
        return f'set_case_analysis {val} [get_pins "{h_var}/{sig}"]'
    return f"set_case_analysis {val} [get_ports {sig}]"


def _sense_stop_cmd(cfg, target_flow: str | None = None) -> str:
    """Hierarchical clock stops are unsupported in XDC."""
    if target_flow == _STOP_SENTINEL:
        return _STOP_SENTINEL
    return "" if (target_flow or cfg.cdc_target_flow) == "fpga" else "set_sense -type clock -stop_propagation"


_GET_PINS_EXPR_RE = re.compile(
    r'\[get_pins\s+((?:"[^"]*"|\[list(?:\s+(?:"[^"]*"|[^\s\]]+))*\s*\]|[^\[\]"])+)\]'
)


def _prefix_pin_expr(expr: str, prefix_var: str) -> str:
    """Prefix pin paths inside every `[get_pins ...]` sub-expression with `prefix_var` (e.g. `${_crg_hp}`)."""
    if not prefix_var or "[get_pins" not in expr:
        return expr

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1)
        if '"' in inner:
            inner = re.sub(r'"(?![\$])([^"]+)"', lambda q: f'"{prefix_var}{q.group(1)}"', inner)
            return f"[get_pins {inner}]"
        toks = inner.split()
        out_toks: list[str] = []
        for tok in toks:
            if tok.startswith("-") or tok.startswith("$") or tok in {"[list", "]"}:
                out_toks.append(tok)
            else:
                out_toks.append(f'"{prefix_var}{tok}"')
        return f"[get_pins {' '.join(out_toks)}]"

    return _GET_PINS_EXPR_RE.sub(_repl, expr)


def _parse_target_expr(expr: str) -> list[dict[str, str]]:
    """Extract structured `[{kind: 'port'|'pin', path: ...}]` targets from a Tcl target expr."""
    s = expr.strip()
    if s.startswith("[get_ports "):
        inner = s[len("[get_ports "):-1].strip()
        if inner.startswith("[list ") and inner.endswith("]"):
            inner = inner[len("[list "):-1].strip()
        return [{"kind": "port", "path": tok.strip('"')} for tok in inner.split() if tok.strip('"')]
    if s.startswith("[get_pins "):
        inner = s[len("[get_pins "):-1].strip()
        if inner.startswith("-quiet "):
            inner = inner[len("-quiet "):].strip()
        if inner.startswith("[list ") and inner.endswith("]"):
            inner = inner[len("[list "):-1].strip()
        paths = re.findall(r'"([^"]+)"', inner) or [tok for tok in inner.split() if tok]
        return [{"kind": "pin", "path": p} for p in paths]
    return []


def _preamble_lines(has_blk_pin: bool) -> list[str]:
    lines = [
        "# @crg_preamble_begin",
        'set _crg_hp ""',
        'if {[info exists CRG_HIER_PREFIX] && $CRG_HIER_PREFIX ne ""} {',
        '    set _crg_hp "[string trimright $CRG_HIER_PREFIX /]/"',
        "}",
    ]
    if has_blk_pin:
        lines.extend(
            [
                'set _crg_blk_hp ""',
                'if {[info exists CRG_BLK_HIER_PREFIX] && $CRG_BLK_HIER_PREFIX ne ""} {',
                '    set _crg_blk_hp "[string trimright $CRG_BLK_HIER_PREFIX /]/"',
                "}",
            ]
        )
    lines.append("# @crg_preamble_end")
    return lines


def _epilogue_lines() -> list[str]:
    return [
        "# @crg_epilogue",
        "unset -nocomplain _crg_hp _crg_blk_hp _sync_cell _sync_pins _data _mb_src _mb_dst _sw_csr _sw_rst",
    ]


def _false_path_port_or_pin(sig: str, h_var: str, p_var: str, always_hier: bool) -> str:
    if always_hier and h_var:
        return f'set_false_path -through [get_pins "{h_var}/{sig}"]'
    return f"set_false_path -from [get_ports {sig}]"


def _emit_cdc_hier_prologue(mod_defaults: list[tuple[str, str]], *, is_stitched: bool) -> list[str]:
    """Emit pure-SDC runtime-overridable hierarchy setup for `*_vc_cdc.sdc` (no proc/global/llength)."""
    lines = [
        "# Parameterized CDC hierarchy (mirrors *_vc_spyglass.tcl / *_jaspergold_cdc.tcl; never mutates CRG_HIER)",
        'set _cdc_ovr ""',
        'if {[info exists CRG_SDC_HIER] && ![array exists CRG_SDC_HIER]} {',
        '    set _cdc_ovr [string trim $CRG_SDC_HIER "/"]',
        '} elseif {[info exists CRG_HIER] && ![array exists CRG_HIER]} {',
        '    set _cdc_ovr [string trim $CRG_HIER "/"]',
        "}",
        'set _cdc_outer [expr {$_cdc_ovr eq "" ? "" : "${_cdc_ovr}/"}]',
    ]
    for mod, default_h in mod_defaults:
        base = default_h.strip("/")
        lines.append(f'set _cdc_hp_{mod} "{base}"')
        if is_stitched:
            lines.append('if {$_cdc_ovr ne ""} {')
            if base:
                lines.append(f'    set _cdc_hp_{mod} "${{_cdc_ovr}}/{base}"')
            else:
                lines.append(f"    set _cdc_hp_{mod} $_cdc_ovr")
        else:
            lines.append('if {$_cdc_ovr ne ""} {')
            lines.append(f"    set _cdc_hp_{mod} $_cdc_ovr")
        lines.append(f'}} elseif {{[array exists CRG_HIER] && [info exists CRG_HIER({mod})]}} {{')
        lines.append(f'    set _cdc_hp_{mod} [string trim $CRG_HIER({mod}) "/"]')
        lines.append("}")
        lines.append(f'if {{$_cdc_hp_{mod} ne ""}} {{ append _cdc_hp_{mod} "/" }}')
    lines.append("")
    return lines


def _emit_cdc_port_or_pin_var(
    lines: list[str],
    var_name: str,
    hp_var: str,
    sig: str,
    *,
    port_sig: str = "",
) -> str:
    """Emit pure-SDC `if` assigning `[get_ports ...]` or `[get_pins ...]` to `var_name`."""
    psig = port_sig or sig
    lines.append(
        f'if {{{hp_var} eq ""}} {{ set {var_name} [get_ports {psig}] }} else {{ set {var_name} [get_pins "${{{hp_var.lstrip("$")}}}{sig}"] }}'
    )
    return f"${var_name}"


def _emit_cdc_source_target(
    lines: list[str],
    var_name: str,
    src_name: str,
    src_type: str,
    source_pin: str,
    rel_block_hier: str,
    *,
    always_hier: bool,
    is_stitched: bool,
    is_multi_inst: bool = False,
) -> str:
    """Emit pure-SDC target variable for `create_clock` in `*_vc_cdc.sdc`."""
    sp = source_pin.strip()
    if not sp:
        if always_hier and not is_multi_inst and src_type in {"OSC", "PAD"}:
            return _emit_cdc_port_or_pin_var(lines, var_name, "$_cdc_outer", src_name)
        return _emit_cdc_port_or_pin_var(lines, var_name, "$_hp", src_name)
    if sp.upper() == "CRG_PIN":
        return _emit_cdc_port_or_pin_var(lines, var_name, "$_hp", src_name)
    if "/" not in sp:
        if always_hier and not is_multi_inst:
            return _emit_cdc_port_or_pin_var(lines, var_name, "$_cdc_outer", sp)
        return _emit_cdc_port_or_pin_var(lines, var_name, "$_hp", src_name, port_sig=sp if is_stitched else "")
    bh = rel_block_hier.strip("/")
    if is_stitched:
        b_pfx = f"{bh}/" if bh else ""
        lines.append(f'set {var_name} [get_pins "${{_cdc_outer}}{b_pfx}{sp}"]')
    else:
        lines.extend(
            [
                'if {$_hp eq ""} {',
                f"    set {var_name} [get_ports {src_name}]",
                "} else {",
                '    set _cdc_blk ""',
                '    if {[info exists CRG_BLK_HIER] && $CRG_BLK_HIER ne ""} {',
                '        set _cdc_blk "[string trim $CRG_BLK_HIER /]/"',
                "    } else {",
                '        set _cdc_t [string trim $_hp "/"]',
                '        set _cdc_sep [string last "/" $_cdc_t]',
                '        if {$_cdc_sep > 0} { set _cdc_blk [string range $_cdc_t 0 $_cdc_sep] }',
                "    }",
                f'    set {var_name} [get_pins "${{_cdc_blk}}{sp}"]',
                "}",
            ]
        )
    return f"${var_name}"


def _resolve_source_target(
    src_name: str,
    src_type: str,
    source_pin: str,
    rel_hier: str,
    rel_block_hier: str,
    always_hier: bool,
    *,
    is_multi_inst: bool = False,
) -> str:
    """Resolve `create_clock` target expression per V2 Source Pin rules."""
    sp = source_pin.strip()
    if not sp:
        if always_hier and rel_hier and (
            src_type in {"PLL", "LOCAL_PLL", "TOP_IN"}
            or (is_multi_inst and src_type in {"OSC", "PAD"})
        ):
            return f'[get_pins "{rel_hier}/{src_name}"]'
        return f"[get_ports {src_name}]"
    if sp.upper() == "CRG_PIN":
        if always_hier and rel_hier:
            return f'[get_pins "{rel_hier}/{src_name}"]'
        return f"[get_ports {src_name}]"
    if "/" not in sp:
        return f"[get_ports {sp}]"
    bh = rel_block_hier.strip("/")
    full_pin = f"{bh}/{sp}" if (always_hier and bh) else sp
    return f'[get_pins "{full_pin}"]'


def _src_pin_expr(crg: AnalyzedCrg, pname: str, p_var: str, port_pin_expr: dict[str, str]) -> str:
    """Return target expression for a clock source or `[get_pins ...]` for an internal node."""
    if pname in port_pin_expr:
        return port_pin_expr[pname]
    if pname in crg.clk_sources_map:
        return f'[get_pins "{p_var}{pname}"]' if p_var else f"[get_ports {pname}]"
    return _pin_get(p_var, _node_out_pin_rel(crg, pname))


def _clk_expr_of(lin: _SdcLineage, clk_prefix_var: str) -> _ClkExpr:
    if clk_prefix_var:
        return _ClkExpr(token=f'"${{{clk_prefix_var}}}{lin.sdc_clk_name}"')
    return _ClkExpr(token=lin.sdc_clk_name)


def _divider_kind(node, ratio):
    if ratio == 1:
        return "comb"
    return "pulse" if node.cell_type == "SYNC_DIV" and node.sync_div_mode == "SYNC_ICG" else "div"


def _gen_clk_spec(mode_kind: str, div_n: int) -> str:
    if mode_kind == "pulse":
        return f"-edges {{1 2 {2 * div_n + 1}}}"
    if mode_kind == "comb":
        return "-divide_by 1"
    if mode_kind == "inv":
        return "-divide_by 1 -invert"
    return f"-divide_by {div_n}"


def _gen_clk_line(
    gclk_tok: str,
    src_pin_expr: str,
    mclk_tok: str,
    mode_kind: str,
    div_n: int,
    tgt_pin_expr: str,
) -> str:
    spec = _gen_clk_spec(mode_kind, div_n)
    return (
        f"create_generated_clock -name {gclk_tok} "
        f"-source {src_pin_expr} -master_clock {mclk_tok} "
        f"{spec} -add {tgt_pin_expr}"
    )


def _div_cases(crg: AnalyzedCrg, cname: str, eff_div: int) -> list[tuple[int, str]]:
    """Share divider select values and raw pin names across SDC and both Tcl tracks."""
    node = crg.clk_nodes_map[cname]
    if node.cell_type == "DIV" and node.sw_ctrl:
        base = f"u_clk_tree/u_{cname}"
        mux = "u_div_out_mux"
    elif node.cell_type == "SYNC_DIV" and node.sync_div_mode == "SYNC_50DUTY" and cname in crg.sync_div_by_clk:
        grp, ch_idx = crg.sync_div_by_clk[cname]
        base = f"u_clk_tree/u_sync_grp_{grp.group_name}/gen_sync_50duty/gen_ch[{ch_idx}]"
        mux = "u_div_mux"
    else:
        return []
    cases = [(int(eff_div == 1), f"{base}/{mux}/sel")]
    if eff_div != 1:
        cases.append((eff_div % 2, f"{base}/u_odd_even_mux/sel"))
    return cases


def _emit_reset_exceptions(
    crg: AnalyzedCrg,
    p_var: str,
    *,
    dialect: SdcDialect = "cadence",
    indent: str = "",
) -> list[str]:
    """Reset paths are independent of the functional clock partition."""
    lines: list[str] = []
    spec = _DIALECT_SPEC[dialect]
    seq_filter = spec["seq_filter"]
    count_fn = spec["count_fn"]

    has_sw_sync_rst = any(
        (not rn.is_cbc) and rn.rst_mode != "ASYNC_PASS" and rn.sync_clk.upper() != "ASYNC" and rn.sw_ctrl
        for rn in crg.spec.rst_nodes
    )

    csr_pats = " ".join(
        f'"{p_var}{pat}"'
        for pat in ("u_csr/*", "u_csr_*", "u_csr/*/*", "u_csr/*/*/*", "u_csr/*/*/*/*")
    )

    if has_sw_sync_rst:
        rst_pin_expr = f'[get_pins -quiet "{p_var}u_rst_tree/*/rst_in_n"]'
        lines.append(f"{indent}# SW async reset assertion into crg_rst_sync (preserves sync-deassertion Recovery/Removal)")
        lines.extend(
            [
                f'{indent}set _sw_csr [get_cells -quiet -filter "{seq_filter}" [list {csr_pats}]]',
                f"{indent}set _sw_rst {rst_pin_expr}",
                f"{indent}if {{[{count_fn} $_sw_csr] > 0 && [{count_fn} $_sw_rst] > 0}} "
                "{ set_false_path -from $_sw_csr -through $_sw_rst }",
            ]
        )

    return lines


def _emit_cbc_release_mcp_comments(
    crg: AnalyzedCrg,
    p_var: str,
    lineages: dict[str, list[_SdcLineage]],
) -> list[str]:
    """Emit commented CBC reset-release multicycle path templates (zero active constraint change)."""
    lines: list[str] = []
    for cb in crg.cbc_bindings:
        if cb.post_cycles < 1:
            continue
        keys: list[str] = []
        for gclk in cb.gated_clks:
            for lin in lineages.get(gclk, []):
                if lin.sdc_clk_name not in keys:
                    keys.append(lin.sdc_clk_name)
        if not keys:
            continue
        # rst_fsm_n_q inside crg_cbc is ALWAYS active-low (active-high inversion is external to u_cbc_*),
        # so reset deassertion (release) is always a rising edge (-rise_from) on rst_fsm_n_q*.
        from_flag = "-rise_from"
        n_setup = max(2, cb.post_cycles)
        n_hold = n_setup - 1
        cell_pat = f'"{p_var}u_rst_tree/u_cbc_{cb.rst_node}/rst_fsm_n_q*"'
        clk_expr = "[get_clocks [list " + " ".join(keys) + "]]"
        lines.append(
            f"# Optional CBC reset-release MCP for '{cb.rst_node}' "
            f"(uncomment ONLY after confirming rst_out_n has NO non-CBC fanout):"
        )
        lines.append(
            f"# set_multicycle_path {n_setup} -setup {from_flag} [get_cells {cell_pat}] -to {clk_expr}"
        )
        lines.append(
            f"# set_multicycle_path {n_hold} -hold  {from_flag} [get_cells {cell_pat}] -to {clk_expr}"
        )
    return lines


def _emit_half_cycle_div_review_comments(
    crg: AnalyzedCrg,
    p_var: str,
    lineages: dict[str, list[_SdcLineage]],
) -> list[str]:
    """Emit commented half-cycle posedge->negedge report_timing review templates for odd/dynamic DIV & SYNC_50DUTY."""
    lines: list[str] = []

    def _fmt_pclk(pkeys: list[str]) -> str:
        return (
            f"[get_clocks {pkeys[0]}]"
            if len(pkeys) == 1
            else "[get_clocks [list " + " ".join(pkeys) + "]]"
        )

    for node in crg.spec.clk_nodes:
        if node.cell_type != "DIV":
            continue
        is_odd_fixed = (not node.sw_ctrl) and node.div_default > 1 and (node.div_default % 2 == 1)
        if not (node.sw_ctrl or is_odd_fixed):
            continue
        if not lineages.get(node.name):
            continue
        pkeys = list(dict.fromkeys(l.sdc_clk_name for l in lineages.get(node.parents[0], [])))
        if not pkeys:
            continue
        if node.sw_ctrl:
            cell_pat = f'"{p_var}u_clk_tree/u_{node.name}/clk_neg_q*"'
        else:
            cell_pat = (
                f'-quiet [list "{p_var}u_clk_tree/u_{node.name}/gen_div_n.gen_odd_duty.clk_neg_q*" '
                f'"{p_var}u_clk_tree/u_{node.name}/gen_div_n/gen_odd_duty/clk_neg_q*"]'
            )
        lines.append(
            f"# Half-cycle posedge->negedge timing review for odd/dynamic DIV '{node.name}' (check DCD at max freq):"
        )
        lines.append(
            f"# report_timing -rise_from {_fmt_pclk(pkeys)} -fall_to [get_cells {cell_pat}]"
        )

    for grp in crg.sync_div_groups:
        if grp.mode != "SYNC_50DUTY":
            continue
        pkeys = list(dict.fromkeys(l.sdc_clk_name for l in lineages.get(grp.parent_clk, [])))
        if not pkeys:
            continue
        for idx, member in enumerate(grp.members):
            if not lineages.get(member.name):
                continue
            rel = f"u_clk_tree/u_sync_grp_{grp.group_name}/gen_sync_50duty/gen_ch[{idx}]/clk_neg_q*"
            variants = " ".join(f'"{p_var}{v}"' for v in _pin_variants(rel))
            lines.append(
                f"# Half-cycle posedge->negedge timing review for SYNC_50DUTY '{member.name}' (check DCD at max freq):"
            )
            lines.append(
                f"# report_timing -rise_from {_fmt_pclk(pkeys)} -fall_to [get_cells -quiet [list {variants}]]"
            )
    return lines


def _emit_hier_anchor_waiver_comments(crg: AnalyzedCrg, p_var: str) -> list[str]:
    """Emit representative commented HIER_001 per-object waiver examples for u_anchor_* pins."""
    if not crg.clk_anchor_inst:
        return []
    lines = [
        "# Example HIER_001 waiver (enable per-object ONLY after verifying ungroup_ok=false, boundary_opto=false & post-map pin match):"
    ]
    for _, inst in sorted(crg.clk_anchor_inst.items())[:2]:
        lines.append(f'# create_waiver -rule HIER_001 -objects [get_pins "{p_var}{inst}/clk_out"]')
    return lines


@dataclass
class _ClockRelations:
    domains: dict[str, str]
    explicit: set[frozenset[str]] = field(default_factory=set)
    exclusive: set[frozenset[str]] = field(default_factory=set)

    def is_same_clock_group(self, a: str, b: str) -> bool:
        return self.domains[a] == self.domains[b] and frozenset((a,b)) not in self.explicit

    def is_exclusive_pair(self, a: str, b: str) -> bool:
        return frozenset((a, b)) in self.exclusive

    def async_sets(self, domains):
        """Cover every async pair exactly once, without cutting exclusive branches."""
        # All clocks without a cross-domain exclusion fit in one multi-group command.
        blocked = {clk for a, b in self.exclusive if self.domains[a] != self.domains[b]
                   for clk in (a, b)}
        clean = [[clk for clk in domain if clk not in blocked] for domain in domains]
        clean = [group for group in clean if group]
        if len(clean) > 1:
            yield clean
        # Cover remaining edges from their first blocked endpoint. Clocks in
        # one destination list are NOT mutually cut, so it may span domains.
        if blocked:
            remaining = list(chain.from_iterable(domains))
            buckets = defaultdict(list)
            for group in domains:
                pending = [clk for clk in group if clk in blocked]
                if not pending:
                    continue
                remaining = [clk for clk in remaining if clk not in pending]
                for clk in pending:
                    dst = tuple(other for other in remaining
                                if self.domains[clk] != self.domains[other]
                                and not self.is_exclusive_pair(clk, other))
                    if dst:
                        buckets[dst].append(clk)
            for dst, src in buckets.items():
                yield [src, list(dst)]
        for pair in sorted(sorted(p) for p in self.explicit - self.exclusive):
            yield [[pair[0]], [pair[1]]]


def _emit_static_clock_groups(
    exclusive_groups: list[tuple[str, str, list[list[str]]]],
    async_partitions: list[list[list[str]]],
    async_grp_name: str,
    cfg,
    dialect: SdcDialect,
) -> list[str]:
    """Emit 100% static literal clock groups & Layer 1 bounds (zero foreach/proc)."""
    spec = _DIALECT_SPEC[dialect]
    layered = cfg.cdc_constraint_mode == "layered"
    lines: list[str] = []

    for name, flag, branches in exclusive_groups:
        parts = [f"set_clock_groups -name {name} {flag}"]
        for branch in branches:
            parts.append(f"    -group [get_clocks -quiet [list {' '.join(branch)}]]")
        lines.append(" \\\n".join(parts))

    if not async_partitions:
        lines.append("# No asynchronous pairs. Same-domain and exclusive paths retain native timing.")
        return lines

    lines.append("# [Section A] Asynchronous clock groups")
    async_flag = "-asynchronous -allow_paths" if layered else "-asynchronous"
    for p_idx, partition in enumerate(async_partitions):
        if not layered or spec["l1_async_layered"]:
            parts = [f"set_clock_groups {async_flag} -name {async_grp_name}_{p_idx}"]
            for group in partition:
                parts.append(f"    -group [get_clocks -quiet [list {' '.join(group)}]]")
            lines.append(" \\\n".join(parts))
        if layered:
            lines.append("# [Section B] Layer 1 - both directions, excluding the diagonal")
            opt = spec["max_delay_opt"]
            max_d = cfg.cdc_default_max_delay
            for i, g_src in enumerate(partition):
                src_expr = f"[get_clocks -quiet [list {' '.join(g_src)}]]"
                for j, g_dst in enumerate(partition):
                    if i == j:
                        continue
                    dst_expr = f"[get_clocks -quiet [list {' '.join(g_dst)}]]"
                    lines.append(f"set_max_delay {max_d} {opt} -from {src_expr} -to {dst_expr}")
                    if spec["l1_hold_false_path"]:
                        lines.append(f"set_false_path -hold -from {src_expr} -to {dst_expr}")
    return lines


def _emit_clock_groups_section(
    async_groups: dict[str, list[_ClkExpr]],
    phys_excl_groups: dict[str, list[list[_ClkExpr]]],
    user_groups: list[tuple[str, str, list[list[_ClkExpr]]]],
    async_grp_name: str,
    *,
    blocks: list[tuple[AnalyzedCrg, str, dict[str, list[_SdcLineage]]]],
    relations: list[_ClockRelations] | None = None,
    exclusive_out: list[tuple[str, str, list[list[str]]]] | None = None,
    partitions_out: list[list[list[str]]] | None = None,
    entry_id: str = "",
    vc_cdc: bool = False,
) -> list[str]:
    lines: list[str] = []
    domains = {k: list(dict.fromkeys(c.token for c in v)) for k, v in sorted(async_groups.items()) if v}
    rel = _ClockRelations({c: k for k, group in domains.items() for c in group})

    def command(name, flag, groups):
        parts = [
            f"set_clock_groups {flag} -name {name}"
            if flag.startswith("-async")
            else f"set_clock_groups -name {name} {flag}"
        ]
        for group in groups:
            parts.append(f"    -group [get_clocks -quiet [list {' '.join(group)}]]")
        lines.append(" \\\n".join(parts))

    rules = [(k, "-physically_exclusive", v) for k, v in sorted(phys_excl_groups.items())]
    for name, flag, groups in rules + user_groups:
        branches = [list(dict.fromkeys(c.token for c in g if c.token in rel.domains)) for g in groups if g]
        branches = [b for b in branches if b]
        if len(branches) < 2 or len(set(chain.from_iterable(branches))) != sum(map(len, branches)):
            continue
        if flag == "-asynchronous":
            for left, right in combinations(branches, 2):
                rel.explicit.update(
                    frozenset((a, b))
                    for a in left
                    for b in right
                    if a != b and a in rel.domains and b in rel.domains and rel.domains[a] == rel.domains[b]
                )
            continue
        if vc_cdc:
            continue
        for left, right in combinations(branches, 2):
            rel.exclusive.update(frozenset((a, b)) for a in left for b in right)
        if exclusive_out is not None:
            exclusive_out.append((name, flag, branches))
        else:
            command(name, flag, branches)

    if relations is not None:
        relations.append(rel)
    groups = list(domains.values())
    partitions = list(rel.async_sets(groups))
    if partitions_out is not None:
        partitions_out.extend(partitions)
    if vc_cdc:
        for i, partition in enumerate(partitions):
            command(async_grp_name if not i else f"{async_grp_name}_{i}", "-asynchronous", partition)
        return lines
    return lines


def _inst_anchor_begin(cid: str, rel_hier: str) -> str:
    hp = (rel_hier or "").strip("/") or "."
    return f"# @crg_inst_begin {cid} {hp}"


def _inst_anchor_end(cid: str) -> str:
    return f"# @crg_inst_end {cid}"


@dataclass
class _CdcPath:
    launch: _SdcLineage
    capture: _SdcLineage
    stages: int
    inputs: list[str]
    cells: list[str]
    shadow: str = ""
    mixed: bool = False
    dst_crg_id: str = ""
    src_crg_id: str = ""
    hw_req_port: str = ""


def _first_stage_cells(paths):
    return [p + "/" + pat for p in paths for pat in (
            "sync_ff0_q_reg*", "u_sync_cell", "gen_sync_bit*sync_ff0_q_reg*",
            "gen_sync_bit*/sync_ff0_q_reg*", "gen_sync_bit*gen_rst*.u_sync_cell",
            "gen_sync_bit*/gen_rst*/u_sync_cell")]


def _first_stage_cells_bit(paths: list[str], bit_index: int) -> list[str]:
    return [
        f"{p}/{pat}"
        for p in paths
        for pat in (
            f"gen_sync_bit[{bit_index}]/sync_ff0_q_reg*",
            f"gen_sync_bit[{bit_index}].sync_ff0_q_reg*",
            f"gen_sync_bit_{bit_index}/sync_ff0_q_reg*",
            f"gen_sync_bit_{bit_index}_*sync_ff0_q_reg*",
            f"gen_sync_bit[{bit_index}]/gen_rst*/u_sync_cell",
            f"gen_sync_bit[{bit_index}].gen_rst*.u_sync_cell",
            f"gen_sync_bit_{bit_index}/gen_rst*/u_sync_cell",
            f"gen_sync_bit_{bit_index}_*gen_rst*u_sync_cell",
        )
    ]


def _cdc_paths(
    crg: AnalyzedCrg,
    hp: str,
    clocks: dict[str, list[_SdcLineage]],
    rel: _ClockRelations,
    *,
    hw_req_specs: list[tuple[str, str, list[_SdcLineage], str, list[str], bool, int | None]] | None = None,
) -> list[_CdcPath]:
    cfg = crg.spec.config
    cid = cfg.crg_id
    apb = cfg.apb_clk_name
    prefix = hp + "/" if hp else ""
    records = []

    def add_lineages(
        launches: list[_SdcLineage],
        captures: list[_SdcLineage],
        inputs: list[str],
        cells: list[str],
        shadow: str = "",
        *,
        src_cid: str = cid,
        hw_req_port: str = "",
    ) -> None:
        for launch in launches:
            for capture in captures:
                a, b = launch.sdc_clk_name, capture.sdc_clk_name
                if a not in rel.domains or b not in rel.domains:
                    continue
                if rel.is_same_clock_group(a, b) or rel.is_exclusive_pair(a, b):
                    continue
                # A cell exception cannot distinguish capture clocks on the
                # same register. Keep native setup when any alternative is synchronous.
                mixed = any(rel.is_same_clock_group(x.sdc_clk_name, y.sdc_clk_name)
                            for x in (launches if shadow else [launch]) for y in captures
                            if x.sdc_clk_name in rel.domains and y.sdc_clk_name in rel.domains)
                records.append(_CdcPath(
                    launch, capture, cfg.cdc_sync_stages,
                    [prefix + i for i in inputs], [prefix + c for c in cells],
                    prefix + shadow if shadow else "", mixed,
                    dst_crg_id=cid, src_crg_id=src_cid, hw_req_port=hw_req_port,
                ))

    def add(src, dst, inputs, cells, shadow=""):
        add_lineages(clocks.get(src, []), clocks.get(dst, []), inputs, cells, shadow)

    def sync(src, dst, inst, vector=False):
        paths = [inst]
        if "/gen_dynamic/" in inst:
            paths.append(inst.replace("/gen_dynamic/", "/gen_dynamic."))
        if "/gen_gf_n/" in inst:
            base, tail = inst.split("/gen_gf_n/")
            paths.append(base + "/gen_gf_n." + tail.replace("/", "."))
        suffixes = ("/d_async[*]",) if vector else ("/d_async", "/d_async[0]")
        cells = _first_stage_cells(paths)
        add(src, dst, [p + s for p in paths for s in suffixes], cells)

    def shadow(node, dst, inst):
        tx = f"div_tx_buf_{node.name}_q*"
        if node.cell_type == "SYNC_DIV":
            _, index = crg.sync_div_by_clk[node.name]
            targets = [f"{inst}/gen_ch_cnt[{index}]{sep}div_latched_q*" for sep in (".", "/")]
        else:
            targets = [f"{inst}/div_latched_q*"]
        add(apb, dst, [], targets, tx)

    from .gen_rtl import _effective_rst_sync_clk

    def reset_clock(name):
        if name in crg.cbc_by_rst:
            return crg.cbc_by_rst[name].parent_clk
        rn = crg.rst_nodes_map[name]
        return _effective_rst_sync_clk(crg, rn.sync_clk) if rn.rst_mode == "SYNC" else "ASYNC"

    locked = {p.name for p in crg.locked_plls}
    for n in crg.spec.clk_nodes:
        inst = f"u_clk_tree/u_{n.name}"
        parent = n.parents[0]
        if n.cell_type in {"DIV", "CLKEN"} and n.sw_ctrl:
            sync(apb, parent, inst + ("/gen_dynamic" if n.cell_type == "CLKEN" else "") + "/u_sync_load_tgl")
            sync(parent, apb, "u_sync_div_ack_" + n.name)
            shadow(n, parent, inst)
        if ((n.cell_type == "ICG" and n.sw_ctrl and n.name not in crg.cbc_by_clk)
                or (n.cell_type == "CLKEN" and n.icg_sw_ctrl)):
            sync(apb, parent, inst + "/u_sync_sw_en")
        if n.cell_type == "GF_MUX":
            for i, dst in enumerate(n.parents):
                ch = f"{inst}/gen_gf_n/gen_ch[{i}]"
                ctrl = ch + ("/gen_chi_ctrl" if i else "/gen_ch0_ctrl")
                if n.sw_ctrl:
                    sync(n.parents[0] if i else apb, dst, ctrl + ("/u_sync_sel_match" if i else "/u_sync_sel_ch0"), not i)
                for other in n.parents:
                    if other != dst:
                        sync(other, dst, ch + "/u_sync_en_vec", len(n.parents) > 2)

    groups = {g.group_name: g for g in crg.sync_div_groups}
    for name, g in groups.items():
        inst = "u_clk_tree/u_sync_grp_" + name
        if g.has_dynamic:
            sync(apb, g.parent_clk, inst + "/gen_dynamic/u_sync_upd_tgl")
            sync(g.parent_clk, apb, "u_sync_div_grp_ack_" + name)
        if any(m.icg_sw_ctrl for m in g.members):
            sync(apb, g.parent_clk, inst + "/u_sync_sw_en", len(g.members) > 1)
        for m in g.members:
            if m.sw_ctrl:
                shadow(m, g.parent_clk, inst)

    for cb in crg.cbc_bindings:
        rn = crg.rst_nodes_map[cb.rst_node]
        inst = "u_rst_tree/u_cbc_" + rn.name
        if rn.sw_ctrl:
            sync(apb, cb.parent_clk, inst + "/u_sync_rst_req")
            sync(cb.parent_clk, apb, "u_sync_cbc_sw_ack_" + rn.name)
        if any(crg.clk_nodes_map[c].sw_ctrl for c in cb.gated_clks):
            sync(apb, cb.parent_clk, inst + "/u_sync_sw_en", cb.num_clks > 1)
        for p in rn.parents:
            if p in crg.rst_nodes_map:
                sync(reset_clock(p), cb.parent_clk, inst + "/u_sync_parent_rst")

    if cfg.enable_clk_obs and crg.clk_obs_sources:
        # Functional case analysis selects input zero before the observation ICG.
        selected = crg.clk_obs_sources[0]
        sync(apb, selected, "u_clk_tree/u_clk_obs/u_sync_obs_en")
        sync(apb, selected, "u_clk_tree/u_clk_obs/u_sync_obs_div", cfg.clk_obs_div_bits > 1)

    # PLL lock is re-launched by the PLL synchronizer. External resets,
    # hardware requests and test ports have no internal launch clock.
    for reg in crg.registers:
        for f in reg.fields:
            name = f.target_node
            if f.kind == "PLL_LOCK":
                sources = [name]
            elif f.kind == "SYNC_DIV_BUSY":
                sources = [groups[name].parent_clk]
            elif f.kind == "CBC_BUSY":
                sources = [crg.cbc_by_rst[name].parent_clk]
            elif f.kind == "RST_STAT":
                sources = [reset_clock(name)]
            elif f.kind in {"CLK_EN_STAT", "DIV_BUSY", "MUX_ACT"}:
                n = crg.clk_nodes_map[name]
                if f.kind == "MUX_ACT" and n.cell_type != "GF_MUX":
                    continue
                sources = n.parents
            else:
                continue
            for src in sources:
                sync(src, apb, "u_sync_" + f.signal_name, f.width > 1)

    for hw_port, src_cid, launches, dst_clk, sync_paths, is_vec, bit_idx in (hw_req_specs or ()):
        if not launches:
            continue
        captures = clocks.get(dst_clk, [])
        if not captures:
            continue
        if is_vec and bit_idx is not None:
            suffixes = (f"/d_async[{bit_idx}]",)
            cells = _first_stage_cells_bit(sync_paths, bit_idx)
        else:
            suffixes = ("/d_async", "/d_async[0]")
            cells = _first_stage_cells(sync_paths)
        inputs = [p + s for p in sync_paths for s in suffixes]
        add_lineages(launches, captures, inputs, cells, src_cid=src_cid, hw_req_port=hw_port)
    return records


def _cell_delays(
    paths: list[_CdcPath],
    dialect: SdcDialect,
    margin: float,
    *,
    hp_var: str = "",
) -> list[str]:
    """Emit one static dialect-native exception per actual cell path (zero procs)."""
    spec = _DIALECT_SPEC[dialect]
    option = spec["max_delay_opt"]
    sync_filter = spec["sync_in_filter"]
    count_fn = spec["count_fn"]
    lines: list[str] = []

    def names(items: list[str]) -> str:
        values = " ".join(f'"{hp_var}{_esc_tcl_pin(p)}"' for p in items)
        return f"[list {values}]"

    def objects(kind: str, items: list[str]) -> str:
        return f"[get_{kind} -quiet {names(items)}]"

    def warning(message: str) -> str:
        return '} elseif {![info exists CRG_WARN_EMPTY] || $CRG_WARN_EMPTY} { puts stderr "CRG warning: ' + message + '" }'

    by_endpoint: dict[tuple[str, tuple[str, ...]], list[_CdcPath]] = defaultdict(list)
    for path in paths:
        source = path.launch.sdc_clk_name if not path.shadow else path.shadow
        by_endpoint[source, tuple(path.cells)].append(path)
    for alternatives in by_endpoint.values():
        path = alternatives[0]
        if any(p.mixed for p in alternatives):
            lines.append(f"# Retain synchronous setup on mixed capture clocks: {path.cells[0]}")
            continue
        a = path.launch.sdc_clk_name
        td = min(1000.0 / p.capture.freq_max for p in alternatives)
        budget = format(
            margin * (path.stages - 1) * td
            if path.shadow
            else min(td, 1000.0 / path.launch.freq_max),
            ".9g",
        )
        if path.shadow:
            lines.extend(
                [
                    f"set _mb_src {objects('cells', [path.shadow])}",
                    f"set _mb_dst {objects('cells', path.cells)}",
                    f"if {{[{count_fn} $_mb_src] > 0 && [{count_fn} $_mb_dst] > 0}} {{",
                    f"    set_max_delay {budget} {option} -from $_mb_src -to $_mb_dst",
                    warning(f"missing shadow cells {hp_var}{path.shadow} -> {hp_var}{_esc_tcl_pin(path.cells[0])}"),
                ]
            )
        else:
            lines.extend(
                [
                    f"set _sync_cell {objects('cells', path.cells)}",
                    'set _sync_pins ""',
                    f"if {{[{count_fn} $_sync_cell] > 0}} {{",
                    f'    set _sync_pins [get_pins -quiet -of_objects $_sync_cell -filter "{sync_filter}"]',
                    "}",
                    f"set _data {objects('pins', path.inputs)}",
                    f'if {{$_sync_pins ne "" && [{count_fn} $_sync_pins] > 0 && [{count_fn} $_data] > 0}} {{',
                    f"    set_max_delay {budget} {option} -from [get_clocks {{{a}}}] -through $_data -to $_sync_pins",
                    warning(f"missing CDC cells or input at {hp_var}{_esc_tcl_pin(path.cells[0])}"),
                ]
            )
    return lines


def _boundary_delays(crg: AnalyzedCrg, clocks: dict[str, list[_SdcLineage]]) -> list[str]:
    """Static default I/O budgets for bare single-CRG standalone views."""
    from .gen_rtl import _effective_rst_sync_clk, collect_top_ports

    lines: list[str] = []
    for port in collect_top_ports(crg):
        node = crg.clk_nodes_map.get(port.name)
        if port.category == "DFT" and port.name in {"dft_occ_si", "dft_occ_so"}:
            lines.append(f"set_{port.direction}_delay 0 -clock vclk_async_rst [get_ports {port.name}]")
        elif port.category == "APB" or (node and node.cell_type == "CLKEN"):
            domain = node.parents[0] if node else port.clock_domain
            for i, lin in enumerate(clocks.get(domain, [])):
                add = " -add_delay" if i else ""
                lines.append(f"set_{port.direction}_delay 0{add} -clock [get_clocks {lin.sdc_clk_name}] [get_ports {port.name}]")
        elif port.category in {"HW_CG", "CLOCK_IN"} and port.direction == "input" and port.clock_domain == "ASYNC":
            bound_clks: list[_SdcLineage] = []
            if port.category == "HW_CG" and port.name.startswith("hw_clk_req_"):
                hw_node = next(
                    (
                        n
                        for n in crg.spec.clk_nodes
                        if n.hw_cg and "hw_clk_req_" + _pub_name(crg, n.name) == port.name
                    ),
                    None,
                )
                if hw_node is not None:
                    raw_src = hw_node.hw_req_src_clk.strip()
                    if raw_src and raw_src.upper() != "EXTERNAL":
                        local_key = ""
                        if "." in raw_src:
                            lhs, rhs = raw_src.split(".", 1)
                            if lhs in {crg.spec.config.crg_id, crg.spec.config.module_name}:
                                local_key = rhs
                        else:
                            local_key = raw_src
                        if local_key:
                            bound_clks = list(clocks.get(local_key, []))
            if bound_clks:
                for i, lin in enumerate(bound_clks):
                    add = " -add_delay" if i else ""
                    lines.append(f"set_input_delay 0{add} -clock [get_clocks {lin.sdc_clk_name}] [get_ports {port.name}]")
            else:
                lines.append(f"set_input_delay 0 -clock vclk_async_rst [get_ports {port.name}]")
        elif port.direction == "input" and port.name == "lcs_debug_en":
            lines.append("set_input_delay 0 -clock vclk_async_rst [get_ports lcs_debug_en]")
        elif port.direction == "output" and port.category in {"HW_STATUS", "RESET_OUT", "HW_CG"}:
            if port.clock_domain == "ASYNC":
                lines.append(f"set_output_delay 0 -clock vclk_async_rst [get_ports {port.name}]")
            domain = port.clock_domain
            if port.name in crg.cbc_by_rst:
                domain = crg.cbc_by_rst[port.name].parent_clk
            elif port.name in crg.rst_nodes_map:
                domain = _effective_rst_sync_clk(crg, crg.rst_nodes_map[port.name].sync_clk)
            elif port.name.startswith("hw_clk_ack_"):
                domain = next(
                    (
                        n.parents[0]
                        for n in crg.spec.clk_nodes
                        if n.hw_clk_ack and "hw_clk_ack_" + _pub_name(crg, n.name) == port.name
                    ),
                    domain,
                )
            for i, lin in enumerate(clocks.get(domain, [])):
                add = " -add_delay" if i else ""
                lines.append(f"set_output_delay 0{add} -clock [get_clocks {lin.sdc_clk_name}] [get_ports {port.name}]")
    return lines


def _analyze_hw_req_inputs(
    blocks: list[tuple[AnalyzedCrg, str, dict[str, list[_SdcLineage]]]],
    ports: dict[str, str],
    all_lineages_by_crg: dict[str, dict[str, list[_SdcLineage]]],
    *,
    soc: bool,
    warn_degraded: bool = False,
) -> tuple[
    list[dict[str, Any]],
    dict[str, list[str]],
    dict[str, list[tuple[str, str, list[_SdcLineage], str, list[str], bool, int | None]]],
]:
    """Collect Manifest v1.2 `hw_req_inputs`, per-view `hw_req_dst_clocks`, and resolved CDC specs."""
    crgs_only = [c for c, _, _ in blocks]
    crg_by_cid = {c.spec.config.crg_id: c for c in crgs_only}

    def _resolve_src(
        owner_crg: AnalyzedCrg,
        node_name: str,
        raw_src: str,
    ) -> tuple[bool, str | None, str | None, list[_SdcLineage]]:
        raw = (raw_src or "").strip()
        if not raw or raw.upper() == "EXTERNAL":
            return False, None, None, []
        owner_cid = owner_crg.spec.config.crg_id
        if "." in raw:
            lhs, rhs = raw.split(".", 1)
            src_c = crg_by_cid.get(lhs)
            if src_c is None:
                by_mid = [x for x in crgs_only if x.spec.config.mount_id == lhs]
                if len(by_mid) == 1:
                    src_c = by_mid[0]
            if src_c is None:
                by_mod = [x for x in crgs_only if x.spec.config.module_name == lhs]
                if len(by_mod) == 1:
                    src_c = by_mod[0]
            if src_c is None:
                if warn_degraded:
                    print(
                        f"[WARN] {owner_cid}: clock '{node_name}' hw_req_src_clk '{raw}' targets external CRG '{lhs}'; "
                        f"degraded to resolved_in_crg=false.",
                        file=sys.stderr,
                    )
                return False, raw, None, []
            src_cid = src_c.spec.config.crg_id
            return True, f"{src_cid}.{rhs}", src_cid, all_lineages_by_crg.get(src_cid, {}).get(rhs, [])
        if raw in owner_crg.clk_sources_map or raw in owner_crg.clk_nodes_map:
            return True, f"{owner_cid}.{raw}", owner_cid, all_lineages_by_crg.get(owner_cid, {}).get(raw, [])
        matches = [
            x for x in crgs_only
            if (raw in x.clk_sources_map and x.clk_sources_map[raw].src_type != "SCAN")
            or (raw in x.clk_nodes_map and x.clk_nodes_map[raw].export_port and x.clk_nodes_map[raw].cell_type != "CLKEN")
        ]
        if len(matches) == 1:
            src_cid = matches[0].spec.config.crg_id
            return True, f"{src_cid}.{raw}", src_cid, all_lineages_by_crg.get(src_cid, {}).get(raw, [])
        return False, raw, None, []

    out: list[dict[str, Any]] = []
    dst_clocks_map: dict[str, list[str]] = {}
    specs_by_crg: dict[str, list[tuple[str, str, list[_SdcLineage], str, list[str], bool, int | None]]] = defaultdict(list)

    requests = [
        (c, hp, clocks, n, "hw_clk_req_" + _pub_name(c, n.name))
        for c, hp, clocks in blocks
        for n in c.spec.clk_nodes
        if n.hw_cg and n.cell_type in {"ICG", "SYNC_DIV", "CLKEN"}
    ]
    counts = Counter(r[-1] for r in requests)
    for crg, hp, clocks, n, raw in requests:
        cid = crg.spec.config.crg_id
        name = f"{cid}__{raw}" if counts[raw] > 1 else raw
        parent = n.parents[0]
        inst = "u_clk_tree/u_" + n.name
        is_vector = False
        bit_index: int | None = None
        if n.name in crg.cbc_by_clk:
            cb = crg.cbc_by_clk[n.name]
            parent = cb.parent_clk
            inst = "u_rst_tree/u_cbc_" + cb.rst_node
            is_vector = cb.num_clks > 1
            if is_vector:
                idx = cb.gated_clks.index(n.name)
                bit_index = cb.num_clks - 1 - idx
        elif n.cell_type == "SYNC_DIV":
            group, idx = crg.sync_div_by_clk[n.name]
            parent = group.parent_clk
            inst = "u_clk_tree/u_sync_grp_" + group.group_name
            is_vector = len(group.members) > 1
            if is_vector:
                bit_index = idx
        captures = clocks.get(parent, [])
        dst_clocks_map[name] = list(dict.fromkeys(l.sdc_clk_name for l in captures))
        resolved, src_clk_lbl, src_cid, launches = _resolve_src(crg, n.name, n.hw_req_src_clk)
        rel_sync_paths = [
            f"{inst}/gen_hw_req/u_sync_hw_req",
            f"{inst}/gen_hw_req.u_sync_hw_req",
        ]
        if resolved and src_cid is not None:
            specs_by_crg[cid].append((name, src_cid, launches, parent, rel_sync_paths, is_vector, bit_index))
        if not captures:
            continue
        full_inst = f"{hp.strip('/')}/{inst}" if hp.strip("/") else inst
        suffixes = [f"/d_async[{bit_index}]"] if (is_vector and bit_index is not None) else ["/d_async", "/d_async[0]"]
        item: dict[str, Any] = {
            "port": name,
            "crg_id": cid,
            "dst_clk": parent,
            "dst_domains": list(dict.fromkeys(l.async_group for l in captures)),
            "dst_root_ports": list(dict.fromkeys(ports[l.root_source] for l in captures)),
            "resolved_in_crg": resolved,
            "src_clk": src_clk_lbl,
            "src_crg_id": src_cid,
            "sync_stages": crg.spec.config.cdc_sync_stages,
            "is_vector": is_vector,
        }
        if is_vector and bit_index is not None:
            item["bit_index"] = bit_index
        item["data_pin_suffixes"] = suffixes
        item["sync_inst_variants"] = [
            f"{full_inst}/gen_hw_req/u_sync_hw_req",
            f"{full_inst}/gen_hw_req.u_sync_hw_req",
        ]
        out.append(item)
    return out, dst_clocks_map, specs_by_crg


def _portable_resets(target, blocks):
    soc = isinstance(target, StitchedSoc)
    linked, shared, external = set(), {}, {}
    if soc:
        for link in target.reset_links:
            dest = (link.dst_crg, link.dst_signal)
            if link.is_shared_root:
                shared[dest] = link.src_signal
                shared[link.src_crg, link.src_signal] = link.src_signal
            else:
                linked.add(dest)
        external = {(ep.dst_crg, ep.dst_signal): ep.up_sig for ep in target.external_rst_ins}
    parents: dict[str, dict[str, Any]] = {}
    parent_targets: dict[str, list[dict[str, str]]] = defaultdict(list)
    local: list[dict[str, Any]] = []
    for c, hp, _ in blocks:
        cid = c.spec.config.crg_id
        hp_clean = hp.strip("/")
        for src in c.spec.rst_sources:
            key = (cid, src.name)
            if key in linked:
                continue
            port = external.get(key, shared.get(key, src.name))
            pin_path = f"{hp_clean}/{src.name}" if hp_clean else src.name
            target_obj = {"kind": "pin", "path": pin_path}
            item: dict[str, Any] = dict(port=port, src_type=src.src_type, active_low=src.active_low)
            if key in external or key in shared or src.src_type in {"TOP_IN", "POR"}:
                item["owner_when_integrated"] = "parent"
                if target_obj not in parent_targets[port]:
                    parent_targets[port].append(target_obj)
                if port not in parents or src.src_type != "TOP_IN":
                    parents[port] = item
            else:
                item["owner_when_integrated"] = "crg"
                item["targets"] = [target_obj]
                if soc:
                    item["crg_id"] = cid
                local.append(item)
    for port, item in parents.items():
        item["targets"] = parent_targets[port]
    return [*parents.values(), *local]


@dataclass
class _SolvedView:
    """Single-solve per-mode snapshot shared across all 3 static SDC dialects and Manifest v1.2."""

    mode_name: str | None
    soc: bool
    scope_name: str
    cfg: Any
    blocks: list[tuple[AnalyzedCrg, str, dict[str, list[_SdcLineage]]]]
    profiles: dict[str, ResolvedMode | None]
    st: _BlockEmitState
    raw_body_lines: list[str]
    rel: _ClockRelations
    domains: dict[str, list[str]]
    exclusive_groups: list[tuple[str, str, list[list[str]]]]
    async_partitions: list[list[list[str]]]
    explicit_async_pairs: list[list[str]]
    records: list[_CdcPath]
    roots: dict[str, tuple[str, _SdcLineage, Any]]
    roots_all: dict[str, list[tuple[str, _SdcLineage, Any]]]
    ports: dict[str, str]
    external_top_in_roots: set[str]
    clock_inputs: list[dict[str, Any]]
    clock_outputs: list[dict[str, Any]]
    clken_outputs: list[dict[str, Any]]
    domain_metadata: list[dict[str, Any]]
    hw_req_inputs: list[dict[str, Any]]
    reset_inputs: list[dict[str, Any]]
    internal_cdc_pairs: list[dict[str, Any]]
    clock_periods_ns: dict[str, float]
    clock_sources: dict[str, dict[str, Any]]
    output_clocks: dict[str, list[str]]
    output_periods_ns: dict[str, float | None]
    gated_off_outputs: list[str]
    clken_ratios: dict[str, int | None]
    clken_parent_clocks: dict[str, list[str]]
    inst_clocks: dict[str, list[str]]
    hw_req_dst_clocks: dict[str, list[str]]
    external_boundary_clocks: list[str]
    shared_root_clocks: list[dict[str, Any]]
    has_block_pin: bool
    mode_meta: dict[str, Any] = field(default_factory=dict)


def _solve_view(target: StitchedSoc | AnalyzedCrg, mode: str | ResolvedMode | None) -> _SolvedView:
    """Solve one timing view (default or named operating mode) once for all 3 dialects + Manifest v1.2."""
    soc = isinstance(target, StitchedSoc)
    if soc:
        st = _BlockEmitState(portable=True)
        lineages: dict[str, dict[str, list[_SdcLineage]]] = {}
        body = _generate_full_soc_func_or_mode(
            target, mode, lineages_out=lineages, capture_state=st, stop_sentinel=True,
        ).splitlines()
        blocks = [(c, hp, lineages[c.spec.config.crg_id]) for c, hp in _soc_blocks(target)]
        name = target.scope_name
        mode_name = mode if isinstance(mode, str) else None
    else:
        st = _BlockEmitState(portable=True)
        wave_roots: list[str] = []
        body, st = _emit_func_or_mode_body(
            target,
            h_var="",
            p_var="",
            clk_prefix_var="",
            always_hier=False,
            mode_profile=mode,
            state=st,
            target_flow=_STOP_SENTINEL,
            emit_dft_cases=False,
            wave_roots_out=wave_roots,
        )
        st.waves.append(
            _EmitWave(
                cid=target.spec.config.crg_id,
                rel_hier="",
                is_first=True,
                is_last=True,
                root_clks=wave_roots,
                generated=list(st.generated),
                body_lines=list(body),
            )
        )
        blocks = [(target, "", st.lineages)]
        name = target.spec.config.module_name
        mode_name = mode.mode.name if mode is not None else None

    cfg = target.crg_by_mod[target.entry_crg_id].spec.config if soc else target.spec.config
    exclusive_groups: list[tuple[str, str, list[list[str]]]] = []
    async_partitions: list[list[list[str]]] = []
    relations: list[_ClockRelations] = []
    _emit_clock_groups_section(
        st.async_groups,
        st.phys_excl_groups,
        st.user_groups,
        f"grp_{name}_async",
        blocks=blocks,
        relations=relations,
        exclusive_out=exclusive_groups,
        partitions_out=async_partitions,
        entry_id=cfg.crg_id,
    )
    rel = relations[0]
    domains = {k: list(dict.fromkeys(c.token for c in v)) for k, v in sorted(st.async_groups.items()) if v}
    explicit_async_pairs = sorted(sorted(p) for p in rel.explicit - rel.exclusive)

    linked_dst = {(lk.dst_crg, lk.dst_signal) for lk in target.clock_links} if soc else set()
    ext_clk_dsts = {(ep.dst_crg, ep.dst_signal) for ep in target.external_clk_ins} if soc else set()
    roots_all: dict[str, list[tuple[str, _SdcLineage, Any]]] = defaultdict(list)
    apb_roots: set[str] = set()
    exports: list[tuple[AnalyzedCrg, Any, list[_SdcLineage]]] = []
    all_lineages_by_crg = {c.spec.config.crg_id: clocks for c, _, clocks in blocks}
    for c, hp, clocks in blocks:
        cid = c.spec.config.crg_id
        apb_roots.update(l.root_source for l in clocks.get(c.spec.config.apb_clk_name, []))
        for source in c.spec.clk_sources:
            if source.src_type == "SCAN" or (cid, source.name) in linked_dst:
                continue
            for lin in clocks.get(source.name, []):
                if lin.root_source == lin.sdc_clk_name:
                    roots_all[lin.root_source].append((cid, lin, source))
        for node in c.spec.clk_nodes:
            if node.export_port:
                exports.append((c, node, clocks.get(node.name, [])))

    roots = {
        k: min(v, key=lambda item: (item[0], item[2].name))
        for k, v in sorted(roots_all.items())
    }

    external_sig: dict[str, str] = {}
    external_top_in_roots: set[str] = set()
    if soc:
        for ep in target.external_clk_ins:
            for lin in lineages[ep.dst_crg].get(ep.dst_signal, []):
                external_sig[lin.root_source] = ep.up_sig
                external_top_in_roots.add(lin.root_source)
    else:
        for k, (_, _, src) in roots.items():
            if src.src_type == "TOP_IN":
                external_top_in_roots.add(k)

    ports: dict[str, str] = {}
    for k, (_, _, src) in roots.items():
        pin = src.source_pin
        port = external_sig.get(k, pin if soc and pin and pin.upper() != "CRG_PIN" and "/" not in pin else src.name)
        ports[k] = k if port in ports.values() else port

    hw_req_inputs, hw_req_dst_clocks, hw_req_specs_by_crg = _analyze_hw_req_inputs(
        blocks,
        ports,
        all_lineages_by_crg,
        soc=soc,
        warn_degraded=(mode is None and not soc),
    )
    records: list[_CdcPath] = []
    for c, hp, clocks in blocks:
        cid = c.spec.config.crg_id
        records.extend(_cdc_paths(c, hp, clocks, rel, hw_req_specs=hw_req_specs_by_crg.get(cid)))

    profiles: dict[str, ResolvedMode | None] = {}
    for c, _, _ in blocks:
        cid = c.spec.config.crg_id
        if not soc:
            profiles[cid] = mode
        elif target.mode_map:
            profiles[cid] = target.mode_map.get(mode, {}).get(cid)
        else:
            profiles[cid] = next((r for r in c.resolved_modes if r.mode.name == mode), None)

    mode_meta: dict[str, Any] = {}
    if mode is not None:
        if soc:
            mode_meta["sub_modes"] = {
                cid: {"mode": r.mode.name if r else None, "voltage_mv": r.mode.voltage_mv if r else None}
                for cid, r in profiles.items()
            }
        else:
            mode_meta["voltage_mv"] = mode.mode.voltage_mv

    domain_ports: dict[str, dict[str, None]] = defaultdict(dict)
    local_domains: set[str] = set()
    clock_inputs: list[dict[str, Any]] = []
    raw_periods_ns: dict[str, float] = {}
    clock_periods_ns: dict[str, float] = {}
    clock_sources: dict[str, dict[str, Any]] = {}
    has_block_pin = False

    shared_root_pin_owner: dict[str, dict[str, str]] = {
        rec["clock"]: {p["rel_pin"]: p["crg_id"] for p in rec["pins"]}
        for rec in st.shared_root_records
    }

    for key, (owner, lin, src) in roots.items():
        port = ports[key]
        raw_per = 1000.0 / lin.freq_max
        period = round(raw_per, 6)
        raw_periods_ns[key] = raw_per
        clock_periods_ns[key] = _fmt_period(lin.freq_max)
        raw_tgt = st.root_targets.get(key, f"[get_ports {src.name}]")
        pin = src.source_pin.strip()
        is_ext_top_in = key in external_top_in_roots
        entries = roots_all[key]

        # Structured target list covering multi-pin shared roots & extra_roots without truncation
        if soc:
            targets = _parse_target_expr(raw_tgt)
            if key in st.extra_roots:
                targets.extend(_parse_target_expr(st.extra_roots[key]))
            sr_owners = shared_root_pin_owner.get(key, {})
            ext_owners = st.ext_pin_owners.get(key, {})
            for tgt in targets:
                if tgt.get("kind") == "pin":
                    tp = tgt["path"]
                    tgt["crg_id"] = sr_owners.get(tp) or ext_owners.get(tp) or owner
            if any("/" in s.source_pin for _, _, s in entries):
                target_scope = "block_pin"
            elif any(t["kind"] == "port" for t in targets):
                target_scope = "port"
            else:
                target_scope = "crg_pin"
        else:
            if "/" in pin:
                has_block_pin = True
                target_scope = "block_pin"
                targets = [{"kind": "pin", "path": pin, "crg_id": owner}]
            else:
                target_scope = "crg_pin"
                targets = [{"kind": "pin", "path": src.name, "crg_id": owner}]
        scope = "external_top_in" if is_ext_top_in else target_scope
        clock_sources[key] = {"scope": scope, "target_scope": target_scope, "targets": targets}

        dom = lin.async_group
        domain_ports[dom][port] = None
        if src.src_type != "TOP_IN":
            local_domains.add(dom)
        internal = (
            any(s.src_type == "LOCAL_PLL" for _, _, s in entries)
            or all("/" in s.source_pin for _, _, s in entries)
        )
        clock_inputs.append(
            {
                "port": port,
                "role": "cfg" if key in apb_roots else "func",
                "src_type": src.src_type,
                "async_group": dom,
                "source_pin_scope": scope,
                "target_scope": target_scope,
                "default_period_ns": period,
                "duty_cycle": round(src.duty_cycle, 4),
                "internal": bool(internal),
            }
        )

    root_for = {key: key for key in roots}
    for key, master, _src, _tgt, _spec, div, dom, override in st.generated:
        root_for[key] = root_for[master]
        domain_ports[dom][ports[root_for[key]]] = None
        if override:
            local_domains.add(dom)
        if master in raw_periods_ns:
            raw_periods_ns[key] = raw_periods_ns[master] * div
            clock_periods_ns[key] = round(raw_periods_ns[key], 4)

    domain_metadata = [
        {
            "name": dom,
            "ownership": "local" if dom in local_domains else "inherited",
            "source_ports": list(domain_ports[dom]),
        }
        for dom in sorted(domains)
    ]

    counts = Counter(n.name for _, n, _ in exports)
    clock_outputs: list[dict[str, Any]] = []
    clken_outputs: list[dict[str, Any]] = []
    output_clocks: dict[str, list[str]] = {}
    output_periods_ns: dict[str, float | None] = {}
    clken_ratios: dict[str, int | None] = {}
    clken_parent_clocks: dict[str, list[str]] = {}

    for c, node, lins in exports:
        port = node.name
        if soc and counts[port] > 1:
            port = c.spec.config.crg_id + "__" + port
        keys = list(dict.fromkeys(l.sdc_clk_name for l in lins))
        sources = list(dict.fromkeys(ports[l.root_source] for l in lins))
        if node.cell_type == "CLKEN":
            rm = profiles[c.spec.config.crg_id]
            if rm:
                ratio = rm.div_overrides.get(node.name, node.div_default)
            else:
                ratio = node.div_min if node.sw_ctrl else node.div_default
            hp_c = next((hp for bc, hp, _ in blocks if bc.spec.config.crg_id == c.spec.config.crg_id), "").strip("/")
            clken_rel = f"u_clk_tree/u_{node.name}/clken_out"
            clken_pin = f"{hp_c}/{clken_rel}" if hp_c else clken_rel
            clken_ratios[port] = ratio if keys else None
            clken_parent_clocks[port] = keys
            clken_outputs.append(
                {
                    "port": port,
                    "crg_id": c.spec.config.crg_id,
                    "derived_from": sources,
                    "default_ratio": ratio if keys else None,
                    "clken_pin": clken_pin,
                }
            )
            continue
        output_clocks[port] = keys
        per_val = round(min((1000.0 / l.freq_max for l in lins)), 4) if lins else None
        output_periods_ns[port] = per_val
        item: dict[str, Any] = {
            "port": port,
            "derived_from": sources,
            "default_period_ns": round(min((1000.0 / l.freq_max for l in lins)), 6) if lins else None,
            "async_groups": list(dict.fromkeys(l.async_group for l in lins)),
        }
        if any(l.mux_tags for l in lins):
            item["mux_mode"] = "expand"
        elif any(
            n.cell_type in {"MUX", "GF_MUX"} and _pub_name(c, n.name) == _pub_name(c, node.name)
            for n in c.spec.clk_nodes
        ):
            item["mux_mode"] = "case"
        clock_outputs.append(item)

    # Invariants: internal clock_links must not leak into clock_inputs; outputs must not self-depend.
    if soc and linked_dst:
        linked_names = {sig for _, sig in linked_dst}
        true_root_names = {s.name for entries in roots_all.values() for _, _, s in entries}
        for ci in clock_inputs:
            if ci["port"] in linked_names and ci["port"] not in true_root_names:
                raise AssertionError(f"Internal linked clock '{ci['port']}' leaked into clock_inputs")
    for co in clock_outputs:
        if co["port"] in co["derived_from"]:
            raise AssertionError(f"Clock output '{co['port']}' self-depends in derived_from")

    gated_off_outputs = [
        p for p, v in {**output_periods_ns, **clken_ratios}.items() if v is None
    ]

    pairs: dict[tuple[str, str, int], bool] = {}
    for p in records:
        a, b = ports[p.launch.root_source], ports[p.capture.root_source]
        pairs[a, b, p.stages] = pairs.get((a, b, p.stages), False) or bool(p.shadow)
    internal_cdc_pairs = [
        {"src_port": a, "dst_port": b, "stages": n, "has_multibit_bus": bus}
        for (a, b, n), bus in pairs.items()
    ]

    reset_inputs = _portable_resets(target, blocks)

    inst_clocks = {
        c.spec.config.crg_id: list(dict.fromkeys(st.clocks_by_crg.get(c.spec.config.crg_id, [])))
        for c, _, _ in blocks
    }
    external_boundary_clocks = list(dict.fromkeys(st.external_boundary_clocks))
    shared_root_clocks = [
        {
            "clock": r["clock"],
            "owner_crg": r["owner_crg"],
            "period_ns": r["period_ns"],
            "duty_cycle": r["duty_cycle"],
            "target_kind": r["target_kind"],
            **({"target": r["target"]} if r.get("target") else {}),
            "pins": list(r["pins"]),
        }
        for r in st.shared_root_records
    ]
    # Conservation invariant: inst_clocks U external_boundary_clocks U shared_root_clocks == union(domains)
    all_dom_clks = {clk for clks in domains.values() for clk in clks}
    all_partitioned = (
        {clk for clks in inst_clocks.values() for clk in clks}
        | set(external_boundary_clocks)
        | {r["clock"] for r in shared_root_clocks}
    )
    if all_partitioned != all_dom_clks:
        raise AssertionError(
            f"Clock partition conservation violated: extra={sorted(all_partitioned - all_dom_clks)}, "
            f"missing={sorted(all_dom_clks - all_partitioned)}"
        )

    return _SolvedView(
        mode_name=mode_name,
        soc=soc,
        scope_name=name,
        cfg=cfg,
        blocks=blocks,
        profiles=profiles,
        st=st,
        raw_body_lines=body,
        rel=rel,
        domains=domains,
        exclusive_groups=exclusive_groups,
        async_partitions=async_partitions,
        explicit_async_pairs=explicit_async_pairs,
        records=records,
        roots=roots,
        roots_all=roots_all,
        ports=ports,
        external_top_in_roots=external_top_in_roots,
        clock_inputs=clock_inputs,
        clock_outputs=clock_outputs,
        clken_outputs=clken_outputs,
        domain_metadata=domain_metadata,
        hw_req_inputs=hw_req_inputs,
        reset_inputs=reset_inputs,
        internal_cdc_pairs=internal_cdc_pairs,
        clock_periods_ns=clock_periods_ns,
        clock_sources=clock_sources,
        output_clocks=output_clocks,
        output_periods_ns=output_periods_ns,
        gated_off_outputs=gated_off_outputs,
        clken_ratios=clken_ratios,
        clken_parent_clocks=clken_parent_clocks,
        inst_clocks=inst_clocks,
        hw_req_dst_clocks=hw_req_dst_clocks,
        external_boundary_clocks=external_boundary_clocks,
        shared_root_clocks=shared_root_clocks,
        has_block_pin=has_block_pin,
        mode_meta=mode_meta,
    )


def extract_sdc_clock_inputs(target: StitchedSoc | AnalyzedCrg) -> list[dict[str, Any]]:
    """Return canonical `clock_inputs` list for IR/diff single-source-of-truth."""
    return list(_solve_view(target, None).clock_inputs)


def _render_core_body(
    target: StitchedSoc | AnalyzedCrg,
    view: _SolvedView,
    dialect: SdcDialect,
    *,
    bare_single: bool = False,
) -> list[str]:
    """Render pure static core SDC body vertically sliced by CRG instance anchors.

    Container-level clocks (`@crg_ext_root` for Partial Stitch, `@crg_shared_root` for
    multi-pin shared roots) and cross-CRG `hw_req` CDC (`@crg_hw_req_cross`) sit OUTSIDE
    all `# @crg_inst_begin/end` anchors for zero-regex ETM pruning.

    When `bare_single=True` (single-CRG standalone), emits zero `${_crg_hp}`/`${_crg_blk_hp}`
    using `[get_ports <sig>]` on module boundary and `[get_pins "u_clk_tree/..."]` internally.
    """
    spec = _DIALECT_SPEC[dialect]
    stop_cmd = spec["stop_cmd"]
    hp_var = "" if bare_single else "${_crg_hp}"
    blk_var = "" if bare_single else "${_crg_blk_hp}"
    lines: list[str] = []

    block_by_cid = {c.spec.config.crg_id: (c, hp, clocks) for c, hp, clocks in view.blocks}
    is_bidir = bool(view.soc and target.has_bidirectional_links)
    blk_pin_srcs: dict[str, str] = {}

    def _emit_root_clock_cmd(key: str) -> str:
        _owner, lin, src = view.roots[key]
        per = _fmt_period(lin.freq_max)
        wf = _fmt_waveform(per, src.duty_cycle)
        if bare_single:
            tgt_expr = f"[get_ports {src.name}]"
            return f"create_clock -name {key} -period {per:.4f} -waveform {wf} {tgt_expr}"
        if not view.soc:
            sp = src.source_pin.strip()
            if "/" in sp:
                tgt_expr = f'[get_pins "{blk_var}{sp}"]'
                blk_pin_srcs[src.name] = tgt_expr
            else:
                tgt_expr = f'[get_pins "{hp_var}{src.name}"]'
            return f"create_clock -name {key} -period {per:.4f} -waveform {wf} {tgt_expr}"
        raw_tgt = view.st.root_targets[key]
        tgt_expr = _prefix_pin_expr(raw_tgt, hp_var)
        if key in view.st.extra_roots:
            extra_expr = _prefix_pin_expr(view.st.extra_roots[key], hp_var)
            join_cmd = "concat" if dialect == "vivado" else "add_to_collection"
            return f"create_clock -name {key} -period {per:.4f} -waveform {wf} [{join_cmd} {tgt_expr} {extra_expr}]"
        return f"create_clock -name {key} -period {per:.4f} -waveform {wf} {tgt_expr}"

    # 0. Container-level shared / external boundary clocks (outside all @crg_inst anchors)
    if view.soc and view.external_boundary_clocks:
        lines.append("# Container-Level External Boundary Clocks (Partial Stitch)")
        for key in view.external_boundary_clocks:
            port_label = view.ports[key]
            lines.append(f"# @crg_ext_root_begin {port_label}")
            lines.append(_emit_root_clock_cmd(key))
            lines.append("# @crg_ext_root_end")
        lines.append("")

    if view.soc and view.shared_root_clocks:
        lines.append("# Container-Level Shared Root Clocks")
        for srec in view.shared_root_clocks:
            key = srec["clock"]
            lines.append(f"# @crg_shared_root_begin {key}")
            lines.append(_emit_root_clock_cmd(key))
            lines.append("# @crg_shared_root_end")
        lines.append("")

    # Pre-collect per-CRG CLKEN review notes across waves
    clken_notes_by_crg: dict[str, list[str]] = defaultdict(list)
    for wave in view.st.waves:
        w_notes: list[str] = []
        for raw in wave.body_lines:
            if raw.startswith("# CLKEN '"):
                w_notes.append(raw)
            elif raw.startswith("#   set_multicycle_path ") and w_notes:
                w_notes[-1] += "\n" + raw
        if hp_var:
            w_notes = [re.sub(r'"(?![\$])([^"\n]+/[^"\n]*)"', lambda m: f'"{hp_var}{m.group(1)}"', note) for note in w_notes]
        clken_notes_by_crg[wave.cid].extend(w_notes)

    obs_seen_tokens = ("u_clk_obs/",)

    # 1..N Per-CRG (or per-wave in bidirectional mode) vertically-sliced instance anchor blocks
    for wave in view.st.waves:
        cid = wave.cid
        block, hp, clocks = block_by_cid[cid]
        bcfg = block.spec.config
        hp_clean = hp.strip("/")
        p_var = f"{hp_var}{hp_clean}/" if hp_clean else hp_var

        lines.append(_inst_anchor_begin(cid, hp_clean))

        if wave.is_first:
            lines.append(f"# 1. Functional DFT Case Analysis ({cid})")
            for dft_sig in (
                bcfg.dft_scan_mode,
                bcfg.dft_atpg_mode,
                bcfg.dft_atspeed_mode,
                bcfg.dft_scan_en,
                bcfg.dft_cg_en,
                bcfg.dft_occ_bypass,
                bcfg.dft_pll_bypass,
                bcfg.dft_rst_bypass,
            ):
                if bare_single:
                    lines.append(f"set_case_analysis 0 [get_ports {dft_sig}]")
                else:
                    rel = f"{hp_clean}/{dft_sig}" if hp_clean else dft_sig
                    lines.append(f'set_case_analysis 0 [get_pins "{hp_var}{rel}"]')

        if wave.root_clks or wave.generated:
            lines.append(f"# 2. Clocks ({cid})")
        for key in wave.root_clks:
            is_single_ext = (not view.soc) and (not bare_single) and (key in view.external_top_in_roots)
            if is_single_ext:
                lines.append(f"# @crg_ext_root_begin {view.ports[key]}")
            lines.append(_emit_root_clock_cmd(key))
            if is_single_ext:
                lines.append("# @crg_ext_root_end")

        for key, master, raw_src, raw_tgt, gen_spec, _div, _dom, _ovr in wave.generated:
            if bare_single:
                src_expr = raw_src
                tgt_expr = raw_tgt
            elif not view.soc:
                if raw_src.startswith("[get_ports "):
                    pname = raw_src[len("[get_ports "):-1].strip()
                    src_expr = blk_pin_srcs.get(pname, f'[get_pins "{hp_var}{pname}"]')
                elif raw_src.startswith("[get_pins "):
                    inner = raw_src[len("[get_pins "):-1].strip().strip('"')
                    if any(inner == s.source_pin.strip() for _, _, s in view.roots.values() if "/" in s.source_pin):
                        src_expr = f'[get_pins "{blk_var}{inner}"]'
                    else:
                        src_expr = _prefix_pin_expr(raw_src, hp_var)
                else:
                    src_expr = raw_src
                tgt_expr = _prefix_pin_expr(raw_tgt, hp_var)
            else:
                src_expr = _prefix_pin_expr(raw_src, hp_var)
                tgt_expr = _prefix_pin_expr(raw_tgt, hp_var)
            lines.append(
                f"create_generated_clock -name {key} -source {src_expr} "
                f"-master_clock [get_clocks {master}] {gen_spec} -add {tgt_expr}"
            )

        filter_obs = bool(bcfg.enable_clk_obs and block.clk_obs_sources)
        mode_lines: list[str] = []
        for raw in wave.body_lines:
            s = raw.strip()
            if not s or (filter_obs and any(tok in s for tok in obs_seen_tokens)):
                continue
            if s.startswith(_STOP_SENTINEL + " "):
                if not stop_cmd:
                    continue
                rest = s[len(_STOP_SENTINEL) + 1:]
                mode_lines.append(f"{stop_cmd} {_prefix_pin_expr(rest, hp_var)}")
                continue
            if s.startswith("set_case_analysis "):
                mode_lines.append(_prefix_pin_expr(s, hp_var))
                continue
            if s.startswith(("# MUX ", "# Mode ", "# Skipped ", "# TOP_IN ")):
                mode_lines.append(s)
        if mode_lines:
            lines.append(f"# 3. MUX / DIV / ICG / CLKEN Mode Case & Stop Propagation ({cid})")
            lines.extend(mode_lines)

        if wave.is_last:
            lines.append(f"# 4. Internal Reset & Obs Exceptions ({cid})")
            if bare_single:
                for rsrc in block.spec.rst_sources:
                    lines.append(f"set_false_path -from [get_ports {rsrc.name}]")
                for pll in block.locked_plls:
                    lines.append(f"set_false_path -from [get_ports {pll.name}_lock]")
                if bcfg.rst_mask_mode == "DEBUG_GATED" and block.rst_mask_sources:
                    lines.append("set_false_path -from [get_ports lcs_debug_en]")
            else:
                local_sigs = [src.name for src in block.spec.rst_sources if src.src_type not in {"TOP_IN", "POR"}]
                local_sigs += [pll.name + "_lock" for pll in block.locked_plls]
                if bcfg.rst_mask_mode == "DEBUG_GATED" and block.rst_mask_sources:
                    local_sigs.append("lcs_debug_en")
                for sig in local_sigs:
                    rel = f"{hp_clean}/{sig}" if hp_clean else sig
                    lines.append(f'set_false_path -through [get_pins "{hp_var}{rel}"]')

            if bcfg.enable_clk_obs and block.clk_obs_sources:
                obs_sel_w = max(1, (len(block.clk_obs_sources) - 1).bit_length())
                for bi in range(obs_sel_w):
                    lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_clk_obs/obs_sel[{bi}]')}")
                lines.append(f"set_case_analysis 0 {_pin_get(p_var, 'u_clk_tree/u_clk_obs/u_obs_in_icg/en')}")
                if stop_cmd:
                    lines.append(f"{stop_cmd} {_pin_get(p_var, 'u_clk_tree/u_clk_obs/u_obs_in_icg/clk_in')}")
                lines.append(f"set_false_path -through {_pin_get(p_var, 'u_clk_tree/u_clk_obs/clk_obs_out')}")

            lines.extend(_emit_reset_exceptions(block, p_var, dialect=dialect))

            if (not is_bidir) and view.cfg.cdc_constraint_mode == "layered":
                inst_recs = [
                    p for p in view.records
                    if p.dst_crg_id == cid and not (p.hw_req_port and p.src_crg_id != p.dst_crg_id)
                ]
                if inst_recs:
                    lines.append(f"# 5. Layer 2 Internal Synchronizer & Shadow Bus Delays ({cid})")
                    lines.extend(_cell_delays(inst_recs, dialect, view.cfg.cdc_sync_margin, hp_var=hp_var))

            review_notes = list(clken_notes_by_crg.get(cid, []))
            review_notes.extend(_emit_cbc_release_mcp_comments(block, p_var, clocks))
            review_notes.extend(_emit_half_cycle_div_review_comments(block, p_var, clocks))
            review_notes.extend(_emit_hier_anchor_waiver_comments(block, p_var))
            if review_notes:
                lines.append(f"# 6. Optional Backend Signoff Review Templates ({cid}, commented by default)")
                lines.extend(dict.fromkeys(review_notes))

        lines.append(_inst_anchor_end(cid))
        lines.append("")

    # For bidirectional multi-wave stitches, emit per-CRG Layer 2 CDC after all clock waves exist
    if is_bidir and view.cfg.cdc_constraint_mode == "layered":
        for block, hp, _ in view.blocks:
            cid = block.spec.config.crg_id
            inst_recs = [
                p for p in view.records
                if p.dst_crg_id == cid and not (p.hw_req_port and p.src_crg_id != p.dst_crg_id)
            ]
            if not inst_recs:
                continue
            lines.append(_inst_anchor_begin(cid, hp.strip("/")))
            lines.append(f"# 5. Layer 2 Internal Synchronizer & Shadow Bus Delays ({cid})")
            lines.extend(_cell_delays(inst_recs, dialect, view.cfg.cdc_sync_margin, hp_var=hp_var))
            lines.append(_inst_anchor_end(cid))
            lines.append("")

    # Cross-CRG hw_req Layer 2 CDC (outside all @crg_inst anchors, after all CRG CDC blocks)
    if view.cfg.cdc_constraint_mode == "layered":
        cross_groups: dict[tuple[str, str, str], list[_CdcPath]] = defaultdict(list)
        for p in view.records:
            if p.hw_req_port and p.src_crg_id != p.dst_crg_id:
                cross_groups[(p.dst_crg_id, p.src_crg_id, p.hw_req_port)].append(p)
        for (dst_cid, src_cid, hw_port), grp_recs in cross_groups.items():
            cd_lines = _cell_delays(grp_recs, dialect, view.cfg.cdc_sync_margin, hp_var=hp_var)
            if not cd_lines:
                continue
            lines.append(f"# @crg_hw_req_cross_begin {dst_cid} {src_cid} {hw_port}")
            lines.extend(cd_lines)
            lines.append(f"# @crg_hw_req_cross_end {dst_cid} {src_cid} {hw_port}")
            lines.append("")

    return lines


def _render_core_sdc(
    target: StitchedSoc | AnalyzedCrg,
    view: _SolvedView,
    dialect: SdcDialect,
    fname: str,
) -> str:
    spec = _DIALECT_SPEC[dialect]
    mode_lbl = view.mode_name or "default"
    if not view.soc and view.has_block_pin:
        hier_note = "# Hierarchy : Set CRG_HIER_PREFIX to this CRG instance path (and CRG_BLK_HIER_PREFIX for block pins)"
    elif not view.soc:
        hier_note = "# Hierarchy : Set CRG_HIER_PREFIX to this CRG instance path"
    else:
        hier_note = "# Hierarchy : Optional CRG_HIER_PREFIX (empty for chip-top integration)"
    header = [
        "#==============================================================================",
        f"# File      : {fname}",
        f"# Scope     : {view.scope_name} | Mode: {mode_lbl} | Dialect: {dialect} | View: core",
        f"# Usage     : {spec['run_cmd']} {fname}",
        hier_note,
        "# Policy    : Static core constraints (clock groups and virtual reset clock owned by top/standalone)",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    if dialect == "vivado":
        header.append("# Vivado XDC Note: Always load with `read_xdc -unmanaged` (contains defensive empty-collection guards).")
        header.append("")
    lines = [
        *header,
        *_preamble_lines(has_blk_pin=(not view.soc and view.has_block_pin)),
        "",
        *_render_core_body(target, view, dialect, bare_single=False),
        "",
        *_epilogue_lines(),
        "",
    ]
    return "\n".join(lines)


def _render_standalone_sdc(
    target: StitchedSoc | AnalyzedCrg,
    view: _SolvedView,
    dialect: SdcDialect,
    fname: str,
) -> str:
    spec = _DIALECT_SPEC[dialect]
    mode_lbl = view.mode_name or "default"
    bare_single = not view.soc
    header = [
        "#==============================================================================",
        f"# File      : {fname}",
        f"# Scope     : {view.scope_name} | Mode: {mode_lbl} | Dialect: {dialect} | View: standalone",
        f"# Usage     : {spec['run_cmd']} {fname}",
        "# Policy    : Self-contained timing view (includes clock_groups, Layer 1/2, vclk_async_rst)",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    if dialect == "vivado":
        header.append("# Vivado XDC Note: Always load with `read_xdc -unmanaged` (contains defensive empty-collection guards).")
        header.append("")

    lines = list(header)
    if not bare_single:
        lines.extend(_preamble_lines(has_blk_pin=False))
        lines.append("")
    lines.extend(_render_core_body(target, view, dialect, bare_single=bare_single))

    lines.extend(["", "#------------------------------------------------------------------------------", "# Unified Static Clock Groups & Layer 1 Bounds", "#------------------------------------------------------------------------------"])
    lines.extend(
        _emit_static_clock_groups(
            view.exclusive_groups,
            view.async_partitions,
            f"grp_{view.scope_name}_async",
            view.cfg,
            dialect,
        )
    )

    lines.extend(["", "#------------------------------------------------------------------------------", "# Virtual Async Reset Clock & Boundary Exceptions", "#------------------------------------------------------------------------------"])
    reset_lines = _reset_boundary(
        [(c, hp) for c, hp, _ in view.blocks],
        target if view.soc else None,
        dialect=dialect,
    )
    lines.extend(reset_lines)
    if view.soc:
        top_por_ports: list[str] = []
        internal_rsts = {
            (lk.dst_crg, lk.dst_signal) for lk in target.reset_links if not lk.is_shared_root
        }
        for c, hp, _ in view.blocks:
            cid = c.spec.config.crg_id
            for src in c.spec.rst_sources:
                if src.src_type == "POR" and (cid, src.name) not in internal_rsts:
                    top_por_ports.append(src.name)
        for rport in dict.fromkeys(top_por_ports):
            lines.append(f"set_false_path -from [get_ports {rport}]")
        ext_rst_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        for ep in target.external_rst_ins:
            rel_h = target.rel_hier_by_crg.get(ep.dst_crg, "").strip("/")
            pin_p = f"{rel_h}/{ep.dst_signal}" if rel_h else ep.dst_signal
            if pin_p not in ext_rst_groups[(ep.from_crg or "", ep.up_sig)]:
                ext_rst_groups[(ep.from_crg or "", ep.up_sig)].append(pin_p)
        for (_fcrg, _usig), pins in ext_rst_groups.items():
            if len(pins) == 1:
                lines.append(f'set_false_path -through [get_pins "${{_crg_hp}}{pins[0]}"]')
            else:
                plist = " ".join(f'"${{_crg_hp}}{p}"' for p in pins)
                lines.append(f"set_false_path -through [get_pins [list {plist}]]")
    elif reset_lines:
        lines.extend(_boundary_delays(target, view.blocks[0][2]))

    lines.extend(_emit_crg_all_clks_export(view.st.created_clk_exprs, view.st.async_groups))
    lines.extend(["", *_epilogue_lines(), ""])
    return "\n".join(lines)


def _view_snapshot_dict(view: _SolvedView) -> dict[str, Any]:
    snap: dict[str, Any] = {}
    if view.mode_name is not None:
        snap["name"] = view.mode_name
        snap.update(view.mode_meta)
    snap.update(
        {
            "clock_periods_ns": dict(view.clock_periods_ns),
            "clock_sources": dict(view.clock_sources),
            "output_clocks": dict(view.output_clocks),
            "domains": dict(view.domains),
            "exclusive_pairs": [
                {"name": name, "relation": flag.lstrip("-"), "branches": branches}
                for name, flag, branches in view.exclusive_groups
            ],
            "explicit_async_pairs": list(view.explicit_async_pairs),
            "gated_off_outputs": list(view.gated_off_outputs),
            "output_periods_ns": dict(view.output_periods_ns),
            "clken_ratios": dict(view.clken_ratios),
            "clken_parent_clocks": dict(view.clken_parent_clocks),
            "inst_clocks": {k: list(v) for k, v in view.inst_clocks.items()},
            "hw_req_dst_clocks": {k: list(v) for k, v in view.hw_req_dst_clocks.items()},
            "external_boundary_clocks": list(view.external_boundary_clocks),
            "shared_root_clocks": [
                {
                    "clock": r["clock"],
                    "owner_crg": r["owner_crg"],
                    "period_ns": r["period_ns"],
                    "duty_cycle": r["duty_cycle"],
                    "target_kind": r["target_kind"],
                    **({"target": r["target"]} if r.get("target") else {}),
                    "pins": list(r["pins"]),
                }
                for r in view.shared_root_clocks
            ],
        }
    )
    return snap


def _build_manifest_v12(
    target: StitchedSoc | AnalyzedCrg,
    default_view: _SolvedView,
    mode_views: list[_SolvedView],
) -> dict[str, Any]:
    scope = default_view.scope_name
    cfg = default_view.cfg
    dialects_map: dict[str, Any] = {}
    for d in SDC_DIALECTS:
        modes_paths: dict[str, dict[str, str]] = {
            "default": {
                "core": f"{d}/modes/{scope}_default_core.sdc",
                "standalone": f"{d}/modes/{scope}_default_standalone.sdc",
            }
        }
        for mv in mode_views:
            assert mv.mode_name is not None
            slug = mv.mode_name.lower()
            modes_paths[mv.mode_name] = {
                "core": f"{d}/modes/{scope}_mode_{slug}_core.sdc",
                "standalone": f"{d}/modes/{scope}_mode_{slug}_standalone.sdc",
            }
        dft_paths = {dm: f"{d}/dft_modes/{scope}_dft_{dm}.sdc" for dm in DFT_MODES}
        d_entry: dict[str, Any] = {"modes": modes_paths, "dft_modes": dft_paths}
        if not default_view.soc:
            d_entry["dft_modes_standalone"] = {
                dm: f"{d}/dft_modes/{scope}_dft_{dm}_standalone.sdc" for dm in DFT_MODES
            }
        dialects_map[d] = d_entry

    all_views = [default_view, *mode_views]

    def union_by(attr: str, key: str) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for v in all_views:
            for item in getattr(v, attr):
                k = item[key]
                if k not in merged:
                    merged[k] = {
                        fk: list(fv) if isinstance(fv, list) else fv
                        for fk, fv in item.items()
                    }
                else:
                    cur = merged[k]
                    for fk, fv in item.items():
                        if isinstance(fv, list) and isinstance(cur.get(fk), list):
                            cur[fk] = list(dict.fromkeys([*cur[fk], *fv]))
        return list(merged.values())

    cdc_merged: dict[tuple[str, str, int], bool] = {}
    for v in all_views:
        for item in v.internal_cdc_pairs:
            k = (item["src_port"], item["dst_port"], item["stages"])
            cdc_merged[k] = cdc_merged.get(k, False) or bool(item["has_multibit_bus"])
    merged_cdc_pairs = [
        {"src_port": a, "dst_port": b, "stages": n, "has_multibit_bus": bus}
        for (a, b, n), bus in cdc_merged.items()
    ]

    crg_instances: dict[str, dict[str, Any]] = {}
    for c, hp, _ in default_view.blocks:
        cid = c.spec.config.crg_id
        bcfg = c.spec.config
        all_clks: list[str] = []
        for v in all_views:
            for clk_n in v.inst_clocks.get(cid, []):
                if clk_n not in all_clks:
                    all_clks.append(clk_n)
        drives: list[dict[str, Any]] = []
        if default_view.soc:
            for lk in target.clock_links:
                if lk.src_crg == cid and lk.src_signal != "clk_obs_out":
                    drives.append(
                        {
                            "dst_crg": lk.dst_crg,
                            "src_signal": lk.src_signal,
                            "dst_signal": lk.dst_signal,
                            "is_shared_root": bool(lk.is_shared_root),
                        }
                    )
        crg_instances[cid] = {
            "rel_hier": hp.strip("/"),
            "module_name": bcfg.module_name,
            "crg_role": bcfg.crg_role,
            "subsys_name": bcfg.subsys_name,
            "all_clocks": all_clks,
            "drives_clocks": drives,
        }

    return {
        "schema_version": "1.2",
        "module": scope,
        "hier_scope": "stitched_container" if default_view.soc else "crg_inst",
        "cdc_constraint_mode": cfg.cdc_constraint_mode,
        "cdc_default_max_delay": cfg.cdc_default_max_delay,
        "cdc_sync_margin": cfg.cdc_sync_margin,
        "crg_instances": crg_instances,
        "artifacts": {
            "sdc": {
                "hier_prefix_var": "CRG_HIER_PREFIX",
                "blk_hier_prefix_var": "CRG_BLK_HIER_PREFIX",
                "subst_vars": {
                    "hier_prefix": "_crg_hp",
                    "blk_hier_prefix": "_crg_blk_hp",
                },
                "vc_cdc": f"{scope}_vc_cdc.sdc",
                "dialects": dialects_map,
            }
        },
        "clock_inputs": union_by("clock_inputs", "port"),
        "clock_outputs": default_view.clock_outputs,
        "clken_outputs": default_view.clken_outputs,
        "domain_metadata": union_by("domain_metadata", "name"),
        "hw_req_inputs": union_by("hw_req_inputs", "port"),
        "reset_inputs": default_view.reset_inputs,
        "internal_cdc_pairs": merged_cdc_pairs,
        "default_view": _view_snapshot_dict(default_view),
        "modes": [_view_snapshot_dict(mv) for mv in mode_views],
    }


def _cleanup_stale_sdc_files(out_dir: Path, scope: str) -> None:
    stale_exact = [
        "crg_sdc_utils.tcl",
        "clk_name_map.tcl",
        f"{scope}_cdc_skew.sdc",
        f"{scope}_scan_stuckat.sdc",
        f"{scope}_scan_atspeed.sdc",
        f"{scope}_scan_atspeed_shift.sdc",
    ]
    for name in stale_exact:
        sp = out_dir / name
        if sp.is_file():
            sp.unlink()
    guarded = [
        out_dir / f"{scope}.sdc",
        out_dir / f"{scope}_func.sdc",
        out_dir / f"{scope}_top_integ.tcl",
        *out_dir.glob(f"{scope}_mode_*.sdc"),
    ]
    for p in guarded:
        if p.is_file() and p.read_bytes().startswith(b"# soc_crg "):
            p.unlink()


def _write_static_dialect_sdcs(
    target: StitchedSoc | AnalyzedCrg,
    out_dir: Path,
    *,
    emit_manifest: bool = True,
) -> list[Path]:
    """Solve default + all operating modes once and emit 3 static dialects + 5 DFT modes + Manifest v1.2."""
    from .yaml_io import dump_yaml

    if isinstance(target, StitchedSoc):
        mode_names = list(
            target.mode_map.keys()
            or dict.fromkeys(r.mode.name for c in target.crgs for r in c.resolved_modes)
        )
        mode_args: list[str | ResolvedMode] = list(mode_names)
    else:
        mode_args = list(target.resolved_modes)

    default_view = _solve_view(target, None)
    mode_views = [_solve_view(target, m) for m in mode_args]
    scope = default_view.scope_name
    written: list[Path] = []

    for dialect in SDC_DIALECTS:
        modes_dir = out_dir / dialect / "modes"
        dft_dir = out_dir / dialect / "dft_modes"
        modes_dir.mkdir(parents=True, exist_ok=True)
        dft_dir.mkdir(parents=True, exist_ok=True)

        # Remove stale mode files in this dialect dir
        expected_mode_names: set[str] = set()
        for v in (default_view, *mode_views):
            tag = "default" if v.mode_name is None else f"mode_{v.mode_name.lower()}"
            for kind, renderer in (("core", _render_core_sdc), ("standalone", _render_standalone_sdc)):
                fname = f"{scope}_{tag}_{kind}.sdc"
                expected_mode_names.add(fname)
                p = modes_dir / fname
                write_script(p, renderer(target, v, dialect, fname), dialect=dialect)
                written.append(p)
        for old in modes_dir.glob(f"{scope}_*.sdc"):
            if old.name not in expected_mode_names and old.read_bytes().startswith(b"# soc_crg "):
                old.unlink()

        for dm in DFT_MODES:
            fname = f"{scope}_dft_{dm}.sdc"
            p = dft_dir / fname
            write_script(p, generate_dft_mode_sdc(target, dm, dialect), dialect=dialect)
            written.append(p)
            if not default_view.soc:
                sa_name = f"{scope}_dft_{dm}_standalone.sdc"
                p_sa = dft_dir / sa_name
                write_script(p_sa, generate_dft_mode_sdc(target, dm, dialect, standalone=True), dialect=dialect)
                written.append(p_sa)

    meta = out_dir / f"{scope}_sdc_manifest.yaml"
    if emit_manifest:
        manifest = _build_manifest_v12(target, default_view, mode_views)
        meta.write_text(dump_yaml(manifest), encoding="utf-8")
        written.append(meta)
    else:
        meta.unlink(missing_ok=True)

    return written


def _emit_crg_all_clks_export(
    all_clk_exprs: list[_ClkExpr],
    async_groups: dict[str, list[_ClkExpr]] | None = None,
) -> list[str]:
    """Emit pure static `set CRG_ALL_CLKS [list ...]` and per-domain `CRG_DOM_<group>` exports."""
    if not all_clk_exprs:
        return []
    seen: set[str] = set()
    names: list[str] = []
    for c in all_clk_exprs:
        if c.token not in seen:
            seen.add(c.token)
            names.append(c.token)
    out = [
        "",
        "# Export all CRG-created clock names (for top-level integration / uncertainty scripts)",
        f"set CRG_ALL_CLKS [list {' '.join(names)}]",
    ]
    if async_groups:
        for dom in sorted(async_groups):
            d_seen: set[str] = set()
            d_names: list[str] = []
            for c in async_groups[dom]:
                if c.token not in d_seen:
                    d_seen.add(c.token)
                    d_names.append(c.token)
            if d_names:
                dom_safe = re.sub(r"[^A-Za-z0-9_]", "_", dom)
                out.append(f"set CRG_DOM_{dom_safe} [list {' '.join(d_names)}]")
    return out


def _block_mount_prefix(cfg, hp: str) -> str:
    """Return `block_hier` when `hp` is hierarchical and includes/matches `hier_instance`."""
    if not hp:
        return ""
    bh = cfg.block_hier.strip("/")
    if not bh:
        return ""
    hi = cfg.hier_instance.strip("/")
    if hp == hi or hp == bh or hp.startswith(bh + "/") or hp.endswith("/" + hi):
        return bh
    return ""


# =============================================================================
# Core Block Functional / Operating Mode Body Emitter (Standalone & Full-Chip)
# =============================================================================

@dataclass
class _EmitWave:
    cid: str
    rel_hier: str
    is_first: bool
    is_last: bool
    root_clks: list[str] = field(default_factory=list)
    generated: list[tuple[str, str, str, str, str, int, str, bool]] = field(default_factory=list)
    body_lines: list[str] = field(default_factory=list)


@dataclass
class _BlockEmitState:
    extra_roots: dict[str, str] = field(default_factory=dict)
    root_targets: dict[str, str] = field(default_factory=dict)
    shared_pins: dict[tuple[str, str], list[str]] = field(default_factory=dict)
    shared_pin_owners: dict[tuple[str, str], list[tuple[str, str]]] = field(default_factory=dict)
    ext_pin_owners: dict[str, dict[str, str]] = field(default_factory=dict)
    external_boundary_clocks: list[str] = field(default_factory=list)
    shared_root_records: list[dict[str, Any]] = field(default_factory=list)
    clocks_by_crg: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    waves: list[_EmitWave] = field(default_factory=list)
    portable: bool = False
    generated: list[tuple[str, str, str, str, str, int, str, bool]] = field(default_factory=list)
    lineages: dict[str, list[_SdcLineage]] = field(default_factory=dict)
    async_groups: dict[str, list[_ClkExpr]] = field(default_factory=lambda: defaultdict(list))
    phys_excl_groups: dict[str, list[list[_ClkExpr]]] = field(default_factory=dict)
    mux_branch_clks: dict[str, dict[int, list[_ClkExpr]]] = field(
        default_factory=lambda: defaultdict(lambda: defaultdict(list))
    )
    user_groups: list[tuple[str, str, list[list[_ClkExpr]]]] = field(default_factory=list)
    created_clk_exprs: list[_ClkExpr] = field(default_factory=list)


def _emit_root_source_clock(
    lines: list[str],
    *,
    src_name: str,
    src_type: str,
    source_pin: str,
    cname: str,
    per: float,
    wf: str,
    rel_hier: str,
    rel_block_hier: str,
    always_hier: bool,
    is_multi_inst: bool = False,
) -> tuple[str, str]:
    """Emit pure static `create_clock` for a root source using V2 Source Pin rules.

    Returns `(clk_name, target_pin_expr)`.
    """
    tgt_expr = _resolve_source_target(
        src_name, src_type, source_pin, rel_hier, rel_block_hier, always_hier, is_multi_inst=is_multi_inst
    )
    lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {tgt_expr}")
    return cname, tgt_expr


def _emit_gen_node_for_lineages(
    lines: list[str],
    *,
    crg: AnalyzedCrg,
    cname: str,
    pub_base: str,
    incoming: list[_SdcLineage],
    used: set[str],
    is_inv: bool,
    mode_kind: str,
    eff_div: int,
    src_pin: str,
    tgt_pin: str,
    p_var: str,
    clk_prefix_var: str,
    is_multi_inst: bool,
    st: _BlockEmitState,
    mux_branch_clks: dict[str, dict[int, list[_ClkExpr]]],
    gen_names_override: list[str] | None = None,
) -> list[_SdcLineage]:
    """Emit `create_generated_clock` for all incoming lineages (supporting both static & multi-clock TOP_IN!)."""
    node = crg.clk_nodes_map[cname]
    gen_names = gen_names_override if gen_names_override is not None else _make_gen_clk_names(pub_base, incoming, used, is_inv=is_inv)
    spec = _gen_clk_spec(mode_kind, eff_div)
    out_lins: list[_SdcLineage] = []

    for lin, gname in zip(incoming, gen_names):
        dom = (f"{crg.spec.config.crg_id}__{node.async_group}" if is_multi_inst else node.async_group) if node.async_group else lin.async_group
        if node.cell_type == "SYNC_DIV":
            inst = "u_sync_grp_" + crg.sync_div_by_clk[cname][0].group_name
        else:
            inst = "u_" + cname
        suffix = ""
        if node.cell_type in {"MUX", "GF_MUX"}:
            suffix = f"[{next(reversed(lin.mux_tags.values()))}]"
        internal = _pin_get(p_var, f"u_clk_tree/{inst}/clk_in{suffix}")
        st.generated.append((gname, lin.sdc_clk_name, internal, tgt_pin, spec, eff_div, dom, bool(node.async_group)))
        st.clocks_by_crg[crg.spec.config.crg_id].append(gname)
        gclk_default = f'"${{{clk_prefix_var}}}{gname}"' if clk_prefix_var else gname

        mclk_tok = _clk_expr_of(lin, clk_prefix_var).token
        lines.append(_gen_clk_line(gclk_default, src_pin, mclk_tok, mode_kind, eff_div, tgt_pin))
        cexpr = _ClkExpr(token=gclk_default)
        st.async_groups[dom].append(cexpr)
        st.created_clk_exprs.append(cexpr)
        for (_, mgrp), b_idx in lin.mux_tags.items():
            mux_branch_clks[mgrp][b_idx].append(cexpr)
        out_lins.append(
            _SdcLineage(
                sdc_clk_name=gname,
                root_source=lin.root_source,
                async_group=dom,
                freq_max=lin.freq_max / eff_div,
                mux_tags=dict(lin.mux_tags),
            )
        )

    return out_lins


def _emit_func_or_mode_body(
    crg: AnalyzedCrg,
    *,
    h_var: str,
    p_var: str,
    clk_prefix_var: str,
    always_hier: bool,
    mode_profile: ResolvedMode | None = None,
    external_top_in_lineages: dict[str, list[_SdcLineage]] | None = None,
    external_top_in_pins: dict[str, str] | None = None,
    stitched_top_in_rsts: set[str] | None = None,
    mount_prefix: str = "",
    used_clk_names: set[str] | None = None,
    state: _BlockEmitState | None = None,
    allowed_srcs: set[str] | None = None,
    allowed_nodes: set[str] | None = None,
    emit_prologue: bool = True,
    emit_epilogue: bool = True,
    port_pin_var_in: dict[str, str] | None = None,
    local_lineages_in: dict[str, list[_SdcLineage]] | None = None,
    vc_cdc: bool = False,
    is_stitched_cdc: bool = False,
    target_flow: str | None = None,
    emit_dft_cases: bool = True,
    wave_roots_out: list[str] | None = None,
) -> tuple[list[str], _BlockEmitState]:
    """Emit pure standard SDC body for default Functional STA or a specific Operating Mode.

    Operating Mode SDCs keep the EXACT SAME clock names as functional SDC (MMMC convention).
    """
    cfg = crg.spec.config
    mod = cfg.crg_id
    is_multi_inst = bool(cfg.mount_path) and always_hier
    used = used_clk_names if used_clk_names is not None else set()
    st = state if state is not None else _BlockEmitState()
    ext_map = external_top_in_lineages or {}
    ext_pin_map = external_top_in_pins or {}
    lines: list[str] = []

    if emit_prologue and emit_dft_cases:
        # 1. DFT Case Analysis (Functional Mode)
        lines.append("# 1. DFT Case Analysis (Functional Mode)")
        for dft_sig in (
            cfg.dft_scan_mode,
            cfg.dft_atpg_mode,
            cfg.dft_atspeed_mode,
            cfg.dft_scan_en,
            cfg.dft_cg_en,
            cfg.dft_occ_bypass,
            cfg.dft_pll_bypass,
            cfg.dft_rst_bypass,
        ):
            if vc_cdc:
                lines.append(
                    f'if {{$_hp eq ""}} {{ set_case_analysis 0 [get_ports {dft_sig}] }} else {{ set_case_analysis 0 [get_pins "${{_hp}}{dft_sig}"] }}'
                )
            else:
                lines.append(_case_port_or_pin(0, dft_sig, h_var, p_var, always_hier))

    # 2. Primary, Local PLL & TOP_IN Clocks
    if emit_prologue:
        lines.extend(["", "# 2. Primary, Local PLL & TOP_IN Clocks"])
    port_pin_var = port_pin_var_in if port_pin_var_in is not None else {}
    local_lineages = local_lineages_in if local_lineages_in is not None else {}
    pll_ovr = mode_profile.pll_overrides if mode_profile is not None else {}

    for src in crg.spec.clk_sources:
        if src.src_type == "SCAN":
            continue
        if allowed_srcs is not None and src.name not in allowed_srcs:
            continue
        freq_mhz = pll_ovr.get(src.name, src.freq_mhz_max)
        per = _fmt_period(freq_mhz)
        wf = _fmt_waveform(per, src.duty_cycle)
        dom = f"{mod}__{src.async_group}" if (is_multi_inst and src.src_type != "TOP_IN") else src.async_group

        if src.src_type == "TOP_IN" and always_hier and src.name in ext_map:
            local_lineages[src.name] = list(ext_map[src.name])
            if src.name in ext_pin_map:
                port_pin_var[src.name] = ext_pin_map[src.name]
            if not ext_map[src.name]:
                lines.append(f"# TOP_IN '{src.name}' gated OFF upstream (no clock propagated)")
            else:
                inh_names = ", ".join(l.sdc_clk_name for l in ext_map[src.name])
                lines.append(f"# TOP_IN '{src.name}' inherits upstream/boundary clock(s): {inh_names}")
            continue

        if src.src_type == "TOP_IN" and not always_hier:
            if vc_cdc:
                tgt_expr = _emit_cdc_source_target(
                    lines, f"_src_{mod}__{src.name}", src.name, src.src_type, src.source_pin, mount_prefix,
                    always_hier=False, is_stitched=False, is_multi_inst=False,
                )
            else:
                tgt_expr = _resolve_source_target(src.name, src.src_type, src.source_pin, h_var, mount_prefix, False)
            cname = src.name
            used.add(cname)
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {tgt_expr}")
            port_pin_var[src.name] = tgt_expr
            st.root_targets[cname] = tgt_expr
            st.clocks_by_crg[mod].append(cname)
            if wave_roots_out is not None:
                wave_roots_out.append(cname)
            cexpr = _ClkExpr(token=cname)
            local_lineages[src.name] = [
                _SdcLineage(
                    sdc_clk_name=cname,
                    root_source=src.name,
                    async_group=dom,
                    freq_max=freq_mhz,
                )
            ]
            st.async_groups[dom].append(cexpr)
            st.created_clk_exprs.append(cexpr)
            continue

        # Local root source (OSC / PLL / LOCAL_PLL / PAD / standalone-container TOP_IN)
        cname = src.name if (src.src_type == "TOP_IN" and src.name not in used) else (f"{mod}_{src.name}" if is_multi_inst else src.name)
        if cname in used:
            cname = f"{mod}_{src.name}"
        used.add(cname)
        if vc_cdc:
            fanout = st.shared_pins.get((mod, src.name))
            is_top_primary_port = always_hier and not is_multi_inst and src.source_pin == "" and src.src_type in {"OSC", "PAD"}
            clk_name = cname
            if fanout and not is_top_primary_port and src.source_pin.upper() in {"", "CRG_PIN"}:
                local_pin_expr = f'[get_pins "${{_cdc_hp_{mod}}}{src.name}"]'
                pins = [f"${{_cdc_hp_{mod}}}{src.name}", *fanout]
                targets = " ".join(f'"{pin}"' for pin in dict.fromkeys(pins))
                clk_tgt_expr = f"[get_pins [list {targets}]]"
                lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {clk_tgt_expr}")
                st.root_targets[cname] = clk_tgt_expr
                tgt_expr = local_pin_expr
            else:
                tgt_expr = _emit_cdc_source_target(
                    lines, f"_src_{mod}__{src.name}", src.name, src.src_type, src.source_pin, mount_prefix,
                    always_hier=always_hier, is_stitched=is_stitched_cdc, is_multi_inst=is_multi_inst,
                )
                lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {tgt_expr}")
                st.root_targets[cname] = tgt_expr
        else:
            clk_name, tgt_expr = _emit_root_source_clock(
                lines,
                src_name=src.name,
                src_type=src.src_type,
                source_pin=src.source_pin,
                cname=cname,
                per=per,
                wf=wf,
                rel_hier=h_var,
                rel_block_hier=mount_prefix,
                always_hier=always_hier,
                is_multi_inst=is_multi_inst,
            )
            fanout = st.shared_pins.get((mod, src.name))
            is_multi_pin_shared = bool(
                fanout and tgt_expr.startswith("[get_pins ") and src.source_pin.upper() in {"", "CRG_PIN"}
            )
            if fanout:
                owner_pin = "/".join(filter(None, [h_var, src.name]))
                pin_owners = [(mod, owner_pin), *st.shared_pin_owners.get((mod, src.name), [])]
                dedup_pins: list[dict[str, str]] = []
                seen_rp: set[str] = set()
                for p_cid, p_rel in pin_owners:
                    if p_rel not in seen_rp:
                        seen_rp.add(p_rel)
                        dedup_pins.append({"crg_id": p_cid, "rel_pin": p_rel})
                if is_multi_pin_shared:
                    pins = [owner_pin, *fanout]
                    targets = " ".join(f'"{pin}"' for pin in dict.fromkeys(pins))
                    lines[-1] = lines[-1].replace(tgt_expr, f"[get_pins [list {targets}]]")
                    st.root_targets[cname] = f"[get_pins [list {targets}]]"
                    st.shared_root_records.append(
                        {
                            "clock": cname,
                            "owner_crg": mod,
                            "period_ns": per,
                            "duty_cycle": round(src.duty_cycle, 4),
                            "target_kind": "crg_pins",
                            "pins": dedup_pins,
                        }
                    )
                else:
                    st.root_targets[cname] = tgt_expr
                    if tgt_expr.startswith("[get_ports "):
                        t_kind = "port"
                        t_val = tgt_expr[len("[get_ports "):-1].strip().strip('"')
                    else:
                        t_kind = "macro_pin"
                        t_val = tgt_expr[len("[get_pins "):-1].strip().strip('"')
                    st.shared_root_records.append(
                        {
                            "clock": cname,
                            "owner_crg": mod,
                            "period_ns": per,
                            "duty_cycle": round(src.duty_cycle, 4),
                            "target_kind": t_kind,
                            "target": t_val,
                            "pins": dedup_pins,
                        }
                    )
            else:
                st.root_targets[cname] = tgt_expr
                st.clocks_by_crg[mod].append(clk_name)
                if wave_roots_out is not None:
                    wave_roots_out.append(clk_name)
        port_pin_var[src.name] = tgt_expr
        cexpr = _ClkExpr(token=clk_name)
        local_lineages[src.name] = [
            _SdcLineage(
                sdc_clk_name=clk_name,
                root_source=cname,
                async_group=dom,
                freq_max=freq_mhz,
            )
        ]
        st.async_groups[dom].append(cexpr)
        st.created_clk_exprs.append(cexpr)

    # 3. MUX Case Analysis, Generated Clocks & Operating Mode Gates
    if emit_prologue:
        lines.extend(["", "# 3. MUX Case Analysis, Generated Clocks & Operating Mode Gates"])
    mux_branch_clks = st.mux_branch_clks
    clken_notes: list[str] = []
    mode_mux_locks = mode_profile.mux_locks if mode_profile is not None else {}
    mode_div_ovr = mode_profile.div_overrides if mode_profile is not None else {}
    mode_off = set(mode_profile.gated_off) if mode_profile is not None else set()

    for cname in crg.clk_topo_order:
        if allowed_nodes is not None and cname not in allowed_nodes:
            continue
        node = crg.clk_nodes_map[cname]
        pub = _pub_name(crg, cname)

        if node.cell_type in {"MUX", "GF_MUX"}:
            n_p = len(node.parents)
            if cname in mode_mux_locks:
                sel_idx = mode_mux_locks[cname][0]
                mux_mode = "LOCK"
                active_idxs = [sel_idx]
                excl_idxs = [i for i in range(n_p) if i != sel_idx]
            else:
                mux_mode, active_idxs, excl_idxs = _resolve_mux_sta_policy(crg, node, local_lineages)

            if mux_mode == "LOCK":
                sel_idx = active_idxs[0]
                lines.append(f"# MUX '{cname}' locked -> sel={sel_idx} ({node.parents[sel_idx]})")
                for bi in range(n_p):
                    v = 1 if bi == sel_idx else 0
                    if bi or node.cell_type == "GF_MUX":
                        lines.append(f"set_case_analysis {v} {_pin_get(p_var, f'u_clk_tree/u_{cname}/sel_1hot[{bi}]')}")
                    if v == 0 and node.cell_type == "GF_MUX":
                        lines.append(
                            f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en')}"
                        )
            elif mux_mode == "SUBSET":
                lines.append(
                    f"# MUX '{cname}' subset active={','.join(node.parents[i] for i in active_idxs)}"
                )
                for bi in excl_idxs:
                    if bi or node.cell_type == "GF_MUX":
                        lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_{cname}/sel_1hot[{bi}]')}")
                    if node.cell_type == "GF_MUX":
                        lines.append(
                            f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en')}"
                        )

            for bi in excl_idxs:
                if stop := _sense_stop_cmd(cfg, target_flow):
                    lines.append(f"{stop} {_pin_get(p_var, _mux_stop(node, bi))}")
            mgrp = f"grp_mux_{mod}_{cname}" if always_hier else f"grp_mux_{cname}"
            incoming: list[_SdcLineage] = []
            seen: set[str] = set()
            if mux_mode == "LOCK":
                for b_idx in active_idxs:
                    p = node.parents[b_idx]
                    for lin in local_lineages.get(p, []):
                        if lin.sdc_clk_name in seen:
                            continue
                        seen.add(lin.sdc_clk_name)
                        incoming.append(
                            _SdcLineage(
                                sdc_clk_name=lin.sdc_clk_name,
                                root_source=lin.root_source,
                                async_group=lin.async_group,
                                freq_max=lin.freq_max,
                                mux_tags=dict(lin.mux_tags),
                            )
                        )
            else:
                mux_base = f"{mod}_{pub}_mux" if is_multi_inst else f"{pub}_mux"
                tgt_pin = _pin_get(p_var, _node_out_pin_rel(crg, cname))
                branches: list[tuple[str, list[_SdcLineage]]] = []
                flat_branch_lins: list[_SdcLineage] = []
                for b_idx in active_idxs:
                    p = node.parents[b_idx]
                    branch_lins: list[_SdcLineage] = []
                    for lin in local_lineages.get(p, []):
                        if lin.sdc_clk_name in seen:
                            continue
                        seen.add(lin.sdc_clk_name)
                        new_tags = dict(lin.mux_tags)
                        # Tag ONLY post-MUX generated clocks on MUX output (never pre-MUX root clocks!)
                        new_tags[(mod, mgrp)] = b_idx
                        bl = _SdcLineage(
                            sdc_clk_name=lin.sdc_clk_name,
                            root_source=lin.root_source,
                            async_group=lin.async_group,
                            freq_max=lin.freq_max,
                            mux_tags=new_tags,
                        )
                        branch_lins.append(bl)
                        flat_branch_lins.append(bl)
                    if branch_lins:
                        branches.append((p, branch_lins))
                if not flat_branch_lins:
                    lines.append(f"# Skipped generated clock for '{cname}' (upstream clock gated OFF)")
                    local_lineages[cname] = []
                    continue
                all_mux_names = _make_gen_clk_names(mux_base, flat_branch_lins, used, is_inv=False)
                name_off = 0
                for p, branch_lins in branches:
                    b_names = all_mux_names[name_off : name_off + len(branch_lins)]
                    name_off += len(branch_lins)
                    out_lins = _emit_gen_node_for_lineages(
                        lines,
                        crg=crg,
                        cname=cname,
                        pub_base=mux_base,
                        incoming=branch_lins,
                        used=used,
                        is_inv=False,
                        mode_kind="comb",
                        eff_div=1,
                        src_pin=_src_pin_expr(crg, p, p_var, port_pin_var),
                        tgt_pin=tgt_pin, p_var=p_var,
                        clk_prefix_var=clk_prefix_var,
                        is_multi_inst=is_multi_inst,
                        st=st,
                        mux_branch_clks=mux_branch_clks,
                        gen_names_override=b_names,
                    )
                    incoming.extend(out_lins)
            local_lineages[cname] = incoming
            continue

        incoming = []
        for p in node.parents:
            incoming.extend(local_lineages.get(p, []))

        if node.cell_type == "CLKEN":
            if st.portable:
                off = mode_profile is not None and (pub in mode_off or cname in mode_off)
                if not incoming or off:
                    if incoming and node.icg_sw_ctrl:
                        pins = ["sw_en", "clken_out"]
                        if node.hw_cg:
                            pins.append("hw_req")
                        for pin in pins:
                            obj = _pin_get(p_var, f"u_clk_tree/u_{cname}/{pin}")
                            lines.append(f"set_case_analysis 0 {obj}")
                    local_lineages[cname] = []
                    continue
            if mode_profile is not None:
                eff_div = mode_div_ovr.get(cname, node.div_default)
            else:
                eff_div = node.div_min if node.sw_ctrl else node.div_default
            local_lineages[cname] = list(incoming)
            if st.portable and eff_div <= 1:
                continue
            hold = eff_div - 1 if st.portable else max(1, eff_div - 1)
            clken_pin = _pin_get(p_var, f"u_clk_tree/u_{cname}/clken_out")
            clken_notes.append(
                f"# CLKEN '{pub}' (ratio=/{eff_div}, NOT a generated clock): apply on consumer FFs:\n"
                f"#   set_multicycle_path {eff_div} -setup -from $regs -to $regs\n"
                f"#   set_multicycle_path {hold} -hold  -from $regs -to $regs\n"
                f"#   set_multicycle_path 1 -setup -through {clken_pin} -to $regs\n"
                f"#   set_multicycle_path 0 -hold  -through {clken_pin} -to $regs"
            )
            continue

        if node.cell_type in {"DIV", "SYNC_DIV"}:
            if not incoming:
                lines.append(f"# Skipped generated clock for '{cname}' (upstream clock gated OFF)")
                local_lineages[cname] = []
                continue

            if mode_profile is not None and (pub in mode_off or cname in mode_off) and cname in crg.sync_div_by_clk:
                grp, ch_idx = crg.sync_div_by_clk[cname]
                if stop := _sense_stop_cmd(cfg, target_flow):
                    lines.append(f"{stop} {_pin_get(p_var, _sync_stop(grp, ch_idx))}")
                lines.append(f"# Mode '{mode_profile.mode.name}' gates OFF SYNC_DIV '{pub}'")
                if cname in crg.clk_anchor_inst:
                    lines.append(
                        f"set_case_analysis 0 {_pin_get(p_var, f'{crg.clk_anchor_inst[cname]}/clk_in')}"
                    )
                else:
                    lines.append(
                        f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_sync_grp_{grp.group_name}/clk_out[{ch_idx}]')}"
                    )
                if node.icg_sw_ctrl:
                    lines.append(
                        f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_sync_grp_{grp.group_name}/sw_clk_en[{ch_idx}]')}"
                    )
                if node.hw_cg:
                    lines.append(
                        f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_sync_grp_{grp.group_name}/hw_clk_req[{ch_idx}]')}"
                    )
                local_lineages[cname] = []
                continue

            if mode_profile is not None:
                eff_div = mode_div_ovr.get(cname, node.div_default)
            else:
                eff_div = node.div_min if node.sw_ctrl else node.div_default

            for value, pin in _div_cases(crg, cname, eff_div):
                lines.append(f"set_case_analysis {value} {_pin_get(p_var, pin)}")
            mode_kind = _divider_kind(node, eff_div)
            pub_base = f"{mod}_{pub}" if is_multi_inst else pub
            src_pin = _src_pin_expr(crg, node.parents[0], p_var, port_pin_var)
            tgt_pin = _pin_get(p_var, _node_out_pin_rel(crg, cname))
            local_lineages[cname] = _emit_gen_node_for_lineages(
                lines,
                crg=crg,
                cname=cname,
                pub_base=pub_base,
                incoming=incoming,
                used=used,
                is_inv=False,
                mode_kind=mode_kind,
                eff_div=eff_div,
                src_pin=src_pin,
                tgt_pin=tgt_pin, p_var=p_var,
                clk_prefix_var=clk_prefix_var,
                is_multi_inst=is_multi_inst,
                st=st,
                mux_branch_clks=mux_branch_clks,
            )
            continue

        if node.cell_type == "INV":
            if not incoming:
                lines.append(f"# Skipped generated clock for '{cname}' (upstream clock gated OFF)")
                local_lineages[cname] = []
                continue
            pub_base = f"{mod}_{pub}" if is_multi_inst else pub
            src_pin = _src_pin_expr(crg, node.parents[0], p_var, port_pin_var)
            tgt_pin = _pin_get(p_var, _node_out_pin_rel(crg, cname))
            local_lineages[cname] = _emit_gen_node_for_lineages(
                lines,
                crg=crg,
                cname=cname,
                pub_base=pub_base,
                incoming=incoming,
                used=used,
                is_inv=True,
                mode_kind="inv",
                eff_div=1,
                src_pin=src_pin,
                tgt_pin=tgt_pin, p_var=p_var,
                clk_prefix_var=clk_prefix_var,
                is_multi_inst=is_multi_inst,
                st=st,
                mux_branch_clks=mux_branch_clks,
            )
            continue

        # BUF / ICG / OCC pass-through
        if not incoming:
            local_lineages[cname] = []
            continue

        if mode_profile is not None and node.cell_type == "ICG" and (pub in mode_off or cname in mode_off):
            if node.sw_ctrl or node.icg_sw_ctrl:
                lines.append(f"# Mode '{mode_profile.mode.name}' gates OFF '{pub}'")
                icg_en_rel = (
                    f"u_clk_tree/u_{cname}/en"
                    if cname in crg.cbc_by_clk
                    else f"u_clk_tree/u_{cname}/u_icg/en"
                )
                lines.append(f"set_case_analysis 0 {_pin_get(p_var, icg_en_rel)}")
                if stop := _sense_stop_cmd(cfg, target_flow):
                    lines.append(f"{stop} {_pin_get(p_var, icg_en_rel[:-2] + 'clk_in')}")
            local_lineages[cname] = []
            continue

        out_lins: list[_SdcLineage] = []
        for lin in incoming:
            dom = (f"{mod}__{node.async_group}" if is_multi_inst else node.async_group) if node.async_group else lin.async_group
            out_lins.append(
                _SdcLineage(
                    sdc_clk_name=lin.sdc_clk_name,
                    root_source=lin.root_source,
                    async_group=dom,
                    freq_max=lin.freq_max,
                    mux_tags=dict(lin.mux_tags),
                )
            )
        local_lineages[cname] = out_lins

    if emit_epilogue:
        # Record physically-exclusive post-MUX branch groups after all waves accumulate
        for mgrp, bmap in st.mux_branch_clks.items():
            st.phys_excl_groups[mgrp] = [bmap[k] for k in sorted(bmap)]
        # Record explicit [CLOCK_GROUPS] user rules
        rel_map = {
            "ASYNC": "-asynchronous",
            "PHYSICAL_EXCL": "-physically_exclusive",
            "PHYS_EXCL": "-physically_exclusive",
            "LOGICAL_EXCL": "-logically_exclusive",
            "LOG_EXCL": "-logically_exclusive",
        }
        for rule in crg.spec.clock_groups:
            rel_flag = rel_map.get(rule.relation, "-asynchronous")
            resolved_grps: list[list[_ClkExpr]] = []
            for grp in rule.groups:
                toks: list[_ClkExpr] = []
                seen_t: set[str] = set()
                for item in grp:
                    for lin in local_lineages.get(item, []):
                        ce = _clk_expr_of(lin, clk_prefix_var)
                        if ce.token not in seen_t:
                            seen_t.add(ce.token)
                            toks.append(ce)
                if toks:
                    resolved_grps.append(toks)
            if len(resolved_grps) >= 2:
                ug_name = f"{mod}_{rule.group_name}" if always_hier else rule.group_name
                st.user_groups.append((ug_name, rel_flag, resolved_grps))

        # 4. Async Resets, PLL Lock, Clock Obs Cutoff & Internal CDC/MCP Exceptions
        lines.extend(["", "# 4. Async Resets, PLL Lock, Clock Obs Cutoff & Internal CDC/MCP Exceptions"])
        stitched_rst_set = stitched_top_in_rsts or set()
        for rsrc in crg.spec.rst_sources:
            if always_hier and rsrc.src_type == "TOP_IN" and rsrc.name in stitched_rst_set:
                continue
            if not st.portable and not vc_cdc:
                lines.append(_false_path_port_or_pin(rsrc.name, h_var, p_var, always_hier))
        for pll in crg.locked_plls:
            if not st.portable and not vc_cdc:
                lines.append(_false_path_port_or_pin(f"{pll.name}_lock", h_var, p_var, always_hier))
        if cfg.rst_mask_mode == "DEBUG_GATED" and crg.rst_mask_sources:
            if not st.portable and not vc_cdc:
                lines.append(_false_path_port_or_pin("lcs_debug_en", h_var, p_var, always_hier))
        if cfg.enable_clk_obs and crg.clk_obs_sources:
            obs_sel_w = max(1, (len(crg.clk_obs_sources) - 1).bit_length())
            for bi in range(obs_sel_w):
                lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_clk_obs/obs_sel[{bi}]')}")
            lines.append(f"set_case_analysis 0 {_pin_get(p_var, 'u_clk_tree/u_clk_obs/u_obs_in_icg/en')}")
            if stop := _sense_stop_cmd(cfg, target_flow):
                lines.append(f"{stop} {_pin_get(p_var, 'u_clk_tree/u_clk_obs/u_obs_in_icg/clk_in')}")
            if not vc_cdc:
                lines.append(f"set_false_path -through {_pin_get(p_var, 'u_clk_tree/u_clk_obs/clk_obs_out')}")
        lines.extend(clken_notes)
        if not vc_cdc:
            lines.extend(_emit_reset_exceptions(crg, p_var))
            if not st.portable:
                lines.extend(_emit_cbc_release_mcp_comments(crg, p_var, local_lineages))
                lines.extend(_emit_half_cycle_div_review_comments(crg, p_var, local_lineages))
                lines.extend(_emit_hier_anchor_waiver_comments(crg, p_var))
    else:
        lines.extend(clken_notes)

    st.lineages.update(local_lineages)
    return lines, st


# =============================================================================
# 1. Per-Block Functional & Independent MMMC Operating Mode SDCs
# =============================================================================

def _block_header(
    crg: AnalyzedCrg,
    fname: str,
    scope: str,
) -> list[str]:
    cfg = crg.spec.config
    return [
        "#==============================================================================",
        f"# File   : {fname}",
        f"# Module : {cfg.module_name} ({cfg.crg_role} / {cfg.subsys_name}) — {scope}",
        "# Format : SDC 2.2 (Track A Container SDC, MMMC-stateless)",
        f"# Usage  : read_sdc [file join $CRG_SDC_DIR {fname}]",
        "# Innovus before v21.x may include clock latency in CDC delays.",
        "# Use v21.x+ or --strict-async-groups with physical routing constraints.",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]


def _reset_boundary(
    crgs: list[tuple[AnalyzedCrg, str]],
    soc: StitchedSoc | None = None,
    *,
    vc_cdc: bool = False,
    dialect: SdcDialect | None = None,
) -> list[str]:
    """Use one virtual reference for asynchronous inputs at either scope."""
    internal = {(link.dst_crg, link.dst_signal) for link in soc.reset_links
                if not link.is_shared_root} if soc else set()
    targets: list[str] = []
    cdc_names: list[str] = []
    for crg, hp in crgs:
        for src in crg.spec.rst_sources:
            if (crg.spec.config.crg_id, src.name) in internal:
                continue
            if vc_cdc and not soc:
                cdc_names.append(src.name)
            elif not hp or (soc and (crg.spec.config.crg_role == "TOP" or src.src_type == "POR")):
                targets.append(f"[get_ports {src.name}]")
                cdc_names.append(src.name)
    if soc:
        for ep in soc.external_rst_ins:
            if ep.up_sig == ep.dst_signal or vc_cdc:
                targets.append(f"[get_ports {ep.dst_signal}]")
                cdc_names.append(ep.dst_signal)
    if vc_cdc:
        if not cdc_names:
            return []
    elif not targets:
        return []
    if vc_cdc:
        others = "[remove_from_collection [all_clocks] [get_clocks vclk_async_rst]]"
    elif dialect is not None:
        others = _DIALECT_SPEC[dialect]["vclk_others"]
    else:
        cfg = soc.crg_by_mod[soc.entry_crg_id].spec.config if soc else crgs[0][0].spec.config
        others = (
            _DIALECT_SPEC["vivado"]["vclk_others"]
            if cfg.cdc_target_flow == "fpga"
            else _DIALECT_SPEC["cadence"]["vclk_others"]
        )
    if vc_cdc:
        if soc:
            delay_lines = [
                f'if {{$_cdc_outer eq ""}} {{ set _crg_rp [get_ports -quiet {sig}] }} else {{ set _crg_rp [get_pins -quiet "${{_cdc_outer}}{sig}"] }}'
                f"; if {{[sizeof_collection $_crg_rp] > 0}} {{ set_input_delay 0 -clock vclk_async_rst $_crg_rp }}"
                for sig in dict.fromkeys(cdc_names)
            ]
        else:
            cid = crgs[0][0].spec.config.crg_id
            delay_lines = [
                f"set _hp $_cdc_hp_{cid}",
                *[
                    f'if {{$_hp eq ""}} {{ set _crg_rp [get_ports -quiet {sig}] }} else {{ set _crg_rp [get_pins -quiet "${{_hp}}{sig}"] }}'
                    f"; if {{[sizeof_collection $_crg_rp] > 0}} {{ set_input_delay 0 -clock vclk_async_rst $_crg_rp }}"
                    for sig in dict.fromkeys(cdc_names)
                ],
            ]
    else:
        delay_lines = [f"set_input_delay 0 -clock vclk_async_rst {pin}" for pin in dict.fromkeys(targets)]
    return ["create_clock -name vclk_async_rst -period 100 -waveform {0 50}",
            *delay_lines,
            f"set_clock_groups -name grp_async_rst -asynchronous -group [get_clocks vclk_async_rst] -group {others}"]


def _soc_blocks(soc: StitchedSoc) -> list[tuple[AnalyzedCrg, str]]:
    return [(c, soc.rel_hier_by_crg.get(c.spec.config.crg_id, c.spec.config.hier_instance).strip("/"))
            for c in soc.crgs]


def generate_func_sdc(
    crg: AnalyzedCrg,
    hier_prefix: str = "",
    *,
    vc_cdc: bool = False,
    dialect: SdcDialect = "cadence",
) -> str:
    cfg = crg.spec.config
    if not vc_cdc:
        view = _solve_view(crg, None)
        return _render_standalone_sdc(crg, view, dialect, f"{cfg.module_name}_default_standalone.sdc")
    fname = f"{cfg.module_name}_vc_cdc.sdc"
    hp = hier_prefix.strip("/")
    p_str = "${_hp}"
    always_hier = bool(hp)
    lines = _block_header(crg, fname, "Structural CDC")
    lines.extend(_emit_cdc_hier_prologue([(cfg.crg_id, hp)], is_stitched=False))
    lines.append(f"set _hp $_cdc_hp_{cfg.crg_id}")
    body, st = _emit_func_or_mode_body(
        crg,
        h_var=hp,
        p_var=p_str,
        clk_prefix_var="",
        always_hier=always_hier,
        mount_prefix=_block_mount_prefix(cfg, hp),
        mode_profile=None,
        vc_cdc=True,
        is_stitched_cdc=False,
    )
    lines.extend(body)
    grp_lines = _emit_clock_groups_section(
        st.async_groups,
        st.phys_excl_groups,
        st.user_groups,
        f"grp_async_{cfg.module_name}",
        blocks=[(crg, hp, st.lineages)],
        vc_cdc=True,
    )
    if grp_lines:
        lines.extend(["", "# 5. Clock Groups"])
        lines.extend(grp_lines)
    lines.extend(_reset_boundary([(crg, hp)], vc_cdc=True))
    lines.extend(_emit_crg_all_clks_export(st.created_clk_exprs, st.async_groups))
    lines.append("")
    return "\n".join(lines)


# =============================================================================
# 3. Full-Chip / Partial-Scope Stitched SDCs (Static Container SDCs)
# =============================================================================

def _full_soc_header(
    soc: StitchedSoc,
    fname: str,
    scope: str,
) -> list[str]:
    inst_names = ", ".join(c.spec.config.crg_id for c in soc.crgs)
    scope_kind = "Partial-Scope" if soc.is_partial else "Full-Chip"
    return [
        "#==============================================================================",
        f"# File   : {fname}",
        f"# Scope  : {scope_kind} {scope} ({len(soc.crgs)} CRG instance(s), scope={soc.scope_name})",
        f"# Blocks : {inst_names}",
        "# Format : SDC 2.2 (Track A Container SDC, MMMC-stateless)",
        f"# Usage  : read_sdc [file join $CRG_SDC_DIR {fname}]",
        "# Innovus before v21.x may include clock latency in CDC delays.",
        "# Use v21.x+ or --strict-async-groups with physical routing constraints.",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]


def _emit_shared_external_clocks(
    soc: StitchedSoc,
    lines: list[str],
    used_names: set[str],
    st: _BlockEmitState,
    *,
    vc_cdc: bool = False,
) -> tuple[dict[str, dict[str, list[_SdcLineage]]], dict[str, dict[str, str]]]:
    """For partial stitches, merge shared external TOP_IN clocks into single create_clock statements."""
    ext_lin: dict[str, dict[str, list[_SdcLineage]]] = defaultdict(dict)
    ext_pin: dict[str, dict[str, str]] = defaultdict(dict)
    if not soc.is_partial or not soc.external_clk_ins:
        return ext_lin, ext_pin

    groups: dict[tuple[str, str], list] = defaultdict(list)
    for ep in soc.external_clk_ins:
        groups[(ep.from_crg or "", ep.up_sig)].append(ep)

    lines.append("#------------------------------------------------------------------------------")
    lines.append("# Shared External Boundary TOP_IN Clocks (Partial Stitch)")
    lines.append("#------------------------------------------------------------------------------")
    for (from_crg, up_sig), eps in groups.items():
        rep = eps[0]
        cname = up_sig if up_sig not in used_names else f"ext_{from_crg}_{up_sig}".strip("_")
        while cname in used_names:
            cname = f"ext_{cname}"
        used_names.add(cname)

        port_names: list[str] = []
        seen_ports: set[str] = set()
        port_eps: list[tuple[object, str]] = []
        pin_paths: list[str] = []
        seen_pins: set[str] = set()
        for ep in eps:
            dst_c = soc.crg_by_mod[ep.dst_crg]
            src_obj = dst_c.clk_sources_map.get(ep.dst_signal)
            sp = src_obj.source_pin.strip() if src_obj else ""
            st_type = src_obj.src_type if src_obj else "TOP_IN"
            rel_h = soc.rel_hier_by_crg.get(ep.dst_crg, "")
            rel_bh = soc.rel_block_hier_by_crg.get(ep.dst_crg, soc.mount_prefix_by_crg.get(ep.dst_crg, ""))
            if vc_cdc:
                if sp.upper() in {"", "CRG_PIN"} and st_type in {"TOP_IN", "PLL", "LOCAL_PLL"}:
                    pp = f"${{_cdc_hp_{ep.dst_crg}}}{ep.dst_signal}"
                    t = f'[get_pins "{pp}"]'
                    ext_pin[ep.dst_crg][ep.dst_signal] = t
                    if pp not in seen_pins:
                        seen_pins.add(pp)
                        pin_paths.append(pp)
                    continue
                if sp and "/" in sp:
                    bh = rel_bh.strip("/")
                    full_pin = f"{bh}/{sp}" if bh else sp
                    pp = f"${{_cdc_outer}}{full_pin}"
                    t = f'[get_pins "{pp}"]'
                    ext_pin[ep.dst_crg][ep.dst_signal] = t
                    if pp not in seen_pins:
                        seen_pins.add(pp)
                        pin_paths.append(pp)
                    continue
                pn = sp if (sp and "/" not in sp and sp.upper() != "CRG_PIN") else ep.dst_signal
                if pn not in seen_ports:
                    seen_ports.add(pn)
                    port_names.append(pn)
                port_eps.append((ep, pn))
                continue
            t = _resolve_source_target(ep.dst_signal, st_type, sp, rel_h, rel_bh, True)
            ext_pin[ep.dst_crg][ep.dst_signal] = t
            if t.startswith("[get_ports ") and t.endswith("]"):
                pn = t[len("[get_ports "):-1].strip()
                if pn not in seen_ports:
                    seen_ports.add(pn)
                    port_names.append(pn)
            elif t.startswith("[get_pins ") and t.endswith("]"):
                pp = t[len("[get_pins "):-1].strip().strip('"')
                st.ext_pin_owners.setdefault(cname, {})[pp] = ep.dst_crg
                if pp not in seen_pins:
                    seen_pins.add(pp)
                    pin_paths.append(pp)

        port_names.sort()
        pin_paths.sort()
        per = _fmt_period(rep.freq_mhz_max)
        rep_src = soc.crg_by_mod[rep.dst_crg].clk_sources_map.get(rep.dst_signal)
        rep_duty = rep_src.duty_cycle if rep_src is not None else 50.0
        wf = _fmt_waveform(per, rep_duty)
        if vc_cdc and port_names:
            port_var_by_name: dict[str, str] = {}
            if len(port_names) == 1:
                p_expr = _emit_cdc_port_or_pin_var(lines, f"_src_ext__{cname}", "$_cdc_outer", port_names[0])
                port_var_by_name[port_names[0]] = p_expr
            else:
                for pn in port_names:
                    port_var_by_name[pn] = _emit_cdc_port_or_pin_var(lines, f"_src_ext__{cname}__{pn}", "$_cdc_outer", pn)
                p_list = " ".join(port_names)
                q_list = " ".join(f'"${{_cdc_outer}}{pn}"' for pn in port_names)
                lines.append(
                    f'if {{$_cdc_outer eq ""}} {{ set _src_ext__{cname} [get_ports [list {p_list}]] }} '
                    f'else {{ set _src_ext__{cname} [get_pins [list {q_list}]] }}'
                )
                p_expr = f"$_src_ext__{cname}"
            for ep_p, pn in port_eps:
                ext_pin[ep_p.dst_crg][ep_p.dst_signal] = port_var_by_name[pn]
        if port_names and not pin_paths:
            if vc_cdc:
                tgt_expr = p_expr
            else:
                tgt_expr = f"[get_ports {port_names[0]}]" if len(port_names) == 1 else f"[get_ports [list {' '.join(port_names)}]]"
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {tgt_expr}")
        elif pin_paths and not port_names:
            if len(pin_paths) == 1:
                tgt_expr = f'[get_pins "{pin_paths[0]}"]'
            else:
                quoted_pins = " ".join(f'"{p}"' for p in pin_paths)
                tgt_expr = f"[get_pins [list {quoted_pins}]]"
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {tgt_expr}")
        else:
            if not vc_cdc:
                p_expr = f"[get_ports {port_names[0]}]" if len(port_names) == 1 else f"[get_ports [list {' '.join(port_names)}]]"
            if len(pin_paths) == 1:
                q_expr = f'[get_pins "{pin_paths[0]}"]'
            else:
                quoted_pins = " ".join(f'"{p}"' for p in pin_paths)
                q_expr = f"[get_pins [list {quoted_pins}]]"
            tgt_expr = p_expr
            st.extra_roots[cname] = q_expr
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} [add_to_collection {p_expr} {q_expr}]")

        st.root_targets[cname] = tgt_expr
        st.external_boundary_clocks.append(cname)
        dom = rep.async_group or f"grp_{up_sig}"
        cexpr = _ClkExpr(token=cname)
        st.async_groups[dom].append(cexpr)
        st.created_clk_exprs.append(cexpr)

        lin = _SdcLineage(
            sdc_clk_name=cname,
            root_source=cname,
            async_group=dom,
            freq_max=rep.freq_mhz_max,
        )
        for ep in eps:
            ext_lin[ep.dst_crg][ep.dst_signal] = [lin]

    lines.append("")
    return ext_lin, ext_pin


def _build_ext_links_for_crg(
    soc: StitchedSoc,
    dst_cid: str,
    all_lineages_by_crg: dict[str, dict[str, list[_SdcLineage]]],
    shared_ext_lin: dict[str, dict[str, list[_SdcLineage]]] | None = None,
) -> dict[str, list[_SdcLineage]]:
    ext: dict[str, list[_SdcLineage]] = {}
    if shared_ext_lin and dst_cid in shared_ext_lin:
        ext.update(shared_ext_lin[dst_cid])
    for lk in soc.clock_links:
        if lk.dst_crg != dst_cid:
            continue
        if lk.src_signal == "clk_obs_out":
            ext[lk.dst_signal] = []
            continue
        src_map = all_lineages_by_crg.get(lk.src_crg, {})
        if lk.src_signal in src_map:
            ext[lk.dst_signal] = list(src_map[lk.src_signal])
    return ext


def _generate_full_soc_func_or_mode(
    soc: StitchedSoc, mode_name: str | None = None, *, vc_cdc: bool = False,
    lineages_out: dict[str, dict[str, list[_SdcLineage]]] | None = None,
    capture_state: _BlockEmitState | None = None,
    stop_sentinel: bool = False,
) -> str:
    pfx = soc.scope_name
    if vc_cdc:
        fname = f"{pfx}_vc_cdc.sdc"
        scope = "VC SpyGlass CDC"
    elif mode_name is None:
        fname = f"{pfx}_func.sdc"
        scope = "Functional Multi-Clock STA"
    else:
        fname = f"{pfx}_mode_{mode_name.lower()}.sdc"
        active_crgs = []
        for c in soc.crgs:
            cid = c.spec.config.crg_id
            rm = (
                soc.mode_map.get(mode_name, {}).get(cid)
                if soc.mode_map
                else next((r for r in c.resolved_modes if r.mode.name == mode_name), None)
            )
            if rm is not None:
                active_crgs.append(f"{cid}({rm.mode.name}:{rm.mode.voltage_mv}mV)")
        scope = f"Operating Mode '{mode_name}' STA | Active: {', '.join(active_crgs)}"

    lines = _full_soc_header(soc, fname, scope)
    used_names: set[str] = set()
    st = capture_state or _BlockEmitState()
    hierarchy = {c.spec.config.crg_id: hp for c,hp in _soc_blocks(soc)}
    if vc_cdc:
        lines.extend(_emit_cdc_hier_prologue([(c.spec.config.crg_id, hierarchy[c.spec.config.crg_id]) for c in soc.crgs], is_stitched=True))
    for link in soc.clock_links:
        if link.is_shared_root:
            pin = (
                f"${{_cdc_hp_{link.dst_crg}}}{link.dst_signal}"
                if vc_cdc
                else "/".join(filter(None, [hierarchy[link.dst_crg], link.dst_signal]))
            )
            st.shared_pins.setdefault((link.src_crg, link.src_signal), []).append(pin)
            if not vc_cdc:
                st.shared_pin_owners.setdefault((link.src_crg, link.src_signal), []).append((link.dst_crg, pin))
    shared_ext_lin, shared_ext_pin = _emit_shared_external_clocks(soc, lines, used_names, st, vc_cdc=vc_cdc)
    entry_flow = _STOP_SENTINEL if stop_sentinel else soc.crg_by_mod[soc.entry_crg_id].spec.config.cdc_target_flow
    lineages_by_crg: dict[str, dict[str, list[_SdcLineage]]] = {}

    if not soc.has_bidirectional_links:
        for c in soc.crgs:
            cid = c.spec.config.crg_id
            rel_h = soc.rel_hier_by_crg.get(cid, (c.spec.config.hier_instance or "").strip("/"))
            p_str = "${_hp}" if vc_cdc else (f"{rel_h}/" if rel_h else "")
            rel_bh = soc.rel_block_hier_by_crg.get(cid, soc.mount_prefix_by_crg.get(cid, c.spec.config.mount_prefix))
            ext_map = _build_ext_links_for_crg(soc, cid, lineages_by_crg, shared_ext_lin)
            ext_pmap = shared_ext_pin.get(cid, {})
            stitched_rsts = {
                lk.dst_signal for lk in soc.reset_links if lk.dst_crg == cid and not lk.is_shared_root
            }
            if mode_name is not None:
                rm = (
                    soc.mode_map.get(mode_name, {}).get(cid)
                    if soc.mode_map
                    else next((r for r in c.resolved_modes if r.mode.name == mode_name), None)
                )
            else:
                rm = None
            if rm is not None and rm.inherited:
                mode_tag = f" | Mode: {rm.mode.name} ({rm.mode.voltage_mv} mV, inherited)"
            elif rm is not None:
                mode_tag = f" | Mode: {rm.mode.name} ({rm.mode.voltage_mv} mV)"
            elif mode_name is not None:
                mode_tag = " | Mode: nominal (default)"
            else:
                mode_tag = ""
            lines.extend(
                [
                    "#------------------------------------------------------------------------------",
                    f"# CRG Instance: {cid} (RTL: {c.spec.config.module_name}, {c.spec.config.crg_role}/{c.spec.config.subsys_name}{mode_tag})",
                    "#------------------------------------------------------------------------------",
                ]
            )
            if vc_cdc:
                lines.append(f"set _hp $_cdc_hp_{cid}")
            block_st = _BlockEmitState(
                extra_roots=st.extra_roots, root_targets=st.root_targets,
                shared_pins=st.shared_pins, shared_pin_owners=st.shared_pin_owners,
                ext_pin_owners=st.ext_pin_owners,
                external_boundary_clocks=st.external_boundary_clocks,
                shared_root_records=st.shared_root_records,
                clocks_by_crg=st.clocks_by_crg, waves=st.waves,
                portable=st.portable, generated=st.generated,
                async_groups=st.async_groups, phys_excl_groups=st.phys_excl_groups,
                mux_branch_clks=st.mux_branch_clks, user_groups=st.user_groups,
                created_clk_exprs=st.created_clk_exprs,
            )
            gen_start = len(st.generated)
            wave_roots: list[str] = []
            body, block_st = _emit_func_or_mode_body(
                c,
                h_var=rel_h,
                p_var=p_str,
                clk_prefix_var="",
                always_hier=True,
                mode_profile=rm,
                external_top_in_lineages=ext_map,
                external_top_in_pins=ext_pmap,
                stitched_top_in_rsts=stitched_rsts,
                mount_prefix=rel_bh,
                used_clk_names=used_names,
                state=block_st,
                vc_cdc=vc_cdc,
                is_stitched_cdc=vc_cdc,
                target_flow=entry_flow,
                emit_dft_cases=(capture_state is None),
                wave_roots_out=wave_roots,
            )
            st.waves.append(
                _EmitWave(
                    cid=cid,
                    rel_hier=rel_h,
                    is_first=True,
                    is_last=True,
                    root_clks=wave_roots,
                    generated=list(st.generated[gen_start:]),
                    body_lines=list(body),
                )
            )
            lineages_by_crg[cid] = dict(block_st.lineages)
            lines.extend(body)
            lines.append("")
    else:
        clk_links_by_dst: dict[tuple[str, str], tuple[str, str]] = {
            (lk.dst_crg, lk.dst_signal): (lk.src_crg, lk.src_signal) for lk in soc.clock_links
        }
        done_srcs: dict[str, set[str]] = {c.spec.config.crg_id: set() for c in soc.crgs}
        done_nodes: dict[str, set[str]] = {c.spec.config.crg_id: set() for c in soc.crgs}
        done_epilogue: set[str] = set()
        ppv_by_crg: dict[str, dict[str, str]] = {c.spec.config.crg_id: {} for c in soc.crgs}
        lins_by_crg: dict[str, dict[str, list[_SdcLineage]]] = {c.spec.config.crg_id: {} for c in soc.crgs}

        for _wave in range(len(soc.clock_links) + len(soc.crgs) + 2):
            progressed = False
            for c in soc.crgs:
                cid = c.spec.config.crg_id
                if cid in done_epilogue:
                    continue
                is_first = not done_srcs[cid] and not done_nodes[cid]
                ready_srcs: set[str] = set()
                for s in c.spec.clk_sources:
                    if s.src_type == "SCAN" or s.name in done_srcs[cid]:
                        continue
                    if s.src_type == "TOP_IN" and (cid, s.name) in clk_links_by_dst:
                        src_c_id, src_sig = clk_links_by_dst[(cid, s.name)]
                        if src_sig != "clk_obs_out" and src_sig not in lineages_by_crg.get(src_c_id, {}):
                            continue
                    ready_srcs.add(s.name)
                avail = done_srcs[cid] | done_nodes[cid] | ready_srcs
                ready_nodes: set[str] = set()
                for cname in c.clk_topo_order:
                    if cname in done_nodes[cid]:
                        continue
                    if all(p in avail for p in c.clk_nodes_map[cname].parents):
                        ready_nodes.add(cname)
                        avail.add(cname)
                all_nodes_done = len(done_nodes[cid]) + len(ready_nodes) == len(c.clk_topo_order)
                all_srcs_done = len(done_srcs[cid]) + len(ready_srcs) == sum(
                    1 for s in c.spec.clk_sources if s.src_type != "SCAN"
                )
                emit_ep = all_srcs_done and all_nodes_done
                if not ready_srcs and not ready_nodes and not emit_ep:
                    continue
                progressed = True
                rel_h = soc.rel_hier_by_crg.get(cid, (c.spec.config.hier_instance or "").strip("/"))
                p_str = "${_hp}" if vc_cdc else (f"{rel_h}/" if rel_h else "")
                rel_bh = soc.rel_block_hier_by_crg.get(cid, soc.mount_prefix_by_crg.get(cid, c.spec.config.mount_prefix))
                ext_map = _build_ext_links_for_crg(soc, cid, lineages_by_crg, shared_ext_lin)
                ext_pmap = shared_ext_pin.get(cid, {})
                stitched_rsts = {
                    lk.dst_signal for lk in soc.reset_links if lk.dst_crg == cid and not lk.is_shared_root
                }
                rm = (
                    (
                        soc.mode_map.get(mode_name, {}).get(cid)
                        if soc.mode_map
                        else next((r for r in c.resolved_modes if r.mode.name == mode_name), None)
                    )
                    if mode_name is not None
                    else None
                )
                lines.extend(
                    [
                        "#------------------------------------------------------------------------------",
                        f"# CRG Instance: {cid} ({'init' if is_first else 'cont'})",
                        "#------------------------------------------------------------------------------",
                    ]
                )
                if vc_cdc:
                    lines.append(f"set _hp $_cdc_hp_{cid}")
                block_st = _BlockEmitState(
                    extra_roots=st.extra_roots, root_targets=st.root_targets,
                    shared_pins=st.shared_pins, shared_pin_owners=st.shared_pin_owners,
                    ext_pin_owners=st.ext_pin_owners,
                    external_boundary_clocks=st.external_boundary_clocks,
                    shared_root_records=st.shared_root_records,
                    clocks_by_crg=st.clocks_by_crg, waves=st.waves,
                    portable=st.portable, generated=st.generated,
                    async_groups=st.async_groups, phys_excl_groups=st.phys_excl_groups,
                    mux_branch_clks=st.mux_branch_clks, user_groups=st.user_groups,
                    created_clk_exprs=st.created_clk_exprs,
                )
                gen_start = len(st.generated)
                wave_roots: list[str] = []
                body, _ = _emit_func_or_mode_body(
                    c,
                    h_var=rel_h,
                    p_var=p_str,
                    clk_prefix_var="",
                    always_hier=True,
                    mode_profile=rm,
                    external_top_in_lineages=ext_map,
                    external_top_in_pins=ext_pmap,
                    stitched_top_in_rsts=stitched_rsts,
                    mount_prefix=rel_bh,
                    used_clk_names=used_names,
                    state=block_st,
                    allowed_srcs=ready_srcs,
                    allowed_nodes=ready_nodes,
                    emit_prologue=is_first,
                    emit_epilogue=emit_ep,
                    port_pin_var_in=ppv_by_crg[cid],
                    local_lineages_in=lins_by_crg[cid],
                    vc_cdc=vc_cdc,
                    is_stitched_cdc=vc_cdc,
                    target_flow=entry_flow,
                    emit_dft_cases=(capture_state is None),
                    wave_roots_out=wave_roots,
                )
                st.waves.append(
                    _EmitWave(
                        cid=cid,
                        rel_hier=rel_h,
                        is_first=is_first,
                        is_last=emit_ep,
                        root_clks=wave_roots,
                        generated=list(st.generated[gen_start:]),
                        body_lines=list(body),
                    )
                )
                done_srcs[cid].update(ready_srcs)
                done_nodes[cid].update(ready_nodes)
                lineages_by_crg[cid] = dict(lins_by_crg[cid])
                if emit_ep:
                    done_epilogue.add(cid)
                lines.extend(body)
                lines.append("")
            if not progressed or len(done_epilogue) == len(soc.crgs):
                break

    for mgrp, bmap in st.mux_branch_clks.items():
        st.phys_excl_groups[mgrp] = [bmap[k] for k in sorted(bmap)]

    if capture_state is not None:
        lineages_out.update(lineages_by_crg)
        return "\n".join(lines)
    grp_lines = _emit_clock_groups_section(
        st.async_groups,
        st.phys_excl_groups,
        st.user_groups,
        f"grp_{pfx}_async", entry_id=soc.entry_crg_id,
        blocks=[(c, hp, lineages_by_crg[c.spec.config.crg_id]) for c, hp in _soc_blocks(soc)],
        vc_cdc=vc_cdc,
    )
    if grp_lines:
        lines.extend(
            [
                "#------------------------------------------------------------------------------",
                "# Unified Clock Groups",
                "#------------------------------------------------------------------------------",
            ]
        )
        lines.extend(grp_lines)
    if lineages_out is not None:
        lineages_out.update(lineages_by_crg)
    lines.extend(_reset_boundary(_soc_blocks(soc), soc, vc_cdc=vc_cdc))
    lines.extend(_emit_crg_all_clks_export(st.created_clk_exprs, st.async_groups))
    lines.append("")
    return "\n".join(lines)


def generate_full_soc_sdc(soc: StitchedSoc, *, dialect: SdcDialect = "cadence") -> str:
    view = _solve_view(soc, None)
    return _render_standalone_sdc(soc, view, dialect, f"{soc.scope_name}_default_standalone.sdc")


def generate_full_soc_mode_sdcs(soc: StitchedSoc, *, dialect: SdcDialect = "cadence") -> list[tuple[str, str]]:
    """Generate static standalone Operating Mode SDCs (`<scope>_mode_<m>_standalone.sdc`)."""
    pfx = soc.scope_name
    if soc.mode_map:
        mode_names = list(soc.mode_map.keys())
    else:
        mode_names = []
        for c in soc.crgs:
            for rm in c.resolved_modes:
                if rm.mode.name not in mode_names:
                    mode_names.append(rm.mode.name)
    out: list[tuple[str, str]] = []
    for m in mode_names:
        fname = f"{pfx}_mode_{m.lower()}_standalone.sdc"
        view = _solve_view(soc, m)
        out.append((fname, _render_standalone_sdc(soc, view, dialect, fname)))
    return out


def generate_dft_mode_sdc(
    target: StitchedSoc | AnalyzedCrg,
    dft_mode: str,
    dialect: SdcDialect,
    *,
    standalone: bool = False,
) -> str:
    """Emit one pure-static DFT mode case-analysis SDC file (zero clocks, zero clock groups, zero procs)."""
    if dft_mode not in DFT_MODES:
        raise ValueError(f"Unsupported DFT mode '{dft_mode}' (expected one of {DFT_MODES})")

    spec = _DIALECT_SPEC[dialect]
    stop_cmd = spec["stop_cmd"]
    bare_single = standalone and not isinstance(target, StitchedSoc)
    if isinstance(target, StitchedSoc):
        pfx = target.scope_name
        crgs = target.crgs
        rel_hier_by_crg = dict(target.rel_hier_by_crg)
        hier_note = "# Hierarchy : Optional CRG_HIER_PREFIX (empty for chip-top integration)"
    elif bare_single:
        pfx = target.spec.config.module_name
        crgs = [target]
        rel_hier_by_crg = {target.spec.config.crg_id: ""}
        hier_note = "# Hierarchy : Standalone top-level block (bare module ports)"
    else:
        pfx = target.spec.config.module_name
        crgs = [target]
        rel_hier_by_crg = {target.spec.config.crg_id: ""}
        hier_note = "# Hierarchy : Set CRG_HIER_PREFIX to this CRG instance path"

    fname = f"{pfx}_dft_{dft_mode}_standalone.sdc" if bare_single else f"{pfx}_dft_{dft_mode}.sdc"
    lines: list[str] = [
        "#==============================================================================",
        f"# File      : {fname}",
        f"# Scope     : {pfx} | DFT Mode: {dft_mode} | Dialect: {dialect}",
        f"# Usage     : {spec['run_cmd']} {fname}",
        hier_note,
        "# Policy    : Pure static DFT case-analysis & exceptions (zero clock defs, zero clock groups)",
        "# Note      : Lines tagged `# @dft_scan_en` may be stripped when DFT tool owns scan_en.",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    if dialect == "vivado":
        lines.append("# Vivado XDC Note: Always load with `read_xdc -unmanaged` (contains defensive empty-collection guards).")
        lines.append("")
    if not bare_single:
        lines.extend(_preamble_lines(has_blk_pin=False))
        lines.append("")

    for c in crgs:
        cid = c.spec.config.crg_id
        cfg = c.spec.config
        rel_h = rel_hier_by_crg.get(cid, "").strip("/")
        p_var = "" if bare_single else (f"${{_crg_hp}}{rel_h}/" if rel_h else "${_crg_hp}")

        def _pin(sig: str) -> str:
            if bare_single:
                return f"[get_ports {sig}]"
            return f'[get_pins "{p_var}{sig}"]'

        lines.append(_inst_anchor_begin(cid, rel_h))
        lines.append(f"# --- CRG: {cid} ({cfg.module_name}, dft_occ_mode={cfg.dft_occ_mode}) ---")
        lines.append(f"set_case_analysis 1 {_pin(cfg.dft_scan_mode)}")
        lines.append(f"set_case_analysis 1 {_pin(cfg.dft_cg_en)}")
        lines.append(f"set_case_analysis 1 {_pin(cfg.dft_rst_bypass)}")
        lines.append(f"set_case_analysis 1 {_pin(cfg.dft_rst_n)}")
        if bare_single:
            lines.append(f"set_false_path -from [get_ports {cfg.dft_rst_n}]")
        else:
            lines.append(f"set_false_path -through {_pin(cfg.dft_rst_n)}")

        if dft_mode == "stuckat_shift":
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_atpg_mode)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_atspeed_mode)}")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_scan_en)} ;# @dft_scan_en")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_occ_bypass)}")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_pll_bypass)}")
        elif dft_mode == "stuckat_capture":
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_atpg_mode)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_atspeed_mode)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_scan_en)} ;# @dft_scan_en")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_occ_bypass)}")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_pll_bypass)}")
        elif dft_mode == "atspeed_shift":
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_atpg_mode)}")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_atspeed_mode)}")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_scan_en)} ;# @dft_scan_en")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_occ_bypass)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_pll_bypass)}")
            if cfg.dft_occ_mode == "INTERNAL":
                for n in c.spec.clk_nodes:
                    if n.cell_type == "OCC":
                        fast = f"u_clk_tree/u_{n.name}/u_occ_fast_icg"
                        scan = f"u_clk_tree/u_{n.name}/u_occ_scan_icg"
                        if stop_cmd:
                            lines.append(f"{stop_cmd} {_pin_get(p_var, f'{fast}/clk_in')}")
                        lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'{fast}/en')}")
                        lines.append(f"set_case_analysis 1 {_pin_get(p_var, f'{scan}/en')}")
        elif dft_mode == "mbist":
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_atpg_mode)}")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_atspeed_mode)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_scan_en)} ;# @dft_scan_en")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_occ_bypass)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_pll_bypass)}")
        else:  # atspeed_capture
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_atpg_mode)}")
            lines.append(f"set_case_analysis 1 {_pin(cfg.dft_atspeed_mode)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_scan_en)} ;# @dft_scan_en")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_occ_bypass)}")
            lines.append(f"set_case_analysis 0 {_pin(cfg.dft_pll_bypass)}")
            if cfg.dft_occ_mode == "INTERNAL":
                for n in c.spec.clk_nodes:
                    if n.cell_type == "OCC":
                        scan = f"u_clk_tree/u_{n.name}/u_occ_scan_icg"
                        if stop_cmd:
                            lines.append(f"{stop_cmd} {_pin_get(p_var, f'{scan}/clk_in')}")
                        lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'{scan}/en')}")

        if dft_mode in {"atspeed_shift", "atspeed_capture", "mbist"}:
            for pll in c.locked_plls:
                lines.append(f"set_case_analysis 1 {_pin(pll.name + '_lock')}")

        if dft_mode in {"atspeed_capture", "mbist"}:
            for cname in c.clk_topo_order:
                node = c.clk_nodes_map[cname]
                if node.cell_type in {"MUX", "GF_MUX"}:
                    if not node.sw_ctrl:
                        continue
                    as_idx = _atspeed_sel_for_mux(c, node.parents)
                    for bi in range(len(node.parents)):
                        val = 1 if bi == as_idx else 0
                        if bi or node.cell_type == "GF_MUX":
                            lines.append(f"set_case_analysis {val} {_pin_get(p_var, f'u_clk_tree/u_{cname}/sel_1hot[{bi}]')}")
                        if val == 0 and stop_cmd:
                            lines.append(f"{stop_cmd} {_pin_get(p_var, _mux_stop(node, bi))}")
                        if val == 0 and node.cell_type == "GF_MUX":
                            lines.append(
                                f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en')}"
                            )
                elif node.cell_type in {"DIV", "SYNC_DIV"}:
                    eff_div = 1 if (node.cell_type == "DIV" and node.sw_ctrl and node.dft_bypass and node.div_min == 1) else node.div_default
                    for value, pin in _div_cases(c, cname, eff_div):
                        lines.append(f"set_case_analysis {value} {_pin_get(p_var, pin)}")
            lines.extend(_emit_reset_exceptions(c, p_var, dialect=dialect))

        if cfg.enable_clk_obs and c.clk_obs_sources:
            obs_sel_w = max(1, (len(c.clk_obs_sources) - 1).bit_length())
            for bi in range(obs_sel_w):
                lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_clk_obs/obs_sel[{bi}]')}")
            if stop_cmd:
                lines.append(f"{stop_cmd} {_pin_get(p_var, 'u_clk_tree/u_clk_obs/u_obs_in_icg/clk_in')}")
            lines.append(f"set_case_analysis 0 {_pin_get(p_var, 'u_clk_tree/u_clk_obs/u_obs_in_icg/en')}")
            lines.append(f"set_false_path -through {_pin_get(p_var, 'u_clk_tree/u_clk_obs/clk_obs_out')}")
        lines.append(_inst_anchor_end(cid))
        lines.append("")

    lines.extend(_epilogue_lines())
    lines.append("")
    return "\n".join(lines)


# =============================================================================
# Writers
# =============================================================================

def write_sdc_files(crg: AnalyzedCrg, out_dir: Path, hier_prefix: str = "", *, emit_manifest=True, legacy_sdc=False) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    mod = crg.spec.config.module_name
    _cleanup_stale_sdc_files(out_dir, mod)
    if legacy_sdc:
        print("[WARN] --legacy-sdc is deprecated; emitting static 3-dialect SDC + Manifest v1.2.")

    sha = get_active_spec_sha256() or compute_spec_sha256(crg.spec.source_file)
    with provenance_context(sha):
        p_vc = out_dir / f"{mod}_vc_cdc.sdc"
        write_script(p_vc, generate_func_sdc(crg, hier_prefix, vc_cdc=True))
        files = _write_static_dialect_sdcs(crg, out_dir, emit_manifest=emit_manifest)
        return [*files, p_vc]


def write_full_soc_sdcs(soc: StitchedSoc, out_dir: Path, *, emit_manifest=True, legacy_sdc=False) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    pfx = soc.scope_name
    _cleanup_stale_sdc_files(out_dir, pfx)
    if legacy_sdc:
        print("[WARN] --legacy-sdc is deprecated; emitting static 3-dialect SDC + Manifest v1.2.")

    sha = get_active_spec_sha256() or compute_soc_provenance(soc.crgs)[0]
    with provenance_context(sha):
        p_vc = out_dir / f"{pfx}_vc_cdc.sdc"
        write_script(p_vc, _generate_full_soc_func_or_mode(soc, vc_cdc=True))
        files = _write_static_dialect_sdcs(soc, out_dir, emit_manifest=emit_manifest)
        return [*files, p_vc]
