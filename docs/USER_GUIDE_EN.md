# SoC CRG Automation Toolchain (V2.2.1) — User Guide

> **Target Audience**: SoC Architects, RTL/DV Engineers, Synthesis/PnR/STA Backend Engineers, DFT Engineers, CDC/RDC Signoff Engineers, and Embedded Firmware (FW) Engineers.
> **Core Architecture**: Zero-dependency Python Toolchain + 23-Module Silicon-Hardened `crg_lib` Primitive Library + Open-Source PeakRDL (SystemRDL 2.0).

---

## 1. Overview & Deliverables

Using a **3-Sheet Excel workbook (`.xlsx`)** or **Git-friendly YAML (`.yaml`/`.yml`)** as the Single Source of Truth (SSOT), the toolchain generates a fully synchronized suite of ASIC tapeout deliverables:

| Directory | Key Deliverables | Target Team & Purpose |
| :--- | :--- | :--- |
| `csr/` | `<mod>_csr.rdl`, `gen_csr.sh`, `soc_crg_top.rdl` | **RTL / DV / FW**: SystemRDL 2.0 CSR definitions (atomic `_SET`/`_CLR` triplets + cold/warm reset separation). Run PeakRDL to generate APB3 RTL, UVM RAL, C Headers, HTML docs, and IP-XACT. |
| `rtl/` | `<mod>.sv`, `<mod>_clk_tree.sv`, `<mod>_rst_tree.sv`, `crg_filelist.f`, `crg_filelist_abs.f` | **RTL / DV / Synthesis**: Synthesizable SystemVerilog-2012 RTL featuring 1-bit toggle CDC handshakes, 4-mode CBC sequencers, phase-aligned divider groups, and DFT bypasses. |
| `sdc/` | `<mod>_vc_cdc.sdc`, `<mod>_func.sdc`, `<mod>_mode_<m>.sdc`, `<mod>_top_integ.tcl` | **STA / Synthesis / PnR**: 100% Functional & DVFS Mode signoff (Track A pure static standard SDC 2.1 + Track B top-level integration Tcl; test clocks owned by commercial DFT tools). |
| `constraints/` | `<mod>_dont_touch.tcl`, `<mod>_vc_spyglass.tcl`, `<mod>_jaspergold_cdc.tcl`, `<mod>_jg_cdc_waiver.tcl`, `<mod>_jg_superlint_waiver.tcl`, `<mod>_dft_nonscan.tcl`, `<mod>_dft_crg_case.tcl`, `<mod>_dft_handoff.yaml`, `<mod>_upf_handoff.yaml` | **PnR/CTS / CDC/RDC / DFT / Low-Power**: Adaptive 3-vendor scripts (Synopsys, Cadence, Siemens Tessent), clockless 6-Mode (incl. MBIST) DFT handoff package, and UPF power-domain handoff manifests. |
| `dv/` | `<mod>_sva.sv`, `<mod>_sva.f` | **DV / Formal**: Zero-intrusive `bind` SVA (10 assertion categories + coverage; opt-in via `+define+CRG_SVA_AUTO_BIND`, disabled by default; excluded from synthesis `crg_filelist.f`). |
| `diagram/` | `<mod>_{clock,reset}_tree.{html,svg,drawio}` | **Architecture / Review**: Zero-CDN offline interactive schematic viewer (search, trace, async domain highlight), pure SVG, and editable Draw.io XML. |
| `docs/` | `<mod>_spec.md`, `<mod>_ir.yaml`, `soc_full_overview.md` | **All Teams / FW**: Markdown architecture specification, copy-pasteable Firmware Bring-Up sequences, and machine-readable post-analysis IR. |

---

## 2. CLI Reference (`crg_gen.py`)

### 2.1 Basic Syntax

```bash
python3 tools/crg_gen.py <spec1.xlsx|yaml> [spec2.xlsx|yaml ...] [OPTIONS]
```

### 2.2 Options, Impact & Recommended Usage

