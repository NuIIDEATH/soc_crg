# CRG LLM YAML SSOT Contract (Schema v2.0)

> Single Source of Truth for AI Agents generating or editing SoC CRG YAML specs.
> Unknown keys are **strictly rejected** with spelling suggestions (`difflib`).

## 1. Top-Level Keys

Allowed top-level mapping keys:
- `schema_version` (`"2.0"`, required)
- `config` (mapping, required)
- `clk_sources` (list of mappings, required)
- `rst_sources` (list of mappings, required)
- `modes` (list of mappings, optional — DVFS operating modes)
- `clock_tree` (list of mappings, required)
- `reset_tree` (list of mappings, required)
- `clock_groups` (list of mappings, optional — STA clock group constraints)
- `sub_crgs` (list of mappings, optional — one entry per child instance, repeat spec_file with distinct mount_id, hier_path and apb_offset)

---

## 2. Section Key Whitelists

### `config`
| Key | Type / Values | Default | Notes |
| :--- | :--- | :--- | :--- |
| `schema_version` | `"2.0"` | `"2.0"` | Must start with `2.` |
| `module_name` | identifier | `"soc_crg"` | Generated RTL module name |
| `crg_role` | `TOP` \| `SUBSYS` | `"TOP"` | Hierarchy role |
| `subsys_name` | identifier | `"TOP"` | Subsystem owner (upper-cased) |
| `block_hier` | path | `""` | Container hierarchy inside physical block |
| `crg_hier` | path | `""` (`u_<module_name>` if omitted) | CRG instance name inside container |
| `hier_instance` | path | `""` | Combined alias for `block_hier/crg_hier` |
| `apb_base_addr` | hex/int (optional) | `""` (`"0x0000_0000"`) | CSR base aligned to 2^apb_addr_width bytes; omit to delegate global base allocation to top-level `soc_csr_gen` Map |
| `csr_cpuif` | enum | `"apb3-flat"` | `apb3-flat` \| `apb4-flat` \| `axi4-lite-flat` (CSR slave bus interface) |
| `apb_addr_width` | int `8..20` | `12` | APB address width |
| `apb_data_width` | `32` | `32` | Fixed 32-bit APB CSR data width |
| `apb_clk_name` | identifier | `"clk_apb"` | APB CSR clock (node or source) |
| `apb_rst_name` | identifier | `"rst_apb_n"` | APB CSR reset (`active_low=true`) |
| `por_rst_name` | identifier | `"por_rst_n"` | Chip hard POR reset |
| `default_rst_sync_stages` | int `>=2` | `2` | Default reset synchronizer FF stages |
| `cdc_constraint_mode` | `layered` or `strict-async` | `layered` | Inline bounds or pure asynchronous groups |
| `cdc_default_max_delay` | finite number ≥ 0 | `20.0` | Fallback ceiling in ns. Zero enables audit |
| `cdc_sync_margin` | number in (0, 1] | `0.8` | Multibit handshake fraction |
| `cdc_target_flow` | `asic` or `fpga` | `asic` | Metadata flag and `*_vc_cdc.sdc` stop-propagation switch (all 3 static SDC dialects are always emitted) |
| `cdc_sync_stages` | int `2..4` | `2` | Global `crg_cdc_sync` FF stages |
| `occ_capture_pulses` | int `1..16` | `2` | At-Speed OCC capture pulses |
| `cbc_pre_cycles` / `cbc_hold_cycles` / `cbc_post_cycles` | int | `2` / `4` / `2` | CBC pre>=1, hold>=1, post>=0 |
| `enable_clk_obs` | bool | `false` | Export clock observation mux + divider |
| `enable_clk_en_status` | bool | `true` | RO `CLK_EN_STATUS_<SUBSYS>` CSR |
| `enable_rst_status` | bool | `true` | RO `RST_STATUS_<SUBSYS>` CSR |
| `export_hw_status` | bool | `false` | Export PMU/GIC `hw_*` status pins |
| `clk_obs_div_bits` | int `1..6` | `3` | Observation prescaler width |
| `default_mux_policy` | `EXPAND` \| `LOCK_MAX` \| `LOCK_FIRST` | `"EXPAND"` | Alias: `default_mux_sta_policy` |
| `auto_clk_anchor` | bool | `true` | Size-only `crg_clk_buf` anchors |
| `dft_occ_mode` | `PLACEHOLDER` \| `INTERNAL` \| `EXTERNAL` | `"PLACEHOLDER"` | OCC integration mode |
| `rst_mask_mode` | `ALWAYS` \| `DEBUG_GATED` \| `DISABLED` | `"ALWAYS"` | Software `RST_MASK` lifecycle gating (`DEBUG_GATED` exports `lcs_debug_en`; `DISABLED` omits `RST_MASK`) |
| `asil_level` | `QM` \| `ASIL_A` \| `ASIL_B` \| `ASIL_C` \| `ASIL_D` | `"QM"` | Safety integrity level for cross-CRG FFI DRC |
| `dft_*` port overrides | identifier | standard names | `dft_scan_mode`, `dft_atpg_mode`, `dft_atspeed_mode`, `dft_scan_en`, `dft_cg_en`, `dft_rst_bypass`, `dft_rst_n`, `dft_scan_clk`, `dft_occ_bypass`, `dft_pll_bypass` |

