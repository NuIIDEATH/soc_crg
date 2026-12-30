# SoC CRG Automation Toolchain (V2.2.2) — Developer Architecture & Extension Guide

> **Target Audience**: Toolchain Maintainers, CAD/EDA Automation Engineers, and RTL/STA/DFT/CDC Architects performing foundry porting or custom extensions.
> **Design Principles**: Standard-library core for topology/RTL/SDC/constraints + [`soc_csr_gen`](https://github.com/NuIIDEATH/soc_csr_gen) (`csr-gen`) for SystemRDL 2.0 & in-process PeakRDL compilation + **23-Module Silicon-Hardened `crg_lib`**.

---

## 1. Codebase Layout & Compilation Pipeline

### 1.1 Directory & Module Responsibilities

```text
.
├── tools/
│   ├── crg_gen.py                 # Unified CLI (Standalone / Multi-CRG Stitch / Format Conversion / Check-Only / JSON / Contract)
│   ├── crg_diff.py                # Block & Full-Chip IR ABI/Timing Drift Auditor (BREAKING vs NON-BREAKING)
│   ├── verify_artifacts.py        # Artifact cross-consistency verifier (RTL/RDL/IR/SDC/CTS/Manifest/filelists)
│   └── crg_tool/
│       ├── __init__.py            # Package version (__version__ = "2.2.2")
│       ├── xlsx_io.py             # Zero-dependency OpenXML (.xlsx) reader & styled writer (formulas, DV, CF, merges)
│       ├── yaml_io.py             # Zero-dependency YAML 1.2 serializer & parser
│       ├── excel_template.py      # 3-Sheet XLSX builder + hidden formula engine (_MC / _MD)
│       ├── schema.py              # Strongly-typed IR, XLSX/YAML parsers, channel lowering, recursive [SUB_CRGS]
│       ├── graph.py               # Single-CRG DAG topo-sort, freq propagation, CBC/SyncDiv binding, Mode solver, CSR alloc & DRC
│       ├── soc_stitch.py          # Multi-CRG stitching, signal-level bidirectional DAG topo-sort, clk_obs_out cascade, LCA paths, Sub Modes re-solve & global DFT/APB DRC
│       ├── gen_rdl.py             # CSR IR adapter delegating SystemRDL 2.0 & in-process PeakRDL exports to soc_csr_gen
│       ├── gen_rtl.py             # SystemVerilog-2012 RTL generator (clk_tree / rst_tree / top / filelist + collect_top_ports SSOT)
│       ├── script_io.py           # Unified script header writer (SOURCE_DATE_EPOCH, Spec-SHA256 provenance, write_script)
│       ├── gen_sdc.py             # Static 3-dialect SDC/XDC, v1.2 YAML manifest, static DFT mode SDCs, structural CDC SDC
│       ├── gen_constraints.py     # Synthesis/PnR (dont_touch), standalone CTS (constraints/*_cts_*.tcl), CDC/RDC, DFT scan exclusions, DFT/UPF Handoff YAML
│       ├── gen_sva.py             # Zero-intrusive explicit-port SVA & coverage generator (dv/<mod>_sva.sv & <mod>_sva.f, +define+CRG_SVA_AUTO_BIND)
│       ├── gen_diagram.py         # Zero-CDN interactive HTML+SVG, pure SVG & editable XML (.drawio) schematic generators
│       └── gen_docs.py            # Markdown architecture specs, Firmware Bring-Up guides & post-analysis YAML IR
├── docs/
│   └── CRG_LLM_YAML_CONTRACT.md   # LLM YAML SSOT contract (whitelists & valid enums)
└── crg_lib/
    ├── crg_lib_defines.svh        # Technology & OCC macro switches (CRG_TECH_ASIC_STD / CRG_TECH_FPGA / CRG_TECH_DFT_OCC)
    └── *.sv (23 primitives)       # Synthesizable clock/reset/CDC/CBC/OCC/SyncDivGrp/PLLGate primitives
```

### 1.2 Compiler-Style Dataflow Pipeline

```text
XLSX (.xlsx) / YAML (.yaml)
   │
   ▼  [schema.py] load_crg_spec() / expand_sub_crgs()
CrgSpec (channels lowered into atomic MUX -> DIV/SYNC_DIV/CLKEN -> ICG -> OCC nodes)
   │
   ▼  [graph.py] analyze_crg()
AnalyzedCrg (topo order, freq bounds, anchor pins, CBC/SyncDiv bindings, ResolvedModes, CSR map, block DRC)
   │
   ├─► Standalone Mode ──► gen_rdl / gen_rtl / gen_sdc / gen_constraints / gen_sva / gen_diagram / gen_docs
   │
   ▼  [soc_stitch.py] stitch_soc_crgs()
StitchedSoc (inter-CRG topo order, CrossLinks, Partial Stitch external pins, LCA relative paths, mode_map, global DRC)
   │
   └─► Multi-CRG Mode ──► deduplicated per-module outputs + <scope>_overview/ full-chip deliverables
```

---

## 2. Core Intermediate Representation (IR)

| Dataclass | Module | Key Fields & Design Conventions |
| :--- | :--- | :--- |
| `GlobalConfig` | `schema.py` | Separates `module_name` (RTL module) from `mount_path` (deployment path). Always use `.crg_id` as the unique key; `.hier_instance` synthesizes `block_hier`/`crg_hier`. |
| `ClkNode` | `schema.py` | `_lower_clock_row()` splits each `2_Clock_Tree` row into 1–4 atomic `ClkNode`s sharing the same `channel_name` (used for CSR naming and Mode mapping). |
| `AnalyzedCrg` | `graph.py` | Read-only input to all backend generators. Holds `clk_topo_order`, `clk_anchor_inst`, `locked_plls`, `cbc_bindings`, `sync_div_groups`, `resolved_modes`, and `registers`. |
| `StitchedSoc` | `soc_stitch.py` | Tracks `is_partial` (no `TOP` role), `scope_name` (`soc_full` or entry CRG ID), `rel_hier_by_crg` (LCA-stripped paths), and `mode_map`. |
| `_SdcLineage` | `gen_sdc.py` | Tracks active SDC clock names, root sources, async domains, and MUX branch tags. Standalone uses `_compute_sdc_lineages()`; stitched views derive branch names from `_generate_full_soc_func_or_mode(..., lineages_out=...)` for 1:1 consistency. |

---

## 3. Cross-Module Tight-Coupling Contracts

Before modifying any generator or `crg_lib` primitive, verify these **4 strict contracts** to avoid silent constraint misses in Synthesis/STA/CDC/DFT:

### 3.1 RTL Hierarchy & Leaf-Cell Naming Contract (`crg_lib` $\leftrightarrow$ `gen_rtl` $\leftrightarrow$ `gen_sdc` $\leftrightarrow$ `gen_constraints`)

| Instance / Pin Pattern | Consumers | Purpose |
| :--- | :--- | :--- |
| `*u_icg_cell*`, `*u_clk_buf*`, `*u_clk_inv*`, `*u_clk_and2*`, `*u_clk_or2*`, `*u_mux_cell*`, `*u_dft_rst_mux*`, `*u_rst_and*`, `*u_rst_or*` | `dont_touch.tcl` | `CRG_TECH_ASIC_STD` leaf cells MUST keep these instance names to hit `size_only` preservation. |
| `*u_occ_macro*`, `*u_sync_cell*`, `*u_rst_sync_ff*` | `dont_touch.tcl`, `gen_sdc.py` | Keep instance names for preservation. Resolve CDC endpoints by tracing `d_async` to the first leaf register. |
| `u_clk_tree/u_<mux>/gen_gf_n/gen_ch[i]/u_ch_icg/en` | `gen_sdc.py`, `dont_touch.tcl` | `set_case_analysis 0` target for pruned/locked `GF_MUX` branches. |
| `gen_sync_icg/gen_ch[i]/u_sync_icg` | `gen_sdc.py`, `gen_constraints.py` | Pulse output gate |
| `gen_sync_50duty/gen_ch[i]/u_sync_out_icg` | `gen_sdc.py`, `gen_constraints.py` | Divided clock gate |
| `gen_hw_req/u_sync_hw_req` | `gen_sdc.py`, `gen_constraints.py` | Hardware request synchronizer (vector bit-order contract: `crg_sync_div_grp` LSB-first `bit_index = idx`, `crg_cbc` MSB-first `bit_index = num_clks - 1 - idx`; `_first_stage_cells_bit()` matches both bracketed and DC underscore-flattened names) |
| `gen_dynamic/u_sync_load_tgl` | `gen_sdc.py` | Dynamic CLKEN load toggle |
| `gen_dynamic/u_sync_upd_tgl` | `gen_sdc.py` | Atomic group update toggle |
| `u_clk_tree/u_<div>/u_div_out_mux/sel`, `u_odd_even_mux/sel` | `gen_sdc.py`, `dont_touch.tcl` | Static `/1` and even/odd `case_analysis` targets for dynamic integer dividers. |
| `u_clk_tree/u_sync_grp_<g>/gen_sync_50duty/gen_ch[i]/u_div_mux/sel` | `gen_sdc.py`, `dont_touch.tcl` | Static `case_analysis` targets for `SYNC_50DUTY` divider group channels. |
| `u_clk_tree/u_pll_gate_*/u_sync_{pll_lock,pll_en}/*` | `constraints/*_cts_*.tcl` | CTS ignore-pin targets for pre-gate PLL lock synchronizers (loaded during PnR/CTS after clocks are built). |
| `u_clk_tree/u_dft_scan_mux_*`, `u_clk_tree/u_dft_pll_bypass_*` | `gen_rtl.py`, `gen_constraints.py` | DFT clock selection and hierarchy preservation |
| `div_cap_en` / `grp_cap_en` / `div_latched_q` | `gen_constraints.py`, `gen_sdc.py` | Dynamic divider CDC destination-domain qualifier nets and 2-cycle capture register. |

### 3.2 PeakRDL `hwif` & Cold/Warm Reset Contract (`gen_rdl.py` $\leftrightarrow$ `gen_rtl.py`)
* `gen_rtl.py` conditionally emits `.hwif_in` / `.hwif_out` on `u_csr` via `has_hwif_in` / `has_hwif_out`; this must strictly match the fields emitted in `gen_rdl.py`.
* `cold_arst_n` is declared as `activelow = true; async = true;` in SystemRDL and driven by `por_rst_apb_sync_n` in the top wrapper.
* Every field in `ASYNC_RO_KINDS` (`PLL_LOCK`, `MUX_ACT`, `DIV_BUSY`, `SYNC_DIV_BUSY`, `CBC_BUSY`, `CLK_EN_STAT`, `RST_STAT`) is automatically synchronized into the APB domain via `crg_cdc_sync #(.SYNC_STAGES(cdc_sync_stages)) u_sync_*` (automatically matched by `*u_sync_*` in dont_touch/nonscan). Both `clk_en_stat_*` and `rst_stat_*` MUST be 1-cycle settled FF Q-pin outputs in their target clock/CBC domain.

### 3.3 At-Speed MUX Selection Consistency (`graph.py` $\leftrightarrow$ `gen_rtl.py` $\leftrightarrow$ `gen_sdc.py`)
* `_atspeed_sel_for_mux()` (prefers `PLL`/`LOCAL_PLL`, then highest `freq_mhz_max`) is used in `graph.py` (7b-2 DRC), `gen_rtl.py` (`DFT_ATSPEED_SEL` & `_src_has_downstream_occ`), and `gen_sdc.py` (At-Speed Capture). All three MUST remain identical.

### 3.4 Parameterized XLSX Formula Engine
* Hidden sheets `_MC` (`A..AD`) and `_MD` (`A..BS, 71 columns`) are fully parameterized by `_MAX_MUX_PARENTS = 8`. To scale to 16-way MUXes in the future, update `_MAX_MUX_PARENTS` and `_MODE_DD_SEC_PAIRS` rather than hardcoding column letters.

---

## 4. `crg_lib` Foundry Porting Guide

By default (no macros defined), `crg_lib` uses synthesizable behavioral SystemVerilog for simulation and linting. For ASIC tapeout synthesis/PnR:

1. **Map `CRG_TECH_ASIC_STD` Leaf Cells**: Replace the neutral placeholder cells (`TECH_CLK_ICG`, `TECH_CLK_BUF`, `TECH_CLK_MUX2`, `TECH_CDC_SYNC2_ARST`, `TECH_CDC_SYNC2_ASET`, `TECH_RST_SYNC_FF`, etc.) in `crg_lib/*.sv` with your target foundry's balanced clock cells and low-MTBF non-scan synchronizers.
2. **Never Rename Leaf Instances**: Preserve `u_icg_cell`, `u_sync_cell`, `u_rst_sync_ff`, etc., so `*_dont_touch.tcl` and `sdc/<dialect>/modes/<mod>_*_{core,standalone}.sdc` match automatically.
3. **Async-Set Synchronizer Integrity**: In `crg_cdc_sync.sv`, `RESET_VAL[i] == 1` MUST use a dedicated async-set synchronizer (`SDN`) with zero combinational inverters before the first flop (prevents `Ac_glitch03`).
4. **DFT OCC Integration**:
   * **Recommended**: Keep `dft_occ_mode = PLACEHOLDER` (`crg_occ_stub`), letting the DFT flow replace it in-place.
   * **Macro Mode**: If using `dft_occ_mode = INTERNAL` with `+define+CRG_TECH_DFT_OCC`, map `dft_occ_macro` in `crg_occ.sv` to your target OCC cell.

---

## 5. Extension Recipes (How-To)

### 5.1 Adding a New `[CONFIG]` Parameter
1. **`schema.py`**: Add the field with a default to `GlobalConfig`; parse/validate it in `_build_global_config()`; serialize it in `spec_to_yaml_dict()` and `export_spec_to_xlsx()`.
2. **Workbook template** — For enum fields, add a `DataValidationRule` dropdown to the `[CONFIG]` section.
3. **`gen_docs.py` / `crg_diff.py` / `CRG_LLM_YAML_CONTRACT.md`**: Export it in `analyzed_crg_to_ir_dict()`, add drift checks in `tools/crg_diff.py`, and update the whitelist in `docs/CRG_LLM_YAML_CONTRACT.md`.

### 5.2 Adding a New DRC Check
* **Block-Level DRC**: Add to `analyze_crg()` in `graph.py`. Append fatal hardware hazards to `errors` (raises `SpecValidationError`) and advisories to `warnings`.
* **Cross-CRG DRC**: Add to `stitch_soc_crgs()` in `soc_stitch.py`.

### 5.3 Modifying STA / CDC / DFT Constraints
* `_solve_view()` solves clock lineages, domain relations, 3-way clock conservation, and snapshots once; `_render_core_sdc()` / `_render_standalone_sdc()` emit static 3-dialect SDCs and the 4 ETM anchor types (`@crg_inst` / `@crg_ext_root` / `@crg_shared_root` / `@crg_hw_req_cross`) from `_DIALECT_SPEC`; `_cell_delays()` traces `d_async` and first-stage cells.
* **3-Dialect Sync-Pin `-filter` Contract (never swap)**: `synopsys` uses `pin_direction == in && is_clock_pin == false` (PT/DC `pin` class has no `is_clock`); `cadence` uses `direction == in && is_clock == false` (live-verified 0 errors on Genus 25.11 / Tempus 25.13; `pin_direction`/`is_clock_pin` triggers `TIM-234`); `vivado` uses `DIRECTION == IN && !IS_CLOCK`.
* **`hw_req_src_clk` Deduplication Invariance**: `soc_stitch._rtl_sig()` must NEVER include `hw_req_src_clk` (pure constraint attribute; must not break multi-instance RTL deduplication).
* **6-Mode DFT (incl. MBIST)**: Keep `gen_sdc.py` (`generate_dft_mode_sdc` for 5 `@crg_inst`-anchored static `dft_modes/*.sdc`), `gen_constraints.py` (`generate_dft_handoff_yaml`), and `gen_docs.py` (`DFT 6-Mode Pin Truth Table`) aligned.
* **Backend/CDC/DFT Scripts**: Edit `gen_constraints.py`, always prefixing paths with `$_hp` (`[_crg_hp <crg_id>]`) so standalone and stitched flows stay identical.

---

## 6. Testing, Linting & Signoff Regression Standards

Every change to the toolchain or `crg_lib` must pass:

1. **Python Unit & Integration Suite**:
   ```bash
   .venv/bin/python -m unittest discover -s tests -v
   ```
   Must cover: XLSX $\leftrightarrow$ YAML round-trip, 8-way `GF_MUX` formula cache, 3-level `[SUB_CRGS]` + signal-level bidirectional DAG + `Sub Modes` re-solve + Partial Stitch, minimal CRG without `hwif_in`, unlocked PLL (`Lock Gate=N`), mixed `OSC` + OCC At-Speed topologies, and live 10:1 fast-APB vs. slow-clock `CLK_EN_STATUS_*` / `RST_STATUS_*` Verilator + PeakRDL simulation.
2. **PeakRDL + Verilator `-Wall` Co-Compilation**:
   Run `bash csr/gen_csr.sh` to emit `*_csr_pkg.sv` / `*_csr.sv`, then verify **0 Errors / 0 Warnings** (or run `python3 tools/verify_artifacts.py <out_dir>`):
   ```bash
   (cd rtl && verilator --lint-only -Wall -Wno-MULTIDRIVEN -Wno-UNUSEDPARAM <repo>/tests/csr_lint.vlt -f crg_filelist.f)
   ```
3. **EDA Signoff Checkpoints** (before major releases):
   * **Synthesis**: Verify post-synthesis `generate` hierarchy paths (`gen_gf_n/gen_ch[i]`, `gen_sync_50duty/gen_ch[i]`) match SDC pin paths.
   * Verify static 3-dialect (`synopsys`/`cadence`/`vivado`) `*_core.sdc`, `*_standalone.sdc`, ETM anchor pruning, preamble stripping, and `dft_modes/*.sdc` (including single-block `*_standalone.sdc`), all enforced automatically by `tools/verify_artifacts.py` (`_verify_static_anchors()` + Manifest v1.2 3-way clock conservation).
   * **CDC / RDC**: Confirm expected waivers for `crg_clk_mux_n` multi-bit reconvergence (`other_en_sync`, `sel_1hot_sync_ch0`) and `crg_rst_cause` dual POR synchronizers.

### 6.1 CDC Timing Regression

Check `_cdc_paths()`, `_first_stage_cells_bit()`, and `_cell_delays()` against the RTL. Run `tests/test_gen_sdc.py` and `tests/test_etm_anchors_hw_req.py` to inspect both hierarchy separators and vector bit ordering. For mixed synchronous and asynchronous capture, retain normal setup checks and verify the asynchronous path in a locked mode.

Reset synchronizers use structural detection by default. For explicit mappings, supply `CRG_RST_SYNC_MAP` before loading the check script. Use the target version’s role names for `rst_in_n`, `rst_out_n`, and `clk`. Review recognized synchronizers and stage counts before applying waivers.

### 6.2 Primitive Porting & Timing Boundaries

- Keep `GF_MUX` channel zero continuously running as the arbitration reference; firmware/PMU must confirm `switch_busy == 0` and `active_sel == (1 << sel)` before gating or relocking an old clock source.
- Hold the internal OCC mask stable until the final fast falling edge and completion have settled; a parked-low scan clock is supported.
- After `SYNC_50DUTY` reports disabled, the output must be low at the falling parent edge. Review half-cycle timing for four or more channels above 2 GHz.
- For high-speed FPGA ports, map clock AND, OR, and gating logic to dedicated resources. Check buffer limits before enabling `CRG_FPGA_BUF_USE_BUFG`, `CRG_FPGA_ICG_USE_BUFGCE`, or `CRG_FPGA_MUX_USE_BUFGMUX`.
- **Emulation & Programmable Clock Resources**: Preserve the rising-to-falling half-cycle path of odd dividers and the low-phase gate enable window; when emulating with a faster reference and clock enables, compare edge sequences for odd ratios, bypass changes, and stopped inputs. `CRG_FPGA_MUX_USE_BUFGMUX` maps to `BUFGCTRL` with both interlocks disabled — use only for single-stage verified safe switches and avoid cascading in the observation tree. MBIST reset reaches `crg_pll_gate` through `por_rst_dft_n`; resume activity only after synchronized lock and gate enable recover. Keep fast OCC synchronizers in clock balancing; ignore only the scan reset synchronizer per internal OCC instance.
