"""Generate standalone and hierarchical SDC, clock manifests and DFT constraints.

The portable entry point uses the same clock lineage solver as the structural
CDC view and legacy split-file interface. Only the top level owns root clocks,
asynchronous groups and hold exemptions.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from itertools import chain, combinations
from dataclasses import dataclass, field
from pathlib import Path

from .script_io import (
    compute_soc_provenance,
    compute_spec_sha256,
    get_active_spec_sha256,
    provenance_context,
    write_script,
)
from .graph import AnalyzedCrg, ResolvedMode
from .soc_stitch import StitchedSoc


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
    is_tcl_var: bool = False    # True -> sdc_clk_name is already a Tcl var expr (e.g. `$_clk_pll_sys`)
    is_multi_var: bool = False  # True -> Tcl var holds a list of 1+ clocks (e.g. from 3rd-party TOP_IN)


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
    """Clock expression item for list/concat formatting in standard SDC."""

    token: str            # Tcl token, e.g. `"${CRG_CLK_PREFIX}clk_a"`, `$_clk_pll_sys`, `$_clks_clk_apb`
    is_list_var: bool = False  # True -> token is a Tcl variable holding a list of 1+ clocks


def _fmt_clk_list_expr(items: list[_ClkExpr]) -> str:
    """Format a flat Tcl clock-name list expression (`[list ...]` or `[concat ...]`)."""
    uniq: list[_ClkExpr] = []
    seen: set[str] = set()
    for it in items:
        if it.token not in seen:
            seen.add(it.token)
            uniq.append(it)
    if not uniq:
        return "{}"
    if any(it.is_list_var for it in uniq):
        parts: list[str] = []
        scalars: list[str] = []
        for it in uniq:
            if it.is_list_var:
                if scalars:
                    parts.append(f"[list {' '.join(scalars)}]")
                    scalars = []
                parts.append(it.token)
            else:
                scalars.append(it.token)
        if scalars:
            parts.append(f"[list {' '.join(scalars)}]")
        if len(parts) == 1:
            return parts[0]
        return f"[concat {' '.join(parts)}]"
    return f"[list {' '.join(it.token for it in uniq)}]"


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


def _tcl_pin(rel_pin: str) -> str:
    paths = [f'[_crg_p $_hier "{pin}"]' for pin in _pin_variants(rel_pin)]
    target = paths[0] if len(paths) == 1 else f"[list {' '.join(paths)}]"
    return f"[get_pins -quiet {target}]"


def _port_or_pin_cmd(
    cmd_port: str,
    cmd_pin: str,
    h_var: str,
    always_hier: bool,
    indent: str = "",
) -> str:
    if always_hier and h_var:
        return f"{indent}{cmd_pin}"
    return f"{indent}{cmd_port}"


def _case_port_or_pin(val: int, sig: str, h_var: str, p_var: str, always_hier: bool) -> str:
    if always_hier and h_var:
        return f'set_case_analysis {val} [get_pins "{h_var}/{sig}"]'
    return f"set_case_analysis {val} [get_ports {sig}]"


def _sense_stop_cmd(cfg, target_flow: str | None = None) -> str:
    """Hierarchical clock stops are unsupported in XDC."""
    return "" if (target_flow or cfg.cdc_target_flow) == "fpga" else "set_sense -type clock -stop_propagation"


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
        return _emit_cdc_port_or_pin_var(lines, var_name, "$_hp", src_name, port_sig=sp)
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
    if lin.is_tcl_var:
        return _ClkExpr(token=lin.sdc_clk_name, is_list_var=lin.is_multi_var)
    if clk_prefix_var:
        return _ClkExpr(token=f'"${{{clk_prefix_var}}}{lin.sdc_clk_name}"', is_list_var=False)
    return _ClkExpr(token=lin.sdc_clk_name, is_list_var=False)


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
    tcl_hier_rel: str | None = None,
    dft: bool = False,
    indent: str = "",
) -> list[str]:
    """Reset paths are independent of the functional clock partition."""
    lines: list[str] = []

    def _fmt_pat(pat: str) -> str:
        if tcl_hier_rel is not None:
            rel = f"{tcl_hier_rel}/{pat}" if tcl_hier_rel else pat
            return f'[_crg_p $_hier "{rel}"]'
        return f'"{p_var}{pat}"'

    has_sw_sync_rst = any(
        (not rn.is_cbc) and rn.rst_mode != "ASYNC_PASS" and rn.sync_clk.upper() != "ASYNC" and rn.sw_ctrl
        for rn in crg.spec.rst_nodes
    )

    csr_pats = " ".join(
        _fmt_pat(pat)
        for pat in ("u_csr/*", "u_csr_*", "u_csr/*/*", "u_csr/*/*/*", "u_csr/*/*/*/*")
    )

    if has_sw_sync_rst:
        rst_pin_expr = f'[get_pins -quiet {_fmt_pat("u_rst_tree/*/rst_in_n")}]'
        lines.append(f"{indent}# SW async reset assertion into crg_rst_sync (preserves sync-deassertion Recovery/Removal)")
        if dft:
            lines.append(
                f'{indent}set_false_path -from [get_cells -quiet [list {csr_pats}] -filter "is_sequential == true"] '
                f"-through {rst_pin_expr}"
            )
        else:
            lines.extend(
                [
                    f'{indent}set _sw_csr [get_cells -quiet [list {csr_pats}] -filter "is_sequential == true"]',
                    f"{indent}set _sw_rst {rst_pin_expr}",
                    f"{indent}if {{[sizeof_collection $_sw_csr] > 0 && [sizeof_collection $_sw_rst] > 0}} "
                    "{ set_false_path -from $_sw_csr -through $_sw_rst }",
                ]
            )

    return lines


def _emit_cbc_release_mcp_comments(
    crg: AnalyzedCrg,
    p_var: str,
    lineages: dict[str, list[_SdcLineage]],
    *,
    portable: bool = False,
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
        if portable:
            clk_expr = (
                f"[get_clocks $_names({keys[0]})]"
                if len(keys) == 1
                else "[get_clocks [concat " + " ".join(f"$_names({k})" for k in keys) + "]]"
            )
        else:
            clk_expr = "[get_clocks [list " + " ".join(keys) + "]]"
        func_note = " and functional mode (!$_dft) only" if portable else ""
        lines.append(
            f"# Optional CBC reset-release MCP for '{cb.rst_node}' "
            f"(uncomment ONLY after confirming rst_out_n has NO non-CBC fanout{func_note}):"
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
    *,
    portable: bool = False,
) -> list[str]:
    """Emit commented half-cycle posedge->negedge report_timing review templates for odd/dynamic DIV & SYNC_50DUTY."""
    lines: list[str] = []

    def _fmt_pclk(pkeys: list[str]) -> str:
        if portable:
            return (
                f"[get_clocks $_names({pkeys[0]})]"
                if len(pkeys) == 1
                else "[get_clocks [concat " + " ".join(f"$_names({k})" for k in pkeys) + "]]"
            )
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
        cell_pat = f'"{p_var}u_clk_tree/u_{node.name}/clk_neg_q*"'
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


def _async_table(partitions):
    lines = ["set _async_sets {"]
    for groups in partitions:
        lines.append("    {")
        lines.extend("        {" + " ".join(group) + "}" for group in groups)
        lines.append("    }")
    return lines + ["}"]


def _async_commands(cfg, name, *, portable):
    """Use the same nonempty collections for isolation and directional L1 bounds."""
    layered = cfg.cdc_constraint_mode == "layered"
    asic = cfg.cdc_target_flow == "asic"
    lines = ["# [Section A] Asynchronous clock groups", "set _async_idx 0"]
    if layered:
        lines.append(f"set _cdc_default_max {cfg.cdc_default_max_delay}")
    lines.extend(["foreach _partition $_async_sets {", "    set _async_args {}",
                  "    foreach _group $_partition {"])
    if portable:
        lines.extend(["        set _clock_names {}",
                      "        foreach _k $_group {lappend _clock_names {*}$_names($_k)}",
                      "        if {![llength $_clock_names]} {continue}",
                      "        set _g [get_clocks -quiet $_clock_names]"])
    else:
        lines.append("        set _g [get_clocks -quiet $_group]")
    lines.extend(["        if {[sizeof_collection $_g] > 0} {lappend _async_args -group $_g}",
                  "    }", "    if {[llength $_async_args] < 4} {continue}"])
    if not layered or asic:
        flag = "-asynchronous -allow_paths" if layered else "-asynchronous"
        lines.extend([f"    set_clock_groups {flag} -name {name}_${{_async_idx}} {{*}}$_async_args",
                      "    incr _async_idx"])
    if layered:
        option = "-ignore_clock_latency" if asic else "-datapath_only"
        lines.extend(["    # [Section B] Layer 1 - both directions, excluding the diagonal",
                      "    set _i 0",
                      "    foreach {_flag _g_src} $_async_args {",
                      "        set _j 0",
                      "        foreach {_flag _g_dst} $_async_args {",
                      "            if {$_i != $_j} {",
                      f"                set_max_delay $_cdc_default_max {option} -from $_g_src -to $_g_dst"])
        if asic:
            lines.append("                set_false_path -hold -from $_g_src -to $_g_dst")
        lines.extend(["            }", "            incr _j", "        }", "        incr _i", "    }"])
    lines.extend(["}", "unset -nocomplain _async_sets _async_idx _partition _async_args _group _g "
                  "_g_src _g_dst _clock_names _flag _i _j _cdc_default_max"])
    return lines


def _emit_clock_groups_section(
    async_groups: dict[str, list[_ClkExpr]],
    phys_excl_groups: dict[str, list[list[_ClkExpr]]],
    user_groups: list[tuple[str, str, list[list[_ClkExpr]]]],
    async_grp_name: str,
    *,
    blocks: list[tuple[AnalyzedCrg, str, dict[str, list[_SdcLineage]]]],
    portable: bool = False,
    relations: list[_ClockRelations] | None = None,
    exclusive_lines=None, entry_id="",
    vc_cdc: bool = False,
) -> list[str]:
    cfg = next((c.spec.config for c, _, _ in blocks if c.spec.config.crg_id == entry_id),
               blocks[0][0].spec.config)
    layered = not vc_cdc and cfg.cdc_constraint_mode == "layered"
    lines = []
    domains = {k: list(dict.fromkeys(c.token for c in v)) for k, v in sorted(async_groups.items()) if v}
    rel = _ClockRelations({c: k for k, group in domains.items() for c in group})

    def command(name, flag, groups):
        if portable and not flag.startswith("-async"):
            name = '"${_pfx}' + name + '"'
        parts = [f"set_clock_groups {flag} -name {name}" if flag.startswith("-async")
                 else f"set_clock_groups -name {name} {flag}"]
        for group in groups:
            names = ("[concat " + " ".join(f"$_names({k})" for k in group) + "]"
                     if portable else "[list " + " ".join(group) + "]")
            parts.append(f"    -group [get_clocks -quiet {names}]")
        lines.append(" \\\n".join(parts))

    rules = [(k, "-physically_exclusive", v) for k, v in sorted(phys_excl_groups.items())]
    for name, flag, groups in rules + user_groups:
        branches = [list(dict.fromkeys(c.token for c in g if c.token in rel.domains)) for g in groups if g]
        branches = [b for b in branches if b]
        if len(branches) < 2 or len(set(chain.from_iterable(branches))) != sum(map(len, branches)):
            continue
        if flag == "-asynchronous":
            for left, right in combinations(branches, 2):
                rel.explicit.update(frozenset((a,b)) for a in left for b in right
                                    if a != b and a in rel.domains and b in rel.domains and rel.domains[a] == rel.domains[b])
            continue
        if vc_cdc:
            continue
        for left, right in combinations(branches, 2):
            rel.exclusive.update(frozenset((a, b)) for a in left for b in right)
        command(name, flag, branches)
        if exclusive_lines is not None:
            exclusive_lines.append((name, flag, branches, lines.pop()))

    if relations is not None:
        relations.append(rel)
    groups = list(domains.values())
    partitions = list(rel.async_sets(groups))
    if vc_cdc:
        for i, partition in enumerate(partitions):
            command(async_grp_name if not i else f"{async_grp_name}_{i}", "-asynchronous", partition)
        return lines
    if portable:
        return _async_table(partitions) if partitions else []
    if not partitions:
        return lines + ["# No asynchronous pairs. Same-domain and exclusive paths retain native timing."]
    lines.extend(_async_table(partitions))
    lines.extend(_async_commands(cfg, async_grp_name, portable=False))
    if not layered:
        return lines
    option = "-ignore_clock_latency" if cfg.cdc_target_flow == "asic" else "-datapath_only"
    lines.append("# [Section C] Layer 2 - internal CDC cell endpoints")
    for crg, hp, clocks in blocks:
        paths = _cdc_paths(crg, hp, clocks, rel)
        lines.extend(_cell_delays(paths, option, cfg.cdc_sync_margin))
    return lines


@dataclass
class _CdcPath:
    launch: _SdcLineage
    capture: _SdcLineage
    stages: int
    inputs: list[str]
    cells: list[str]
    shadow: str = ""
    mixed: bool = False


def _first_stage_cells(paths):
    return [p + "/" + pat for p in paths for pat in (
            "sync_ff0_q_reg*", "u_sync_cell", "gen_sync_bit*sync_ff0_q_reg*",
            "gen_sync_bit*/sync_ff0_q_reg*", "gen_sync_bit*gen_rst*.u_sync_cell",
            "gen_sync_bit*/gen_rst*/u_sync_cell")]


def _cdc_paths(crg: AnalyzedCrg, hp: str, clocks: dict[str, list[_SdcLineage]],
               rel: _ClockRelations) -> list[_CdcPath]:
    cfg = crg.spec.config
    apb = cfg.apb_clk_name
    prefix = hp + "/" if hp else ""
    records = []

    def add(src, dst, inputs, cells, shadow=""):
        launches = clocks.get(src, [])
        captures = clocks.get(dst, [])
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
                records.append(_CdcPath(launch, capture, cfg.cdc_sync_stages,
                    [prefix + i for i in inputs], [prefix + c for c in cells],
                    prefix + shadow if shadow else "", mixed))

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
    return records


_SYNC_INPUTS = """proc _crg_sync_in_pins {cell_col} {
    if {![sizeof_collection $cell_col]} {return ""}
    foreach expr {
        {direction==in && is_clock==false}
        {pin_direction==in && is_clock_pin==false}
        {DIRECTION==IN && !IS_CLOCK}
        {direction==in}
        {pin_direction==in}
        {DIRECTION==IN}
    } {
        if {![catch {set _p [get_pins -quiet -of_objects $cell_col -filter $expr]}] && [sizeof_collection $_p] > 0} {
            return $_p
        }
    }
    return ""
}"""


def _bound_proc(option):
    return """proc _crg_cdc_bound {launch captures pairs cells inputs shadow factor} {
    upvar 1 _period _period _names _names CRG_SYNC_PAIRS pairs_sync CRG_WARN_EMPTY warn
    foreach {src dst x y} $pairs {
        if {[info exists pairs_sync] && ([lsearch -exact $pairs_sync [list $x $y]] >= 0 ||
                                        [lsearch -exact $pairs_sync [list $y $x]] >= 0)} {return}
        foreach clk $_names($src) {
            if {[lsearch -exact $_names($dst) $clk] >= 0} {return}
        }
    }
    set _td $_period([lindex $captures 0])
    foreach dst $captures {
        if {$_period($dst) < $_td} {set _td $_period($dst)}
    }
    if {$shadow ne ""} {
        set _t_bus [expr {$factor * $_td}]
        set _mb_src [get_cells -quiet $shadow]
        set _mb_dst [get_cells -quiet $cells]
        if {[sizeof_collection $_mb_src] > 0 && [sizeof_collection $_mb_dst] > 0} {
            set_max_delay $_t_bus OPTION -from $_mb_src -to $_mb_dst
        } elseif {![info exists warn] || $warn} {
            puts stderr "CRG warning: missing shadow cells $shadow -> [lindex $cells 0]"
        }
    } else {
        set _t_min [expr {min($_period($launch), $_td)}]
        set _sync_cell [get_cells -quiet $cells]
        set _sync_pins [_crg_sync_in_pins $_sync_cell]
        set _data [get_pins -quiet $inputs]
        if {[sizeof_collection $_sync_pins] > 0 && [sizeof_collection $_data] > 0} {
            set_max_delay $_t_min OPTION -from [get_clocks $_names($launch)] -through $_data -to $_sync_pins
        } elseif {![info exists warn] || $warn} {
            puts stderr "CRG warning: missing CDC cells or input at [lindex $cells 0]"
        }
    }
}""".replace("OPTION", option)


def _cell_delays(paths, option, margin, ports=None):
    """Emit one exception per actual cell path, taking the tightest active period."""
    lines = []
    dynamic = ports is not None
    hp = "${_hier}" if dynamic else ""

    def names(paths):
        values = " ".join(f'"{hp}{_esc_tcl_pin(p)}"' for p in paths)
        return f"[list {values}]"

    def objects(kind, paths):
        return f"[get_{kind} -quiet {names(paths)}]"

    def warning(message):
        return '} elseif {![info exists CRG_WARN_EMPTY] || $CRG_WARN_EMPTY} {puts stderr "CRG warning: ' + message + '"}'

    by_endpoint = defaultdict(list)
    for path in paths:
        source = path.launch.sdc_clk_name if not path.shadow else path.shadow
        by_endpoint[source, tuple(path.cells)].append(path)
    for alternatives in by_endpoint.values():
        path = alternatives[0]
        if any(p.mixed for p in alternatives):
            lines.append(f"# Retain synchronous setup on mixed capture clocks: {path.cells[0]}")
            continue
        a = path.launch.sdc_clk_name
        if dynamic:
            pairs = dict.fromkeys((p.launch.root_source, p.capture.root_source)
                                  for p in alternatives if p.launch.root_source != p.capture.root_source)
            checks = " ".join(f"{x} {y} {ports[x]} {ports[y]}" for x, y in pairs)
            captures = " ".join(dict.fromkeys(p.capture.sdc_clk_name for p in alternatives))
            shadow = f'"{hp}{_esc_tcl_pin(path.shadow)}"' if path.shadow else "{}"
            inputs = names(path.inputs) if not path.shadow else "{}"
            lines.append(f"_crg_cdc_bound {a} {{{captures}}} {{{checks}}} {names(path.cells)} "
                         f"{inputs} {shadow} {margin * (path.stages - 1)}")
            continue
        else:
            td = min(1000 / p.capture.freq_max for p in alternatives)
            budget = format(margin * (path.stages - 1) * td if path.shadow
                            else min(td, 1000 / path.launch.freq_max), ".9g")
        if path.shadow:
            lines.extend([f"set _mb_src {objects('cells', [path.shadow])}",
                          f"set _mb_dst {objects('cells', path.cells)}",
                          "if {[sizeof_collection $_mb_src] > 0 && [sizeof_collection $_mb_dst] > 0} {",
                          f"    set_max_delay {budget} {option} -from $_mb_src -to $_mb_dst",
                          warning(f"missing shadow cells {hp}{path.shadow} -> {hp}{_esc_tcl_pin(path.cells[0])}")])
        else:
            src = f"{{{a}}}"
            lines.extend([f"set _sync_cell {objects('cells', path.cells)}",
                          "set _sync_pins [_crg_sync_in_pins $_sync_cell]",
                          f"set _data {objects('pins', path.inputs)}",
                          "if {[sizeof_collection $_sync_pins] > 0 && [sizeof_collection $_data] > 0} {",
                          f"    set_max_delay {budget} {option} -from [get_clocks {src}] -through $_data -to $_sync_pins",
                          warning(f"missing CDC cells or input at {hp}{_esc_tcl_pin(path.cells[0])}")])
    return lines


def _boundary_delays(crg, clocks):
    """Default I/O budgets apply only at a standalone CRG boundary."""
    from .gen_rtl import collect_top_ports
    lines = []
    from .gen_rtl import _effective_rst_sync_clk
    for port in collect_top_ports(crg):
        node = crg.clk_nodes_map.get(port.name)
        if port.category == "DFT" and port.name in {"dft_occ_si", "dft_occ_so"}:
            lines.append(f"set_{port.direction}_delay 0 -clock vclk_async_rst [get_ports {port.name}]")
        elif port.category == "APB" or (node and node.cell_type == "CLKEN"):
            domain = node.parents[0] if node else port.clock_domain
            for i, lin in enumerate(clocks.get(domain, [])):
                add = " -add_delay" if i else ""
                lines.append(f"set_{port.direction}_delay 0{add} -clock [get_clocks $_names({lin.sdc_clk_name})] [get_ports {port.name}]")
        elif port.category in {"HW_CG", "CLOCK_IN"} and port.direction == "input" and port.clock_domain == "ASYNC":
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
                domain = next((n.parents[0] for n in crg.spec.clk_nodes if n.hw_clk_ack and
                               "hw_clk_ack_" + _pub_name(crg, n.name) == port.name), domain)
            for i, lin in enumerate(clocks.get(domain, [])):
                add = " -add_delay" if i else ""
                lines.append(f"set_output_delay 0{add} -clock [get_clocks $_names({lin.sdc_clk_name})] [get_ports {port.name}]")
    return lines


def _external_launches(blocks, option, ports, manifest, *, soc):
    """Describe each optional launch once, using the same port key for Tcl and the manifest."""
    lines = []
    requests = [(c, hp, clocks, n, "hw_clk_req_" + _pub_name(c, n.name))
                for c, hp, clocks in blocks for n in c.spec.clk_nodes
                if n.hw_cg and n.cell_type in {"ICG", "SYNC_DIV", "CLKEN"}]
    counts = Counter(r[-1] for r in requests)
    for crg, hp, clocks, n, raw in requests:
        cid = crg.spec.config.crg_id
        name = f"{cid}__{raw}" if counts[raw] > 1 else raw
        parent = n.parents[0]
        inst = "u_clk_tree/u_" + n.name
        if n.name in crg.cbc_by_clk:
            cb = crg.cbc_by_clk[n.name]
            parent = cb.parent_clk
            inst = "u_rst_tree/u_cbc_" + cb.rst_node
        elif n.cell_type == "SYNC_DIV":
            group, _ = crg.sync_div_by_clk[n.name]
            parent = group.parent_clk
            inst = "u_clk_tree/u_sync_grp_" + group.group_name
        captures = clocks.get(parent, [])
        if not captures:
            continue
        item = dict(port=name, in_clks_key=name, dst_clk=parent,
                    dst_domains=list(dict.fromkeys(l.async_group for l in captures)),
                    dst_root_ports=list(dict.fromkeys(ports[l.root_source] for l in captures)))
        if soc:
            item["crg_id"] = cid
        manifest["hw_req_inputs"].append(item)
        if not option:
            continue
        if hp:
            inst = hp.strip("/") + "/" + inst
        insts = [inst + "/gen_hw_req" + sep + "u_sync_hw_req" for sep in ("/", ".")]
        launch = _SdcLineage(name, name, "", 0)
        records = [_CdcPath(launch, dest, crg.spec.config.cdc_sync_stages,
                            [i + pin for i in insts for pin in ("/d_async", "/d_async[*]")], _first_stage_cells(insts))
                   for dest in captures]
        # Fold only whole conditional blocks across operating modes.
        request = [
            f"if {{!$_standalone && [info exists CRG_IN_CLKS({name})] && [llength $CRG_IN_CLKS({name})]}} {{",
            f"    set _names({name}) $CRG_IN_CLKS({name})",
            f"    if {{![info exists CRG_IN_PERIOD({name})] || ![string is double -strict $CRG_IN_PERIOD({name})]}} "
            f'{{error "Missing or invalid CRG_IN_PERIOD({name})"}}',
            f"    set _period({name}) $CRG_IN_PERIOD({name})",
            f'    if {{$_period({name}) <= 0}} {{error "Invalid CRG_IN_PERIOD({name})"}}',
        ]
        request.extend("    " + cmd for cmd in _cell_delays(records, option, 1, {**ports, name: name}))
        lines.append("\n".join([*request, "}"]))
    return lines


def _timing_text(lines, target):
    """Use the entry block's collection dialect for the entire timing view."""
    cfg = (target.crg_by_mod[target.entry_crg_id].spec.config
           if isinstance(target, StitchedSoc) else target.spec.config)
    text = "\n".join(lines)
    if "_crg_cdc_bound " in text:
        option = "-datapath_only" if cfg.cdc_target_flow == "fpga" else "-ignore_clock_latency"
        text = _bound_proc(option) + "\n" + text
    if "_crg_sync_in_pins " in text:
        text = _SYNC_INPUTS + "\n" + text
    if cfg.cdc_target_flow == "fpga":
        text = "# Load Tcl control flow with read_xdc -unmanaged <file> (managed XDC rejects it).\n" + text
        text = text.replace("[sizeof_collection ", "[llength ")
        text = text.replace('-filter "is_sequential == true"', '-filter "IS_SEQUENTIAL"')
    return text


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
    parents, local = {}, []
    for c, _, _ in blocks:
        cid = c.spec.config.crg_id
        for src in c.spec.rst_sources:
            key = (cid, src.name)
            if key in linked:
                continue
            port = external.get(key, shared.get(key, src.name))
            item = dict(port=port, src_type=src.src_type, active_low=src.active_low)
            if key in external or key in shared or src.src_type in {"TOP_IN", "POR"}:
                item["owner_when_integrated"] = "parent"
                if port not in parents or src.src_type != "TOP_IN":
                    parents[port] = item
            else:
                item["owner_when_integrated"] = "crg"
                if soc:
                    item["crg_id"] = cid
                local.append(item)
    return [*parents.values(), *local]


