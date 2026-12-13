"""Backend Signoff Constraint Generators (Synthesis/PnR/CTS, VC SpyGlass CDC/RDC, JasperGold CDC/RDC).

Generates parameterized modern Tcl + SDC signoff scripts:
  1. `*_dont_touch.tcl`      : Tool-aware DC/FC/ICC2 & Genus/Innovus Stylus CUI preservation,
                               SDC anchor ungroup protection (incl. ICG/BUF), CTS skew groups
                               for `crg_sync_div_grp`, and CTS ignore pins for debug/internal flops.
  2. `*_vc_spyglass.tcl`     : Synopsys VC SpyGlass CDC/RDC native Tcl setup (consumes *_func.sdc;
                               single shared chip-top `por_rst_n` root; `crg_cbc` NOT blackboxed!).
  3. `*_jaspergold_cdc.tcl`  : Cadence JasperGold CDC/RDC native Tcl setup (explicit `/` separator).

All scripts honor the same `CRG_HIER(<crg_id>)` Tcl array override across single & multi-instance SoCs.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

from .gen_sdc import _SdcLineage, _compute_sdc_lineages, generate_dft_crg_case_tcl
from .graph import AnalyzedCrg
from .soc_stitch import StitchedSoc
from .yaml_io import dump_yaml


def _quasi_static_signals(crg: AnalyzedCrg) -> list[str]:
    """Collect truly quasi-static CRG CSR config nets (DFT ports already have set_case_analysis 0 in func SDC)."""
    sigs: list[str] = []
    for r in crg.registers:
        for f in r.fields:
            if f.kind in {"OBS_EN", "OBS_SEL", "OBS_DIV", "RST_MASK"} and f.signal_name:
                sigs.append(f.signal_name)
    return sigs


def _emit_hier_cfg(mod_defaults: list[tuple[str, str]]) -> list[str]:
    lines = [
        "# Parameterized CRG hierarchy paths (override before sourcing to match your top netlist)",
    ]
    for mod, default_h in mod_defaults:
        pad = " " * max(1, 18 - len(mod))
        lines.append(
            f'if {{![info exists CRG_HIER({mod})]}}{pad}{{ set CRG_HIER({mod}){pad}"{default_h}" }}'
        )
    lines.extend(
        [
            "proc _crg_hp {mod} {",
            "    global CRG_HIER",
            '    set h [string trim $CRG_HIER($mod) "/"]',
            '    if {$h eq ""} { return "" }',
            '    return "${h}/"',
            "}",
            "",
        ]
    )
    return lines


def _emit_preserve_helpers() -> list[str]:
    """Emit tool-aware preservation and CTS helpers for Synopsys DC/FC/ICC2 & Cadence Stylus CUI."""
    return [
        "proc _crg_is_cadence_cui {} {",
        '    return [expr {[info commands get_db] ne "" && [info commands set_db] ne ""}]',
        "}",
        "proc _crg_is_synopsys_pnr {} {",
        '    return [expr {[info exists ::synopsys_program_name] && ($::synopsys_program_name eq "icc2_shell" || $::synopsys_program_name eq "fc_shell")}]',
        "}",
        "proc _crg_apply_preserve {pattern mode} {",
        "    if {[_crg_is_cadence_cui]} {",
        '        set insts [get_db insts -if {.name == $pattern}]',
        '        if {[llength $insts] == 0} { set insts [get_db insts $pattern] }',
        "        if {[llength $insts] == 0} { return }",
        '        if {$mode eq "size_only"} {',
        "            catch { set_db $insts .preserve size_ok }",
        "        } else {",
        "            catch { set_db $insts .preserve true }",
        "        }",
        "    } else {",
        '        set cells [get_cells -quiet -hier -filter "full_name =~ ${pattern} && is_hierarchical == false"]',
        "        if {[sizeof_collection $cells] == 0} { return }",
        '        if {$mode eq "size_only"} {',
        "            if {[_crg_is_synopsys_pnr]} {",
        "                catch { set_size_only $cells true }",
        "            } else {",
        "                catch { set_size_only $cells }",
        "            }",
        "        } else {",
        "            # Synopsys DC / PT / ICC2 / FC: no trailing boolean argument (avoids DC CMD-004!)",
        "            catch { set_dont_touch $cells }",
        "        }",
        "    }",
        "}",
        "proc _crg_keep_hierarchy {pattern} {",
        "    # Boundary & ungroup protection ONLY — NEVER apply set_dont_touch on hierarchical",
        "    # clock containers like u_clk_tree (would block CTS buffering, sizing & DRV fixing!)",
        "    if {[_crg_is_cadence_cui]} {",
        "        set hinsts [get_db hinsts $pattern]",
        "        if {[llength $hinsts] == 0} { return }",
        "        catch { set_db $hinsts .ungroup_ok false }",
        "        catch { set_db $hinsts .boundary_opto false }",
        "    } else {",
        '        set cells [get_cells -quiet -hier -filter "full_name =~ ${pattern} && is_hierarchical == true"]',
        "        if {[sizeof_collection $cells] == 0} { return }",
        "        catch { set_ungroup $cells false }",
        "        catch { set_boundary_optimization $cells false }",
        "    }",
        "}",
        "proc _crg_cts_ignore_clk_pins {pattern} {",
        "    if {[_crg_is_cadence_cui]} {",
        "        set ck_pins [get_db pins $pattern -if {.is_clock == true}]",
        "        if {[llength $ck_pins] > 0} { catch { set_db $ck_pins .cts_sink_type ignore } }",
        "    } else {",
        '        set ck_pins [get_pins -quiet -hier -filter "full_name =~ ${pattern} && is_clock_pin == true"]',
        "        if {[sizeof_collection $ck_pins] > 0} {",
        "            catch { set_clock_balance_points -consider_for_balancing false -balance_points $ck_pins }",
        "        }",
        "    }",
        "}",
        "proc _crg_create_sync_skew_group {sg_name anchor_pins} {",
        "    if {[_crg_is_cadence_cui]} {",
        "        array set _dom_srcs {}",
        "        foreach _p $anchor_pins {",
        "            set _pobj [get_pins -quiet $_p]",
        '            if {$_pobj eq ""} { continue }',
        "            foreach _c [get_db $_pobj .clocks.base_name] {",
        '                set _idx [string first "__" $_c]',
        '                set _key [expr {$_idx >= 0 ? [string range $_c [expr {$_idx + 2}] end] : "default"}]',
        "                foreach _s [get_db [get_db clocks $_c] .sources] {",
        "                    lappend _dom_srcs($_key) $_s",
        "                }",
        "            }",
        "        }",
        "        set _keys [lsort [array names _dom_srcs]]",
        "        foreach _k $_keys {",
        "            set _srcs [lsort -unique $_dom_srcs($_k)]",
        "            if {[llength $_srcs] >= 2} {",
        '                set _g [expr {[llength $_keys] == 1 ? $sg_name : "${sg_name}__${_k}"}]',
        "                catch { create_skew_group -name $_g -sources $_srcs }",
        "            }",
        "        }",
        "    } else {",
        "        array set _dom_clks {}",
        "        foreach _p $anchor_pins {",
        "            set _c_col [get_clocks -quiet -of_objects [get_pins -quiet $_p]]",
        "            if {[sizeof_collection $_c_col] == 0} { continue }",
        "            foreach_in_collection _co $_c_col {",
        "                set _cn [get_object_name $_co]",
        '                set _idx [string first "__" $_cn]',
        '                set _key [expr {$_idx >= 0 ? [string range $_cn [expr {$_idx + 2}] end] : "default"}]',
        "                lappend _dom_clks($_key) $_cn",
        "            }",
        "        }",
        "        set _keys [lsort [array names _dom_clks]]",
        "        foreach _k $_keys {",
        "            set _cnames [lsort -unique $_dom_clks($_k)]",
        "            if {[llength $_cnames] >= 2} {",
        '                set _g [expr {[llength $_keys] == 1 ? $sg_name : "${sg_name}__${_k}"}]',
        "                set _sg_clks [get_clocks -quiet $_cnames]",
        "                if {[sizeof_collection $_sg_clks] >= 2} {",
        "                    catch { create_clock_balance_group -name $_g -objects $_sg_clks }",
        "                }",
        "            }",
        "        }",
        "    }",
        "}",
        "",
    ]


def _emit_dont_touch_body(
    crg: AnalyzedCrg,
    sdc_lineages: dict[str, list[_SdcLineage]] | None = None,
) -> list[str]:
    mod = crg.spec.config.crg_id
    anchor_insts: list[str] = ["u_clk_tree", "u_rst_tree"]
    for cname in crg.clk_topo_order:
        n = crg.clk_nodes_map[cname]
        # Protect ICG & BUF wrappers too so Mode Overlay SDC pin paths survive compile_ultra!
        if n.cell_type in {"DIV", "CLKEN", "INV", "OCC", "MUX", "GF_MUX", "ICG", "BUF"}:
            anchor_insts.append(f"u_clk_tree/u_{cname}")
            if n.cell_type == "DIV" and n.sw_ctrl:
                anchor_insts.append(f"u_clk_tree/u_{cname}/u_div_out_mux")
                anchor_insts.append(f"u_clk_tree/u_{cname}/u_odd_even_mux")
            elif n.cell_type == "GF_MUX":
                anchor_insts.append(f"u_clk_tree/u_{cname}/gen_gf_n/gen_ch*/u_ch_icg")
            elif n.cell_type == "ICG" and (n.sw_ctrl or n.hw_cg) and cname not in crg.cbc_by_clk:
                anchor_insts.append(f"u_clk_tree/u_{cname}/u_icg")
            elif n.cell_type == "OCC" and crg.spec.config.dft_occ_mode == "INTERNAL":
                anchor_insts.append(f"u_clk_tree/u_{cname}/u_occ_fast_icg")
        if cname in crg.clk_anchor_inst:
            a_inst = crg.clk_anchor_inst[cname]
            if a_inst not in anchor_insts:
                anchor_insts.append(a_inst)

    extra_keep: list[str] = []
    if crg.sync_div_groups:
        extra_keep.append("u_clk_tree/u_sync_grp_*")
        if any(g.mode == "SYNC_50DUTY" for g in crg.sync_div_groups):
            extra_keep.append("u_clk_tree/u_sync_grp_*/gen_sync_50duty/gen_ch*/u_div_mux")
            extra_keep.append("u_clk_tree/u_sync_grp_*/gen_sync_50duty/gen_ch*/u_odd_even_mux")
    if crg.locked_plls:
        extra_keep.append("u_clk_tree/u_pll_gate_*")
    if any(s.src_type in {"OSC", "PAD"} and s.name != crg.spec.config.dft_scan_clk for s in crg.spec.clk_sources):
        extra_keep.append("u_clk_tree/u_dft_scan_mux_*")
    if any(s.src_type in {"PLL", "LOCAL_PLL"} and not s.has_lock for s in crg.spec.clk_sources):
        extra_keep.append("u_clk_tree/u_dft_pll_bypass_*")
    if crg.spec.config.enable_clk_obs and crg.clk_obs_sources:
        extra_keep.extend(["u_clk_tree/u_clk_obs", "u_clk_tree/u_clk_obs/u_obs_in_icg"])
    if crg.cbc_bindings:
        extra_keep.append("u_rst_tree/u_cbc_*")
    for rname in crg.rst_topo_order:
        rn = crg.rst_nodes_map[rname]
        if (not rn.is_cbc) and rn.rst_mode != "ASYNC_PASS":
            extra_keep.append(f"u_rst_tree/u_{rname}")
    if crg.rst_cause_sources:
        extra_keep.append("u_rst_cause")

    lines: list[str] = [
        f"# --- CRG Preservation & CTS Rules: {mod} ({crg.spec.config.crg_role}/{crg.spec.config.subsys_name}) ---",
        f"set _hp [_crg_hp {mod}]",
        "",
        "# 1. Clock & Reset leaf standard cells (size_only allows PnR/CTS DRV & skew sizing without restructuring)",
        '_crg_apply_preserve "${_hp}*u_icg_cell*"     size_only',
        '_crg_apply_preserve "${_hp}*u_clk_buf*"      size_only',
        '_crg_apply_preserve "${_hp}*u_clk_inv*"      size_only',
        '_crg_apply_preserve "${_hp}*u_clk_and2*"     size_only',
        '_crg_apply_preserve "${_hp}*u_clk_or2*"      size_only',
        '_crg_apply_preserve "${_hp}*u_mux_cell*"     size_only',
        '_crg_apply_preserve "${_hp}*u_dft_rst_mux*"  size_only',
        '_crg_apply_preserve "${_hp}*u_rst_and*"      size_only',
        '_crg_apply_preserve "${_hp}*u_rst_or*"       size_only',
        "",
        "# 2. Strict dont_touch leaf cells (OCC macro & 2-FF MTBF CDC/Reset synchronizer cells)",
        '_crg_apply_preserve "${_hp}*u_occ_macro*"    dont_touch',
        '_crg_apply_preserve "${_hp}*u_sync_cell*"    dont_touch',
        '_crg_apply_preserve "${_hp}*u_sync_*/gen_extra_asic/*" dont_touch',
        '_crg_apply_preserve "${_hp}*u_rst_sync_ff*"  dont_touch',
        '_crg_keep_hierarchy "${_hp}*u_sync_*"',
        '_crg_keep_hierarchy "${_hp}*u_dft_rst_*"',
        '_crg_keep_hierarchy "${_hp}*u_dft_por_rst_mux"',
        '_crg_keep_hierarchy "${_hp}*u_dft_apb_clk_mux"',
        "",
        "# 3. Protect SDC clock/reset & OCC placeholder anchor boundaries against ungroup (CTS-safe: NO dont_touch!)",
        "foreach inst_rel [list \\",
    ]
    for a in anchor_insts + extra_keep:
        lines.append(f'    "{a}" \\')
    lines.extend(
        [
            "] {",
            '    _crg_keep_hierarchy "${_hp}${inst_rel}"',
            "}",
        ]
    )

    # 4. CTS Ignore Pins for Debug / Pre-Gate PLL / Internal CRG Control Flops
    lines.extend(
        [
            "",
            "# 4. CTS Ignore Pins (prevent CTS from balancing debug/pre-gate/internal control flops against functional tree)",
        ]
    )
    if crg.locked_plls:
        lines.append('_crg_cts_ignore_clk_pins "${_hp}u_clk_tree/u_pll_gate_*/u_sync_pll_lock/*"')
        lines.append('_crg_cts_ignore_clk_pins "${_hp}u_clk_tree/u_pll_gate_*/u_sync_pll_en/*"')
    if crg.spec.config.dft_occ_mode == "INTERNAL" and any(n.cell_type == "OCC" for n in crg.spec.clk_nodes):
        lines.append('_crg_cts_ignore_clk_pins "${_hp}u_clk_tree/*/u_sync_se/*"')
        lines.append('_crg_cts_ignore_clk_pins "${_hp}u_clk_tree/*/u_sync_sclk/*"')
    if crg.spec.config.enable_clk_obs and crg.clk_obs_sources:
        lines.append('_crg_cts_ignore_clk_pins "${_hp}u_clk_tree/u_clk_obs/*"')

    # 5. CTS Skew Groups for Phase-Aligned Synchronous Divider Groups (`crg_sync_div_grp`)
    #    Dynamically resolves active clocks from anchor pins (works across func, ALL mode views, and atspeed;
    #    partitions by master/root suffix so async/physically-exclusive clocks are NEVER mixed!).
    multi_sync_grps = [g for g in crg.sync_div_groups if len(g.members) >= 2]
    if multi_sync_grps:
        lines.extend(
            [
                "",
                "# 5. CTS Skew Groups for Phase-Aligned Sync Divider Groups (dynamic anchor lookup, domain-partitioned)",
            ]
        )
        for grp in multi_sync_grps:
            anchor_pins: list[str] = []
            for ch_idx, m in enumerate(grp.members):
                if m.name in crg.clk_anchor_inst:
                    anchor_pins.append(f'"${{_hp}}{crg.clk_anchor_inst[m.name]}/clk_out"')
                else:
                    anchor_pins.append(f'"${{_hp}}u_clk_tree/u_sync_grp_{grp.group_name}/clk_out\\[{ch_idx}\\]"')
            sg_name = f"sg_{mod}_{grp.group_name}"
            lines.append(f'_crg_create_sync_skew_group {sg_name} [list {" ".join(anchor_pins)}]')
    lines.append("")
    return lines


def generate_dont_touch_tcl(crg: AnalyzedCrg, hier_prefix: str = "") -> str:
    cfg = crg.spec.config
    mod = cfg.crg_id
    default_h = hier_prefix.strip("/")

    lines = [
        "#==============================================================================",
        f"# File        : {mod}_dont_touch.tcl",
        f"# Module      : {cfg.module_name} ({cfg.crg_role} / {cfg.subsys_name})",
        "# Target      : Synopsys DC/FC/ICC2 & Cadence Genus/Innovus Stylus Synthesis/PnR/CTS",
        "# Purpose     : Preserve CRG leaf cells, anchor boundaries, CTS skew groups & ignore pins",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    lines.extend(_emit_hier_cfg([(mod, default_h)]))
    lines.extend(_emit_preserve_helpers())
    lines.extend(_emit_dont_touch_body(crg))
    return "\n".join(lines)


def _emit_vc_spyglass_body(
    crg: AnalyzedCrg,
    include_top_in_resets: bool,
    emitted_global_rsts: set[str] | None = None,
    skip_shared_rsts: set[str] | None = None,
) -> list[str]:
    mod = crg.spec.config.crg_id
    emitted = emitted_global_rsts if emitted_global_rsts is not None else set()
    skip_shared = skip_shared_rsts or set()
    qs_sigs = _quasi_static_signals(crg)
    lines: list[str] = [
        f"# --- VC SpyGlass Setup: {mod} ({crg.spec.config.crg_role}/{crg.spec.config.subsys_name}) ---",
        f"set _hp [_crg_hp {mod}]",
    ]
    for rsrc in crg.spec.rst_sources:
        if rsrc.name in skip_shared:
            continue
        if not include_top_in_resets and rsrc.src_type == "TOP_IN":
            continue
        if not include_top_in_resets and rsrc.src_type == "POR":
            if rsrc.name in emitted:
                continue
            emitted.add(rsrc.name)
        sense = "low" if rsrc.active_low else "high"
        r_name = rsrc.name if (include_top_in_resets or rsrc.src_type == "POR") else f"{mod}_{rsrc.name}"
        lines.append(
            f'if {{$_hp eq ""}} {{ create_reset -name {r_name} -type async -sense {sense} [get_ports {rsrc.name}] }} '
            f'else {{ create_reset -name {r_name} -type async -sense {sense} [get_pins "${{_hp}}{rsrc.name}"] }}'
        )
    for sig in qs_sigs:
        lines.append(
            f'set _qs_nets [get_nets -quiet -hier -filter "full_name == ${{_hp}}{sig} || full_name =~ ${{_hp}}{sig}\\[*\\]"]'
        )
        lines.append("if {[sizeof_collection $_qs_nets] > 0} { create_static $_qs_nets }")

    # Destination-domain CDC qualifiers (pointing at actual load-enable qualifier!)
    for grp in crg.sync_div_groups:
        if grp.has_dynamic:
            lines.append(
                f'create_cdc_qualifier -name qual_{mod}_{grp.group_name} '
                f'[get_nets -quiet "${{_hp}}u_clk_tree/u_sync_grp_{grp.group_name}/do_atomic_upd"]'
            )
    for cname in crg.clk_topo_order:
        n = crg.clk_nodes_map[cname]
        if n.cell_type in {"DIV", "CLKEN"} and n.sw_ctrl:
            qual_net = "load_pending" if n.cell_type == "DIV" else "upd_pending"
            lines.append(
                f'create_cdc_qualifier -name qual_{mod}_{cname} '
                f'[get_nets -quiet "${{_hp}}u_clk_tree/u_{cname}/{qual_net}"]'
            )

    if crg.spec.config.enable_clk_obs and crg.clk_obs_sources:
        lines.append("# Debug-only clk_obs (gated OFF in func SDC; pure FF-Q output -> zero raw clock on Debug Bus)")
        lines.append(f'create_static [get_pins -quiet "${{_hp}}u_clk_tree/u_clk_obs/obs_en"]')
        lines.append(f'create_static [get_pins -quiet "${{_hp}}u_clk_tree/u_clk_obs/clk_obs_out"]')

    if crg.rst_cause_sources:
        lines.append("# RDC Note: u_rst_cause uses pure single-reset DFF + 2-FF sync on cold POR; W1C clears are cold-POR CSRs.")
    if any(len(rn.parents) >= 2 for rn in crg.spec.rst_nodes):
        lines.append("# CDC/RDC Note (Ac_glitch03): multi-source combined resets use dedicated crg_rst_and2/crg_rst_or2 before crg_rst_sync/crg_cdc_sync.")
    if crg.spec.config.enable_rst_status and any(
        rn.sw_ctrl and (rn.rst_mode == "ASYNC_PASS" or rn.sync_clk.upper() == "ASYNC")
        for rn in crg.spec.rst_nodes
    ):
        lines.append(
            "# CDC Note (ASYNC_PASS RST_STATUS): rst_stat_* for ASYNC_PASS resets passes combinational reset state into top-level crg_cdc_sync (expected waiver if async reset sources are glitch-free)."
        )
    lines.append("")
    return lines


def generate_vc_spyglass_tcl(crg: AnalyzedCrg, hier_prefix: str = "") -> str:
    """Modern Synopsys VC SpyGlass CDC/RDC native Tcl + SDC setup."""
    cfg = crg.spec.config
    cid = cfg.crg_id
    mod = cfg.module_name
    default_h = hier_prefix.strip("/")

    lines = [
        "#==============================================================================",
        f"# File        : {mod}_vc_spyglass.tcl",
        f"# Module      : {mod} ({cfg.crg_role} / {cfg.subsys_name})",
        "# Target      : Synopsys VC SpyGlass CDC & RDC (Native Tcl + SDC flow)",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    lines.extend(_emit_hier_cfg([(cid, default_h)]))
    lines.extend(
        [
            "# 1. Load Functional SDC (Pure Standard SDC 2.1)",
            f"read_sdc ../sdc/{mod}_func.sdc",
            "",
            "# 2. Register Dedicated CRG 2-FF Synchronizer & Reset Synchronizer Primitives",
            "#    NOTE: crg_cbc is a multi-state FSM (NOT a 2-FF reset sync) so it is verified, NOT blackboxed!",
            "set_app_var cdc_enable_cdc_setup_check true",
            "set_app_var cdc_check_glitch_on_sync   true",
            f"set_cdc_sync_cell  -modules {{crg_cdc_sync}} -num_flops {cfg.cdc_sync_stages}",
            "set_cdc_reset_sync -modules {crg_rst_sync}",
            "",
            "# 3. Root Reset Polarities, Static Controls & Destination-Domain CDC Qualifiers",
        ]
    )
    lines.extend(_emit_vc_spyglass_body(crg, include_top_in_resets=True))
    lines.extend(
        [
            "# 4. Run VC SpyGlass CDC & RDC Checks (uncomment in batch script)",
            "# check_cdc -type all",
            "# check_rdc -type all",
            "# report_cdc -summary",
            "# report_rdc -summary",
            "",
        ]
    )
    return "\n".join(lines)


def _emit_jaspergold_body(
    crg: AnalyzedCrg,
    include_top_in_resets: bool,
    emitted_global_rsts: set[str] | None = None,
    shared_root_rsts: set[str] | None = None,
) -> list[str]:
    mod = crg.spec.config.crg_id
    emitted = emitted_global_rsts if emitted_global_rsts is not None else set()
    shared_rsts = shared_root_rsts or set()
    qs_sigs = _quasi_static_signals(crg)
    lines: list[str] = [
        f"# --- JasperGold CDC/RDC Setup: {mod} ({crg.spec.config.crg_role}/{crg.spec.config.subsys_name}) ---",
        f"set _hp [_crg_hp {mod}]",
    ]
    for rsrc in crg.spec.rst_sources:
        if not include_top_in_resets and rsrc.src_type == "TOP_IN" and rsrc.name not in shared_rsts:
            continue
        if not include_top_in_resets and rsrc.src_type == "POR" and rsrc.name not in shared_rsts:
            if rsrc.name in emitted:
                continue
            emitted.add(rsrc.name)
        pol = "-low" if rsrc.active_low else "-high"
        lines.append(f'config_rtlds -reset -add "${{_hp}}{rsrc.name}" {pol}')
    for sig in qs_sigs:
        lines.append(f'check_cdc -signal_config -add_static "${{_hp}}{sig}"')

    # 2-phase toggle handshakes with explicit payload data buses
    for grp in crg.sync_div_groups:
        if grp.has_dynamic:
            lines.append(
                f'check_cdc -scheme handshake_2phase '
                f'-req "${{_hp}}{grp.upd_tgl_wire}" -ack "${{_hp}}{grp.ack_tgl_wire}" '
                f'-data "${{_hp}}u_clk_tree/u_sync_grp_{grp.group_name}/div_ratios"'
            )
    for cname in crg.clk_topo_order:
        n = crg.clk_nodes_map[cname]
        if n.cell_type in {"DIV", "CLKEN"} and n.sw_ctrl:
            lines.append(
                f'check_cdc -scheme handshake_2phase '
                f'-req "${{_hp}}div_load_tgl_{cname}" -ack "${{_hp}}div_ack_tgl_{cname}" '
                f'-data "${{_hp}}div_tx_buf_{cname}_q"'
            )

    if crg.spec.config.enable_clk_obs and crg.clk_obs_sources:
        lines.append("# Debug-only clk_obs (gated OFF in func SDC; pure FF-Q output -> zero raw clock on Debug Bus)")
        lines.append(f'check_cdc -signal_config -add_static "${{_hp}}u_clk_tree/u_clk_obs/obs_en"')
        lines.append(f'check_cdc -signal_config -add_static "${{_hp}}u_clk_tree/u_clk_obs/clk_obs_out"')
    if crg.spec.config.enable_rst_status and any(
        rn.sw_ctrl and (rn.rst_mode == "ASYNC_PASS" or rn.sync_clk.upper() == "ASYNC")
        for rn in crg.spec.rst_nodes
    ):
        lines.append(
            "# CDC Note (ASYNC_PASS RST_STATUS): rst_stat_* for ASYNC_PASS resets passes combinational reset state into top-level crg_cdc_sync (expected waiver)."
        )
    lines.append("")
    return lines


def generate_jaspergold_cdc_tcl(crg: AnalyzedCrg, hier_prefix: str = "") -> str:
    """Modern Cadence JasperGold CDC/RDC native Tcl + SDC setup."""
    cfg = crg.spec.config
    cid = cfg.crg_id
    mod = cfg.module_name
    default_h = hier_prefix.strip("/")

    lines = [
        "#==============================================================================",
        f"# File        : {mod}_jaspergold_cdc.tcl",
        f"# Module      : {mod} ({cfg.crg_role} / {cfg.subsys_name})",
        "# Target      : Cadence JasperGold CDC & RDC (Native Tcl + SDC flow)",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
        "set_hierarchy_separator /",
        "",
    ]
    lines.extend(_emit_hier_cfg([(cid, default_h)]))
    lines.extend(
        [
            "# 1. Import Functional SDC Clocks, Clock Groups, and DFT Case Analysis",
            f"check_cdc -sdc ../sdc/{mod}_func.sdc",
            "",
            "# 2. Register Dedicated CRG 2-FF Synchronizer & Reset Synchronizer Primitives",
            "#    NOTE: crg_cbc is verified directly (NOT blackboxed as a reset sync!)",
            f"check_cdc -scheme sync_chain -module crg_cdc_sync -min_length {cfg.cdc_sync_stages}",
            "config_rtlds -reset_sync -module crg_rst_sync",
            "",
            "# 3. Root Reset Polarities, Static Controls & Handshake Protocols",
        ]
    )
    lines.extend(_emit_jaspergold_body(crg, include_top_in_resets=True))
    lines.extend(
        [
            "# 4. Execute JasperGold CDC & RDC Signoff (uncomment in batch flow)",
            "# check_cdc -setup",
            "# check_cdc -prove",
            "# check_rdc -setup",
            "# check_rdc -prove",
            "",
        ]
    )
    return "\n".join(lines)


def _collect_nonscan_hinsts(crg: AnalyzedCrg) -> list[str]:
    """Return all CRG hierarchical sub-instances that must be excluded from scan chains (u_csr stays scannable)."""
    hinsts: list[str] = ["*u_sync_*"]
    if crg.locked_plls:
        hinsts.append("u_clk_tree/u_pll_gate_*")
    if crg.sync_div_groups:
        hinsts.append("u_clk_tree/u_sync_grp_*")
    for cname in crg.clk_topo_order:
        n = crg.clk_nodes_map[cname]
        if n.cell_type in {"DIV", "MUX", "GF_MUX", "CLKEN"} or (
            n.cell_type == "OCC" and crg.spec.config.dft_occ_mode == "INTERNAL"
        ):
            hinsts.append(f"u_clk_tree/u_{cname}")
        elif n.cell_type == "ICG" and (n.sw_ctrl or n.hw_cg) and cname not in crg.cbc_by_clk:
            hinsts.append(f"u_clk_tree/u_{cname}")
    if crg.spec.config.enable_clk_obs and crg.clk_obs_sources:
        hinsts.append("u_clk_tree/u_clk_obs")
    for rname in crg.rst_topo_order:
        rn = crg.rst_nodes_map[rname]
        if (not rn.is_cbc) and rn.rst_mode != "ASYNC_PASS":
            hinsts.append(f"u_rst_tree/u_{rname}")
    if crg.cbc_bindings:
        hinsts.append("u_rst_tree/u_cbc_*")
    if crg.rst_cause_sources:
        hinsts.append("u_rst_cause")
    return hinsts


def _collect_nonscan_leaf_pats(crg: AnalyzedCrg) -> list[str]:
    """Return top-level APB CDC glue FF patterns (keeps u_csr config FFs scannable)."""
    pats: list[str] = []
    has_dyn_div = any(
        f.kind == "DIV_RATIO" and f.swmod for r in crg.registers for f in r.fields
    )
    has_sync_upd = any(
        f.kind == "SYNC_DIV_UPD" for r in crg.registers for f in r.fields
    )
    has_mux_sel = any(
        f.kind == "MUX_SEL" for r in crg.registers for f in r.fields
    )
    if has_dyn_div:
        pats.extend(["div_swmod_d1_*_q*", "div_load_tgl_*", "div_retrig_*_q*", "div_tx_buf_*_q*", "div_curr_*_apb_q*"])
    if has_sync_upd:
        pats.extend(["sync_div_upd_tgl_*", "sync_div_retrig_*_q*"])
        if not has_dyn_div:
            pats.append("div_tx_buf_*_q*")
    if has_mux_sel:
        pats.append("mux_sel_1hot_*")
    if (has_dyn_div or has_sync_upd) and (
        crg.spec.config.apb_rst_name != crg.spec.config.por_rst_name
    ):
        pats.extend(["apb_post_rst_*", "cold_boot_done_q*"])
    if crg.spec.config.enable_rst_status and any(rn.sw_ctrl for rn in crg.spec.rst_nodes):
        pats.append("u_rst_tree/rst_stat_*")
    return pats


def generate_dft_nonscan_tcl(target: StitchedSoc | AnalyzedCrg, hier_prefix: str = "") -> str:
    """Generate 3-vendor adaptive DFT Non-Scan exclusion script (Tessent / Genus+Modus / DC+FC+TestMAX)."""
    if isinstance(target, StitchedSoc):
        pfx = target.scope_name
        crgs = target.crgs
        mod_defaults = [
            (c.spec.config.crg_id, target.rel_hier_by_crg.get(c.spec.config.crg_id, c.spec.config.hier_instance).strip("/"))
            for c in crgs
        ]
    else:
        pfx = target.spec.config.module_name
        crgs = [target]
        mod_defaults = [(target.spec.config.crg_id, hier_prefix.strip("/"))]

    crg_list = ", ".join(m for m, _ in mod_defaults)
    lines: list[str] = [
        "#==============================================================================",
        f"# File  : {pfx}_dft_nonscan.tcl",
        f"# Scope : Unified 3-Vendor DFT Non-Scan Exclusions ({crg_list})",
        "# Tools : Siemens Tessent / Cadence Genus+Modus (Stylus CUI) / Synopsys DC+FC+TestMAX",
        "# Note  : Keeps u_csr config FFs scannable; excludes all clock/reset/sync/CBC/cause FFs",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    lines.extend(_emit_hier_cfg(mod_defaults))
    lines.extend(
        [
            "proc _crg_mark_nonscan_hinst {hinst_pat} {",
            "    # 1. Siemens Tessent Shell",
            '    if {[info commands add_nonscan_instances] ne ""} {',
            '        if {[info commands get_instances] ne ""} {',
            '            set _ni ""',
            "            if {[catch { set _ni [get_instances -silent $hinst_pat] }]} {",
            "                catch { set _ni [get_instances $hinst_pat] }",
            "            }",
            '            if {$_ni ne "" && [sizeof_collection $_ni] > 0} {',
            "                catch { add_nonscan_instances $_ni }",
            "            }",
            "        } else {",
            "            catch { add_nonscan_instances $hinst_pat }",
            "        }",
            "        return",
            "    }",
            "    # 2. Cadence Genus / Modus (Stylus CUI)",
            '    if {[info commands get_db] ne "" && [info commands set_db] ne ""} {',
            '        set ffs [get_db insts "${hinst_pat}/*" -if {.is_sequential == true}]',
            "        if {[llength $ffs] > 0} {",
            "            catch { set_db $ffs .dft_dont_scan true }",
            "        }",
            "        return",
            "    }",
            "    # 3. Synopsys DC / FC / TestMAX",
            '    set ffs [get_cells -quiet -hier -filter "full_name =~ ${hinst_pat}/* && is_sequential == true"]',
            "    if {[sizeof_collection $ffs] > 0} {",
            "        catch { set_scan_element false $ffs }",
            "    }",
            "}",
            "",
            "proc _crg_mark_nonscan_leaf {leaf_pat} {",
            '    if {[info commands add_nonscan_instances] ne ""} {',
            '        if {[info commands get_instances] ne ""} {',
            '            set _ni ""',
            "            if {[catch { set _ni [get_instances -silent $leaf_pat] }]} {",
            "                catch { set _ni [get_instances $leaf_pat] }",
            "            }",
            '            if {$_ni ne "" && [sizeof_collection $_ni] > 0} {',
            "                catch { add_nonscan_instances $_ni }",
            "            }",
            "        } else {",
            "            catch { add_nonscan_instances $leaf_pat }",
            "        }",
            "        return",
            "    }",
            '    if {[info commands get_db] ne "" && [info commands set_db] ne ""} {',
            "        set ffs [get_db insts $leaf_pat -if {.is_sequential == true}]",
            "        if {[llength $ffs] > 0} {",
            "            catch { set_db $ffs .dft_dont_scan true }",
            "        }",
            "        return",
            "    }",
            '    set ffs [get_cells -quiet -hier -filter "full_name =~ ${leaf_pat} && is_sequential == true"]',
            "    if {[sizeof_collection $ffs] > 0} {",
            "        catch { set_scan_element false $ffs }",
            "    }",
            "}",
            "",
        ]
    )
    for c in crgs:
        cid = c.spec.config.crg_id
        lines.append(f"# --- Non-Scan Sub-Instances & Top Glue FFs: {cid} ({c.spec.config.module_name}) ---")
        lines.append(f"set _hp [_crg_hp {cid}]")
        for hinst in _collect_nonscan_hinsts(c):
            lines.append(f'_crg_mark_nonscan_hinst "${{_hp}}{hinst}"')
        for lpat in _collect_nonscan_leaf_pats(c):
            lines.append(f'_crg_mark_nonscan_leaf "${{_hp}}{lpat}"')
        lines.append("")
    return "\n".join(lines)


def generate_dft_handoff_yaml(target: StitchedSoc | AnalyzedCrg, hier_prefix: str = "") -> str:
    """Generate machine-readable DFT handoff manifest (`<scope>_dft_handoff.yaml`)."""
    if isinstance(target, StitchedSoc):
        pfx = target.scope_name
        crgs = target.crgs
        rel_hier_by_crg = dict(target.rel_hier_by_crg)
    else:
        pfx = target.spec.config.module_name
        crgs = [target]
        rel_hier_by_crg = {target.spec.config.crg_id: hier_prefix.strip("/")}

    occ_points: list[dict] = []
    dft_ctrl_ports: list[dict] = []
    reset_bypass_map: list[dict] = []
    non_scan_hinsts: list[str] = []
    non_scan_leaf_pats: list[str] = []

    for c in crgs:
        cid = c.spec.config.crg_id
        cfg = c.spec.config
        rh = rel_hier_by_crg.get(cid, "").strip("/")
        hp = f"{rh}/" if rh else ""

        for cname in c.clk_topo_order:
            n = c.clk_nodes_map[cname]
            if n.cell_type != "OCC":
                continue
            in_pin = "clk_in" if cfg.dft_occ_mode == "EXTERNAL" else "fast_clk"
            ag = ",".join(c.clk_async_groups.get(cname, []))
            occ_points.append(
                {
                    "crg_id": cid,
                    "channel": n.channel_name or cname,
                    "occ_mode": cfg.dft_occ_mode,
                    "inst_path": f"{hp}u_clk_tree/u_{cname}",
                    "fast_clk_pin": f"{hp}u_clk_tree/u_{cname}/{in_pin}",
                    "clk_out_pin": f"{hp}u_clk_tree/u_{cname}/clk_out",
                    "max_freq_mhz": round(c.clk_freq_max[cname], 4),
                    "async_group": ag,
                    "scan_clk": cfg.dft_scan_clk,
                    "external_occ_required": cfg.dft_occ_mode == "EXTERNAL",
                }
            )

        dft_ctrl_ports.append(
            {
                "crg_id": cid,
                "hier_prefix": rh,
                "ports": {
                    cfg.dft_scan_mode: {"FUNC": 0, "STUCKAT": 1, "STUCKAT_CAPTURE": 1, "ATSPEED_SHIFT": 1, "ATSPEED_CAPTURE": 1, "MBIST": 1},
                    cfg.dft_atpg_mode: {"FUNC": 0, "STUCKAT": 1, "STUCKAT_CAPTURE": 1, "ATSPEED_SHIFT": 1, "ATSPEED_CAPTURE": 1, "MBIST": 0},
                    cfg.dft_atspeed_mode: {"FUNC": 0, "STUCKAT": 0, "STUCKAT_CAPTURE": 0, "ATSPEED_SHIFT": 1, "ATSPEED_CAPTURE": 1, "MBIST": 1},
                    cfg.dft_scan_en: {"FUNC": 0, "STUCKAT": 1, "STUCKAT_CAPTURE": 0, "ATSPEED_SHIFT": 1, "ATSPEED_CAPTURE": 0, "MBIST": 0},
                    cfg.dft_cg_en: {"FUNC": 0, "STUCKAT": 1, "STUCKAT_CAPTURE": 1, "ATSPEED_SHIFT": 1, "ATSPEED_CAPTURE": 1, "MBIST": 1},
                    cfg.dft_occ_bypass: {"FUNC": 0, "STUCKAT": 1, "STUCKAT_CAPTURE": 1, "ATSPEED_SHIFT": 0, "ATSPEED_CAPTURE": 0, "MBIST": 1},
                    cfg.dft_pll_bypass: {"FUNC": 0, "STUCKAT": 1, "STUCKAT_CAPTURE": 1, "ATSPEED_SHIFT": 0, "ATSPEED_CAPTURE": 0, "MBIST": 0},
                    cfg.dft_rst_bypass: {"FUNC": 0, "STUCKAT": 1, "STUCKAT_CAPTURE": 1, "ATSPEED_SHIFT": 1, "ATSPEED_CAPTURE": 1, "MBIST": 1},
                    cfg.dft_rst_n: {"FUNC": 1, "STUCKAT": 1, "STUCKAT_CAPTURE": 1, "ATSPEED_SHIFT": 1, "ATSPEED_CAPTURE": 1, "MBIST": 1},
                },
            }
        )

        rst_entries: list[dict] = []
        for rname in c.rst_topo_order:
            rn = c.rst_nodes_map[rname]
            rst_entries.append(
                {
                    "rst_name": rname,
                    "rst_mode": rn.rst_mode,
                    "dft_bypass": rn.dft_bypass,
                    "bypass_ctrl": f"{hp}{cfg.dft_rst_bypass}",
                    "bypass_val_port": f"{hp}{cfg.dft_rst_n}",
                }
            )
        reset_bypass_map.append(
            {
                "crg_id": cid,
                "dft_rst_bypass": f"{hp}{cfg.dft_rst_bypass}",
                "dft_rst_n": f"{hp}{cfg.dft_rst_n}",
                "resets": rst_entries,
            }
        )

        for hinst in _collect_nonscan_hinsts(c):
            non_scan_hinsts.append(f"{hp}{hinst}")
        for lpat in _collect_nonscan_leaf_pats(c):
            non_scan_leaf_pats.append(f"{hp}{lpat}")

    payload = {
        "scope": pfx,
        "dft_occ_mode": crgs[0].spec.config.dft_occ_mode if crgs else "PLACEHOLDER",
        "dft_occ_modes_by_crg": {c.spec.config.crg_id: c.spec.config.dft_occ_mode for c in crgs},
        "occ_insertion_points": occ_points,
        "dft_control_ports": dft_ctrl_ports,
        "reset_bypass_map": reset_bypass_map,
        "non_scan_hinsts": non_scan_hinsts,
        "non_scan_leaf_patterns": non_scan_leaf_pats,
    }
    return "# AUTO-GENERATED BY soc_crg TOOLCHAIN — COMMERCIAL DFT HANDOFF MANIFEST\n" + dump_yaml(payload)


def generate_upf_handoff_yaml(soc: StitchedSoc) -> str:
    """Generate UPF Cross-Voltage-Domain Handoff Manifest (`<scope>_upf_handoff.yaml`).
    Summarizes per-CRG voltage rails/corners, cold-POR AON registers, and every cross-CRG
    clock/reset boundary crossing with level-shifter & isolation guidance.
    """
    crg_domains: list[dict] = []
    voltages_by_crg: dict[str, set[int]] = {}
    for c in soc.crgs:
        cid = c.spec.config.crg_id
        vs = sorted({rm.mode.voltage_mv for rm in c.resolved_modes})
        voltages_by_crg[cid] = set(vs)
        cold_regs = [r.name for r in c.registers if r.cold_reset]
        crg_domains.append(
            {
                "crg_id": cid,
                "subsys": c.spec.config.subsys_name,
                "hier_instance": soc.rel_hier_by_crg.get(cid, c.spec.config.hier_instance),
                "voltage_corners_mv": vs,
                "has_dvfs": len(vs) > 1,
                "cold_por_registers": cold_regs,
            }
        )

    crossings: list[dict] = []
    for lk in soc.clock_links + soc.reset_links:
        v_src = voltages_by_crg.get(lk.src_crg, set())
        v_dst = voltages_by_crg.get(lk.dst_crg, set())
        diff_v = bool(v_src and v_dst and v_src != v_dst) or bool(v_src ^ v_dst)
        crossings.append(
            {
                "kind": lk.kind,
                "src": f"{lk.src_crg}.{lk.src_signal}",
                "dst": f"{lk.dst_crg}.{lk.dst_signal}",
                "is_shared_root": lk.is_shared_root,
                "src_voltages_mv": sorted(v_src),
                "dst_voltages_mv": sorted(v_dst),
                "level_shifter_required": diff_v,
                "isolation_required": (not lk.is_shared_root) and (diff_v or lk.src_crg != lk.dst_crg),
                "clamp_value": (
                    0
                    if lk.kind == "CLOCK"
                    else (
                        0
                        if (
                            lk.dst_crg in soc.crg_by_mod
                            and lk.dst_signal in soc.crg_by_mod[lk.dst_crg].rst_sources_map
                            and soc.crg_by_mod[lk.dst_crg].rst_sources_map[lk.dst_signal].active_low
                        )
                        else 1
                    )
                ),
            }
        )

    payload = {
        "scope": soc.scope_name,
        "has_bidirectional_links": soc.has_bidirectional_links,
        "power_domains": crg_domains,
        "cross_domain_crossings": crossings,
    }
    return "# AUTO-GENERATED BY soc_crg TOOLCHAIN — UPF POWER-DOMAIN HANDOFF MANIFEST\n" + dump_yaml(payload)


def write_constraint_files(crg: AnalyzedCrg, out_dir: Path, hier_prefix: str = "") -> list[Path]:
    """Write Synthesis/PnR/CTS dont_touch, VC SpyGlass, JasperGold, and Commercial DFT handoff files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    mod = crg.spec.config.module_name

    p_dt = out_dir / f"{mod}_dont_touch.tcl"
    p_vc = out_dir / f"{mod}_vc_spyglass.tcl"
    p_jg = out_dir / f"{mod}_jaspergold_cdc.tcl"
    p_ns = out_dir / f"{mod}_dft_nonscan.tcl"
    p_dc = out_dir / f"{mod}_dft_crg_case.tcl"
    p_dh = out_dir / f"{mod}_dft_handoff.yaml"

    p_dt.write_text(generate_dont_touch_tcl(crg, hier_prefix=hier_prefix), encoding="utf-8")
    p_vc.write_text(generate_vc_spyglass_tcl(crg, hier_prefix=hier_prefix), encoding="utf-8")
    p_jg.write_text(generate_jaspergold_cdc_tcl(crg, hier_prefix=hier_prefix), encoding="utf-8")
    p_ns.write_text(generate_dft_nonscan_tcl(crg, hier_prefix=hier_prefix), encoding="utf-8")
    p_dc.write_text(generate_dft_crg_case_tcl(crg, hier_prefix=hier_prefix), encoding="utf-8")
    p_dh.write_text(generate_dft_handoff_yaml(crg, hier_prefix=hier_prefix), encoding="utf-8")

    return [p_dt, p_vc, p_jg, p_ns, p_dc, p_dh]