| Option | Default | Meaning & Concrete Impact | Recommended Usage |
| :--- | :--- | :--- | :--- |
| `excels` (positional) | Required | One or more `.xlsx` / `.yaml` / `.yml` spec files. A single file enters **Standalone Mode**; multiple files or specs expanding `[SUB_CRGS]` / `[INSTANCES]` automatically enter **Multi-CRG Stitch Mode** (generating `soc_overview/` or `<scope>_overview/`). | Pass 1 file for block-level work; pass the top-level file (with `[SUB_CRGS]`) or multiple files for full-chip/subsystem stitching. |
| `-o`, `--out-dir` | `output` | Root output directory. Standalone mode writes `csr/ rtl/ sdc/ ...` directly under it; Multi-CRG mode creates `<out-dir>/<module_name>/` per unique RTL module plus `<out-dir>/<scope>_overview/`. | Isolate builds by release or milestone (e.g., `-o build/crg_v2_1`). |
| `--no-recurse` | Off | Disables automatic recursive expansion of `[SUB_CRGS]` mounted child specs. Only processes files explicitly passed on the CLI. | Use when checking or regenerating only a parent CRG block without triggering full-chip stitching. |
| `--crg-lib-rel` | Auto (relative to `rtl/`) | Relative path to `crg_lib` written into `crg_filelist.f`. Multi-CRG mode automatically prepends `../` for sub-directories and `overview/rtl/`. | Adjust to match your repository depth so simulators/synthesizers can compile directly with `-f crg_filelist.f`. |
| `--export-yaml <DIR>` | Disabled | Exports parsed top-level specs as clean, Git-diff-friendly `.yaml` SSOT files into `<DIR>`. | Edit in Excel for visual convenience, then export YAML to commit into Git for code review. |
| `--export-xlsx <DIR>` | Disabled | Exports parsed specs back into formatted 3-Sheet `.xlsx` workbooks with native dropdowns, conditional gray-out, and hidden `_MC`/`_MD` formula engines. | Regenerate polished Excel sheets from YAML SSOT for cross-team architecture reviews. |
| `--run-peakrdl` | Off | Automatically invokes `peakrdl` (`csr/gen_csr.sh`) after generating `.rdl` files to produce `*_csr_pkg.sv`, `*_csr.sv`, UVM RAL, C headers, and HTML CSR docs. | Enable in CI or local RTL/DV builds once PeakRDL is installed (`pip install peakrdl peakrdl-regblock peakrdl-uvm peakrdl-cheader peakrdl-html`). |
| `--mux-policy` | `""` | Overrides MUX STA policy: `LOCK_MAX` / `LOCK_FIRST` / `EXPAND` overrides `CONFIG.default_mux_policy` for blank MUX rows; `FORCE_*` overrides **all** MUX rows. | Use `FORCE_LOCK_MAX` for fast early-stage synthesis/STA closure; use `EXPAND` (default) for signoff. |
| `--check-only` | Off | Runs full single-block and cross-CRG DRC validation without writing any output files. Exits with code `0` on pass, `1` on error. | Ideal for Git pre-commit hooks and CI pull-request gates. |
| `--json-report` | Off | Emits pure structured JSON (`{"status","errors","warnings"}`) to `stdout` (diagnostic logs go to `stderr`). | Machine-readable feedback for LLM Agents / CI pipelines. |
| `--print-contract` | Off | Prints [CRG_LLM_YAML_CONTRACT.md](CRG_LLM_YAML_CONTRACT.md) path and full YAML schema contract and exits. | One-shot schema & enum discovery for AI Agents. |
| `--init-yaml <OUT>` | `None` | Writes a minimal valid CRG YAML SSOT template that passes `--check-only` and exits. | Scaffolding starting point for new CRG blocks. |
| `--hier <PATH>` | `None` | Overrides the hierarchy prefix for Standalone Mode SDC/constraints. Pass `--hier ""` to generate bare top-level port SDCs (`[get_ports ...]`). | Pass `--hier ""` for standalone block synthesis/STA; omit (uses `hier_instance`) when targeting a container netlist. |

> **IR ABI Drift Audit**: `python3 tools/crg_diff.py old_ir.yaml new_ir.yaml [--fail-on-breaking] [--json]` compares both `crg_block_ir` and `soc_full_crg_ir` snapshots, classifying changes into `BREAKING` vs `NON-BREAKING`.

---

## 3. Specification Guide (3-Sheet Excel & YAML SSOT)

### 3.1 Sheet 1: `1_Overview`

