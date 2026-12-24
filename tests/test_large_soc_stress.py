#!/usr/bin/env python3
"""Large-Scale Flagship SoC Stress Test & Phase-3 Software Feature Verification:
  - 12 CRG instances from 7 unique RTL modules (4x CPU cluster, 2x NPU, 2x DDR,
    Top, Media/ISP, Level-3 ISP Leaf, Peri/HSIO) -> 320+ clock nodes, 150+ resets,
    12+ PLLs, 6 DVFS domains (24 MMMC OPP overlays), 3-level hierarchy, port aliasing.
  - Pure-Python YAML SSOT <-> Excel lossless bidirectional round-trip (`yaml_io.py`).
  - Post-analysis YAML IR (`*_ir.yaml` & `soc_full_ir.yaml`) + `schema_version`.
  - Full-chip aggregated SystemRDL (`soc_overview/csr/soc_crg_top.rdl`) + FW Bring-Up guides.
  - 300+ clock diagram layout bounding (`MAX_COL_GAP`) & dynamic `minScale` zoom check.
  - Verilator `-Wall` zero-warning lint across all 7 unique generated stress-test RTL modules.
"""

from __future__ import annotations

import re
from itertools import permutations, product
from collections import Counter
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_REPO_ROOT / "tools"))
sys.path.insert(0, str(_REPO_ROOT / "examples"))

from create_example_soc import build_all_examples
from crg_gen import main as generate
from verify_artifacts import verify
from crg_tool.graph import analyze_crg
from crg_tool.schema import load_crg_spec
from crg_tool.yaml_io import dump_yaml, load_yaml


