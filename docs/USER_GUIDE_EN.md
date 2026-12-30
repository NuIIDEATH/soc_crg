# SoC CRG Automation Toolchain (V2.2.2) — User Guide

> **Target Audience**: SoC Architects, RTL/DV Engineers, Synthesis/PnR/STA Backend Engineers, DFT Engineers, CDC/RDC Signoff Engineers, and Embedded Firmware (FW) Engineers.
> **Core Architecture**: Python Toolchain + [`soc_csr_gen`](https://github.com/NuIIDEATH/soc_csr_gen) (SystemRDL 2.0 & In-Process PeakRDL Backend) + 23-Module Silicon-Hardened `crg_lib` Primitive Library.

---

## 1. Overview & Deliverables

Using a **3-Sheet workbook (`.xlsx`)** or **Git-friendly YAML (`.yaml`/`.yml`)** as the Single Source of Truth (SSOT), the toolchain generates a fully synchronized suite of ASIC tapeout deliverables:

| Directory | Key Deliverables | Target Team & Purpose |
| :--- | :--- | :--- |
| `specs/` | `<mod>.yaml`, `<mod>.xlsx` | Parsed source snapshots under the output root for one block or inside the full or partial overview directory for stitched designs. |
| `csr/` | `<mod>_csr.rdl`, `<mod>_csr.xlsx`, `gen_csr.sh`, `soc_crg_top.rdl`, `soc_crg_top.xlsx`, `gen_soc_csr.sh` | **RTL / DV / FW**: SystemRDL 2.0 & styled CSR Block/Map Excel workbooks emitted via `soc_csr_gen` (supporting `apb3-flat`/`apb4-flat`/`axi4-lite-flat`, optional SoC-managed base addresses, atomic `_SET`/`_CLR`, and cold/warm reset separation). In-process PeakRDL generates RTL, `*_hwif.rpt`, UVM RAL, C Headers, single-file offline HTML docs, and IP-XACT. |
| `rtl/` | `<mod>.sv`, `<mod>_clk_tree.sv`, `<mod>_rst_tree.sv`, `crg_filelist.f`, `crg_filelist_abs.f` | **RTL / DV / Synthesis**: Synthesizable SystemVerilog-2012 RTL featuring 1-bit toggle CDC handshakes, 4-mode CBC sequencers, phase-aligned divider groups, and DFT bypasses. |
| `sdc/` | `{synopsys,cadence,vivado}/modes/<scope>_{default\|mode_<m>}_{core\|standalone}.sdc`, `{synopsys,cadence,vivado}/dft_modes/<scope>_dft_<mode>.sdc`, `<scope>_sdc_manifest.yaml` (v1.2), `<scope>_vc_cdc.sdc` | Compile-time static 3-dialect timing/DFT constraints, v1.2 per-mode manifest, and structural analysis view |
| `constraints/` | `<mod>_dont_touch.tcl`, `constraints/*_cts_*.tcl`, `<mod>_dft_nonscan.tcl`, `<mod>_dft_handoff.yaml`, `<mod>_{vc_spyglass,vc_cdc,jaspergold_cdc}.tcl`, waiver templates (`*_vc_cdc_waiver.tcl`, `*_jg_{cdc,superlint}_waiver.tcl`); stitched overview also emits `<scope>_upf_handoff.yaml` | Protect hierarchy and clock anchors, configure CTS skew groups and ignore pins, configure CDC/RDC checks, and hand off DFT non-scan exclusions and power domains. |
| `dv/` | `<mod>_sva.sv`, `<mod>_sva.f` | **DV / Formal**: Zero-intrusive `bind` SVA (10 assertion categories + coverage; opt-in via `+define+CRG_SVA_AUTO_BIND`, disabled by default; excluded from synthesis `crg_filelist.f`). |
| `diagram/` | `<mod>_{clock,reset}_tree.{html,svg,drawio}`, `<mod>_clock_tree_mode_<m>.svg` | **Architecture / Review**: Zero-CDN offline interactive schematic viewer (search, trace, async domain highlight, DVFS switcher), per-mode static SVGs, and editable XML. |
| `docs/` | `<mod>_spec.md`, `<mod>_ir.yaml`, `soc_full_overview.md` | **All Teams / FW**: Markdown architecture specification, copy-pasteable Firmware Bring-Up sequences, and machine-readable post-analysis IR. |

### 1.1 Excel Input & Interactive Deliverable Preview (`examples/hierarchical/top_crg.xlsx --run-peakrdl`)

| Excel Input — `1_Overview` (`[SUB_CRGS]` / `[CLK_SOURCES]` / `[RST_SOURCES]`) | Excel Input — `2_Clock_Tree` (MUX / DIV / ICG / OCC & DVFS Modes) |
| :---: | :---: |
| ![Excel Input 1_Overview](images/excel_input_overview.png) | ![Excel Input 2_Clock_Tree](images/excel_input_clock_tree.png) |

| Full-Chip Interactive Clock Tree (`TURBO` DVFS) | Subsystem DVFS (`LP` Mode) + CSR Overlay & Inspector |
| :---: | :---: |
| ![Full-Chip Interactive Clock Tree](images/soc_clock_tree_interactive.png) | ![CPU Subsystem Clock Tree in LP DVFS Mode](images/cpu_clock_tree_dvfs_lp.png) |

| Interactive Reset Tree & Cold-POR `RST_CAUSE` | Offline CSR Address Map & Trace Workbench (`soc_csr_gen` v1.1) |
| :---: | :---: |
| ![Top CRG Interactive Reset Tree](images/soc_reset_tree_interactive.png) | ![Offline CSR HTML with Trace Workbench v2](images/soc_csr_workbench.png) |

---

## 2. CLI Reference (`crg_gen.py`)

### 2.1 Basic Syntax

```bash
python3 tools/crg_gen.py <spec1.xlsx|yaml> [spec2.xlsx|yaml ...] [OPTIONS]
```

### 2.2 Options, Impact & Recommended Usage

| Option | Default | Meaning & Concrete Impact | Recommended Usage |
| :--- | :--- | :--- | :--- |
| Input files (positional) | Required | One or more `.xlsx` / `.yaml` / `.yml` spec files. A single file enters **Standalone Mode**; multiple files or specs expanding `[SUB_CRGS]` automatically enter **Multi-CRG Stitch Mode** (generating `soc_overview/` or `<scope>_overview/`). | Pass 1 file for block-level work; pass the top-level file (with `[SUB_CRGS]`) or multiple files for full-chip/subsystem stitching. |
| `-o`, `--out-dir` | `output` | Root output directory. Standalone mode writes `csr/ rtl/ sdc/ ...` directly under it; Multi-CRG mode creates `<out-dir>/<module_name>/` per unique RTL module plus `<out-dir>/<scope>_overview/`. | Isolate builds by release or milestone (e.g., `-o build/crg_v2_1`). |
| `--no-recurse` | Off | Disables automatic recursive expansion of `[SUB_CRGS]` mounted child specs. Only processes files explicitly passed on the CLI. | Use when checking or regenerating only a parent CRG block without triggering full-chip stitching. |
| `--crg-lib-rel` | Auto (relative to `rtl/`) | Absolute or relative path to `crg_lib` written into `crg_filelist.f`. For relative paths only, multi-CRG mode prepends `../` for sub-directories and `overview/rtl/`. | Adjust to match your repository depth so simulators/synthesizers can compile directly with `-f crg_filelist.f`. |
| `--export-specs` / `--no-export-specs` | On | Export both formats after validation. Check-only mode skips automatic exports. | Explicit format directories still apply with either opt-out. |
| `--export-yaml <DIR>` | `specs/` | Exports root and recursively loaded child specs before temporary CLI overrides as clean, Git-diff-friendly `.yaml` SSOT files into `<DIR>`. | Edit the workbook for visual convenience, then export YAML to commit into Git for code review. |
| `--export-xlsx <DIR>` | `specs/` | Recursively exports root and mounted source specs without CLI overrides into formatted 3-Sheet `.xlsx` workbooks with native dropdowns, conditional gray-out, and hidden `_MC`/`_MD` formula engines. | Regenerate polished worksheets from YAML SSOT for cross-team architecture reviews. |
| `--run-peakrdl` | Off | Invokes PeakRDL in-process via `soc_csr_gen` after generating `.rdl` files to produce `*_csr_pkg.sv`, `*_csr.sv`, `*_csr_hwif.rpt`, UVM RAL, C headers, single-file offline HTML CSR docs, and IP-XACT. | Enable in CI or local RTL/DV builds after `uv sync` installs `soc_csr_gen`. |
| `--mux-policy` | `""` | Overrides MUX STA policy: `LOCK_MAX` / `LOCK_FIRST` / `EXPAND` overrides `CONFIG.default_mux_policy` for blank MUX rows; `FORCE_*` overrides **all** MUX rows. | Use `FORCE_LOCK_MAX` for fast early-stage synthesis/STA closure; use `EXPAND` (default) for signoff. |
| `--check-only` | Off | Runs full single-block and cross-CRG DRC validation without writing files unless a format-specific export directory is supplied. Exits with code `0` on pass, `1` on error. | Ideal for Git pre-commit hooks and CI pull-request gates. |
| `--json-report` | Off | Emits pure structured JSON (`{"status","errors","warnings"}`) to `stdout` (diagnostic logs go to `stderr`). | Machine-readable feedback for LLM Agents / CI pipelines. |
| `--print-contract` | Off | Prints [CRG_LLM_YAML_CONTRACT.md](CRG_LLM_YAML_CONTRACT.md) path and full YAML schema contract and exits. | One-shot schema & enum discovery for AI Agents. |
| `--init-yaml <OUT>` | `None` | Writes a minimal valid CRG YAML SSOT template that passes `--check-only` and exits. | Scaffolding starting point for new CRG blocks. |
| `--cdc-constraint-mode` | `layered` | Selects inline layered CDC timing (`layered`) vs. pure asynchronous groups (`strict-async`). | Keep `layered` for standard signoff; use `strict-async` when external constraints own CDC timing. |
| `--strict-async-groups` | Off | Shorthand for `--cdc-constraint-mode strict-async`. | Use for pre-v21.x flows or externally owned CDC delay signoff. |
| `--cdc-default-max-delay` | `20.0` ns | Layer-1 fallback max-delay ceiling between asynchronous groups. | Keep `20.0` ns normally; set `0` during strict path audits. |
| `--cdc-strict-audit` | Off | Shorthand for `--cdc-default-max-delay 0` to expose unconstrained crossings. | Run periodically before tapeout to verify zero uncaptured CDC paths. |
| `--cdc-sync-margin` | `0.8` | Multibit handshake bus skew fraction in `(0, 1]`. | Keep `0.8` unless tighter margin is mandated by signoff rules. |
| `--cdc-target-flow` | `asic` | Metadata flag and `*_vc_cdc.sdc` stop-propagation switch (all 3 dialects `synopsys`/`cadence`/`vivado` are always emitted). | Keep `asic` by default; set `fpga` for FPGA metadata. |
| `--emit-manifest / --no-emit-manifest` | On | Controls emission of `<scope>_sdc_manifest.yaml` (schema v1.2). | Keep enabled for automated top-level integration scripts. |
| `--legacy-sdc` | Off | Deprecated compatibility flag (all runs now emit static 3-dialect SDC + Manifest v1.2). | Omit in new flows. |
| `--hier <PATH>` | — | Overrides instance path for single-block companion scripts; static `*_core.sdc` and `dft_modes/*.sdc` use `CRG_HIER_PREFIX` / `CRG_BLK_HIER_PREFIX`. | Pass `--hier` for subsystem-top scripts; set `CRG_HIER_PREFIX` when sourcing static core SDCs. |

> **Snapshot Export Notes**: Explicit `--export-yaml` / `--export-xlsx` directories override only that format and capture the source spec before temporary CLI overrides. Recursive exports rewrite `spec_file` links per format (`--no-recurse` exports only the current level). Automatic exports skip input paths; choose separate explicit directories to avoid overwriting originals. YAML-only fields without workbook columns (`hw_clk_ack`, `hw_req_src_clk`, `allow_lower_asil: true`, and active-high reset outputs `active_low: false`) emit a warning when exporting `.xlsx` — keep YAML as the complete SSOT.
>
> **IR ABI Drift Audit**: `python3 tools/crg_diff.py old_ir.yaml new_ir.yaml [--fail-on-breaking] [--json]` compares both `crg_block_ir` and `soc_full_crg_ir` snapshots, classifying changes into `BREAKING` vs `NON-BREAKING` (including `hw_req_src_clk` and root duty-cycle drift).

---

## 3. Specification Guide (3-Sheet XLSX & YAML SSOT)

### 3.1 Sheet 1: `1_Overview`

* **`[CONFIG]`**: Global module and feature settings.
  * `crg_role`: `TOP` (full-chip root) or `SUBSYS` (subsystem CRG; triggers **Partial Stitch** if stitched without a `TOP` CRG).
  * `block_hier` / `crg_hier`: Physical container path inside the block and the CRG instance name (combined as `hier_instance`).
  * `apb_base_addr` / `apb_addr_width`: naturally aligned APB base address (optional — omit/leave blank to delegate global base allocation to an upper-level `soc_csr_gen` SoC Map) and aperture width (`8..20` bits). Note: In `[SUB_CRGS]`, parent `APB Offset` and child `apb_base_addr` are **additive** (recommended: omit or set child `apb_base_addr = 0x0` and manage base addresses centrally in parent `[SUB_CRGS]`).
  * `csr_cpuif`: CSR slave bus interface (`apb3-flat` default | `apb4-flat` | `axi4-lite-flat`).
  * `dft_occ_mode`:
    * `PLACEHOLDER` (default) instantiates `crg_occ_stub` for in-place replacement during OCC insertion.
    * `INTERNAL`: Instantiates the behavioral/macro `crg_occ` primitive with scan chain ports (`dft_occ_si`/`so`).
    * `EXTERNAL`: Instantiates a plain `crg_clk_buf`; OCCs are inserted externally outside the CRG.
  * `default_mux_policy`: Default STA policy for MUXes with a blank `MUX Policy` (`EXPAND` | `LOCK_MAX` | `LOCK_FIRST`).
  * `auto_clk_anchor`: `Y` *(Default)* automatically inserts `size_only` `crg_clk_buf` anchors on `DIV`, `INV`, `SYNC_DIV`, and exported/expanded `MUX` outputs to immunize SDC pins against synthesis flattening.
  * `cdc_constraint_mode` and `cdc_target_flow` default to `layered` and `asic`. The default ceiling `cdc_default_max_delay` is 20 ns and the default handshake fraction `cdc_sync_margin` is 0.8.
  * `cdc_sync_stages`: Global `crg_cdc_sync` synchronizer depth (`2..4`, default `2`), automatically propagated to RTL and CDC/RDC scripts.
  * `enable_clk_en_status` / `enable_rst_status`: `Y` *(Default)* auto-generates paired 4-byte RO `CLK_EN_STATUS_<SUBSYS>` and `RST_STATUS_<SUBSYS>` registers immediately after each `CLK_EN_<SUBSYS>` / `SW_RST_<SUBSYS>` triplet with 1:1 bit/field/ECO-lock parity (1-cycle settled FF Q-pin in target clock/CBC domain + `crg_cdc_sync` into APB; `RST_STATUS` always reports `1=Deasserted/Running, 0=In Reset`).
  * `export_hw_status`: `Y` *(Default `N`)* exports PMU/GIC hardware status pins (`hw_pll_lock_*`, `hw_cbc_busy_*`, `hw_rst_cause_*`) at the CRG top level.
  * `rst_mask_mode`: Functional-safety reservation (`ALWAYS` default | `DEBUG_GATED` exports `lcs_debug_en` and gates `RST_MASK` by `reg_rst_mask & lcs_debug_en` | `DISABLED` omits `RST_MASK` CSR and `crg_rst_or2`).
  * `asil_level`: CRG safety integrity level (`QM` default | `ASIL_A`..`ASIL_D`). During stitching, lower-ASIL driving higher-ASIL non-shared clock/reset links fails FFI DRC unless the destination `TOP_IN` explicitly sets `allow_lower_asil: true` (downgraded to a warning). All generated RTL, SVA, RDL, SDC, Tcl scripts, and `*_ir.yaml` embed a deterministic `Spec-SHA256` provenance digest (ignored by `crg_diff.py`).
* **`[CLK_SOURCES]`**: Root clock inputs (`OSC`, `PLL`, `LOCAL_PLL`, `TOP_IN`, `PAD`, `SCAN`).
  * `Lock Gate` (`Y`/`N`): Valid for `PLL`/`LOCAL_PLL` (default `Y`) and `PAD` (default `N`). `Y` inserts `crg_pll_gate` (`<src>_lock` port + lock-synchronized gating + `PLL_STATUS` CSR); `N` omits lock gating (PLLs still get `u_dft_pll_bypass_*`).
  * `Source Pin`: Standalone `*_standalone.sdc` uses the named input port. In single-block `*_core.sdc`, a macro pin (`u_pll/OUT`) is prefixed by `CRG_BLK_HIER_PREFIX` (defaults to empty, does not auto-derive parent of `CRG_HIER_PREFIX`); root scope and physical targets are exported in Manifest v1.2 `clock_sources`. Stitched views resolve actual source locations (blank = default port/CRG pin; `i_clk` = top port; `u_pll/OUT` = macro pin; `CRG_PIN` = force CRG boundary pin).
* **`[RST_SOURCES]`**: Root reset inputs (`POR`, `WDT`, `SW_GLB`, `EXT`, `DBG`, `TOP_IN`). Non-`POR`/`TOP_IN` sources are automatically recorded by `crg_rst_cause` (cold-POR sticky latch); `WDT`/`DBG` sources also get software mask bits in `RST_MASK`.
* **`[MODES]`**: 8 default Operating Mode / DVFS voltage corner slots (expanding automatically for more modes; e.g., `LP`, `NOM`, `TURBO`). `Sub Modes` maps parent modes to child CRG modes (e.g., `cpu=NOM, npu=TURBO`).
* Enter each child instance in the parent’s `[SUB_CRGS]` table. Repeat `Spec File` with a unique `Mount ID`, `Hier Path` and `APB Offset` per instance. Use `Port Map` for local aliases.

### 3.2 Sheet 2: `2_Clock_Tree` (1 Row = 1 Clock Channel)

Each row is automatically lowered into atomic hardware stages in strict tapeout order: **`MUX -> DIV / SYNC_DIV / CLKEN -> ICG -> OCC`**.
* **`MUX Type`**: `NONE`, `GF_MUX` (glitch-free 2-FF mutually-exclusive handover serialized by ch0; **index 0 is the arbitration clock and must stay continuously active across boot and all `[MODES]` even when switched away to another channel**; always poll `switch_busy == 0` and `active_sel == (1 << sel)` before gating or relocking the old source), or `MUX` (static combo).
* **`Div Type` & `Div Ratio`**:
  * `INT`: 50%-duty even/odd integer divider (`3` for fixed `/3`; `2-8 3` for dynamic min=2, max=8, default=3).
  * `SYNC_ICG` / `SYNC_50DUTY`: Phase-aligned synchronous divider group (requires `Sync Group` name; updates atomically at the LCM wrap boundary).
  * `CLKEN` / `CLKEN_ALIGN`: 1-cycle synchronous enable pulse (no generated clock tree; preserves the `/N` pulse interval in At-Speed capture to protect N-cycle MCPs).
  * `INV`: 180-degree balanced clock inverter.
* **`Async Group`** overrides require a clock-generating stage. Locked MUXes, gates, buffers and OCCs inherit the upstream domain.
* **`ICG Mode`**: `NONE`, `FIXED_ON`, `SW_ON` / `SW_OFF` (boot 1/0, atomic `_SET`/`_CLR` + RO `CLK_EN_STATUS_*` CSRs), or `SW_ON_HW` / `SW_OFF_HW` (exposes `hw_clk_req_<ch>`). Optional YAML-only fields: `hw_clk_ack: true` exports a synchronized `hw_clk_ack_<ch>` port; `hw_req_src_clk` (`EXTERNAL`, `<local_clk>`, or `<src_crg_id>.<clk_name>`) closes Layer 2 CDC on `hw_clk_req_*` at compile time with bit-exact vector expansion.
* **`DFT OCC`**: `Y` inserts an At-Speed OCC at the channel output (after MUX & DIV).
* **`Reg Offset`**: Optional ECO lock: `0x0040` (register offset), `bit:5` (bit position in `CLK_EN_<SUBSYS>`), or `0x0040, bit:5`.
* **`Mode: <NAME>` columns**: Pick achievable `<freq> MHz (<src>/<div_ratio>)` from live dropdowns, or type custom MHz, `pll@1600/1`, `/4`, or `OFF`.

### 3.3 Sheet 3: `3_Reset_Tree`

* **`Reset Mode`**:
  * `SYNC`: Standard 2-FF async-assert, sync-deassert reset synchronizer (`crg_rst_sync`).
  * `ASYNC_PASS`: Glitch-safe DFT-bypassed pass-through for IPs with internal reset synchronizers.
  * `CBC_ASYNC`: Clock Branch Controller — gates paired ICG(s) OFF before asserting reset (`ST_GATE_PRE -> ST_RST_HOLD -> ST_RST_PARK`).
  * `CBC_SYNC_CLKON`: Clock Branch Controller for synchronous-reset IPs — forces paired ICG(s) ON during `ST_RST_HOLD`, then parks with clocks OFF in `ST_RST_PARK` to save dynamic power.
* **`CBC Clocks`**: Comma-separated ICG clock(s) controlled by a single CBC (supports 1:1 and 1:N multi-ICG CBCs sharing the same ungated parent clock).
* **`Active Low` (YAML `active_low`)**: `Y` *(Default)* outputs an active-low reset; `N` inverts at the output for active-high PHY resets (`RST_STATUS_*` always keeps `1=Deasserted/Running, 0=In Reset`).

---

## 4. Recommended Workflows by Team

### 4.1 Architecture & Spec Review
```bash
# Validate specs without generating files
python3 tools/crg_gen.py specs/top_crg.xlsx --check-only

# Export Git-friendly YAML SSOT & open interactive HTML diagrams
python3 tools/crg_gen.py specs/top_crg.xlsx -o build/crg --export-yaml specs/yaml
```

### 4.2 RTL & DV (Simulation + PeakRDL)
```bash
# Generate RTL + invoke PeakRDL automatically
python3 tools/crg_gen.py specs/top_crg.xlsx -o build/crg --run-peakrdl

# Lint & cross-verify RTL, SVA, RDL, IR, SDC, CTS and Manifests
python3 tools/verify_artifacts.py build/crg
```
*Note*: Behavioral `crg_lib` requires no macro defines for simulation. For ASIC gate-level synthesis, pass `+define+CRG_TECH_ASIC_STD`.

During at-speed capture and MBIST, the divider starts at `div_default`. A standalone programmable DIV with minimum ratio 1 uses bypass. MBIST retains functional APB clocking with the scan clock parked.

### 4.3 Static 3-Dialect Timing Integration & ETM Anchors

Every generation emits compile-time fully static constraints under `sdc/{synopsys,cadence,vivado}/modes/` and `dft_modes/`:

* **Standalone (`*_standalone.sdc`)**: Load `<scope>_{default|mode_<m>}_standalone.sdc` directly for self-contained verification (includes root clocks, static clock groups, Layer 1/2 bounds, `vclk_async_rst`, and 0 ns standalone boundary budgets; locally resolved `hw_req_src_clk` ports bind `set_input_delay` directly to their launch clock).
* **Top-level integration (`*_core.sdc` + Manifest v1.2)**: Omits `set_clock_groups` and `vclk_async_rst`; contains root/generated clocks, mode `set_case_analysis`/clock stops, internal reset exceptions, and Layer 2 synchronizer/shadow-bus bounds. Set `CRG_HIER_PREFIX` (and `CRG_BLK_HIER_PREFIX` for single-block external macro pins) before loading, or strip `# @crg_preamble_begin`..`# @crg_preamble_end` for literal path substitution.
* **Zero-Regex ETM Pruning Anchors (all 3 dialects, `modes/*` & `dft_modes/*`)**:
  * `# @crg_inst_begin <crg_id> <rel_hier>` .. `# @crg_inst_end <crg_id>`: wraps per-CRG constraints without nesting;
  * `# @crg_ext_root_begin <port>` .. `# @crg_ext_root_end`: Partial-Stitch container-level external clocks or single-CRG `TOP_IN` roots (`scope: external_top_in`);
  * `# @crg_shared_root_begin <clock>` .. `# @crg_shared_root_end`: container-level shared roots outside `owner_crg`'s `@crg_inst` (paired with `shared_root_clocks` carrying `period_ns`, `duty_cycle`, `target_kind`, `target`, and consumer `pins`);
  * `# @crg_hw_req_cross_begin <dst_crg_id> <src_crg_id> <port>` .. `# @crg_hw_req_cross_end ...`: container-level cross-CRG `hw_req` Layer 2 CDC blocks (preventing dangling `-from` clocks when the launch CRG is pruned as an ETM).

```tcl
# Subsystem core integration (read_sdc for Synopsys/Cadence; read_xdc -unmanaged for Vivado)
set CRG_HIER_PREFIX u_cpu_sub/u_cpu_crg
read_sdc [file join $CRG_SDC_DIR cadence modes cpu_subsys_crg_default_core.sdc]
```

`--emit-manifest` writes a version **1.2** manifest by default, exporting `crg_instances` (`rel_hier`, `all_clocks`, `drives_clocks`), per-mode snapshots (`default_view` and `modes[]` with `clock_periods_ns`, `clock_sources`, `output_clocks`, `domains`, `inst_clocks`, `hw_req_dst_clocks`, `external_boundary_clocks`, `shared_root_clocks`, `exclusive_pairs`, `explicit_async_pairs`, `gated_off_outputs`, `output_periods_ns`, `clken_ratios`, `clken_parent_clocks` enforcing 3-way clock conservation), `artifacts.sdc.dialects`, `domain_metadata`, `hw_req_inputs` (`crg_id`, `resolved_in_crg`, `src_clk`, `src_crg_id`, `is_vector`, `bit_index`, `data_pin_suffixes`, `sync_inst_variants`), `reset_inputs`, and `internal_cdc_pairs`. All static `*_core.sdc`, `*_standalone.sdc`, and `dft_modes/*.sdc` files contain zero `proc`/`foreach`/`switch`/`::CRG_*`/`$_view`. Vivado XDC files unconditionally require `read_xdc -unmanaged <file>`. Use `--no-emit-manifest` to disable the manifest. When a cell exception also affects synchronous capture alternatives on the same register, the generator preserves synchronous timing and emits a comment; verify asynchronous budgets in a mode selecting a single MUX branch.

#### Inline CDC timing and hierarchy checks

Set `CRG_SDC_DIR` and `CRG_CONSTRAINT_DIR` to absolute paths accessible to every worker. The crossing scripts resolve SDC paths from their own location unless overridden. Load `*_vc_spyglass.tcl` once after elaboration and before the first check. Enable both crossing analyses before reading RTL. Confirm each reset ordering assumption against the system reset protocol.

Read one functional or mode SDC per timing scenario. CLI options override YAML `config` and workbook settings. The stitched view uses the TOP settings, or the first CLI input (`entry_crg_id`) for a partial stitch without TOP. Each block retains its own synchronizer depth.

| CLI | Configuration key | Behavior |
| --- | --- | --- |
| `--cdc-constraint-mode` | `cdc_constraint_mode` | `layered` enables `-allow_paths` for ASIC timing. `strict-async` delegates delay constraints to the integrator. |
| `--cdc-default-max-delay` | `cdc_default_max_delay` | The ceiling is 20 ns in both directions. Use 0 or `--cdc-strict-audit` to expose paths without tighter exceptions. |
| `--cdc-sync-margin` | `cdc_sync_margin` | The handshake fraction defaults to 0.8 and must be in (0, 1]. |
| `--cdc-target-flow` | `cdc_target_flow` | Metadata flag and `*_vc_cdc.sdc` stop-propagation switch (all 3 dialects `synopsys`/`cadence`/`vivado` are always emitted). ASIC dialects use `-ignore_clock_latency` with hold exemptions; Vivado uses `-datapath_only`, omits hierarchical clock stops, and unconditionally requires `read_xdc -unmanaged <file>` due to empty-collection `if` guards. |

The single-bit bound is the shorter clock period. Divider, clock-enable and synchronous group buses use `cdc_sync_margin × (cdc_sync_stages − 1) × destination period`. Each mode resolves its active clocks. Same-domain and exclusive pairs retain their timing relationships. Standalone primary inputs receive no tight endpoint budget. Structural analysis reads `*_vc_cdc.sdc` with plain asynchronous groups.

Older placement flows before v21.x may count clock latency. Upgrade or use `--strict-async-groups` with physical constraints. After mapping, inspect `report_exceptions -ignored`, path segmentation, asynchronous hold violations and actual paths from every shadow register to its load register.

Before `compare_block_to_top`, compare generated clock source pins, reset input delays (0 ns) and the virtual reset clock period (100 ns). Internally connected resets cease to be boundary inputs. Never apply `set_output_delay` to clock outputs such as `clk_*_o` (`CLK_0026`).

For synthesis preservation vs. PnR CTS, keep the two scripts separate:
* Source `constraints/*_dont_touch.tcl` after elaboration and again after mapping (protects CRG container/ancestor hierarchies, anchors, and leaf cells; supports scalar `CRG_HIER`, `CRG_SDC_HIER`, or `CRG_HIER(<id>)` array).
* Source `constraints/*_cts_*.tcl` once per scenario during PnR/CTS after clocks are defined to create per-instance `SYNC_DIV` skew groups and CTS ignore pins, and verify the created skew-group count matches the active master branches.

Hierarchical generated clocks and case analysis can trigger `HIER_001`. Verify `ungroup_ok=false`, `boundary_opto=false` and the mapped clock anchor before granting an object-specific waiver. Generated SDC files append **commented-only** signoff review templates (zero active constraint impact) bound to concrete instance paths:
* CBC reset-release multicycle path (`# set_multicycle_path ... -rise_from`): uncomment only after confirming `rst_out_n` has no non-CBC always-on fanout;
* Half-cycle `posedge -> negedge` timing review (`# report_timing -rise_from ... -fall_to`) for dynamic/odd `DIV` and `SYNC_50DUTY` channels (`clk_neg_q*`);
* Representative per-object `HIER_001` anchor waiver example (`# create_waiver -rule HIER_001`).

Use the standalone CTS script when only skew groups and ignore pins are needed. It detects the available interface. Avoid creating the same groups twice in one scenario.

Perform multi-CRG stitching inside `soc_crg` via `[SUB_CRGS]` to produce unified `soc_full` static SDC views. In layered FPGA timing (`vivado/`), `-datapath_only` covers asynchronous clock pairs while exclusive groups and `vclk_async_rst` remain; load with `read_xdc -unmanaged`.

### 4.4 DFT handoff

During MBIST, asserting `dft_rst_n=0` also resets the lock qualification chain through `por_rst_dft_n`. Outputs of `crg_pll_gate` may stop. Stop issuing transactions first. Keep the reference and PLL running, release reset and wait for lock synchronization and gate reopening before starting the memory test. Use an independent clock for the wait.

For emulation, verify odd dividers, both-edge logic and low-level gate latches against the target clock model. Check duty cycle, pulse count and half-cycle timing after conversion.
Use `dft_occ_mode = PLACEHOLDER` for downstream OCC insertion. The DFT flow defines test clocks; the generator omits legacy test-clock scan SDC files (static CRG-internal DFT case-analysis files live under `sdc/<dialect>/dft_modes/`).
1. Read `constraints/<scope>_dft_handoff.yaml` for OCC insertion points, 6-mode control port truth tables (including `MBIST`), and reset bypass maps.
2. Source `constraints/<scope>_dft_nonscan.tcl` (keeps `u_csr` scannable; excludes all clock/reset/sync/CBC/cause flops).
3. Load one of the 5 static DFT mode files under `sdc/<dialect>/dft_modes/<scope>_dft_{stuckat_shift,stuckat_capture,atspeed_shift,atspeed_capture,mbist}.sdc` with `CRG_HIER_PREFIX` set (lines tagged `;# @dft_scan_en` may be stripped when the DFT tool owns `scan_en`).

### 4.5 CDC / RDC signoff
Initialize crossing checks before elaboration. Follow the working directory instructions in the generated scripts. Verify clock pairs, reset polarity, synchronizer depth, quasi-static signals and divider handshakes.
Save the unfiltered report and review each waiver by instance before applying it. Both `constraints/*_vc_cdc_waiver.tcl` and `constraints/*_jg_cdc_waiver.tcl` are emitted fully commented and never auto-sourced.
* *Expected Waiver Note*: `crg_clk_mux_n` multi-bit synchronizer reconvergence (`other_en_sync`, `sel_1hot_sync_ch0`) is glitch-safe by design via mutual exclusion and ICG negative-level latching; `crg_rst_cause` dual-POR release skew (`u_rst_cause/u_sync_por_rst`) and async cause capture (`SETUP_RESET_ASSERT_MISSING`) are listed with concrete paths in the waiver templates.

### 4.6 Embedded Firmware (FW)
* Run `soc_overview/csr/gen_soc_csr.sh` to generate flat chip-wide C headers (`--explode-top --instantiate`).
* Allow one APB cycle after `_SET` or `_CLR` before reading the main register, then poll settled status. After synchronized POR release, reset causes are masked for `RST_SYNC_STAGES + SYNC_STAGES` cycles.
* Follow the tailored, copy-pasteable bring-up sequences in `docs/<mod>_spec.md` (atomic `_SET`/`_CLR` gating + `CLK_EN_STATUS_*` settled polling, `MUX_STATUS_*.switch_busy` polling, `SYNC_DIV_CTRL_*` atomic updates, and `CBC_STATUS` / `RST_STATUS_*` polling).

---

## 5. Common Built-In DRC Errors & Quick Fixes

| DRC Message | Root Cause & Fix |
| :--- | :--- |
| `GF_MUX default sel=0 branch depends on default-OFF gate` | `GF_MUX` boots on `parents[0]`. Place an always-on safe clock (e.g., `osc_24m`) first in `Source Clocks`. |
| `APB clock depends on default-OFF clock gate` / `SW_HOLD reset` | CSR boot deadlock. Ensure `apb_clk` is ungated/`FIXED_ON` and `apb_rst` is `NONE` (not `SW_HOLD`). |
| `Divider is downstream of OCC` | Post-OCC dividers swallow 2-pulse At-Speed capture bursts. Always set `DFT OCC = Y` on the final post-divider channel. |
| `Cross-CRG APB Overlap` | Two CRG instances have overlapping `[apb_base_addr, +2^apb_addr_width)` windows. Adjust `APB Offset` in `[SUB_CRGS]` or `apb_base_addr`. |
| `Cross-CRG DFT Port Mismatch` / `Signal-level cycle` | Stitched CRGs disagree on custom `dft_*` port names, or bidirectional clock/reset links form a signal-level cycle. Align `dft_*` names and break the cyclic dependency. |
| `DFT At-Speed Shift Warning: apb_clk shares OSC with OCC branch` | Under `ATSPEED_SHIFT`, `u_dft_scan_mux_*` keeps `OSC` running for OCCs, starving non-OCC `u_csr`. Add OCC to all branches or split root sources. |
