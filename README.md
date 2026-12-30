<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/hero-light.svg">
    <img src="./assets/readme/hero-light.svg" width="100%" alt="soc_crg — One 3-sheet Excel or YAML specification compiled into hierarchical SystemVerilog CRG RTL, SystemRDL PeakRDL CSRs, static 3-dialect SDCs, and interactive clock/reset schematics">
  </picture>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-v2.2.2-0F172A?style=flat-square&labelColor=1E293B" alt="Version v2.2.2">
  <img src="https://img.shields.io/badge/Python-3.10%2B-2563EB?style=flat-square&labelColor=1E293B" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/RTL-SystemVerilog--2012-0D9488?style=flat-square&labelColor=1E293B" alt="SystemVerilog-2012">
  <img src="https://img.shields.io/badge/CSR-SystemRDL%202.0%20%7C%20PeakRDL-7C3AED?style=flat-square&labelColor=1E293B" alt="SystemRDL 2.0 and PeakRDL">
  <img src="https://img.shields.io/badge/SDC-Synopsys%20%7C%20Cadence%20%7C%20Vivado-0284C7?style=flat-square&labelColor=1E293B" alt="Synopsys, Cadence, and Vivado static SDC">
  <img src="https://img.shields.io/badge/crg__lib-23%20Primitives-BE123C?style=flat-square&labelColor=1E293B" alt="23 foundry-neutral crg_lib primitives">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-334155?style=flat-square&labelColor=1E293B" alt="MIT License"></a>
</p>

<p align="center">
  <a href="#visual-showcase">Visual Showcase</a> ·
  <a href="#architecture--pipeline">Architecture</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#core-capabilities">Capabilities</a> ·
  <a href="docs/USER_GUIDE.md">用户手册 (中文)</a> ·
  <a href="docs/USER_GUIDE_EN.md">User Guide (EN)</a> ·
  <a href="docs/DEVELOPER_GUIDE.md">Developer Guide</a>
</p>