* **`[CONFIG]`**: Global module and feature settings.
  * `crg_role`: `TOP` (full-chip root) or `SUBSYS` (subsystem CRG; triggers **Partial Stitch** if stitched without a `TOP` CRG).
  * `block_hier` / `crg_hier`: Physical container path inside the block and the CRG instance name (combined as `hier_instance`).
  * `apb_base_addr` / `apb_addr_width`: 4-byte aligned APB base address and aperture width (`8..20` bits). Note: In `[SUB_CRGS]`, parent `APB Offset` and child `apb_base_addr` are **additive** (recommended: set child `apb_base_addr = 0x0` and manage base addresses centrally in parent `[SUB_CRGS]`).
  * `dft_occ_mode`:
    * `PLACEHOLDER` *(Recommended Default)*: Instantiates `crg_occ_stub` buffers so Siemens Tessent / Cadence Modus / Synopsys TestMAX can replace them in-place with commercial OCC macros.
    * `INTERNAL`: Instantiates the behavioral/macro `crg_occ` primitive with scan chain ports (`dft_occ_si`/`so`).
    * `EXTERNAL`: Instantiates a plain `crg_clk_buf`; OCCs are inserted externally outside the CRG.
  * `default_mux_policy`: Default STA policy for MUXes with a blank `MUX Policy` (`EXPAND` | `LOCK_MAX` | `LOCK_FIRST`).
  * `auto_clk_anchor`: `Y` *(Default)* automatically inserts `size_only` `crg_clk_buf` anchors on `DIV`, `INV`, `SYNC_DIV`, and exported/expanded `MUX` outputs to immunize SDC pins against synthesis flattening.
  * `cdc_sync_stages`: Global `crg_cdc_sync` synchronizer depth (`2..4`, default `2`), automatically propagated to RTL, VC SpyGlass, and JasperGold scripts.
  * `enable_clk_en_status` / `enable_rst_status`: `Y` *(Default)* auto-generates paired 4-byte RO `CLK_EN_STATUS_<SUBSYS>` and `RST_STATUS_<SUBSYS>` registers immediately after each `CLK_EN_<SUBSYS>` / `SW_RST_<SUBSYS>` triplet with 1:1 bit/field/ECO-lock parity (1-cycle settled FF Q-pin in target clock/CBC domain + `crg_cdc_sync` into APB; `RST_STATUS` always reports `1=Deasserted/Running, 0=In Reset`).
  * `export_hw_status`: `Y` *(Default `N`)* exports PMU/GIC hardware status pins (`hw_pll_lock_*`, `hw_cbc_busy_*`, `hw_rst_cause_*`) at the CRG top level.
* **`[CLK_SOURCES]`**: Root clock inputs (`OSC`, `PLL`, `LOCAL_PLL`, `TOP_IN`, `PAD`, `SCAN`).
  * `Lock Gate` (`Y`/`N`): For `PLL`/`LOCAL_PLL`, `Y` inserts `crg_pll_gate` (lock-synchronized gating + dead-clock fallback); `N` inserts a lightweight `u_dft_pll_bypass_*` MUX for Stuck-At scan bypass.
  * `Source Pin`: Optional `create_clock` target override (blank = default port/CRG pin; `i_clk` = top port; `u_pll/OUT` = macro pin; `CRG_PIN` = force CRG boundary pin).
* **`[RST_SOURCES]`**: Root reset inputs (`POR`, `WDT`, `SW_GLB`, `EXT`, `DBG`, `TOP_IN`). Non-`POR`/`TOP_IN` sources are automatically recorded by `crg_rst_cause` (cold-POR sticky latch); `WDT`/`DBG` sources also get software mask bits in `RST_MASK`.
* **`[MODES]`**: Up to 8 Operating Modes / DVFS voltage corners (e.g., `LP`, `NOM`, `TURBO`). `Sub Modes` maps parent modes to child CRG modes (e.g., `cpu=NOM, npu=TURBO`).
* **`[SUB_CRGS]` & `[INSTANCES]`**: Recursive hierarchical sub-CRG mounting (`[SUB_CRGS]`) and 1-RTL-to-N-instance reuse (`[INSTANCES]`) with per-instance `Port Map` aliasing (`local_port=src_crg:src_sig`).

### 3.2 Sheet 2: `2_Clock_Tree` (1 Row = 1 Clock Channel)