### `clk_sources[]`
- Allowed keys: `name`, `src_type`, `freq_mhz_max`, `duty_cycle`, `async_group`, `from_crg`, `src_signal`, `ref_clk`, `has_lock`, `source_pin`, `allow_lower_asil`, `description`
- `src_type`: `OSC` | `PLL` | `LOCAL_PLL` | `TOP_IN` | `PAD` | `SCAN`
- `from_crg` / `src_signal` / `allow_lower_asil`: **only** valid for `TOP_IN` (`allow_lower_asil` defaults to `false`; `true` downgrades lower-ASIL -> higher-ASIL FFI DRC error to a warning). `ref_clk`: **only** valid for `PLL` | `LOCAL_PLL`. `has_lock`: valid for `PLL` | `LOCAL_PLL` (default `true`) and `PAD` (default `false`).

### `rst_sources[]`
- Allowed keys: `name`, `src_type`, `active_low`, `from_crg`, `src_signal`, `allow_lower_asil`, `description`
- `src_type`: `POR` | `WDT` | `SW_GLB` | `EXT` | `DBG` | `TOP_IN`
- `from_crg` / `src_signal` / `allow_lower_asil`: **only** valid for `TOP_IN`.

### Clock channel overrides

Set `clock_tree[].async_group` only on a clock-generating stage, such as a divider or an expanded MUX with multiple active inputs. Omit it on locked MUXes, buffers, OCCs and gates.

`clock_tree[].modes` maps a declared mode name to a frequency (`600` or `"600MHz"`), a division (`"/4"`), a parent (`"osc_24m"`), a parent and divisor (`"pll_sys/2"`), or a PLL override (`"pll_sys@800"` or `"pll_sys@800/2"`). The display form `"400 MHz (pll_sys/2)"` is also accepted. Quote `"OFF"` and use it only with software gating. An omitted entry uses the default operating point.

### `modes[]`
- Allowed keys: `name` (or `mode_name`), `voltage_mv`, `sub_modes` (dict `mount_id: mode`), `description`

### `clock_tree[]`
- Allowed keys: `subsystem`, `clk_name`, `clk_src`, `mux_type`, `sta_mux_policy` (or `mux_policy`), `div_type`, `div_ratio`, `sync_group`, `icg_mode`, `hw_clk_ack`, `hw_req_src_clk`, `occ`, `export_port`, `reg_offset`, `async_group`, `description`, `modes` (dict `{MODE_NAME: spec}`), or flat `mode:<MODE_NAME>`
- `mux_type`: `NONE` | `GF_MUX` | `MUX`
- `div_type`: `NONE` | `INT` | `ICG` | `SYNC_ICG` | `SYNC_50DUTY` | `CLKEN` | `CLKEN_ALIGN` | `INV`
- `icg_mode`: `NONE` | `FIXED_ON` | `SW_ON` | `SW_OFF` | `SW_ON_HW` | `SW_OFF_HW`
- `hw_clk_ack`: bool (only valid on standalone non-CBC `SW_ON`, `SW_OFF`, `SW_ON_HW`, `SW_OFF_HW` ICG channels; disallowed on `NONE` / `FIXED_ON` or CBC-bound channels)
- `hw_req_src_clk`: optional YAML-only string (`EXTERNAL`, `<local_clk>`, or `<src_crg_id>.<clk_name>`; defaults to `EXTERNAL` when omitted); requires `hw_cg` (`SW_ON_HW`/`SW_OFF_HW`), cannot target a `CLKEN` or `SCAN` clock or an unexported clock of another CRG; cross-CRG references outside standalone/partial-stitch scope degrade to `resolved_in_crg=false` with a warning

### `reset_tree[]`
- Allowed keys: `subsystem`, `rst_name`, `rst_src`, `sync_clk`, `sync_stages`, `rst_mode`, `cbc_clks`, `sw_rst`, `active_low`, `bit_pos`, `export_port`, `description`
- `rst_mode`: `SYNC` | `ASYNC_PASS` | `CBC_ASYNC` | `CBC_SYNC_CLKON`
- `sw_rst`: `NONE` | `SW_REL` | `SW_HOLD`

### `clock_groups[]` / `sub_crgs[]`
- `clock_groups[]`: `group_name`, `relation` (`ASYNC` | `LOGICAL_EXCL` | `PHYSICAL_EXCL`), `groups` (list of lists) or `clocks` (`;`-separated), `comment`
- `sub_crgs[]`: `mount_id`, `spec_file`, `hier_path`, `apb_offset`, `port_map`

---

## 3. Common Mistakes vs Correct Keys
- `reset_mode` -> `rst_mode`
- `icg` -> `icg_mode`
- `sw_reset` -> `sw_rst`
- `clock_name` -> `clk_name`
- `reset_name` -> `rst_name`

## 4. Agent Commands
```bash
# Initialize minimal valid YAML
python3 tools/crg_gen.py --init-yaml my_crg.yaml

# Machine-readable DRC check
python3 tools/crg_gen.py my_crg.yaml --check-only --json-report
python3 tools/crg_gen.py my_crg.yaml --cdc-constraint-mode layered --cdc-default-max-delay 20 --cdc-sync-margin 0.8 --cdc-target-flow asic
# Alternatives include --strict-async-groups, --cdc-strict-audit, and --no-emit-manifest

# ABI & CSR drift audit between old and new IR
python3 tools/crg_diff.py old_ir.yaml new_ir.yaml --fail-on-breaking
```

### Numeric field syntax

- Use `div_ratio: 3` for a fixed divider or `div_ratio: "2-8 4"` for a programmable range with reset value 4. The default is the minimum if omitted. Leave the ratio empty for `NONE`.
- Use `reg_offset: "0x0040, bit:5"` for a 4-byte aligned offset and an enable bit. Either component may be used alone. On a row with both selection and programmable division the offset pins only the selection register.
- In the reset tree, `bit_pos` accepts an integer from 0 to 1023 or a string such as `"bit:5"`. Both reset sources and reset nodes default to `active_low: true`.
