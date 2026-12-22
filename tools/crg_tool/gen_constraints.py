"""Backend Signoff Constraint Generators (Synthesis/PnR/CTS, VC SpyGlass CDC/RDC, JasperGold CDC/RDC).

Generates parameterized modern Tcl + SDC signoff scripts:
  1. `*_dont_touch.tcl`      : Tool-aware DC/FC/ICC2 & Genus/Innovus Stylus CUI preservation,
                               SDC anchor ungroup protection (incl. ICG/BUF), CTS skew groups
                               for `crg_sync_div_grp`, and CTS ignore pins for debug/internal flops.
  2. `*_vc_spyglass.tcl`     : Synopsys VC SpyGlass CDC/RDC native Tcl setup (consumes *_vc_cdc.sdc;
                               single shared chip-top `por_rst_n` root; `crg_cbc` NOT blackboxed!).
  3. `*_jaspergold_cdc.tcl`  : Cadence JasperGold CDC/RDC native Tcl setup (dot-separated hierarchy).

All scripts honor the same `CRG_HIER(<crg_id>)` Tcl array override across single & multi-instance SoCs.
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

from .script_io import (
    compute_soc_provenance,
    compute_spec_sha256,
    get_active_spec_sha256,
    provenance_context,
    write_script,
)
from .gen_sdc import _SdcLineage, _compute_sdc_lineages, _generate_full_soc_func_or_mode, generate_dft_crg_case_tcl
from .graph import AnalyzedCrg
from .soc_stitch import StitchedSoc
from .yaml_io import dump_yaml


def _quasi_static_signals(crg: AnalyzedCrg) -> list[str]:
    """Collect truly quasi-static CRG CSR config nets (DFT ports already have set_case_analysis 0 in func SDC)."""
    sigs: list[str] = []
    for r in crg.registers:
        for f in r.fields:
            if f.kind == "RST_MASK" and not any(src.name == f.target_node for src in crg.rst_mask_sources):
                continue
            if f.kind in {"OBS_EN", "OBS_SEL", "OBS_DIV", "RST_MASK"} and f.signal_name:
                sigs.append(f.signal_name)
    if crg.spec.config.dft_occ_mode == "INTERNAL":
        sigs.extend(f"u_clk_tree/u_{n.name}/cap_mask_q" for n in crg.spec.clk_nodes if n.cell_type == "OCC")
    return sigs


def _emit_hier_cfg(mod_defaults: list[tuple[str, str]], *, is_stitched: bool = False) -> list[str]:
    lines = [
        "# Parameterized CRG hierarchy paths (supports CRG_HIER(<id>) array, scalar CRG_SDC_HIER, or scalar CRG_HIER)",
        "# Defaults stay private in _CRG_DEFAULT_HIER so sourcing never mutates caller's global CRG_HIER.",
        "unset -nocomplain _CRG_DEFAULT_HIER",
        "array set _CRG_DEFAULT_HIER {}",
    ]
    for mod, default_h in mod_defaults:
        pad = " " * max(1, 18 - len(mod))
        lines.append(f'set _CRG_DEFAULT_HIER({mod}){pad}"{default_h}"')
    lines.append(f"set _CRG_STITCHED_SCOPE {int(is_stitched)}")
    lines.extend(
        [
            "proc _crg_hp {mod} {",
            "    global CRG_HIER CRG_SDC_HIER _CRG_DEFAULT_HIER _CRG_STITCHED_SCOPE",
            '    set base ""',
            '    if {[info exists _CRG_DEFAULT_HIER($mod)]} { set base [string trim $_CRG_DEFAULT_HIER($mod) "/"] }',
            '    set ovr ""',
            '    if {[info exists CRG_SDC_HIER] && ![array exists CRG_SDC_HIER]} {',
            '        set ovr [string trim $CRG_SDC_HIER "/"]',
            '    } elseif {[info exists CRG_HIER] && ![array exists CRG_HIER]} {',
            '        set ovr [string trim $CRG_HIER "/"]',
            "    }",
            '    if {$ovr ne ""} {',
            "        if {$_CRG_STITCHED_SCOPE} {",
            '            set h [expr {$base eq "" ? $ovr : "${ovr}/${base}"}]',
            "        } else {",
            "            set h $ovr",
            "        }",
            '    } elseif {[array exists CRG_HIER] && [info exists CRG_HIER($mod)]} {',
            '        set h [string trim $CRG_HIER($mod) "/"]',
            "    } else {",
            "        set h $base",
            "    }",
            '    if {$h eq ""} { return "" }',
            '    return "${h}/"',
            "}",
            "",
        ]
    )
    return lines


def _emit_db_lookup() -> list[str]:
    return [
        "proc _crg_hier_patterns {pattern} {",
        "    # Match dot-separated generate scopes and slash-separated instance paths.",
        "    set patterns [list $pattern]",
        "    set dotted $pattern",
        "    foreach scope [split $pattern /] {",
        "        if {[string match gen_* $scope]} {",
        '            set dotted [string map [list "${scope}/" "${scope}."] $dotted]',
        "        }",
        "    }",
        "    if {$dotted ne $pattern} { set patterns [linsert $patterns 0 $dotted] }",
        "    return $patterns",
        "}",
        "proc _crg_db_lookup {kind pattern {filter {}}} {",
        "    set hits {}",
        "    foreach pat [_crg_hier_patterns $pattern] {",
        '        if {$filter eq ""} {',
        "            if {[catch {get_db $kind $pat} objs]} { continue }",
        "        } else {",
        "            if {[catch {get_db $kind $pat -if $filter} objs]} { continue }",
        "        }",
        "        foreach obj $objs { lappend hits $obj }",
        "    }",
        "    return [lsort -unique $hits]",
        "}",
    ]


def _emit_preserve_helpers() -> list[str]:
    """Emit tool-aware preservation and CTS helpers for Synopsys DC/FC/ICC2 & Cadence Stylus CUI."""
    return [
        "proc _crg_is_cadence_cui {} {",
        '    return [expr {[info commands get_db] ne "" && [info commands set_db] ne ""}]',
        "}",
        "proc _crg_is_synopsys_pnr {} {",
        '    return [expr {[info exists ::synopsys_program_name] && ($::synopsys_program_name eq "icc2_shell" || $::synopsys_program_name eq "fc_shell")}]',
        "}",
        *_emit_db_lookup(),
        "proc _crg_mapped_insts {insts} {",
        "    # A design can contain explicit library cells even before technology mapping.",
        "    set state [get_db current_design .state]",
        "    set mapped {}",
        "    foreach inst $insts {",
        "        set libs [get_db $inst .lib_cells]",
        "        set base [get_db $inst .base_cell]",
        '        if {![llength $libs] || $base eq "" || $base eq "0x0"} { continue }',
        "        if {[regexp -nocase {generic|unmapped} $base]} { continue }",
        '        if {[get_db $base .is_timing_defined] eq "true"} { lappend mapped $inst }',
        "    }",
        '    if {$state eq "mapped" && [llength $insts] && ![llength $mapped]} {',
        '        puts stderr "CRG warning: no timing-defined cells in $insts"',
        "    }",
        "    return $mapped",
        "}",
        "proc _crg_fpga {} {",
        '    return [expr {[info commands set_property] ne "" && [info commands get_cells] ne "" && [info commands sizeof_collection] eq ""}]',
        "}",
        "proc _crg_apply_preserve {pattern mode} {",
        "    if {[_crg_fpga]} { return }",
        "    if {[_crg_is_cadence_cui]} {",
        "        set insts [_crg_db_lookup insts $pattern]",
        "        # Genus permits leaf preservation only on mapped cells. Re-source after syn_map.",
        '        if {[string match -nocase *genus* [get_db program_name]]} {',
        "            set insts [_crg_mapped_insts $insts]",
        "        }",
        "        if {[llength $insts] == 0} { return }",
        '        set policy [expr {$mode eq "size_only" ? "size_ok" : "true"}]',
        "        if {[catch {set_db $insts .preserve $policy} reason]} {",
        '            if {[string match -nocase *genus* [get_db program_name]]} { error $reason }',
        '            puts stderr "CRG warning: cannot preserve $pattern ($reason)"',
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
        "proc _crg_keep_hierarchy {pattern {stub 0}} {",
        "    if {[_crg_fpga]} {",
        "        foreach pat [_crg_hier_patterns $pattern] {",
        '            set cells [get_cells -quiet -hierarchical -filter "NAME =~ $pat"]',
        "            if {[llength $cells]} { set_property KEEP_HIERARCHY TRUE $cells }",
        "        }",
        "        return",
        "    }",
        "    # Boundary & ungroup protection ONLY — NEVER apply set_dont_touch on hierarchical",
        "    # clock containers like u_clk_tree (would block CTS buffering, sizing & DRV fixing!)",
        "    if {[_crg_is_cadence_cui]} {",
        "        if {![string match -nocase *genus* [get_db program_name]]} { return }",
        "        set hinsts [_crg_db_lookup hinsts $pattern]",
        '        set anchor [expr {$stub || [string match "*u_anchor_*" $pattern]}]',
        "        if {[llength $hinsts] == 0} {",
        '            if {$anchor} { puts stderr "CRG warning: missing clock anchor $pattern" }',
        "            return",
        "        }",
        "        if {[catch {set_db $hinsts .ungroup_ok strict_no}]} {",
        "            set_db $hinsts .ungroup_ok false",
        "        }",
        "        # Boundary optimization is a module/subdesign property, never an hinst property.",
        "        if {[catch {get_db $hinsts .module} modules] || ![llength $modules]} {",
        "            set modules [get_db $hinsts .subdesign]",
        "        }",
        '        if {![llength $modules]} { error "CRG: no module for $pattern" }',
        "        set_db $modules .boundary_opto false",
        "        # Preserve only the pass-through anchor module, never the clock tree.",
        "        if {$anchor} {",
        '            set leaves [_crg_db_lookup insts "${pattern}/*"]',
        "            if {![llength $leaves]} {",
        "                set_db $modules .preserve true",
        "            }",
        "        }",
        "    } else {",
        '        set cells [get_cells -quiet -hier -filter "full_name =~ ${pattern} && is_hierarchical == true"]',
        "        if {[sizeof_collection $cells] == 0} { return }",
        "        catch { set_ungroup $cells false }",
        "        catch { set_boundary_optimization $cells false }",
        "    }",
        "}",
        "",
    ]


def _emit_cts_helpers() -> list[str]:
    """Emit CTS ignore-pin and sync skew-group helpers exclusively for *_cts_innovus.tcl."""
    return [
        "proc _crg_is_cadence_cui {} {",
        '    return [expr {[info commands get_db] ne "" && [info commands set_db] ne ""}]',
        "}",
        *_emit_db_lookup(),
        "proc _crg_fpga {} {",
        '    return [expr {[info commands set_property] ne "" && [info commands get_cells] ne "" && [info commands sizeof_collection] eq ""}]',
        "}",
        "proc _crg_cts_ignore_clk_pins {pattern} {",
        "    if {[_crg_fpga]} { return }",
        '    if {[info commands create_skew_group] eq "" && [info commands create_ccopt_skew_group] ne ""} {',
        '        set pins [get_pins -quiet -hier -filter "full_name =~ ${pattern} && is_clock_pin == true"]',
        "        foreach_in_collection pin $pins {",
        "            set_ccopt_property -pin [get_object_name $pin] sink_type ignore",
        "        }",
        "        return",
        "    }",
        "    if {[_crg_is_cadence_cui]} {",
        '        if {[info commands create_skew_group] eq ""} { return }',
        "        set ck_pins [_crg_db_lookup pins $pattern {.is_clock == true}]",
        "        if {[llength $ck_pins] > 0} { set_db $ck_pins .cts_sink_type ignore }",
        "    } else {",
        '        set ck_pins [get_pins -quiet -hier -filter "full_name =~ ${pattern} && is_clock_pin == true"]',
        "        if {[sizeof_collection $ck_pins] > 0} {",
        "            catch { set_clock_balance_points -consider_for_balancing false -balance_points $ck_pins }",
        "        }",
        "    }",
        "}",
        "proc _crg_sync_clk_key {clk_name base_name} {",
        '    if {$base_name ne ""} {',
        "        set work $clk_name",
        '        if {[info exists ::CRG_CLK_PREFIX] && $::CRG_CLK_PREFIX ne ""} {',
        "            set plen [string length $::CRG_CLK_PREFIX]",
        '            if {[string range $work 0 [expr {$plen - 1}]] eq $::CRG_CLK_PREFIX} {',
        "                set work [string range $work $plen end]",
        "            }",
        "        }",
        '        set sep "${base_name}__"',
        "        set idx [string first $sep $work]",
        "        if {$idx >= 0} {",
        '            return [string range $work [expr {$idx + [string length $sep]}] end]',
        "        }",
        '        if {$work eq $base_name || [string match "*_${base_name}" $work]} {',
        '            return "default"',
        "        }",
        r'        set esc [string map {. \. + \+ * \* ? \? ( \( ) \) [ \[ ] \] ^ \^ $ \$} $base_name]',
        r'        if {[regexp "(?:^|_)${esc}(_m\[0-9\]+)\$" $work -> mtag]} {',
        "            return [string range $mtag 1 end]",
        "        }",
        "    }",
        '    set idx [string last "__" $clk_name]',
        '    return [expr {$idx >= 0 ? [string range $clk_name [expr {$idx + 2}] end] : "default"}]',
        "}",
        "proc _crg_encode_tag {raw} {",
        '    set out ""',
        '    foreach ch [split $raw ""] {',
        '        if {[string match {[A-Za-z0-9_]} $ch]} {',
        "            append out $ch",
        "        } else {",
        "            scan $ch %c code",
        '            append out [format "_x%02x_" $code]',
        "        }",
        "    }",
        "    return $out",
        "}",
        "proc _crg_create_sync_skew_group {sg_name anchor_pins {member_bases {}} {inst_hier {}}} {",
        "    if {[_crg_fpga]} { return }",
        '    set _inst_tag ""',
        '    if {[info exists ::CRG_CLK_PREFIX] && $::CRG_CLK_PREFIX ne ""} {',
        "        set _inst_tag [_crg_encode_tag $::CRG_CLK_PREFIX]",
        '    } elseif {$inst_hier ne ""} {',
        '        set _inst_tag [_crg_encode_tag [string trim $inst_hier "/"]]',
        "    }",
        '    set _sg_base [expr {$_inst_tag ne "" ? "${_inst_tag}_${sg_name}" : $sg_name}]',
        '    if {[info commands create_skew_group] eq "" && [info commands create_ccopt_skew_group] ne ""} {',
        "        array set by_domain {}",
        "        set p_idx 0",
        "        foreach p $anchor_pins {",
        "            set base [lindex $member_bases $p_idx]",
        "            incr p_idx",
        "            set pins [get_pins -quiet $p]",
        "            if {![sizeof_collection $pins]} { continue }",
        "            foreach_in_collection clk [get_clocks -quiet -of_objects $pins] {",
        "                set name [get_object_name $clk]",
        "                set key [_crg_sync_clk_key $name $base]",
        "                lappend by_domain($key) $p",
        "            }",
        "        }",
        "        foreach key [array names by_domain] {",
        "            set srcs [lsort -unique $by_domain($key)]",
        "            if {[llength $srcs] < 2} { continue }",
        '            set group [expr {[array size by_domain] == 1 ? $_sg_base : "${_sg_base}__${key}"}]',
        "            create_ccopt_skew_group -name $group -sources $srcs",
        "        }",
        "        return",
        "    }",
        "    if {[_crg_is_cadence_cui]} {",
        '        if {[info commands create_skew_group] eq ""} { return }',
        "        array set _dom_srcs {}",
        "        foreach _clk [get_db clocks] {",
        "            set _c [get_db $_clk .base_name]",
        "            set _csrcs [get_db $_clk .sources.name]",
        "            set _p_idx 0",
        "            foreach _p $anchor_pins {",
        "                set _base [lindex $member_bases $_p_idx]",
        "                incr _p_idx",
        "                if {[lsearch -exact $_csrcs $_p] >= 0} {",
        "                    set _key [_crg_sync_clk_key $_c $_base]",
        '                    set _leaf ""',
        "                    if {[llength [get_db pins -if {.name == $_p}]] > 0} {",
        "                        set _leaf $_p",
        "                    } else {",
        "                        set _hpobj [get_db hpins -if {.name == $_p}]",
        "                        if {[llength $_hpobj] > 0} {",
        "                            set _drv [get_db $_hpobj .net.driver_pins.name]",
        "                            if {[llength $_drv] > 0} {",
        "                                set _leaf [lindex $_drv 0]",
        "                            } else {",
        "                                set _drv2 [get_db $_hpobj .net.driver_ports.name]",
        "                                if {[llength $_drv2] > 0} { set _leaf [lindex $_drv2 0] }",
        "                            }",
        "                        }",
        "                    }",
        '                    if {$_leaf ne ""} { lappend _dom_srcs($_key) $_leaf }',
        "                }",
        "            }",
        "        }",
        "        set _keys [lsort [array names _dom_srcs]]",
        "        foreach _k $_keys {",
        "            set _srcs [lsort -unique $_dom_srcs($_k)]",
        "            if {[llength $_srcs] >= 2} {",
        '                set _g [expr {[llength $_keys] == 1 ? $_sg_base : "${_sg_base}__${_k}"}]',
        "                create_skew_group -name $_g -sources $_srcs",
        "            }",
        "        }",
        "    } else {",
        "        array set _dom_clks {}",
        "        set _p_idx 0",
        "        foreach _p $anchor_pins {",
        "            set _base [lindex $member_bases $_p_idx]",
        "            incr _p_idx",
        "            set _c_col [get_clocks -quiet -of_objects [get_pins -quiet $_p]]",
        "            if {[sizeof_collection $_c_col] == 0} { continue }",
        "            foreach_in_collection _co $_c_col {",
        "                set _cn [get_object_name $_co]",
        "                set _key [_crg_sync_clk_key $_cn $_base]",
        "                lappend _dom_clks($_key) $_cn",
        "            }",
        "        }",
        "        set _keys [lsort [array names _dom_clks]]",
        "        foreach _k $_keys {",
        "            set _cnames [lsort -unique $_dom_clks($_k)]",
        "            if {[llength $_cnames] >= 2} {",
        '                set _g [expr {[llength $_keys] == 1 ? $_sg_base : "${_sg_base}__${_k}"}]',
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


def _emit_dont_touch_body(crg: AnalyzedCrg) -> list[str]:
    mod = crg.spec.config.crg_id
    anchor_insts: list[str] = ["u_clk_tree", "u_rst_tree", "u_csr"]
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
                anchor_insts.append(f"u_clk_tree/u_{cname}/u_occ_scan_icg")
        if cname in crg.clk_anchor_inst:
            a_inst = crg.clk_anchor_inst[cname]
            if a_inst not in anchor_insts:
                anchor_insts.append(a_inst)

    extra_keep: list[str] = []
    if crg.sync_div_groups:
        extra_keep.append("u_clk_tree/u_sync_grp_*")
        if any(g.mode_icg for g in crg.sync_div_groups):
            extra_keep.append("u_clk_tree/u_sync_grp_*/gen_sync_icg/gen_ch*/u_sync_icg")
        if any(g.mode == "SYNC_50DUTY" for g in crg.sync_div_groups):
            extra_keep.append("u_clk_tree/u_sync_grp_*/gen_sync_50duty/gen_ch*/u_sync_out_icg")
            extra_keep.append("u_clk_tree/u_sync_grp_*/gen_sync_50duty/gen_ch*/u_div_mux")
            extra_keep.append("u_clk_tree/u_sync_grp_*/gen_sync_50duty/gen_ch*/u_odd_even_mux")
    from .gen_rtl import _apb_reset_plan, _has_upstream_occ, _ref_only
    cfg = crg.spec.config
    if crg.locked_plls:
        extra_keep.append("u_clk_tree/u_pll_gate_*")
    if any(
        s.src_type in {"OSC", "PAD"}
        and not s.has_lock
        and s.name != cfg.dft_scan_clk
        and not _ref_only(crg, s)
        for s in crg.spec.clk_sources
    ):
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
        f"# --- CRG Preservation Rules: {mod} ({crg.spec.config.crg_role}/{crg.spec.config.subsys_name}) ---",
        f"set _hp [_crg_hp {mod}]",
        "",
        "# 0. Protect parent CRG container & ancestor wrapper hierarchies against ungrouping",
        'set _hp_trim [string trimright $_hp "/"]',
        'if {$_hp_trim ne ""} {',
        '    set _acc ""',
        '    foreach _seg [split $_hp_trim "/"] {',
        '        set _acc [expr {$_acc eq "" ? $_seg : "${_acc}/${_seg}"}]',
        "        _crg_keep_hierarchy $_acc",
        "    }",
        "}",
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
        *(
            ['_crg_keep_hierarchy "${_hp}*u_sync_*"']
            if _has_any_sync_inst(crg, _apb_reset_plan(crg))
            else []
        ),
        '_crg_keep_hierarchy "${_hp}*u_dft_rst_*"',
        '_crg_keep_hierarchy "${_hp}*u_dft_por_rst_mux"',
        *(
            ['_crg_keep_hierarchy "${_hp}*u_dft_apb_clk_mux"']
            if cfg.apb_clk_name != cfg.dft_scan_clk and not _has_upstream_occ(crg, cfg.apb_clk_name)
            else []
        ),
        "",
        "# 3. Protect SDC clock/reset & OCC placeholder anchor boundaries against ungroup (CTS-safe: NO dont_touch!)",
        "foreach inst_rel [list \\",
    ]
    stubs = {f"u_clk_tree/u_{n.name}" for n in crg.spec.clk_nodes
             if n.cell_type == "OCC" and crg.spec.config.dft_occ_mode == "PLACEHOLDER"}
    for a in anchor_insts + extra_keep:
        if a in stubs:
            continue
        lines.append(f'    "{a}" \\')
    lines.extend(
        [
            "] {",
            '    _crg_keep_hierarchy "${_hp}${inst_rel}"',
            "}",
        ]
    )

    if crg.spec.config.dft_occ_mode == "INTERNAL":
        lines.append('_crg_apply_preserve "${_hp}u_clk_tree/*/shift_active*" dont_touch')
    for stub in sorted(stubs):
        lines.append(f'_crg_keep_hierarchy "${{_hp}}{stub}" 1')
    for leaf in ("sync_ff0_q", "sync_pipe_q", "sync_pre_q", "sync_s0_q", "rst_sync_out_q"):
        lines.append(f'_crg_apply_preserve "${{_hp}}*{leaf}_reg*" dont_touch')

    lines.append("# Note: CTS ignore pins & sync skew groups are emitted separately in *_cts_innovus.tcl.")
    lines.append("")
    return lines


def _cts_commands(crg: AnalyzedCrg, *, is_stitched: bool = False) -> list[str]:
    mod = crg.spec.config.crg_id
    lines = [f"set _hp [_crg_hp {mod}]"]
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
    if crg.spec.config.dft_occ_mode == "INTERNAL":
        for n in crg.spec.clk_nodes:
            if n.cell_type == "OCC":
                lines.append(f'_crg_cts_ignore_clk_pins "${{_hp}}u_clk_tree/u_{n.name}/u_sync_rst_scan/*"')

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
            member_bases: list[str] = []
            for ch_idx, m in enumerate(grp.members):
                if m.name in crg.clk_anchor_inst:
                    anchor_pins.append(f'"${{_hp}}{crg.clk_anchor_inst[m.name]}/clk_out"')
                else:
                    anchor_pins.append(f'"${{_hp}}u_clk_tree/u_sync_grp_{grp.group_name}/clk_out\\[{ch_idx}\\]"')
                member_bases.append(m.channel_name or m.name)
            sg_name = f"sg_{mod}_{grp.group_name}"
            inst_arg = ' ""' if is_stitched else ' "$_hp"'
            lines.append(
                f'_crg_create_sync_skew_group {sg_name} [list {" ".join(anchor_pins)}] [list {" ".join(member_bases)}]{inst_arg}'
            )
    lines.append("")
    return lines


def _write_cts(out_dir: Path, name: str, crgs: list[AnalyzedCrg], defaults: list[tuple[str, str]], *, is_stitched: bool = False) -> Path:
    path = out_dir / f"{name}_cts_innovus.tcl"
    lines = _emit_hier_cfg(defaults, is_stitched=is_stitched) + _emit_cts_helpers()
    for crg in crgs:
        lines.extend(_cts_commands(crg, is_stitched=is_stitched))
    write_script(path, "\n".join(lines))
    return path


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
            f'if {{$_hp eq ""}} {{ create_reset -name {r_name} -async -sense {sense} [get_ports {rsrc.name}] }} '
            f'else {{ create_reset -name {r_name} -async -sense {sense} [get_pins "${{_hp}}{rsrc.name}"] }}'
        )
    for sig in qs_sigs:
        lines.append(f'create_static -name "${{_hp}}{sig}"')
    if crg.spec.config.rst_mask_mode == "DEBUG_GATED" and crg.rst_mask_sources:
        lines.append('create_static -name "${_hp}lcs_debug_en"')

    # W-2024.09 pp. 1467–1469: scope each qualifier to its own shadow payload.
    groups = {f"u_clk_tree/u_sync_grp_{g.group_name}": g for g in crg.sync_div_groups}
    for instance, enable, _ in _divider_enablers(crg):
        names = ([m.name for m in groups[instance].members if m.sw_ctrl]
                 if instance in groups else [instance.removeprefix("u_clk_tree/u_")])
        for name in names:
            lines.append(
                f'configure_cdc_data_sync -des_qual "${{_hp}}{instance}/{enable}" '
                f'-from_obj "${{_hp}}div_tx_buf_{name}_q*"'
            )

    if crg.spec.config.enable_clk_obs and crg.clk_obs_sources:
        lines.append("# Clock observation is disabled in the functional SDC.")
        lines.append('create_static -name "${_hp}u_clk_tree/u_clk_obs/obs_en"')
        lines.append('create_static -name "${_hp}u_clk_tree/u_clk_obs/clk_obs_out"')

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


def _read_sdc(filename: str) -> list[str]:
    # Local variable, so sourcing a second block does not inherit the first directory.
    return [
        'set _crg_dir [file normalize [file join [file dirname [info script]] .. sdc]]',
        'if {[info exists CRG_SDC_DIR]} { set _crg_dir [file normalize $CRG_SDC_DIR] }',
        f'read_sdc [file join $_crg_dir {{{filename}}}]',
    ]


def _vc_mux_setup(crgs: list[AnalyzedCrg]) -> list[str]:
    gf = [(c.spec.config.crg_id, n.name) for c in crgs for n in c.spec.clk_nodes if n.cell_type == "GF_MUX"]
    if not gf:
        return []
    opts = "-clock {clk_in} -select {sel_1hot}"
    if not any(n.cell_type == "MUX" for c in crgs for n in c.spec.clk_nodes):
        return [f"define_glitch_free_mux -module crg_clk_mux_n {opts}"]
    # Both policies share a parameterized module. Only mark distinct elaborated variants.
    lines = ["set _plain_refs {}", "set _gf_refs {}"]
    for c in crgs:
        for n in c.spec.clk_nodes:
            if n.cell_type in {"GF_MUX", "MUX"}:
                refs = "_gf_refs" if n.cell_type == "GF_MUX" else "_plain_refs"
                lines.append(f'lappend {refs} [get_attribute [get_cells "[_crg_hp {c.spec.config.crg_id}]u_clk_tree/u_{n.name}"] ref_name]')
    lines.extend(["foreach ref [lsort -unique $_gf_refs] {",
                  "    if {[lsearch -exact $_plain_refs $ref] < 0} {",
                  f"        define_glitch_free_mux -module $ref {opts}",
                  '    } else { puts stderr "CRG warning: shared plain and glitch-free mux reference $ref" }',
                  "}"])
    return lines


def _vc_rdc(
    crgs: list[AnalyzedCrg], soc: StitchedSoc | None = None, hp: str = "",
    lineage: dict[str, dict[str, list[_SdcLineage]]] | None = None,
) -> list[str]:
    lines = ["# RDC setup. Do not declare synchronized reset outputs as new reset roots.",
             "set_rdc_synchronizer -sync_cell {crg_cdc_sync}"]
    for c in crgs:
        cfg = c.spec.config
        cid = cfg.crg_id
        clocks = lineage[cid] if lineage is not None else _compute_sdc_lineages(c)
        lines.append(f"set _hp [_crg_hp {cid}]")
        por = cfg.por_rst_name
        if soc:
            owner = cid
            seen = set()
            while (owner, por) not in seen:
                seen.add((owner, por))
                ext = next((ep for ep in soc.external_rst_ins if (ep.dst_crg, ep.dst_signal) == (owner, por)), None)
                if ext:
                    por = ext.up_sig
                    break
                link = next((lk for lk in soc.reset_links if (lk.dst_crg, lk.dst_signal) == (owner, por)), None)
                if link:
                    owner, por = link.src_crg, link.src_signal
                    continue
                block = soc.crg_by_mod[owner]
                if por in block.rst_sources_map:
                    shared = any(lk.is_shared_root and (lk.src_crg, lk.src_signal) == (owner, por)
                                 for lk in soc.reset_links)
                    if block.rst_sources_map[por].src_type != "POR" and not shared:
                        por = f"{owner}_{por}"
                    break
                node = block.rst_nodes_map.get(por)
                if not node or len(node.parents) != 1:
                    por = None
                    break
                por = node.parents[0]
            else:
                por = None
        children = []
        for reg in c.registers:
            for field in reg.fields:
                if field.kind != "SW_RST_N" or field.target_node in c.cbc_by_rst:
                    continue
                soft = f"{cid}_sw_{field.target_node}"
                net = f"reg_sw_rst_n_{field.target_node}"
                lines.append(f'create_reset -name {soft} -async -sense low [get_nets "${{_hp}}{net}"]')
                children.append(soft)
        for cb in c.cbc_bindings:
            child = f"cbc_{cid}_{cb.rst_node}"
            path = f"u_rst_tree/u_cbc_{cb.rst_node}/rst_fsm_n_q"
            lines.append(f'create_reset -name {child} -async -sense low [get_nets "${{_hp}}{path}"]')
            children.append(child)
            if cb.sync_rst_ip:
                continue
            for clock in sorted({lin.sdc_clk_name for clk in cb.gated_clks for lin in clocks[clk]}):
                lines.append(f"set_rdc_define_assertion_sequence -from_reset {child} -to_clock {clock}")
        for child in children if por else ():
            lines.append(f"set_rdc_define_assertion_sequence -from_reset {child} -to_reset {por}")
        for idx in range(len(c.rst_cause_sources)):
            inst = f"u_rst_cause/gen_cause_cap[{idx}]/u_sync_cause_cap"
            hierarchy = soc.rel_hier_by_crg.get(cid, "") if soc else hp
            target = "/".join(filter(None, (hierarchy, inst)))
            lines.append(f'# waive_violation -tag SETUP_RESET_ASSERT_MISSING -instance {{{target}}}')
    return lines


def _min_rst_depth(crg: AnalyzedCrg) -> int:
    return min([crg.spec.config.default_rst_sync_stages] +
               [rn.sync_stages for rn in crg.spec.rst_nodes if rn.rst_mode == "SYNC"])


def _vc_setup(name: str, cdc_depth: int, reset_depth: int) -> list[str]:
    """Post-elaboration configuration. Application selection precedes design read."""
    return [
        "# Before analyze/elaborate in vc_static_shell, enable the requested applications:",
        "# set_app_var enable_cdc true",
        "# set_app_var enable_rdc true",
        "# After elaboration finish read_sdc, create_reset and configure_cdc_* before the first check_cdc.",
        *_read_sdc(f"{name}_vc_cdc.sdc"),
        "# Structural detection; keep the RTL visible, including crg_cbc.",
        f"configure_cdc_nff_sync -depth {cdc_depth}",
        f"configure_cdc_asyncrst_nff_sync -depth {min(4, reset_depth)}",
        "configure_cdc_asyncrst_nff_sync -uds_modules crg_rst_sync",
        "configure_cdc_glitch -glitch_on_sync_src",
        "",
    ]


_VC_RUN = [
    "# After sourcing: run the enabled checks in vc_static_shell.",
    "# check_cdc -type setup",
    "# check_cdc",
    "# report_cdc",
    "# check_rdc",
    "# report_rdc",
    "",
]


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
    lines.extend(_vc_setup(mod, cfg.cdc_sync_stages, _min_rst_depth(crg)))
    lines.extend(_emit_vc_spyglass_body(crg, include_top_in_resets=True))
    lines.extend(_vc_mux_setup([crg]))
    lines.extend(_vc_rdc([crg], hp=default_h))
    lines.extend(_VC_RUN)
    return "\n".join(lines)


def _divider_enablers(crg: AnalyzedCrg) -> list[tuple[str, str, str]]:
    """Return the RTL instance, destination-domain enable and shadow data input."""
    pairs = []
    for node in crg.spec.clk_nodes:
        if node.sw_ctrl and node.cell_type in {"DIV", "CLKEN"}:
            pairs.append((f"u_clk_tree/u_{node.name}", "div_cap_en", "div_ratio"))
    for grp in crg.sync_div_groups:
        if grp.has_dynamic:
            pairs.append((f"u_clk_tree/u_sync_grp_{grp.group_name}", "grp_cap_en", "div_ratios"))
    return pairs


def _jaspergold_script(
    name: str, crgs: list[AnalyzedCrg], paths: dict[str, str], soc: StitchedSoc | None = None,
    lineage: dict[str, dict[str, list[_SdcLineage]]] | None = None,
) -> str:
    # Jasper's rule thresholds are global. Match the shortest legal chain in mixed designs.
    n_min = min((c.spec.config.cdc_sync_stages for c in crgs), default=2)
    rst_min = min((_min_rst_depth(c) for c in crgs), default=2)
    filelist = f"{name}_crg_filelist.f" if soc else "crg_filelist.f"
    top = "<integration_top>" if soc or any(paths.values()) else name
    lines = [
        "# Set CRG_RTL_DIR and CRG_CONSTRAINT_DIR to absolute paths. Initialize CDC BEFORE elaborate.",
        "#   clear -all",
        "#   check_cdc -init",
        f"#   analyze -sv12 -f [file join $CRG_RTL_DIR {filelist.removesuffix('.f')}_abs.f]",
        f"#   elaborate -top {top}",
        f"#   source [file join $CRG_CONSTRAINT_DIR {name}_jaspergold_cdc.tcl]",
        "# For a hierarchical run also analyze the integration wrapper and dependencies.",
        *_read_sdc(f"{name}_vc_cdc.sdc"),
        "",
        "# Global minima across the included instances.",
        *[f"config_rtlds -rule -parameter {{{rule} = true}}" for rule in (
            "use_sdc_clock_period", "automatic_scheme_detection", "ndff_detection",
            "strict_ndff_detection", "mux_ndff_detection", "mux_pulse_detection",
            "handshake_detection",
        )],
        f"config_rtlds -rule -parameter {{n_min = {n_min}}} -tag CDC_NO_SYNC",
        "config_rtlds -rule -parameter {auto_reset_sync_detection = true} -domain RDC",
        f"config_rtlds -rule -parameter {{reset_min_dff = {rst_min}}} -tag RST_NO_SYNC",
        "",
    ]
    # A shared external POR is a root at every fanout pin. Only derived links are internal.
    internal = {(lk.dst_crg, lk.dst_signal) for lk in soc.reset_links if not lk.is_shared_root} if soc else set()
    is_stitched = soc is not None
    # Pre-collect final cross-CRG async groups and explicit ASYNC clock_groups across all CRGs in scope (R6-03).
    clocks_by_crg: dict[str, dict[str, list]] = {
        c.spec.config.crg_id: (lineage[c.spec.config.crg_id] if lineage is not None else _compute_sdc_lineages(c))
        for c in crgs
    }
    all_group_members: dict[str, set[str]] = defaultdict(set)
    for clks_c in clocks_by_crg.values():
        for lin_list in clks_c.values():
            for lin in lin_list:
                all_group_members[lin.async_group].add(lin.sdc_clk_name)
    all_explicit_pairs: list[tuple[set[str], set[str]]] = []
    all_explicit_split_clks: set[str] = set()
    for c_rule in crgs:
        clks_r = clocks_by_crg[c_rule.spec.config.crg_id]
        for rule in c_rule.spec.clock_groups:
            if rule.relation != "ASYNC":
                continue
            groups = [
                {lin.sdc_clk_name for key in branch for lin in clks_r.get(key, [])}
                for branch in rule.groups
            ]
            for a in groups:
                all_explicit_split_clks |= a
                for b in groups:
                    if a is not b:
                        all_explicit_pairs.append((a, b))

    def _jg_domain_name(lin) -> str:
        return lin.sdc_clk_name

    schemes = []
    orders = []
    for crg in crgs:
        cfg = crg.spec.config
        cid = cfg.crg_id
        default = paths[cid].strip("/.").replace("/", ".")
        lines.extend([
            f"# {cid}: CRG_HIER({cid}) array, scalar CRG_SDC_HIER, or scalar CRG_HIER may be overridden before sourcing.",
            f"set _jg_hp {{{default}}}",
            'set _jg_ovr ""',
            'if {[info exists CRG_SDC_HIER] && ![array exists CRG_SDC_HIER]} {',
            '    set _jg_ovr [string trim [string map {/ .} $CRG_SDC_HIER] "."]',
            '} elseif {[info exists CRG_HIER] && ![array exists CRG_HIER]} {',
            '    set _jg_ovr [string trim [string map {/ .} $CRG_HIER] "."]',
            "}",
            'if {$_jg_ovr ne ""} {',
            *(
                ['    set _jg_hp [expr {$_jg_hp eq "" ? $_jg_ovr : "${_jg_ovr}.${_jg_hp}"}]']
                if is_stitched
                else ['    set _jg_hp $_jg_ovr']
            ),
            f'}} elseif {{[array exists CRG_HIER] && [info exists CRG_HIER({cid})]}} {{',
            f"    set _jg_hp $CRG_HIER({cid})",
            "}",
            'set _jg_hp [string trim [string map {/ .} $_jg_hp] "."]',
            'if {$_jg_hp ne ""} { append _jg_hp "." }',
        ])
        for src in crg.spec.rst_sources:
            if (cid, src.name) not in internal:
                pol = "low" if src.active_low else "high"
                lines.append(f'config_rtlds -reset -async "${{_jg_hp}}{src.name}" -polarity {pol}')
        static = [sig.replace("/", ".") for sig in _quasi_static_signals(crg)]
        if cfg.enable_clk_obs and crg.clk_obs_sources:
            static.extend(["u_clk_tree.u_clk_obs.obs_en", "u_clk_tree.u_clk_obs.clk_obs_out"])
        if cfg.rst_mask_mode == "DEBUG_GATED" and crg.rst_mask_sources:
            static.append("lcs_debug_en")
        if static:
            pins = " ".join(f'"${{_jg_hp}}{sig}"' for sig in dict.fromkeys(static))
            lines.append(f"config_rtlds -signal -static [list {pins}]")
        lines.append("# Optional functional constants. Review top-level DFT ownership before enabling.")
        for pin in (cfg.dft_scan_mode, cfg.dft_atpg_mode, cfg.dft_atspeed_mode, cfg.dft_scan_en,
                    cfg.dft_cg_en, cfg.dft_occ_bypass, cfg.dft_pll_bypass, cfg.dft_rst_bypass, cfg.dft_rst_n):
            val = int(pin == cfg.dft_rst_n)
            lines.append(f"# config_rtlds -signal -constant [list [list ${{_jg_hp}}{pin} 1'b{val}]]")
        lines.append(f"set _jg_prefix({cid}) $_jg_hp")
        roots = [src.name for src in crg.spec.rst_sources if (cid, src.name) not in internal]
        if cfg.por_rst_name in roots:
            for child in roots:
                if child != cfg.por_rst_name:
                    orders.append(f'check_cdc -reset -set_order [list "$_jg_prefix({cid}){cfg.por_rst_name}" "$_jg_prefix({cid}){child}"]')
        clocks = clocks_by_crg[cid]
        destinations = {f"u_clk_tree/u_{n.name}": n.parents[0] for n in crg.spec.clk_nodes
                        if n.cell_type in {"DIV", "CLKEN"}}
        destinations.update({f"u_clk_tree/u_sync_grp_{g.group_name}": g.parent_clk for g in crg.sync_div_groups})
        seen_enablers: set[tuple[str, str, str]] = set()
        for instance, enable, _ in _divider_enablers(crg):
            inst = f"$_jg_prefix({cid})" + instance.replace("/", ".")
            for src in clocks[cfg.apb_clk_name]:
                for dst in clocks[destinations[instance]]:
                    explicit = any(
                        src.sdc_clk_name in a and dst.sdc_clk_name in b
                        for a, b in all_explicit_pairs
                    )
                    if src.async_group == dst.async_group and not explicit:
                        continue
                    src_dom = _jg_domain_name(src)
                    dst_dom = _jg_domain_name(dst)
                    if src_dom == dst_dom:
                        if explicit and src.sdc_clk_name != dst.sdc_clk_name:
                            src_dom, dst_dom = src.sdc_clk_name, dst.sdc_clk_name
                        else:
                            continue
                    en_key = (f"{inst}.{enable}", src_dom, dst_dom)
                    if en_key in seen_enablers:
                        continue
                    seen_enablers.add(en_key)
                    schemes.append(
                        "check_cdc -scheme -add sync_enabler -map [list "
                        f'[list enable "{inst}.{enable}"] [list srcdomain {src_dom}] '
                        f'[list dstdomain {dst_dom}]]'
                    )
        lines.append("")
    lines.extend([
        "# Register custom synchronizer schemes & reset ordering before CDC extraction (avoids WCDC248).",
        "check_cdc -scheme -add ndff -module crg_cdc_sync -map {{data d_async} {dout q_sync}}",
        "# Default to structural reset recognition. CRG_RST_SYNC_MAP may supply validated",
        "# roles for the functional input rst_in_n, output rst_out_n and destination clk.",
        "# Example: set CRG_RST_SYNC_MAP {{clk clk} {reset rst_in_n} {dout rst_out_n}}",
        "if {[info exists CRG_RST_SYNC_MAP]} {",
        "    check_cdc -scheme -add reset -module crg_rst_sync -map $CRG_RST_SYNC_MAP",
        "}",
        *orders,
        *schemes,
        "check_cdc -extract",
        "",
        "# Optional formal proof",
        "# check_cdc -protocol_check -generate",
        "# check_cdc -protocol_check -prove",
        "",
    ])
    return "\n".join(lines)


def generate_jaspergold_cdc_tcl(crg: AnalyzedCrg, hier_prefix: str = "") -> str:
    cfg = crg.spec.config
    return _jaspergold_script(cfg.module_name, [crg], {cfg.crg_id: hier_prefix})


def _write_jg_waivers(out_dir: Path, name: str, crgs: list[AnalyzedCrg],
                      defaults: list[tuple[str, str]]) -> list[Path]:
    """Emit inert, instance-scoped examples. Sourcing the file grants no waivers."""
    from .gen_rtl import _apb_reset_plan
    cdc = out_dir / f"{name}_jg_cdc_waiver.tcl"
    lint = out_dir / f"{name}_jg_superlint_waiver.tcl"
    paths = dict(defaults)
    lines = ["# Review each concrete endpoint against the unfiltered report before enabling."]
    lint_lines = [lines[0]]
    for c in crgs:
        cfg = c.spec.config
        hp = paths[cfg.crg_id].strip("/.").replace("/", ".")
        hp = hp + "." if hp else ""
        hp_rx = re.escape(hp)

        def waiver(tag: str, filter_args: str) -> None:
            lines.append(
                f"# check_cdc -waiver -add -reason SEE_COMMENTS "
                f"-filter [check_cdc -filter -add -tag {tag} {filter_args}] "
                f'-comment "Review {cfg.crg_id} {tag}"'
            )

        for n in c.spec.clk_nodes:
            if n.cell_type == "OCC" and cfg.dft_occ_mode == "INTERNAL":
                lines.append("# Review capture_done_q -> u_occ_scan_icg.en only when ATPG holds scan_en low through completion.")
                waiver("CDC_PR_LOGC", f"-destination_unit {{{hp}u_clk_tree.u_{n.name}.u_occ_scan_icg.en}}")
            if n.cell_type == "GF_MUX":
                n_rx = re.escape(n.name)
                waiver("CNV_ST_CONV", f"-regexp -occurrence {{^{hp_rx}u_clk_tree\\.u_{n_rx}\\.gen_gf_n\\.grant_q$}}")
                for idx in range(len(n.parents)):
                    waiver(
                        "CNV_ST_CONV",
                        f"-regexp -occurrence {{^{hp_rx}u_clk_tree\\.u_{n_rx}\\.gen_gf_n\\.gen_ch\\[{idx}\\]\\.en_neg_ch_q$}}",
                    )
        for pll in c.locked_plls:
            for tag in ("CDC_PR_INAC", "CDC_PR_LOGC"):
                waiver(tag, f"-destination_unit {{{hp}u_clk_tree.u_pll_gate_{pll.name}.u_sync_pll_en.q_sync}}")
        for cb in c.cbc_bindings:
            rn_rx = re.escape(cb.rst_node)
            waiver("RST_NO_DECL", f"-occurrence {{{hp}u_rst_tree.u_cbc_{cb.rst_node}.rst_fsm_n_q}}")
            waiver(
                "RST_RS_RIDP",
                f"-regexp -destination_unit {{^{hp_rx}u_rst_tree\\.u_cbc_{rn_rx}\\.u_sync_parent_rst\\.gen_sync_bit\\[0\\]\\.sync_ff0_q$}}",
            )
        plan = _apb_reset_plan(c)
        if plan.warm and plan.por_sync:
            src_rst = (
                f"{hp}u_sync_apb_src_rst.rst_sync_out_q"
                if plan.external
                else f"{hp}u_rst_tree.u_{cfg.apb_rst_name}.rst_sync_out_q"
            )
            dst_rst = f"{hp}u_sync_por_apb.rst_sync_out_q"
            waiver(
                "RDC_RS_DFRS",
                f"-local_source_reset {{{src_rst}}} -local_destination_reset {{{dst_rst}}}",
            )
        for rn in c.spec.rst_nodes:
            if len(rn.parents) >= 2:
                waiver("RST_RS_CONV", f"-occurrence {{{hp}u_rst_tree.u_rst_and_{rn.name}_*.rst_out_n}}")
                waiver("RST_PH_GLCH", f"-occurrence {{{hp}u_rst_tree.u_rst_and_{rn.name}_*.rst_out_n}}")
        lines.append(f"# Review {hp}u_rst_tree.rst_stat_* -> {hp}u_sync_rst_stat_* before waiving RDC.")
        waiver("RST_RS_FOUT", f"-local_source_reset {{{hp}{cfg.por_rst_name}}}")
        if c.rst_cause_sources:
            stage0_leaf = "gen_sync_2stage\\.sync_s0_q" if cfg.default_rst_sync_stages <= 2 else "gen_sync_multi\\.sync_pre_q"
            for idx in range(len(c.rst_cause_sources)):
                waiver(
                    "RST_NO_SYNC",
                    f"-regexp -destination_unit {{^{hp_rx}u_rst_cause\\.gen_cause_cap\\[{idx}\\]\\.u_sync_cause_cap\\.rst_sync_out_q$}}",
                )
                waiver(
                    "RST_NO_SYNC",
                    f"-regexp -destination_unit {{^{hp_rx}u_rst_cause\\.gen_cause_cap\\[{idx}\\]\\.u_sync_cause_cap\\.{stage0_leaf}$}}",
                )
                waiver(
                    "RST_RS_CONV",
                    f"-regexp -occurrence {{^{hp_rx}u_rst_cause\\.gen_cause_cap\\[{idx}\\]\\.u_cap_por_mask\\.rst_out_n$}}",
                )
    lint_lines.append(
        '# check_superlint -waiver -add -tag RST_IS_DCMB -module crg_dft_rst_mux '
        '-comment "Dedicated DFT reset bypass muxes (u_dft_por_rst_mux & crg_rst_sync/u_dft_rst_mux)"'
    )
    write_script(cdc, "\n".join(lines) + "\n")
    write_script(lint, "\n".join(lint_lines) + "\n")
    return [cdc, lint]


def _write_vc_waivers(
    out_dir: Path,
    name: str,
    crgs: list[AnalyzedCrg],
    defaults: list[tuple[str, str]],
) -> Path:
    """Emit inert, instance-scoped VC SpyGlass CDC/RDC waiver examples (never auto-sourced)."""
    vc_waiver = out_dir / f"{name}_vc_cdc_waiver.tcl"
    paths = dict(defaults)
    lines = [
        "# Review each instance against the unfiltered VC SpyGlass CDC/RDC report before enabling.",
        "# This file is intentionally NOT auto-sourced by *_vc_spyglass.tcl / *_vc_cdc.tcl.",
    ]
    for c in crgs:
        cfg = c.spec.config
        hp = paths.get(cfg.crg_id, "").strip("/")
        hp_pfx = f"{hp}/" if hp else ""
        gf_nodes = [n for n in c.spec.clk_nodes if n.cell_type == "GF_MUX"]
        if gf_nodes:
            lines.append(
                f"# [{cfg.crg_id} GF_MUX Reconvergence] Glitch-safe by mutual exclusion & negative-level ICG latching (other_en_sync, sel_1hot_sync_ch0):"
            )
            for n in gf_nodes:
                for idx in range(len(n.parents)):
                    # Consistent slash-path style matching VC SpyGlass hierarchy naming (see also gen_cause_cap below)
                    inst = f"{hp_pfx}u_clk_tree/u_{n.name}/gen_gf_n/gen_ch[{idx}]"
                    lines.append(
                        f'# waive_violation -instance {{{inst}}} -comment "Review {cfg.crg_id} GF_MUX reconvergence ({n.name} ch{idx})"'
                    )
        if c.rst_cause_sources:
            lines.append(
                f"# [{cfg.crg_id} RST_CAUSE Dual-POR Skew] sw_clr_* resets to 0 on cold POR; SW accesses occur long after cold POR release:"
            )
            lines.append(
                f'# waive_violation -instance {{{hp_pfx}u_rst_cause/u_sync_por_rst}} -comment "Review {cfg.crg_id} dual-POR release skew vs u_sync_por_apb"'
            )
            lines.append(
                f"# [{cfg.crg_id} RST_CAUSE Capture] Expected SETUP_RESET_ASSERT_MISSING on async cause capture flops:"
            )
            for idx in range(len(c.rst_cause_sources)):
                inst = f"{hp_pfx}u_rst_cause/gen_cause_cap[{idx}]/u_sync_cause_cap"
                lines.append(
                    f'# waive_violation -tag SETUP_RESET_ASSERT_MISSING -instance {{{inst}}} -comment "Review {cfg.crg_id} reset cause capture ch{idx}"'
                )
    write_script(vc_waiver, "\n".join(lines) + "\n")
    return vc_waiver


def _has_any_sync_inst(crg: AnalyzedCrg, plan=None) -> bool:
    """Return True if the generated RTL contains any `*u_sync_*` synchronizer instance."""
    if plan is None:
        from .gen_rtl import _apb_reset_plan
        plan = _apb_reset_plan(crg)
    cfg = crg.spec.config
    if plan.por_sync or plan.external:
        return True
    if crg.locked_plls or crg.cbc_bindings or crg.rst_cause_sources or crg.sync_div_groups:
        return True
    if cfg.enable_clk_obs and crg.clk_obs_sources:
        return True
    if any(
        n.cell_type in {"GF_MUX", "DIV", "CLKEN"}
        or (n.cell_type == "ICG" and (n.sw_ctrl or n.hw_cg))
        or (n.cell_type == "OCC" and cfg.dft_occ_mode == "INTERNAL")
        for n in crg.spec.clk_nodes
    ):
        return True
    if cfg.enable_rst_status and any(rn.sw_ctrl for rn in crg.spec.rst_nodes):
        return True
    return False


def _collect_nonscan_hinsts(crg: AnalyzedCrg) -> list[str]:
    """Return all CRG hierarchical sub-instances that must be excluded from scan chains (u_csr stays scannable)."""
    hinsts: list[str] = ["*u_sync_*"] if _has_any_sync_inst(crg) else []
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
    from .gen_rtl import _apb_reset_plan, _warm_gf_mux_hold_map
    plan = _apb_reset_plan(crg)
    if plan.warm_resync:
        pats.extend(["apb_post_rst_*", "cold_boot_done_q*", "warm_rst_resync_pending*"])
    warm_holds = _warm_gf_mux_hold_map(crg, plan.warm)
    has_warm_gf_mux = plan.warm and any(
        (not r.cold_reset)
        and f.kind == "MUX_SEL"
        and crg.clk_nodes_map[f.target_node].cell_type == "GF_MUX"
        for r in crg.registers
        for f in r.fields
    )
    if warm_holds or has_warm_gf_mux:
        if "apb_post_rst_*" not in pats:
            pats.append("apb_post_rst_*")
        for ctrl_sig in sorted(warm_holds):
            pats.append(f"{ctrl_sig}_eff_q*")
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
    lines.extend(_emit_hier_cfg(mod_defaults, is_stitched=isinstance(target, StitchedSoc)))
    lines.extend(
        [
            *_emit_db_lookup(),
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
            '        set ffs [_crg_db_lookup insts "${hinst_pat}/*" {.is_flop == true}]',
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
            "        set ffs [_crg_db_lookup insts $leaf_pat {.is_flop == true}]",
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
    lines.extend([
        'if {[info commands add_nonscan_models] ne ""} {',
        '    add_nonscan_models {crg_cdc_sync crg_rst_sync}',
        '}',
    ])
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
    sha = get_active_spec_sha256()
    sha_line = f"# Spec-SHA256: {sha}\n" if sha else ""
    return f"# AUTO-GENERATED BY soc_crg TOOLCHAIN — DFT HANDOFF MANIFEST\n{sha_line}" + dump_yaml(payload)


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
        if not vs:
            vs = sorted({m[cid].mode.voltage_mv for m in soc.mode_map.values() if cid in m})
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
    sha = get_active_spec_sha256()
    sha_line = f"# Spec-SHA256: {sha}\n" if sha else ""
    return f"# AUTO-GENERATED BY soc_crg TOOLCHAIN — UPF POWER-DOMAIN HANDOFF MANIFEST\n{sha_line}" + dump_yaml(payload)


def _write_crossing_scripts(legacy: Path, body: str) -> Path:
    """Keep the existing entry point and provide the short CDC/RDC filename."""
    cdc = legacy.with_name(legacy.name.removesuffix("_vc_spyglass.tcl") + "_vc_cdc.tcl")
    for path in (legacy, cdc):
        write_script(path, body.replace(legacy.name, path.name))
    return cdc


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

    sha = get_active_spec_sha256() or compute_spec_sha256(crg.spec.source_file)
    with provenance_context(sha):
        write_script(p_dt, generate_dont_touch_tcl(crg, hier_prefix=hier_prefix))
        p_cdc = _write_crossing_scripts(p_vc, generate_vc_spyglass_tcl(crg, hier_prefix=hier_prefix))
        write_script(p_jg, generate_jaspergold_cdc_tcl(crg, hier_prefix=hier_prefix))
        write_script(p_ns, generate_dft_nonscan_tcl(crg, hier_prefix=hier_prefix))
        write_script(p_dc, generate_dft_crg_case_tcl(crg, hier_prefix=hier_prefix))
        p_dh.write_text(generate_dft_handoff_yaml(crg, hier_prefix=hier_prefix), encoding="utf-8")

        defaults = [(crg.spec.config.crg_id, hier_prefix.strip("/"))]
        return [
            p_dt, p_vc, p_cdc, p_jg, p_ns, p_dc, p_dh,
            _write_cts(out_dir, mod, [crg], defaults),
            *_write_jg_waivers(out_dir, mod, [crg], defaults),
            _write_vc_waivers(out_dir, mod, [crg], defaults),
        ]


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
    dt_parts.extend(_emit_hier_cfg(mod_defaults, is_stitched=True))
    dt_parts.extend(_emit_preserve_helpers())
    # Share the exact SDC clock identities across both crossing analyses, including
    # bidirectional links, reused modules, partial boundaries and expanded muxes.
    all_lins: dict[str, dict[str, list[_SdcLineage]]] = {}
    if soc.crgs:
        _generate_full_soc_func_or_mode(soc, lineages_out=all_lins)
    for crg in soc.crgs:
        dt_parts.extend(_emit_dont_touch_body(crg))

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
    vc_parts.extend(_emit_hier_cfg(mod_defaults, is_stitched=True))
    vc_parts.extend(mixed_stages_warn)
    min_rst_stages = min((_min_rst_depth(c) for c in soc.crgs), default=2)
    vc_parts.extend(_vc_setup(pfx, min_cdc_stages, min_rst_stages))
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
                    f'if {{$_hp_ext eq ""}} {{ create_reset -name {up_sig} -async -sense {sense} [get_ports {ep.dst_signal}] }} '
                    f'else {{ create_reset -name {up_sig} -async -sense {sense} [get_pins "${{_hp_ext}}{ep.dst_signal}"] }}'
                )
            else:
                vc_parts.append('set _ext_rst_pins ""')
                for ep in eps:
                    vc_parts.append(f"set _hp_ext [_crg_hp {ep.dst_crg}]")
                    vc_parts.append(
                        f'if {{$_hp_ext eq ""}} {{ append_to_collection _ext_rst_pins [get_ports {ep.dst_signal}] }} '
                        f'else {{ append_to_collection _ext_rst_pins [get_pins "${{_hp_ext}}{ep.dst_signal}"] }}'
                    )
                vc_parts.append(f"create_reset -name {up_sig} -async -sense {sense} $_ext_rst_pins")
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

    roots = defaultdict(list)
    for c in soc.crgs:
        for rs in c.spec.rst_sources:
            if rs.src_type == "POR":
                roots[rs.name].append((c.spec.config.crg_id, rs.name, rs.active_low))
    for name, pins in roots.items():
        if len(pins) < 2:
            continue
        if len({pin[2] for pin in pins}) != 1:
            raise ValueError(f"Conflicting POR polarity for {name}")
        key = next((k for k in shared_rst_groups if k[1] == name), (pins[0][0], name))
        for pin in pins:
            if pin not in shared_rst_groups[key]:
                shared_rst_groups[key].append(pin)
            shared_rst_names_by_crg[pin[0]].add(name)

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
            vc_parts.append(f"create_reset -name {up_sig} -async -sense {sense} $_shared_rst_pins")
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

    vc_parts.extend(_vc_mux_setup(soc.crgs))
    vc_parts.extend(_vc_rdc(soc.crgs, soc, lineage=all_lins))
    vc_parts.extend(_VC_RUN)

    # 3. JasperGold CDC/RDC Tcl
    jg_script = _jaspergold_script(pfx, soc.crgs, dict(mod_defaults), soc, all_lins)

    p_dt = out_dir / f"{pfx}_dont_touch.tcl"
    p_vc = out_dir / f"{pfx}_vc_spyglass.tcl"
    p_jg = out_dir / f"{pfx}_jaspergold_cdc.tcl"
    p_ns = out_dir / f"{pfx}_dft_nonscan.tcl"
    p_dc = out_dir / f"{pfx}_dft_crg_case.tcl"
    p_dh = out_dir / f"{pfx}_dft_handoff.yaml"
    p_upf = out_dir / f"{pfx}_upf_handoff.yaml"

    sha = get_active_spec_sha256() or compute_soc_provenance(soc.crgs)[0]
    with provenance_context(sha):
        write_script(p_dt, "\n".join(dt_parts) + "\n")
        p_cdc = _write_crossing_scripts(p_vc, "\n".join(vc_parts) + "\n")
        write_script(p_jg, jg_script)
        write_script(p_ns, generate_dft_nonscan_tcl(soc))
        write_script(p_dc, generate_dft_crg_case_tcl(soc))
        p_dh.write_text(generate_dft_handoff_yaml(soc), encoding="utf-8")
        p_upf.write_text(generate_upf_handoff_yaml(soc), encoding="utf-8")
        return [
            p_dt, p_vc, p_cdc, p_jg, p_ns, p_dc, p_dh, p_upf,
            _write_cts(out_dir, pfx, soc.crgs, mod_defaults, is_stitched=True),
            *_write_jg_waivers(out_dir, pfx, soc.crgs, mod_defaults),
            _write_vc_waivers(out_dir, pfx, soc.crgs, mod_defaults),
        ]
