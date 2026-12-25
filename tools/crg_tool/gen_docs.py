"""Documentation, Post-Analysis YAML IR (`*_ir.yaml`), Firmware Bring-Up Guides,
and Full-Chip Overview generators.

Note: Firmware C Headers, UVM RAL, and Interactive CSR HTML are delegated to
open-source PeakRDL via `csr/<mod>_csr.rdl` and `soc_overview/csr/soc_crg_top.rdl`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import __version__
from .gen_rtl import TopPortSpec, collect_top_ports
from .gen_sdc import _block_mount_prefix, _generate_full_soc_func_or_mode, _portable_view, _SdcLineage, _compute_sdc_lineages
from .graph import AnalyzedCrg
from .script_io import compute_soc_provenance, compute_spec_sha256
from .soc_stitch import StitchedSoc
from .yaml_io import dump_yaml


def generate_markdown_report(crg: AnalyzedCrg, *, legacy_sdc=False) -> str:
    cfg = crg.spec.config
    local_plls = [s for s in crg.spec.clk_sources if s.src_type in {"PLL", "LOCAL_PLL"}]
    top_in_clks = [s for s in crg.spec.clk_sources if s.src_type == "TOP_IN"]

    lines: list[str] = [
        f"# {cfg.module_name.upper()} — CRG Architecture Specification",
        "",
        f"> Role: **{cfg.crg_role}** | Subsystem: **{cfg.subsys_name}** | Hier: `{cfg.hier_instance}` | CSR Bus: `{cfg.csr_cpuif}` | Base: `{cfg.apb_base_addr}`{' (SoC-managed)' if not cfg.apb_base_addr_explicit else ''}",
        f"> CSR Backend: **soc_csr_gen + PeakRDL (SystemRDL 2.0)** -> `csr/{cfg.module_name}_csr.rdl` & `csr/{cfg.module_name}_csr.xlsx` (Atomic SET/CLR)",
        "",
        "## Summary",
        "",
        f"- **Clock Sources**: {len(crg.spec.clk_sources)} (PLLs/Local PLLs: {len(local_plls)}, TOP_IN: {len(top_in_clks)})",
        f"- **Clock Nodes**: {len(crg.spec.clk_nodes)} ({sum(1 for n in crg.spec.clk_nodes if n.export_port)} exported ports)",
        f"- **Reset Nodes**: {len(crg.spec.rst_nodes)} (CBC: {len(crg.cbc_bindings)}, ASYNC_PASS: {sum(1 for r in crg.spec.rst_nodes if r.rst_mode == 'ASYNC_PASS')})",
        f"- **Operating Modes**: {len(crg.resolved_modes)}",
        f"- **SystemRDL Register Entries**: {len(crg.registers)} (SET/CLR triplets expand to +0x4 `_SET` and +0x8 `_CLR`)",
        "",
    ]

    # Top-Level Interface Specification (SSOT from gen_rtl.collect_top_ports)
    top_ports = collect_top_ports(crg)
    bus_lbl = {"axi4-lite-flat": "AXI4-Lite", "apb4-flat": "APB4"}.get(cfg.csr_cpuif, "APB3")
    cat_titles = [
        ("CLOCK_IN", "### Clock Inputs"),
        ("RESET_IN", "### Reset Inputs"),
        ("DFT", "### DFT & Scan Interface"),
        ("HW_CG", "### HW Auto-CG Requests"),
        ("APB", f"### {bus_lbl} CSR Slave"),
        ("CLOCK_OUT", "### Exported Clock & Debug Outputs"),
        ("RESET_OUT", "### Exported Reset Outputs"),
        ("HW_STATUS", "### Exported Hardware Status Pins (PMU / GIC)"),
    ]
    lines.extend(["## Top-Level Interface Specification", ""])
    for cat_key, cat_title in cat_titles:
        cat_ports = [p for p in top_ports if p.category == cat_key]
        if not cat_ports:
            continue
        lines.extend(
            [
                cat_title,
                "",
                "| Port Name | Dir | Width | Domain / Polarity | Origin (Spec Source) | Connection & Usage |",
                "| :--- | :---: | ---: | :--- | :--- | :--- |",
            ]
        )
        for p in cat_ports:
            dir_lbl = "IN" if p.direction == "input" else "OUT"
            lines.append(
                f"| `{p.name}` | {dir_lbl} | {p.width} | `{p.clock_domain}` / {p.active_polarity} | "
                f"{p.origin} | {p.usage} |"
            )
        lines.append("")
        if cat_key == "DFT":
            lines.extend(
                [
                    "#### DFT 6-Mode Pin Truth Table",
                    "",
                    f"| Test Mode | `{cfg.dft_scan_mode}` | `{cfg.dft_atpg_mode}` | `{cfg.dft_atspeed_mode}` | `{cfg.dft_scan_en}` | `{cfg.dft_cg_en}` | `{cfg.dft_occ_bypass}` | `{cfg.dft_pll_bypass}` | `{cfg.dft_rst_bypass}` | `{cfg.dft_rst_n}` |",
                    "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
                    "| **FUNC** | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 1 |",
                    "| **STUCKAT_SHIFT** | 1 | 1 | 0 | 1 | 1 | 1 | 1 | 1 | 1 (0=rst) |",
                    "| **STUCKAT_CAPTURE** | 1 | 1 | 0 | 0 | 1 | 1 | 1 | 1 | 1 |",
                    "| **ATSPEED_SHIFT** | 1 | 1 | 1 | 1 | 1 | 0 | 0 | 1 | 1 (0=rst) |",
                    "| **ATSPEED_CAPTURE** | 1 | 1 | 1 | 0 | 1 | 0 | 0 | 1 | 1 |",
                    "| **MBIST** | 1 | 0 | 1 | 0 | 1 | 1 | 0 | 1 | 1 (0=rst) |",
                    "",
                ]
            )

    if crg.warnings:
        lines.append("## DRC Warnings")
        lines.append("")
        for w in crg.warnings:
            lines.append(f"- ⚠️ {w}")
        lines.append("")

    lines.extend(
        [
            "## Clock Sources",
            "",
            "| Source Name | Type | Max (MHz) | Async Group | Ref Clock | Lock | Description |",
            "| :--- | :---: | ---: | :--- | :--- | :---: | :--- |",
        ]
    )
    for s in crg.spec.clk_sources:
        lines.append(
            f"| `{s.name}` | **{s.src_type}** | {s.freq_mhz_max:g} | "
            f"`{s.async_group}` | `{s.ref_clk or '-'}` | {'Y' if s.has_lock else 'N'} | {s.description} |"
        )
    lines.append("")

    lines.extend(
        [
            "## Clock Tree",
            "",
            "| Node / Output | Cell | Subsystem | Parents | Ratio / Mode | Max (MHz) | Export | Description |",
            "| :--- | :---: | :--- | :--- | :--- | ---: | :---: | :--- |",
        ]
    )
    for cname in crg.clk_topo_order:
        n = crg.clk_nodes_map[cname]
        if n.cell_type in {"DIV", "SYNC_DIV", "CLKEN"}:
            if n.sw_ctrl:
                ratio_s = f"{n.div_min}~{n.div_max}({n.div_default})"
            else:
                ratio_s = f"/{n.div_default}"
            if n.cell_type == "SYNC_DIV":
                ratio_s += f" [{n.sync_group}:{n.sync_div_mode}]"
            elif n.cell_type == "CLKEN":
                ratio_s += " [CLKEN-LEAD]" if n.clken_leading else " [CLKEN-ALIGN]"
        elif n.cell_type in {"MUX", "GF_MUX"}:
            ratio_s = n.sta_mux_policy or cfg.default_mux_policy
        else:
            ratio_s = "HW+SW" if n.hw_cg else ("SW" if n.sw_ctrl else "-")
        lines.append(
            f"| `{cname}` | **{n.cell_type}** | {n.subsystem} | `{', '.join(n.parents)}` | "
            f"{ratio_s} | {crg.clk_freq_max[cname]:g} | "
            f"{'Y' if n.export_port else ''} | {n.description} |"
        )
    lines.append("")

    if crg.resolved_modes:
        lines.extend(
            [
                "## Operating Modes & Frequency Matrix (DVFS / Voltage Corners)",
                "",
                "| Mode | Voltage (mV) | PLL Targets | Timing view | Description |",
                "| :--- | ---: | :--- | :--- | :--- |",
            ]
        )
        for rm in crg.resolved_modes:
            pll_s = (
                ", ".join(f"`{p}`={f:g} MHz" for p, f in rm.pll_overrides.items())
                if rm.pll_overrides
                else "nominal"
            )
            sdc_f = f"`{cfg.module_name}_mode_{rm.mode.name.lower()}.sdc`"
            if not legacy_sdc:
                sdc_f = f"`set CRG_MODE {rm.mode.name}` then load `{cfg.module_name}.sdc`"
            lines.append(
                f"| **{rm.mode.name}** | {rm.mode.voltage_mv} | {pll_s} | {sdc_f} | {rm.mode.description} |"
            )
        lines.append("")

        # Channel x Mode frequency matrix
        hdr_cols = ["Clock Channel"] + [f"{rm.mode.name} ({rm.mode.voltage_mv}mV)" for rm in crg.resolved_modes]
        lines.append("| " + " | ".join(hdr_cols) + " |")
        lines.append("| :--- | " + " | ".join(["---:" for _ in crg.resolved_modes]) + " |")
        ch_order: list[str] = []
        seen_ch: set[str] = set()
        for rm in crg.resolved_modes:
            for row in rm.channel_rows:
                ch = str(row["channel"])
                if ch not in seen_ch:
                    seen_ch.add(ch)
                    ch_order.append(ch)
        row_lookup = [
            {str(r["channel"]): r for r in rm.channel_rows}
            for rm in crg.resolved_modes
        ]
        for ch in ch_order:
            cells = [f"`{ch}`"]
            for rm_i, lk in zip(crg.resolved_modes, row_lookup):
                r = lk.get(ch)
                if not r:
                    f_val = rm_i.clk_freqs.get(ch)
                    cells.append(f"{f_val:g} MHz" if f_val is not None else "-")
                elif r.get("off"):
                    cells.append("OFF")
                else:
                    freq = float(r["freq_mhz"])
                    src_s = str(r.get("source", ""))
                    div_v = int(r.get("div", 1))
                    detail = f" ({src_s}/{div_v})" if src_s and div_v > 1 else (f" ({src_s})" if src_s else "")
                    cells.append(f"{freq:g} MHz{detail}")
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    if crg.cbc_bindings:
        lines.extend(
            [
                "## CBC (Clock Branch Controller) Units",
                "",
                "| Reset Node | Mode | Gated Clock (ICG) | FSM Parent Clock | PRE / HOLD / POST |",
                "| :--- | :--- | :--- | :--- | :---: |",
            ]
        )
        for cb in crg.cbc_bindings:
            clk_lbl = ", ".join(
                crg.clk_nodes_map[c].channel_name if c in crg.clk_nodes_map and crg.clk_nodes_map[c].channel_name else c
                for c in cb.gated_clks
            )
            lines.append(
                f"| `{cb.rst_node}` | **{cb.rst_mode}** | `{clk_lbl}` | `{cb.parent_clk}` | "
                f"{cb.pre_cycles} / {cb.hold_cycles} / {cb.post_cycles} |"
            )
        lines.append("")

    lines.extend(
        [
            "## Reset Tree (4-Mode IP Integration Matrix)",
            "",
            "| Reset Name | Mode | Subsystem | Parents | Sync Clock | CSR | Export | Description |",
            "| :--- | :---: | :--- | :--- | :--- | :--- | :---: | :--- |",
        ]
    )
    for rname in crg.rst_topo_order:
        rn = crg.rst_nodes_map[rname]
        fields = crg.node_reg_fields.get(rname, [])
        csr = f"`{fields[0].reg_name}[{fields[0].lsb}]` (SET/CLR)" if fields else "-"
        exp = "Y" if rn.export_port else ""
        lines.append(
            f"| `{rname}` | **{rn.rst_mode}** | {rn.subsystem} | `{', '.join(rn.parents)}` | "
            f"`{rn.sync_clk}` | {csr} | {exp} | {rn.description} |"
        )

    lines.extend(
        [
            "",
            "## SystemRDL 2.0 CSR Address Map (PeakRDL)",
            "",
            "| Offset | Register Name | Type | Reset Value | Bit Fields |",
            "| :--- | :--- | :---: | :--- | :--- |",
        ]
    )
    for r in crg.registers:
        if r.has_set_clr:
            rtype = "RW + SET/CLR"
            off_s = f"`0x{r.offset:03X}` / `+4` / `+8`"
        elif all(f.is_ro for f in r.fields):
            rtype = "RO"
            off_s = f"`0x{r.offset:03X}`"
        elif all(f.singlepulse for f in r.fields):
            rtype = "WO (W1P)"
            off_s = f"`0x{r.offset:03X}`"
        elif any(f.singlepulse for f in r.fields) and all(f.singlepulse or f.is_ro for f in r.fields):
            rtype = "WO/RO"
            off_s = f"`0x{r.offset:03X}`"
        else:
            rtype = "RW"
            off_s = f"`0x{r.offset:03X}`"
        fdesc = "; ".join(f"`[{f.msb}:{f.lsb}]` {f.field_name}" for f in r.fields)
        lines.append(f"| {off_s} | `{r.name}` | {rtype} | `0x{r.reset_value:08X}` | {fdesc} |")

    lines.extend(_emit_fw_programming_guide(crg))
    lines.append("")
    return "\n".join(lines)


def _emit_fw_programming_guide(crg: AnalyzedCrg) -> list[str]:
    """Generate tailored, copy-pasteable Firmware Bring-Up Programming Sequences using exact CSR names."""
    lines: list[str] = [
        "",
        "## Firmware Programming Sequences (Bring-Up Guide)",
        "",
    ]
    step = 1

    if crg.rst_cause_sources:
        lines.extend(
            [
                f"### {step}. Cold Boot & Reset Cause Read/Clear",
                "1. Read `RST_CAUSE` (sticky cold-POR register capturing POR, external pad, WDT, DBG, and SW global resets).",
                "2. Log the cause bitmask in boot firmware, then write the same bitmask to `RST_CAUSE_CLR` (W1P) to clear latches.",
                *(
                    [
                        (
                            "3. During JTAG bring-up (requires `lcs_debug_en = 1`), optionally set mask bits in `RST_MASK` to prevent WDT/DBG resets from firing."
                            if crg.spec.config.rst_mask_mode == "DEBUG_GATED"
                            else "3. During JTAG bring-up, optionally set mask bits in `RST_MASK` to prevent WDT/DBG resets from firing."
                        )
                    ]
                    if crg.rst_mask_sources
                    else []
                ),
                "",
            ]
        )
        step += 1

    clk_en_regs = [
        r for r in crg.registers
        if r.name.startswith("CLK_EN_") and not r.name.startswith("CLK_EN_STATUS_")
    ]
    if clk_en_regs:
        sample = clk_en_regs[0]
        f0 = sample.fields[0]
        stat_name = sample.name.replace("CLK_EN_", "CLK_EN_STATUS_", 1)
        stat_reg = next((r for r in crg.registers if r.name == stat_name), None)
        if stat_reg is not None:
            lines.extend(
                [
                    f"### {step}. Lock-Free Atomic Clock Gating (Multi-Core Safe)",
                    f"- **Enable**: Write `1 << {f0.lsb}` to `{sample.name}_SET` (`+0x{sample.offset + 4:03X}`) — no read-modify-write lock required. Poll `{stat_reg.name}.{f0.field_name}` (`+0x{stat_reg.offset:03X}`) until `1` to confirm the clock is running.",
                    f"- **Disable**: Write `1 << {f0.lsb}` to `{sample.name}_CLR` (`+0x{sample.offset + 8:03X}`), then poll `{stat_reg.name}.{f0.field_name}` (`+0x{stat_reg.offset:03X}`) until `0` to guarantee the clock has fully settled OFF before entering power-down / ISO / reset sequences.",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    f"### {step}. Lock-Free Atomic Clock Gating (Multi-Core Safe)",
                    f"- **Enable**: Write `1 << {f0.lsb}` to `{sample.name}_SET` (`+0x{sample.offset + 4:03X}`) — no read-modify-write lock required.",
                    f"- **Disable**: Write `1 << {f0.lsb}` to `{sample.name}_CLR` (`+0x{sample.offset + 8:03X}`).",
                    "",
                ]
            )
        step += 1

    mux_regs = [r for r in crg.registers if r.name.startswith("CLK_SEL_")]
    if mux_regs:
        mr = mux_regs[0]
        ms_name = mr.name.replace("CLK_SEL_", "MUX_STATUS_", 1)
        lines.extend(
            [
                f"### {step}. Safe Glitch-Free Clock MUX Switch (`{mr.name}`)",
                "1. If switching to a PLL/Local PLL branch, poll `PLL_STATUS` until the target `<pll>_lock` bit reads `1`.",
                f"2. Write target branch index to `{mr.name}.sel` (`+0x{mr.offset:03X}`).",
                f"3. Poll `{ms_name}.switch_busy` until `0` **and** confirm `{ms_name}.active_sel == (1 << sel)` before gating, relocking, or powering down the previous clock source. On timeout, abort and keep the current source running (never gate an in-use clock).",
                "4. **Arbitration Clock Rule**: Channel 0 (`sel = 0`) drives the internal arbitration state machine for **all** transitions (including `ch1 -> ch2`); keep channel 0 continuously running even after switching away from it.",
                "",
            ]
        )
        step += 1

    sync_ctrl_regs = [r for r in crg.registers if r.name.startswith("SYNC_DIV_CTRL_")]
    div_status_regs = [r for r in crg.registers if r.name.startswith("DIV_STATUS_")]
    if sync_ctrl_regs or div_status_regs:
        lines.append(f"### {step}. Dynamic Divider & Phase-Aligned Group Update")
        if sync_ctrl_regs:
            sr = sync_ctrl_regs[0]
            lines.extend(
                [
                    f"- **Phase-Aligned `SYNC_DIV` Group (`{sr.name}`)**:",
                    "  1. Write new integer ratios to every member's `CLK_DIV_<MEMBER>` register (staged safely without disturbing running clocks).",
                    f"  2. Write `1` to `{sr.name}.sync_update[0]` (`+0x{sr.offset:03X}`) to trigger atomic LCM-boundary phase-aligned update.",
                    f"  3. Poll `{sr.name}.grp_busy[16]` until `0`.",
                ]
            )
        if div_status_regs:
            dr = div_status_regs[0]
            div_r = dr.name.replace("DIV_STATUS_", "CLK_DIV_", 1)
            lines.extend(
                [
                    f"- **Standalone Dynamic Divider (`{div_r}`)**:",
                    f"  1. Write target integer divisor (`div_min..div_max`) to `{div_r}.ratio`.",
                    f"  2. Poll `{dr.name}.div_busy[16]` until `0` and verify `{dr.name}.div_curr` matches the programmed ratio.",
                ]
            )
        lines.append("")
        step += 1

    if crg.cbc_bindings:
        cb0 = crg.cbc_bindings[0]
        sw_f = [f for f in crg.node_reg_fields.get(cb0.rst_node, []) if f.kind == "SW_RST_N"]
        rst_st_f = [f for f in crg.node_reg_fields.get(cb0.rst_node, []) if f.kind == "RST_STAT"]
        if sw_f:
            bit_mask = f"`1 << {sw_f[0].lsb}` (`0x{1 << sw_f[0].lsb:X}`)"
            clr_reg = f"`{sw_f[0].reg_name}_CLR`"
            set_reg = f"`{sw_f[0].reg_name}_SET`"
        else:
            bit_mask = "bit mask"
            clr_reg = "`SW_RST_*_CLR`"
            set_reg = "`SW_RST_*_SET`"
        rst_stat_assert = f" and `{rst_st_f[0].reg_name}.{rst_st_f[0].field_name} == 0`" if rst_st_f else ""
        rst_stat_rel = f" and `{rst_st_f[0].reg_name}.{rst_st_f[0].field_name} == 1`" if rst_st_f else ""
        if cb0.sync_rst_ip:
            assert_desc = (
                "Hardware forces paired ICG(s) **ON** during `ST_RST_HOLD` (for synchronous-reset flops to capture reset), "
                f"then parks with clocks **OFF**, `CBC_STATUS.{cb0.rst_node} == 0`{rst_stat_assert}."
            )
            rel_desc = (
                f"Write {bit_mask} to {set_reg} and poll `CBC_STATUS.{cb0.rst_node}` until `0`{rst_stat_rel} "
                "(hardware runs `PRE_REL` clock-off guard -> deasserts reset -> `POST` guard -> restores SW clock enable)."
            )
        else:
            assert_desc = (
                "Hardware automatically gates paired ICG(s) **OFF** (`ST_GATE_PRE -> ST_RST_HOLD`) "
                f"and parks with `CBC_STATUS.{cb0.rst_node} == 0`{rst_stat_assert}."
            )
            rel_desc = (
                f"Write {bit_mask} to {set_reg} and poll `CBC_STATUS.{cb0.rst_node}` until `0`{rst_stat_rel} "
                "(guarantees reset deasserted and post-release clock guard elapsed)."
            )
        lines.extend(
            [
                f"### {step}. Safe IP Reset Sequence via CBC (`{cb0.rst_node}` — `{cb0.rst_mode}`)",
                f"1. **Assert Reset**: Write {bit_mask} to {clr_reg} (asserts active-low reset) and poll `CBC_STATUS.{cb0.rst_node}` until `0`{rst_stat_assert}. {assert_desc}",
                f"2. **Release Reset**: {rel_desc}",
                "3. For analog PHYs requiring multi-microsecond reset hold or PHY-before-Controller ordering, enforce delays and ordering in firmware between consecutive `_SET` writes.",
                "",
            ]
        )
        step += 1

    plain_sw_rst_regs = [
        r for r in crg.registers
        if r.name.startswith("SW_RST_")
        and any(f.target_node not in crg.cbc_by_rst for f in r.fields)
    ]
    if plain_sw_rst_regs:
        sr0 = plain_sw_rst_regs[0]
        rf0 = next(f for f in sr0.fields if f.target_node not in crg.cbc_by_rst)
        st_name = sr0.name.replace("SW_RST_", "RST_STATUS_", 1)
        st_reg = next((r for r in crg.registers if r.name == st_name), None)
        if st_reg is not None:
            lines.extend(
                [
                    f"### {step}. Lock-Free Atomic Software Reset Control (`{sr0.name}`)",
                    f"- **Assert Reset**: Write `1 << {rf0.lsb}` to `{sr0.name}_CLR` (`+0x{sr0.offset + 8:03X}`), then poll `{st_reg.name}.{rf0.field_name}` (`+0x{st_reg.offset:03X}`) until `0` to confirm reset asserted.",
                    f"- **Release Reset**: Write `1 << {rf0.lsb}` to `{sr0.name}_SET` (`+0x{sr0.offset + 4:03X}`), then poll `{st_reg.name}.{rf0.field_name}` (`+0x{st_reg.offset:03X}`) until `1` to confirm reset deasserted and settled.",
                    "",
                ]
            )
            step += 1

    if crg.resolved_modes:
        mode_names = ", ".join(f"`{rm.mode.name}` ({rm.mode.voltage_mv}mV)" for rm in crg.resolved_modes)
        pll_step = (
            "2. **PLL Re-Lock (when changing PLL frequency)**: Switch downstream glitch-free MUX (`CLK_SEL_*`) to its safe fallback clock, "
            "poll `MUX_STATUS_*.switch_busy == 0`, reprogram the external PLL macro, poll `PLL_STATUS.<pll>_lock == 1`, "
            "then switch `CLK_SEL_*` back to the target PLL and poll `MUX_STATUS_*.switch_busy == 0`."
            if crg.locked_plls
            else "2. **Clock Source Switch**: Switch `CLK_SEL_*` to the target source and poll `MUX_STATUS_*.switch_busy == 0`."
        )
        lines.extend(
            [
                f"### {step}. Firmware DVFS / Operating Mode Transition ({mode_names})",
                "1. **Frequency Up**: Raise rail voltage via PMIC FIRST and wait for PMIC power-good before increasing any clock frequency.",
                pll_step,
                "3. **Divider Update**: Write target ratios to `CLK_DIV_*` (for standalone dividers, poll `DIV_STATUS_*.div_busy == 0`; "
                "for phase-aligned `SYNC_DIV` groups, write all members then write `1` to `SYNC_DIV_CTRL_<GRP>.sync_update` and poll `SYNC_DIV_CTRL_<GRP>.grp_busy == 0`).",
                "4. **Frequency Down**: Complete clock divider / MUX step-down (and gate unused `OFF` channels via `CLK_EN_*_CLR`) BEFORE lowering rail voltage via PMIC.",
                "",
            ]
        )
        step += 1

    if crg.spec.config.enable_clk_obs and crg.clk_obs_sources:
        lines.extend(
            [
                f"### {step}. Silicon Bring-Up Clock Observation (`CLK_OBS_CTRL`)",
                "1. Write `CLK_OBS_CTRL.obs_en = 0` to gate the observation path before changing tap selection.",
                f"2. Program `obs_sel` (`0..{len(crg.clk_obs_sources)-1}`) and prescaler `obs_div_pow2` (output is `/2..max` registered FF Q-pin).",
                "3. Write `obs_en = 1` and probe `clk_obs_out` on GPIO/debug pad; set `obs_en = 0` when done to minimize EMI.",
                "",
            ]
        )

    lines.extend(["", "Atomic SET/CLR writes update the main field one APB clock after the pulse. "
                  "Allow that cycle before reading back. Poll CBC busy and settled status before using the IP.", ""])
    return lines


def _build_ir_sdc_clocks(
    crg: AnalyzedCrg,
    sdc_lineages: dict[str, list[_SdcLineage]],
    *,
    crg_instance: str = "",
) -> list[dict[str, Any]]:
    """Format resolved SDC clock lineages (excluding SCAN) for IR YAML export."""
    items: list[dict[str, Any]] = []
    for s in crg.spec.clk_sources:
        if s.src_type == "SCAN":
            continue
        per_ns = round(1000.0 / s.freq_mhz_max, 4) if s.freq_mhz_max > 0 else 0.0
        entry: dict[str, Any] = {
            "node": s.name,
            "kind": f"SOURCE:{s.src_type}",
            "clocks": [
                {
                    "sdc_name": lin.sdc_clk_name,
                    "root_source": lin.root_source,
                    "async_group": lin.async_group,
                    "freq_mhz_max": round(lin.freq_max, 6),
                    "period_ns": round(1000.0 / lin.freq_max, 4) if lin.freq_max > 0 else per_ns,
                }
                for lin in sdc_lineages.get(s.name, [])
            ],
        }
        if crg_instance:
            entry["crg_instance"] = crg_instance
        items.append(entry)
    for cname in crg.clk_topo_order:
        lins = sdc_lineages.get(cname, [])
        if lins:
            entry = {
                "node": cname,
                "kind": crg.clk_nodes_map[cname].cell_type,
                "clocks": [
                    {
                        "sdc_name": lin.sdc_clk_name,
                        "root_source": lin.root_source,
                        "async_group": lin.async_group,
                        "freq_mhz_max": round(lin.freq_max, 6),
                        "period_ns": round(1000.0 / lin.freq_max, 4) if lin.freq_max > 0 else 0.0,
                    }
                    for lin in lins
                ],
            }
            if crg_instance:
                entry["crg_instance"] = crg_instance
            items.append(entry)
    return items


def _build_provenance(spec_sha: str, source_files: dict[str, str]) -> dict[str, Any]:
    prov: dict[str, Any] = {
        "tool_version": __version__,
        "spec_sha256": spec_sha,
        "source_files": source_files,
    }
    git_sha = os.getenv("CRG_GIT_SHA", "").strip()
    if git_sha:
        prov["git_sha"] = git_sha
    return prov


def analyzed_crg_to_ir_dict(crg: AnalyzedCrg, *, applied_hier: str | None = None) -> dict[str, Any]:
    """Build complete post-analysis IR dictionary (serialized to human-readable YAML)."""
    cfg = crg.spec.config
    sdc_lineages = _compute_sdc_lineages(crg)
    sdc_clocks = _build_ir_sdc_clocks(crg, sdc_lineages)
    _, sdc_manifest = _portable_view(crg, None)
    spec_sha = compute_spec_sha256(getattr(crg.spec, "source_file", ""))
    prov = _build_provenance(spec_sha, {cfg.crg_id: spec_sha})
    if applied_hier is not None:
        prov["applied_hier"] = applied_hier.strip("/")
        prov["applied_block_hier"] = _block_mount_prefix(cfg, prov["applied_hier"])
    blk_ext_pins = sorted({
        s.source_pin.strip()
        for s in crg.spec.clk_sources
        if s.source_pin.strip() and s.source_pin.strip().upper() != "CRG_PIN" and "/" in s.source_pin
    })
    return {
        "schema_version": cfg.schema_version,
        "ir_kind": "crg_block_ir",
        "provenance": prov,
        "config": {
            "module_name": cfg.module_name,
            "instance_name": cfg.crg_id,
            "crg_role": cfg.crg_role,
            "subsys_name": cfg.subsys_name,
            "hier_instance": cfg.hier_instance,
            "apb_base_addr": cfg.apb_base_addr,
            "apb_base_addr_explicit": cfg.apb_base_addr_explicit,
            "csr_cpuif": cfg.csr_cpuif,
            "apb_addr_width": cfg.apb_addr_width,
            "apb_data_width": cfg.apb_data_width,
            "apb_clk_name": cfg.apb_clk_name,
            "apb_rst_name": cfg.apb_rst_name,
            "por_rst_name": cfg.por_rst_name,
            "default_mux_policy": cfg.default_mux_policy,
            "auto_clk_anchor": cfg.auto_clk_anchor,
            "enable_clk_obs": cfg.enable_clk_obs,
            "enable_clk_en_status": cfg.enable_clk_en_status,
            "enable_rst_status": cfg.enable_rst_status,
            "cdc_constraint_mode": cfg.cdc_constraint_mode,
            "cdc_sync_margin": cfg.cdc_sync_margin,
            "cdc_target_flow": cfg.cdc_target_flow,
            "cdc_default_max_delay": cfg.cdc_default_max_delay,
            "cdc_sync_stages": cfg.cdc_sync_stages,
            "dft_occ_mode": cfg.dft_occ_mode,
            "export_hw_status": cfg.export_hw_status,
            "rst_mask_mode": cfg.rst_mask_mode,
            "asil_level": cfg.asil_level,
        },
        "clk_sources": [
            {
                "name": s.name,
                "src_type": s.src_type,
                "freq_mhz_max": s.freq_mhz_max,
                "duty_cycle": s.duty_cycle,
                "async_group": s.async_group,
                "from_crg": s.from_crg,
                "src_signal": s.src_signal or s.name,
                "ref_clk": s.ref_clk,
                "has_lock": s.has_lock,
                "source_pin": s.source_pin,
            }
            for s in crg.spec.clk_sources
        ],
        **({"external_source_pins": blk_ext_pins} if blk_ext_pins else {}),
        "sdc_clock_inputs": list(sdc_manifest.get("clock_inputs", [])),
        "clk_nodes": [
            {
                "name": cname,
                "channel_name": n.channel_name or n.name,
                "cell_type": n.cell_type,
                "subsystem": n.subsystem,
                "parents": list(n.parents),
                "freq_mhz_max": round(crg.clk_freq_max[cname], 6),
                "async_groups": list(crg.clk_async_groups[cname]),
                "root_sources": list(crg.clk_root_sources[cname]),
                "anchor_inst": crg.clk_anchor_inst.get(cname, ""),
                "anchor_pin": crg.clk_anchor_pin[cname],
                "export_port": n.export_port,
            }
            for cname in crg.clk_topo_order
            for n in [crg.clk_nodes_map[cname]]
        ],
        "rst_nodes": [
            {
                "name": rname,
                "rst_mode": rn.rst_mode,
                "subsystem": rn.subsystem,
                "parents": list(rn.parents),
                "sync_clk": rn.sync_clk,
                "sync_stages": rn.sync_stages,
                "sw_ctrl": rn.sw_ctrl,
                "active_low": rn.active_low,
                "export_port": rn.export_port,
            }
            for rname in crg.rst_topo_order
            for rn in [crg.rst_nodes_map[rname]]
        ],
        "sync_div_groups": [
            {
                "group_name": g.group_name,
                "mode": g.mode,
                "parent_clk": g.parent_clk,
                "members": [m.name for m in g.members],
                "has_dynamic": g.has_dynamic,
            }
            for g in crg.sync_div_groups
        ],
        "cbc_bindings": [
            {
                "rst_node": cb.rst_node,
                "rst_mode": cb.rst_mode,
                "parent_clk": cb.parent_clk,
                "gated_clks": list(cb.gated_clks),
                "cycles": {"pre": cb.pre_cycles, "hold": cb.hold_cycles, "post": cb.post_cycles},
            }
            for cb in crg.cbc_bindings
        ],
        "modes": [
            {
                "name": rm.mode.name,
                "voltage_mv": rm.mode.voltage_mv,
                "description": rm.mode.description,
                "pll_overrides": {k: round(v, 6) for k, v in rm.pll_overrides.items()},
                "mux_locks": {k: {"sel": v[0], "source": v[1]} for k, v in rm.mux_locks.items()},
                "div_overrides": dict(rm.div_overrides),
                "gated_off": list(rm.gated_off),
                "clk_freqs": {k: round(v, 6) for k, v in rm.clk_freqs.items()},
                "channels": list(rm.channel_rows),
            }
            for rm in crg.resolved_modes
        ],
        "top_ports": [
            {
                "name": p.name,
                "direction": p.direction,
                "width": p.width,
                "category": p.category,
                "clock_domain": p.clock_domain,
                "active_polarity": p.active_polarity,
                "origin": p.origin,
                "usage": p.usage,
            }
            for p in collect_top_ports(crg)
        ],
        "sdc_clocks": sdc_clocks,
        "registers": [
            {
                "name": r.name,
                "offset": f"0x{r.offset:04X}",
                "byte_span": r.byte_span,
                "has_set_clr": r.has_set_clr,
                "reset_value": f"0x{r.reset_value:08X}",
                "fields": [
                    {
                        "name": f.field_name,
                        "bits": f"[{f.msb}:{f.lsb}]",
                        "kind": f.kind,
                        "reset_val": f.reset_val,
                        "is_ro": f.is_ro,
                        "singlepulse": f.singlepulse,
                    }
                    for f in r.fields
                ],
            }
            for r in crg.registers
        ],
        "warnings": list(crg.warnings),
    }


def _collect_soc_boundary_ports(soc: StitchedSoc) -> list[dict[str, Any]]:
    """Collect external chip / scope boundary ports across all CRGs (excluding internal stitched links)."""
    stitched_dst_clks = {(lk.dst_crg, lk.dst_signal) for lk in soc.clock_links}
    stitched_dst_rsts = {(lk.dst_crg, lk.dst_signal) for lk in soc.reset_links}
    ext_clk_map = {(ep.dst_crg, ep.dst_signal): ep for ep in soc.external_clk_ins}
    ext_rst_map = {(ep.dst_crg, ep.dst_signal): ep for ep in soc.external_rst_ins}

    boundary: list[dict[str, Any]] = []
    for c in soc.crgs:
        cid = c.spec.config.crg_id
        for p in collect_top_ports(c):
            if p.category == "APB":
                continue
            if p.category == "DFT" and p.name not in {"dft_occ_si", "dft_occ_so"}:
                continue
            if p.category == "CLOCK_IN" and (cid, p.name) in stitched_dst_clks:
                continue
            if p.category == "RESET_IN" and (cid, p.name) in stitched_dst_rsts:
                continue
            ext_note = ""
            if (cid, p.name) in ext_clk_map:
                ep = ext_clk_map[(cid, p.name)]
                src_lbl = f"{ep.from_crg}.{ep.up_sig}" if ep.from_crg else ep.up_sig
                ext_note = f"EXT_CLK boundary <- {src_lbl} ({ep.freq_mhz_max:g} MHz)"
            elif (cid, p.name) in ext_rst_map:
                ep = ext_rst_map[(cid, p.name)]
                src_lbl = f"{ep.from_crg}.{ep.up_sig}" if ep.from_crg else ep.up_sig
                ext_note = f"EXT_RST boundary <- {src_lbl}"
            boundary.append(
                {
                    "crg_id": cid,
                    "port": p.name,
                    "direction": p.direction,
                    "width": p.width,
                    "category": p.category,
                    "clock_domain": p.clock_domain,
                    "active_polarity": p.active_polarity,
                    "origin": ext_note or p.origin,
                    "usage": p.usage,
                }
            )
    return boundary


def stitched_soc_to_ir_dict(soc: StitchedSoc) -> dict[str, Any]:
    """Build full-chip post-stitching IR dictionary (serialized to `soc_full_ir.yaml`)."""
    unique_mods = list(dict.fromkeys(c.spec.config.module_name for c in soc.crgs))
    all_lins: dict[str, dict[str, list[_SdcLineage]]] = {}
    if soc.crgs:
        _generate_full_soc_func_or_mode(soc, lineages_out=all_lins)
        _, soc_sdc_manifest = _portable_view(soc, None)
        soc_sdc_clock_inputs = list(soc_sdc_manifest.get("clock_inputs", []))
    else:
        soc_sdc_clock_inputs = []
    soc_sdc_clocks: list[dict[str, Any]] = []
    for c in soc.crgs:
        cid = c.spec.config.crg_id
        soc_sdc_clocks.extend(_build_ir_sdc_clocks(c, all_lins[cid], crg_instance=cid))

    # Independent subsystem modes are still auditable without a chip mode.
    mode_map = soc.mode_map
    if not mode_map:
        mode_map = {}
        for block in soc.crgs:
            for resolved in block.resolved_modes:
                mode_map.setdefault(resolved.mode.name, {})[block.spec.config.crg_id] = resolved
    entry = soc.crg_by_mod[soc.entry_crg_id].spec.config if soc.crgs else None
    soc_sha, per_crg_sha = compute_soc_provenance(soc.crgs)
    linked = {(link.dst_crg, link.dst_signal) for link in soc.clock_links}
    pins = []
    aliases = []
    for block in soc.crgs:
        cid = block.spec.config.crg_id
        prefix = soc.rel_block_hier_by_crg.get(cid, "").strip("/")
        for src in block.spec.clk_sources:
            sp = src.source_pin.strip()
            if (cid, src.name) in linked or src.src_type == "SCAN" or not sp or sp.upper() == "CRG_PIN":
                continue
            if "/" in sp:
                pins.append({"crg_id": cid, "port": src.name, "pin": f"{prefix}/{sp}" if prefix else sp})
            else:
                aliases.append({"alias": sp, "crg_id": cid, "port": src.name})
    return {
        "entry_crg_id": soc.entry_crg_id,
        "provenance": _build_provenance(soc_sha, per_crg_sha),
        "config": {key: getattr(entry, key) for key in (
            "cdc_constraint_mode", "cdc_target_flow", "cdc_default_max_delay", "cdc_sync_margin")} if entry else {},
        "schema_version": soc.crgs[0].spec.config.schema_version if soc.crgs else "2.0",
        "ir_kind": "soc_full_crg_ir",
        "summary": {
            "crg_instances": len(soc.crgs),
            "unique_rtl_modules": len(unique_mods),
            "total_plls": len(soc.plls),
            "total_clk_nodes": sum(len(c.spec.clk_nodes) for c in soc.crgs),
            "total_rst_nodes": sum(len(c.spec.rst_nodes) for c in soc.crgs),
            "total_cbc_units": sum(len(c.cbc_bindings) for c in soc.crgs),
            "total_mode_profiles": len(soc.mode_items),
            "cross_crg_clocks": len(soc.clock_links),
            "cross_crg_resets": len(soc.reset_links),
        },
        "instances": [
            {
                "instance_name": c.spec.config.crg_id,
                "rtl_module": c.spec.config.module_name,
                "crg_role": c.spec.config.crg_role,
                "subsys_name": c.spec.config.subsys_name,
                "hier_instance": c.spec.config.hier_instance,
                "rel_hier_instance": soc.rel_hier_by_crg.get(c.spec.config.crg_id, c.spec.config.hier_instance),
                "apb_base_addr": c.spec.config.apb_base_addr,
                "apb_base_addr_explicit": c.spec.config.apb_base_addr_explicit,
                "csr_cpuif": c.spec.config.csr_cpuif,
                "apb_addr_width": c.spec.config.apb_addr_width,
                "asil_level": c.spec.config.asil_level,
                "rst_mask_mode": c.spec.config.rst_mask_mode,
                "clk_count": len(c.spec.clk_nodes),
                "rst_count": len(c.spec.rst_nodes),
                "reg_count": len(c.registers),
            }
            for c in soc.crgs
        ],
        "plls": [
            {
                "pll_name": p.pll_name,
                "src_type": p.src_type,
                "owner_crg": p.crg_module,
                "subsys_name": p.subsys_name,
                "ref_clk": p.ref_clk,
                "freq_mhz_max": p.freq_mhz_max,
                "async_group": p.async_group,
                "has_lock": p.has_lock,
            }
            for p in soc.plls
        ],
        "cross_links": [
            {
                "kind": lk.kind,
                "src_crg": lk.src_crg,
                "src_signal": lk.src_signal,
                "dst_crg": lk.dst_crg,
                "dst_signal": lk.dst_signal,
                "freq_mhz_max": round(lk.freq_mhz_max, 6),
                "is_shared_root": lk.is_shared_root,
            }
            for lk in (soc.clock_links + soc.reset_links)
        ],
        "mode_map": {
            pmode: {
                cid: {
                    "mode": rm.mode.name,
                    "voltage_mv": rm.mode.voltage_mv,
                    "inherited": rm.inherited,
                    "pll_overrides": {k: round(v, 6) for k, v in rm.pll_overrides.items()},
                    "div_overrides": dict(rm.div_overrides),
                    "gated_off": list(rm.gated_off),
                    "channel_by_node": {n.name: n.channel_name or n.name for n in soc.crg_by_mod[cid].spec.clk_nodes},
                    "clk_freqs": {k: round(v, 6) for k, v in rm.clk_freqs.items()},
                }
                for cid, rm in rm_by_cid.items()
            }
            for pmode, rm_by_cid in mode_map.items()
        },
        "boundary_ports": _collect_soc_boundary_ports(soc),
        "sdc_clocks": soc_sdc_clocks,
        "sdc_clock_inputs": soc_sdc_clock_inputs,
        **({"external_source_pins": sorted({item["pin"] for item in pins}),
            "external_pin_bindings": pins} if pins else {}),
        **({"external_port_aliases": aliases} if aliases else {}),
        "warnings": list(soc.warnings),
    }


def generate_full_soc_overview_md(soc: StitchedSoc, *, legacy_sdc=False) -> str:
    tot_clks = sum(len(c.spec.clk_nodes) for c in soc.crgs)
    tot_rsts = sum(len(c.spec.rst_nodes) for c in soc.crgs)
    tot_cbcs = sum(len(c.cbc_bindings) for c in soc.crgs)
    tot_modes = len(soc.mode_items)

    ov_dir_name = f"{soc.scope_name}_overview" if soc.is_partial else "soc_overview"
    rdl_name = f"{soc.scope_name}_crg_top.rdl" if soc.is_partial else "soc_crg_top.rdl"
    ir_name = f"{soc.scope_name}_ir.yaml"
    title = f"# {soc.scope_name} Partial-Scope CRG Architecture Overview" if soc.is_partial else "# Full-Chip SoC CRG Unified Architecture Overview"
    lines: list[str] = [
        title,
        "",
        "> Aggregated automatically from CRG specs (PeakRDL SET/CLR + 4-Mode CBC + Operating Modes).",
        "",
        f"Load ../sdc/{soc.scope_name}_func.sdc or ../sdc/{soc.scope_name}_mode_<mode>.sdc." if legacy_sdc else
        f"Use `../sdc/{soc.scope_name}.sdc` for standalone timing or set `CRG_SDC_HIER` (or scalar `CRG_HIER`) and boundary clock mappings before integration. Legacy generation emits separate mode files.",
        "",
        "## Executive Summary",
        "",
        f"- **CRG Instances**: {len(soc.crgs)} ({len(dict.fromkeys(c.spec.config.module_name for c in soc.crgs))} unique RTL module(s): {', '.join(c.spec.config.crg_id for c in soc.crgs)})",
        f"- **Aggregated SystemRDL**: `{ov_dir_name}/csr/{rdl_name}` | **Machine-Readable IR**: `{ov_dir_name}/docs/{ir_name}`",
        f"- **Total PLLs (Top + Subsystem Local PLLs)**: {len(soc.plls)}",
        f"- **Total Clock Nodes**: {tot_clks} | **Total Reset Nodes**: {tot_rsts}",
        f"- **Total CBC Units**: {tot_cbcs} | **Total Operating Mode Profiles**: {tot_modes}",
        f"- **Cross-Subsystem Links**: {len(soc.clock_links)} clocks, {len(soc.reset_links)} resets",
        "",
    ]
    show_asil = any(c.spec.config.asil_level != "QM" for c in soc.crgs)
    asil_hdr = " ASIL |" if show_asil else ""
    asil_sep = " :---: |" if show_asil else ""
    lines.extend(
        [
            "## 1. CRG Instance Matrix",
            "",
            f"| Instance ID | RTL Module | Role | Subsystem |{asil_hdr} Hier Instance | APB Base Addr | Clks | Rsts | Local PLLs | CBCs | Modes | RDL File |",
            f"| :--- | :--- | :---: | :--- |{asil_sep} :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for c in soc.crgs:
        cfg = c.spec.config
        lplls = sum(1 for s in c.spec.clk_sources if s.src_type == "LOCAL_PLL")
        asil_col = f" `{cfg.asil_level}` |" if show_asil else ""
        lines.append(
            f"| `{cfg.crg_id}` | `{cfg.module_name}` | {cfg.crg_role} | {cfg.subsys_name} |{asil_col} `{cfg.hier_instance}` | "
            f"`{cfg.apb_base_addr}` | {len(c.spec.clk_nodes)} | {len(c.spec.rst_nodes)} | "
            f"{lplls} | {len(c.cbc_bindings)} | {len(c.resolved_modes)} | `{cfg.module_name}_csr.rdl` |"
        )

    lines.extend(
        [
            "",
            "## 2. Full-Chip PLL Inventory (with Lock-Gating Status)",
            "",
            "| PLL Name | Type | Owner CRG | Subsystem | Ref Clock | Lock Gate | Max (MHz) | Description |",
            "| :--- | :---: | :--- | :--- | :--- | :---: | ---: | :--- |",
        ]
    )
    for pll in soc.plls:
        lines.append(
            f"| `{pll.pll_name}` | **{pll.src_type}** | `{pll.crg_module}` | {pll.subsys_name} | "
            f"`{pll.ref_clk}` | {'YES' if pll.has_lock else 'NO'} | {pll.freq_mhz_max:g} | {pll.description} |"
        )

    if soc.mode_map or soc.mode_items:
        lines.extend(
            [
                "",
                "## 3. Full-Chip Operating Modes (DVFS / Voltage Corners)",
            ]
        )
    if soc.mode_map:
        crg_ids = [c.spec.config.crg_id for c in soc.crgs]
        lines.extend(
            [
                "",
                "### Cross-Hierarchy Mode Mapping (`Sub Modes`)",
                "",
                "| Top Mode | " + " | ".join(f"`{cid}`" for cid in crg_ids) + " |",
                "| :--- | " + " | ".join(":---" for _ in crg_ids) + " |",
            ]
        )
        for pmode, rm_by_cid in soc.mode_map.items():
            cells = []
            for cid in crg_ids:
                rm = rm_by_cid.get(cid)
                if rm is None:
                    cells.append("nominal")
                elif rm.inherited:
                    cells.append(f"{rm.mode.name} ({rm.mode.voltage_mv}mV, *inherited*)")
                else:
                    cells.append(f"**{rm.mode.name}** ({rm.mode.voltage_mv}mV)")
            lines.append(f"| `{pmode}` | " + " | ".join(cells) + " |")

    if soc.mode_map:
        lines.extend(
            [
                "",
                "### Stitched Per-CRG Mode Frequencies (Post Cross-CRG Re-Solve)",
                "",
                "| Top Mode | Owner CRG | Subsystem | Mode | Voltage (mV) | PLL Targets | Final Channel Frequencies |",
                "| :--- | :--- | :--- | :--- | ---: | :--- | :--- |",
            ]
        )
        for pmode, rm_by_cid in soc.mode_map.items():
            for c in soc.crgs:
                cid = c.spec.config.crg_id
                rm = rm_by_cid.get(cid)
                if rm is None:
                    continue
                pll_s = (
                    ", ".join(f"`{p}`={f:g}MHz" for p, f in rm.pll_overrides.items())
                    if rm.pll_overrides
                    else "nominal"
                )
                ch_s = ", ".join(
                    f"`{r['channel']}`={'OFF' if r.get('off') else str(round(float(r['freq_mhz']), 2)).rstrip('0').rstrip('.') + 'MHz'}"
                    for r in rm.channel_rows
                    if r.get("explicit") or r.get("off") or rm.inherited
                ) or "default"
                mode_lbl = f"{rm.mode.name} (*inherited*)" if rm.inherited else f"**{rm.mode.name}**"
                lines.append(
                    f"| `{pmode}` | `{cid}` | {c.spec.config.subsys_name} | {mode_lbl} | "
                    f"{rm.mode.voltage_mv} | {pll_s} | {ch_s} |"
                )

    if soc.mode_items:
        lines.extend(
            [
                "",
                "### Per-CRG Mode Profiles",
                "",
                "| Owner CRG | Subsystem | Mode | Voltage (mV) | PLL Targets | Key Channel Frequencies |",
                "| :--- | :--- | :--- | ---: | :--- | :--- |",
            ]
        )
        for mod, sub, rm in soc.mode_items:
            pll_s = (
                ", ".join(f"`{p}`={f:g}MHz" for p, f in rm.pll_overrides.items())
                if rm.pll_overrides
                else "nominal"
            )
            ch_s = ", ".join(
                f"`{r['channel']}`={'OFF' if r.get('off') else str(round(float(r['freq_mhz']), 2)).rstrip('0').rstrip('.') + 'MHz'}"
                for r in rm.channel_rows
                if r.get("explicit") or r.get("off")
            ) or "default"
            lines.append(
                f"| `{mod}` | {sub} | **{rm.mode.name}** | {rm.mode.voltage_mv} | {pll_s} | {ch_s} |"
            )

    lines.extend(
        [
            "",
            "## 4. Cross-Subsystem Clock & Reset Interfaces",
            "",
            "| Kind | Provider CRG | Consumer CRG (Subsystem) | Signal | Propagated Freq (Max MHz) |",
            "| :---: | :--- | :--- | :--- | :--- |",
        ]
    )
    for lk in soc.clock_links:
        sig_s = f"`{lk.src_signal}` -> `{lk.dst_signal}`" if lk.src_signal != lk.dst_signal else f"`{lk.src_signal}`"
        lines.append(
            f"| CLOCK | `{lk.src_crg}` | `{lk.dst_crg}` ({lk.dst_subsys}) | {sig_s} | "
            f"{lk.freq_mhz_max:g} MHz |"
        )
    for lk in soc.reset_links:
        sig_s = f"`{lk.src_signal}` -> `{lk.dst_signal}`" if lk.src_signal != lk.dst_signal else f"`{lk.src_signal}`"
        lines.append(f"| RESET | `{lk.src_crg}` | `{lk.dst_crg}` ({lk.dst_subsys}) | {sig_s} | - |")

    lines.extend(
        [
            "",
            "## 5. Full-Chip CBC Inventory (Async & Sync-ClkOn Modes)",
            "",
            "| Owner CRG | Subsystem | Reset Node | CBC Mode | Gated Clock | FSM Parent | PRE/HOLD/POST |",
            "| :--- | :--- | :--- | :---: | :--- | :--- | :---: |",
        ]
    )
    for c in soc.crgs:
        for cb in c.cbc_bindings:
            clk_lbl = ", ".join(
                c.clk_nodes_map[ck].channel_name if ck in c.clk_nodes_map and c.clk_nodes_map[ck].channel_name else ck
                for ck in cb.gated_clks
            )
            lines.append(
                f"| `{c.spec.config.crg_id}` | {c.spec.config.subsys_name} | `{cb.rst_node}` | "
                f"**{cb.rst_mode}** | `{clk_lbl}` | `{cb.parent_clk}` | "
                f"{cb.pre_cycles}/{cb.hold_cycles}/{cb.post_cycles} |"
            )

    # 6. Top-Level SoC Boundary & Integration Interfaces
    boundary_ports = _collect_soc_boundary_ports(soc)
    lines.extend(
        [
            "",
            "## 6. Top-Level SoC Boundary & Integration Interfaces",
            "",
            "### 6.1 External Chip / Scope Boundary Ports",
            "",
            "| CRG Instance | Port | Dir | Category | Domain / Polarity | Origin / Boundary | Usage |",
            "| :--- | :--- | :---: | :---: | :--- | :--- | :--- |",
        ]
    )
    for bp in boundary_ports:
        dir_lbl = "IN" if bp["direction"] == "input" else "OUT"
        lines.append(
            f"| `{bp['crg_id']}` | `{bp['port']}` | {dir_lbl} | {bp['category']} | "
            f"`{bp['clock_domain']}` / {bp['active_polarity']} | {bp['origin']} | {bp['usage']} |"
        )

    internal_occ_crgs = [
        c.spec.config.crg_id
        for c in soc.crgs
        if c.spec.config.dft_occ_mode == "INTERNAL" and any(n.cell_type == "OCC" for n in c.spec.clk_nodes)
    ]
    occ_chain_lines = (
        [
            f"- **Internal OCC Shift Chain (`dft_occ_si -> dft_occ_so`)**: Instances with `dft_occ_mode=INTERNAL` ({', '.join(f'`{cid}`' for cid in internal_occ_crgs)}) expose `dft_occ_si` / `dft_occ_so`; daisy-chain `dft_occ_so` -> next `dft_occ_si` across instances (tie `dft_occ_si` to `1'b1` when unused).",
        ]
        if internal_occ_crgs
        else []
    )
    lines.extend(
        [
            "",
            "### 6.2 Shared DFT & Per-Instance APB Bus Integration",
            "",
            f"- **Chip-Level DFT Broadcast**: Connect chip-level DFT controller pins ("
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_scan_mode}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_atpg_mode}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_atspeed_mode}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_scan_en}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_cg_en}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_occ_bypass}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_pll_bypass}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_rst_bypass}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_rst_n}`, "
            f"`{soc.crg_by_mod[soc.entry_crg_id].spec.config.dft_scan_clk}`) "
            "in parallel to every CRG instance below.",
            *occ_chain_lines,
            f"- **CSR Slave Address Decoding**: Each CRG exposes a dedicated slave window (`s_apb_*` for APB3/APB4 or `s_axil_*` for AXI4-Lite) sized to `2^apb_addr_width` bytes; unmapped upper offsets return `pslverr=1` / `SLVERR`. Global base addresses may be managed here or delegated to an upper-level `soc_csr_gen` Map sheet (`{soc.scope_name}_crg_top.xlsx`).",
            "",
            "| CRG Instance | RTL Module | Hier Instance | CSR Bus | Base Addr | End Addr | Addr Width | CSR Clock / Reset |",
            "| :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- |",
        ]
    )
    for c in soc.crgs:
        cfg = c.spec.config
        base_int = int(cfg.apb_base_addr.replace("_", ""), 0)
        end_int = base_int + (1 << cfg.apb_addr_width) - 1
        base_tag = f"`0x{base_int:08X}`" if cfg.apb_base_addr_explicit else f"`0x{base_int:08X}` *(SoC-managed)*"
        lines.append(
            f"| `{cfg.crg_id}` | `{cfg.module_name}` | `{cfg.hier_instance}` | "
            f"`{cfg.csr_cpuif}` | {base_tag} | `0x{end_int:08X}` | {cfg.apb_addr_width}b | "
            f"`{cfg.apb_clk_name}` / `{cfg.apb_rst_name}` |"
        )

    lines.extend(
        [
            "",
            "### 6.3 Inter-CRG Internal Harness Checklist",
            "",
            "| Kind | Provider (`CRG.Port`) | Consumer (`CRG.Port`) | Alias / Port Map | Notes |",
            "| :---: | :--- | :--- | :--- | :--- |",
        ]
    )
    for lk in soc.clock_links:
        alias = f"`{lk.src_signal}` -> `{lk.dst_signal}`" if lk.src_signal != lk.dst_signal else "direct"
        prov_lbl = (
            f"chip-top `{lk.src_signal}` (shared with `{lk.src_crg}`)"
            if lk.is_shared_root
            else f"`{lk.src_crg}.{lk.src_signal}`"
        )
        note = "shared root broadcast input (NOT a CRG output)" if lk.is_shared_root else f"max {lk.freq_mhz_max:g} MHz"
        lines.append(
            f"| CLOCK | {prov_lbl} | `{lk.dst_crg}.{lk.dst_signal}` | {alias} | {note} |"
        )
    for lk in soc.reset_links:
        alias = f"`{lk.src_signal}` -> `{lk.dst_signal}`" if lk.src_signal != lk.dst_signal else "direct"
        prov_lbl = (
            f"chip-top `{lk.src_signal}` (shared with `{lk.src_crg}`)"
            if lk.is_shared_root
            else f"`{lk.src_crg}.{lk.src_signal}`"
        )
        note = "shared root broadcast reset (NOT a CRG output)" if lk.is_shared_root else "propagated reset"
        lines.append(
            f"| RESET | {prov_lbl} | `{lk.dst_crg}.{lk.dst_signal}` | {alias} | {note} |"
        )

    if soc.warnings:
        lines.extend(["", "## 7. Cross-CRG DRC Warnings", ""])
        for w in soc.warnings:
            lines.append(f"- ⚠️ {w}")

    lines.append("")
    return "\n".join(lines)


def write_docs_files(
    crg: AnalyzedCrg,
    out_dir: Path,
    *,
    legacy_sdc=False,
    applied_hier: str | None = None,
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    mod = crg.spec.config.module_name

    p_md = out_dir / f"{mod}_spec.md"
    p_md.write_text(generate_markdown_report(crg, legacy_sdc=legacy_sdc), encoding="utf-8")

    p_ir = out_dir / f"{mod}_ir.yaml"
    ir_header = (
        f"Post-Analysis CRG Intermediate Representation (IR YAML v{crg.spec.config.schema_version})\n"
        f"Module: {mod} | Instance: {crg.spec.config.crg_id} | Role: {crg.spec.config.crg_role}/{crg.spec.config.subsys_name}\n"
        "AUTO-GENERATED BY soc_crg TOOLCHAIN — Machine-readable & human-reviewable truth for DV / FW / BE."
    )
    p_ir.write_text(
        dump_yaml(analyzed_crg_to_ir_dict(crg, applied_hier=applied_hier), header_comment=ir_header),
        encoding="utf-8",
    )
    return [p_md, p_ir]


def write_full_soc_overview(soc: StitchedSoc, out_dir: Path, *, legacy_sdc=False) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    pfx = soc.scope_name
    p_md = out_dir / f"{pfx}_overview.md"
    p_md.write_text(generate_full_soc_overview_md(soc, legacy_sdc=legacy_sdc), encoding="utf-8")

    p_ir = out_dir / f"{pfx}_ir.yaml"
    ir_header = (
        f"Stitched SoC CRG Intermediate Representation (IR YAML | scope={pfx})\n"
        f"Instances: {len(soc.crgs)} | Cross-CRG Clocks: {len(soc.clock_links)} | Cross-CRG Resets: {len(soc.reset_links)}\n"
        "AUTO-GENERATED BY soc_crg TOOLCHAIN — Machine-readable & human-reviewable CRG truth."
    )
    p_ir.write_text(dump_yaml(stitched_soc_to_ir_dict(soc), header_comment=ir_header), encoding="utf-8")
    return [p_md, p_ir]