Each row is automatically lowered into atomic hardware stages in strict tapeout order: **`MUX -> DIV / SYNC_DIV / CLKEN -> ICG -> OCC`**.
* **`MUX Type`**: `NONE`, `GF_MUX` (glitch-free 2-FF handover with automatic dead-clock fallback to ch0; **always put an always-on safe clock on index 0**), or `MUX` (static combo).
* **`Div Type` & `Div Ratio`**:
  * `INT`: 50%-duty even/odd integer divider (`3` for fixed `/3`; `2-8 3` for dynamic min=2, max=8, default=3).
  * `SYNC_ICG` / `SYNC_50DUTY`: Phase-aligned synchronous divider group (requires `Sync Group` name; updates atomically at the LCM wrap boundary).
  * `CLKEN` / `CLKEN_ALIGN`: ARM-style 1-cycle synchronous enable pulse (no generated clock tree; preserves `/N` cadence in At-Speed capture to protect N-cycle MCPs).
  * `INV`: 180-degree balanced clock inverter.
* **`ICG Mode`**: `NONE`, `FIXED_ON`, `SW_ON` / `SW_OFF` (boot 1/0, atomic `_SET`/`_CLR` + RO `CLK_EN_STATUS_*` CSRs), or `SW_ON_HW` / `SW_OFF_HW` (exposes `hw_clk_req_<ch>`). Optional YAML `hw_clk_ack: true` exports a synchronized `hw_clk_ack_<ch>` port.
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

# Lint with Verilator (-Wall)
verilator --lint-only -Wall -f build/crg/soc_overview/rtl/soc_full_crg_filelist_abs.f
```
*Note*: Behavioral `crg_lib` requires no macro defines for simulation. For ASIC gate-level synthesis, pass `+define+CRG_TECH_ASIC_STD`.

### 4.3 STA / Synthesis / PnR (Track A vs. Track B)
* **Track A (Standalone Block or Full-Chip Static Signoff)**: Directly consume pure standard SDC 2.1 files:
  ```tcl
  read_sdc sdc/soc_full_func.sdc
  # Or for MMMC Operating Modes (identical clock names):
  read_sdc sdc/soc_full_mode_turbo.sdc
  # Preserve CRG leaf cells, anchor boundaries, CTS skew groups & ignore pins:
  source constraints/soc_full_dont_touch.tcl
  ```
* **Track B (Top-Level Integration with External / 3rd-Party Subsystems)**: Dynamically detects existing upstream clocks on `TOP_IN` pins and defers cross-domain async grouping:
  ```tcl
  source sdc/subsys_crg_top_integ.tcl
  apply_subsys_crg_sdc -hier u_soc/u_subsys -mode NOM -defer_async_groups
  apply_crg_deferred_async_groups
  ```

### 4.4 Commercial DFT (Tessent / Modus / TestMAX)
Keep `dft_occ_mode = PLACEHOLDER` (default) so the commercial DFT tool retains 100% test-clock ownership (no `*_scan_*.sdc` is emitted):
1. Read `constraints/<scope>_dft_handoff.yaml` for OCC insertion points, 6-mode control port truth tables (including `MBIST`), and reset bypass maps.
2. Source `constraints/<scope>_dft_nonscan.tcl` (keeps `u_csr` scannable; excludes all clock/reset/sync/CBC/cause flops).
3. Source `constraints/<scope>_dft_crg_case.tcl` and apply per-mode case analysis (e.g., `apply_<scope>_dft_crg_case -hier u_crg -mode atspeed_capture` or `-mode mbist`).

### 4.5 CDC / RDC Signoff (VC SpyGlass & JasperGold)
* **Synopsys VC SpyGlass**: Enable CDC/RDC before design read, then source `<scope>_vc_spyglass.tcl` from `constraints/` after elaboration. It reads `*_vc_cdc.sdc`, configures NFF depths and scopes destination qualifiers to divider payloads. This SDC omits STA exclusivity groups ignored by VC CDC.
* **Cadence JasperGold** requires `check_cdc -init` before elaboration. Source `../constraints/<scope>_jaspergold_cdc.tcl` from `rtl/` after elaboration. It uses dot-separated paths, automatic handshake detection and dynamic divider `sync_enabler` mappings. Review and narrow the separate CDC and SuperLint waiver templates before use. See the [Cadence example](../README.md#cadence-regression-example).
* *Expected Waiver Note*: `crg_clk_mux_n` multi-bit synchronizer reconvergence (`other_en_sync`, `sel_1hot_sync_ch0 & dead_clr_sync_ch0`) is glitch-safe by design via mutual exclusion and ICG negative-level latching.

### 4.6 Embedded Firmware (FW)
* Run `soc_overview/csr/gen_soc_csr.sh` to generate flat chip-wide C headers (`--explode-top --instantiate`).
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
