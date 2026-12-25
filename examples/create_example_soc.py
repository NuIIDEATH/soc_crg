#!/usr/bin/env python3
"""Generate 4 Clean English 3-Sheet Hierarchical SoC CRG Excel & YAML Specs:
  - Sheet 1: `1_Overview`   ([CONFIG], [SUB_CRGS], [CLK_SOURCES] 10-col w/ Source Pin, [RST_SOURCES], [MODES], [CLOCK_GROUPS])
  - Sheet 2: `2_Clock_Tree` (Div Type + Div Ratio + Auto-NA + Default Freq + 8 Live Mode cols)
  - Sheet 3: `3_Reset_Tree` (1 row = 1 Reset node w/ Auto-NA)
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "tools"))

from crg_tool.excel_template import write_crg_excel
from crg_tool.schema import SubCrgMount, export_spec_to_xlsx, load_crg_spec, spec_to_yaml


def build_top_crg_xlsx(out_path: Path) -> None:
    write_crg_excel(
        out_path,
        config_rows=[
            ["module_name", "top_crg", "Top-level CRG RTL module name"],
            ["crg_role", "TOP", "Chip-level root CRG"],
            ["subsys_name", "TOP", "Owner subsystem"],
            ["hier_instance", "u_top_crg", "Full-chip RTL instance path"],
            ["apb_base_addr", "0x4000_0000", "APB CSR base address"],
            ["apb_clk_name", "clk_apb_sys", "APB CSR clock (default-ON)"],
            ["apb_rst_name", "rst_apb_sys_n", "APB CSR reset"],
            ["por_rst_name", "por_rst_n", "Chip power-on reset"],
            ["occ_capture_pulses", 2, "At-Speed OCC capture pulses"],
            ["cbc_pre_cycles", 2, "CBC pre-reset clock-off guard cycles"],
            ["cbc_hold_cycles", 4, "CBC reset hold cycles"],
            ["cbc_post_cycles", 2, "CBC post-release clock-off guard cycles"],
            ["enable_clk_obs", "Y", "Enable clk_obs_out debug output"],
            ["default_mux_policy", "LOCK_MAX", "Default MUX policy for unspecified MUXes"],
        ],
        clk_source_rows=[
            ["osc_32k", "OSC", 0.032768, 50, "dom_rtc", "", "", "", "", "32.768 kHz RTC crystal"],
            ["osc_24m", "OSC", 24.0, 50, "dom_osc24m", "", "", "", "", "24 MHz reference crystal"],
            ["pll_sys", "PLL", 1200.0, 50, "dom_pll_sys", "", "osc_24m", "Y", "", "1.2 GHz system PLL"],
            ["pll_ddr", "PLL", 1600.0, 50, "dom_pll_ddr", "", "osc_24m", "Y", "", "1.6 GHz LPDDR5 PLL"],
            ["dft_scan_clk", "SCAN", 50.0, 50, "dom_scan", "", "", "", "", "50 MHz ATE scan shift clock"],
        ],
        rst_source_rows=[
            ["por_rst_n", "POR", "Y", "", "Power-on reset (active-low)"],
            ["ext_pad_rst_n", "EXT", "Y", "", "External reset pin (active-low)"],
            ["wdt_rst_req", "WDT", "N", "", "Watchdog reset request (active-high)"],
            ["dbg_sys_rst_req", "DBG", "N", "", "JTAG debug reset request (active-high)"],
            ["sw_glb_rst_n", "SW_GLB", "Y", "", "PMU global warm reset (active-low)"],
        ],
        clk_rows=[
            # Subsys, Name, Sources, MUX, MUXPolicy, DivType, DivRatio, SyncGrp, Gate, OCC, Exp, RegOff, AsyncGrp, Desc
            ["AON", "osc_24m_buf", "osc_24m", "NONE", "", "NONE", "", "", "NONE", "N", "Y", "", "", "Buffered 24 MHz reference clock"],
            ["AON", "clk_aon_ref", "osc_24m_buf,osc_32k", "GF_MUX", "EXPAND", "NONE", "", "", "NONE", "N", "Y", "", "", "Always-on low-power reference clock"],
            ["AON", "clk_rtc", "osc_32k", "NONE", "", "NONE", "", "", "NONE", "N", "Y", "", "", "RTC counter clock"],
            ["AON", "clk_pmu", "clk_aon_ref", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "PMU controller clock"],
            ["AON", "clk_wdt", "clk_aon_ref", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "Watchdog timer clock"],
            ["SYS", "clk_sys_root", "osc_24m_buf,pll_sys", "GF_MUX", "pll_sys", "NONE", "", "", "NONE", "N", "Y", "", "", "1.2 GHz system backbone root"],
            ["SYS", "clk_sys_div2", "clk_sys_root", "NONE", "", "INT", "2", "", "NONE", "N", "Y", "", "", "600 MHz system backbone (/2)"],
            ["SYS", "clk_sys_div4", "clk_sys_root", "NONE", "", "INT", "4", "", "NONE", "N", "Y", "", "", "300 MHz system backbone (/4)"],
            ["SYS", "clk_apb_sys", "clk_sys_div4", "NONE", "", "INT", "3", "", "NONE", "N", "Y", "", "", "100 MHz top APB CSR clock"],
            ["BUS", "clk_axi_fab", "clk_sys_root", "NONE", "", "SYNC_ICG", "2-4 2", "sys_fab", "SW_ON_HW", "Y", "Y", "", "", "600 MHz phase-aligned AXI fabric"],
            ["BUS", "clk_ahb_fab", "clk_sys_root", "NONE", "", "SYNC_ICG", "4-8 4", "sys_fab", "SW_ON", "Y", "Y", "", "", "300 MHz phase-aligned AHB fabric"],
            ["BUS", "clk_apb_fab", "clk_sys_root", "NONE", "", "SYNC_ICG", "8-16 8", "sys_fab", "FIXED_ON", "Y", "Y", "", "", "150 MHz phase-aligned APB fabric"],
            ["BUS", "clk_dmac", "clk_sys_div2", "NONE", "", "NONE", "", "", "SW_OFF_HW", "Y", "Y", "", "", "System DMA engine clock"],
            ["BUS", "clk_sram_sys", "clk_sys_div2", "NONE", "", "NONE", "", "", "SW_ON_HW", "Y", "Y", "", "", "Shared on-chip SRAM clock"],
            ["DDR", "clk_ddr_root", "osc_24m_buf,pll_ddr", "GF_MUX", "pll_ddr", "NONE", "", "", "NONE", "N", "N", "", "", "1.6 GHz LPDDR5 root mux"],
            ["DDR", "clk_ddr_phy", "clk_ddr_root", "NONE", "", "NONE", "", "", "SW_ON", "Y", "Y", "", "", "1.6 GHz LPDDR5 PHY clock"],
            ["DDR", "clk_ddr_ctrl", "clk_ddr_root", "NONE", "", "INT", "2-4 2", "", "SW_ON", "Y", "Y", "", "", "800 MHz LPDDR5 controller clock"],
            ["DDR", "clk_ddr_apb", "clk_apb_sys", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "100 MHz DDR APB config clock"],
        ],
        rst_rows=[
            ["AON", "rst_aon_cold_n", "por_rst_n", "clk_aon_ref", 3, "SYNC", "", "NONE", "", "Y", "AON cold reset (POR only)"],
            ["AON", "rst_rtc_n", "por_rst_n", "clk_rtc", 2, "SYNC", "", "NONE", "", "Y", "RTC cold reset"],
            ["AON", "rst_pmu_n", "rst_aon_cold_n,ext_pad_rst_n", "clk_pmu", 2, "SYNC", "", "NONE", "", "Y", "PMU functional reset"],
            ["AON", "rst_wdt_n", "rst_aon_cold_n,ext_pad_rst_n", "clk_wdt", 2, "CBC_ASYNC", "", "SW_REL", "", "Y", "Watchdog timer reset"],
            ["SYS", "rst_sys_warm_n", "por_rst_n,ext_pad_rst_n,wdt_rst_req,dbg_sys_rst_req,sw_glb_rst_n", "ASYNC", "", "ASYNC_PASS", "", "NONE", "", "Y", "Global warm reset to subsystems"],
            ["SYS", "rst_apb_sys_n", "rst_sys_warm_n", "clk_apb_sys", 3, "SYNC", "", "NONE", "", "Y", "Top APB CSR reset"],
            ["BUS", "rst_axi_fab_n", "rst_sys_warm_n", "clk_axi_fab", 3, "SYNC", "", "NONE", "", "Y", "Main AXI fabric reset"],
            ["BUS", "rst_dmac_n", "rst_axi_fab_n", "clk_dmac", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "System DMAC reset"],
            ["BUS", "rst_sram_sys_n", "rst_axi_fab_n", "clk_sram_sys", 2, "SYNC", "", "SW_REL", "", "Y", "System SRAM reset"],
            ["DDR", "rst_ddr_phy_n", "rst_sys_warm_n", "clk_ddr_phy", 3, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "LPDDR5 PHY reset"],
            ["DDR", "rst_ddr_ctrl_n", "rst_sys_warm_n", "clk_ddr_ctrl", 3, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "LPDDR5 controller reset"],
            ["DDR", "rst_ddr_apb_n", "rst_sys_warm_n", "clk_ddr_apb", 2, "SYNC", "", "SW_REL", "", "Y", "DDR APB config reset"],
        ],
    )


def build_cpu_subsys_xlsx(out_path: Path) -> None:
    write_crg_excel(
        out_path,
        config_rows=[
            ["module_name", "cpu_subsys_crg", "CPU subsystem CRG module name"],
            ["crg_role", "SUBSYS", "Subsystem CRG"],
            ["subsys_name", "CPU", "CPU cluster subsystem"],
            ["hier_instance", "u_cpu_sub/u_cpu_crg", "Full-chip RTL instance path"],
            ["apb_base_addr", "0x4001_0000", "APB CSR base address"],
            ["apb_clk_name", "clk_cpu_apb", "Local APB CSR clock (default-ON)"],
            ["apb_rst_name", "rst_cpu_apb_n", "CPU APB CSR reset"],
            ["por_rst_name", "por_rst_n", "Chip power-on reset"],
            ["occ_capture_pulses", 2, "At-Speed OCC capture pulses"],
            ["cbc_pre_cycles", 4, "CPU CBC pre-reset guard cycles"],
            ["cbc_hold_cycles", 8, "CPU CBC reset hold cycles"],
            ["cbc_post_cycles", 4, "CPU CBC post-release guard cycles"],
            ["enable_clk_obs", "N", "Clock observation disabled"],
            ["default_mux_policy", "LOCK_MAX", "Default MUX policy for unspecified MUXes"],
        ],
        clk_source_rows=[
            ["osc_24m_buf", "TOP_IN", 24.0, 50, "dom_osc24m", "top_crg", "", "", "", "24 MHz reference from top_crg"],
            ["clk_sys_root", "TOP_IN", 1200.0, 50, "dom_pll_sys", "top_crg", "", "", "", "1.2 GHz fallback clock from top_crg"],
            ["clk_sys_div4", "TOP_IN", 300.0, 50, "dom_pll_sys", "top_crg", "", "", "", "300 MHz debug/APB root from top_crg"],
            ["pll_cpu", "LOCAL_PLL", 2000.0, 50, "dom_pll_cpu", "", "osc_24m_buf", "Y", "", "2.0 GHz local CPU PLL"],
            ["dft_scan_clk", "SCAN", 50.0, 50, "dom_scan", "", "", "", "", "50 MHz ATE scan shift clock"],
        ],
        rst_source_rows=[
            ["por_rst_n", "TOP_IN", "Y", "top_crg", "Power-on reset from top_crg"],
            ["rst_sys_warm_n", "TOP_IN", "Y", "top_crg", "Global warm reset from top_crg"],
        ],
        mode_rows=[
            ["LP", 650, "", "Low-power retention / idle corner"],
            ["MID", 750, "", "Mid-performance fallback corner (sys PLL)"],
            ["NOM", 820, "", "Nominal corner (local CPU PLL tuned to 1.6 GHz)"],
            ["TURBO", 920, "", "Peak turbo corner (local CPU PLL at 2.0 GHz)"],
        ],
        clk_rows=[
            ["CPU", "clk_cpu_apb", "clk_sys_div4", "NONE", "", "INT", "3", "", "NONE", "N", "Y", "", "", "100 MHz CPU APB CSR clock", "", "", "", ""],
            ["CPU", "clk_cpu_bus", "osc_24m_buf,pll_cpu,clk_sys_root", "GF_MUX", "pll_cpu,clk_sys_root", "INT", "1-8 1", "", "NONE", "N", "N", "0x0040", "", "CPU cluster DVFS root clock (pinned 0x0040)", "24 MHz (osc_24m_buf/1)", "600 MHz (clk_sys_root/2)", "1600 MHz (pll_cpu/1)", "2000 MHz (pll_cpu/1)"],
            ["CPU", "clk_cpu_core_occ", "clk_cpu_bus", "NONE", "", "NONE", "", "", "NONE", "Y", "N", "", "", "Shared OCC root for CPU cores 0..3", "", "", "", ""],
            ["CPU", "clk_cpu_core0", "clk_cpu_core_occ", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "CPU Core 0 clock", "", "", "", ""],
            ["CPU", "clk_cpu_core1", "clk_cpu_core_occ", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "CPU Core 1 clock", "", "", "", ""],
            ["CPU", "clk_cpu_core2", "clk_cpu_core_occ", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "CPU Core 2 clock (boot gated)", "OFF", "", "", ""],
            ["CPU", "clk_cpu_core3", "clk_cpu_core_occ", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "CPU Core 3 clock (boot gated)", "OFF", "", "", ""],
            ["CPU", "clk_cpu_l2", "clk_cpu_bus", "NONE", "", "SYNC_50DUTY", "2-4 2", "cpu_fab", "SW_ON", "Y", "Y", "", "", "1 GHz max CPU L2 cache clock", "12 MHz (clk_cpu_bus/2)", "300 MHz (clk_cpu_bus/2)", "800 MHz (clk_cpu_bus/2)", "1000 MHz (clk_cpu_bus/2)"],
            ["CPU", "clk_cpu_ace", "clk_cpu_bus", "NONE", "", "SYNC_50DUTY", "4-8 4", "cpu_fab", "SW_ON_HW", "Y", "Y", "", "", "500 MHz max ACE coherency bus clock", "6 MHz (clk_cpu_bus/4)", "150 MHz (clk_cpu_bus/4)", "400 MHz (clk_cpu_bus/4)", "500 MHz (clk_cpu_bus/4)"],
            ["CPU", "clk_cpu_dbg", "clk_sys_div4", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "300 MHz CoreSight debug clock", "", "", "", ""],
            ["CPU", "aclken_cpu_dbg", "clk_sys_div4", "NONE", "", "CLKEN", "3", "", "SW_ON", "N", "Y", "", "", "CoreSight 100 MHz sync clock-enable (/3)", "", "", "", ""],
        ],
        rst_rows=[
            ["CPU", "rst_cpu_apb_n", "rst_sys_warm_n", "clk_cpu_apb", 2, "SYNC", "", "NONE", "", "Y", "CPU APB CSR reset"],
            ["CPU", "rst_cpu_cluster_n", "rst_sys_warm_n", "clk_cpu_bus", 3, "SYNC", "", "SW_REL", "", "Y", "CPU cluster warm reset"],
            ["CPU", "rst_cpu_por_n", "por_rst_n", "clk_cpu_bus", 3, "SYNC", "", "NONE", "", "Y", "CPU cluster cold POR reset"],
            ["CPU", "rst_cpu_core0_n", "rst_cpu_cluster_n", "clk_cpu_core0", 2, "CBC_ASYNC", "", "SW_REL", "", "Y", "CPU Core 0 reset"],
            ["CPU", "rst_cpu_core1_n", "rst_cpu_cluster_n", "clk_cpu_core1", 2, "CBC_ASYNC", "", "SW_REL", "", "Y", "CPU Core 1 reset"],
            ["CPU", "rst_cpu_core2_n", "rst_cpu_cluster_n", "clk_cpu_core2", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "CPU Core 2 reset (boot held)"],
            ["CPU", "rst_cpu_core3_n", "rst_cpu_cluster_n", "clk_cpu_core3", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "CPU Core 3 reset (boot held)"],
            ["CPU", "rst_cpu_l2_n", "rst_cpu_cluster_n", "clk_cpu_l2", 2, "SYNC", "", "SW_REL", "", "Y", "CPU L2 cache reset"],
            ["CPU", "rst_cpu_dbg_n", "por_rst_n", "clk_cpu_dbg", 2, "SYNC", "", "SW_REL", "", "Y", "CoreSight debug cold reset"],
        ],
    )


def build_npu_subsys_xlsx(out_path: Path) -> None:
    write_crg_excel(
        out_path,
        config_rows=[
            ["module_name", "npu_subsys_crg", "NPU subsystem CRG module name"],
            ["crg_role", "SUBSYS", "Subsystem CRG"],
            ["subsys_name", "NPU", "NPU AI accelerator subsystem"],
            ["hier_instance", "u_npu_sub/u_npu_crg", "Full-chip RTL instance path"],
            ["apb_base_addr", "0x4002_0000", "APB CSR base address"],
            ["apb_clk_name", "clk_npu_apb", "Local APB CSR clock (default-ON)"],
            ["apb_rst_name", "rst_npu_apb_n", "NPU APB CSR reset"],
            ["por_rst_name", "por_rst_n", "Chip power-on reset"],
            ["occ_capture_pulses", 2, "At-Speed OCC capture pulses"],
            ["cbc_pre_cycles", 2, "NPU CBC pre-reset guard cycles"],
            ["cbc_hold_cycles", 6, "NPU sync-reset hold cycles"],
            ["cbc_post_cycles", 2, "NPU CBC post-release guard cycles"],
            ["enable_clk_obs", "Y", "Enable clk_obs_out debug output"],
            ["default_mux_policy", "LOCK_MAX", "Default MUX policy for unspecified MUXes"],
        ],
        clk_source_rows=[
            ["osc_24m_buf", "TOP_IN", 24.0, 50, "dom_osc24m", "top_crg", "", "", "", "24 MHz reference from top_crg"],
            ["clk_sys_div2", "TOP_IN", 600.0, 50, "dom_pll_sys", "top_crg", "", "", "", "600 MHz DMA/APB root from top_crg"],
            ["pll_npu", "LOCAL_PLL", 1000.0, 50, "dom_pll_npu", "", "osc_24m_buf", "Y", "", "1.0 GHz local NPU PLL"],
            ["dft_scan_clk", "SCAN", 50.0, 50, "dom_scan", "", "", "", "", "50 MHz ATE scan shift clock"],
        ],
        rst_source_rows=[
            ["por_rst_n", "TOP_IN", "Y", "top_crg", "Power-on reset from top_crg"],
            ["rst_sys_warm_n", "TOP_IN", "Y", "top_crg", "Global warm reset from top_crg"],
        ],
        mode_rows=[
            ["LP", 650, "", "Low-power idle corner"],
            ["MID", 720, "", "Mid-performance corner (sys PLL fallback)"],
            ["NOM", 800, "", "Nominal AI corner (local NPU PLL tuned to 800 MHz)"],
            ["TURBO", 900, "", "Peak AI turbo corner (local NPU PLL at 1.0 GHz)"],
        ],
        clk_rows=[
            ["NPU", "clk_npu_apb", "clk_sys_div2", "NONE", "", "INT", "6", "", "NONE", "N", "Y", "", "", "100 MHz NPU APB CSR clock", "", "", "", ""],
            ["NPU", "clk_npu_bus", "osc_24m_buf,pll_npu,clk_sys_div2", "GF_MUX", "pll_npu,clk_sys_div2", "INT", "1-8 1", "", "NONE", "Y", "N", "", "", "1 GHz max NPU DVFS backbone", "24 MHz (osc_24m_buf/1)", "300 MHz (clk_sys_div2/2)", "800 MHz (pll_npu/1)", "1000 MHz (pll_npu/1)"],
            ["NPU", "clk_npu_core0", "clk_npu_bus", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "NPU Core 0 MAC array clock", "", "", "", ""],
            ["NPU", "clk_npu_core1", "clk_npu_bus", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "NPU Core 1 MAC array clock", "OFF", "", "", ""],
            ["NPU", "clk_npu_sram", "clk_npu_bus", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "NPU unified SRAM clock", "", "", "", ""],
            ["NPU", "clk_npu_dma", "clk_sys_div2", "NONE", "", "NONE", "", "", "SW_OFF_HW", "Y", "Y", "", "", "600 MHz NPU AXI DMA clock", "", "", "", ""],
            ["NPU", "clk_npu_cfg", "clk_npu_apb", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "100 MHz NPU config clock", "", "", "", ""],
        ],
        rst_rows=[
            ["NPU", "rst_npu_apb_n", "rst_sys_warm_n", "clk_npu_apb", 2, "SYNC", "", "NONE", "", "Y", "NPU APB CSR reset"],
            ["NPU", "rst_npu_cores_n", "rst_sys_warm_n", "clk_npu_bus", 2, "CBC_SYNC_CLKON", "clk_npu_core0,clk_npu_core1", "SW_HOLD", "", "Y", "NPU dual-core shared sync reset"],
            ["NPU", "rst_npu_sram_n", "rst_sys_warm_n", "clk_npu_sram", 2, "CBC_SYNC_CLKON", "", "SW_HOLD", "", "Y", "NPU unified SRAM sync reset"],
            ["NPU", "rst_npu_dma_n", "rst_sys_warm_n", "clk_npu_dma", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "NPU AXI DMA reset"],
        ],
    )


def build_peri_subsys_xlsx(out_path: Path) -> None:
    write_crg_excel(
        out_path,
        config_rows=[
            ["module_name", "peri_subsys_crg", "Peripheral CRG module name"],
            ["crg_role", "SUBSYS", "Subsystem CRG"],
            ["subsys_name", "PERI", "Peripheral & IO subsystem"],
            ["hier_instance", "u_peri_sub/u_peri_crg", "Full-chip RTL instance path"],
            ["apb_base_addr", "0x4003_0000", "APB CSR base address"],
            ["apb_clk_name", "clk_peri_apb", "Local APB CSR clock (default-ON)"],
            ["apb_rst_name", "rst_peri_apb_n", "Peripheral APB CSR reset"],
            ["por_rst_name", "por_rst_n", "Chip power-on reset"],
            ["cbc_pre_cycles", 2, "CBC pre-reset guard cycles"],
            ["cbc_hold_cycles", 4, "CBC reset hold cycles"],
            ["cbc_post_cycles", 2, "CBC post-release guard cycles"],
            ["enable_clk_obs", "N", "Clock observation disabled"],
            ["default_mux_policy", "LOCK_MAX", "Default MUX policy for unspecified MUXes"],
        ],
        clk_source_rows=[
            ["osc_24m_buf", "TOP_IN", 24.0, 50, "dom_osc24m", "top_crg", "", "", "", "24 MHz reference from top_crg"],
            ["clk_sys_div4", "TOP_IN", 300.0, 50, "dom_pll_sys", "top_crg", "", "", "", "300 MHz peripheral root from top_crg"],
            ["pll_audio", "LOCAL_PLL", 245.76, 50, "dom_pll_audio", "", "osc_24m_buf", "Y", "", "245.76 MHz local audio PLL"],
            ["ext_gmac_rx_clk", "PAD", 125.0, 50, "dom_gmac_rx", "", "", "", "", "125 MHz external RGMII RX clock"],
            ["dft_scan_clk", "SCAN", 50.0, 50, "dom_scan", "", "", "", "", "50 MHz ATE scan shift clock"],
        ],
        rst_source_rows=[
            ["por_rst_n", "TOP_IN", "Y", "top_crg", "Power-on reset from top_crg"],
            ["rst_sys_warm_n", "TOP_IN", "Y", "top_crg", "Global warm reset from top_crg"],
        ],
        clk_rows=[
            ["PERI", "clk_peri_apb", "clk_sys_div4", "NONE", "", "INT", "3", "", "NONE", "N", "Y", "", "", "100 MHz peripheral APB CSR clock"],
            ["PERI", "clk_ahb_peri", "clk_sys_div4", "NONE", "", "INT", "2-4 2", "", "SW_ON", "Y", "Y", "", "", "150 MHz max peripheral AHB fabric"],
            ["PERI", "clk_uart0", "osc_24m_buf", "NONE", "", "NONE", "", "", "SW_ON", "N", "Y", "", "", "24 MHz debug UART0 clock"],
            ["PERI", "clk_uart1", "osc_24m_buf", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "24 MHz general UART1 clock"],
            ["PERI", "clk_spi0", "clk_sys_div4", "NONE", "", "INT", "2-8 3", "", "SW_ON", "N", "Y", "", "dom_spi0", "150 MHz max QSPI Flash clock"],
            ["PERI", "clk_i2c0", "clk_peri_apb", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "100 MHz I2C0 master clock"],
            ["PERI", "clk_usb_ref", "osc_24m_buf", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "24 MHz USB3 PHY reference clock"],
            ["PERI", "clk_gmac_tx", "clk_sys_div4", "NONE", "", "INT", "2-8 2", "", "SW_OFF", "Y", "Y", "", "", "150 MHz max GMAC RGMII TX clock"],
            ["PERI", "clk_gmac_rx", "ext_gmac_rx_clk", "NONE", "", "NONE", "", "", "SW_OFF", "N", "Y", "", "", "125 MHz GMAC RGMII RX clock"],
            ["PERI", "clk_i2s0", "pll_audio", "NONE", "", "INT", "2-32 10", "", "SW_OFF", "Y", "Y", "", "", "Audio I2S0 bit clock"],
            ["PERI", "pclken_peri_apb", "clk_sys_div4", "NONE", "", "CLKEN", "2-8 3", "", "SW_ON_HW", "N", "Y", "", "", "100 MHz typ AMBA APB clock-enable pulse"],
        ],
        rst_rows=[
            ["PERI", "rst_peri_apb_n", "rst_sys_warm_n", "clk_peri_apb", 2, "SYNC", "", "NONE", "", "Y", "Peripheral APB CSR reset"],
            ["PERI", "rst_gpio_peri_n", "rst_peri_apb_n", "clk_peri_apb", 2, "SYNC", "", "SW_REL", "", "Y", "GPIO peripheral reset"],
            ["PERI", "rst_pwm_n", "rst_peri_apb_n", "clk_peri_apb", 2, "SYNC", "", "SW_HOLD", "", "Y", "PWM controller reset"],
            ["PERI", "rst_ahb_peri_n", "rst_sys_warm_n", "clk_ahb_peri", 2, "SYNC", "", "NONE", "", "Y", "Peripheral AHB fabric reset"],
            ["PERI", "rst_uart0_n", "rst_ahb_peri_n", "clk_uart0", 2, "CBC_ASYNC", "", "SW_REL", "", "Y", "Debug UART0 reset"],
            ["PERI", "rst_uart1_n", "rst_ahb_peri_n", "clk_uart1", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "General UART1 reset"],
            ["PERI", "rst_spi0_n", "rst_ahb_peri_n", "clk_spi0", 2, "CBC_ASYNC", "", "SW_REL", "", "Y", "QSPI Flash controller reset"],
            ["PERI", "rst_i2c0_n", "rst_ahb_peri_n", "clk_i2c0", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "I2C0 controller reset"],
            ["PERI", "rst_usb_n", "rst_ahb_peri_n", "ASYNC", "", "ASYNC_PASS", "", "SW_HOLD", "", "Y", "USB3 controller reset (IP-internal sync)"],
            ["PERI", "rst_gmac_tx_n", "rst_ahb_peri_n", "clk_gmac_tx", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "GMAC TX reset"],
            ["PERI", "rst_gmac_rx_n", "rst_ahb_peri_n", "clk_gmac_rx", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "GMAC RX reset"],
            ["PERI", "rst_i2s0_n", "rst_ahb_peri_n", "clk_i2s0", 2, "CBC_ASYNC", "", "SW_HOLD", "", "Y", "Audio I2S0 reset"],
        ],
    )


def build_all_examples(examples_dir: Path) -> list[Path]:
    paths = [
        examples_dir / "top_crg.xlsx",
        examples_dir / "subsys_cpu_crg.xlsx",
        examples_dir / "subsys_npu_crg.xlsx",
        examples_dir / "subsys_peri_crg.xlsx",
    ]
    build_top_crg_xlsx(paths[0])
    build_cpu_subsys_xlsx(paths[1])
    build_npu_subsys_xlsx(paths[2])
    build_peri_subsys_xlsx(paths[3])
    # Use the same config keys and ordering as exported child workbooks.
    for path in paths:
        export_spec_to_xlsx(load_crg_spec(path), path)
    print(f"[OK] Created 4 clean English 3-sheet CRG Excels in '{examples_dir}'.")
    return paths


def build_hierarchical_example(examples_dir: Path) -> None:
    """Reuse the four flat specs and deploy two CPU clusters from one child spec."""
    folder = examples_dir / "hierarchical"
    folder.mkdir(parents=True, exist_ok=True)
    stems = ("top_crg", "subsys_cpu_crg", "subsys_npu_crg", "subsys_peri_crg")
    specs = {stem: load_crg_spec(examples_dir / f"{stem}.xlsx") for stem in stems}
    for stem in stems[1:]:
        specs[stem].config.block_hier = ""
        specs[stem].config.apb_base_addr = "0x0000_0000"
    for ext in ("yaml", "xlsx"):
        specs["top_crg"].sub_crgs = [
            SubCrgMount("cpu_cluster0", f"subsys_cpu_crg.{ext}", "u_cpu_sub/u_cluster0", "0x4001_0000"),
            SubCrgMount("cpu_cluster1", f"subsys_cpu_crg.{ext}", "u_cpu_sub/u_cluster1", "0x4001_1000"),
            SubCrgMount("npu", f"subsys_npu_crg.{ext}", "u_npu_sub", "0x4002_0000"),
            SubCrgMount("peri", f"subsys_peri_crg.{ext}", "u_peri_sub", "0x4003_0000"),
        ]
        for stem, spec in specs.items():
            path = folder / f"{stem}.{ext}"
            if ext == "yaml":
                path.write_text(spec_to_yaml(spec), encoding="utf-8")
            else:
                export_spec_to_xlsx(spec, path)
    print(f"[OK] Created hierarchical YAML and XLSX examples in '{folder}'.")


if __name__ == "__main__":
    examples = _REPO_ROOT / "examples"
    build_all_examples(examples)
    build_hierarchical_example(examples)
