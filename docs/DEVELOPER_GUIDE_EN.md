# SoC CRG Automation Toolchain (V2.2.1) — Developer Architecture & Extension Guide

> **Target Audience**: Toolchain Maintainers, CAD/EDA Automation Engineers, and RTL/STA/DFT/CDC Architects performing foundry porting or custom extensions.
> **Design Principles**: **100% Zero-Dependency Python** (standard library only, air-gapped EDA server ready) + **23-Module Silicon-Hardened `crg_lib`** + **Open-Source PeakRDL**.

---

## 1. Codebase Layout & Compilation Pipeline

### 1.1 Directory & Module Responsibilities

```text
.
├── tools/
│   ├── crg_gen.py                 # Unified CLI (Standalone / Multi-CRG Stitch / Format Conversion / Check-Only / JSON / Contract)
│   ├── crg_diff.py                # Block & Full-Chip IR ABI/Timing Drift Auditor (BREAKING vs NON-BREAKING)
│   └── crg_tool/
│       ├── __init__.py            # Package version (__version__ = "2.2.1")
│       ├── xlsx_io.py             # Zero-dependency OpenXML (.xlsx) reader & styled writer (formulas, DV, CF, merges)
│       ├── yaml_io.py             # Zero-dependency YAML 1.2 serializer & parser
│       ├── excel_template.py      # 3-Sheet Excel builder + hidden formula engine (_MC / _MD)
│       ├── schema.py              # Strongly-typed IR, Excel/YAML parsers, channel lowering, recursive [SUB_CRGS] & [INSTANCES]
│       ├── graph.py               # Single-CRG DAG topo-sort, freq propagation, CBC/SyncDiv binding, Mode solver, CSR alloc & DRC
│       ├── soc_stitch.py          # Multi-CRG stitching, signal-level bidirectional DAG topo-sort, clk_obs_out cascade, LCA paths, Sub Modes re-solve & global DFT/APB DRC
│       ├── gen_rdl.py             # SystemRDL 2.0 (.rdl) & PeakRDL build script generator
│       ├── gen_rtl.py             # SystemVerilog-2012 RTL generator (clk_tree / rst_tree / top / filelist + collect_top_ports SSOT)
│       ├── gen_sdc.py             # Track A static func/DVFS SDC 2.1 + Track B top-level integration Tcl + clockless 6-Mode (incl. MBIST) DFT case helper
│       ├── gen_constraints.py     # Synthesis/PnR/CTS (dont_touch), VC SpyGlass, JasperGold, 3-vendor DFT Non-Scan, DFT/UPF Handoff YAML
│       ├── gen_sva.py             # Zero-intrusive explicit-port SVA & coverage generator (dv/<mod>_sva.sv & <mod>_sva.f, +define+CRG_SVA_AUTO_BIND)
│       ├── gen_diagram.py         # Zero-CDN interactive HTML+SVG, pure SVG & native Draw.io (.drawio) schematic generators
│       └── gen_docs.py            # Markdown architecture specs, Firmware Bring-Up guides & post-analysis YAML IR
├── docs/
│   └── CRG_LLM_YAML_CONTRACT.md   # LLM YAML SSOT contract (whitelists & valid enums)
└── crg_lib/
    ├── crg_lib_defines.svh        # Technology & OCC macro switches (CRG_TECH_ASIC_STD / CRG_TECH_FPGA / CRG_TECH_DFT_OCC)
    └── *.sv (23 primitives)       # Synthesizable clock/reset/CDC/CBC/OCC/SyncDivGrp/PLLGate primitives
```

### 1.2 Compiler-Style Dataflow Pipeline