def _clear_internal(port):
    return (f"unset -nocomplain ::CRG_INTERNAL_ROOT_CLKS(${{_pfx}}{port}) "
            f"::CRG_INTERNAL_ROOT_PERIOD(${{_pfx}}{port})")


def _portable_view(target, mode):
    """Resolve a view once for both Tcl and the integration manifest."""
    soc = isinstance(target, StitchedSoc)
    if soc:
        st = _BlockEmitState(portable=True)
        lineages = {}
        body = _generate_full_soc_func_or_mode(target, mode, lineages_out=lineages,
                                               capture_state=st).splitlines()
        blocks = [(c, hp, lineages[c.spec.config.crg_id]) for c, hp in _soc_blocks(target)]
        name = target.scope_name
    else:
        body, st = _emit_func_or_mode_body(target, h_var="", p_var="", clk_prefix_var="",
                                            always_hier=False, mode_profile=mode, state=_BlockEmitState(portable=True))
        blocks = [(target, "", st.lineages)]
        name = target.spec.config.module_name
    cfg = target.crg_by_mod[target.entry_crg_id].spec.config if soc else target.spec.config
    exclusions = []
    relations = []
    groups = _emit_clock_groups_section(st.async_groups, st.phys_excl_groups, st.user_groups,
                                        f"grp_{name}_async", blocks=blocks, portable=True,
                                        relations=relations, exclusive_lines=exclusions, entry_id=cfg.crg_id)
    rel = relations[0]
    linked_dst = {(lk.dst_crg, lk.dst_signal) for lk in target.clock_links} if soc else set()
    roots_all: dict[str, list[tuple[str, _SdcLineage, object]]] = defaultdict(list)
    apb_roots = set()
    exports = []
    records = []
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
        records.extend(_cdc_paths(c, hp, clocks, rel))
    roots = {
        k: min(v, key=lambda item: (item[0], item[2].name))
        for k, v in sorted(roots_all.items())
    }

    external = {}
    if soc:
        for ep in target.external_clk_ins:
            for lin in lineages[ep.dst_crg].get(ep.dst_signal, []):
                external[lin.root_source] = ep.up_sig
    ports = {}
    for k, (_, _, src) in roots.items():
        pin = src.source_pin
        port = external.get(k, pin if soc and pin and pin.upper() != "CRG_PIN" and "/" not in pin else src.name)
        ports[k] = k if port in ports.values() else port
    manifest = dict(schema_version="1.1", module=name, sdc_file=name + ".sdc",
                    hier_scope="stitched_container" if soc else "crg_inst",
                    clock_inputs=[], clock_outputs=[], clken_outputs=[], domains=[],
                    exclusive_pairs=[], internal_cdc_pairs=[], hw_req_inputs=[],
                    reset_inputs=_portable_resets(target, blocks), modes=[])
    domain_ports = defaultdict(dict)
    local_domains = set()
    profiles = {}
    for c, _, _ in blocks:
        cid = c.spec.config.crg_id
        if not soc:
            profiles[cid] = mode
        elif target.mode_map:
            profiles[cid] = target.mode_map.get(mode, {}).get(cid)
        else:
            profiles[cid] = next((r for r in c.resolved_modes if r.mode.name == mode), None)
    if mode is not None:
        snapshot = dict(name=mode if soc else mode.mode.name)
        if soc:
            snapshot["sub_modes"] = {
                cid: dict(mode=r.mode.name if r else None, voltage_mv=r.mode.voltage_mv if r else None)
                for cid, r in profiles.items()
            }
        else:
            snapshot["voltage_mv"] = mode.mode.voltage_mv
        manifest["modes"].append(snapshot)
    # Store complete Tcl statements. Grouping by dependency depth keeps every
    # master ahead of its generated clocks even when modes select different parents.
    parts = defaultdict(list)
    depth = {}
    lines = []
    for key, (owner, lin, src) in roots.items():
        port = ports[key]
        period = 1000 / lin.freq_max
        target_expr = st.root_targets[key] if soc else f"[get_ports {src.name}]"
        pin = src.source_pin.strip()
        if "/" in pin:
            scope = "block_pin"
        elif (pin and pin.upper() != "CRG_PIN") or (
                soc and not pin and src.src_type in {"OSC", "PAD"} and target_expr.startswith("[get_ports ")):
            scope = "port"
        else:
            scope = "crg_pin"
        dom = lin.async_group
        domain_ports[dom][port] = None
        if src.src_type != "TOP_IN":
            local_domains.add(dom)
        manifest["clock_inputs"].append(dict(port=port, role="cfg" if key in apb_roots else "func",
                                              default_period_ns=period, duty_cycle=round(src.duty_cycle, 4),
                                              src_type=src.src_type, async_group=dom, source_pin_scope=scope))
        entries = roots_all[key]
        internal = (
            any(s.src_type == "LOCAL_PLL" for _, _, s in entries)
            or all("/" in s.source_pin for _, _, s in entries)
        )
        if internal:
            manifest["clock_inputs"][-1]["internal"] = True
        root_cmd = f"create_clock -name {key} -period {period:.12g} -waveform {_fmt_waveform(period, src.duty_cycle)}"
        lines.extend(["if {$_standalone} {", f"    {root_cmd} {target_expr}",
                      *([f"    {root_cmd} -add {st.extra_roots[key]}"] if key in st.extra_roots else []),
                      f"    set _names({key}) {{{key}}}",
                      f"    set _period({key}) {period:.12g}",
                      f"    set ::CRG_CLK_PERIOD({key}) $_period({key})",
                      f'    set ::CRG_CLK_DOMAIN({key}) "${{_pfx}}{dom}"'])
        if internal:
            lines.append("    " + _clear_internal(port))
            rel_h = target.rel_hier_by_crg.get(owner, "").strip("/") if soc else ""
            anchor_pin = f"{rel_h}/{src.name}" if rel_h else src.name
            anchor = (re.sub(r'"(?=[^"]+/)', '"${_hier}', target_expr)
                      if target_expr.startswith("[get_pins ") else f'[get_pins "${{_hier}}{anchor_pin}"]')
            if not soc and "/" in src.source_pin:
                anchor = f'[get_pins "${{_blk}}{src.source_pin}"]'
            lines.extend([f"}} elseif {{![info exists CRG_IN_CLKS({port})]}} {{",
                          f'    set _names({key}) [list "${{_pfx}}{key}"]',
                          f"    set _period({key}) {period:.12g}",
                          f"    create_clock -name ${{_pfx}}{key} -period {period:.12g} -waveform {_fmt_waveform(period, src.duty_cycle)} {anchor}",
                          f"    set ::CRG_CLK_PERIOD(${{_pfx}}{key}) $_period({key})",
                          f'    set ::CRG_CLK_DOMAIN(${{_pfx}}{key}) "${{_pfx}}{dom}"',
                          f"    set ::CRG_INTERNAL_ROOT_CLKS(${{_pfx}}{port}) $_names({key})",
                          f"    set ::CRG_INTERNAL_ROOT_PERIOD(${{_pfx}}{port}) $_period({key})"])
            if key in st.extra_roots:
                extra = re.sub(r'"(?=[^"]+/)', '"${_hier}', st.extra_roots[key])
                lines.append(f"    create_clock -name ${{_pfx}}{key} -period {period:.12g} "
                             f"-waveform {_fmt_waveform(period, src.duty_cycle)} -add {extra}")
        lines.extend(["} else {",
                      f"    if {{![info exists CRG_IN_CLKS({port})] || ![llength $CRG_IN_CLKS({port})] || ![info exists CRG_IN_PERIOD({port})] || ![string is double -strict $CRG_IN_PERIOD({port})] || $CRG_IN_PERIOD({port}) <= 0}} {{error \"Missing or invalid CRG clock input {port}\"}}",
                      f"    set _names({key}) $CRG_IN_CLKS({port})",
                      f"    set _period({key}) $CRG_IN_PERIOD({port})"])
        if internal:
            lines.append("    " + _clear_internal(port))
        if key in st.extra_roots:
            # Inherited clocks must propagate from the parent. Recreating them
            # here would replace their upstream waveform and master relation.
            extra = re.sub(r'"(?=[^"]+/)', '"${_hier}', st.extra_roots[key])
            lines.extend([f"    set _extra_pins {extra}",
                          "    if {![info exists CRG_WARN_EMPTY] || $CRG_WARN_EMPTY} {",
                          "        # Verify inherited clocks at the additional pins in the parent design.",
                          "        if {![sizeof_collection $_extra_pins]} {",
                          f'            puts stderr "CRG warning: missing additional pins for {port}"',
                          "        }", "    }"])
        lines.append("}")
        parts["roots"].append("\n".join(lines))
        lines = []
    root_for = {key: key for key in roots}
    for key, master, src, tgt, spec, div, dom, override in st.generated:
        root_for[key] = root_for[master]
        domain_ports[dom][ports[root_for[key]]] = None
        domain = f'"${{_pfx}}{dom}"'
        if override:
            local_domains.add(dom)
        else:
            domain = f"[expr {{[info exists ::CRG_CLK_DOMAIN($_mc)] ? $::CRG_CLK_DOMAIN($_mc) : {domain}}}]"
        src, tgt = (re.sub(r'"(?=[^"]+/)', '"${_hier}', x) for x in (src, tgt))
        lines.extend([f"set _period({key}) [expr {{$_period({master}) * {div}}}]",
                      f"set _names({key}) {{}}", "set _idx 0",
                      f"foreach _mc $_names({master}) {{",
                      f'    set _gname "${{_pfx}}{key}"',
                      f'    if {{[llength $_names({master})] > 1}} {{append _gname "_m${{_idx}}"}}',
                      f"    create_generated_clock -name $_gname -source {src} -master_clock [get_clocks $_mc] -add {spec} {tgt}",
                      f"    set _mc_per [expr {{[info exists ::CRG_CLK_PERIOD($_mc)] ? $::CRG_CLK_PERIOD($_mc) : $_period({master})}}]",
                      f"    set ::CRG_CLK_PERIOD($_gname) [expr {{$_mc_per * {div}}}]",
                      f"    set ::CRG_CLK_DOMAIN($_gname) {domain}",
                      f"    lappend _names({key}) $_gname", "    incr _idx", "}"])
        depth[key] = depth.get(master, 0) + 1
        parts[depth[key]].append("\n".join(lines))
        lines = []
    for dom, clocks in st.async_groups.items():
        args = " ".join(f"$_names({k})" for k in dict.fromkeys(c.token for c in clocks))
        value = f"[concat {args}]" if args else "{}"
        parts["exports"].append(f"set ::CRG_DOMAIN_CLKS(${{_pfx}}{dom}) {value}")
        manifest["domains"].append(dict(name=dom, tcl_key=dom, source_ports=list(domain_ports[dom]),
                                        ownership="local" if dom in local_domains else "inherited"))
    counts = Counter(n.name for _, n, _ in exports)
    for c, node, lins in exports:
        port = node.name
        if soc and counts[port] > 1:
            port = c.spec.config.crg_id + "__" + port
        keys = list(dict.fromkeys(l.sdc_clk_name for l in lins))
        args = " ".join(f"$_names({k})" for k in keys)
        sources = list(dict.fromkeys(ports[l.root_source] for l in lins))
        if node.cell_type == "CLKEN":
            rm = profiles[c.spec.config.crg_id]
            ratio = node.div_min if node.sw_ctrl else node.div_default
            if rm:
                ratio = rm.div_overrides.get(node.name, ratio)
            ratio_expr = str(ratio) if keys else '""'
            parents = f"[concat {args}]" if keys else "{}"
            parts["exports"].extend([f"set ::CRG_CLKEN_RATIO(${{_pfx}}{port}) {ratio_expr}",
                                     f"set ::CRG_CLKEN_PARENT_CLKS(${{_pfx}}{port}) {parents}"])
            manifest["clken_outputs"].append(dict(port=port, derived_from=sources,
                default_ratio=ratio if keys else None, out_ratio_key=port, parent_clks_key=port))
            continue
        if not keys:
            names, period_expr = "{}", '""'
        elif len(keys) == 1:
            names, period_expr = args, f"$_period({keys[0]})"
        else:
            periods = ", ".join(f"$_period({k})" for k in keys)
            names, period_expr = f"[concat {args}]", f"[expr {{min({periods})}}]"
        parts["exports"].extend([f"set ::CRG_OUT_CLKS(${{_pfx}}{port}) {names}",
                                 f"set ::CRG_OUT_PERIOD(${{_pfx}}{port}) {period_expr}"])
        item = dict(port=port, derived_from=sources, out_clks_key=port, out_period_key=port,
                    default_period_ns=min((1000 / l.freq_max for l in lins), default=None),
                    async_groups=list(dict.fromkeys(l.async_group for l in lins)))
        if any(l.mux_tags for l in lins):
            item["mux_mode"] = "expand"
        elif any(n.cell_type in {"MUX", "GF_MUX"} and _pub_name(c, n.name) == _pub_name(c, node.name)
                 for n in c.spec.clk_nodes):
            item["mux_mode"] = "case"
        manifest["clock_outputs"].append(item)
    # R6-01 invariant: internal clock_links targets must not leak into clock_inputs,
    # and non-passthrough outputs must not self-depend.
    if soc and linked_dst:
        linked_names = {sig for _, sig in linked_dst}
        true_root_names = {s.name for entries in roots_all.values() for _, _, s in entries}
        for ci in manifest["clock_inputs"]:
            if ci["port"] in linked_names and ci["port"] not in true_root_names:
                raise AssertionError(f"Internal linked clock '{ci['port']}' leaked into clock_inputs")
    for co in manifest["clock_outputs"]:
        if co["port"] in co["derived_from"]:
            raise AssertionError(f"Clock output '{co['port']}' self-depends in derived_from")
    controls = parts["controls"]
    for cmd in body:
        if not cmd.startswith((
            "set_case_analysis ", "set_false_path ", "set_clock_sense ", "set_sense ",
            "set _sw_csr ", "set _sw_rst ", "if {[sizeof_collection $_sw_csr]",
        )):
            continue
        if "[get_ports " in cmd:
            sig = cmd.split("[get_ports ")[1].split("]")[0]
            integrated = cmd.replace(f"[get_ports {sig}]", f'[get_pins "${{_hier}}{sig}"]')
            controls.append(f"if {{$_standalone}} {{ {cmd} }} else {{ {integrated} }}")
        else:
            mapped = re.sub(r'"(?=[^"]+/)', '"${_hier}', cmd).replace('"u_csr_*"', '"${_hier}u_csr_*"')
            lines.append(mapped)
            # The CSR collection, reset pin and guard form one operation.
            if not cmd.startswith(("set _sw_csr ", "set _sw_rst ")):
                controls.append("\n".join(lines))
                lines = []
    lines.append("if {!$_standalone} {")
    for block, hp, _ in blocks:
        local = [src.name for src in block.spec.rst_sources if src.src_type not in {"TOP_IN", "POR"}]
        local += [pll.name + "_lock" for pll in block.locked_plls]
        if block.spec.config.rst_mask_mode == "DEBUG_GATED" and block.rst_mask_sources:
            local.append("lcs_debug_en")
        for signal in local:
            pin = "/".join(filter(None, (hp.strip("/"), signal)))
            lines.append(f'    set_false_path -through [get_pins "${{_hier}}{pin}"]')
    lines.append("}")
    controls.append("\n".join(lines))
    for group_name, flag, branches, cmd in exclusions:
        controls.append("if {!$_defer_excl} {\n" + cmd + "\n}")
        expanded = " ".join("[concat " + " ".join(f"$_names({key})" for key in branch) + "]"
                            for branch in branches)
        controls.append(f'set ::CRG_EXCL_GROUPS(${{_pfx}}{group_name}) [list {flag} {expanded}]')
    explicit = sorted(sorted(p) for p in rel.explicit - rel.exclusive)
    manifest["explicit_async_pairs"] = dict(tcl_key="all", pairs=explicit)
    args = " ".join(f"[list $_names({a}) $_names({b})]" for a, b in explicit)
    value = f"[list {args}]" if args else "{}"
    controls.append(f"set ::CRG_EXPLICIT_ASYNC_PAIRS(${{_pfx}}all) {value}")
    parts["async"] = groups
    lines = []
    reset_lines = _reset_boundary([(c, hp) for c, hp, _ in blocks], target if soc else None)
    lines.extend(reset_lines)
    for c,hp,_ in blocks:
        if not hp or c.spec.config.crg_role == "TOP":
            for src in c.spec.rst_sources:
                if src.src_type != "TOP_IN" or not soc:
                    lines.append(f"set_false_path -from [get_ports {src.name}]")
        else:
            for src in c.spec.rst_sources:
                if src.src_type != "TOP_IN":
                    lines.append(_false_path_port_or_pin(src.name, hp, hp + "/", True))
        for pll in c.locked_plls:
            lines.append(_false_path_port_or_pin(pll.name + "_lock", hp, hp + "/", bool(hp)))
        if c.spec.config.rst_mask_mode == "DEBUG_GATED" and c.rst_mask_sources:
            lines.append(_false_path_port_or_pin("lcs_debug_en", hp, hp + "/", bool(hp)))
    if not soc and reset_lines:
        lines.extend(_boundary_delays(target, st.lineages))
    parts["boundary"] = lines
    option = None
    if cfg.cdc_constraint_mode == "layered":
        option = "-ignore_clock_latency" if cfg.cdc_target_flow == "asic" else "-datapath_only"
        parts["bounds"] = _cell_delays(records, option, cfg.cdc_sync_margin, ports)
    parts["bounds"].extend(_external_launches(blocks, option, ports, manifest, soc=soc))
    # Fold a complete MCP example as one unit, including in stitched (split-line) views.
    review_notes = []
    for cmd in body:
        if cmd.startswith("# CLKEN '"):
            review_notes.append(cmd)
        elif cmd.startswith("#   set_multicycle_path ") and review_notes:
            review_notes[-1] += "\n" + cmd
    review_notes = [re.sub(r'"(?=[^"\n]+/)', '"${_hier}', note) for note in review_notes]
    for c, hp, clocks in blocks:
        bp = f"${{_hier}}{hp.strip('/')}/" if hp.strip("/") else "${_hier}"
        review_notes.extend(_emit_cbc_release_mcp_comments(c, bp, clocks, portable=True))
        review_notes.extend(_emit_half_cycle_div_review_comments(c, bp, clocks, portable=True))
        review_notes.extend(_emit_hier_anchor_waiver_comments(c, bp))
    if review_notes:
        parts["review"] = review_notes
    pairs = {}
    for p in records:
        a, b = ports[p.launch.root_source], ports[p.capture.root_source]
        pairs[a, b, p.stages] = pairs.get((a, b, p.stages), False) or bool(p.shadow)
    manifest["internal_cdc_pairs"] = [dict(src_port=a, dst_port=b, stages=n, has_multibit_bus=bus)
                                       for (a, b, n), bus in pairs.items()]
    manifest["exclusive_pairs"] = [
        dict(name=name, tcl_key=name, relation=flag.lstrip("-"), branches=branches)
        for name, flag, branches, _ in exclusions
    ]
    if mode is not None:
        periods = {o["port"]: o["default_period_ns"] for o in manifest["clock_outputs"]}
        ratios = {o["port"]: o["default_ratio"] for o in manifest["clken_outputs"]}
        snapshot.update(gated_off_outputs=[p for p, v in {**periods, **ratios}.items() if v is None],
                        output_periods_ns=periods, clken_ratios=ratios)
    return parts, manifest