def write_full_soc_constraints(soc: StitchedSoc, out_dir: Path) -> list[Path]:
    """Write parameterized Full-Chip or Partial-Scope hierarchical dont_touch/CTS, VC SpyGlass, and JasperGold Tcl scripts."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pfx = soc.scope_name
    mod_defaults = [
        (c.spec.config.crg_id, soc.rel_hier_by_crg.get(c.spec.config.crg_id, c.spec.config.hier_instance).strip("/"))
        for c in soc.crgs
    ]
    crg_list = ", ".join(m for m, _ in mod_defaults)

    # 1. dont_touch.tcl (preservation, CTS skew groups & ignore pins)
    dt_parts: list[str] = [
        "#==============================================================================",
        f"# File  : {pfx}_dont_touch.tcl",
        f"# Scope : Hierarchical Preservation & CTS Rules ({crg_list})",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    dt_parts.extend(_emit_hier_cfg(mod_defaults))
    dt_parts.extend(_emit_preserve_helpers())
    all_lins: dict[str, dict[str, list[_SdcLineage]]] = {}
    used_clk_names: set[str] = set()
    ext_clk_by_dst: dict[tuple[str, str], _SdcLineage] = {}
    if soc.is_partial and soc.external_clk_ins:
        seen_ext_names: dict[tuple[str, str], str] = {}
        for ep in soc.external_clk_ins:
            key = (ep.from_crg or "", ep.up_sig)
            if key not in seen_ext_names:
                cname = ep.up_sig if ep.up_sig not in used_clk_names else f"ext_{ep.from_crg}_{ep.up_sig}".strip("_")
                while cname in used_clk_names:
                    cname = f"ext_{cname}"
                used_clk_names.add(cname)
                seen_ext_names[key] = cname
            cname = seen_ext_names[key]
            ext_clk_by_dst[(ep.dst_crg, ep.dst_signal)] = _SdcLineage(
                sdc_clk_name=cname,
                root_source=cname,
                async_group=ep.async_group or f"grp_{ep.up_sig}",
                freq_max=ep.freq_mhz_max,
            )
    for crg in soc.crgs:
        cid = crg.spec.config.crg_id
        ext_map = {
            lk.dst_signal: list(all_lins[lk.src_crg][lk.src_signal])
            for lk in soc.clock_links
            if lk.dst_crg == cid and lk.src_signal in all_lins.get(lk.src_crg, {})
        }
        for (d_cid, d_sig), lin in ext_clk_by_dst.items():
            if d_cid == cid and d_sig not in ext_map:
                ext_map[d_sig] = [lin]
        lins = _compute_sdc_lineages(crg, external_top_in_lineages=ext_map, used_clk_names=used_clk_names)
        all_lins[cid] = lins
        dt_parts.extend(_emit_dont_touch_body(crg, sdc_lineages=lins))

    # 2. VC SpyGlass Tcl (SINGLE unified chip-top POR / deduped external reset roots)
    vc_parts: list[str] = [
        "#==============================================================================",
        f"# File  : {pfx}_vc_spyglass.tcl",
        "# Scope : Synopsys VC SpyGlass CDC & RDC Setup (Native Tcl + SDC)",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
    ]
    sync_stages_vals = [c.spec.config.cdc_sync_stages for c in soc.crgs] if soc.crgs else [2]
    min_cdc_stages = min(sync_stages_vals)
    mixed_stages_warn: list[str] = []
    if len(set(sync_stages_vals)) > 1:
        detail = ", ".join(f"{c.spec.config.crg_id}={c.spec.config.cdc_sync_stages}" for c in soc.crgs)
        print(f"[WARN] Mixed cdc_sync_stages across stitched CRGs ({detail}); using min={min_cdc_stages} for full-chip CDC checks.", file=sys.stderr)
        mixed_stages_warn.append(f"# [WARN] Mixed cdc_sync_stages ({detail}); enforcing min={min_cdc_stages}")
    vc_parts.extend(_emit_hier_cfg(mod_defaults))
    vc_parts.extend(
        [
            f"read_sdc ../sdc/{pfx}_func.sdc",
            "set_app_var cdc_enable_cdc_setup_check true",
            "set_app_var cdc_check_glitch_on_sync   true",
            *mixed_stages_warn,
            f"set_cdc_sync_cell  -modules {{crg_cdc_sync}} -num_flops {min_cdc_stages}",
            "set_cdc_reset_sync -modules {crg_rst_sync}",
            "",
        ]
    )
    if soc.is_partial and soc.external_rst_ins:
        ext_rst_groups: dict[tuple[str, str], list] = defaultdict(list)
        for ep in soc.external_rst_ins:
            ext_rst_groups[(ep.from_crg or "", ep.up_sig)].append(ep)
        for (from_crg, up_sig), eps in ext_rst_groups.items():
            sense = "low" if eps[0].active_low else "high"
            if len(eps) == 1:
                ep = eps[0]
                vc_parts.append(f"set _hp_ext [_crg_hp {ep.dst_crg}]")
                vc_parts.append(
                    f'if {{$_hp_ext eq ""}} {{ create_reset -name {up_sig} -type async -sense {sense} [get_ports {ep.dst_signal}] }} '
                    f'else {{ create_reset -name {up_sig} -type async -sense {sense} [get_pins "${{_hp_ext}}{ep.dst_signal}"] }}'
                )
            else:
                vc_parts.append('set _ext_rst_pins ""')
                for ep in eps:
                    vc_parts.append(f"set _hp_ext [_crg_hp {ep.dst_crg}]")
                    vc_parts.append(
                        f'if {{$_hp_ext eq ""}} {{ append_to_collection _ext_rst_pins [get_ports {ep.dst_signal}] }} '
                        f'else {{ append_to_collection _ext_rst_pins [get_pins "${{_hp_ext}}{ep.dst_signal}"] }}'
                    )
                vc_parts.append(f"create_reset -name {up_sig} -type async -sense {sense} $_ext_rst_pins")
    # Shared-root broadcast resets (e.g. chip-top por_rst_n fanning out in parallel to top + sub-CRGs):
    # aggregate ALL fanout pins into one VC SpyGlass create_reset so downstream CRGs are never undeclared!
    shared_rst_groups: dict[tuple[str, str], list[tuple[str, str, bool]]] = defaultdict(list)
    shared_rst_names_by_crg: dict[str, set[str]] = defaultdict(set)
    for lk in soc.reset_links:
        if not lk.is_shared_root:
            continue
        key = (lk.src_crg, lk.src_signal)
        src_c = soc.crg_by_mod.get(lk.src_crg)
        src_rs = src_c.rst_sources_map.get(lk.src_signal) if src_c is not None else None
        is_alow = src_rs.active_low if src_rs is not None else True
        if (lk.src_crg, lk.src_signal, is_alow) not in shared_rst_groups[key]:
            shared_rst_groups[key].append((lk.src_crg, lk.src_signal, is_alow))
        shared_rst_names_by_crg[lk.src_crg].add(lk.src_signal)
        dst_c = soc.crg_by_mod.get(lk.dst_crg)
        dst_rs = dst_c.rst_sources_map.get(lk.dst_signal) if dst_c is not None else None
        dst_alow = dst_rs.active_low if dst_rs is not None else is_alow
        if (lk.dst_crg, lk.dst_signal, dst_alow) not in shared_rst_groups[key]:
            shared_rst_groups[key].append((lk.dst_crg, lk.dst_signal, dst_alow))
        shared_rst_names_by_crg[lk.dst_crg].add(lk.dst_signal)

    if shared_rst_groups:
        vc_parts.append("# --- Shared-Root Broadcast Resets (parallel fanout across TOP + Sub-CRGs) ---")
        for (_, up_sig), entries in shared_rst_groups.items():
            sense = "low" if entries[0][2] else "high"
            vc_parts.append('set _shared_rst_pins ""')
            for r_cid, r_sig, _ in entries:
                vc_parts.append(f"set _hp_sr [_crg_hp {r_cid}]")
                vc_parts.append(
                    f'if {{$_hp_sr eq ""}} {{ append_to_collection _shared_rst_pins [get_ports {r_sig}] }} '
                    f'else {{ append_to_collection _shared_rst_pins [get_pins "${{_hp_sr}}{r_sig}"] }}'
                )
            vc_parts.append(f"create_reset -name {up_sig} -type async -sense {sense} $_shared_rst_pins")
        vc_parts.append("")

    vc_emitted_rsts: set[str] = set()
    for crg in soc.crgs:
        cid_c = crg.spec.config.crg_id
        vc_parts.extend(
            _emit_vc_spyglass_body(
                crg,
                include_top_in_resets=False,
                emitted_global_rsts=vc_emitted_rsts,
                skip_shared_rsts=shared_rst_names_by_crg.get(cid_c),
            )
        )

    # 3. JasperGold CDC/RDC Tcl
    jg_parts: list[str] = [
        "#==============================================================================",
        f"# File  : {pfx}_jaspergold_cdc.tcl",
        "# Scope : Cadence JasperGold CDC & RDC Setup (Native Tcl + SDC)",
        "# AUTO-GENERATED BY soc_crg TOOLCHAIN — DO NOT EDIT MANUALLY",
        "#==============================================================================",
        "",
        "set_hierarchy_separator /",
        "",
    ]
    jg_parts.extend(_emit_hier_cfg(mod_defaults))
    jg_parts.extend(
        [
            f"check_cdc -sdc ../sdc/{pfx}_func.sdc",
            *mixed_stages_warn,
            f"check_cdc -scheme sync_chain -module crg_cdc_sync -min_length {min_cdc_stages}",
            "config_rtlds -reset_sync -module crg_rst_sync",
            "",
        ]
    )
    if soc.is_partial and soc.external_rst_ins:
        seen_jg_pins: set[tuple[str, str]] = set()
        for ep in soc.external_rst_ins:
            pkey = (ep.dst_crg, ep.dst_signal)
            if pkey in seen_jg_pins:
                continue
            seen_jg_pins.add(pkey)
            pol = "-low" if ep.active_low else "-high"
            jg_parts.append(f"set _hp_ext [_crg_hp {ep.dst_crg}]")
            jg_parts.append(f'config_rtlds -reset -add "${{_hp_ext}}{ep.dst_signal}" {pol}')
    jg_emitted_rsts: set[str] = set()
    for crg in soc.crgs:
        cid_c = crg.spec.config.crg_id
        jg_parts.extend(
            _emit_jaspergold_body(
                crg,
                include_top_in_resets=False,
                emitted_global_rsts=jg_emitted_rsts,
                shared_root_rsts=shared_rst_names_by_crg.get(cid_c),
            )
        )

    p_dt = out_dir / f"{pfx}_dont_touch.tcl"
    p_vc = out_dir / f"{pfx}_vc_spyglass.tcl"
    p_jg = out_dir / f"{pfx}_jaspergold_cdc.tcl"
    p_ns = out_dir / f"{pfx}_dft_nonscan.tcl"
    p_dc = out_dir / f"{pfx}_dft_crg_case.tcl"
    p_dh = out_dir / f"{pfx}_dft_handoff.yaml"
    p_upf = out_dir / f"{pfx}_upf_handoff.yaml"

    p_dt.write_text("\n".join(dt_parts) + "\n", encoding="utf-8")
    p_vc.write_text("\n".join(vc_parts) + "\n", encoding="utf-8")
    p_jg.write_text("\n".join(jg_parts) + "\n", encoding="utf-8")
    p_ns.write_text(generate_dft_nonscan_tcl(soc), encoding="utf-8")
    p_dc.write_text(generate_dft_crg_case_tcl(soc), encoding="utf-8")
    p_dh.write_text(generate_dft_handoff_yaml(soc), encoding="utf-8")
    p_upf.write_text(generate_upf_handoff_yaml(soc), encoding="utf-8")
    return [p_dt, p_vc, p_jg, p_ns, p_dc, p_dh, p_upf]