```text
Excel (.xlsx) / YAML (.yaml)
   │
   ▼  [schema.py] load_crg_spec() / expand_sub_crgs() / expand_crg_instances()
CrgSpec (channels lowered into atomic MUX -> DIV/SYNC_DIV/CLKEN -> ICG -> OCC nodes)
   │
   ▼  [graph.py] analyze_crg()
AnalyzedCrg (topo order, freq bounds, anchor pins, CBC/SyncDiv bindings, ResolvedModes, CSR map, block DRC)
   │
   ├─► Standalone Mode ──► gen_rdl / gen_rtl / gen_sdc / gen_constraints / gen_diagram / gen_docs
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
| `GlobalConfig` | `schema.py` | Separates `module_name` (RTL module) from `instance_name` (multi-instance ID). Always use `.crg_id` as the unique key; `.hier_instance` synthesizes `block_hier`/`crg_hier`. |
| `ClkNode` | `schema.py` | `_lower_clock_row()` splits each `2_Clock_Tree` row into 1–4 atomic `ClkNode`s sharing the same `channel_name` (used for CSR naming and Mode mapping). |
| `AnalyzedCrg` | `graph.py` | Read-only input to all backend generators. Holds `clk_topo_order`, `clk_anchor_inst`, `locked_plls`, `cbc_bindings`, `sync_div_groups`, `resolved_modes`, and `registers`. |
| `StitchedSoc` | `soc_stitch.py` | Tracks `is_partial` (no `TOP` role), `scope_name` (`soc_full` or entry CRG ID), `rel_hier_by_crg` (LCA-stripped paths), and `mode_map`. |
| `_SdcLineage` | `gen_sdc.py` | Tracks active SDC clock names, root sources, async domains, and MUX branch tags. Shared across `gen_sdc.py`, `gen_constraints.py`, `gen_diagram.py`, and `gen_docs.py` via `_compute_sdc_lineages()` for 1:1 consistency. |

---

## 3. Cross-Module Tight-Coupling Contracts

Before modifying any generator or `crg_lib` primitive, verify these **4 strict contracts** to avoid silent constraint misses in Synthesis/STA/CDC/DFT:

### 3.1 RTL Hierarchy & Leaf-Cell Naming Contract (`crg_lib` $\leftrightarrow$ `gen_rtl` $\leftrightarrow$ `gen_sdc` $\leftrightarrow$ `gen_constraints`)

| Instance / Pin Pattern | Consumers | Purpose |
| :--- | :--- | :--- |
| `*u_icg_cell*`, `*u_clk_buf*`, `*u_clk_inv*`, `*u_clk_and2*`, `*u_clk_or2*`, `*u_mux_cell*`, `*u_dft_rst_mux*`, `*u_rst_and*`, `*u_rst_or*` | `dont_touch.tcl` | `CRG_TECH_ASIC_STD` leaf cells MUST keep these instance names to hit `size_only` preservation. |
| `*u_occ_macro*`, `*u_sync_cell*`, `*u_rst_sync_ff*` | `dont_touch.tcl`, `gen_sdc.py` | 2-FF MTBF sync cells and OCC macros MUST keep these names to hit `dont_touch` and the 4-level CDC `set_max_delay <ns> -datapath_only` wildcards (`u_sync_*/.../u_sync_cell/D` and `s1_q*/D`). |
| `u_clk_tree/u_<mux>/gen_gf_n/gen_ch[i]/u_ch_icg/en` | `gen_sdc.py`, `dont_touch.tcl` | `set_case_analysis 0` target for pruned/locked `GF_MUX` branches. |
| `u_clk_tree/u_<div >/u_div_out_mux/sel`, `u_odd_even_mux/sel` | `gen_sdc.py`, `dont_touch.tcl` | Static `/1` and even/odd `case_analysis` targets for dynamic integer dividers. |
| `u_clk_tree/u_sync_grp_<g>/gen_sync_50duty/gen_ch[i]/u_div_mux/sel` | `gen_sdc.py`, `dont_touch.tcl` | Static `case_analysis` targets for `SYNC_50DUTY` divider group channels. |
| `u_clk_tree/u_pll_gate_*/u_sync_{pll_lock,pll_en}/*` | `dont_touch.tcl` | CTS ignore-pin targets for pre-gate PLL lock synchronizers. |
| `u_clk_tree/u_dft_scan_mux_*`, `u_clk_tree/u_dft_pll_bypass_*` | `gen_sdc.py`, `dont_touch.tcl` | At-Speed `-source` anchor pins for non-OCC branches and synthesis ungroup protection. |
| `load_pending` / `upd_pending` / `do_atomic_upd` | `gen_constraints.py` | VC SpyGlass `configure_cdc_data_sync -des_qual` destination-domain qualifier nets. |

### 3.2 PeakRDL `hwif` & Cold/Warm Reset Contract (`gen_rdl.py` $\leftrightarrow$ `gen_rtl.py`)
* `gen_rtl.py` conditionally emits `.hwif_in` / `.hwif_out` on `u_csr` via `has_hwif_in` / `has_hwif_out`; this must strictly match the fields emitted in `gen_rdl.py`.
* `cold_arst_n` is declared as `activelow = true; async = true;` in SystemRDL and driven by `por_rst_apb_sync_n` in the top wrapper.
* Every field in `ASYNC_RO_KINDS` (`PLL_LOCK`, `MUX_ACT`, `DIV_BUSY`, `SYNC_DIV_BUSY`, `CBC_BUSY`, `CLK_EN_STAT`, `RST_STAT`) is automatically synchronized into the APB domain via `crg_cdc_sync #(.SYNC_STAGES(cdc_sync_stages)) u_sync_*` (automatically matched by `*u_sync_*` in SDC/dont_touch/nonscan). Both `clk_en_stat_*` and `rst_stat_*` MUST be 1-cycle settled FF Q-pin outputs in their target clock/CBC domain.

### 3.3 At-Speed MUX Selection Consistency (`graph.py` $\leftrightarrow$ `gen_rtl.py` $\leftrightarrow$ `gen_sdc.py`)
* `_atspeed_sel_for_mux()` (prefers `PLL`/`LOCAL_PLL`, then highest `freq_mhz_max`) is used in `graph.py` (7b-2 DRC), `gen_rtl.py` (`DFT_ATSPEED_SEL` & `_src_has_downstream_occ`), and `gen_sdc.py` (At-Speed Capture). All three MUST remain identical.

### 3.4 Parameterized Excel Formula Engine (`excel_template.py`)
* Hidden sheets `_MC` (`A..AD`) and `_MD` (`A..BD`) are fully parameterized by `_MAX_MUX_PARENTS = 8`. To scale to 16-way MUXes in the future, update `_MAX_MUX_PARENTS` and `_MODE_DD_SEC_PAIRS` rather than hardcoding column letters.

---

## 4. `crg_lib` Foundry Porting Guide

By default (no macros defined), `crg_lib` uses synthesizable behavioral SystemVerilog for simulation and linting. For ASIC tapeout synthesis/PnR:

1. **Map `CRG_TECH_ASIC_STD` Leaf Cells**: Replace the neutral placeholder cells (`TECH_CLK_ICG`, `TECH_CLK_BUF`, `TECH_CLK_MUX2`, `TECH_CDC_SYNC2_ARST`, `TECH_CDC_SYNC2_ASET`, `TECH_RST_SYNC_FF`, etc.) in `crg_lib/*.sv` with your target foundry's balanced clock cells and low-MTBF non-scan synchronizers.
2. **Never Rename Leaf Instances**: Preserve `u_icg_cell`, `u_sync_cell`, `u_rst_sync_ff`, etc., so `*_dont_touch.tcl` and `*_func.sdc` match automatically.
3. **Async-Set Synchronizer Integrity**: In `crg_cdc_sync.sv`, `RESET_VAL[i] == 1` MUST use a dedicated async-set synchronizer (`SDN`) with zero combinational inverters before the first flop (prevents `Ac_glitch03`).
4. **Commercial DFT OCC Integration**:
   * **Recommended**: Keep `dft_occ_mode = PLACEHOLDER` (`crg_occ_stub`), letting Tessent/Modus/TestMAX replace it in-place.
   * **Macro Mode**: If using `dft_occ_mode = INTERNAL` with `+define+CRG_TECH_DFT_OCC`, map `dft_occ_macro` in `crg_occ.sv` to your vendor OCC cell.

---

## 5. Extension Recipes (How-To)

### 5.1 Adding a New `[CONFIG]` Parameter
1. **`schema.py`**: Add the field with a default to `GlobalConfig`; parse/validate it in `_build_global_config()`; serialize it in `spec_to_yaml_dict()` and `export_spec_to_xlsx()`.
2. **`excel_template.py`**: If it is an enum, add a `DataValidationRule` dropdown in `write_crg_excel()`.
3. **`gen_docs.py`**: Export it in `analyzed_crg_to_ir_dict()`.

### 5.2 Adding a New DRC Check
* **Block-Level DRC**: Add to `analyze_crg()` in `graph.py`. Append fatal hardware hazards to `errors` (raises `SpecValidationError`) and advisories to `warnings`.
* **Cross-CRG DRC**: Add to `stitch_soc_crgs()` in `soc_stitch.py`.

### 5.3 Modifying STA / CDC / DFT Constraints
* **Track A Pure Static Func/DVFS SDC**: Edit `_emit_func_or_mode_body()` in `gen_sdc.py`. **Never** introduce `proc`, `eval`, `sizeof_collection`, or `get_attribute` in Track A, and never emit `*_scan_*.sdc` (test clocks belong to commercial DFT tools).
* **Track B Integration Tcl**: Mirror changes in `_emit_integ_func_or_mode_tcl()` in `gen_sdc.py`.
* **Commercial 6-Mode DFT (incl. MBIST)**: Keep `gen_sdc.py` (`generate_dft_crg_case_tcl`), `gen_constraints.py` (`generate_dft_handoff_yaml`), and `gen_docs.py` (`DFT 6-Mode Pin Truth Table`) aligned.
* **Backend/CDC/DFT Scripts**: Edit `gen_constraints.py`, always prefixing paths with `$_hp` (`[_crg_hp <crg_id>]`) so standalone and stitched flows stay identical.

---

## 6. Testing, Linting & Signoff Regression Standards

Every change to the toolchain or `crg_lib` must pass:

1. **Python Unit & Integration Suite**:
   ```bash
   .venv/bin/python -m unittest discover -s tests -v
   ```
   Must cover: Excel $\leftrightarrow$ YAML round-trip, 8-way `GF_MUX` formula cache, 3-level `[SUB_CRGS]` + signal-level bidirectional DAG + `Sub Modes` re-solve + Partial Stitch, minimal CRG without `hwif_in`, unlocked PLL (`Lock Gate=N`), mixed `OSC` + OCC At-Speed topologies, and live 10:1 fast-APB vs. slow-clock `CLK_EN_STATUS_*` / `RST_STATUS_*` Verilator + PeakRDL simulation.
2. **PeakRDL + Verilator `-Wall` Co-Compilation**:
   Run `bash csr/gen_csr.sh` to emit `*_csr_pkg.sv` / `*_csr.sv`, then verify **0 Errors / 0 Warnings**:
   ```bash
   verilator --lint-only -Wall -f rtl/crg_filelist.f
   ```
3. **Commercial EDA Signoff Checkpoints** (before major releases):
   * **Genus / DC**: Verify post-synthesis `generate` hierarchy paths (`gen_gf_n/gen_ch[i]`, `gen_sync_50duty/gen_ch[i]`) match SDC pin paths.
   * **Tempus / PrimeTime**: Load Track A (`read_sdc *_func.sdc`) and Track B (`source *_top_integ.tcl`); confirm zero unconstrained endpoints and zero clock collisions.
   * **JasperGold / VC SpyGlass**: Confirm expected waivers for `crg_clk_mux_n` multi-bit reconvergence (`other_en_sync`, `sel_1hot_sync_ch0 & dead_clr_sync_ch0`) and `crg_rst_cause` dual POR synchronizers.