def _remove_portable(out_dir, name):
    path = out_dir / f"{name}.sdc"
    if path.is_file() and path.read_bytes().startswith(b"# soc_crg "):
        path.unlink()
    meta = out_dir / f"{name}_sdc_manifest.yaml"
    if meta.is_file() and f"sdc_file: {name}.sdc" in meta.read_text(encoding="utf-8"):
        meta.unlink()


def _portable_files(target, out_dir, emit_manifest):
    from .yaml_io import dump_yaml
    if isinstance(target, StitchedSoc):
        modes = target.mode_map.keys() or dict.fromkeys(r.mode.name for c in target.crgs for r in c.resolved_modes)
        modes = [(m, m) for m in modes]
        hier_key = target.scope_name
    else:
        modes = [(r.mode.name, r) for r in target.resolved_modes]
        hier_key = target.spec.config.crg_id
    default, manifest = _portable_view(target, None)
    resolved = [(default, manifest)] + [_portable_view(target, profile) for _, profile in modes]
    views = [v for v, _ in resolved]
    # Keep the default contract for each key, adding keys found only in named modes.
    manifest = dict(manifest, modes=[m for _, meta in resolved for m in meta["modes"]])

    def union(field, key):
        merged = {}
        for _, meta in resolved:
            for item in meta[field]:
                merged.setdefault(item[key], item)
        manifest[field] = list(merged.values())
        return merged

    inputs = union("clock_inputs", "port")
    domains = union("domains", "name")
    groups = union("exclusive_pairs", "name")
    union("hw_req_inputs", "port")
    internal = {k: i for k, i in inputs.items() if i.get("internal")}
    # Clear only this instance's missing exports, leaving sibling instances intact.
    for view, meta in resolved:
        for dom in sorted(domains.keys() - {d["name"] for d in meta["domains"]}):
            view["exports"].append(f"set ::CRG_DOMAIN_CLKS(${{_pfx}}{dom}) {{}}")
        for group in sorted(groups.keys() - {g["name"] for g in meta["exclusive_pairs"]}):
            view["controls"].append(f"unset -nocomplain ::CRG_EXCL_GROUPS(${{_pfx}}{group})")
        for port in sorted(internal.keys() - {i["port"] for i in meta["clock_inputs"] if i.get("internal")}):
            view["roots"].append(_clear_internal(port))

    required = [i["port"] for i in manifest["clock_inputs"] if not i.get("internal")]
    requests = [i["port"] for i in manifest["hw_req_inputs"]]
    block_pin = not isinstance(target, StitchedSoc) and any(
        i["source_pin_scope"] == "block_pin" for i in internal.values())
    exports = ["OUT_CLKS", "OUT_PERIOD", "CLK_PERIOD", "CLK_DOMAIN", "DOMAIN_CLKS",
               "EXPLICIT_ASYNC_PAIRS", "EXCL_GROUPS", "INTERNAL_ROOT_CLKS", "INTERNAL_ROOT_PERIOD"]
    if manifest["clken_outputs"]:
        exports.extend(["CLKEN_RATIO", "CLKEN_PARENT_CLKS"])
    header = [
        "# Modes: " + (", ".join(m["name"] for m in manifest["modes"]) or "default only"),
        "# Required Inputs (integrated): CRG_IN_CLKS(p) / CRG_IN_PERIOD(p) for " + (", ".join(required) or "none"),
        "# Optional Inputs: internal overrides " + (", ".join(internal) or "none"),
        "# Hardware request inputs: " + (", ".join(requests) or "none"),
        "# CRG_DEFER_EXCL_GROUPS (default 0), CRG_SYNC_PAIRS, CRG_DFT_MODE",
        "# Exported Globals: " + " ".join("::CRG_" + x for x in exports),
    ]
    if block_pin:
        header.append("# Optional CRG_BLK_HIER overrides the parent scope for internal block pins.")
    lines = [
        "# CRG_SDC_HIER / CRG_HIER unset or empty selects standalone. Otherwise provide CRG_IN_CLKS(port)",
        "# and CRG_IN_PERIOD(port) in ns. CRG_CLK_PREFIX prefixes derived clocks and exports.",
        "# Optional CRG_MODE, CRG_SYNC_PAIRS (input port pairs), CRG_DFT_MODE (1 for test).",
        "# Immune to CRG_HIER(<mod>) Tcl array defined by *_dont_touch.tcl in the same session.",
        "# In releases before v21.x clock latency may be included. Use physical bounds with --strict-async-groups.",
        'set _hier_in ""',
        'if {[info exists CRG_SDC_HIER] && ![array exists CRG_SDC_HIER]} {',
        '    set _hier_in $CRG_SDC_HIER',
        '} elseif {[info exists CRG_HIER] && ![array exists CRG_HIER]} {',
        '    set _hier_in $CRG_HIER',
        f'}} elseif {{[array exists CRG_HIER] && [info exists CRG_HIER({hier_key})]}} {{',
        f'    set _hier_in $CRG_HIER({hier_key})',
        '}',
        'set _standalone [expr {$_hier_in eq ""}]',
        'set _hier ""',
        'if {!$_standalone} {set _hier "[string trimright $_hier_in /]/"}',
        'set _defer_excl [expr {[info exists CRG_DEFER_EXCL_GROUPS] && $CRG_DEFER_EXCL_GROUPS}]',
        'set _pfx [expr {[info exists CRG_CLK_PREFIX] ? $CRG_CLK_PREFIX : ""}]',
        'if {[string first / $_pfx] >= 0} {error "CRG_CLK_PREFIX cannot contain /"}',
        'set _dft [expr {[info exists CRG_DFT_MODE] && $CRG_DFT_MODE}]',
        'set _mode [expr {[info exists CRG_MODE] ? $CRG_MODE : ""}]',
    ]
    cfg = target.crg_by_mod[target.entry_crg_id].spec.config if isinstance(target, StitchedSoc) else target.spec.config
    if block_pin:
        lines.extend([
            'set _blk [join [lrange [split [string trim $_hier /] /] 0 end-1] /]',
            'if {[info exists CRG_BLK_HIER]} {set _blk [string trim $CRG_BLK_HIER /]}',
            'if {$_blk ne ""} {append _blk /}',
        ])
    lines.append('if {$_mode eq ""} {')
    for index, view in enumerate(views):
        if index:
            key = modes[index - 1][0]
            lines.append(f'}} elseif {{[string equal -nocase $_mode "{key}"]}} {{')
        lines.append(f"    set _view {index}")
    lines.append('} else {error "Unknown CRG_MODE $_mode"}')

    def shared(section):
        # Preserve per-view order and multiplicity. A mode guard is needed
        # only where the complete command differs or a clock is gated off.
        members = defaultdict(list)
        for index, view in enumerate(views):
            seen = Counter()
            for cmd in view.get(section, ()):
                seen[cmd] += 1
                members[cmd, seen[cmd]].append(index)
        previous = None
        for (cmd, _), indices in members.items():
            guard = None if len(indices) == len(views) else indices
            if previous != guard:
                if previous is not None:
                    lines.append("}")
                if guard is not None:
                    lines.append("if {$_view in {" + " ".join(map(str, guard)) + "}} {")
            previous = guard
            lines.append(cmd)
        if previous is not None:
            lines.append("}")

    lines.append("# [1] Root clocks and integration parameters")
    shared("roots")
    lines.append("# [2] Internal generated clocks and clock exports")
    for level in sorted({k for view in views for k in view if isinstance(k, int)}):
        shared(level)
    shared("exports")
    lines.extend(["# [3] Functional propagation and boundary controls", "if {!$_dft} {"])
    shared("controls")
    lines.extend(["} else {", "    set ::CRG_EXPLICIT_ASYNC_PAIRS(${_pfx}all) {}"])
    for group in groups:
        lines.append(f"    unset -nocomplain ::CRG_EXCL_GROUPS(${{_pfx}}{group})")
    lines.extend(["}", "", "# [4] Standalone clock groups and default ceiling", "if {$_standalone} {"])
    if any(view["async"] for view in views):
        for view in views:
            view["table"] = ["\n".join(view["async"] or _async_table([]))]
        shared("table")
        lines.extend(_async_commands(cfg, f"grp_{manifest['module']}_async", portable=True))
    shared("boundary")
    lines.extend(["}", "# [5] Functional cell-to-cell and synchronizer bounds", "if {!$_dft} {"])
    shared("bounds")
    lines.extend(["}", "# Optional backend signoff review templates (commented by default)"])
    # Review templates are comments, not executable mode commands.
    lines.extend(dict.fromkeys(line for view in views for line in view["review"]))
    lines.extend(['# [6] Clear instance-local state',
                  'unset -nocomplain _hier_in _standalone _hier _blk _extra_pins _pfx _mode _view _dft _defer_excl _names _period _mc _mc_per _idx _gname _k _sw_csr _sw_rst'])
    name = manifest["module"]
    sdc = out_dir / manifest["sdc_file"]
    write_script(sdc, "\n".join([*header, _timing_text(lines, target), ""]))
    meta = out_dir / f"{name}_sdc_manifest.yaml"
    if emit_manifest:
        meta.write_text(dump_yaml(manifest), encoding="utf-8")
    else:
        meta.unlink(missing_ok=True)
    return [sdc, meta] if emit_manifest else [sdc]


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
class _BlockEmitState:
    extra_roots: dict[str, str] = field(default_factory=dict)
    root_targets: dict[str, str] = field(default_factory=dict)
    shared_pins: dict[tuple[str, str], list[str]] = field(default_factory=dict)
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


