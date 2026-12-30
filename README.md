# SoC CRG Automation Toolchain (v2.2.2)

Production-grade Clock & Reset Generator (CRG) automation toolchain for hierarchical SoCs.
The generator uses Python 3.10+ with [`soc_csr_gen`](https://github.com/NuIIDEATH/soc_csr_gen) (`csr-gen`) for SystemRDL 2.0 emission and in-process PeakRDL compilation. It produces SystemVerilog RTL, SystemRDL 2.0 register definitions, APB3/APB4/AXI4-Lite CSR RTL + `*_hwif.rpt`, UVM RAL, C headers, single-file offline interactive CSR HTML, IP-XACT, static 3-dialect SDC 2.2 / Vivado XDC constraints + v1.2 manifests, synthesis/CTS/CDC/RDC/DFT scripts, and interactive diagrams.

## Visual Preview

From 3-sheet Excel SSOT input to interactive RTL/CSR/Diagram deliverables ([`examples/hierarchical/top_crg.xlsx`](examples/hierarchical/top_crg.xlsx), 5-instance dual-CPU SoC, `--run-peakrdl`, zero external CDN):

| Excel Input — `1_Overview` (`[SUB_CRGS]` / `[CLK_SOURCES]` / `[RST_SOURCES]`) | Excel Input — `2_Clock_Tree` (MUX / DIV / ICG / OCC & DVFS Modes) |
| :---: | :---: |
| ![Excel Input 1_Overview](docs/images/excel_input_overview.png) | ![Excel Input 2_Clock_Tree](docs/images/excel_input_clock_tree.png) |

| Full-Chip Interactive Clock Tree (`TURBO` DVFS) | Subsystem DVFS (`LP` Mode) + CSR Overlay & Inspector |
| :---: | :---: |
| ![Full-Chip Interactive Clock Tree](docs/images/soc_clock_tree_interactive.png) | ![CPU Subsystem Clock Tree in LP DVFS Mode](docs/images/cpu_clock_tree_dvfs_lp.png) |

| Interactive Reset Tree & Cold-POR `RST_CAUSE` | Offline CSR Address Map & Trace Workbench (`soc_csr_gen` v1.1) |
| :---: | :---: |
| ![Top CRG Interactive Reset Tree](docs/images/soc_reset_tree_interactive.png) | ![Offline CSR HTML with Trace Workbench v2](docs/images/soc_csr_workbench.png) |

## 3-Sheet XLSX & YAML SSOT Specification

Clock and reset topologies stay cleanly decoupled (supporting 1:1, 1:N, N:1, and 1:N CBC fan-out) across three compact English sheets with native XLSX data-validation dropdowns (losslessly convertible to/from Git-friendly YAML 1.2):

1. **`1_Overview`**:
   - **`[CONFIG]`**: CDC timing (`cdc_constraint_mode`, `cdc_default_max_delay`, `cdc_sync_margin`, `cdc_target_flow`), module identity (`module_name`, `crg_role`, `subsys_name`), hierarchy (`block_hier`, `crg_hier`, `hier_instance`), CSR bus & window (`csr_cpuif`, `apb_base_addr`, `apb_addr_width`, `apb_data_width`, `apb_clk_name`, `apb_rst_name`, `por_rst_name`), STA/DFT/CDC/Status/Safety controls (`default_mux_policy`, `dft_occ_mode`, `auto_clk_anchor`, `enable_clk_obs`, `enable_clk_en_status`, `enable_rst_status`, `cdc_sync_stages`, `export_hw_status`, `rst_mask_mode`, `asil_level`).
   - **`[CLK_SOURCES]`**: `OSC`, `PLL`, `LOCAL_PLL`, `TOP_IN`, `PAD`, `SCAN` with max frequency, duty cycle, async group, `from_crg`, optional `source_pin`, and `has_lock` lock-gating control.
   - **`[RST_SOURCES]`**: `POR`, `EXT`, `WDT`, `DBG`, `SW_GLB`, `TOP_IN` with active polarity, maskability (`RST_MASK`), and cold-POR reset-cause recording (`RST_CAUSE`).
   - **`[MODES]`**: Operating Mode / voltage corners (`Mode Name | Voltage (mV) | Sub Modes | Description`), supporting cross-CRG `Sub Modes` mapping by `crg_id`, `mount_id`, `module_name`, or unique `subsys_name` (blank matches same name or inherits pass-through mode across 3+ hierarchy levels).
   - **`[SUB_CRGS]`** supports one row per child instance. Repeat the same spec file with distinct mount IDs, hierarchy paths and APB offsets. See the [dual CPU example](examples/README.md).
   - **`[CLOCK_GROUPS]`**: Optional explicit `ASYNC` / `LOGICAL_EXCL` / `PHYSICAL_EXCL` SDC overrides.
2. **`2_Clock_Tree`**:
   - One row per logical clock channel (`parent -> MUX/GF_MUX -> DIV/SYNC_DIV/CLKEN/INV -> ICG -> OCC`), with **OCC placed last** so At-Speed capture bursts are never swallowed by downstream dividers or gates.
   - Clean two-column divider syntax: **`Div Type`** (`NONE`, `INT`, `ICG`, `SYNC_ICG`, `SYNC_50DUTY`, `CLKEN`, `CLKEN_ALIGN`, `INV`) + **`Div Ratio`** (fixed `3` or dynamic `2-8 4`), per-MUX **`MUX Policy`** (`LOCK_MAX`, `LOCK_FIRST`, `EXPAND`, `LOCK:<src>`, `<p1>,<p2>`), optional **`hw_clk_ack`** hardware clock-active acknowledge, auto-calculated **`Default Freq`**, and dynamic **`Mode: <NAME>`** clickable dropdown columns.
3. **`3_Reset_Tree`**:
   - Independent reset hierarchy supporting 4 IP-adaptation modes (`SYNC`, `ASYNC_PASS`, `CBC_ASYNC`, `CBC_SYNC_CLKON`), per-node **`active_low`** polarity (supporting Active-High PHY resets), multi-clock `1:N` CBC gating (`crg_cbc #(.NUM_CLKS(N))`), and automatic post-ICG OCC resolution.

## Hardware, V2.2 Features & EDA Signoff Architecture

- **23-Module Foundry-Neutral `crg_lib/`**: Behavioral, FPGA (`CRG_TECH_FPGA`), ASIC standard-cell (`CRG_TECH_ASIC_STD`), and DFT OCC (`CRG_TECH_DFT_OCC`) wrappers using neutral placeholder cell names (`TECH_CLK_ICG`, `TECH_CLK_BUF`, `TECH_CLK_INV`, `TECH_CLK_AND2`, `TECH_CLK_OR2`, `TECH_CLK_MUX2`, `TECH_RST_MUX2`, `TECH_RST_AND2`, `TECH_RST_OR2`, `TECH_CDC_SYNC2_ARST`, `TECH_CDC_SYNC2_ASET`, `TECH_RST_SYNC_FF`) for clean open-source distribution and zero-friction PDK porting:
  - ICGs (`crg_icg`, `crg_icg_sync`), glitch-free N-way clock muxes (`crg_clk_mux_n`), dedicated clock/reset leaf wrappers (`crg_clk_buf`, `crg_clk_inv`, `crg_clk_and2`, `crg_clk_or2`, `crg_rst_and2`, `crg_rst_or2`, `crg_dft_clk_mux`, `crg_dft_rst_mux`), lookahead glitch-free integer dividers (`crg_clk_div_int`, `crg_clk_div_fixed`), phase-aligned synchronous divider groups (`crg_sync_div_grp`), synchronous enable-pulse dividers (`crg_clken_gen`), glitch-free CBC (`crg_cbc`), 2-FF lock-gated PLL gate (`crg_pll_gate`), configurable OCC (`dft_occ_mode`: `PLACEHOLDER` `crg_occ_stub` / `INTERNAL` `crg_occ` / `EXTERNAL`), clock observation monitor (`crg_clk_obs`), reset synchronizer (`crg_rst_sync`), and pure single-async-reset DFF + 2-FF synchronizer cold-POR reset-cause latch (`crg_rst_cause`).
- **Cross-Hierarchy DVFS Solver (Scheme A Re-Solve & Upstream-OFF Closure)**:
  - Propagates upstream `TOP_IN` frequencies and upstream `OFF` gates across 3+ CRG levels in topological order (synthesizing `inherited` pass-through modes for intermediate CRGs without `[MODES]`), automatically re-solving downstream `div_overrides` / `mux_locks` in `soc_stitch.py` while keeping standalone per-block `resolved_modes` completely unpolluted.
  - Emits `[WARN]` on divider/mux re-solves and unmapped orphan sub-CRG modes; fails loudly on unachievable explicit targets over upstream-gated clocks.
- **`soc_csr_gen` + PeakRDL-regblock Native SystemRDL 2.0 CSRs & Settled Status Pairs**:
  - Delegates SystemRDL 2.0 emission (`csr_gen.models.BlockIR` + `csr_gen.emitter.emit_block_rdl`), styled CSR Block/Map Excel export (`csr/<mod>_csr.xlsx`, `soc_overview/csr/soc_crg_top.xlsx`), and in-process PeakRDL compilation (`--run-peakrdl`: `apb3-flat` / `apb4-flat` / `axi4-lite-flat` RTL + `*_hwif.rpt`, UVM RAL, C headers, single-file offline interactive HTML via `csr_gen.offline_html`, and IP-XACT) directly to [`soc_csr_gen`](https://github.com/NuIIDEATH/soc_csr_gen).
  - Supports optional `apb_base_addr` (omit to delegate global base addresses to an upper-level `soc_csr_gen` SoC Map sheet while keeping block-internal register offsets auto-allocated / ECO-pinnable).
  - Lock-free atomic W1S/W1C `_SET` / `_CLR` strobes (`singlepulse` -> `hwset`/`hwclr`), cold-POR `cold_arst_n` separation (`activelow; async;`), pinned `reg_offset`, standalone `csr/gen_csr.sh` fallback, and full-chip aggregated `soc_overview/csr/soc_crg_top.rdl`.
  - **Paired Settled Status Registers (default `Y`)**: `CLK_EN_STATUS_<SUBSYS>` (`enable_clk_en_status`) & `RST_STATUS_<SUBSYS>` (`enable_rst_status`) sample a 1-cycle settled FF Q-pin in the target clock/CBC domain and synchronize via `crg_cdc_sync` (`cdc_sync_stages=2..4`) into APB — matching `CLK_EN_<SUBSYS>` / `SW_RST_<SUBSYS>` bit-for-bit (including ECO `bit:N` locks) so polling `== 0` guarantees zero subsequent clock edges before power-down/ISO and `== 1` confirms reset deassertion.
  - **Signal-Level Bidirectional DAG & HW Integration**: Signal-level DAG stitching supports bidirectional Top $\leftrightarrow$ PHY/Sub-CRG clocks/resets (e.g. PHY-recovered clocks returning to Top CRG) and `clk_obs_out` cascading, plus optional `export_hw_status` (PMU/GIC hardware status pins) and cross-CRG DFT port consistency DRC.
- **Compile-Time Static 3-Dialect SDC (`synopsys` / `cadence` / `vivado`), ETM Anchors & Manifest v1.2**
  - Emits fully static per-dialect SDCs under `sdc/{synopsys,cadence,vivado}/modes/<scope>_{default|mode_<m>}_{core|standalone}.sdc` and 5 static DFT mode files under `sdc/{synopsys,cadence,vivado}/dft_modes/<scope>_dft_{stuckat_shift,stuckat_capture,atspeed_shift,atspeed_capture,mbist}.sdc` (plus bare-module `<mod>_dft_<mode>_standalone.sdc` for standalone blocks; zero `proc`/`foreach`/`switch`/`::CRG_*`/`$_view`), parameterized only by `CRG_HIER_PREFIX` / `CRG_BLK_HIER_PREFIX` (`# @crg_preamble_begin`..`# @crg_preamble_end`). Vivado XDC files unconditionally document `read_xdc -unmanaged`.
  - **Zero-Regex ETM Pruning Anchors & `hw_req_src_clk` CDC Closure**: Wraps per-CRG constraints in non-nested `# @crg_inst_begin/end <crg_id> <rel_hier>`, lifts Partial-Stitch external roots (`# @crg_ext_root_begin/end`), shared roots (`# @crg_shared_root_begin/end`), and cross-CRG `hw_req` CDC (`# @crg_hw_req_cross_begin/end`) to the container top level, and supports YAML-only `hw_req_src_clk` with bit-exact vector synchronizer expansion (`crg_sync_div_grp` LSB-first, `crg_cbc` MSB-first).
  - `<scope>_sdc_manifest.yaml` (schema `1.2`) exports `crg_instances`, per-mode snapshots (`default_view` + `modes[]`: `clock_periods_ns`, `clock_sources`, `output_clocks`, `domains`, `inst_clocks`, `hw_req_dst_clocks`, `external_boundary_clocks`, `shared_root_clocks` with `period_ns`/`duty_cycle`/`target_kind`, `exclusive_pairs`, `explicit_async_pairs`, `gated_off_outputs`, `output_periods_ns`, `clken_ratios`, `clken_parent_clocks`), `domain_metadata`, `hw_req_inputs` (`crg_id`, `resolved_in_crg`, `bit_index`, `data_pin_suffixes`, `sync_inst_variants`), `reset_inputs`, `internal_cdc_pairs`, and `artifacts.sdc.dialects`. Use `--no-emit-manifest` to omit it; `<scope>_vc_cdc.sdc` remains unchanged for CDC/RDC signoff.
  - **Implementation and test** — `*_dont_touch.tcl` protects clock and reset boundaries, while `*_cts_innovus.tcl` provides standalone PnR/CTS skew groups and ignore pins. DFT handoff provides `*_dft_nonscan.tcl`, `*_dft_handoff.yaml`, and the 5 static `dft_modes/*.sdc` files (`# @dft_scan_en` tagged). Separate files describe power domains and CDC/RDC checks.
  - **Zero-Intrusive Auto SVA (`dv/<mod>_sva.sv` & `<mod>_sva.f`)**: 10 categories of concurrent assertions & coverage (`GF_MUX` `$onehot0`, MUX OOB clamp, dynamic divider CDC stability/clamp, CBC clock-gate/reset protocol, `RST_CAUSE` stickiness, `RST_MASK` masking, APB OOB/X-guard, PLL lock-gate zero-leakage, `CLK_EN_STATUS_*` physical stop safety, `RST_STATUS_*` settled consistency) guarded by `` `ifndef SYNTHESIS `` / `` `ifndef VERILATOR ``, with opt-in `bind` gated by `` `ifdef CRG_SVA_AUTO_BIND `` (disabled by default; excluded from synthesis `crg_filelist.f`).
- **Interactive Schematics, Per-Mode DVFS SVGs & CSR Overlay**:
  - Non-Graphviz SVG/HTML (`*_clock_tree.html`, `*_reset_tree.html`) + editable `.drawio` files with `#layer-edges-active` anti-occlusion wire elevation, **interactive `Operating Mode (DVFS)` live switcher** (`MAX` + every Mode with live frequency/`OFF`/MUX-pruning updates and per-node DVFS table), **one-click `CSR Overlay` register tag toggle** + structured Inspector (`CSR Control Regs`, `CSR Status Regs (RO)`, `SW Control Sequence`), and **standalone per-mode static SVGs** (`<mod>_clock_tree_mode_<m>.svg`, `<scope>_clock_tree_mode_<m>.svg`).
- **Top-Level Interface SSOT Documentation & YAML IR**:
  - Single-source-of-truth `collect_top_ports(crg)` drives both `<mod>.sv` port declarations and `<mod>_spec.md` `## Top-Level Interface Specification` (8 categorized tables + aligned `DFT 6-Mode Pin Truth Table` including `MBIST`), `<scope>_overview.md` `## 6. Top-Level SoC Boundary & Integration Interfaces` (boundary pins, shared DFT/OCC chain, per-instance APB windows, internal harness checklist), and `*_ir.yaml` (`top_ports`, `mode_map`, `boundary_ports`).
- **Verification Suite**: Built-in DRCs, Verilator `-Wall` lint (behavioral + `CRG_TECH_ASIC_STD` + `CRG_TECH_FPGA` + `CRG_TECH_DFT_OCC` + real PeakRDL `*_csr.sv`), live `tb/tb_crg_lib.sv` & end-to-end top-CRG APB simulation, and a **12-CRG / 7-module / 323-clock / 153-reset flagship stress test** (`tests/test_large_soc_stress.py`).

## Quick Start

```bash
# 0. Install soc_csr_gen (PeakRDL wrapper & plugins) into local .venv (Python 3.12 recommended)
uv sync && source .venv/bin/activate
# Optional formal checks with system-installed sby, yosys and z3
# uv sync --group formal && source .venv/bin/activate

# 1. Optional: regenerate both flat and hierarchical examples (overwrites example specs)
python examples/create_example_soc.py

# Load one hierarchical entry to deploy two CPU clusters, NPU and peripherals under TOP.
python tools/crg_gen.py examples/hierarchical/top_crg.xlsx -o output/demo-xlsx
# YAML alternative (or run without activating via `uv run python ...`)
python tools/crg_gen.py examples/hierarchical/top_crg.yaml -o output/demo-yaml

# 2. Subsystem Owner: standalone subsystem generation (add --run-peakrdl to invoke PeakRDL)
python tools/crg_gen.py examples/subsys_npu_crg.xlsx -o output/standalone_npu --run-peakrdl

# 3. Top Owner: full-chip stitched generation (per-block deliverables + soc_overview/)
python tools/crg_gen.py \
  examples/top_crg.xlsx \
  examples/subsys_cpu_crg.xlsx \
  examples/subsys_npu_crg.xlsx \
  examples/subsys_peri_crg.xlsx \
  -o output/soc_full \
  --run-peakrdl

# Key CLI flags:
#   --check-only
#   --json-report        (machine-readable JSON {"status","errors","warnings"})
#   --print-contract     (print docs/CRG_LLM_YAML_CONTRACT.md)
#   --init-yaml <file>   (write minimal valid YAML template)
#   --no-recurse
#   --export-specs (default) / --no-export-specs
#   --export-yaml <dir>
#   --export-xlsx <dir>
#   --mux-policy {LOCK_MAX,LOCK_FIRST,EXPAND,FORCE_LOCK_MAX,FORCE_LOCK_FIRST,FORCE_EXPAND}
#   --hier <prefix>
#   --cdc-constraint-mode layered|strict-async   --strict-async-groups
#   --cdc-default-max-delay 20.0   --cdc-strict-audit
#   --cdc-sync-margin 0.8   --cdc-target-flow asic|fpga
#   --emit-manifest | --no-emit-manifest
#   --crg-lib-rel <path>  # relative or absolute
#   --run-peakrdl

# Audit ABI, CSR, and SDC clock drift between two *_ir.yaml snapshots:
.venv/bin/python tools/crg_diff.py old_ir.yaml new_ir.yaml --fail-on-breaking [--json]

# 4. Run full automated verification (OpenXML, SV, RDL, PeakRDL, SDC, Tcl, DRC, Verilator -Wall & simulations)
.venv/bin/python -m unittest discover -s tests -v
```

See the [example instance map](examples/README.md) for hierarchy paths and APB addresses.

## Generated specifications

A normal build exports both YAML and XLSX for each distinct source file. Look in `<out>/specs/` for one block, `<out>/soc_overview/specs/` for a full chip, or `<out>/<scope>_overview/specs/` for a partial stitch. Each format links to its own exported children. Temporary clock and CDC overrides stay out of the snapshots.

Use `--no-export-specs` to skip both defaults. `--check-only` also skips them. Explicit `--export-yaml <dir>` and `--export-xlsx <dir>` select independent destinations and still work with either flag. Automatic exports skip input paths. Choose separate explicit directories to avoid overwriting originals. Keep YAML for fields without workbook columns.

## Regression & Integration Notes

- **Cross-Artifact Verification**: Run `.venv/bin/python tools/verify_artifacts.py <out_dir>` to cross-check RTL (`verilator --lint-only`), SVA bind syntax, SystemRDL/CSR manifests, static 3-dialect SDCs & ETM anchors, Manifest v1.2 clock conservation, and synthesis/CTS/CDC/DFT Tcl paths.
- **Timing & CDC Loading**: Load one static default or mode SDC per timing view (`*_core.sdc` for top-level integration, `*_standalone.sdc` for standalone verification) from `sdc/<dialect>/modes/` (`read_xdc -unmanaged` for Vivado). The default `layered` policy combines asynchronous groups, a 20 ns ceiling, and tighter endpoint budgets; use `--cdc-strict-audit` to expose uncovered paths or `--strict-async-groups` for external timing ownership. Structural CDC/RDC checks use `*_vc_cdc.sdc` and leave waiver templates unloaded.
- **Filelists & Preservation**: Use `crg_filelist.f` from the generated `rtl/` directory, or `crg_filelist_abs.f` / `soc_overview/rtl/soc_full_crg_filelist_abs.f` from other working directories (regenerate after moving paths). Source `*_dont_touch.tcl` after elaboration and again after mapping; load `*_cts_*.tcl` during PnR/CTS after clocks are defined.
- **Formal & Timescale**: Define `FORMAL` during formal runs to omit the simulation-only APB X/Z guard. Use `1ns / 1ps` across `crg_lib`, generated RTL, CSR, SVA, and testbenches.
- **Focused Simulation Smoke Tests** (MBIST override with `dft_scan_mode=1, dft_atpg_mode=0, dft_atspeed_mode=1, dft_occ_bypass=1`, and 4-CRG clock propagation):

```bash
.venv/bin/python -m unittest discover -s tests -p test_crg_flow.py -k mbist_with_generated_peakrdl
.venv/bin/python -m unittest discover -s tests -p test_crg_flow.py -k four_crg_test_clock_propagation
```

## Documentation

- User Guide: [docs/USER_GUIDE.md](docs/USER_GUIDE.md) | [docs/USER_GUIDE_EN.md](docs/USER_GUIDE_EN.md)
- Developer Guide: [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) | [docs/DEVELOPER_GUIDE_EN.md](docs/DEVELOPER_GUIDE_EN.md)
- [LLM YAML SSOT Contract](docs/CRG_LLM_YAML_CONTRACT.md)
- [Example SoC Instance Map](examples/README.md)

## License & Ownership of Generated Artifacts

This toolchain (`tools/`, `crg_lib/`, `tests/`, `examples/`, `docs/`) is licensed under the **MIT License** — see [LICENSE](LICENSE).

**Generated Deliverables**: All RTL (`.sv`), SystemRDL (`.rdl`), SDC/Tcl constraints, diagrams, and documentation generated by this toolchain from your specifications are **100% owned by you** and are not subject to the toolchain's license terms.