**`soc_crg`** compiles a single 3-sheet Excel workbook (`.xlsx`) or Git-friendly YAML 1.2 spec into synchronized, tapeout-ready deliverables for hierarchical SoC clock and reset subsystems: SystemVerilog RTL, [`soc_csr_gen`](https://github.com/NuIIDEATH/soc_csr_gen) + PeakRDL CSRs (`APB3` / `APB4` / `AXI4-Lite`), compile-time static SDC/XDC constraints (`Synopsys` / `Cadence` / `Vivado`), backend/DFT/CDC scripts, opt-in SVA, and zero-CDN interactive diagrams.

## Architecture & Pipeline

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/pipeline-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/pipeline-light.svg">
    <img src="./assets/readme/pipeline-light.svg" width="100%" alt="soc_crg compilation pipeline from 3-sheet Excel or YAML SSOT through multi-CRG DAG stitching, DVFS solver, and DRC gate to RTL, CSRs, static 3-dialect SDCs, PnR/DFT, CDC/RDC, and interactive diagrams">
  </picture>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/readme/channel-architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="./assets/readme/channel-architecture-light.svg">
    <img src="./assets/readme/channel-architecture-light.svg" width="100%" alt="Strict clock channel stage order (GF-MUX to DIV to ICG/CBC to OCC last), settled status guarantees, and static ETM pruning anchors in Manifest v1.2">
  </picture>
</p>

## Visual Showcase

Generated directly from the included 5-instance dual-CPU hierarchical example ([`examples/hierarchical/top_crg.xlsx`](examples/hierarchical/top_crg.xlsx), `--run-peakrdl`, zero external CDN):

| 3-Sheet Excel Input — `1_Overview` (`[SUB_CRGS]` & Sources) | 3-Sheet Excel Input — `2_Clock_Tree` (MUX / DIV / ICG / OCC & DVFS) |
| :---: | :---: |
| ![Excel Input 1_Overview](docs/images/excel_input_overview.png) | ![Excel Input 2_Clock_Tree](docs/images/excel_input_clock_tree.png) |

| Full-Chip Interactive Clock Tree (`TURBO` DVFS) | Subsystem DVFS (`LP` Mode) + CSR Overlay & Inspector |
| :---: | :---: |
| ![Full-Chip Interactive Clock Tree](docs/images/soc_clock_tree_interactive.png) | ![CPU Subsystem Clock Tree in LP DVFS Mode](docs/images/cpu_clock_tree_dvfs_lp.png) |

| Interactive Reset Tree & Cold-POR `RST_CAUSE` | Offline CSR Address Map & Trace Workbench (`soc_csr_gen`) |
| :---: | :---: |
| ![Top CRG Interactive Reset Tree](docs/images/soc_reset_tree_interactive.png) | ![Offline CSR HTML with Trace Workbench](docs/images/soc_csr_workbench.png) |

## Quick Start

Requires **Python 3.10+** (3.12 recommended) and [`uv`](https://docs.astral.sh/uv/).

```bash
# 1. Install dependencies (including soc_csr_gen & PeakRDL)
uv sync && source .venv/bin/activate

# 2. Hierarchical 5-instance SoC (dual CPU clusters, NPU, PERI under TOP)
python tools/crg_gen.py examples/hierarchical/top_crg.xlsx --run-peakrdl -o output/demo-xlsx

# Equivalent Git-friendly YAML SSOT entry
python tools/crg_gen.py examples/hierarchical/top_crg.yaml --run-peakrdl -o output/demo-yaml

# 3. Standalone subsystem build
python tools/crg_gen.py examples/subsys_npu_crg.xlsx --run-peakrdl -o output/standalone_npu
```

### Usage Overview

- **Output Layout**: Every build writes aligned `rtl/`, `csr/`, `sdc/{synopsys,cadence,vivado}/`, `constraints/`, `dv/`, `diagram/`, `docs/`, and normalized `specs/` snapshots (both `.yaml` and `.xlsx`; input paths are never overwritten). See the [example instance map](examples/README.md) for hierarchy paths and APB offsets.
- **Timing Loading**: Source one static default or mode SDC per timing corner from `sdc/<dialect>/modes/` (`*_core.sdc` with `CRG_HIER_PREFIX` for top-level integration, `*_standalone.sdc` for standalone checks; Vivado always uses `read_xdc -unmanaged`).
- **Synthesis & PnR**: Source `constraints/*_dont_touch.tcl` after elaboration and again after mapping; source `constraints/*_cts_*.tcl` during PnR/CTS after clocks are built. Use `rtl/crg_filelist.f` (or `*_abs.f` from external working directories).
- **CDC / DFT / SVA**: Load `constraints/*_vc_spyglass.tcl` or `*_jaspergold_cdc.tcl` (waiver templates stay commented and unloaded); load `sdc/<dialect>/dft_modes/*.sdc` + `*_dft_nonscan.tcl` for DFT; pass `+define+CRG_SVA_AUTO_BIND` to opt into the 10-category SVA suite.

<details>
<summary>More CLI flags, IR ABI diff, and artifact checker</summary>

```bash
# Fast DRC check (machine-readable JSON for CI / AI agents)
python tools/crg_gen.py examples/hierarchical/top_crg.yaml --check-only --json-report

# Scaffold a minimal valid YAML spec or print the LLM schema contract
python tools/crg_gen.py --init-yaml my_crg.yaml
python tools/crg_gen.py --print-contract

# Audit ABI, CSR, and SDC clock drift between two *_ir.yaml snapshots
python tools/crg_diff.py old_ir.yaml new_ir.yaml --fail-on-breaking

# Cross-verify RTL lint, SVA bindings, static 3-dialect SDCs, ETM anchors, and Manifest v1.2
python tools/verify_artifacts.py output/demo-yaml
```

Key flags: `--no-recurse`, `--no-export-specs`, `--export-yaml <dir>`, `--export-xlsx <dir>`, `--mux-policy <POL>`, `--hier <prefix>`, `--cdc-constraint-mode layered|strict-async`, `--cdc-strict-audit`, `--no-emit-manifest`, `--crg-lib-rel <path>`.

</details>

## Core Capabilities

### 3-Sheet Excel & YAML SSOT
- **Decoupled Clock & Reset Trees**: Supports `1:1`, `1:N`, `N:1`, and `1:N` CBC reset-to-clock fan-out across three English sheets (`1_Overview`, `2_Clock_Tree`, `3_Reset_Tree`) with live dropdowns, auto-calculated DVFS frequencies, and lossless YAML 1.2 round-trip.
- **Hierarchical Multi-Instance Mounting**: Repeat any child spec in `[SUB_CRGS]` with distinct `Mount ID`, `Hier Path`, `APB Offset`, and `Port Map` to share one RTL/RDL module across multiple clusters (e.g., dual CPU). Supports bidirectional signal-level DAG stitching and 3+ level cross-hierarchy DVFS re-solving.

### Foundry-Neutral Silicon Hardware (`crg_lib/`, 23 Primitives)
- **Zero-Friction PDK Porting**: Switches cleanly between behavioral simulation, `CRG_TECH_ASIC_STD`, `CRG_TECH_FPGA`, and `CRG_TECH_DFT_OCC` using neutral placeholder cell names (`TECH_CLK_ICG`, `TECH_CLK_BUF`, `TECH_CDC_SYNC2_ARST/ASET`, etc.).
- **Glitch-Free & Deadlock-Safe**: Strict `GF_MUX -> DIV / SYNC_DIV / CLKEN -> ICG / CBC -> OCC` stage order, 4-mode `CBC` (`SYNC`, `ASYNC_PASS`, `CBC_ASYNC`, `CBC_SYNC_CLKON`), 2-FF lock-gated PLLs, and cold-POR `RST_CAUSE` latches.
- **Paired Settled Status Registers**: `CLK_EN_STATUS_<SUBSYS>` and `RST_STATUS_<SUBSYS>` sample 1-cycle settled flip-flop outputs in the target clock/CBC domain before synchronizing to APB — polling `== 0` guarantees zero subsequent clock edges before power-down or isolation.

### Native CSRs via `soc_csr_gen` + PeakRDL
- **Multi-Bus & SoC-Managed Addressing**: Emits SystemRDL 2.0, styled Block/Map Excel sheets, and (`--run-peakrdl`) `apb3-flat` / `apb4-flat` / `axi4-lite-flat` CSR RTL, `*_hwif.rpt`, UVM RAL, C headers, IP-XACT, and a single-file offline HTML Trace Workbench.
- **Lock-Free Atomic Control**: Hardware W1S/W1C `_SET` / `_CLR` strobes, ECO `reg_offset` / `bit:N` locking, cold-POR vs. warm-reset register separation, and optional `apb_base_addr` omission for top-level SoC address management.

### Static 3-Dialect SDC, ETM Anchors & Signoff Handoff
- **Compile-Time Static SDC/XDC**: Simultaneously emits `synopsys/`, `cadence/`, and `vivado/` (`read_xdc -unmanaged`) default/mode `*_core.sdc` & `*_standalone.sdc` plus 5 static DFT mode files (`stuckat_shift`, `stuckat_capture`, `atspeed_shift`, `atspeed_capture`, `mbist`) with zero runtime Tcl `proc`/`foreach`/`switch`.
- **Zero-Regex ETM Pruning & Manifest v1.2**: Non-nested `# @crg_inst_begin/end`, `# @crg_ext_root_begin/end`, `# @crg_shared_root_begin/end`, and `# @crg_hw_req_cross_begin/end` anchors pair with `<scope>_sdc_manifest.yaml` (v1.2: `crg_instances`, per-mode `inst_clocks` / `shared_root_clocks` with `period_ns` + `duty_cycle`, 3-way clock conservation, and YAML-only `hw_req_src_clk` bit-exact vector CDC closure).
- **Complete Backend, CDC & Verification Collateral**: Generates `*_dont_touch.tcl`, standalone `*_cts_innovus.tcl`, `*_dft_nonscan.tcl`, `*_dft_handoff.yaml`, `*_upf_handoff.yaml`, VC SpyGlass & JasperGold CDC/RDC scripts with commented instance-level waiver templates, and 10-category opt-in auto-bind SVA (`+define+CRG_SVA_AUTO_BIND`).

## Documentation

| Document | Scope |
| :--- | :--- |
| [USER_GUIDE.md](docs/USER_GUIDE.md) · [USER_GUIDE_EN.md](docs/USER_GUIDE_EN.md) | Complete spec reference, CLI options, STA/DFT/CDC/FW workflows, and DRC FAQ |
| [DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) · [DEVELOPER_GUIDE_EN.md](docs/DEVELOPER_GUIDE_EN.md) | Compiler pipeline, IR dataclasses, naming contracts, foundry porting, and extensions |
| [CRG_LLM_YAML_CONTRACT.md](docs/CRG_LLM_YAML_CONTRACT.md) | Strict YAML 1.2 key whitelist and enum contract for AI agents |
| [examples/README.md](examples/README.md) | 5-instance hierarchical SoC instance map, hierarchy paths, and APB addresses |

## License & Ownership

The toolchain (`tools/`, `crg_lib/`, `tests/`, `examples/`, `docs/`) is licensed under the **MIT License** — see [LICENSE](LICENSE).

**Generated Deliverables**: All RTL (`.sv`), SystemRDL (`.rdl`), SDC/Tcl constraints, diagrams, and documentation generated from your specifications are **100% owned by you** and are not subject to the toolchain's license terms.