def _root_var_suffix(crg: AnalyzedCrg, src_name: str, always_hier: bool) -> str:
    """Unique override variable suffix for root source `src_name` (multi-instance safe)."""
    cfg = crg.spec.config
    if always_hier and cfg.mount_path:
        return f"{cfg.crg_id}_{src_name}"
    return src_name


def _collect_full_soc_root_vars(soc: StitchedSoc) -> list[tuple[str, str]]:
    """Return ordered `(var_suffix, desc)` for every non-TOP_IN, non-SCAN root clock across the SoC."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for c in soc.crgs:
        for s in c.spec.clk_sources:
            if s.src_type in {"TOP_IN", "SCAN"}:
                continue
            vid = _root_var_suffix(c, s.name, always_hier=True)
            if vid in seen:
                vid = f"{c.spec.config.crg_id}_{s.name}"
            seen.add(vid)
            out.append((vid, f"{c.spec.config.crg_id}.{s.name} ({s.src_type})"))
    return out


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
        gclk_default = f'"${{{clk_prefix_var}}}{gname}"' if clk_prefix_var else gname

        if lin.is_multi_var:
            # Multi-clock-safe TOP_IN propagation: handles both 1-clock string and N-clock list cleanly!
            list_var = f"_clks_{gname}"
            mc_list = lin.sdc_clk_name  # e.g. `$_clk_clk_sys_div4` or `$_clks_clk_cpu_bus__clk_sys_root`
            base_for_multi = f'"${{{clk_prefix_var}}}{pub_base}__${{_mc}}"' if clk_prefix_var else f'"{pub_base}__${{_mc}}"'
            lines.append(f"set {list_var} {{}}")
            lines.append(f"foreach _mc {mc_list} {{")
            lines.append(f"    set _gn [expr {{[llength {mc_list}] <= 1 ? {gclk_default} : {base_for_multi}}}]")
            lines.append(f"    create_generated_clock -name $_gn -source {src_pin} -master_clock $_mc {spec} -add {tgt_pin}")
            lines.append(f"    lappend {list_var} $_gn")
            lines.append("}")
            cexpr = _ClkExpr(token=f"${list_var}", is_list_var=True)
            st.async_groups[dom].append(cexpr)
            st.created_clk_exprs.append(cexpr)
            for (_, mgrp), b_idx in lin.mux_tags.items():
                mux_branch_clks[mgrp][b_idx].append(cexpr)
            out_lins.append(
                _SdcLineage(
                    sdc_clk_name=f"${list_var}",
                    root_source=lin.root_source,
                    async_group=dom,
                    freq_max=lin.freq_max / eff_div,
                    mux_tags=dict(lin.mux_tags),
                    is_tcl_var=True,
                    is_multi_var=True,
                )
            )
        else:
            mclk_tok = _clk_expr_of(lin, clk_prefix_var).token
            lines.append(_gen_clk_line(gclk_default, src_pin, mclk_tok, mode_kind, eff_div, tgt_pin))
            cexpr = _ClkExpr(token=gclk_default, is_list_var=False)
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
    used_root_vids: set[str] | None = None,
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

    if emit_prologue:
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
                inh_names = ", ".join(l.root_source if l.is_tcl_var else l.sdc_clk_name for l in ext_map[src.name])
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
            cexpr = _ClkExpr(token=cname, is_list_var=False)
            local_lineages[src.name] = [
                _SdcLineage(
                    sdc_clk_name=cname,
                    root_source=src.name,
                    async_group=dom,
                    freq_max=freq_mhz,
                    is_tcl_var=False,
                    is_multi_var=False,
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
                pins = [f"${{_cdc_hp_{mod}}}{src.name}", *fanout]
                targets = " ".join(f'"{pin}"' for pin in dict.fromkeys(pins))
                tgt_expr = f"[get_pins [list {targets}]]"
                lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {tgt_expr}")
                st.root_targets[cname] = tgt_expr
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
            if fanout and tgt_expr.startswith("[get_pins ") and src.source_pin.upper() in {"", "CRG_PIN"}:
                pins = ["/".join(filter(None, [h_var, src.name])), *fanout]
                targets = " ".join(f'"{pin}"' for pin in dict.fromkeys(pins))
                lines[-1] = lines[-1].replace(tgt_expr, f"[get_pins [list {targets}]]")
                st.root_targets[cname] = f"[get_pins [list {targets}]]"
            else:
                st.root_targets[cname] = tgt_expr
        port_pin_var[src.name] = tgt_expr
        cexpr = _ClkExpr(token=clk_name, is_list_var=False)
        local_lineages[src.name] = [
            _SdcLineage(
                sdc_clk_name=clk_name,
                root_source=cname,
                async_group=dom,
                freq_max=freq_mhz,
                is_tcl_var=False,
                is_multi_var=False,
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
                                is_tcl_var=lin.is_tcl_var,
                                is_multi_var=lin.is_multi_var,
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
                            is_tcl_var=lin.is_tcl_var,
                            is_multi_var=lin.is_multi_var,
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
            eff_div = mode_div_ovr.get(cname, node.div_min if node.sw_ctrl else node.div_default)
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

            if mode_profile is not None and cname in mode_div_ovr:
                eff_div = mode_div_ovr[cname]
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
                    is_tcl_var=lin.is_tcl_var,
                    is_multi_var=lin.is_multi_var,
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
                lines.extend(_emit_cbc_release_mcp_comments(crg, p_var, local_lineages, portable=False))
                lines.extend(_emit_half_cycle_div_review_comments(crg, p_var, local_lineages, portable=False))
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
    *,
    include_top_in: bool = True,
    include_root_overrides: bool = True,
    extra_vars: list[str] | None = None,
    hier_prefix: str = "",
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


def _reset_boundary(crgs: list[tuple[AnalyzedCrg, str]], soc: StitchedSoc | None = None, *, vc_cdc: bool = False) -> list[str]:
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
            elif not hp or (soc and crg.spec.config.crg_role == "TOP"):
                targets.append(f"[get_ports {src.name}]")
                cdc_names.append(src.name)
    if soc:
        for ep in soc.external_rst_ins:
            targets.append(f"[get_ports {ep.dst_signal}]")
            cdc_names.append(ep.dst_signal)
    if vc_cdc:
        if not cdc_names:
            return []
    elif not targets:
        return []
    cfg = soc.crg_by_mod[soc.entry_crg_id].spec.config if soc else crgs[0][0].spec.config
    others = ("[get_clocks -filter {NAME != vclk_async_rst} *]" if not vc_cdc and cfg.cdc_target_flow == "fpga"
              else "[remove_from_collection [all_clocks] [get_clocks vclk_async_rst]]")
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


def generate_func_sdc(crg: AnalyzedCrg, hier_prefix: str = "", *, vc_cdc: bool = False) -> str:
    cfg = crg.spec.config
    fname = f"{cfg.module_name}_vc_cdc.sdc" if vc_cdc else f"{cfg.module_name}_func.sdc"
    hp = hier_prefix.strip("/")
    p_str = "${_hp}" if vc_cdc else (f"{hp}/" if hp else "")
    always_hier = bool(hp)
    lines = _block_header(crg, fname, "Structural CDC" if vc_cdc else "Functional STA")
    if vc_cdc:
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
        vc_cdc=vc_cdc,
        is_stitched_cdc=False,
    )
    lines.extend(body)
    grp_lines = _emit_clock_groups_section(
        st.async_groups,
        st.phys_excl_groups,
        st.user_groups,
        f"grp_async_{cfg.module_name}",
        blocks=[(crg, hp, st.lineages)],
        vc_cdc=vc_cdc,
    )
    if grp_lines:
        lines.extend(["", "# 5. Clock Groups"])
        lines.extend(grp_lines)
    lines.extend(_reset_boundary([(crg, hp)], vc_cdc=vc_cdc))
    lines.extend(_emit_crg_all_clks_export(st.created_clk_exprs, st.async_groups))
    lines.append("")
    return "\n".join(lines) if vc_cdc else _timing_text(lines, crg)


def generate_mode_overlay_sdcs(crg: AnalyzedCrg, hier_prefix: str = "") -> list[tuple[str, str]]:
    """Generate independent, stateless MMMC Mode SDCs (SAME clock names as func.sdc!)."""
    if not crg.resolved_modes:
        return []
    cfg = crg.spec.config
    hp = hier_prefix.strip("/")
    p_str = f"{hp}/" if hp else ""
    always_hier = bool(hp)
    results: list[tuple[str, str]] = []
    for rm in crg.resolved_modes:
        ml = rm.mode.name.lower()
        fname = f"{cfg.module_name}_mode_{ml}.sdc"
        pll_desc = ", ".join(f"{k}={v:g}MHz" for k, v in rm.pll_overrides.items()) or "nominal"
        scope = f"Operating Mode '{rm.mode.name}' ({rm.mode.voltage_mv} mV | PLLs: {pll_desc})"
        lines = _block_header(crg, fname, scope)
        body, st = _emit_func_or_mode_body(
            crg,
            h_var=hp,
            p_var=p_str,
            clk_prefix_var="",
            always_hier=always_hier,
            mount_prefix=_block_mount_prefix(cfg, hp),
            mode_profile=rm,
        )
        lines.extend(body)
        grp_lines = _emit_clock_groups_section(
            st.async_groups,
            st.phys_excl_groups,
            st.user_groups,
            f"grp_async_{cfg.module_name}",
            blocks=[(crg, hp, st.lineages)],
        )
        if grp_lines:
            lines.extend(["", "# 5. Clock Groups (Mode-Active Domains)"])
            lines.extend(grp_lines)
        lines.extend(_reset_boundary([(crg, hp)]))
        lines.extend(_emit_crg_all_clks_export(st.created_clk_exprs, st.async_groups))
        lines.append("")
        results.append((fname, _timing_text(lines, crg)))
    return results


# =============================================================================
# 3. Full-Chip / Partial-Scope Stitched SDCs (Track A Static + Track B Tcl)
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
    is_atspeed: bool = False,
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
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {p_expr}")
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} -add {q_expr}")

        st.root_targets[cname] = tgt_expr
        dom = rep.async_group or f"grp_{up_sig}"
        cexpr = _ClkExpr(token=cname, is_list_var=False)
        st.async_groups[dom].append(cexpr)
        st.created_clk_exprs.append(cexpr)

        lin = _SdcLineage(
            sdc_clk_name=cname,
            root_source=cname,
            async_group=dom,
            freq_max=rep.freq_mhz_max,
            is_tcl_var=False,
            is_multi_var=False,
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
    shared_ext_lin, shared_ext_pin = _emit_shared_external_clocks(soc, lines, used_names, st, is_atspeed=False, vc_cdc=vc_cdc)
    entry_flow = soc.crg_by_mod[soc.entry_crg_id].spec.config.cdc_target_flow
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
                root_targets=st.root_targets, shared_pins=st.shared_pins, portable=st.portable,
                generated=st.generated, async_groups=st.async_groups,
                phys_excl_groups=st.phys_excl_groups,
                mux_branch_clks=st.mux_branch_clks,
                user_groups=st.user_groups,
                created_clk_exprs=st.created_clk_exprs,
            )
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
                    root_targets=st.root_targets, shared_pins=st.shared_pins, portable=st.portable,
                    generated=st.generated, async_groups=st.async_groups,
                    phys_excl_groups=st.phys_excl_groups,
                    mux_branch_clks=st.mux_branch_clks,
                    user_groups=st.user_groups,
                    created_clk_exprs=st.created_clk_exprs,
                )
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
        return "\n".join(lines) if vc_cdc else _timing_text(lines, soc)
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
    return "\n".join(lines) if vc_cdc else _timing_text(lines, soc)


def generate_full_soc_sdc(soc: StitchedSoc) -> str:
    return _generate_full_soc_func_or_mode(soc, mode_name=None)


def generate_full_soc_mode_sdcs(soc: StitchedSoc) -> list[tuple[str, str]]:
    """Generate independent, stateless MMMC Operating Mode SDCs (`<scope>_mode_<m>.sdc`)."""
    pfx = soc.scope_name
    if soc.mode_map:
        mode_names = list(soc.mode_map.keys())
    else:
        mode_names = []
        for c in soc.crgs:
            for rm in c.resolved_modes:
                if rm.mode.name not in mode_names:
                    mode_names.append(rm.mode.name)
    return [(f"{pfx}_mode_{m.lower()}.sdc", _generate_full_soc_func_or_mode(soc, mode_name=m)) for m in mode_names]


def _emit_integ_func_or_mode_tcl(
    lines: list[str],
    crgs: list[AnalyzedCrg],
    rel_hier_by_crg: dict[str, str],
    rel_bh_by_crg: dict[str, str],
    clock_links: list,
    reset_links: list,
    mode_lookup: dict[str, ResolvedMode] | None,
    pfx_id: str,
    indent: str = "        ",
    single_block_rel_bh: str = "",
    target_flow: str | None = None,
) -> None:
    """Emit Tcl body inside apply_<scope>_crg_sdc for functional or a specific operating mode."""
    links_by_dst: dict[tuple[str, str], tuple[str, str]] = {
        (lk.dst_crg, lk.dst_signal): (lk.src_crg, lk.src_signal) for lk in clock_links
    }
    stitched_rsts_by_crg: dict[str, set[str]] = defaultdict(set)
    for lk in reset_links:
        if not lk.is_shared_root:
            stitched_rsts_by_crg[lk.dst_crg].add(lk.dst_signal)

    phys_excl_vars: list[tuple[str, list[str]]] = []
    dom_root_vars: dict[str, list[str]] = defaultdict(list)
    def track_generated(node, cid):
        # A parent list may span multiple domains after EXPAND. Track each actual master.
        if node.async_group:
            domain = f"{cid}__{node.async_group}" if is_multi else node.async_group
            dom_root_vars.setdefault(domain, [])
            lines.append(f"{indent}    set _owner($_gn) {domain}")
        else:
            lines.append(f"{indent}    if {{[info exists _owner($_mc)]}} {{set _owner($_gn) $_owner($_mc)}}")
        lines.append(f"{indent}    if {{[info exists _owner($_gn)]}} {{lappend _exact($_owner($_gn)) $_gn}}")

    user_grp_specs: list[tuple[str, str, list[list[str]]]] = []
    all_lins_by_crg: dict[str, dict[str, list[_SdcLineage]]] = {}
    used_names: set[str] = set()

    def _dedup_name(cid_k: str, base_n: str) -> str:
        cand = base_n
        if cand in used_names:
            cand = f"{cid_k}_{base_n}"
        used_names.add(cand)
        return cand

    crg_order_idx = {c.spec.config.crg_id: idx for idx, c in enumerate(crgs)}
    any_bidir = any(
        crg_order_idx.get(lk.src_crg, 0) > crg_order_idx.get(lk.dst_crg, 0)
        for lk in clock_links
    )
    done_srcs_i: dict[str, set[str]] = {c.spec.config.crg_id: set() for c in crgs}
    done_nodes_i: dict[str, set[str]] = {c.spec.config.crg_id: set() for c in crgs}
    done_ep_i: set[str] = set()
    nclk_vars_by_crg: dict[str, dict[str, str]] = {c.spec.config.crg_id: {} for c in crgs}
    npin_exprs_by_crg: dict[str, dict[str, str]] = {c.spec.config.crg_id: {} for c in crgs}
    lins_by_crg_i: dict[str, dict[str, list[_SdcLineage]]] = {c.spec.config.crg_id: {} for c in crgs}

    for _wave_i in range((len(clock_links) + len(crgs) + 2) if any_bidir else 1):
      prev_prog_i = (
          sum(len(v) for v in done_srcs_i.values())
          + sum(len(v) for v in done_nodes_i.values())
          + len(done_ep_i)
      )
      for c in crgs:
        cid = c.spec.config.crg_id
        if cid in done_ep_i:
            continue
        is_first_i = not done_srcs_i[cid] and not done_nodes_i[cid]
        cfg = c.spec.config
        rel_h = rel_hier_by_crg.get(cid, "")
        rel_bh = rel_bh_by_crg.get(cid, "")
        is_multi = bool(cfg.mount_path) and len(crgs) > 1
        rm = mode_lookup.get(cid) if mode_lookup is not None else None
        pll_ovr = rm.pll_overrides if rm is not None else {}
        mode_mux_locks = rm.mux_locks if rm is not None else {}
        mode_div_ovr = rm.div_overrides if rm is not None else {}
        mode_off = set(rm.gated_off) if rm is not None else set()

        def _rpin(rp: str) -> str:
            return f"{rel_h}/{rp}" if rel_h else rp

        node_clk_vars = nclk_vars_by_crg[cid]
        node_pin_exprs = npin_exprs_by_crg[cid]
        local_lins = lins_by_crg_i[cid]

        if is_first_i:
            lines.append(f"{indent}# --- CRG: {cid} ({cfg.module_name}) ---")
            for dft_sig in (
                cfg.dft_scan_mode, cfg.dft_atpg_mode, cfg.dft_atspeed_mode, cfg.dft_scan_en,
                cfg.dft_cg_en, cfg.dft_occ_bypass, cfg.dft_pll_bypass, cfg.dft_rst_bypass,
            ):
                lines.append(f'{indent}set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rpin(dft_sig)}"]]')

        for src in c.spec.clk_sources:
            if src.src_type == "SCAN" or src.name in done_srcs_i[cid]:
                continue
            freq_mhz = pll_ovr.get(src.name, src.freq_mhz_max)
            per = _fmt_period(freq_mhz)
            wf = _fmt_waveform(per, src.duty_cycle)
            v_clks = f"_clks_{cid}__{src.name}"

            if src.src_type == "TOP_IN" and (cid, src.name) in links_by_dst:
                src_cid, src_sig = links_by_dst[(cid, src.name)]
                if src_sig == "clk_obs_out":
                    lines.append(f"{indent}set {v_clks} {{}} ; # observation-only {src_cid}.clk_obs_out")
                    node_clk_vars[src.name] = v_clks
                    node_pin_exprs[src.name] = f'[_crg_pin_or_port [_crg_p $_hier "{_rpin(src.name)}"]]'
                    local_lins[src.name] = []
                    done_srcs_i[cid].add(src.name)
                    continue
                if any_bidir and src_sig not in all_lins_by_crg.get(src_cid, {}):
                    continue
                lines.append(f"{indent}set {v_clks} $_clks_{src_cid}__{src_sig}")
                node_clk_vars[src.name] = v_clks
                node_pin_exprs[src.name] = f'[_crg_pin_or_port [_crg_p $_hier "{_rpin(src.name)}"]]'
                up_lins = all_lins_by_crg.get(src_cid, {}).get(src_sig)
                if up_lins is not None:
                    local_lins[src.name] = list(up_lins)
                else:
                    local_lins[src.name] = [
                        _SdcLineage(sdc_clk_name=src_sig, root_source=src_sig, async_group=src.async_group, freq_max=freq_mhz)
                    ]
                done_srcs_i[cid].add(src.name)
                continue

            cname = src.name if (src.src_type == "TOP_IN" and src.name not in used_names) else (f"{cid}_{src.name}" if is_multi else src.name)
            if cname in used_names:
                cname = f"{cid}_{src.name}"
            used_names.add(cname)

            sp = src.source_pin.strip()
            if sp and "/" in sp:
                if single_block_rel_bh:
                    v_sp = f"_sp_{cid}__{src.name}"
                    lines.append(
                        f'{indent}set {v_sp} [expr {{($_hier_set || $_blk_hier_set) ? [_crg_p $_blk_hier "{sp}"] : "{single_block_rel_bh}/{sp}"}}]'
                    )
                    pin_expr = f'[_crg_pin_or_port ${v_sp}]'
                    det_expr = f'[_crg_p $_hier "{_rpin(src.name)}"]' if src.src_type == "TOP_IN" else f"${v_sp}"
                else:
                    pin_rel = f"{rel_bh}/{sp}" if rel_bh else sp
                    pin_expr = f'[_crg_pin_or_port [_crg_p $_hier "{pin_rel}"]]'
                    det_pin_rel = _rpin(src.name) if src.src_type == "TOP_IN" else pin_rel
                    det_expr = f'[_crg_p $_hier "{det_pin_rel}"]'
            else:
                pin_rel = _rpin(src.name)
                pin_expr = f'[_crg_pin_or_port [_crg_p $_hier "{pin_rel}"]]'
                det_expr = f'[_crg_p $_hier "{pin_rel}"]'
            node_pin_exprs[src.name] = pin_expr
            lines.append(f"{indent}set {v_clks} [_crg_detect_pin_clks {det_expr}]")
            lines.append(f"{indent}if {{[llength ${v_clks}] == 0}} {{")
            lines.append(f'{indent}    create_clock -name "${{_pfx}}{cname}" -period {per:.4f} -waveform {wf} {pin_expr}')
            lines.append(f'{indent}    set {v_clks} [list "${{_pfx}}{cname}"]')
            lines.append(f"{indent}}}")
            node_clk_vars[src.name] = v_clks
            dom_raw = src.async_group or f"grp_{cname}"
            dom = f"{cid}__{dom_raw}" if (is_multi and src.src_type != "TOP_IN") else dom_raw
            if src.src_type in {"PLL", "LOCAL_PLL", "OSC", "PAD"}:
                dom_root_vars[dom].append(v_clks)
                lines.append(f"{indent}foreach _root ${v_clks} {{set _owner($_root) {dom}; lappend _exact({dom}) $_root}}")
            local_lins[src.name] = [
                _SdcLineage(sdc_clk_name=cname, root_source=cname, async_group=dom, freq_max=freq_mhz)
            ]
            done_srcs_i[cid].add(src.name)

        for cname in c.clk_topo_order:
            if cname in done_nodes_i[cid]:
                continue
            node = c.clk_nodes_map[cname]
            if any_bidir and any(p not in node_clk_vars for p in node.parents):
                continue
            done_nodes_i[cid].add(cname)
            pub = _pub_name(c, cname)
            v_out = f"_clks_{cid}__{cname}"
            out_pin_rel = _rpin(_node_out_pin_rel(c, cname))
            out_pin_expr = f'[get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(out_pin_rel)}"]]'
            node_pin_exprs[cname] = out_pin_expr

            if node.cell_type in {"MUX", "GF_MUX"}:
                n_p = len(node.parents)
                if cname in mode_mux_locks:
                    sel_idx = mode_mux_locks[cname][0]
                    mux_mode = "LOCK"
                    active_idxs = [sel_idx]
                    excl_idxs = [i for i in range(n_p) if i != sel_idx]
                else:
                    mux_mode, active_idxs, excl_idxs = _resolve_mux_sta_policy(c, node, local_lins)
                for bi in excl_idxs:
                    if stop := _sense_stop_cmd(cfg, target_flow):
                        lines.append(f"{indent}{stop} {_tcl_pin(_rpin(_mux_stop(node, bi)))}")
                if mux_mode == "LOCK":
                    sel_idx = active_idxs[0]
                    for bi in range(n_p):
                        v = 1 if bi == sel_idx else 0
                        if bi or node.cell_type == "GF_MUX":
                            lines.append(f'{indent}set_case_analysis {v} [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/sel_1hot[{bi}]"))}"]]')
                        if v == 0 and node.cell_type == "GF_MUX":
                            lines.append(f'{indent}set_case_analysis 0 {_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en"))}')
                    par = node.parents[sel_idx]
                    lines.append(f"{indent}set {v_out} ${node_clk_vars[par]}")
                    node_clk_vars[cname] = v_out
                    node_pin_exprs[cname] = node_pin_exprs[par]
                    local_lins[cname] = list(local_lins.get(par, []))
                else:
                    for bi in excl_idxs:
                        if bi or node.cell_type == "GF_MUX":
                            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/sel_1hot[{bi}]"))}"]]')
                        if node.cell_type == "GF_MUX":
                            lines.append(f'{indent}set_case_analysis 0 {_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en"))}')
                    lines.append(f"{indent}set {v_out} {{}}")
                    branch_vars: list[str] = []
                    out_lins: list[_SdcLineage] = []
                    for bi in active_idxs:
                        par = node.parents[bi]
                        vb = f"_clks_{cid}__{cname}__b{bi}"
                        gname_base = _dedup_name(cid, f"{cid}_{pub}_mux_b{bi}" if is_multi else f"{pub}_mux_b{bi}")
                        lines.append(f"{indent}set {vb} {{}}")
                        lines.append(f"{indent}set _idx_b 0")
                        lines.append(f"{indent}foreach _mc ${node_clk_vars[par]} {{")
                        lines.append(f'{indent}    set _gn "${{_pfx}}{gname_base}_${{_idx_b}}"')
                        lines.append(f'{indent}    create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc -divide_by 1 -add {out_pin_expr}')
                        lines.append(f"{indent}    lappend {vb} $_gn")
                        lines.append(f"{indent}    set _mux_tags($_gn) [list {vb}]")
                        lines.append(f"{indent}    lappend {v_out} $_gn")
                        track_generated(node, cid)
                        lines.append(f"{indent}    if {{[info exists _mux_tags($_mc)]}} {{")
                        lines.append(f"{indent}        foreach _tag $_mux_tags($_mc) {{lappend $_tag $_gn; lappend _mux_tags($_gn) $_tag}}")
                        lines.append(f"{indent}    }}")
                        lines.append(f"{indent}    incr _idx_b")
                        lines.append(f"{indent}}}")
                        branch_vars.append(vb)
                        p_lins = local_lins.get(par, [])
                        out_lins.extend(p_lins)
                    if len(branch_vars) >= 2:
                        mgrp = f"grp_mux_{cid}_{cname}" if len(crgs) > 1 else f"grp_mux_{cname}"
                        phys_excl_vars.append((mgrp, branch_vars))
                    node_clk_vars[cname] = v_out
                    local_lins[cname] = out_lins
                continue

            if node.cell_type in {"ICG", "SYNC_DIV"} and (
                cname in mode_off or (node.channel_name and node.channel_name in mode_off)
            ):
                if node.cell_type == "SYNC_DIV" and cname in c.sync_div_by_clk:
                    if node.icg_sw_ctrl:
                        grp, ch_idx = c.sync_div_by_clk[cname]
                        if stop := _sense_stop_cmd(cfg, target_flow):
                            lines.append(f"{indent}{stop} {_tcl_pin(_rpin(_sync_stop(grp, ch_idx)))}")
                        if cname in c.clk_anchor_inst:
                            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_rpin(f"{c.clk_anchor_inst[cname]}/clk_in")}"]]')
                        else:
                            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_sync_grp_{grp.group_name}/clk_out[{ch_idx}]"))}"]]')
                        lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_sync_grp_{grp.group_name}/sw_clk_en[{ch_idx}]"))}"]]')
                        if node.hw_cg:
                            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_sync_grp_{grp.group_name}/hw_clk_req[{ch_idx}]"))}"]]')
                    else:
                        lines.append(f"{indent}# SYNC_DIV '{pub}' gated OFF upstream (no SW ICG; skip constant pin case_analysis)")
                elif node.sw_ctrl or node.icg_sw_ctrl:
                    icg_rel = f"u_clk_tree/u_{cname}/en" if cname in c.cbc_by_clk else f"u_clk_tree/u_{cname}/u_icg/en"
                    if stop := _sense_stop_cmd(cfg, target_flow):
                        lines.append(f"{indent}{stop} {_tcl_pin(_rpin(icg_rel[:-2] + 'clk_in'))}")
                    lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_rpin(icg_rel)}"]]')
                else:
                    lines.append(f"{indent}# ICG '{pub}' gated OFF upstream (FIXED_ON; skip constant pin case_analysis)")
                lines.append(f"{indent}set {v_out} {{}}")
                node_clk_vars[cname] = v_out
                local_lins[cname] = []
                continue

            par = node.parents[0]
            if node.cell_type in {"DIV", "SYNC_DIV"}:
                eff_div = mode_div_ovr.get(cname, node.div_min if node.sw_ctrl else node.div_default)
                for value, pin in _div_cases(c, cname, eff_div):
                    lines.append(f"{indent}set_case_analysis {value} {_tcl_pin(_rpin(pin))}")
                mode_kind = _divider_kind(node, eff_div)
                spec_str = _gen_clk_spec(mode_kind, eff_div)
                gname_base = _dedup_name(cid, f"{cid}_{pub}" if is_multi else pub)
                lines.append(f"{indent}set {v_out} {{}}")
                lines.append(f"{indent}set _idx_d 0")
                lines.append(f"{indent}foreach _mc ${node_clk_vars[par]} {{")
                lines.append(f'{indent}    set _gn [expr {{$_idx_d == 0 ? "${{_pfx}}{gname_base}" : "${{_pfx}}{gname_base}_${{_idx_d}}"}}]')
                lines.append(f"{indent}    create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc {spec_str} -add {out_pin_expr}")
                lines.append(f"{indent}    lappend {v_out} $_gn")
                track_generated(node, cid)
                lines.append(f"{indent}    if {{[info exists _mux_tags($_mc)]}} {{")
                lines.append(f"{indent}        foreach _tag $_mux_tags($_mc) {{lappend $_tag $_gn; lappend _mux_tags($_gn) $_tag}}")
                lines.append(f"{indent}    }}")
                lines.append(f"{indent}    incr _idx_d")
                lines.append(f"{indent}}}")
                node_clk_vars[cname] = v_out
                par_lins = local_lins.get(par, [])
                if node.async_group:
                    ov_dom = f"{cid}__{node.async_group}" if is_multi else node.async_group
                    local_lins[cname] = [
                        _SdcLineage(sdc_clk_name=gname_base, root_source=pl.root_source, async_group=ov_dom, freq_max=pl.freq_max / max(1, eff_div))
                        for pl in par_lins
                    ]
                else:
                    local_lins[cname] = [
                        _SdcLineage(sdc_clk_name=gname_base, root_source=pl.root_source, async_group=pl.async_group, freq_max=pl.freq_max / max(1, eff_div))
                        for pl in par_lins
                    ]
            elif node.cell_type == "INV":
                gname_base = _dedup_name(cid, f"{cid}_{pub}" if is_multi else pub)
                lines.append(f"{indent}set {v_out} {{}}")
                lines.append(f"{indent}set _idx_i 0")
                lines.append(f"{indent}foreach _mc ${node_clk_vars[par]} {{")
                lines.append(f'{indent}    set _gn [expr {{$_idx_i == 0 ? "${{_pfx}}{gname_base}" : "${{_pfx}}{gname_base}_${{_idx_i}}"}}]')
                lines.append(f"{indent}    create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc -divide_by 1 -invert -add {out_pin_expr}")
                lines.append(f"{indent}    lappend {v_out} $_gn")
                track_generated(node, cid)
                lines.append(f"{indent}    if {{[info exists _mux_tags($_mc)]}} {{")
                lines.append(f"{indent}        foreach _tag $_mux_tags($_mc) {{lappend $_tag $_gn; lappend _mux_tags($_gn) $_tag}}")
                lines.append(f"{indent}    }}")
                lines.append(f"{indent}    incr _idx_i")
                lines.append(f"{indent}}}")
                node_clk_vars[cname] = v_out
                par_lins = local_lins.get(par, [])
                if node.async_group:
                    ov_dom = f"{cid}__{node.async_group}" if is_multi else node.async_group
                    local_lins[cname] = [
                        _SdcLineage(sdc_clk_name=gname_base, root_source=pl.root_source, async_group=ov_dom, freq_max=pl.freq_max)
                        for pl in par_lins
                    ]
                else:
                    local_lins[cname] = list(par_lins)
            else:
                lines.append(f"{indent}set {v_out} ${node_clk_vars[par]}")
                node_clk_vars[cname] = v_out
                node_pin_exprs[cname] = node_pin_exprs[par]
                local_lins[cname] = list(local_lins.get(par, []))

        all_lins_by_crg[cid] = dict(local_lins)
        all_s_done = len(done_srcs_i[cid]) == sum(1 for s in c.spec.clk_sources if s.src_type != "SCAN")
        all_n_done = len(done_nodes_i[cid]) == len(c.clk_topo_order)
        if not (all_s_done and all_n_done):
            continue
        done_ep_i.add(cid)

        # Collect explicit [CLOCK_GROUPS] user rules
        for rule in c.spec.clock_groups:
            rel_flag = {
                "ASYNC": "-asynchronous",
                "LOGICAL_EXCL": "-logically_exclusive",
                "PHYSICAL_EXCL": "-physically_exclusive",
                "PHYS_EXCL": "-physically_exclusive",
            }[rule.relation]
            resolved_var_grps: list[list[str]] = []
            for clist in rule.groups:
                v_toks: list[str] = []
                for ref in clist:
                    vref = node_clk_vars.get(ref)
                    if vref and vref not in v_toks:
                        v_toks.append(vref)
                if v_toks:
                    resolved_var_grps.append(v_toks)
            if len(resolved_var_grps) >= 2:
                ug_name = f"{cid}_{rule.group_name}" if len(crgs) > 1 else rule.group_name
                user_grp_specs.append((ug_name, rel_flag, resolved_var_grps))

        stitched_r = stitched_rsts_by_crg.get(cid, set())
        for rsrc in c.spec.rst_sources:
            if rsrc.src_type == "TOP_IN" and rsrc.name in stitched_r:
                continue
            lines.append(f'{indent}set_false_path -through [_crg_pin_or_port [_crg_p $_hier "{_rpin(rsrc.name)}"]]')
        for pll in c.locked_plls:
            lines.append(f'{indent}set_false_path -through [_crg_pin_or_port [_crg_p $_hier "{_rpin(pll.name + "_lock")}"]]')
        if cfg.rst_mask_mode == "DEBUG_GATED" and c.rst_mask_sources:
            lines.append(f'{indent}set_false_path -through [_crg_pin_or_port [_crg_p $_hier "{_rpin("lcs_debug_en")}"]]')
        if cfg.enable_clk_obs and c.clk_obs_sources:
            obs_sel_w = max(1, (len(c.clk_obs_sources) - 1).bit_length())
            for bi in range(obs_sel_w):
                lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_clk_obs/obs_sel[{bi}]"))}"]]')
            if stop := _sense_stop_cmd(cfg, target_flow):
                lines.append(f'{indent}{stop} [get_pins -quiet [_crg_p $_hier "{_rpin("u_clk_tree/u_clk_obs/u_obs_in_icg/clk_in")}"]]')
            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_rpin("u_clk_tree/u_clk_obs/u_obs_in_icg/en")}"]]')
            lines.append(f'{indent}set_false_path -through [get_pins -quiet [_crg_p $_hier "{_rpin("u_clk_tree/u_clk_obs/clk_obs_out")}"]]')
        lines.extend(_emit_reset_exceptions(c, "", tcl_hier_rel=rel_h, indent=indent))
      cur_prog_i = (
          sum(len(v) for v in done_srcs_i.values())
          + sum(len(v) for v in done_nodes_i.values())
          + len(done_ep_i)
      )
      if cur_prog_i == prev_prog_i or len(done_ep_i) == len(crgs):
          break

    # Internal EXPAND/SUBSET MUX physically_exclusive groups (include downstream generated clocks!)
    for mgrp, bvars in phys_excl_vars:
        lines.append(f"{indent}set _mux_b [list]")
        for bv in bvars:
            lines.append(f"{indent}if {{[llength ${bv}] > 0}} {{ lappend _mux_b ${bv} }}")
        for k in range(2, len(bvars) + 1):
            cond = "if" if k == 2 else "} elseif"
            lines.append(f"{indent}{cond} {{[llength $_mux_b] == {k}}} {{")
            grp_args = " ".join(
                f"-group [get_clocks -quiet [lindex $_mux_b {j}]]" for j in range(k)
            )
            lines.append(f'{indent}    set_clock_groups -name "${{_pfx}}{mgrp}" -physically_exclusive {grp_args}')
        lines.append(f"{indent}}}")

    # Explicit user [CLOCK_GROUPS] rules
    for ug_name, rel_flag, v_grps in user_grp_specs:
        lines.append(f"{indent}set _ug_b [list]")
        for vg in v_grps:
            c_expr = " ".join(f"${v}" for v in vg)
            lines.append(f"{indent}set _ug_one [concat {c_expr}]")
            lines.append(f"{indent}if {{[llength $_ug_one] > 0}} {{ lappend _ug_b $_ug_one }}")
        for k in range(2, len(v_grps) + 1):
            cond = "if" if k == 2 else "} elseif"
            lines.append(f"{indent}{cond} {{[llength $_ug_b] == {k}}} {{")
            grp_args = " ".join(f"-group [get_clocks -quiet [lindex $_ug_b {j}]]" for j in range(k))
            lines.append(f'{indent}    set_clock_groups -name "${{_pfx}}{ug_name}" {rel_flag} {grp_args}')
        lines.append(f"{indent}}}")

    # Full local async-domain ownership (PLL, LOCAL_PLL, OSC, PAD, and node async_group overrides!)
    for dom in sorted(dom_root_vars):
        lines.append(f"{indent}set _priv_dom_clks {{}}")
        lines.append(f"{indent}if {{[info exists _exact({dom})]}} {{set _priv_dom_clks $_exact({dom})}}")
        lines.append(f"{indent}if {{[llength $_priv_dom_clks] > 0}} {{")
        lines.append(f"{indent}    if {{$_defer_async}} {{")
        lines.append(f'{indent}        lappend ::CRG_DEFERRED_ASYNC_GROUPS [list "${{_pfx}}grp_{pfx_id}_{dom}_async" $_priv_dom_clks 0]')
        lines.append(f"{indent}    }} else {{")
        lines.append(f"{indent}        set _owned [get_clocks -quiet $_priv_dom_clks]")
        lines.append(f"{indent}        set _other [remove_from_collection [all_clocks] $_owned]")
        lines.append(f"{indent}        if {{[sizeof_collection $_owned] && [sizeof_collection $_other]}} {{")
        lines.append(f'{indent}            set_clock_groups -name "${{_pfx}}grp_{pfx_id}_{dom}_async" -asynchronous -group $_owned -group $_other')
        lines.append(f"{indent}        }}")
        lines.append(f"{indent}    }}")
        lines.append(f"{indent}}}")


def generate_top_integ_tcl(target: StitchedSoc | AnalyzedCrg, hier_prefix: str = "") -> str:
    """Emit Track B Top-Level Integration Tcl (`<scope>_top_integ.tcl`) for single or stitched CRGs."""
    is_stitched = isinstance(target, StitchedSoc)
    single_default_hier = ""
    single_default_bh = ""
    if is_stitched:
        pfx = target.scope_name
        crgs = target.crgs
        rel_hier_by_crg = dict(target.rel_hier_by_crg)
        rel_bh_by_crg = dict(target.rel_block_hier_by_crg)
        clock_links = list(target.clock_links)
        reset_links = list(target.reset_links)
        mode_map = dict(target.mode_map)
        mode_names = list(mode_map.keys()) if mode_map else []
        if not mode_names:
            for c in crgs:
                for rm in c.resolved_modes:
                    if rm.mode.name not in mode_names:
                        mode_names.append(rm.mode.name)
    else:
        crg = target
        pfx = crg.spec.config.module_name
        cid = crg.spec.config.crg_id
        crgs = [crg]
        hp_clean = hier_prefix.strip("/")
        single_default_hier = hp_clean
        single_default_bh = _block_mount_prefix(crg.spec.config, hp_clean)
        # Single-block helper puts default CRG instance path in $_hier (rel_hier="")
        # so passing -hier <custom_path> replaces it cleanly without double-prefixing,
        # and passing -hier "" targets bare top-level ports via _crg_pin_or_port!
        rel_hier_by_crg = {cid: ""}
        rel_bh_by_crg = {cid: ""}
        clock_links = []
        reset_links = []
        mode_map = {rm.mode.name: {cid: rm} for rm in crg.resolved_modes}
        mode_names = list(mode_map.keys())

    proc_safe = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in pfx)
    proc_base = proc_safe.removesuffix("_crg")

    lines = [
        "#==============================================================================",
        f"# File   : {pfx}_top_integ.tcl",
        "# Deprecated integration helper. Use the portable SDC for layered CDC timing.",
        f"# Scope  : Track B Top-Level SoC Integration Helper (scope={pfx})",
        "# Format : Pure Tcl (Synopsys PrimeTime/DC/FC + Cadence Tempus/Genus/Innovus)",
        "# Usage  :",
        f"#   source [file join $CRG_SDC_DIR {pfx}_top_integ.tcl]",
        f"#   apply_{proc_base}_crg_sdc -hier u_soc/u_sub -defer_async_groups",
        "#   apply_crg_deferred_async_groups",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
        "proc _crg_pin_or_port {path} {",
        '    if {[string first "/" $path] >= 0} {',
        "        return [get_pins -quiet $path]",
        "    }",
        "    return [get_ports -quiet $path]",
        "}",
        "",
        "proc _crg_detect_pin_clks {pin_path} {",
        "    set obj [_crg_pin_or_port $pin_path]",
        "    set res {}",
        '    if {$obj eq "" || [sizeof_collection $obj] == 0} { return $res }',
        "    set c_col [get_clocks -quiet -of_objects $obj]",
        '    if {$c_col ne "" && [sizeof_collection $c_col] > 0} {',
        "        foreach_in_collection c $c_col { lappend res [get_object_name $c] }",
        "    }",
        "    return $res",
        "}",
        "",
        "proc _crg_p {hier rel} {",
        '    set h [string trim $hier "/"]',
        '    set r [string trimleft $rel "/"]',
        '    if {$h eq ""} { return $r }',
        '    if {$r eq ""} { return $h }',
        '    return "${h}/${r}"',
        "}",
        "",
        f"proc apply_{proc_base}_crg_sdc {{args}} {{",
        f'    set _hier "{single_default_hier}"',
        f'    set _blk_hier "{single_default_bh}"',
        "    set _hier_set 0",
        "    set _blk_hier_set 0",
        '    set _mode ""',
        '    set _pfx  ""',
        "    set _defer_async 0",
        "    set _i 0",
        "    while {$_i < [llength $args]} {",
        "        set _arg [lindex $args $_i]",
        "        switch -- $_arg {",
        '            -hier               { incr _i; set _hier [lindex $args $_i]; set _hier_set 1 }',
        '            -block_hier         { incr _i; set _blk_hier [lindex $args $_i]; set _blk_hier_set 1 }',
        '            -mode               { incr _i; set _mode [string toupper [lindex $args $_i]] }',
        '            -prefix             { incr _i; set _pfx  [lindex $args $_i] }',
        "            -defer_async_groups { set _defer_async 1 }",
        '            default             { error "Unknown option $_arg in apply_' + proc_base + '_crg_sdc" }',
        "        }",
        "        incr _i",
        "    }",
        "    if {$_hier_set && !$_blk_hier_set} {",
        '        set _ht [string trim $_hier "/"]',
        '        set _si [string last "/" $_ht]',
        '        set _blk_hier [expr {$_si >= 0 ? [string range $_ht 0 [expr {$_si - 1}]] : ""}]',
        "    }",
        "",
        '    if {$_mode eq ""} {',
    ]
    entry_flow = (
        target.crg_by_mod[target.entry_crg_id].spec.config.cdc_target_flow
        if is_stitched else target.spec.config.cdc_target_flow
    )
    _emit_integ_func_or_mode_tcl(
        lines, crgs, rel_hier_by_crg, rel_bh_by_crg, clock_links, reset_links, None, proc_safe, indent="        ",
        single_block_rel_bh=single_default_bh, target_flow=entry_flow,
    )
    for mname in mode_names:
        ml_lookup = mode_map.get(mname) if mode_map else {
            c.spec.config.crg_id: next((r for r in c.resolved_modes if r.mode.name == mname), None)
            for c in crgs
        }
        clean_lookup = {k: v for k, v in (ml_lookup or {}).items() if v is not None}
        lines.append(f'    }} elseif {{$_mode eq "{mname.upper()}"}} {{')
        _emit_integ_func_or_mode_tcl(
            lines, crgs, rel_hier_by_crg, rel_bh_by_crg, clock_links, reset_links, clean_lookup, proc_safe, indent="        ",
            single_block_rel_bh=single_default_bh, target_flow=entry_flow,
        )
    lines.extend(
        [
            "    } else {",
            f'        error "Unknown -mode $_mode in apply_{proc_base}_crg_sdc"',
            "    }",
            "}",
            "",
            "proc apply_crg_deferred_async_groups {{extra_dom_map \"\"}} {",
            "    if {[info exists ::CRG_DEFERRED_ASYNC_GROUPS]} {",
            "        foreach item $::CRG_DEFERRED_ASYNC_GROUPS {",
            "            set gname [lindex $item 0]",
            "            set cnames [lindex $item 1]",
            "            set owned [get_clocks -quiet $cnames]",
            "            set other [remove_from_collection [all_clocks] $owned]",
            "            if {[sizeof_collection $owned] && [sizeof_collection $other]} {",
            "                set_clock_groups -name $gname -asynchronous -group $owned -group $other",
            "            }",
            "        }",
            "    }",
            "    foreach {_dom _clks} $extra_dom_map {",
            "        if {[llength $_clks] > 0} {",
            "            set owned [get_clocks -quiet $_clks]",
            "            set other [remove_from_collection [all_clocks] $owned]",
            "            if {[sizeof_collection $owned] && [sizeof_collection $other]} {",
            '                set_clock_groups -name "grp_crg_extra_${_dom}_async" -asynchronous -group $owned -group $other',
            "            }",
            "        }",
            "    }",
            "    set ::CRG_DEFERRED_ASYNC_GROUPS [list]",
            "}",
            "",
        ]
    )
    return _timing_text(lines, target)


def generate_dft_crg_case_tcl(target: StitchedSoc | AnalyzedCrg, hier_prefix: str = "") -> str:
    """Emit pure CRG-internal DFT case-analysis & exception helper for commercial DFT tools.

    Strictly omits clock definitions and clock groups so Tessent / Modus / TestMAX retain
    full clock ownership.
    """
    default_hier = ""
    if isinstance(target, StitchedSoc):
        pfx = target.scope_name
        crgs = target.crgs
        rel_hier_by_crg = dict(target.rel_hier_by_crg)
        entry_flow = target.crg_by_mod[target.entry_crg_id].spec.config.cdc_target_flow
    else:
        crg = target
        pfx = crg.spec.config.module_name
        cid = crg.spec.config.crg_id
        crgs = [crg]
        default_hier = hier_prefix.strip("/")
        rel_hier_by_crg = {cid: ""}
        entry_flow = crg.spec.config.cdc_target_flow

    proc_safe = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in pfx)
    lines: list[str] = [
        "#==============================================================================",
        f"# File   : {pfx}_dft_crg_case.tcl",
        f"# Scope  : Commercial DFT Internal CRG Case-Analysis & Exceptions (scope={pfx})",
        "# Tools  : Siemens Tessent / Cadence Genus+Modus / Synopsys DC+FC+TestMAX",
        "# Policy : Clock ownership remains with the commercial DFT tool (zero clock defs)",
        "# Usage  :",
        f"#   source [file join $CRG_CONSTRAINT_DIR {pfx}_dft_crg_case.tcl]",
        f"#   apply_{proc_safe}_dft_crg_case -hier u_soc/u_sub -mode stuckat",
        f"#   apply_{proc_safe}_dft_crg_case -hier u_soc/u_sub -mode stuckat_capture",
        f"#   apply_{proc_safe}_dft_crg_case -hier u_soc/u_sub -mode atspeed_shift -no_scan_en",
        f"#   apply_{proc_safe}_dft_crg_case -hier u_soc/u_sub -mode atspeed_capture",
        f"#   apply_{proc_safe}_dft_crg_case -hier u_soc/u_sub -mode mbist",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
        "if {[info procs _crg_p] eq \"\"} {",
        "    proc _crg_p {hier rel} {",
        '        set h [string trim $hier "/"]',
        '        set r [string trimleft $rel "/"]',
        '        if {$h eq ""} { return $r }',
        '        if {$r eq ""} { return $h }',
        '        return "${h}/${r}"',
        "    }",
        "}",
        "",
        "if {[info procs _crg_pin_or_port] eq \"\"} {",
        "    proc _crg_pin_or_port {path} {",
        '        if {[string first "/" $path] >= 0} {',
        "            return [get_pins -quiet $path]",
        "        }",
        "        return [get_ports -quiet $path]",
        "    }",
        "}",
        "",
        "proc _crg_dft_apply {cmd args} {",
        "    # Some pins disappear after mapping. Never broaden an exception by dropping an endpoint.",
        "    set prev {}",
        "    foreach arg $args {",
        '        if {[lsearch -exact {-from -through -to} $prev] >= 0 || ($cmd eq "set_sense" && $prev eq "-stop_propagation") || ($cmd in {set_case_analysis set_clock_sense} && $prev ne "")} {',
        '            if {[info commands sizeof_collection] eq "" || [catch {sizeof_collection $arg} n]} {',
        "                set n [llength $arg]",
        "            }",
        "            if {$n == 0} {",
        '                puts stderr "CRG warning: skipped $cmd with empty target after $prev"',
        "                return",
        "            }",
        "        }",
        "        set prev $arg",
        "    }",
        "    uplevel 1 [linsert $args 0 $cmd]",
        "}",
        "",
        f"proc apply_{proc_safe}_dft_crg_case {{args}} {{",
        f'    set _hier "{default_hier}"',
        '    set _mode "stuckat"',
        "    set _no_scan_en 0",
        "    set _i 0",
        "    while {$_i < [llength $args]} {",
        "        set _arg [lindex $args $_i]",
        "        switch -- $_arg {",
        "            -hier       { incr _i; set _hier [lindex $args $_i] }",
        "            -mode       { incr _i; set _mode [string tolower [lindex $args $_i]] }",
        "            -no_scan_en { set _no_scan_en 1 }",
        '            default     { error "Unknown option $_arg in apply_' + proc_safe + '_dft_crg_case" }',
        "        }",
        "        incr _i",
        "    }",
        '    if {$_mode ne "stuckat" && $_mode ne "stuckat_shift" && $_mode ne "stuckat_capture" && $_mode ne "atspeed_shift" && $_mode ne "atspeed_capture" && $_mode ne "mbist"} {',
        f'        error "Invalid -mode $_mode in apply_{proc_safe}_dft_crg_case (use stuckat, stuckat_shift, stuckat_capture, atspeed_shift, atspeed_capture, or mbist)"',
        "    }",
        "",
    ]

    for c in crgs:
        cid = c.spec.config.crg_id
        cfg = c.spec.config
        rel_h = rel_hier_by_crg.get(cid, "")

        def _rp(s: str) -> str:
            return f"{rel_h}/{s}" if rel_h else s

        lines.extend(
            [
                f"    # --- CRG: {cid} ({cfg.module_name}, dft_occ_mode={cfg.dft_occ_mode}) ---",
                f'    _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_mode)}"]]',
                f'    _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_cg_en)}"]]',
                f'    _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_rst_bypass)}"]]',
                f'    _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_rst_n)}"]]',
                f'    _crg_dft_apply set_false_path -through [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_rst_n)}"]]',
                '    if {$_mode eq "stuckat" || $_mode eq "stuckat_shift"} {',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                '    } elseif {$_mode eq "stuckat_capture"} {',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                '    } elseif {$_mode eq "atspeed_shift"} {',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
            ]
        )
        if cfg.dft_occ_mode == "INTERNAL":
            for n in c.spec.clk_nodes:
                if n.cell_type == "OCC":
                    fast = _rp(f"u_clk_tree/u_{n.name}/u_occ_fast_icg")
                    scan = _rp(f"u_clk_tree/u_{n.name}/u_occ_scan_icg")
                    lines.extend([
                        *([f'        _crg_dft_apply {stop} [get_pins -quiet [_crg_p $_hier "{fast}/clk_in"]]'] if (stop := _sense_stop_cmd(cfg, entry_flow)) else []),
                        f'        _crg_dft_apply set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{fast}/en"]]',
                        f'        _crg_dft_apply set_case_analysis 1 [get_pins -quiet [_crg_p $_hier "{scan}/en"]]',
                    ])
        lines.extend(
            [
                '    } elseif {$_mode eq "mbist"} {',
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                "    } else {",
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        _crg_dft_apply set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                *[
                    f'        _crg_dft_apply {cmd} [get_pins -quiet [_crg_p $_hier "{_rp(f"u_clk_tree/u_{n.name}/u_occ_scan_icg/{pin}")}"]]'
                    for n in c.spec.clk_nodes if cfg.dft_occ_mode == "INTERNAL" and n.cell_type == "OCC"
                    for cmd, pin in ((_sense_stop_cmd(cfg, entry_flow), "clk_in"), ("set_case_analysis 0", "en"))
                    if cmd
                ],
                "    }",
                '    if {$_mode eq "atspeed_shift" || $_mode eq "atspeed_capture" || $_mode eq "mbist"} {',
                *[
                    f'        _crg_dft_apply set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(pll.name + "_lock")}"]]'
                    for pll in c.locked_plls
                ],
                "    }",
                '    if {$_mode eq "atspeed_capture" || $_mode eq "mbist"} {',
            ]
        )
        for cname in c.clk_topo_order:
            node = c.clk_nodes_map[cname]
            if node.cell_type in {"MUX", "GF_MUX"}:
                as_idx = _atspeed_sel_for_mux(c, node.parents)
                for bi in range(len(node.parents)):
                    val = 1 if bi == as_idx else 0
                    if bi or node.cell_type == "GF_MUX":
                        lines.append(
                            f'        _crg_dft_apply set_case_analysis {val} [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rp(f"u_clk_tree/u_{cname}/sel_1hot[{bi}]"))}"]]'
                    )
                    if val == 0:
                        if stop := _sense_stop_cmd(cfg, entry_flow):
                            lines.append(f"        _crg_dft_apply {stop} {_tcl_pin(_rp(_mux_stop(node, bi)))}")
                    if val == 0 and node.cell_type == "GF_MUX":
                        lines.append(
                            f'        _crg_dft_apply set_case_analysis 0 {_tcl_pin(_rp(f"u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en"))}'
                        )
            elif node.cell_type in {"DIV", "SYNC_DIV"}:
                eff_div = 1 if node.cell_type == "DIV" and node.sw_ctrl and node.div_min == 1 else node.div_default
                for value, pin in _div_cases(c, cname, eff_div):
                    lines.append(f"        _crg_dft_apply set_case_analysis {value} {_tcl_pin(_rp(pin))}")
        for exception in _emit_reset_exceptions(c, "", tcl_hier_rel=rel_h, dft=True):
            prefix = "" if exception.startswith(("#", "if {")) else "_crg_dft_apply "
            lines.append(f"        {prefix}{exception}")
        lines.append("    }")

        if cfg.enable_clk_obs and c.clk_obs_sources:
            obs_sel_w = max(1, (len(c.clk_obs_sources) - 1).bit_length())
            for bi in range(obs_sel_w):
                lines.append(
                    f'    _crg_dft_apply set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rp(f"u_clk_tree/u_clk_obs/obs_sel[{bi}]"))}"]]'
                )
            if stop := _sense_stop_cmd(cfg, entry_flow):
                lines.append(f'    _crg_dft_apply {stop} [get_pins -quiet [_crg_p $_hier "{_rp("u_clk_tree/u_clk_obs/u_obs_in_icg/clk_in")}"]]')
            lines.append(f'    _crg_dft_apply set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_rp("u_clk_tree/u_clk_obs/u_obs_in_icg/en")}"]]')
            lines.append(f'    _crg_dft_apply set_false_path -through [get_pins -quiet [_crg_p $_hier "{_rp("u_clk_tree/u_clk_obs/clk_obs_out")}"]]')

        lines.append("")

    lines.append("}")
    lines.append("")
    return _timing_text(lines, target) + "\n"


# =============================================================================
# Writers
# =============================================================================

def write_sdc_files(crg: AnalyzedCrg, out_dir: Path, hier_prefix: str = "", *, emit_manifest=True, legacy_sdc=False) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    mod = crg.spec.config.module_name
    p_func = out_dir / f"{mod}_func.sdc"
    p_integ = out_dir / f"{mod}_top_integ.tcl"

    for stale in (
        "crg_sdc_utils.tcl",
        "clk_name_map.tcl",
        f"{mod}_cdc_skew.sdc",
        f"{mod}_scan_stuckat.sdc",
        f"{mod}_scan_atspeed.sdc",
        f"{mod}_scan_atspeed_shift.sdc",
    ):
        sp = out_dir / stale
        if sp.exists():
            sp.unlink()

    sha = get_active_spec_sha256() or compute_spec_sha256(crg.spec.source_file)
    with provenance_context(sha):
        p_vc = out_dir / f"{mod}_vc_cdc.sdc"
        write_script(p_vc, generate_func_sdc(crg, hier_prefix, vc_cdc=True))
        if not legacy_sdc:
            files = _portable_files(crg, out_dir, emit_manifest)
            for old in (p_func, p_integ, *out_dir.glob(f"{mod}_mode_*.sdc")):
                if old.is_file() and old.read_bytes().startswith(b"# soc_crg "):
                    old.unlink()
            return [*files, p_vc]
        _remove_portable(out_dir, mod)
        functional = generate_func_sdc(crg, hier_prefix=hier_prefix)
        write_script(p_func, functional)
        write_script(p_integ, generate_top_integ_tcl(crg, hier_prefix=hier_prefix))

        written = [p_func, p_integ, p_vc]
        for fname, content in generate_mode_overlay_sdcs(crg, hier_prefix=hier_prefix):
            mp = out_dir / fname
            write_script(mp, content)
            written.append(mp)
        return written


def write_full_soc_sdcs(soc: StitchedSoc, out_dir: Path, *, emit_manifest=True, legacy_sdc=False) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    pfx = soc.scope_name
    for stale in (
        "crg_sdc_utils.tcl",
        "clk_name_map.tcl",
        f"{pfx}_cdc_skew.sdc",
        f"{pfx}_scan_stuckat.sdc",
        f"{pfx}_scan_atspeed.sdc",
        f"{pfx}_scan_atspeed_shift.sdc",
    ):
        sp = out_dir / stale
        if sp.exists():
            sp.unlink()

    p_func = out_dir / f"{pfx}_func.sdc"
    p_integ = out_dir / f"{pfx}_top_integ.tcl"

    sha = get_active_spec_sha256() or compute_soc_provenance(soc.crgs)[0]
    with provenance_context(sha):
        p_vc = out_dir / f"{pfx}_vc_cdc.sdc"
        write_script(p_vc, _generate_full_soc_func_or_mode(soc, vc_cdc=True))
        if not legacy_sdc:
            files = _portable_files(soc, out_dir, emit_manifest)
            for old in (p_func, p_integ, *out_dir.glob(f"{pfx}_mode_*.sdc")):
                if old.is_file() and old.read_bytes().startswith(b"# soc_crg "):
                    old.unlink()
            return [*files, p_vc]
        _remove_portable(out_dir, pfx)
        functional = generate_full_soc_sdc(soc)
        write_script(p_func, functional)
        write_script(p_integ, generate_top_integ_tcl(soc))

        written = [p_func, p_integ, p_vc]
        for fname, content in generate_full_soc_mode_sdcs(soc):
            mp = out_dir / fname
            write_script(mp, content)
            written.append(mp)
        return written