def _build_flagship_stress_yamls(yaml_dir: Path) -> list[Path]:
    """Build a 12-instance / 7-module / 320+ clock / 150+ reset flagship SoC in YAML SSOT."""
    yaml_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []

    # ------------------------------------------------------------------
    # 1. top_crg.yaml (TOP/TOP): 4 PLLs, 4-ch SYNC_ICG fabric, per-cluster
    #    aliased reference exports, CLK_OBS, RST_CAUSE, RST_MASK, 4-mode CBC
    # ------------------------------------------------------------------
    top_clk_tree = [
        {"subsystem": "AON", "clk_name": "osc_24m_buf", "clk_src": "osc_24m", "export_port": "Y", "description": "24 MHz reference fanout"},
        {"subsystem": "AON", "clk_name": "clk_rtc", "clk_src": "osc_32k", "export_port": "Y", "description": "32.768 kHz RTC"},
        {"subsystem": "AON", "clk_name": "clk_aon_ref", "clk_src": "osc_24m_buf,osc_32k", "mux_type": "GF_MUX", "export_port": "Y", "sta_mux_policy": "EXPAND", "description": "AON ref mux"},
        {"subsystem": "AON", "clk_name": "clk_pmu", "clk_src": "clk_aon_ref", "icg_mode": "SW_ON", "export_port": "Y", "description": "PMU core clk"},
        {"subsystem": "AON", "clk_name": "clk_wdt", "clk_src": "clk_aon_ref", "icg_mode": "SW_ON", "export_port": "Y", "description": "WDT clk"},
        {"subsystem": "SYS", "clk_name": "clk_sys_root", "clk_src": "osc_24m_buf,pll_sys", "mux_type": "GF_MUX", "export_port": "Y", "sta_mux_policy": "pll_sys", "description": "1.6 GHz system backbone"},
        {"subsystem": "SYS", "clk_name": "clk_sys_div2", "clk_src": "clk_sys_root", "div_type": "INT", "div_ratio": "/2", "export_port": "Y", "description": "800 MHz backbone"},
        {"subsystem": "SYS", "clk_name": "clk_sys_div4", "clk_src": "clk_sys_root", "div_type": "INT", "div_ratio": "/4", "export_port": "Y", "description": "400 MHz backbone"},
        {"subsystem": "SYS", "clk_name": "clk_apb_sys", "clk_src": "clk_sys_div4", "div_type": "INT", "div_ratio": "/4", "export_port": "Y", "description": "100 MHz top APB CSR clk"},
        {"subsystem": "SYS", "clk_name": "clk_noc_root", "clk_src": "osc_24m_buf,pll_noc", "mux_type": "GF_MUX", "export_port": "Y", "sta_mux_policy": "pll_noc", "description": "1.2 GHz Coherent NoC root"},
        # Phase-aligned 4-channel SYNC_ICG NoC fabric
        {"subsystem": "NOC", "clk_name": "clk_noc_chi", "clk_src": "clk_noc_root", "div_type": "SYNC_ICG", "div_ratio": "2~4(2)", "sync_group": "noc_fab", "icg_mode": "SW_ON_HW", "occ": "Y", "export_port": "Y"},
        {"subsystem": "NOC", "clk_name": "clk_noc_axi", "clk_src": "clk_noc_root", "div_type": "SYNC_ICG", "div_ratio": "2~4(2)", "sync_group": "noc_fab", "icg_mode": "SW_ON_HW", "occ": "Y", "export_port": "Y"},
        {"subsystem": "NOC", "clk_name": "clk_noc_ahb", "clk_src": "clk_noc_root", "div_type": "SYNC_ICG", "div_ratio": "4~8(4)", "sync_group": "noc_fab", "icg_mode": "SW_ON", "occ": "Y", "export_port": "Y"},
        {"subsystem": "NOC", "clk_name": "clk_noc_apb", "clk_src": "clk_noc_root", "div_type": "SYNC_ICG", "div_ratio": "8~16(8)", "sync_group": "noc_fab", "icg_mode": "FIXED_ON", "occ": "Y", "export_port": "Y"},
        # Dedicated aliased reference clocks for 4x CPU clusters & 2x NPU & 2x DDR
        {"subsystem": "CPU", "clk_name": "clk_cls0_ref", "clk_src": "clk_sys_root", "icg_mode": "SW_ON", "export_port": "Y", "description": "Cluster 0 safe/sys ref"},
        {"subsystem": "CPU", "clk_name": "clk_cls1_ref", "clk_src": "clk_sys_root", "icg_mode": "SW_ON", "export_port": "Y", "description": "Cluster 1 safe/sys ref"},
        {"subsystem": "CPU", "clk_name": "clk_cls2_ref", "clk_src": "clk_sys_root", "icg_mode": "SW_ON", "export_port": "Y", "description": "Cluster 2 safe/sys ref"},
        {"subsystem": "CPU", "clk_name": "clk_cls3_ref", "clk_src": "clk_sys_root", "icg_mode": "SW_ON", "export_port": "Y", "description": "Cluster 3 safe/sys ref"},
        {"subsystem": "NPU", "clk_name": "clk_npu0_ref", "clk_src": "clk_noc_root", "icg_mode": "SW_ON", "export_port": "Y"},
        {"subsystem": "NPU", "clk_name": "clk_npu1_ref", "clk_src": "clk_noc_root", "icg_mode": "SW_ON", "export_port": "Y"},
        {"subsystem": "DDR", "clk_name": "clk_ddr0_ref", "clk_src": "osc_24m_buf,pll_ddr_ref", "mux_type": "GF_MUX", "export_port": "Y", "sta_mux_policy": "pll_ddr_ref"},
        {"subsystem": "DDR", "clk_name": "clk_ddr1_ref", "clk_src": "osc_24m_buf,pll_ddr_ref", "mux_type": "GF_MUX", "export_port": "Y", "sta_mux_policy": "pll_ddr_ref"},
        {"subsystem": "IO",  "clk_name": "clk_io_root", "clk_src": "osc_24m_buf,pll_io", "mux_type": "GF_MUX", "export_port": "Y", "sta_mux_policy": "pll_io"},
        {"subsystem": "SYS", "clk_name": "pclken_sys_apb", "clk_src": "clk_sys_div4", "div_type": "CLKEN", "div_ratio": "/4", "icg_mode": "FIXED_ON", "export_port": "Y"},
    ]
    # Add 24 top-level SRAM/DMAC/GIC/SMMU/TZC/Mailbox channels
    for idx in range(24):
        top_clk_tree.append(
            {
                "subsystem": "NOC",
                "clk_name": f"clk_sys_ip{idx}",
                "clk_src": "clk_sys_div2",
                "icg_mode": "SW_ON_HW" if idx % 2 == 0 else "SW_OFF",
                "occ": "Y" if idx < 8 else "N",
                "export_port": "Y",
                "description": f"Top infrastructure IP{idx}",
            }
        )

    top_rst_tree = [
        {"subsystem": "AON", "rst_name": "rst_aon_cold_n", "rst_src": "por_rst_n", "sync_clk": "clk_aon_ref", "export_port": "Y"},
        {"subsystem": "AON", "rst_name": "rst_rtc_n", "rst_src": "por_rst_n", "sync_clk": "clk_rtc", "export_port": "Y"},
        {"subsystem": "SYS", "rst_name": "rst_sys_warm_n", "rst_src": "por_rst_n,ext_pad_rst_n,wdt_rst_req,dbg_sys_rst_req,sw_glb_rst_n", "sync_clk": "ASYNC", "rst_mode": "ASYNC_PASS", "export_port": "Y"},
        {"subsystem": "AON", "rst_name": "rst_wdt_n", "rst_src": "rst_aon_cold_n,ext_pad_rst_n", "sync_clk": "clk_wdt", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_wdt", "sw_rst": "SW_REL", "export_port": "Y"},
        {"subsystem": "SYS", "rst_name": "rst_apb_sys_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_apb_sys", "export_port": "Y"},
        {"subsystem": "NOC", "rst_name": "rst_noc_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_noc_chi", "export_port": "Y"},
    ]
    for idx in range(24):
        top_rst_tree.append(
            {
                "subsystem": "NOC",
                "rst_name": f"rst_sys_ip{idx}_n",
                "rst_src": "rst_noc_n",
                "sync_clk": f"clk_sys_ip{idx}",
                "rst_mode": "CBC_ASYNC" if idx < 6 else "SYNC",
                "cbc_clks": f"clk_sys_ip{idx}" if idx < 6 else "",
                "sw_rst": "SW_HOLD",
                "export_port": "Y",
            }
        )

    top_doc = {
        "sub_crgs": [
            {
                "spec_file": "cpu_cluster_crg.yaml",
                "mount_id": f"cpu_cls{k}_crg",
                "hier_path": f"u_cpu_cls{k}",
                "apb_offset": f"0x400{k + 1}_0000",
                "port_map": {"clk_cls_ref": f"top_crg:clk_cls{k}_ref"},
            }
            for k in range(4)
        ] + [
            {
                "spec_file": "npu_core_crg.yaml",
                "mount_id": f"npu{k}_crg",
                "hier_path": f"u_npu{k}",
                "apb_offset": f"0x400{5 + k}_0000",
                "port_map": {"clk_npu_ref": f"top_crg:clk_npu{k}_ref"},
            }
            for k in range(2)
        ] + [
            {
                "spec_file": "ddr_ch_crg.yaml",
                "mount_id": f"ddr{k}_crg",
                "hier_path": f"u_ddr{k}",
                "apb_offset": f"0x400{7 + k}_0000",
                "port_map": {"clk_ddr_ref": f"top_crg:clk_ddr{k}_ref"},
            }
            for k in range(2)
        ],
        "schema_version": "2.0",
        "config": {
            "module_name": "top_crg",
            "crg_role": "TOP",
            "subsys_name": "TOP",
            "hier_instance": "u_top_crg",
            "apb_base_addr": "0x4000_0000",
            "apb_clk_name": "clk_apb_sys",
            "apb_rst_name": "rst_apb_sys_n",
            "por_rst_name": "por_rst_n",
            "enable_clk_obs": True,
            "default_mux_policy": "LOCK_MAX",
            "auto_clk_anchor": True,
        },
        "clk_sources": [
            {"name": "osc_32k", "src_type": "OSC", "freq_mhz_max": 0.032768, "async_group": "dom_rtc"},
            {"name": "osc_24m", "src_type": "OSC", "freq_mhz_max": 24.0, "async_group": "dom_osc24m"},
            {"name": "pll_sys", "src_type": "PLL", "freq_mhz_max": 1600.0, "async_group": "dom_pll_sys", "ref_clk": "osc_24m", "has_lock": True},
            {"name": "pll_noc", "src_type": "PLL", "freq_mhz_max": 1200.0, "async_group": "dom_pll_noc", "ref_clk": "osc_24m", "has_lock": True},
            {"name": "pll_ddr_ref", "src_type": "PLL", "freq_mhz_max": 800.0, "async_group": "dom_pll_ddr_ref", "ref_clk": "osc_24m", "has_lock": True},
            {"name": "pll_io", "src_type": "PLL", "freq_mhz_max": 1000.0, "async_group": "dom_pll_io", "ref_clk": "osc_24m", "has_lock": True},
            {"name": "dft_scan_clk", "src_type": "SCAN", "freq_mhz_max": 50.0, "async_group": "dom_scan"},
        ],
        "rst_sources": [
            {"name": "por_rst_n", "src_type": "POR", "active_low": True},
            {"name": "ext_pad_rst_n", "src_type": "EXT", "active_low": True},
            {"name": "wdt_rst_req", "src_type": "WDT", "active_low": False},
            {"name": "dbg_sys_rst_req", "src_type": "DBG", "active_low": False},
            {"name": "sw_glb_rst_n", "src_type": "SW_GLB", "active_low": True},
        ],
        "clock_tree": top_clk_tree,
        "reset_tree": top_rst_tree,
    }
    p_top = yaml_dir / "top_crg.yaml"
    p_top.write_text(dump_yaml(top_doc), encoding="utf-8")
    paths.append(p_top)

    # ------------------------------------------------------------------
    # 2. cpu_cluster_crg.yaml -> REUSED 4x (cpu_cls0_crg .. cpu_cls3_crg)
    #    Each has LOCAL_PLL, 4-OPP DVFS, SYNC_50DUTY, CLKEN, 4x Core CBC+OCC,
    #    and per-instance port_map aliasing `clk_cls_ref -> top_crg:clk_cls{k}_ref`!
    # ------------------------------------------------------------------
    cpu_doc = {
        "schema_version": "2.0",
        "config": {
            "module_name": "cpu_cluster_crg",
            "crg_role": "SUBSYS",
            "subsys_name": "CPU",
            "crg_hier": "u_crg",
            "apb_base_addr": "0x0000_0000",
            "apb_clk_name": "clk_cpu_apb",
            "apb_rst_name": "rst_cpu_apb_n",
            "por_rst_name": "por_rst_n",
            "default_mux_policy": "LOCK_MAX",
        },
        "clk_sources": [
            {"name": "osc_24m_buf", "src_type": "TOP_IN", "freq_mhz_max": 24.0, "async_group": "dom_osc24m", "from_crg": "top_crg"},
            {"name": "clk_cls_ref", "src_type": "TOP_IN", "freq_mhz_max": 1600.0, "async_group": "dom_pll_sys", "from_crg": "top_crg", "src_signal": "clk_cls0_ref"},
            {"name": "clk_sys_div4", "src_type": "TOP_IN", "freq_mhz_max": 400.0, "async_group": "dom_pll_sys", "from_crg": "top_crg"},
            {"name": "pll_cpu", "src_type": "LOCAL_PLL", "freq_mhz_max": 2800.0, "async_group": "dom_pll_cpu", "ref_clk": "osc_24m_buf", "has_lock": True},
        ],
        "rst_sources": [
            {"name": "por_rst_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
            {"name": "rst_sys_warm_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
        ],
        "clock_tree": [
            {"subsystem": "CPU", "clk_name": "clk_cpu_apb", "clk_src": "clk_sys_div4", "div_type": "INT", "div_ratio": "/4", "export_port": "Y"},
            {"subsystem": "CPU", "clk_name": "clk_cpu_dbg", "clk_src": "clk_sys_div4", "icg_mode": "SW_ON", "export_port": "Y"},
            {"subsystem": "CPU", "clk_name": "aclken_cpu_dbg", "clk_src": "clk_sys_div4", "div_type": "CLKEN", "div_ratio": "/4", "icg_mode": "SW_ON", "export_port": "Y"},
            {"subsystem": "CPU", "clk_name": "clk_cpu_bus", "clk_src": "osc_24m_buf,pll_cpu,clk_cls_ref", "mux_type": "GF_MUX", "div_type": "INT", "div_ratio": "1~8(2)", "sta_mux_policy": "pll_cpu,clk_cls_ref", "export_port": "N", "modes": {"LP": "24 (osc_24m_buf/1)", "MID": "800 (clk_cls_ref/2)", "NOM": "2400 (pll_cpu)", "TURBO": "2800 (pll_cpu/1)"}},
            {"subsystem": "CPU", "clk_name": "clk_cpu_core_occ", "clk_src": "clk_cpu_bus", "occ": "Y", "export_port": "N"},
            {"subsystem": "CPU", "clk_name": "clk_cpu_core0", "clk_src": "clk_cpu_core_occ", "icg_mode": "SW_ON", "export_port": "Y"},
            {"subsystem": "CPU", "clk_name": "clk_cpu_core1", "clk_src": "clk_cpu_core_occ", "icg_mode": "SW_OFF", "export_port": "Y"},
            {"subsystem": "CPU", "clk_name": "clk_cpu_core2", "clk_src": "clk_cpu_core_occ", "icg_mode": "SW_OFF", "export_port": "Y", "modes": {"LP": "OFF"}},
            {"subsystem": "CPU", "clk_name": "clk_cpu_core3", "clk_src": "clk_cpu_core_occ", "icg_mode": "SW_OFF", "export_port": "Y", "modes": {"LP": "OFF"}},
            {"subsystem": "CPU", "clk_name": "clk_cpu_l2", "clk_src": "clk_cpu_bus", "div_type": "SYNC_50DUTY", "div_ratio": "2~4(2)", "sync_group": "cpu_fab", "icg_mode": "FIXED_ON", "occ": "Y", "export_port": "Y"},
            {"subsystem": "CPU", "clk_name": "clk_cpu_ace", "clk_src": "clk_cpu_bus", "div_type": "SYNC_50DUTY", "div_ratio": "4~8(4)", "sync_group": "cpu_fab", "icg_mode": "SW_ON_HW", "occ": "Y", "export_port": "Y"},
        ],
        "reset_tree": [
            {"subsystem": "CPU", "rst_name": "rst_cpu_por_n", "rst_src": "por_rst_n", "sync_clk": "clk_cpu_apb", "export_port": "Y"},
            {"subsystem": "CPU", "rst_name": "rst_cpu_apb_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_cpu_apb", "export_port": "Y"},
            {"subsystem": "CPU", "rst_name": "rst_cpu_cluster_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_cpu_l2", "sw_rst": "SW_REL", "export_port": "Y"},
            {"subsystem": "CPU", "rst_name": "rst_cpu_core0_n", "rst_src": "rst_cpu_cluster_n", "sync_clk": "clk_cpu_core0", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_cpu_core0", "sw_rst": "SW_REL", "export_port": "Y"},
            {"subsystem": "CPU", "rst_name": "rst_cpu_core1_n", "rst_src": "rst_cpu_cluster_n", "sync_clk": "clk_cpu_core1", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_cpu_core1", "sw_rst": "SW_HOLD", "export_port": "Y"},
            {"subsystem": "CPU", "rst_name": "rst_cpu_core2_n", "rst_src": "rst_cpu_cluster_n", "sync_clk": "clk_cpu_core2", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_cpu_core2", "sw_rst": "SW_HOLD", "export_port": "Y"},
            {"subsystem": "CPU", "rst_name": "rst_cpu_core3_n", "rst_src": "rst_cpu_cluster_n", "sync_clk": "clk_cpu_core3", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_cpu_core3", "sw_rst": "SW_HOLD", "export_port": "Y"},
        ],
        "modes": [
            {"name": "LP", "voltage_mv": 600, "description": "Low-power retention corner"},
            {"name": "MID", "voltage_mv": 720, "description": "Mid fallback corner"},
            {"name": "NOM", "voltage_mv": 820, "description": "Nominal 2.4 GHz PLL corner"},
            {"name": "TURBO", "voltage_mv": 950, "description": "Peak 2.8 GHz turbo corner"},
        ],
    }
    p_cpu = yaml_dir / "cpu_cluster_crg.yaml"
    p_cpu.write_text(dump_yaml(cpu_doc), encoding="utf-8")

    # ------------------------------------------------------------------
    # 3. npu_core_crg.yaml -> REUSED 2x (npu0_crg, npu1_crg)
    # ------------------------------------------------------------------
    npu_doc = {
        "schema_version": "2.0",
        "config": {
            "module_name": "npu_core_crg",
            "crg_role": "SUBSYS",
            "subsys_name": "NPU",
            "crg_hier": "u_crg",
            "apb_base_addr": "0x0000_0000",
            "apb_clk_name": "clk_npu_apb",
            "apb_rst_name": "rst_npu_apb_n",
            "por_rst_name": "por_rst_n",
            "enable_clk_obs": True,
            "default_mux_policy": "LOCK_MAX",
        },
        "clk_sources": [
            {"name": "osc_24m_buf", "src_type": "TOP_IN", "freq_mhz_max": 24.0, "async_group": "dom_osc24m", "from_crg": "top_crg"},
            {"name": "clk_npu_ref", "src_type": "TOP_IN", "freq_mhz_max": 1200.0, "async_group": "dom_pll_noc", "from_crg": "top_crg", "src_signal": "clk_npu0_ref"},
            {"name": "clk_sys_div4", "src_type": "TOP_IN", "freq_mhz_max": 400.0, "async_group": "dom_pll_sys", "from_crg": "top_crg"},
            {"name": "pll_npu", "src_type": "LOCAL_PLL", "freq_mhz_max": 2000.0, "async_group": "dom_pll_npu", "ref_clk": "osc_24m_buf", "has_lock": True},
        ],
        "rst_sources": [
            {"name": "por_rst_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
            {"name": "rst_sys_warm_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
        ],
        "clock_tree": [
            {"subsystem": "NPU", "clk_name": "clk_npu_apb", "clk_src": "clk_sys_div4", "div_type": "INT", "div_ratio": "/4", "export_port": "Y"},
            {"subsystem": "NPU", "clk_name": "clk_npu_bus", "clk_src": "osc_24m_buf,pll_npu,clk_npu_ref", "mux_type": "GF_MUX", "div_type": "INT", "div_ratio": "1~8(2)", "sta_mux_policy": "pll_npu,clk_npu_ref", "export_port": "N", "modes": {"LP": "24 (osc_24m_buf/1)", "ECO": "600 (clk_npu_ref/2)", "NOM": "1600 (pll_npu)", "TURBO": "2000 (pll_npu/1)"}},
            {"subsystem": "NPU", "clk_name": "clk_npu_occ", "clk_src": "clk_npu_bus", "occ": "Y", "export_port": "N"},
            *[
                {"subsystem": "NPU", "clk_name": f"clk_npu_mac{m}", "clk_src": "clk_npu_occ", "icg_mode": "SW_OFF_HW", "export_port": "Y"}
                for m in range(6)
            ],
            {"subsystem": "NPU", "clk_name": "clk_npu_dma", "clk_src": "clk_npu_bus", "div_type": "INT", "div_ratio": "/2", "icg_mode": "SW_ON_HW", "occ": "Y", "export_port": "Y"},
        ],
        "reset_tree": [
            {"subsystem": "NPU", "rst_name": "rst_npu_apb_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_npu_apb", "export_port": "Y"},
            {"subsystem": "NPU", "rst_name": "rst_npu_mac_lo_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_npu_mac0", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_npu_mac0,clk_npu_mac1,clk_npu_mac2", "sw_rst": "SW_HOLD", "export_port": "Y"},
            {"subsystem": "NPU", "rst_name": "rst_npu_mac_hi_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_npu_mac3", "rst_mode": "CBC_SYNC_CLKON", "cbc_clks": "clk_npu_mac3,clk_npu_mac4,clk_npu_mac5", "sw_rst": "SW_HOLD", "export_port": "Y"},
            {"subsystem": "NPU", "rst_name": "rst_npu_dma_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_npu_dma", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_npu_dma", "sw_rst": "SW_HOLD", "export_port": "Y"},
        ],
        "modes": [
            {"name": "LP", "voltage_mv": 620, "description": "Low-power idle"},
            {"name": "ECO", "voltage_mv": 720, "description": "Eco fallback"},
            {"name": "NOM", "voltage_mv": 800, "description": "Nominal 1.6 GHz PLL"},
            {"name": "TURBO", "voltage_mv": 920, "description": "Peak 2.0 GHz turbo"},
        ],
    }
    p_npu = yaml_dir / "npu_core_crg.yaml"
    p_npu.write_text(dump_yaml(npu_doc), encoding="utf-8")

    # ------------------------------------------------------------------
    # 4. ddr_ch_crg.yaml -> REUSED 2x (ddr0_crg, ddr1_crg)
    # ------------------------------------------------------------------
    ddr_doc = {
        "schema_version": "2.0",
        "config": {
            "module_name": "ddr_ch_crg",
            "crg_role": "SUBSYS",
            "subsys_name": "DDR",
            "crg_hier": "u_crg",
            "apb_base_addr": "0x0000_0000",
            "apb_clk_name": "clk_ddr_apb",
            "apb_rst_name": "rst_ddr_apb_n",
            "por_rst_name": "por_rst_n",
            "default_mux_policy": "LOCK_MAX",
        },
        "clk_sources": [
            {"name": "osc_24m_buf", "src_type": "TOP_IN", "freq_mhz_max": 24.0, "async_group": "dom_osc24m", "from_crg": "top_crg"},
            {"name": "clk_ddr_ref", "src_type": "TOP_IN", "freq_mhz_max": 800.0, "async_group": "dom_pll_ddr_ref", "from_crg": "top_crg", "src_signal": "clk_ddr0_ref"},
            {"name": "clk_sys_div4", "src_type": "TOP_IN", "freq_mhz_max": 400.0, "async_group": "dom_pll_sys", "from_crg": "top_crg"},
            {"name": "pll_ddr", "src_type": "LOCAL_PLL", "freq_mhz_max": 2400.0, "async_group": "dom_pll_ddr_ch", "ref_clk": "osc_24m_buf", "has_lock": True},
        ],
        "rst_sources": [
            {"name": "por_rst_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
            {"name": "rst_sys_warm_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
        ],
        "clock_tree": [
            {"subsystem": "DDR", "clk_name": "clk_ddr_apb", "clk_src": "clk_sys_div4", "div_type": "INT", "div_ratio": "/4", "export_port": "Y"},
            {"subsystem": "DDR", "clk_name": "clk_ddr_root", "clk_src": "osc_24m_buf,pll_ddr,clk_ddr_ref", "mux_type": "GF_MUX", "sta_mux_policy": "pll_ddr", "export_port": "N"},
            {"subsystem": "DDR", "clk_name": "clk_ddr_phy", "clk_src": "clk_ddr_root", "icg_mode": "SW_ON", "occ": "Y", "export_port": "Y"},
            {"subsystem": "DDR", "clk_name": "clk_ddr_dfi", "clk_src": "clk_ddr_root", "div_type": "SYNC_ICG", "div_ratio": "2~4(2)", "sync_group": "ddr_dfi", "icg_mode": "SW_ON", "occ": "Y", "export_port": "Y"},
            {"subsystem": "DDR", "clk_name": "clk_ddr_ctrl", "clk_src": "clk_ddr_root", "div_type": "SYNC_ICG", "div_ratio": "4~8(4)", "sync_group": "ddr_dfi", "icg_mode": "SW_ON_HW", "occ": "Y", "export_port": "Y"},
        ],
        "reset_tree": [
            {"subsystem": "DDR", "rst_name": "rst_ddr_apb_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_ddr_apb", "export_port": "Y"},
            {"subsystem": "DDR", "rst_name": "rst_ddr_phy_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_ddr_phy", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_ddr_phy", "sw_rst": "SW_REL", "export_port": "Y"},
            {"subsystem": "DDR", "rst_name": "rst_ddr_ctrl_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_ddr_ctrl", "sw_rst": "SW_REL", "export_port": "Y"},
        ],
    }
    p_ddr = yaml_dir / "ddr_ch_crg.yaml"
    p_ddr.write_text(dump_yaml(ddr_doc), encoding="utf-8")

    # ------------------------------------------------------------------
    # 5. media_isp_crg.yaml (Level-2 subsystem feeding Level-3 isp_leaf_crg!)
    # ------------------------------------------------------------------
    media_clks = [
        {"subsystem": "MEDIA", "clk_name": "clk_media_apb", "clk_src": "clk_sys_div4", "div_type": "INT", "div_ratio": "/4", "export_port": "Y"},
        {"subsystem": "MEDIA", "clk_name": "clk_disp_root", "clk_src": "osc_24m_buf,pll_disp", "mux_type": "GF_MUX", "sta_mux_policy": "pll_disp", "export_port": "Y"},
        {"subsystem": "MEDIA", "clk_name": "clk_isp_root", "clk_src": "osc_24m_buf,pll_isp", "mux_type": "GF_MUX", "sta_mux_policy": "pll_isp", "export_port": "Y"},
        {"subsystem": "MEDIA", "clk_name": "clk_disp_pxl", "clk_src": "clk_disp_root", "div_type": "INT", "div_ratio": "2~8(2)", "icg_mode": "SW_ON", "occ": "N", "export_port": "Y"},
        {"subsystem": "MEDIA", "clk_name": "clk_disp_pxl_div2", "clk_src": "clk_disp_pxl", "div_type": "INT", "div_ratio": "/2", "occ": "Y", "export_port": "Y"},
        {"subsystem": "MEDIA", "clk_name": "clk_vdec", "clk_src": "clk_isp_root", "div_type": "SYNC_50DUTY", "div_ratio": "2~4(2)", "sync_group": "media_pipe", "icg_mode": "SW_OFF_HW", "occ": "Y", "export_port": "Y"},
        {"subsystem": "MEDIA", "clk_name": "clk_venc", "clk_src": "clk_isp_root", "div_type": "SYNC_50DUTY", "div_ratio": "2~4(2)", "sync_group": "media_pipe", "icg_mode": "SW_OFF_HW", "occ": "Y", "export_port": "Y"},
        {"subsystem": "MEDIA", "clk_name": "clk_g2d", "clk_src": "clk_isp_root", "div_type": "SYNC_50DUTY", "div_ratio": "4~8(4)", "sync_group": "media_pipe", "icg_mode": "SW_OFF", "occ": "Y", "export_port": "Y"},
    ]
    for k in range(8):
        media_clks.append(
            {"subsystem": "MEDIA", "clk_name": f"clk_csi_ch{k}", "clk_src": "clk_isp_root", "div_type": "INT", "div_ratio": "/2", "icg_mode": "SW_OFF", "export_port": "Y"}
        )
    media_rsts = [
        {"subsystem": "MEDIA", "rst_name": "rst_media_apb_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_media_apb", "export_port": "Y"},
        {"subsystem": "MEDIA", "rst_name": "rst_media_warm_n", "rst_src": "rst_sys_warm_n", "sync_clk": "ASYNC", "rst_mode": "ASYNC_PASS", "export_port": "Y"},
        {"subsystem": "MEDIA", "rst_name": "rst_mipi_phy_n", "rst_src": "rst_sys_warm_n", "sync_clk": "ASYNC", "rst_mode": "ASYNC_PASS", "sw_rst": "SW_HOLD", "export_port": "Y"},
        {"subsystem": "MEDIA", "rst_name": "rst_disp_pxl_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_disp_pxl", "rst_mode": "CBC_SYNC_CLKON", "cbc_clks": "clk_disp_pxl", "sw_rst": "SW_HOLD", "export_port": "Y"},
        *[
            {"subsystem": "MEDIA", "rst_name": f"rst_csi_ch{k}_n", "rst_src": "rst_sys_warm_n", "sync_clk": f"clk_csi_ch{k}", "rst_mode": "CBC_ASYNC" if k < 4 else "SYNC", "cbc_clks": f"clk_csi_ch{k}" if k < 4 else "", "sw_rst": "SW_HOLD", "export_port": "Y"}
            for k in range(8)
        ],
    ]
    media_doc = {
        "schema_version": "2.0",
        "config": {
            "module_name": "media_isp_crg",
            "crg_role": "SUBSYS",
            "subsys_name": "MEDIA",
            "hier_instance": "u_media/u_media_crg",
            "apb_base_addr": "0x4009_0000",
            "apb_clk_name": "clk_media_apb",
            "apb_rst_name": "rst_media_apb_n",
            "por_rst_name": "por_rst_n",
            "default_mux_policy": "LOCK_MAX",
        },
        "clk_sources": [
            {"name": "osc_24m_buf", "src_type": "TOP_IN", "freq_mhz_max": 24.0, "async_group": "dom_osc24m", "from_crg": "top_crg"},
            {"name": "clk_sys_div4", "src_type": "TOP_IN", "freq_mhz_max": 400.0, "async_group": "dom_pll_sys", "from_crg": "top_crg"},
            {"name": "pll_disp", "src_type": "LOCAL_PLL", "freq_mhz_max": 1188.0, "async_group": "dom_pll_disp", "ref_clk": "osc_24m_buf", "has_lock": True},
            {"name": "pll_isp", "src_type": "LOCAL_PLL", "freq_mhz_max": 1200.0, "async_group": "dom_pll_isp", "ref_clk": "osc_24m_buf", "has_lock": True},
        ],
        "rst_sources": [
            {"name": "por_rst_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
            {"name": "rst_sys_warm_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
        ],
        "clock_tree": media_clks,
        "reset_tree": media_rsts,
    }
    p_media = yaml_dir / "media_isp_crg.yaml"
    p_media.write_text(dump_yaml(media_doc), encoding="utf-8")
    paths.append(p_media)

    # ------------------------------------------------------------------
    # 6. isp_leaf_crg.yaml (Level-3 CRG downstream of media_isp_crg with port alias!)
    # ------------------------------------------------------------------
    isp_leaf_doc = {
        "schema_version": "2.0",
        "config": {
            "module_name": "isp_leaf_crg",
            "crg_role": "SUBSYS",
            "subsys_name": "ISP_FE",
            "hier_instance": "u_media/u_isp_fe/u_crg",
            "apb_base_addr": "0x400A_0000",
            "apb_clk_name": "clk_isp_fe_apb",
            "apb_rst_name": "rst_isp_fe_apb_n",
            "por_rst_name": "por_rst_n",
            "default_mux_policy": "LOCK_MAX",
        },
        "clk_sources": [
            {"name": "clk_isp_in", "src_type": "TOP_IN", "freq_mhz_max": 1200.0, "async_group": "dom_pll_isp", "from_crg": "media_isp_crg", "src_signal": "clk_isp_root"},
            {"name": "clk_apb_in", "src_type": "TOP_IN", "freq_mhz_max": 100.0, "async_group": "dom_pll_sys", "from_crg": "media_isp_crg", "src_signal": "clk_media_apb"},
        ],
        "rst_sources": [
            {"name": "por_rst_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
            {"name": "rst_fe_warm_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "media_isp_crg", "src_signal": "rst_media_warm_n"},
        ],
        "clock_tree": [
            {"subsystem": "ISP_FE", "clk_name": "clk_isp_fe_apb", "clk_src": "clk_apb_in", "export_port": "Y"},
            {"subsystem": "ISP_FE", "clk_name": "clk_isp_core", "clk_src": "clk_isp_in", "div_type": "INT", "div_ratio": "2~4(2)", "icg_mode": "SW_ON_HW", "occ": "Y", "export_port": "Y"},
            *[
                {"subsystem": "ISP_FE", "clk_name": f"clk_isp_pipe{i}", "clk_src": "clk_isp_core", "icg_mode": "SW_OFF_HW", "export_port": "Y"}
                for i in range(6)
            ],
        ],
        "reset_tree": [
            {"subsystem": "ISP_FE", "rst_name": "rst_isp_fe_apb_n", "rst_src": "rst_fe_warm_n", "sync_clk": "clk_isp_fe_apb", "export_port": "Y"},
            {"subsystem": "ISP_FE", "rst_name": "rst_isp_core_n", "rst_src": "rst_fe_warm_n", "sync_clk": "clk_isp_core", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_isp_core", "sw_rst": "SW_HOLD", "export_port": "Y"},
            *[
                {"subsystem": "ISP_FE", "rst_name": f"rst_isp_pipe{i}_n", "rst_src": "rst_isp_core_n", "sync_clk": f"clk_isp_pipe{i}", "rst_mode": "CBC_ASYNC" if i < 2 else "SYNC", "cbc_clks": f"clk_isp_pipe{i}" if i < 2 else "", "sw_rst": "SW_HOLD", "export_port": "Y"}
                for i in range(6)
            ],
        ],
    }
    p_isp = yaml_dir / "isp_leaf_crg.yaml"
    p_isp.write_text(dump_yaml(isp_leaf_doc), encoding="utf-8")
    paths.append(p_isp)

    # ------------------------------------------------------------------
    # 7. peri_io_crg.yaml (45+ peripherals/HSIO -> tests >32-bit CSR chunking!)
    # ------------------------------------------------------------------
    peri_clks = [
        {"subsystem": "PERI", "clk_name": "clk_peri_apb", "clk_src": "clk_sys_div4", "div_type": "INT", "div_ratio": "/4", "export_port": "Y"},
        {"subsystem": "PERI", "clk_name": "clk_peri_ahb", "clk_src": "clk_io_root", "div_type": "INT", "div_ratio": "4~8(4)", "icg_mode": "FIXED_ON", "export_port": "Y"},
        {"subsystem": "PERI", "clk_name": "pclken_peri_apb", "clk_src": "clk_peri_ahb", "div_type": "CLKEN", "div_ratio": "/2", "icg_mode": "FIXED_ON", "export_port": "Y"},
        {"subsystem": "HSIO", "clk_name": "clk_pcie_aux", "clk_src": "osc_24m_buf", "icg_mode": "SW_ON", "export_port": "Y"},
        {"subsystem": "HSIO", "clk_name": "clk_gmac_tx", "clk_src": "clk_io_root", "div_type": "INT", "div_ratio": "4~8(8)", "icg_mode": "SW_ON", "async_group": "dom_gmac_tx", "export_port": "Y"},
        {"subsystem": "HSIO", "clk_name": "clk_gmac_rx", "clk_src": "ext_gmac_rx_clk", "icg_mode": "SW_ON", "export_port": "Y"},
        {"subsystem": "AUD",  "clk_name": "clk_i2s_mclk", "clk_src": "pll_audio", "div_type": "INT", "div_ratio": "2~16(4)", "icg_mode": "SW_OFF", "export_port": "Y"},
    ]
    # Add 36 peripheral channels in ONE subsystem (PERI) to stress 32-bit CLK_EN/SW_RST register chunking!
    for i in range(12):
        peri_clks.append({"subsystem": "PERI", "clk_name": f"clk_uart{i}", "clk_src": "osc_24m_buf,clk_peri_ahb", "mux_type": "GF_MUX", "div_type": "INT", "div_ratio": "1~8(2)", "icg_mode": "SW_OFF", "async_group": f"dom_uart{i}", "export_port": "Y"})
    for i in range(10):
        peri_clks.append({"subsystem": "PERI", "clk_name": f"clk_spi{i}", "clk_src": "clk_peri_ahb", "div_type": "INT", "div_ratio": "2~8(2)", "icg_mode": "SW_OFF", "async_group": f"dom_spi{i}", "export_port": "Y"})
    for i in range(10):
        peri_clks.append({"subsystem": "PERI", "clk_name": f"clk_i2c{i}", "clk_src": "clk_peri_apb", "icg_mode": "SW_OFF", "export_port": "Y"})
    for i in range(6):
        peri_clks.append({"subsystem": "PERI", "clk_name": f"clk_can{i}", "clk_src": "osc_24m_buf", "icg_mode": "SW_OFF", "export_port": "Y"})
    for i in range(16):
        peri_clks.append({"subsystem": "PERI", "clk_name": f"clk_pwm{i}", "clk_src": "clk_peri_apb", "div_type": "INT", "div_ratio": "/2", "icg_mode": "SW_OFF", "export_port": "Y"})
    for i in range(4):
        peri_clks.append({"subsystem": "HSIO", "clk_name": f"clk_usb{i}", "clk_src": "clk_io_root", "div_type": "INT", "div_ratio": "/4", "icg_mode": "SW_OFF", "occ": "Y", "export_port": "Y"})

    peri_rsts = [
        {"subsystem": "PERI", "rst_name": "rst_peri_apb_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_peri_apb", "export_port": "Y"},
        {"subsystem": "HSIO", "rst_name": "rst_gmac_rx_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_gmac_rx", "rst_mode": "CBC_ASYNC", "cbc_clks": "clk_gmac_rx", "sw_rst": "SW_HOLD", "export_port": "Y"},
        {"subsystem": "AUD",  "rst_name": "rst_i2s_n", "rst_src": "rst_sys_warm_n", "sync_clk": "clk_i2s_mclk", "sw_rst": "SW_HOLD", "export_port": "Y"},
    ]
    for i in range(12):
        peri_rsts.append({"subsystem": "PERI", "rst_name": f"rst_uart{i}_n", "rst_src": "rst_sys_warm_n", "sync_clk": f"clk_uart{i}", "sw_rst": "SW_HOLD", "export_port": "Y"})
    for i in range(10):
        peri_rsts.append({"subsystem": "PERI", "rst_name": f"rst_spi{i}_n", "rst_src": "rst_sys_warm_n", "sync_clk": f"clk_spi{i}", "sw_rst": "SW_HOLD", "export_port": "Y"})
    for i in range(10):
        peri_rsts.append({"subsystem": "PERI", "rst_name": f"rst_i2c{i}_n", "rst_src": "rst_sys_warm_n", "sync_clk": f"clk_i2c{i}", "sw_rst": "SW_HOLD", "export_port": "Y"})
    for i in range(6):
        peri_rsts.append({"subsystem": "PERI", "rst_name": f"rst_can{i}_n", "rst_src": "rst_sys_warm_n", "sync_clk": f"clk_can{i}", "sw_rst": "SW_HOLD", "export_port": "Y"})
    for i in range(16):
        peri_rsts.append({"subsystem": "PERI", "rst_name": f"rst_pwm{i}_n", "rst_src": "rst_sys_warm_n", "sync_clk": f"clk_pwm{i}", "sw_rst": "SW_HOLD", "export_port": "Y"})
    for i in range(4):
        peri_rsts.append({"subsystem": "HSIO", "rst_name": f"rst_usb{i}_n", "rst_src": "rst_sys_warm_n", "sync_clk": "ASYNC", "rst_mode": "ASYNC_PASS", "sw_rst": "SW_HOLD", "export_port": "Y"})

    peri_doc = {
        "schema_version": "2.0",
        "config": {
            "module_name": "peri_io_crg",
            "crg_role": "SUBSYS",
            "subsys_name": "PERI",
            "hier_instance": "u_peri/u_peri_crg",
            "apb_base_addr": "0x400B_0000",
            "apb_addr_width": 14,
            "apb_clk_name": "clk_peri_apb",
            "apb_rst_name": "rst_peri_apb_n",
            "por_rst_name": "por_rst_n",
            "default_mux_policy": "LOCK_MAX",
        },
        "clk_sources": [
            {"name": "osc_24m_buf", "src_type": "TOP_IN", "freq_mhz_max": 24.0, "async_group": "dom_osc24m", "from_crg": "top_crg"},
            {"name": "clk_sys_div4", "src_type": "TOP_IN", "freq_mhz_max": 400.0, "async_group": "dom_pll_sys", "from_crg": "top_crg"},
            {"name": "clk_io_root", "src_type": "TOP_IN", "freq_mhz_max": 1000.0, "async_group": "dom_pll_io", "from_crg": "top_crg"},
            {"name": "ext_gmac_rx_clk", "src_type": "PAD", "freq_mhz_max": 125.0, "async_group": "dom_gmac_rx"},
            {"name": "pll_audio", "src_type": "LOCAL_PLL", "freq_mhz_max": 98.304, "async_group": "dom_pll_audio", "ref_clk": "osc_24m_buf", "has_lock": True},
        ],
        "rst_sources": [
            {"name": "por_rst_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
            {"name": "rst_sys_warm_n", "src_type": "TOP_IN", "active_low": True, "from_crg": "top_crg"},
        ],
        "clock_tree": peri_clks,
        "reset_tree": peri_rsts,
    }
    p_peri = yaml_dir / "peri_io_crg.yaml"
    p_peri.write_text(dump_yaml(peri_doc), encoding="utf-8")
    paths.append(p_peri)

    return paths


def cli_main(args):
    """Exercise the split-file compatibility contract in this regression suite."""
    return generate(["--legacy-sdc", *args])


class TestLargeSocStressAndYamlWorkflow(unittest.TestCase):
    def test_yaml_excel_bidirectional_lossless_roundtrip(self) -> None:
        """Verify 4 example Excels -> YAML SSOT -> Excel -> reload produces 100% identical IR & CSRs."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            excels = build_all_examples(tmp_dir / "xlsx_orig")
            yaml_dir = tmp_dir / "yaml_ssot"
            xlsx_rt_dir = tmp_dir / "xlsx_rt"

            # 1. Excel -> YAML via CLI --export-yaml --check-only
            rc = cli_main([str(p) for p in excels] + ["--export-yaml", str(yaml_dir), "--check-only"])
            self.assertEqual(rc, 0)
            yamls = sorted(yaml_dir.glob("*.yaml"))
            self.assertEqual(len(yamls), 4)

            # 2. YAML -> Excel via CLI --export-xlsx --check-only
            rc2 = cli_main([str(p) for p in yamls] + ["--export-xlsx", str(xlsx_rt_dir), "--check-only"])
            self.assertEqual(rc2, 0)

            # 3. Compare analyzed graphs: Original Excel vs YAML SSOT vs Round-Tripped Excel
            for orig_x in excels:
                c_orig = analyze_crg(load_crg_spec(orig_x))
                mod = c_orig.spec.config.module_name
                c_yaml = analyze_crg(load_crg_spec(yaml_dir / f"{mod}.yaml"))
                c_rt = analyze_crg(load_crg_spec(xlsx_rt_dir / f"{mod}.xlsx"))

                for label, other in [("YAML", c_yaml), ("RT-XLSX", c_rt)]:
                    self.assertEqual(c_orig.clk_topo_order, other.clk_topo_order, f"{mod} {label} clk topo mismatch")
                    self.assertEqual(c_orig.rst_topo_order, other.rst_topo_order, f"{mod} {label} rst topo mismatch")
                    self.assertEqual(
                        [(r.name, r.offset, r.reset_value) for r in c_orig.registers],
                        [(r.name, r.offset, r.reset_value) for r in other.registers],
                        f"{mod} {label} CSR map mismatch",
                    )
                    self.assertEqual(c_orig.clk_freq_max, other.clk_freq_max, f"{mod} {label} freq_max mismatch")
                    self.assertEqual(c_orig.clk_anchor_inst, other.clk_anchor_inst, f"{mod} {label} anchor_inst mismatch")

    def test_flagship_300plus_clock_12crg_multi_instance_stress(self) -> None:
        """Full stress test: 12 CRGs (7 unique RTL modules), 320+ clocks, 150+ resets,
        3-level hierarchy, port aliasing, 6 DVFS domains (24 OPP SDCs), aggregated
        soc_crg_top.rdl, YAML IR, 300+ node SVG/HTML ergonomics, and Verilator -Wall lint!
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            yaml_files = _build_flagship_stress_yamls(tmp_dir / "flagship_yaml")
            out_dir = tmp_dir / "flagship_out"

            t0 = time.perf_counter()
            rc = cli_main([str(p) for p in yaml_files] + ["-o", str(out_dir)])
            elapsed = time.perf_counter() - t0
            self.assertEqual(rc, 0, "Flagship 300+ clock SoC generation failed!")
            self.assertLess(elapsed, 20.0, f"Generation too slow ({elapsed:.2f}s > 20s)")

            exports = out_dir / "soc_overview/specs"
            for ext in ("yaml", "xlsx"):
                self.assertEqual(len(list(exports.glob(f"*.{ext}"))), 7)
            self.assertFalse((out_dir / "specs").exists())
            portable = tmp_dir / "portable"
            csr = ["--run-peakrdl"] if shutil.which("peakrdl") else []
            self.assertEqual(generate([*map(str, yaml_files), "-o", str(portable), *csr]), 0)
            if csr:
                backend = "verilator" if shutil.which("verilator") else "none"
                self.assertEqual(verify(portable, tool=backend)[0], 7)
            scripts = list(portable.rglob("*_jaspergold_cdc.tcl"))
            self.assertEqual(len(scripts), 8)
            for script in scripts:
                self.assertNotIn("sync_enabler", script.read_text(), script)
            self.assertEqual(len(list(portable.rglob("*_sdc_manifest.yaml"))), 8)
            portable_sdc = portable / "soc_overview/sdc/soc_full.sdc"
            view = portable_sdc.read_text()
            self.assertLess(len(view.splitlines()), 10000)
            self.assertEqual(view.count("set_clock_groups -asynchronous -allow_paths"), 1)
            self.assertEqual(view.count("set_max_delay "), 3)
            self.assertNotIn("-to $_sync_cell", view)
            modes = load_yaml((portable / "soc_overview/docs/soc_full_ir.yaml").read_text())["mode_map"]
            self.assertEqual(sum(len(m) for m in modes.values()), 24)
            try:
                import tkinter
            except ImportError:
                print("[SKIP] Tcl unavailable. Skipping portable SDC evaluation only.")
            else:
                def evaluate(script, mode):
                    tcl = tkinter.Tcl()
                    tcl.setvar("CRG_MODE", mode)
                    tcl.eval("""
                        foreach cmd {get_ports get_clocks get_cells} {
                            proc $cmd {args} {return [lindex $args end]}
                        }
                        proc get_pins {args} {
                            if {[lsearch -exact $args -of_objects] >= 0} {return [lindex $args 2]}
                            return [lindex $args end]
                        }
                        foreach cmd {set_case_analysis set_clock_sense set_sense set_false_path
                                     set_input_delay set_output_delay} {proc $cmd {args} {}}
                        proc all_clocks {} {return {clk vclk_async_rst}}
                        proc remove_from_collection {items excl} {return [lsearch -all -inline -not -exact $items $excl]}
                        proc sizeof_collection {items} {return [llength $items]}
                    """)
                    periods, generated, pairs, bounds = {}, {}, Counter(), {}

                    def clock(*args):
                        periods[args[args.index("-name")+1]] = float(args[args.index("-period")+1])
                        return ""

                    def derived(*args):
                        key = args[args.index("-name")+1]
                        master = args[args.index("-master_clock")+1]
                        kind = "-edges" if "-edges" in args else "-divide_by"
                        generated[key] = (master, kind, args[args.index(kind)+1])
                        return ""

                    def groups(*args):
                        if "-allow_paths" in args:
                            members = [tcl.splitlist(args[i+1]) for i, arg in enumerate(args) if arg == "-group"]
                            for x, y in permutations(members, 2):
                                pairs.update(product(x, y))
                        return ""

                    def delay(value, *args):
                        if "-through" in args or args[args.index("-from")+1].find("div_tx_buf") >= 0:
                            bounds[args] = float(value)
                        return ""

                    for cmd, func in (("create_clock", clock), ("create_generated_clock", derived),
                                      ("set_clock_groups", groups), ("set_max_delay", delay)):
                        tcl.createcommand(cmd, func)
                    tcl.eval(script)
                    return periods, generated, pairs, bounds

                for mode in ["", *modes]:
                    suffix = "mode_" + mode.lower() if mode else "func"
                    legacy = (out_dir / f"soc_overview/sdc/soc_full_{suffix}.sdc").read_text()
                    periods, clocks, pairs, bounds = evaluate(view, mode)
                    roots, expected, async_pairs, delays = evaluate(legacy, mode)
                    self.assertTrue(clocks and pairs and bounds, suffix)
                    self.assertEqual(clocks, expected, suffix)
                    self.assertEqual(pairs, async_pairs, suffix)
                    for actual, reference in ((periods, roots), (bounds, delays)):
                        self.assertEqual(actual.keys(), reference.keys(), suffix)
                        for key, val in reference.items():
                            self.assertAlmostEqual(actual[key], val, delta=1e-4, msg=suffix)

            # 1. Verify full-chip YAML IR (NO JSON snapshot!)
            ov_dir = out_dir / "soc_overview"
            full_ir_path = ov_dir / "docs" / "soc_full_ir.yaml"
            self.assertTrue(full_ir_path.exists())
            self.assertEqual(list(out_dir.rglob("*_spec_snapshot.json")), [])
            ir = load_yaml(full_ir_path.read_text(encoding="utf-8"))
            self.assertEqual(ir["schema_version"], "2.0")
            self.assertEqual(ir["summary"]["crg_instances"], 12)
            self.assertEqual(ir["summary"]["unique_rtl_modules"], 7)
            self.assertGreaterEqual(ir["summary"]["total_clk_nodes"], 320)
            self.assertGreaterEqual(ir["summary"]["total_rst_nodes"], 150)
            self.assertGreaterEqual(ir["summary"]["total_plls"], 12)
            self.assertEqual(ir["summary"]["total_mode_profiles"], 24)

            # Verify cross-CRG port aliasing preserved in IR
            aliased = [lk for lk in ir["cross_links"] if lk["src_signal"] != lk["dst_signal"]]
            self.assertGreaterEqual(len(aliased), 10)
            self.assertTrue(any(lk["dst_crg"] == "cpu_cls3_crg" and lk["src_signal"] == "clk_cls3_ref" and lk["dst_signal"] == "clk_cls_ref" for lk in aliased))
            self.assertTrue(any(lk["dst_crg"] == "isp_leaf_crg" and lk["src_crg"] == "media_isp_crg" and lk["src_signal"] == "clk_isp_root" for lk in aliased))

            # 2. Verify deduplicated RTL modules (7 unique dirs, NOT 12!) & filelist
            rtl_dirs = sorted(p.name for p in out_dir.iterdir() if p.is_dir() and p.name != "soc_overview")
            self.assertEqual(len(rtl_dirs), 7, f"Expected 7 deduplicated RTL module dirs, got {rtl_dirs}")
            fl_txt = (ov_dir / "rtl" / "soc_full_crg_filelist.f").read_text(encoding="utf-8")
            self.assertEqual(fl_txt.count("cpu_cluster_crg.sv"), 1)
            self.assertEqual(fl_txt.count("npu_core_crg.sv"), 1)
            self.assertEqual(fl_txt.count("ddr_ch_crg.sv"), 1)

            # 3. Verify aggregated full-chip SystemRDL (`soc_crg_top.rdl`)
            top_rdl_p = ov_dir / "csr" / "soc_crg_top.rdl"
            self.assertTrue(top_rdl_p.exists())
            top_rdl = top_rdl_p.read_text(encoding="utf-8")
            self.assertEqual(top_rdl.count("`include "), 7)
            self.assertEqual(top_rdl.count("cpu_cluster_crg_csr cpu_cls"), 4)
            self.assertEqual(top_rdl.count("npu_core_crg_csr npu"), 2)
            self.assertEqual(top_rdl.count("ddr_ch_crg_csr ddr"), 2)
            self.assertIn("isp_leaf_crg_csr isp_leaf_crg @ 0x400A0000;", top_rdl)
            self.assertEqual(top_rdl.count("{"), top_rdl.count("}"))

            # Verify 32-bit CSR chunking on 40+ PERI clocks (`CLK_EN_PERI` + `CLK_EN_PERI_1`)
            peri_rdl = (out_dir / "peri_io_crg" / "csr" / "peri_io_crg_csr.rdl").read_text(encoding="utf-8")
            self.assertIn("CLK_EN_PERI @", peri_rdl)
            self.assertIn("CLK_EN_PERI_1 @", peri_rdl)
            self.assertIn("SW_RST_PERI @", peri_rdl)
            self.assertIn("SW_RST_PERI_1 @", peri_rdl)

            # 4. Verify FW Programming Sequences in docs
            top_spec = (out_dir / "top_crg" / "docs" / "top_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("## Firmware Programming Sequences (Bring-Up Guide)", top_spec)
            self.assertIn("RST_CAUSE_CLR", top_spec)
            self.assertIn("SYNC_DIV_CTRL_NOC_FAB", top_spec)
            cpu_spec = (out_dir / "cpu_cluster_crg" / "docs" / "cpu_cluster_crg_spec.md").read_text(encoding="utf-8")
            self.assertIn("Operating Modes & Frequency Matrix", cpu_spec)
            self.assertIn("`pll_cpu`=2400 MHz", cpu_spec)

            # 5. Verify Pure Standard SDC 2.2 across 12 CRG instances (7 unique RTL modules, ZERO crg_sdc_utils.tcl!)
            func_sdc = (ov_dir / "sdc" / "soc_full_func.sdc").read_text(encoding="utf-8")
            self.assertFalse((ov_dir / "sdc" / "crg_sdc_utils.tcl").exists())
            self.assertFalse((ov_dir / "sdc" / "clk_name_map.tcl").exists())
            self.assertIn("(12 CRG instance(s), scope=soc_full)", func_sdc)
            self.assertFalse((ov_dir / "sdc" / "soc_full_top_integ.tcl").exists())
            self.assertNotIn("CRG_HIER_", func_sdc)
            self.assertIn("set CRG_ALL_CLKS [list ", func_sdc)
            for k in range(4):
                self.assertIn(f'create_clock -name cpu_cls{k}_crg_pll_cpu ', func_sdc)
                self.assertIn(f'[get_pins "u_cpu_cls{k}/u_crg/pll_cpu"]', func_sdc)
            # Topological order: media_isp_crg MUST appear before isp_leaf_crg!
            self.assertLess(func_sdc.index("CRG Instance: media_isp_crg"), func_sdc.index("CRG Instance: isp_leaf_crg"))
            total_block_clks = len(re.findall(r"\bcreate_(?:generated_)?clock\b", func_sdc))
            self.assertGreaterEqual(total_block_clks, 70)
            # 8 unique block MMMC Mode SDCs (4 CPU + 4 NPU) + 5 full-chip union MMMC Mode SDCs (lp, mid, eco, nom, turbo)!
            cpu_modes = list((out_dir / "cpu_cluster_crg" / "sdc").glob("*_mode_*.sdc"))
            npu_modes = list((out_dir / "npu_core_crg" / "sdc").glob("*_mode_*.sdc"))
            self.assertEqual(len(cpu_modes), 4)
            self.assertEqual(len(npu_modes), 4)
            full_modes = sorted(p.name for p in (ov_dir / "sdc").glob("soc_full_mode_*.sdc"))
            self.assertEqual(
                full_modes,
                [
                    "soc_full_mode_eco.sdc",
                    "soc_full_mode_lp.sdc",
                    "soc_full_mode_mid.sdc",
                    "soc_full_mode_nom.sdc",
                    "soc_full_mode_turbo.sdc",
                ],
            )
            full_nom = (ov_dir / "sdc" / "soc_full_mode_nom.sdc").read_text(encoding="utf-8")
            for k in range(4):
                self.assertIn(f"create_clock -name cpu_cls{k}_crg_pll_cpu -period 0.4167 -waveform {{0.0000 0.2084}}", full_nom)
            for k in range(2):
                self.assertIn(f"create_clock -name npu{k}_crg_pll_npu -period 0.6250 -waveform {{0.0000 0.3125}}", full_nom)
            full_eco = (ov_dir / "sdc" / "soc_full_mode_eco.sdc").read_text(encoding="utf-8")
            self.assertIn("CRG Instance: npu0_crg (RTL: npu_core_crg, SUBSYS/NPU | Mode: ECO (720 mV))", full_eco)
            self.assertIn("CRG Instance: cpu_cls0_crg (RTL: cpu_cluster_crg, SUBSYS/CPU | Mode: nominal (default))", full_eco)

            # Strict standard SDC/Tcl lexical audit across EVERY generated SDC/Tcl file
            for p in list(out_dir.rglob("*.sdc")) + list(out_dir.rglob("*.tcl")):
                code = "\n".join(ln for ln in p.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("#"))
                self.assertEqual(code.count("{"), code.count("}"), f"Unbalanced braces in {p}")
                self.assertEqual(code.count("["), code.count("]"), f"Unbalanced brackets in {p}")
                self.assertNotIn("{*}", code.replace("{*}$_async_args", ""), p)
                if p.suffix == ".sdc":
                    for bad in ("eval ", "uplevel ", "get_attribute"):
                        self.assertNotIn(bad, code, f"Non-standard '{bad}' in {p}")
                    self.assertIsNone(re.search(r'get_pins\s+"[^"]*(?<!\\)\[\d+\]', code), f"Unescaped [0] in {p}")

            # 6. Verify 300+ Clock Large-Diagram Ergonomics (valid XML, bounded width, dynamic minScale)
            clk_svg_p = ov_dir / "diagram" / "soc_full_clock_tree.svg"
            rst_svg_p = ov_dir / "diagram" / "soc_full_reset_tree.svg"
            clk_html = (ov_dir / "diagram" / "soc_full_clock_tree.html").read_text(encoding="utf-8")
            root_svg = ET.parse(clk_svg_p).getroot()
            ET.parse(rst_svg_p)
            ET.parse(ov_dir / "diagram" / "soc_full_clock_tree.drawio")
            svg_w = float(root_svg.attrib["width"])
            self.assertLess(svg_w, 12000.0, f"300+ clock diagram width {svg_w}px exceeded capped bound!")
            self.assertNotIn("NaN", clk_svg_p.read_text(encoding="utf-8"))
            self.assertIn("minScale = Math.min(0.15", clk_html)

            # 7. Verilator -Wall lint on ALL 7 unique generated RTL modules!
            if shutil.which("verilator"):
                lib_files = [str(p) for p in sorted((_REPO_ROOT / "crg_lib").glob("*.sv"))]
                for mod in rtl_dirs:
                    rdl_txt = (out_dir / mod / "csr" / f"{mod}_csr.rdl").read_text(encoding="utf-8")
                    rtl_dir = out_dir / mod / "rtl"
                    top_sv_txt = (rtl_dir / f"{mod}.sv").read_text(encoding="utf-8")
                    csr = f"{mod}_csr"
                    in_fields: dict[str, set[str]] = {}
                    out_fields: dict[str, set[str]] = {}
                    for r, f in re.findall(r"hwif_in\.(\w+)\.(\w+)\.(?:next|hwset|hwclr)", top_sv_txt):
                        in_fields.setdefault(r, set()).add(f)
                    for r, f in re.findall(r"hwif_out\.(\w+)\.(\w+)\.(?:value|swmod)", top_sv_txt):
                        out_fields.setdefault(r, set()).add(f)
                    fwidths: dict[tuple[str, str], int] = {}
                    cur_reg = ""
                    for ln in rdl_txt.splitlines():
                        m_f = re.search(r"\}\s*(\w+)\[(\d+):(\d+)\];", ln)
                        m_r = re.search(r"name\s*=\s*\"(\w+)\";", ln)
                        if m_r:
                            cur_reg = m_r.group(1)
                        elif m_f and cur_reg:
                            fwidths[(cur_reg, m_f.group(1))] = int(m_f.group(2)) - int(m_f.group(3)) + 1

                    in_s, out_s, out_assigns = [], [], []
                    if "hwif_in.cold_arst_n" in top_sv_txt:
                        in_s.append("logic cold_arst_n;")
                    for r, flist in sorted(in_fields.items()):
                        fdefs = []
                        for f in sorted(flist):
                            w = fwidths.get((r, f), 1)
                            b = f"logic [{w-1}:0]" if w > 1 else "logic"
                            fdefs.append(f"struct packed {{ {b} next; logic hwset; logic hwclr; }} {f};")
                        in_s.append(f"struct packed {{ {' '.join(fdefs)} }} {r};")
                    for r, flist in sorted(out_fields.items()):
                        fdefs = []
                        for f in sorted(flist):
                            w = fwidths.get((r, f), 1)
                            b = f"logic [{w-1}:0]" if w > 1 else "logic"
                            fdefs.append(f"struct packed {{ {b} value; logic swmod; }} {f};")
                            out_assigns.append(f"hwif_out.{r}.{f}.value = '0; hwif_out.{r}.{f}.swmod = 1'b0;")
                        out_s.append(f"struct packed {{ {' '.join(fdefs)} }} {r};")
                    aw = 14 if mod == "peri_io_crg" else 12
                    p_pkg = tmp_dir / f"{csr}_pkg.sv"
                    p_csr = tmp_dir / f"{csr}.sv"
                    p_pkg.write_text(
                        f"package {csr}_pkg;\n"
                        f"  localparam int {csr.upper()}_MIN_ADDR_WIDTH = {aw};\n"
                        f"  typedef struct packed {{ {' '.join(in_s) if in_s else 'logic _d;'} }} {csr}__in_t;\n"
                        f"  typedef struct packed {{ {' '.join(out_s) if out_s else 'logic _d;'} }} {csr}__out_t;\n"
                        "endpackage\n",
                        encoding="utf-8",
                    )
                    p_csr.write_text(
                        "/* verilator lint_off UNUSEDSIGNAL */\n"
                        f"module {csr} (\n"
                        "  input logic clk, input logic arst_n, input logic s_apb_psel, input logic s_apb_penable,\n"
                        f"  input logic s_apb_pwrite, input logic [{aw-1}:0] s_apb_paddr, input logic [31:0] s_apb_pwdata,\n"
                        "  output logic s_apb_pready, output logic [31:0] s_apb_prdata, output logic s_apb_pslverr,\n"
                        f"  input {csr}_pkg::{csr}__in_t hwif_in, output {csr}_pkg::{csr}__out_t hwif_out\n"
                        ");\n"
                        "  assign s_apb_pready=1'b1; assign s_apb_prdata=32'h0; assign s_apb_pslverr=1'b0;\n"
                        "  always_comb begin\n" + "\n".join(out_assigns) + "\n  end\n"
                        "endmodule\n"
                        "/* verilator lint_on UNUSEDSIGNAL */\n",
                        encoding="utf-8",
                    )
                    res = subprocess.run(
                        [
                            "verilator", "--lint-only", "-Wall", f"-I{_REPO_ROOT / 'crg_lib'}",
                            *lib_files, str(p_pkg), str(p_csr),
                            str(rtl_dir / f"{mod}_clk_tree.sv"),
                            str(rtl_dir / f"{mod}_rst_tree.sv"),
                            str(rtl_dir / f"{mod}.sv"),
                            "--top-module", mod,
                        ],
                        capture_output=True, text=True,
                    )
                    self.assertEqual(res.returncode, 0, f"Verilator lint failed on stress module {mod}:\n{res.stderr}")
                    self.assertNotIn("%Warning", res.stderr, f"Verilator warnings on stress module {mod}:\n{res.stderr}")

            print(
                f"[STRESS PASS] 12 CRGs (7 RTL mods) | {ir['summary']['total_clk_nodes']} clks | "
                f"{ir['summary']['total_rst_nodes']} rsts | {total_block_clks} block SDC clks | "
                f"8 golden OPP SDCs | SVG width={svg_w:.0f}px | elapsed={elapsed:.2f}s"
            )


if __name__ == "__main__":
    unittest.main()
