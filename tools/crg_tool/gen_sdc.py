"""Pure Standard SDC 2.1 Generator (PrimeTime, Tempus, DC, Genus, ICC2, FC, Innovus, SpyGlass, JG).

Architecture (Track A Pure Static SDC + Track B Top-Level Integration Tcl):
  - Track A (Per-Block & Full-Chip Static SDCs):
      * Zero `proc`, zero `eval`, zero `uplevel`, zero `get_attribute`, zero `sizeof_collection`.
      * All clock lineage resolution, MUX policy expansion, operating-mode retuning,
        multi-instance prefixing, and async/physically-exclusive clock grouping are
        computed deterministically in Python at generation time.
  - Per-Block Self-Contained SDCs (`<mod>/sdc/`):
      * `<mod>_func.sdc`               : Default functional STA (all clocks & policies visible directly)
      * `<mod>_mode_<name>.sdc`        : Independent, stateless MMMC mode SDCs with STABLE clock names
      * `<mod>_top_integ.tcl`          : Track B top-level integration helper (`apply_<mod>_crg_sdc`)
  - Full-Chip / Partial-Stitch SDCs (`soc_overview/sdc/`):
      * `<scope>_func.sdc`, `<scope>_mode_<name>.sdc`, `<scope>_top_integ.tcl`.
  - DFT Signoff Policy:
      * Test clock definitions and clock groups belong 100% to commercial DFT tools
        (Tessent / Modus / TestMAX). CRG delivers clockless `*_dft_crg_case.tcl`
        (supporting stuckat_shift, stuckat_capture, atspeed_shift, atspeed_capture, mbist).
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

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
    is_multi_inst = bool(cfg.instance_name)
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
# Pin, Clock-Token & List Formatting Helpers (Pure Standard SDC 2.1)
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


def _pin_get(p_var: str, rel_pin: str) -> str:
    """Return `[get_pins "<rel_hier/>rel/pin"]` with bus brackets safely escaped."""
    return f'[get_pins "{p_var}{_esc_tcl_pin(rel_pin)}"]'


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


def _false_path_port_or_pin(sig: str, h_var: str, p_var: str, always_hier: bool) -> str:
    if always_hier and h_var:
        return f'set_false_path -through [get_pins "{h_var}/{sig}"]'
    return f"set_false_path -from [get_ports {sig}]"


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


def _gen_clk_spec(mode_kind: str, div_n: int) -> str:
    if mode_kind == "comb":
        return "-combinational"
    if mode_kind == "inv":
        return "-divide_by 1 -invert"
    if mode_kind == "edges":
        return f"-edges {{1 2 {2 * div_n + 1}}}"
    return f"-divide_by {div_n}"


def _gen_clk_line(
    gclk_tok: str,
    src_pin_expr: str,
    mclk_tok: str,
    mode_kind: str,
    div_n: int,
    is_add: bool,
    tgt_pin_expr: str,
) -> str:
    add_s = " -add" if is_add else ""
    spec = _gen_clk_spec(mode_kind, div_n)
    return (
        f"create_generated_clock -name {gclk_tok} "
        f"-source {src_pin_expr} -master_clock {mclk_tok} "
        f"{spec}{add_s} {tgt_pin_expr}"
    )


def _emit_div_case_analysis(
    crg: AnalyzedCrg,
    cname: str,
    eff_div: int,
    p_var: str,
) -> list[str]:
    """Emit static mux case_analysis for dynamic `DIV` or `SYNC_50DUTY` at `eff_div`."""
    node = crg.clk_nodes_map[cname]
    out: list[str] = []
    if node.cell_type == "DIV" and node.sw_ctrl:
        if eff_div == 1:
            out.append(f"set_case_analysis 1 {_pin_get(p_var, f'u_clk_tree/u_{cname}/u_div_out_mux/sel')}")
        else:
            odd_v = 1 if (eff_div % 2 == 1) else 0
            out.append(f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_{cname}/u_div_out_mux/sel')}")
            out.append(f"set_case_analysis {odd_v} {_pin_get(p_var, f'u_clk_tree/u_{cname}/u_odd_even_mux/sel')}")
    elif node.cell_type == "SYNC_DIV" and node.sync_div_mode == "SYNC_50DUTY" and cname in crg.sync_div_by_clk:
        grp, ch_idx = crg.sync_div_by_clk[cname]
        base = f"u_clk_tree/u_sync_grp_{grp.group_name}/gen_sync_50duty/gen_ch[{ch_idx}]"
        if eff_div == 1:
            out.append(f"set_case_analysis 1 {_pin_get(p_var, f'{base}/u_div_mux/sel')}")
        else:
            odd_v = 1 if (eff_div % 2 == 1) else 0
            out.append(f"set_case_analysis 0 {_pin_get(p_var, f'{base}/u_div_mux/sel')}")
            out.append(f"set_case_analysis {odd_v} {_pin_get(p_var, f'{base}/u_odd_even_mux/sel')}")
    return out


def _emit_cdc_and_reset_exceptions(
    crg: AnalyzedCrg,
    p_var: str,
    *,
    tcl_hier_rel: str | None = None,
    indent: str = "",
) -> list[str]:
    """Emit pure standard SDC internal CDC / CSR-toggle-MCP / SW-reset exceptions (zero sizeof_collection)."""
    lines: list[str] = []

    def _fmt_pat(pat: str) -> str:
        if tcl_hier_rel is not None:
            rel = f"{tcl_hier_rel}/{pat}" if tcl_hier_rel else pat
            return f'[_crg_p $_hier "{rel}"]'
        return f'"{p_var}{pat}"'

    has_syncs = bool(
        crg.locked_plls
        or crg.cbc_bindings
        or any(n.cell_type == "GF_MUX" for n in crg.spec.clk_nodes)
        or any(n.cell_type == "ICG" and (n.sw_ctrl or n.hw_cg) for n in crg.spec.clk_nodes)
        or any(n.cell_type in {"DIV", "SYNC_DIV", "CLKEN"} and (n.sw_ctrl or n.icg_sw_ctrl or n.hw_cg) for n in crg.spec.clk_nodes)
        or (crg.spec.config.dft_occ_mode == "INTERNAL" and any(n.cell_type == "OCC" for n in crg.spec.clk_nodes))
        or (crg.spec.config.enable_clk_obs and bool(crg.clk_obs_sources))
        or crg.spec.config.apb_rst_name != crg.spec.config.por_rst_name
        or crg.rst_cause_sources
    )
    has_dyn_div = any(
        n.cell_type in {"DIV", "SYNC_DIV", "CLKEN"} and n.sw_ctrl for n in crg.spec.clk_nodes
    )
    has_sw_sync_rst = any(
        (not rn.is_cbc) and rn.rst_mode != "ASYNC_PASS" and rn.sync_clk.upper() != "ASYNC" and rn.sw_ctrl
        for rn in crg.spec.rst_nodes
    )

    if has_syncs:
        cfg_c = crg.spec.config
        sync_dst_periods: list[float] = []

        def _add_sync_dst(clk_n: str) -> None:
            pf = crg.clk_freq_max.get(clk_n)
            if pf and pf > 0:
                sync_dst_periods.append(_fmt_period(pf))

        _add_sync_dst(cfg_c.apb_clk_name)
        for cname_s in crg.clk_topo_order:
            ns = crg.clk_nodes_map[cname_s]
            if ns.cell_type == "GF_MUX":
                for p_s in ns.parents:
                    _add_sync_dst(p_s)
            elif ns.cell_type in {"DIV", "SYNC_DIV", "CLKEN"} and (ns.sw_ctrl or ns.icg_sw_ctrl or ns.hw_cg):
                if ns.parents:
                    _add_sync_dst(ns.parents[0])
            elif ns.cell_type == "ICG" and cname_s not in crg.cbc_by_clk and (ns.sw_ctrl or ns.hw_cg):
                if ns.parents:
                    _add_sync_dst(ns.parents[0])
            elif cfg_c.dft_occ_mode == "INTERNAL" and ns.cell_type == "OCC":
                if ns.parents:
                    _add_sync_dst(ns.parents[0])
        for cb_s in crg.cbc_bindings:
            _add_sync_dst(cb_s.parent_clk)

        min_sync_per = min(sync_dst_periods) if sync_dst_periods else 1.50
        cdc_max_delay = (
            min(1.50, max(0.25, round(min_sync_per, 2)))
            if sync_dst_periods
            else 1.50
        )
        cdc_pats = " ".join(
            _fmt_pat(pat)
            for pat in (
                "u_sync_*/u_sync_cell/D",
                "u_sync_*/*/*/u_sync_cell/D",
                "u_sync_*/s1_q*/D",
                "u_clk_tree/u_sync_*/u_sync_cell/D",
                "u_clk_tree/u_sync_*/*/*/u_sync_cell/D",
                "u_clk_tree/u_sync_*/s1_q*/D",
                "u_clk_tree/*/u_sync_*/u_sync_cell/D",
                "u_clk_tree/*/u_sync_*/*/*/u_sync_cell/D",
                "u_clk_tree/*/u_sync_*/s1_q*/D",
                "u_clk_tree/*/*/u_sync_*/u_sync_cell/D",
                "u_clk_tree/*/*/u_sync_*/*/*/u_sync_cell/D",
                "u_clk_tree/*/*/u_sync_*/s1_q*/D",
                "u_clk_tree/*/*/*/u_sync_*/u_sync_cell/D",
                "u_clk_tree/*/*/*/u_sync_*/*/*/u_sync_cell/D",
                "u_clk_tree/*/*/*/u_sync_*/s1_q*/D",
                "u_clk_tree/*/*/*/*/u_sync_*/u_sync_cell/D",
                "u_clk_tree/*/*/*/*/u_sync_*/*/*/u_sync_cell/D",
                "u_clk_tree/*/*/*/*/u_sync_*/s1_q*/D",
                "u_rst_tree/*/u_sync_*/u_sync_cell/D",
                "u_rst_tree/*/u_sync_*/*/*/u_sync_cell/D",
                "u_rst_tree/*/u_sync_*/s1_q*/D",
                "u_rst_tree/*/u_sync_*_d*/u_sync_cell/D",
                "u_rst_tree/*/u_sync_*_d*/*/*/u_sync_cell/D",
                "u_rst_tree/*/u_sync_*_d*/s1_q*/D",
                "u_rst_cause/u_sync_*/u_sync_cell/D",
                "u_rst_cause/u_sync_*/*/*/u_sync_cell/D",
                "u_rst_cause/u_sync_*/s1_q*/D",
            )
        )
        lines.extend(
            [
                f"{indent}# Internal 2-FF CDC synchronizer inputs (fastest dst period = {min_sync_per:.4f} ns -> budget = {cdc_max_delay:.2f} ns; matches ASIC u_sync_cell/D & RTL s1_q/D)",
                f"{indent}set_max_delay -datapath_only {cdc_max_delay:.2f} -from [all_clocks] -to [get_pins -quiet [list {cdc_pats}]]",
                f"{indent}set_false_path -hold -to [get_pins -quiet [list {cdc_pats}]]",
            ]
        )

    csr_pats = " ".join(
        _fmt_pat(pat)
        for pat in ("u_csr/*", "u_csr/*/*", "u_csr/*/*/*", "u_csr/*/*/*/*")
    )

    if has_dyn_div:
        dyn_dst_periods: list[float] = []
        for cname_d in crg.clk_topo_order:
            nd = crg.clk_nodes_map[cname_d]
            if nd.cell_type in {"DIV", "CLKEN", "SYNC_DIV"} and nd.sw_ctrl:
                for p_d in nd.parents:
                    pf = crg.clk_freq_max.get(p_d)
                    if pf and pf > 0:
                        dyn_dst_periods.append(_fmt_period(pf))
        tx_max_delay = min(1.50, max(0.25, round(min(dyn_dst_periods), 2))) if dyn_dst_periods else 1.50
        tx_buf_pats = _fmt_pat("div_tx_buf_*_q*")
        div_pats = " ".join(
            _fmt_pat(pat)
            for pat in ("u_clk_tree/*/*", "u_clk_tree/*/*/*", "u_clk_tree/*/*/*/*")
        )
        div_filt = (
            'is_sequential == true && '
            '(full_name =~ *div_act* || full_name =~ *div_active* || full_name =~ *clk_pos_q* '
            '|| full_name =~ *clken_q* || full_name =~ *is_div1_neg_q* || full_name =~ *is_odd_neg_q*)'
        )
        lines.extend(
            [
                f"{indent}# TX Shadow Buffer -> Divider toggle-handshake datapath budget (<= 2-FF toggle sync latency; safe intra- & inter-domain)",
                f'{indent}set_max_delay -datapath_only {tx_max_delay:.2f} -from [get_cells -quiet [list {tx_buf_pats}] -filter "is_sequential == true"] '
                f'-to [get_cells -quiet [list {div_pats}] -filter "{div_filt}"]',
                f'{indent}set_false_path -hold -from [get_cells -quiet [list {tx_buf_pats}] -filter "is_sequential == true"] '
                f'-to [get_cells -quiet [list {div_pats}] -filter "{div_filt}"]',
            ]
        )

    if has_sw_sync_rst:
        rst_pin_expr = f'[get_pins -quiet {_fmt_pat("u_rst_tree/*/rst_in_n")}]'
        lines.extend(
            [
                f"{indent}# SW async reset assertion into crg_rst_sync (preserves sync-deassertion Recovery/Removal)",
                f'{indent}set_false_path -from [get_cells -quiet [list {csr_pats}] -filter "is_sequential == true"] '
                f"-through {rst_pin_expr}",
            ]
        )

    return lines


def _emit_clock_groups_section(
    async_groups: dict[str, list[_ClkExpr]],
    phys_excl_groups: dict[str, list[list[_ClkExpr]]],
    user_groups: list[tuple[str, str, list[list[_ClkExpr]]]],
    async_grp_name: str,
    *,
    export_dom_prefix: str = "",
    prefix_var: str = "",
    guard_skip_vars: bool = False,
) -> list[str]:
    """Emit pure static `-physically_exclusive` and `-asynchronous` clock groups."""
    lines: list[str] = []

    non_empty_doms = [(dom, async_groups[dom]) for dom in sorted(async_groups) if async_groups[dom]]

    # 1. Build `-physically_exclusive` & non-async user groups
    phys_cmds: list[str] = []
    for gname in sorted(phys_excl_groups):
        b_lists = [b for b in phys_excl_groups[gname] if b]
        flat: list[str] = []
        has_dup = False
        for b in b_lists:
            for c in b:
                if c.token in flat:
                    has_dup = True
                flat.append(c.token)
        if len(b_lists) >= 2 and not has_dup:
            parts = [f"set_clock_groups -name {gname} -physically_exclusive"]
            for b in b_lists:
                parts.append(f"    -group [get_clocks -quiet {_fmt_clk_list_expr(b)}]")
            phys_cmds.append(" \\\n".join(parts))

    # 2. Classify explicit [CLOCK_GROUPS] user overrides (skip redundant -asynchronous covered by domains)
    clk_to_dom: dict[str, str] = {}
    for dom, clks in async_groups.items():
        for c in clks:
            clk_to_dom[c.token] = dom

    async_user_cmds: list[str] = []
    for ug_name, rel_flag, grp_lists in user_groups:
        non_empty = [g for g in grp_lists if g]
        if len(non_empty) < 2:
            continue
        covered = False
        if rel_flag == "-asynchronous" and clk_to_dom:
            dom_sets: list[set[str]] = []
            all_known = True
            for g in non_empty:
                ds: set[str] = set()
                for c in g:
                    if c.token not in clk_to_dom:
                        all_known = False
                        break
                    ds.add(clk_to_dom[c.token])
                if not all_known:
                    break
                dom_sets.append(ds)
            if all_known and len(dom_sets) >= 2:
                covered = all(
                    dom_sets[i].isdisjoint(dom_sets[j])
                    for i in range(len(dom_sets))
                    for j in range(i + 1, len(dom_sets))
                )
        if not covered:
            parts = [f"set_clock_groups -name {ug_name} {rel_flag}"]
            for g in non_empty:
                parts.append(f"    -group [get_clocks -quiet {_fmt_clk_list_expr(g)}]")
            cmd = " \\\n".join(parts)
            if rel_flag == "-asynchronous":
                async_user_cmds.append(cmd)
            else:
                phys_cmds.append(cmd)

    # 3. Build unified `-asynchronous` domain group
    async_cmds: list[str] = list(async_user_cmds)
    if len(non_empty_doms) >= 2:
        parts = [f"set_clock_groups -name {async_grp_name} -asynchronous"]
        for dom, clks in non_empty_doms:
            parts.append(f"    -group [get_clocks -quiet {_fmt_clk_list_expr(clks)}]")
        async_cmds.append(" \\\n".join(parts))

    lines.extend(phys_cmds)
    lines.extend(async_cmds)
    return lines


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
    if always_hier and cfg.instance_name:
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
    clk_prefix_var: str,
    is_multi_inst: bool,
    st: _BlockEmitState,
    mux_branch_clks: dict[str, dict[int, list[_ClkExpr]]],
    add_first: bool = False,
    gen_names_override: list[str] | None = None,
) -> list[_SdcLineage]:
    """Emit `create_generated_clock` for all incoming lineages (supporting both static & multi-clock TOP_IN!)."""
    node = crg.clk_nodes_map[cname]
    gen_names = gen_names_override if gen_names_override is not None else _make_gen_clk_names(pub_base, incoming, used, is_inv=is_inv)
    spec = _gen_clk_spec(mode_kind, eff_div)
    out_lins: list[_SdcLineage] = []

    for idx, (lin, gname) in enumerate(zip(incoming, gen_names)):
        dom = (f"{crg.spec.config.crg_id}__{node.async_group}" if is_multi_inst else node.async_group) if node.async_group else lin.async_group
        gclk_default = f'"${{{clk_prefix_var}}}{gname}"' if clk_prefix_var else gname

        if lin.is_multi_var:
            # Multi-clock-safe TOP_IN propagation: handles both 1-clock string and N-clock list cleanly!
            list_var = f"_clks_{gname}"
            mc_list = lin.sdc_clk_name  # e.g. `$_clk_clk_sys_div4` or `$_clks_clk_cpu_bus__clk_sys_root`
            base_for_multi = f'"${{{clk_prefix_var}}}{pub_base}__${{_mc}}"' if clk_prefix_var else f'"{pub_base}__${{_mc}}"'
            lines.append(f"set {list_var} {{}}")
            if idx == 0 and not add_first:
                lines.append("set _gi 0")
                lines.append(f"foreach _mc {mc_list} {{")
                lines.append(f"    set _gn [expr {{[llength {mc_list}] <= 1 ? {gclk_default} : {base_for_multi}}}]")
                lines.append("    if {$_gi == 0} {")
                lines.append(f"        create_generated_clock -name $_gn -source {src_pin} -master_clock $_mc {spec} {tgt_pin}")
                lines.append("    } else {")
                lines.append(f"        create_generated_clock -name $_gn -source {src_pin} -master_clock $_mc {spec} -add {tgt_pin}")
                lines.append("    }")
                lines.append(f"    lappend {list_var} $_gn")
                lines.append("    incr _gi")
                lines.append("}")
            else:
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
            lines.append(_gen_clk_line(gclk_default, src_pin, mclk_tok, mode_kind, eff_div, (idx > 0 or add_first), tgt_pin))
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
) -> tuple[list[str], _BlockEmitState]:
    """Emit pure standard SDC body for default Functional STA or a specific Operating Mode.

    Operating Mode SDCs keep the EXACT SAME clock names as functional SDC (MMMC convention).
    """
    cfg = crg.spec.config
    mod = cfg.crg_id
    is_multi_inst = bool(cfg.instance_name) and always_hier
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
            tgt_expr = _resolve_source_target(src.name, src.src_type, src.source_pin, h_var, mount_prefix, False)
            cname = src.name
            used.add(cname)
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {tgt_expr}")
            port_pin_var[src.name] = tgt_expr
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
                    lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_{cname}/sel_1hot[{bi}]')}")
                    if node.cell_type == "GF_MUX":
                        lines.append(
                            f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en')}"
                        )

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
                        tgt_pin=tgt_pin,
                        clk_prefix_var=clk_prefix_var,
                        is_multi_inst=is_multi_inst,
                        st=st,
                        mux_branch_clks=mux_branch_clks,
                        add_first=bool(incoming),
                        gen_names_override=b_names,
                    )
                    incoming.extend(out_lins)
            local_lineages[cname] = incoming
            continue

        incoming = []
        for p in node.parents:
            incoming.extend(local_lineages.get(p, []))

        if node.cell_type == "CLKEN":
            eff_div = mode_div_ovr.get(cname, node.div_min if node.sw_ctrl else node.div_default)
            clken_pin = _pin_get(p_var, f"u_clk_tree/u_{cname}/clken_out")
            clken_notes.append(
                f"# CLKEN '{pub}' (ratio=/{eff_div}, NOT a generated clock): apply on consumer FFs:\n"
                f"#   set_multicycle_path {eff_div} -setup -from $regs -to $regs\n"
                f"#   set_multicycle_path {max(1, eff_div - 1)} -hold  -from $regs -to $regs\n"
                f"#   set_multicycle_path 1 -setup -through {clken_pin} -to $regs\n"
                f"#   set_multicycle_path 0 -hold  -through {clken_pin} -to $regs"
            )
            local_lineages[cname] = list(incoming)
            continue

        if node.cell_type in {"DIV", "SYNC_DIV"}:
            if not incoming:
                lines.append(f"# Skipped generated clock for '{cname}' (upstream clock gated OFF)")
                local_lineages[cname] = []
                continue

            if mode_profile is not None and (pub in mode_off or cname in mode_off) and cname in crg.sync_div_by_clk:
                grp, ch_idx = crg.sync_div_by_clk[cname]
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

            lines.extend(_emit_div_case_analysis(crg, cname, eff_div, p_var))
            mode_kind = "comb" if eff_div == 1 else ("edges" if (node.cell_type == "SYNC_DIV" and node.sync_div_mode == "SYNC_ICG") else "div")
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
                tgt_pin=tgt_pin,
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
                tgt_pin=tgt_pin,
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
            lines.append(_false_path_port_or_pin(rsrc.name, h_var, p_var, always_hier))
        for pll in crg.locked_plls:
            lines.append(_false_path_port_or_pin(f"{pll.name}_lock", h_var, p_var, always_hier))
        if cfg.enable_clk_obs and crg.clk_obs_sources:
            obs_sel_w = max(1, (len(crg.clk_obs_sources) - 1).bit_length())
            for bi in range(obs_sel_w):
                lines.append(f"set_case_analysis 0 {_pin_get(p_var, f'u_clk_tree/u_clk_obs/obs_sel[{bi}]')}")
            lines.append(f"set_case_analysis 0 {_pin_get(p_var, 'u_clk_tree/u_clk_obs/u_obs_in_icg/en')}")
            lines.append(f"set_false_path -through {_pin_get(p_var, 'u_clk_tree/u_clk_obs/clk_obs_out')}")
        lines.extend(clken_notes)
        lines.extend(_emit_cdc_and_reset_exceptions(crg, p_var))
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
        "# Format : Pure Standard SDC 2.1 (Track A Static Container SDC, MMMC-stateless)",
        f"# Usage  : read_sdc {fname}   (or: source {fname})",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]


def generate_func_sdc(crg: AnalyzedCrg, hier_prefix: str = "") -> str:
    cfg = crg.spec.config
    fname = f"{cfg.module_name}_func.sdc"
    hp = hier_prefix.strip("/")
    p_str = f"{hp}/" if hp else ""
    always_hier = bool(hp)
    lines = _block_header(crg, fname, "Functional STA")
    body, st = _emit_func_or_mode_body(
        crg,
        h_var=hp,
        p_var=p_str,
        clk_prefix_var="",
        always_hier=always_hier,
        mount_prefix=_block_mount_prefix(cfg, hp),
        mode_profile=None,
    )
    lines.extend(body)
    grp_lines = _emit_clock_groups_section(
        st.async_groups,
        st.phys_excl_groups,
        st.user_groups,
        f"grp_async_{cfg.module_name}",
    )
    if grp_lines:
        lines.extend(["", "# 5. Clock Groups"])
        lines.extend(grp_lines)
    lines.extend(_emit_crg_all_clks_export(st.created_clk_exprs, st.async_groups))
    lines.append("")
    return "\n".join(lines)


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
        )
        if grp_lines:
            lines.extend(["", "# 5. Clock Groups (Mode-Active Domains)"])
            lines.extend(grp_lines)
        lines.extend(_emit_crg_all_clks_export(st.created_clk_exprs, st.async_groups))
        lines.append("")
        results.append((fname, "\n".join(lines)))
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
        "# Format : Pure Standard SDC 2.1 (Track A Static Container SDC, MMMC-stateless)",
        f"# Usage  : read_sdc {fname}   (or: source {fname})",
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
        pin_paths: list[str] = []
        seen_pins: set[str] = set()
        for ep in eps:
            dst_c = soc.crg_by_mod[ep.dst_crg]
            src_obj = dst_c.clk_sources_map.get(ep.dst_signal)
            sp = src_obj.source_pin if src_obj else ""
            st_type = src_obj.src_type if src_obj else "TOP_IN"
            rel_h = soc.rel_hier_by_crg.get(ep.dst_crg, "")
            rel_bh = soc.rel_block_hier_by_crg.get(ep.dst_crg, soc.mount_prefix_by_crg.get(ep.dst_crg, ""))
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

        per = _fmt_period(rep.freq_mhz_max)
        rep_src = soc.crg_by_mod[rep.dst_crg].clk_sources_map.get(rep.dst_signal)
        rep_duty = rep_src.duty_cycle if rep_src is not None else 50.0
        wf = _fmt_waveform(per, rep_duty)
        if port_names and not pin_paths:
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
            p_expr = f"[get_ports {port_names[0]}]" if len(port_names) == 1 else f"[get_ports [list {' '.join(port_names)}]]"
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} {p_expr}")
            if len(pin_paths) == 1:
                q_expr = f'[get_pins "{pin_paths[0]}"]'
            else:
                quoted_pins = " ".join(f'"{p}"' for p in pin_paths)
                q_expr = f"[get_pins [list {quoted_pins}]]"
            lines.append(f"create_clock -name {cname} -period {per:.4f} -waveform {wf} -add {q_expr}")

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


def _generate_full_soc_func_or_mode(soc: StitchedSoc, mode_name: str | None = None) -> str:
    pfx = soc.scope_name
    if mode_name is None:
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
    st = _BlockEmitState()
    shared_ext_lin, shared_ext_pin = _emit_shared_external_clocks(soc, lines, used_names, st, is_atspeed=False)
    lineages_by_crg: dict[str, dict[str, list[_SdcLineage]]] = {}

    if not soc.has_bidirectional_links:
        for c in soc.crgs:
            cid = c.spec.config.crg_id
            rel_h = soc.rel_hier_by_crg.get(cid, (c.spec.config.hier_instance or "").strip("/"))
            p_str = f"{rel_h}/" if rel_h else ""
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
            block_st = _BlockEmitState(
                async_groups=st.async_groups,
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
                p_str = f"{rel_h}/" if rel_h else ""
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
                block_st = _BlockEmitState(
                    async_groups=st.async_groups,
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

    grp_lines = _emit_clock_groups_section(
        st.async_groups,
        st.phys_excl_groups,
        st.user_groups,
        f"grp_{pfx}_async",
    )
    if grp_lines:
        lines.extend(
            [
                "#------------------------------------------------------------------------------",
                "# Unified Clock Groups (Physically Exclusive MUX Branches & Async Domains)",
                "#------------------------------------------------------------------------------",
            ]
        )
        lines.extend(grp_lines)
    lines.extend(_emit_crg_all_clks_export(st.created_clk_exprs, st.async_groups))
    lines.append("")
    return "\n".join(lines)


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
    dom_exact_vars: dict[str, list[str]] = defaultdict(list)
    split_parent_doms: set[str] = set()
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
        is_multi = bool(cfg.instance_name) and len(crgs) > 1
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
                dom_exact_vars[dom].append(v_clks)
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
                if mux_mode == "LOCK":
                    sel_idx = active_idxs[0]
                    for bi in range(n_p):
                        v = 1 if bi == sel_idx else 0
                        lines.append(f'{indent}set_case_analysis {v} [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/sel_1hot[{bi}]"))}"]]')
                        if v == 0 and node.cell_type == "GF_MUX":
                            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en"))}"]]')
                    par = node.parents[sel_idx]
                    lines.append(f"{indent}set {v_out} ${node_clk_vars[par]}")
                    node_clk_vars[cname] = v_out
                    node_pin_exprs[cname] = node_pin_exprs[par]
                    local_lins[cname] = list(local_lins.get(par, []))
                else:
                    for bi in excl_idxs:
                        lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/sel_1hot[{bi}]"))}"]]')
                        if node.cell_type == "GF_MUX":
                            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en"))}"]]')
                    lines.append(f"{indent}set {v_out} {{}}")
                    lines.append(f"{indent}set _mux_first 1")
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
                        lines.append(f"{indent}    if {{$_mux_first}} {{")
                        lines.append(f'{indent}        create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc -combinational {out_pin_expr}')
                        lines.append(f"{indent}        set _mux_first 0")
                        lines.append(f"{indent}    }} else {{")
                        lines.append(f'{indent}        create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc -combinational -add {out_pin_expr}')
                        lines.append(f"{indent}    }}")
                        lines.append(f"{indent}    lappend {vb} $_gn")
                        lines.append(f"{indent}    lappend {v_out} $_gn")
                        lines.append(f"{indent}    incr _idx_b")
                        lines.append(f"{indent}}}")
                        branch_vars.append(vb)
                        p_lins = local_lins.get(par, [])
                        for pl in p_lins:
                            dom_exact_vars[pl.async_group].append(vb)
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
                for ca_line in _emit_div_case_analysis(c, cname, eff_div, ""):
                    m_ca = re.match(r'^(set_case_analysis\s+\d+\s+)\[get_pins\s+"([^"]+)"\]$', ca_line)
                    if m_ca:
                        lines.append(f'{indent}{m_ca.group(1)}[get_pins -quiet [_crg_p $_hier "{_rpin(m_ca.group(2))}"]]')
                mode_kind = "comb" if eff_div == 1 else ("edges" if (node.cell_type == "SYNC_DIV" and node.sync_div_mode == "SYNC_ICG") else "div")
                spec_str = _gen_clk_spec(mode_kind, eff_div)
                gname_base = _dedup_name(cid, f"{cid}_{pub}" if is_multi else pub)
                lines.append(f"{indent}set {v_out} {{}}")
                lines.append(f"{indent}set _idx_d 0")
                lines.append(f"{indent}foreach _mc ${node_clk_vars[par]} {{")
                lines.append(f'{indent}    set _gn [expr {{$_idx_d == 0 ? "${{_pfx}}{gname_base}" : "${{_pfx}}{gname_base}_${{_idx_d}}"}}]')
                lines.append(f"{indent}    if {{$_idx_d == 0}} {{")
                lines.append(f"{indent}        create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc {spec_str} {out_pin_expr}")
                lines.append(f"{indent}    }} else {{")
                lines.append(f"{indent}        create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc {spec_str} -add {out_pin_expr}")
                lines.append(f"{indent}    }}")
                lines.append(f"{indent}    lappend {v_out} $_gn")
                lines.append(f"{indent}    incr _idx_d")
                lines.append(f"{indent}}}")
                node_clk_vars[cname] = v_out
                par_lins = local_lins.get(par, [])
                if node.async_group:
                    ov_dom = f"{cid}__{node.async_group}" if is_multi else node.async_group
                    for pl in par_lins:
                        if pl.async_group != ov_dom:
                            split_parent_doms.add(pl.async_group)
                    dom_root_vars[ov_dom].append(v_out)
                    dom_exact_vars[ov_dom].append(v_out)
                    local_lins[cname] = [
                        _SdcLineage(sdc_clk_name=gname_base, root_source=pl.root_source, async_group=ov_dom, freq_max=pl.freq_max / max(1, eff_div))
                        for pl in par_lins
                    ]
                else:
                    for pl in par_lins:
                        dom_exact_vars[pl.async_group].append(v_out)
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
                lines.append(f"{indent}    if {{$_idx_i == 0}} {{")
                lines.append(f"{indent}        create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc -divide_by 1 -invert {out_pin_expr}")
                lines.append(f"{indent}    }} else {{")
                lines.append(f"{indent}        create_generated_clock -name $_gn -source {node_pin_exprs[par]} -master_clock $_mc -divide_by 1 -invert -add {out_pin_expr}")
                lines.append(f"{indent}    }}")
                lines.append(f"{indent}    lappend {v_out} $_gn")
                lines.append(f"{indent}    incr _idx_i")
                lines.append(f"{indent}}}")
                node_clk_vars[cname] = v_out
                par_lins = local_lins.get(par, [])
                if node.async_group:
                    ov_dom = f"{cid}__{node.async_group}" if is_multi else node.async_group
                    for pl in par_lins:
                        if pl.async_group != ov_dom:
                            split_parent_doms.add(pl.async_group)
                    dom_root_vars[ov_dom].append(v_out)
                    dom_exact_vars[ov_dom].append(v_out)
                    local_lins[cname] = [
                        _SdcLineage(sdc_clk_name=gname_base, root_source=pl.root_source, async_group=ov_dom, freq_max=pl.freq_max)
                        for pl in par_lins
                    ]
                else:
                    for pl in par_lins:
                        dom_exact_vars[pl.async_group].append(v_out)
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
        if cfg.enable_clk_obs and c.clk_obs_sources:
            obs_sel_w = max(1, (len(c.clk_obs_sources) - 1).bit_length())
            for bi in range(obs_sel_w):
                lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rpin(f"u_clk_tree/u_clk_obs/obs_sel[{bi}]"))}"]]')
            lines.append(f'{indent}set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_rpin("u_clk_tree/u_clk_obs/u_obs_in_icg/en")}"]]')
            lines.append(f'{indent}set_false_path -through [get_pins -quiet [_crg_p $_hier "{_rpin("u_clk_tree/u_clk_obs/clk_obs_out")}"]]')
        lines.extend(_emit_cdc_and_reset_exceptions(c, "", tcl_hier_rel=rel_h, indent=indent))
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
                f"-group [get_clocks -quiet -include_generated_clocks [lindex $_mux_b {j}]]" for j in range(k)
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
        use_exact = dom in split_parent_doms
        dvars = list(dict.fromkeys(dom_exact_vars[dom] if use_exact else dom_root_vars[dom]))
        if not dvars:
            continue
        all_priv_expr = " ".join(f"${v}" for v in dvars)
        inc_flag = "" if use_exact else " -include_generated_clocks"
        lines.append(f"{indent}set _priv_dom_clks [concat {all_priv_expr}]")
        lines.append(f"{indent}if {{[llength $_priv_dom_clks] > 0}} {{")
        lines.append(f"{indent}    if {{$_defer_async}} {{")
        lines.append(f'{indent}        lappend ::CRG_DEFERRED_ASYNC_GROUPS [list "${{_pfx}}grp_{pfx_id}_{dom}_async" $_priv_dom_clks {0 if use_exact else 1}]')
        lines.append(f"{indent}    }} else {{")
        lines.append(f'{indent}        set_clock_groups -name "${{_pfx}}grp_{pfx_id}_{dom}_async" -asynchronous -group [get_clocks -quiet{inc_flag} $_priv_dom_clks]')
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

    lines = [
        "#==============================================================================",
        f"# File   : {pfx}_top_integ.tcl",
        f"# Scope  : Track B Top-Level SoC Integration Helper (scope={pfx})",
        "# Format : Pure Tcl (Synopsys PrimeTime/DC/FC + Cadence Tempus/Genus/Innovus)",
        "# Usage  :",
        f"#   source {pfx}_top_integ.tcl",
        f"#   apply_{proc_safe}_crg_sdc -hier u_soc/u_sub -defer_async_groups",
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
        '    if {[info commands get_db] ne ""} {',
        '        if {$obj eq ""} { return {} }',
        "        return [get_db $obj .clocks.base_name]",
        "    }",
        "    set res {}",
        "    if {[sizeof_collection $obj] == 0} { return $res }",
        "    set c_col [get_attribute -quiet $obj clocks]",
        "    if {[sizeof_collection $c_col] > 0} {",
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
        f"proc apply_{proc_safe}_crg_sdc {{args}} {{",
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
        '            default             { error "Unknown option $_arg in apply_' + proc_safe + '_crg_sdc" }',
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
    _emit_integ_func_or_mode_tcl(
        lines, crgs, rel_hier_by_crg, rel_bh_by_crg, clock_links, reset_links, None, proc_safe, indent="        ",
        single_block_rel_bh=single_default_bh,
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
            single_block_rel_bh=single_default_bh,
        )
    lines.extend(
        [
            "    } else {",
            f'        error "Unknown -mode $_mode in apply_{proc_safe}_crg_sdc"',
            "    }",
            "}",
            "",
            "proc apply_crg_deferred_async_groups {{extra_dom_map \"\"}} {",
            "    if {[info exists ::CRG_DEFERRED_ASYNC_GROUPS]} {",
            "        foreach item $::CRG_DEFERRED_ASYNC_GROUPS {",
            "            set gname [lindex $item 0]",
            "            set cnames [lindex $item 1]",
            "            set inc_gen [expr {[llength $item] >= 3 ? [lindex $item 2] : 1}]",
            "            if {[llength $cnames] > 0} {",
            "                if {$inc_gen} {",
            "                    set_clock_groups -name $gname -asynchronous \\",
            "                        -group [get_clocks -quiet -include_generated_clocks $cnames]",
            "                } else {",
            "                    set_clock_groups -name $gname -asynchronous \\",
            "                        -group [get_clocks -quiet $cnames]",
            "                }",
            "            }",
            "        }",
            "    }",
            "    foreach {_dom _clks} $extra_dom_map {",
            "        if {[llength $_clks] > 0} {",
            '            set_clock_groups -name "grp_crg_extra_${_dom}_async" -asynchronous \\',
            "                -group [get_clocks -quiet -include_generated_clocks $_clks]",
            "        }",
            "    }",
            "    set ::CRG_DEFERRED_ASYNC_GROUPS [list]",
            "}",
            "",
        ]
    )
    return "\n".join(lines)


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
    else:
        crg = target
        pfx = crg.spec.config.module_name
        cid = crg.spec.config.crg_id
        crgs = [crg]
        default_hier = hier_prefix.strip("/")
        rel_hier_by_crg = {cid: ""}

    proc_safe = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in pfx)
    lines: list[str] = [
        "#==============================================================================",
        f"# File   : {pfx}_dft_crg_case.tcl",
        f"# Scope  : Commercial DFT Internal CRG Case-Analysis & Exceptions (scope={pfx})",
        "# Tools  : Siemens Tessent / Cadence Genus+Modus / Synopsys DC+FC+TestMAX",
        "# Policy : Clock ownership remains with the commercial DFT tool (zero clock defs)",
        "# Usage  :",
        f"#   source {pfx}_dft_crg_case.tcl",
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
                f'    set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_mode)}"]]',
                f'    set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_cg_en)}"]]',
                f'    set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_rst_bypass)}"]]',
                f'    set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_rst_n)}"]]',
                f'    set_false_path -through [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_rst_n)}"]]',
                '    if {$_mode eq "stuckat" || $_mode eq "stuckat_shift"} {',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                '    } elseif {$_mode eq "stuckat_capture"} {',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                '    } elseif {$_mode eq "atspeed_shift"} {',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
            ]
        )
        if cfg.dft_occ_mode == "INTERNAL":
            for n in c.spec.clk_nodes:
                if n.cell_type == "OCC":
                    lines.append(
                        f'        set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_rp(f"u_clk_tree/u_{n.name}/u_occ_fast_icg/en")}"]]'
                    )
        lines.extend(
            [
                '    } elseif {$_mode eq "mbist"} {',
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                "    } else {",
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atpg_mode)}"]]',
                f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_atspeed_mode)}"]]',
                '        if {!$_no_scan_en} {',
                f'            set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_scan_en)}"]]',
                "        }",
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_occ_bypass)}"]]',
                f'        set_case_analysis 0 [_crg_pin_or_port [_crg_p $_hier "{_rp(cfg.dft_pll_bypass)}"]]',
                "    }",
                '    if {$_mode eq "atspeed_capture" || $_mode eq "mbist"} {',
                *[
                    f'        set_case_analysis 1 [_crg_pin_or_port [_crg_p $_hier "{_rp(pll.name + "_lock")}"]]'
                    for pll in c.locked_plls
                ],
            ]
        )
        for cname in c.clk_topo_order:
            node = c.clk_nodes_map[cname]
            if node.cell_type in {"MUX", "GF_MUX"}:
                as_idx = _atspeed_sel_for_mux(c, node.parents)
                for bi in range(len(node.parents)):
                    val = 1 if bi == as_idx else 0
                    lines.append(
                        f'        set_case_analysis {val} [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rp(f"u_clk_tree/u_{cname}/sel_1hot[{bi}]"))}"]]'
                    )
                    if val == 0 and node.cell_type == "GF_MUX":
                        lines.append(
                            f'        set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rp(f"u_clk_tree/u_{cname}/gen_gf_n/gen_ch[{bi}]/u_ch_icg/en"))}"]]'
                        )
            elif node.cell_type in {"DIV", "SYNC_DIV"}:
                eff_div = node.div_min if node.sw_ctrl else node.div_default
                for ca_line in _emit_div_case_analysis(c, cname, eff_div, ""):
                    m_ca = re.match(r'^(set_case_analysis\s+\d+\s+)\[get_pins\s+"([^"]+)"\]$', ca_line)
                    if m_ca:
                        lines.append(
                            f'        {m_ca.group(1)}[get_pins -quiet [_crg_p $_hier "{_rp(m_ca.group(2))}"]]'
                        )
        lines.extend(_emit_cdc_and_reset_exceptions(c, "", tcl_hier_rel=rel_h, indent="        "))
        lines.append("    }")

        if cfg.enable_clk_obs and c.clk_obs_sources:
            obs_sel_w = max(1, (len(c.clk_obs_sources) - 1).bit_length())
            for bi in range(obs_sel_w):
                lines.append(
                    f'    set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_esc_tcl_pin(_rp(f"u_clk_tree/u_clk_obs/obs_sel[{bi}]"))}"]]'
                )
            lines.append(f'    set_case_analysis 0 [get_pins -quiet [_crg_p $_hier "{_rp("u_clk_tree/u_clk_obs/u_obs_in_icg/en")}"]]')
            lines.append(f'    set_false_path -through [get_pins -quiet [_crg_p $_hier "{_rp("u_clk_tree/u_clk_obs/clk_obs_out")}"]]')

        lines.append("")

    lines.append("}")
    lines.append("")
    return "\n".join(lines)


# =============================================================================
# Writers
# =============================================================================

def write_sdc_files(crg: AnalyzedCrg, out_dir: Path, hier_prefix: str = "") -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    mod = crg.spec.config.module_name
    p_func = out_dir / f"{mod}_func.sdc"
    p_integ = out_dir / f"{mod}_top_integ.tcl"

    for stale in (
        "crg_sdc_utils.tcl",
        "clk_name_map.tcl",
        f"{mod}_scan_stuckat.sdc",
        f"{mod}_scan_atspeed.sdc",
        f"{mod}_scan_atspeed_shift.sdc",
    ):
        sp = out_dir / stale
        if sp.exists():
            sp.unlink()

    p_func.write_text(generate_func_sdc(crg, hier_prefix=hier_prefix), encoding="utf-8")
    p_integ.write_text(generate_top_integ_tcl(crg, hier_prefix=hier_prefix), encoding="utf-8")

    written = [p_func, p_integ]
    for fname, content in generate_mode_overlay_sdcs(crg, hier_prefix=hier_prefix):
        mp = out_dir / fname
        mp.write_text(content, encoding="utf-8")
        written.append(mp)
    return written


def write_full_soc_sdcs(soc: StitchedSoc, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    pfx = soc.scope_name
    for stale in (
        "crg_sdc_utils.tcl",
        "clk_name_map.tcl",
        f"{pfx}_scan_stuckat.sdc",
        f"{pfx}_scan_atspeed.sdc",
        f"{pfx}_scan_atspeed_shift.sdc",
    ):
        sp = out_dir / stale
        if sp.exists():
            sp.unlink()

    p_func = out_dir / f"{pfx}_func.sdc"
    p_integ = out_dir / f"{pfx}_top_integ.tcl"

    p_func.write_text(generate_full_soc_sdc(soc), encoding="utf-8")
    p_integ.write_text(generate_top_integ_tcl(soc), encoding="utf-8")

    written = [p_func, p_integ]
    for fname, content in generate_full_soc_mode_sdcs(soc):
        mp = out_dir / fname
        mp.write_text(content, encoding="utf-8")
        written.append(mp)
    return written
