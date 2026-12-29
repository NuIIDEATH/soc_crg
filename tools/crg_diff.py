#!/usr/bin/env python3
"""Lightweight IR ABI & Constraint Drift Auditor (`old_ir.yaml` vs `new_ir.yaml`).

Supports both block-level (`crg_block_ir`) and full-chip (`soc_full_crg_ir`) IRs.
Classifies changes into:
  - BREAKING     : port/boundary removal or dir/width/polarity drift, CSR offset/bits/reset_val/
                   singlepulse drift, config APB base/width drift, instance base/width/hier drift,
                   cross-link removal/rewire, SDC clock max-freq overshoot or async_group drift,
                   mode removal or voltage drift.
  - NON-BREAKING : additive ports, registers/fields, instances, cross-links, modes, SDC clocks.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from crg_tool.yaml_io import load_yaml


def _index_sdc_clocks(ir: dict[str, Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    idx: dict[tuple[str, str, str], dict[str, Any]] = {}
    for entry in ir.get("sdc_clocks") or []:
        if not isinstance(entry, dict):
            continue
        inst = str(entry.get("crg_instance", ""))
        node = str(entry.get("node", ""))
        for clk in entry.get("clocks") or []:
            if not isinstance(clk, dict):
                continue
            sdc_name = str(clk.get("sdc_name", ""))
            idx[(inst, node, sdc_name)] = clk
    return idx


def _diff_sdc_clocks(
    old_ir: dict[str, Any],
    new_ir: dict[str, Any],
    breaking: list[str],
    non_breaking: list[str],
) -> None:
    old_clks = _index_sdc_clocks(old_ir)
    new_clks = _index_sdc_clocks(new_ir)
    for key, oc in old_clks.items():
        inst, node, sdc_name = key
        label = f"{inst + ':' if inst else ''}{node}/{sdc_name}"
        if key not in new_clks:
            breaking.append(f"sdc_clocks: clock '{label}' removed")
            continue
        nc = new_clks[key]
        old_f = float(oc.get("freq_mhz_max", 0.0) or 0.0)
        new_f = float(nc.get("freq_mhz_max", 0.0) or 0.0)
        if new_f > old_f + 1e-6:
            breaking.append(
                f"sdc_clocks: '{label}' freq_mhz_max exceeded previous cap ({old_f} -> {new_f} MHz)"
            )
        if str(oc.get("async_group", "")) != str(nc.get("async_group", "")):
            breaking.append(
                f"sdc_clocks: '{label}' async_group changed ({oc.get('async_group')} -> {nc.get('async_group')})"
            )
    for key, nc in new_clks.items():
        if key not in old_clks:
            inst, node, sdc_name = key
            label = f"{inst + ':' if inst else ''}{node}/{sdc_name}"
            non_breaking.append(f"sdc_clocks: added clock '{label}' ({nc.get('freq_mhz_max')} MHz)")


_CPUIF_ALIASES = {
    "apb3": "apb3-flat",
    "apb3-flat": "apb3-flat",
    "apb4": "apb4-flat",
    "apb4-flat": "apb4-flat",
    "axi4-lite": "axi4-lite-flat",
    "axi4-lite-flat": "axi4-lite-flat",
    "axil": "axi4-lite-flat",
    "axil-flat": "axi4-lite-flat",
}


def _normalized(key, value):
    if key in {"apb_base_addr", "offset"}:
        try:
            return int(str(value).replace("_", ""), 0)
        except ValueError:
            pass
    if key in {"cdc_default_max_delay", "cdc_sync_margin"}:
        try:
            return round(float(value), 6)
        except (TypeError, ValueError):
            pass
    if key == "csr_cpuif":
        s = str(value or "apb3-flat").strip().lower()
        return _CPUIF_ALIASES.get(s, s)
    return str(value)


def _diff_sdc_clock_inputs(
    old_ir: dict[str, Any],
    new_ir: dict[str, Any],
    breaking: list[str],
    non_breaking: list[str],
) -> None:
    if "sdc_clock_inputs" not in old_ir or "sdc_clock_inputs" not in new_ir:
        return
    old_in = {str(r["port"]): r for r in (old_ir.get("sdc_clock_inputs") or []) if isinstance(r, dict) and r.get("port")}
    new_in = {str(r["port"]): r for r in (new_ir.get("sdc_clock_inputs") or []) if isinstance(r, dict) and r.get("port")}
    for port, o in old_in.items():
        if port not in new_in:
            breaking.append(f"sdc_clock_inputs: root clock input '{port}' removed")
            continue
        n = new_in[port]
        if bool(o.get("internal", False)) != bool(n.get("internal", False)):
            breaking.append(
                f"sdc_clock_inputs: '{port}' internal flag changed ({bool(o.get('internal', False))} -> {bool(n.get('internal', False))})"
            )
        for sk in ("source_pin_scope", "target_scope"):
            if sk in o and sk in n and str(o[sk]) != str(n[sk]):
                breaking.append(f"sdc_clock_inputs: '{port}' {sk} changed ({o[sk]} -> {n[sk]})")
        od = float(o.get("duty_cycle", 50.0))
        nd = float(n.get("duty_cycle", 50.0))
        if abs(od - nd) > 1e-4:
            breaking.append(f"sdc_clock_inputs: '{port}' duty_cycle changed ({od:g}% -> {nd:g}%)")
        op = float(o.get("default_period_ns", 0.0))
        np = float(n.get("default_period_ns", 0.0))
        if np < op - 1e-4:
            breaking.append(f"sdc_clock_inputs: '{port}' default_period_ns shortened ({op:g} -> {np:g} ns)")
        elif np > op + 1e-4:
            non_breaking.append(f"sdc_clock_inputs: '{port}' default_period_ns relaxed ({op:g} -> {np:g} ns)")
    for port, n in new_in.items():
        if port in old_in:
            continue
        if bool(n.get("internal", False)):
            non_breaking.append(f"sdc_clock_inputs: added internal root clock input '{port}'")
        else:
            breaking.append(f"sdc_clock_inputs: added required external root clock input '{port}'")


def _diff_block_ir(old_ir: dict[str, Any], new_ir: dict[str, Any]) -> tuple[list[str], list[str]]:
    breaking: list[str] = []
    non_breaking: list[str] = []

    # 0. config APB window
    ocfg = old_ir.get("config") or {}
    ncfg = new_ir.get("config") or {}
    if isinstance(ocfg, dict) and isinstance(ncfg, dict):
        old_exp = bool(ocfg.get("apb_base_addr_explicit", True))
        new_exp = bool(ncfg.get("apb_base_addr_explicit", True))
        for ck in ("apb_base_addr", "apb_addr_width", "apb_data_width", "csr_cpuif", "module_name", "hier_instance",
                   "apb_clk_name", "apb_rst_name", "por_rst_name", "dft_occ_mode", "auto_clk_anchor",
                   "cdc_sync_stages", "cdc_constraint_mode", "cdc_default_max_delay", "cdc_sync_margin",
                   "cdc_target_flow", "asil_level", "rst_mask_mode"):
            if ck == "apb_base_addr":
                if ck in ocfg and ck in ncfg and _normalized(ck, ocfg[ck]) != _normalized(ck, ncfg[ck]):
                    if old_exp:
                        breaking.append(f"config: '{ck}' changed ({ocfg[ck]} -> {ncfg[ck]})")
                    elif not new_exp:
                        non_breaking.append(f"config: SoC-managed placeholder '{ck}' shifted ({ocfg[ck]} -> {ncfg[ck]})")
            elif ck == "csr_cpuif":
                ov = _normalized(ck, ocfg.get(ck, "apb3-flat"))
                nv = _normalized(ck, ncfg.get(ck, "apb3-flat"))
                if ov != nv:
                    breaking.append(f"config: 'csr_cpuif' changed ({ov} -> {nv})")
            elif ck == "asil_level":
                ov = str(ocfg.get(ck, "QM"))
                nv = str(ncfg.get(ck, "QM"))
                if ov != nv:
                    breaking.append(f"config: 'asil_level' changed ({ov} -> {nv})")
            elif ck == "rst_mask_mode":
                ov = str(ocfg.get(ck, "ALWAYS"))
                nv = str(ncfg.get(ck, "ALWAYS"))
                if ov != nv:
                    breaking.append(f"config: 'rst_mask_mode' changed ({ov} -> {nv})")
            elif ck in ocfg and ck in ncfg and _normalized(ck, ocfg[ck]) != _normalized(ck, ncfg[ck]):
                breaking.append(f"config: '{ck}' changed ({ocfg[ck]} -> {ncfg[ck]})")
        if old_exp != new_exp:
            o_own = "explicit" if old_exp else "SoC-managed"
            n_own = "explicit" if new_exp else "SoC-managed"
            msg = f"config: 'apb_base_addr' ownership changed ({o_own} -> {n_own})"
            if old_exp and not new_exp:
                breaking.append(msg + " — removes unconditional C header instance macro")
            else:
                non_breaking.append(msg)

    old_cnodes = {row["name"]: row for row in (old_ir.get("clk_nodes") or []) if isinstance(row, dict) and "name" in row}
    new_cnodes = {row["name"]: row for row in (new_ir.get("clk_nodes") or []) if isinstance(row, dict) and "name" in row}
    for cname, ocn in sorted(old_cnodes.items()):
        if cname not in new_cnodes:
            breaking.append(f"clk_nodes: '{cname}' removed")
            continue
        ncn = new_cnodes[cname]
        for fk in ("cell_type", "parents", "anchor_inst", "anchor_pin", "async_groups"):
            if fk in ocn and fk in ncn and ocn[fk] != ncn[fk]:
                breaking.append(f"clk_nodes: '{cname}' {fk} changed ({ocn[fk]} -> {ncn[fk]})")
        ohw = str(ocn.get("hw_req_src_clk", "")).strip()
        nhw = str(ncn.get("hw_req_src_clk", "")).strip()
        ohw_norm = "" if ohw.upper() == "EXTERNAL" else ohw
        nhw_norm = "" if nhw.upper() == "EXTERNAL" else nhw
        if ohw_norm != nhw_norm:
            if ohw_norm:
                breaking.append(f"clk_nodes: '{cname}' hw_req_src_clk changed ({ohw_norm} -> {nhw_norm or 'EXTERNAL'})")
            else:
                non_breaking.append(f"clk_nodes: '{cname}' hw_req_src_clk added ({nhw_norm})")
        if "freq_mhz_max" in ocn and "freq_mhz_max" in ncn:
            of = float(ocn["freq_mhz_max"] or 0.0)
            nf = float(ncn["freq_mhz_max"] or 0.0)
            if nf > of + 1e-6:
                breaking.append(f"clk_nodes: '{cname}' freq_mhz_max exceeded previous cap ({of} -> {nf} MHz)")
            elif nf < of - 1e-6:
                non_breaking.append(f"clk_nodes: '{cname}' freq_mhz_max relaxed ({of} -> {nf} MHz)")
    for cname in sorted(new_cnodes):
        if cname not in old_cnodes:
            non_breaking.append(f"clk_nodes: added '{cname}'")

    for section, key in (("rst_nodes", "name"), ("cbc_bindings", "rst_node"), ("sync_div_groups", "group_name")):
        current = {row[key]: row for row in (new_ir.get(section) or [])}
        for row in (old_ir.get(section) or []):
            if row != current.get(row[key]):
                breaking.append(f"{section}: '{row[key]}' removed or changed")
    old_sources = {r["name"]: r for r in (old_ir.get("clk_sources") or [])}
    new_sources = {r["name"]: r for r in (new_ir.get("clk_sources") or [])}
    for name, src in old_sources.items():
        if name in new_sources and src.get("has_lock") != new_sources[name].get("has_lock"):
            breaking.append(f"clk_sources: '{name}' has_lock changed")

        if name in new_sources:
            if str(src.get("src_type", "")) != str(new_sources[name].get("src_type", "")):
                breaking.append(
                    f"clk_sources: '{name}' src_type changed ({src.get('src_type')} -> {new_sources[name].get('src_type')})"
                )
            old_pin = str(src.get("source_pin", ""))
            new_pin = str(new_sources[name].get("source_pin", ""))
            if old_pin != new_pin:
                breaking.append(f"clk_sources: '{name}' source_pin changed ({old_pin!r} -> {new_pin!r})")
            old_dc = float(src.get("duty_cycle", 50.0))
            new_dc = float(new_sources[name].get("duty_cycle", 50.0))
            if abs(old_dc - new_dc) > 1e-4:
                breaking.append(f"clk_sources: '{name}' duty_cycle changed ({old_dc:g}% -> {new_dc:g}%)")
    _diff_sdc_clock_inputs(old_ir, new_ir, breaking, non_breaking)

    # 1. top_ports ABI
    old_ports = {str(p["name"]): p for p in (old_ir.get("top_ports") or []) if isinstance(p, dict) and "name" in p}
    new_ports = {str(p["name"]): p for p in (new_ir.get("top_ports") or []) if isinstance(p, dict) and "name" in p}
    for pname, op in old_ports.items():
        if pname not in new_ports:
            breaking.append(f"top_ports: port '{pname}' removed (was {op.get('direction')}[{op.get('width')}])")
            continue
        np = new_ports[pname]
        if op.get("clock_domain") != np.get("clock_domain"):
            breaking.append(f"top_ports: '{pname}' clock_domain changed")
        if str(op.get("direction")) != str(np.get("direction")):
            breaking.append(
                f"top_ports: port '{pname}' direction changed ({op.get('direction')} -> {np.get('direction')})"
            )
        if str(op.get("width")) != str(np.get("width")):
            breaking.append(
                f"top_ports: port '{pname}' width changed ({op.get('width')} -> {np.get('width')})"
            )
        if str(op.get("active_polarity", "")) != str(np.get("active_polarity", "")):
            breaking.append(
                f"top_ports: port '{pname}' active_polarity changed ({op.get('active_polarity')} -> {np.get('active_polarity')})"
            )
    for pname, np in new_ports.items():
        if pname not in old_ports:
            non_breaking.append(f"top_ports: added port '{pname}' ({np.get('direction')}[{np.get('width')}])")

    # 2. registers & bitfields ABI
    old_regs = {str(r["name"]): r for r in (old_ir.get("registers") or []) if isinstance(r, dict) and "name" in r}
    new_regs = {str(r["name"]): r for r in (new_ir.get("registers") or []) if isinstance(r, dict) and "name" in r}
    for rname, oreg in old_regs.items():
        if rname not in new_regs:
            breaking.append(f"registers: register '{rname}' removed (was @ {oreg.get('offset')})")
            continue
        nreg = new_regs[rname]
        if _normalized("offset", oreg.get("offset")) != _normalized("offset", nreg.get("offset")):
            breaking.append(
                f"registers: '{rname}' offset drifted ({oreg.get('offset')} -> {nreg.get('offset')})"
            )
        if str(oreg.get("has_set_clr")) != str(nreg.get("has_set_clr")):
            breaking.append(
                f"registers: '{rname}' has_set_clr changed ({oreg.get('has_set_clr')} -> {nreg.get('has_set_clr')})"
            )

        old_flds = {str(f["name"]): f for f in (oreg.get("fields") or []) if isinstance(f, dict) and "name" in f}
        new_flds = {str(f["name"]): f for f in (nreg.get("fields") or []) if isinstance(f, dict) and "name" in f}
        for fname, of in old_flds.items():
            if fname not in new_flds:
                breaking.append(f"registers: '{rname}.{fname}' field removed (was {of.get('bits')})")
                continue
            nf = new_flds[fname]
            for fk in ("bits", "reset_val", "is_ro", "singlepulse"):
                if str(of.get(fk)) != str(nf.get(fk)):
                    breaking.append(
                        f"registers: '{rname}.{fname}' {fk} changed ({of.get(fk)} -> {nf.get(fk)})"
                    )
        for fname, nf in new_flds.items():
            if fname not in old_flds:
                non_breaking.append(f"registers: added field '{rname}.{fname}' ({nf.get('bits')})")
    for rname, nreg in new_regs.items():
        if rname not in old_regs:
            non_breaking.append(f"registers: added register '{rname}' (@ {nreg.get('offset')})")

    # 3. sdc_clocks timing & CDC boundary
    _diff_sdc_clocks(old_ir, new_ir, breaking, non_breaking)

    # 4. operating modes
    old_modes = {str(m["name"]): m for m in (old_ir.get("modes") or []) if isinstance(m, dict) and "name" in m}
    new_modes = {str(m["name"]): m for m in (new_ir.get("modes") or []) if isinstance(m, dict) and "name" in m}
    for mname, om in old_modes.items():
        if mname not in new_modes:
            breaking.append(f"modes: operating mode '{mname}' removed")
            continue
        nm = new_modes[mname]
        if str(om.get("voltage_mv")) != str(nm.get("voltage_mv")):
            breaking.append(
                f"modes: operating mode '{mname}' voltage_mv changed ({om.get('voltage_mv')} -> {nm.get('voltage_mv')})"
            )
        old_off = {str(c) for c in (om.get("gated_off") or [])}
        new_off = {str(c) for c in (nm.get("gated_off") or [])}
        for ch in sorted(new_off - old_off):
            breaking.append(f"modes: '{mname}' channel '{ch}' newly gated OFF")
        for ch in sorted(old_off - new_off):
            breaking.append(f"modes: '{mname}' channel '{ch}' un-gated (was OFF)")

        old_pll_ovr = om.get("pll_overrides") or {}
        new_pll_ovr = nm.get("pll_overrides") or {}
        if isinstance(old_pll_ovr, dict) and isinstance(new_pll_ovr, dict):
            for pll_k in sorted(old_pll_ovr.keys() | new_pll_ovr.keys()):
                old_f = old_pll_ovr.get(pll_k, old_sources.get(pll_k, {}).get("freq_mhz_max"))
                new_f = new_pll_ovr.get(pll_k, new_sources.get(pll_k, {}).get("freq_mhz_max"))
                if old_f is None and new_f is not None and pll_k not in old_sources:
                    non_breaking.append(f"modes: '{mname}' added PLL '{pll_k}' override ({new_f} MHz)")
                elif old_f is None or new_f is None:
                    breaking.append(f"modes: '{mname}' PLL '{pll_k}' override changed without nominal frequency")
                elif float(new_f) > float(old_f) + 1e-6:
                    breaking.append(f"modes: '{mname}' PLL '{pll_k}' freq exceeded previous cap ({old_f} -> {new_f} MHz)")
                elif float(new_f) < float(old_f) - 1e-6:
                    non_breaking.append(f"modes: '{mname}' PLL '{pll_k}' frequency relaxed ({old_f} -> {new_f} MHz)")

        old_mux_locks = om.get("mux_locks") or {}
        new_mux_locks = nm.get("mux_locks") or {}
        if isinstance(old_mux_locks, dict) and isinstance(new_mux_locks, dict):
            for mk in sorted(old_mux_locks):
                if mk not in new_mux_locks:
                    breaking.append(f"modes: '{mname}' mux_lock '{mk}' removed")
                elif old_mux_locks[mk] != new_mux_locks[mk]:
                    breaking.append(f"modes: '{mname}' mux_lock '{mk}' changed ({old_mux_locks[mk]} -> {new_mux_locks[mk]})")
            for mk in sorted(new_mux_locks):
                if mk not in old_mux_locks:
                    non_breaking.append(f"modes: '{mname}' added mux_lock '{mk}' ({new_mux_locks[mk]})")

        old_chs = {
            str(r["channel"]): r
            for r in (om.get("channels") or [])
            if isinstance(r, dict) and "channel" in r
        }
        new_chs = {
            str(r["channel"]): r
            for r in (nm.get("channels") or [])
            if isinstance(r, dict) and "channel" in r
        }
        channels = {n["name"]: n.get("channel_name") or n["name"] for n in old_ir.get("clk_nodes", [])}
        old_freqs = om.get("clk_freqs", {})
        new_freqs = nm.get("clk_freqs", {})
        for name in sorted(old_freqs):
            ch = channels.get(name, name)
            if ch in old_off | new_off:
                continue
            if name not in new_freqs:
                breaking.append(f"modes: '{mname}' clock '{name}' removed from clk_freqs")
                continue
            before = old_freqs.get(name)
            after = new_freqs.get(name)
            if before is None or after is None:
                continue
            before, after = float(before), float(after)
            if abs(after - before) > 1e-6:
                dest = breaking if after > before else non_breaking
                change = "exceeded previous cap" if after > before else "relaxed"
                dest.append(f"modes: '{mname}.{name}' freq_mhz {change} ({before} -> {after} MHz)")
        for ch, och in old_chs.items():
            if ch not in new_chs:
                continue
            nch = new_chs[ch]
            if och.get("off") or nch.get("off"):
                continue
            if och.get("source") and nch.get("source") and och.get("source") != nch.get("source"):
                breaking.append(
                    f"modes: '{mname}.{ch}' source changed ({och.get('source')} -> {nch.get('source')})"
                )
            if ch in om.get("clk_freqs", {}) and ch in nm.get("clk_freqs", {}):
                continue
            old_f = float(och.get("freq_mhz", 0.0) or 0.0)
            new_f = float(nch.get("freq_mhz", 0.0) or 0.0)
            if new_f > old_f + 1e-6:
                breaking.append(
                    f"modes: '{mname}.{ch}' freq_mhz exceeded previous cap ({old_f} -> {new_f} MHz)"
                )
            elif new_f < old_f - 1e-6:
                non_breaking.append(
                    f"modes: '{mname}.{ch}' freq_mhz relaxed ({old_f} -> {new_f} MHz)"
                )
    for mname, nm in new_modes.items():
        if mname not in old_modes:
            non_breaking.append(f"modes: added operating mode '{mname}' ({nm.get('voltage_mv')} mV)")

    return breaking, non_breaking


def _diff_soc_full_ir(old_ir: dict[str, Any], new_ir: dict[str, Any]) -> tuple[list[str], list[str]]:
    breaking: list[str] = []
    non_breaking: list[str] = []
    for key in ("entry_crg_id", "cdc_constraint_mode", "cdc_target_flow", "cdc_default_max_delay", "cdc_sync_margin"):
        old = old_ir if key == "entry_crg_id" else old_ir.get("config", {})
        new = new_ir if key == "entry_crg_id" else new_ir.get("config", {})
        if key in old and old[key] != new.get(key):
            breaking.append(f"stitched {key} changed ({old[key]} -> {new.get(key)})")
    _diff_sdc_clock_inputs(old_ir, new_ir, breaking, non_breaking)


    locks = {(p.get("owner_crg"), p["pll_name"]): p.get("has_lock") for p in new_ir.get("plls", [])}
    for pll in old_ir.get("plls", []):
        key = (pll.get("owner_crg"), pll["pll_name"])
        if key not in locks or locks[key] != pll.get("has_lock"):
            breaking.append(f"plls: '{key[1]}' removed or has_lock changed")
    # 1. boundary_ports
    old_bp = {
        (str(p.get("crg_id", "")), str(p.get("port", ""))): p
        for p in (old_ir.get("boundary_ports") or [])
        if isinstance(p, dict) and "port" in p
    }
    new_bp = {
        (str(p.get("crg_id", "")), str(p.get("port", ""))): p
        for p in (new_ir.get("boundary_ports") or [])
        if isinstance(p, dict) and "port" in p
    }
    for k, op in old_bp.items():
        lbl = f"{k[0]}.{k[1]}"
        if k not in new_bp:
            breaking.append(f"boundary_ports: port '{lbl}' removed (was {op.get('direction')}[{op.get('width')}])")
            continue
        np = new_bp[k]
        for fk in ("direction", "width", "active_polarity", "clock_domain"):
            if str(op.get(fk, "")) != str(np.get(fk, "")):
                breaking.append(f"boundary_ports: port '{lbl}' {fk} changed ({op.get(fk)} -> {np.get(fk)})")
    for k, np in new_bp.items():
        if k not in old_bp:
            non_breaking.append(f"boundary_ports: added port '{k[0]}.{k[1]}' ({np.get('direction')}[{np.get('width')}])")

    for section in ("external_source_pins", "external_port_aliases", "external_pin_bindings"):
        def anchors(ir):
            return {tuple(sorted(row.items())) if isinstance(row, dict) else row
                    for row in ir.get(section, [])}
        before, after = anchors(old_ir), anchors(new_ir)
        if before != after:
            breaking.append(f"{section}: source_pin bindings changed "
                            f"(removed={sorted(before - after)}, added={sorted(after - before)})")

    # 2. instances
    old_inst = {
        str(i["instance_name"]): i
        for i in (old_ir.get("instances") or [])
        if isinstance(i, dict) and "instance_name" in i
    }
    new_inst = {
        str(i["instance_name"]): i
        for i in (new_ir.get("instances") or [])
        if isinstance(i, dict) and "instance_name" in i
    }
    for iname, oi in old_inst.items():
        if iname not in new_inst:
            breaking.append(f"instances: CRG instance '{iname}' removed")
            continue
        ni = new_inst[iname]
        old_iexp = bool(oi.get("apb_base_addr_explicit", True))
        new_iexp = bool(ni.get("apb_base_addr_explicit", True))
        for fk in ("apb_base_addr", "apb_addr_width", "csr_cpuif", "hier_instance", "rtl_module", "asil_level", "rst_mask_mode"):
            if fk == "apb_base_addr":
                if _normalized(fk, oi.get(fk, "")) != _normalized(fk, ni.get(fk, "")):
                    if old_iexp:
                        breaking.append(f"instances: '{iname}' {fk} changed ({oi.get(fk)} -> {ni.get(fk)})")
                    elif not new_iexp:
                        non_breaking.append(f"instances: '{iname}' SoC-managed placeholder {fk} shifted ({oi.get(fk)} -> {ni.get(fk)})")
            elif fk == "csr_cpuif":
                ov = _normalized(fk, oi.get(fk, "apb3-flat"))
                nv = _normalized(fk, ni.get(fk, "apb3-flat"))
                if ov != nv:
                    breaking.append(f"instances: '{iname}' csr_cpuif changed ({ov} -> {nv})")
            elif fk == "asil_level":
                ov = str(oi.get(fk, "QM"))
                nv = str(ni.get(fk, "QM"))
                if ov != nv:
                    breaking.append(f"instances: '{iname}' asil_level changed ({ov} -> {nv})")
            elif fk == "rst_mask_mode":
                ov = str(oi.get(fk, "ALWAYS"))
                nv = str(ni.get(fk, "ALWAYS"))
                if ov != nv:
                    breaking.append(f"instances: '{iname}' rst_mask_mode changed ({ov} -> {nv})")
            elif _normalized(fk, oi.get(fk, "")) != _normalized(fk, ni.get(fk, "")):
                breaking.append(f"instances: '{iname}' {fk} changed ({oi.get(fk)} -> {ni.get(fk)})")
        if old_iexp != new_iexp:
            o_own = "explicit" if old_iexp else "SoC-managed"
            n_own = "explicit" if new_iexp else "SoC-managed"
            msg = f"instances: '{iname}' apb_base_addr ownership changed ({o_own} -> {n_own})"
            if old_iexp and not new_iexp:
                breaking.append(msg + " — removes unconditional C header instance macro")
            else:
                non_breaking.append(msg)
    for iname, ni in new_inst.items():
        if iname not in old_inst:
            non_breaking.append(f"instances: added CRG instance '{iname}' (@ {ni.get('apb_base_addr')})")

    # 3. cross_links
    old_xl = {
        (str(l.get("kind", "")), str(l.get("dst_crg", "")), str(l.get("dst_signal", ""))): l
        for l in (old_ir.get("cross_links") or [])
        if isinstance(l, dict)
    }
    new_xl = {
        (str(l.get("kind", "")), str(l.get("dst_crg", "")), str(l.get("dst_signal", ""))): l
        for l in (new_ir.get("cross_links") or [])
        if isinstance(l, dict)
    }
    for k, ol in old_xl.items():
        lbl = f"{k[0]} {k[1]}.{k[2]}"
        if k not in new_xl:
            breaking.append(f"cross_links: link '{lbl}' removed (was <- {ol.get('src_crg')}.{ol.get('src_signal')})")
            continue
        nl = new_xl[k]
        if ol.get("is_shared_root") != nl.get("is_shared_root"):
            breaking.append(f"cross_links: '{lbl}' is_shared_root changed")
        if float(nl.get("freq_mhz_max") or 0) > float(ol.get("freq_mhz_max") or 0) + 1e-6:
            breaking.append(f"cross_links: '{lbl}' freq_mhz_max exceeded previous cap")
        if (str(ol.get("src_crg", "")), str(ol.get("src_signal", ""))) != (
            str(nl.get("src_crg", "")),
            str(nl.get("src_signal", "")),
        ):
            breaking.append(
                f"cross_links: '{lbl}' source changed "
                f"({ol.get('src_crg')}.{ol.get('src_signal')} -> {nl.get('src_crg')}.{nl.get('src_signal')})"
            )
    for k, nl in new_xl.items():
        if k not in old_xl:
            non_breaking.append(
                f"cross_links: added {k[0]} link '{k[1]}.{k[2]}' <- {nl.get('src_crg')}.{nl.get('src_signal')}"
            )

    # 4. mode_map
    old_mm = old_ir.get("mode_map") or {}
    new_mm = new_ir.get("mode_map") or {}
    if isinstance(old_mm, dict) and isinstance(new_mm, dict):
        for pmode, o_by_c in old_mm.items():
            if pmode not in new_mm:
                breaking.append(f"mode_map: chip mode '{pmode}' removed")
                continue
            n_by_c = new_mm[pmode] if isinstance(new_mm[pmode], dict) else {}
            if isinstance(o_by_c, dict):
                for cid, orm in o_by_c.items():
                    if cid not in n_by_c:
                        breaking.append(f"mode_map: '{pmode}.{cid}' removed")
                        continue
                    nrm = n_by_c[cid]
                    if isinstance(orm, dict) and isinstance(nrm, dict):
                        if str(orm.get("mode", "")) != str(nrm.get("mode", "")):
                            breaking.append(
                                f"mode_map: '{pmode}.{cid}' sub-mode mapping changed "
                                f"({orm.get('mode')} -> {nrm.get('mode')})"
                            )
                        if str(orm.get("voltage_mv")) != str(nrm.get("voltage_mv")):
                            breaking.append(
                                f"mode_map: '{pmode}.{cid}' voltage_mv changed "
                                f"({orm.get('voltage_mv')} -> {nrm.get('voltage_mv')})"
                            )
                        old_off_m = {str(c) for c in (orm.get("gated_off") or [])}
                        new_off_m = {str(c) for c in (nrm.get("gated_off") or [])}
                        off_toggled = (new_off_m - old_off_m) | (old_off_m - new_off_m)
                        for ch in sorted(new_off_m - old_off_m):
                            breaking.append(f"mode_map: '{pmode}.{cid}' channel '{ch}' newly gated OFF")
                        for ch in sorted(old_off_m - new_off_m):
                            breaking.append(f"mode_map: '{pmode}.{cid}' channel '{ch}' un-gated (was OFF)")

                        old_cf = orm.get("clk_freqs") or {}
                        new_cf = nrm.get("clk_freqs") or {}
                        if isinstance(old_cf, dict) and isinstance(new_cf, dict):
                            for ck, old_fv in old_cf.items():
                                if orm.get("channel_by_node", {}).get(ck, ck) in off_toggled:
                                    continue
                                if ck not in new_cf:
                                    breaking.append(f"mode_map: '{pmode}.{cid}.{ck}' clock removed")
                                    continue
                                of_v = float(old_fv or 0.0)
                                nf_v = float(new_cf[ck] or 0.0)
                                if nf_v > of_v + 1e-6:
                                    breaking.append(
                                        f"mode_map: '{pmode}.{cid}.{ck}' freq exceeded previous cap ({of_v} -> {nf_v} MHz)"
                                    )
                                elif nf_v < of_v - 1e-6:
                                    non_breaking.append(
                                        f"mode_map: '{pmode}.{cid}.{ck}' freq relaxed ({of_v} -> {nf_v} MHz)"
                                    )
                            for ck, new_fv in new_cf.items():
                                if nrm.get("channel_by_node", {}).get(ck, ck) in off_toggled:
                                    continue
                                if ck not in old_cf:
                                    non_breaking.append(
                                        f"mode_map: added clock '{pmode}.{cid}.{ck}' ({new_fv} MHz)"
                                    )
        for pmode in new_mm:
            if pmode not in old_mm:
                non_breaking.append(f"mode_map: added chip mode '{pmode}'")

    # 5. sdc_clocks
    _diff_sdc_clocks(old_ir, new_ir, breaking, non_breaking)

    return breaking, non_breaking


def diff_ir_dicts(old_ir: dict[str, Any], new_ir: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Compare two IR dicts (block or full-SoC) and return ``(breaking, non_breaking)``."""
    old_kind = str(old_ir.get("ir_kind", "crg_block_ir"))
    new_kind = str(new_ir.get("ir_kind", "crg_block_ir"))
    if old_kind != new_kind:
        return [f"ir_kind changed ({old_kind} -> {new_kind})"], []
    if old_kind == "soc_full_crg_ir":
        return _diff_soc_full_ir(old_ir, new_ir)
    return _diff_block_ir(old_ir, new_ir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit ABI & timing drift between two CRG *_ir.yaml files.")
    parser.add_argument("old_ir", type=Path, help="Baseline *_ir.yaml path")
    parser.add_argument("new_ir", type=Path, help="Updated *_ir.yaml path")
    parser.add_argument(
        "--fail-on-breaking",
        action="store_true",
        help="Exit with code 1 if any BREAKING change is detected",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output to stdout",
    )
    args = parser.parse_args(argv)

    try:
        old_doc = load_yaml(args.old_ir.read_text(encoding="utf-8"))
        new_doc = load_yaml(args.new_ir.read_text(encoding="utf-8"))
        if not isinstance(old_doc, dict) or not isinstance(new_doc, dict):
            raise ValueError("Both IR files must be YAML mappings.")
    except (FileNotFoundError, OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({"status": "error", "breaking": [], "non_breaking": [], "errors": [str(exc)]}, indent=2))
        else:
            print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    ir_kind = str(old_doc.get("ir_kind", "crg_block_ir"))
    breaking, non_breaking = diff_ir_dicts(old_doc, new_doc)

    if args.json:
        status = "breaking" if breaking else "ok"
        print(
            json.dumps(
                {
                    "status": status,
                    "ir_kind": ir_kind,
                    "breaking": breaking,
                    "non_breaking": non_breaking,
                    "errors": [],
                },
                indent=2,
            )
        )
    else:
        use_color = sys.stdout.isatty()
        red = "\033[31m" if use_color else ""
        green = "\033[32m" if use_color else ""
        reset = "\033[0m" if use_color else ""

        if breaking:
            for item in breaking:
                print(f"{red}[BREAKING]{reset} {item}")
        if non_breaking:
            for item in non_breaking:
                print(f"{green}[NON-BREAKING]{reset} {item}")
        if not breaking and not non_breaking:
            print("[OK] No ABI, CSR, mode, or SDC clock differences detected.")

    if args.fail_on_breaking and breaking:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
