# SoC CRG 自动化工具链（V2.2.1）开发者架构与扩展指南

> **适用对象**：工具链维护者、CAD/EDA 自动化工程师、需要做工艺库移植或二次开发的 RTL/STA/DFT/CDC 架构师。
> **设计原则**：Python 端 **100% 零第三方依赖**（纯标准库，适配隔离内网 EDA 服务器）；RTL 端 **23 模块硅片级 `crg_lib`** + **Open-Source PeakRDL**。

---

## 1. 代码库全景与数据流管线

### 1.1 目录与模块职责

```text
.
├── tools/
│   ├── crg_gen.py                 # 统一 CLI 入口（单块 / 多块拼接 / 双向格式转换 / Check-Only / JSON 报告 / 契约）
│   ├── crg_diff.py                # 单块 & 全芯片 IR ABI/时序漂移审计器（BREAKING vs NON-BREAKING）
│   └── crg_tool/
│       ├── __init__.py            # 版本号（__version__ = "2.2.1"）
│       ├── xlsx_io.py             # 零依赖 OpenXML (.xlsx) 读写引擎（支持公式、下拉、条件格式、合并单元格）
│       ├── yaml_io.py             # 零依赖 YAML 1.2 序列化与解析器
│       ├── excel_template.py      # 3-Sheet Excel 生成器 + 隐藏公式引擎（_MC / _MD）
│       ├── schema.py              # 强类型 IR 定义、Excel/YAML 解析器、通道降级（Lowering）、递归 [SUB_CRGS] 与 [INSTANCES] 展开
│       ├── graph.py               # 单 CRG DAG 拓扑排序、频率传播、4-Mode CBC/SYNC_DIV 绑定、Operating Modes 求解、CSR 分配与 DRC
│       ├── soc_stitch.py          # 多 CRG 拼接、信号级双向 DAG 拓扑排序、clk_obs_out 级联、LCA 路径、Sub Modes 跨层重解与跨块 DFT/APB DRC
│       ├── gen_rdl.py             # SystemRDL 2.0 (.rdl) 与 PeakRDL 构建脚本生成器
│       ├── gen_rtl.py             # SystemVerilog-2012 RTL 生成器（clk_tree / rst_tree / top / filelist + collect_top_ports SSOT）
│       ├── gen_sdc.py             # Track A 纯静态功能/DVFS SDC 2.1 + Track B 顶层动态集成 Tcl + 无时钟 6-Mode（含 MBIST）商业 DFT Case 脚本
│       ├── gen_constraints.py     # 综合/PnR/CTS (dont_touch)、VC SpyGlass、JasperGold、三厂商 DFT Non-Scan、DFT/UPF Handoff YAML 生成器
│       ├── gen_sva.py             # 零侵入外挂 SVA 断言与功能覆盖率生成器（dv/<mod>_sva.sv & <mod>_sva.f，+define+CRG_SVA_AUTO_BIND）
│       ├── gen_diagram.py         # 零 CDN 交互式 HTML+SVG、纯 SVG 与原生 Draw.io (.drawio) 原理图生成器
│       └── gen_docs.py            # Markdown 架构文档、固件 Bring-Up 指南与后分析 YAML IR 生成器
├── docs/
│   └── CRG_LLM_YAML_CONTRACT.md   # LLM YAML SSOT 契约（白名单与合法枚举规范）
└── crg_lib/
    ├── crg_lib_defines.svh        # 工艺库与 OCC 宏开关（CRG_TECH_ASIC_STD / CRG_TECH_FPGA / CRG_TECH_DFT_OCC）
    └── *.sv (23 个原语模块)        # 时钟/复位/CDC/CBC/OCC/SyncDivGrp/PLLGate 底层可综合原语
```

### 1.2 核心编译管线

工具链严格遵循 **前端解析 $\rightarrow$ 中端图分析与拼接 $\rightarrow$ 后端多目标代码生成** 的编译器分层架构：

```text
Excel (.xlsx) / YAML (.yaml)
   │
   ▼  [schema.py] load_crg_spec() / expand_sub_crgs() / expand_crg_instances()
CrgSpec（通道已降级为原子 MUX -> DIV/SYNC_DIV/CLKEN -> ICG -> OCC 节点）
   │
   ▼  [graph.py] analyze_crg()
AnalyzedCrg（拓扑序、频率上下界、Anchor 引脚、CBC/SyncDiv 绑定、ResolvedMode、CSR 寄存器表、单块 DRC）
   │
   ├─► 单块模式 ──► gen_rdl / gen_rtl / gen_sdc / gen_constraints / gen_diagram / gen_docs
   │
   ▼  [soc_stitch.py] stitch_soc_crgs()
StitchedSoc（多 CRG 拓扑序、CrossLink、Partial Stitch 外部边界引脚、LCA 相对路径、跨层 mode_map、跨块 DRC）
   │
   └─► 多块模式 ──► 去重生成各唯一 RTL 模块 + 生成 <scope>_overview/ 全芯片交付物
```

---

## 2. 核心数据结构（IR）说明

| 数据类 | 所在文件 | 关键字段与设计约定 |
| :--- | :--- | :--- |
| `GlobalConfig` | `schema.py` | `module_name`（RTL 模块名）与 `instance_name`（多实例唯一 ID）分离；统一通过 `crg_id` 属性获取唯一标识，`hier_instance` 由 `block_hier`/`crg_hier` 合成。 |
| `ClkNode` | `schema.py` | `2_Clock_Tree` 的 1 行通道会被 `_lower_clock_row()` 拆解为 1~4 个原子 `ClkNode`，共享同一个 `channel_name`（用于 CSR 命名与 Mode 映射）。 |
| `AnalyzedCrg` | `graph.py` | 所有后端生成器的只读输入。包含 `clk_topo_order`、`clk_anchor_inst`、`locked_plls`、`cbc_bindings`、`sync_div_groups`、`resolved_modes`、`registers`。 |
| `StitchedSoc` | `soc_stitch.py` | 维护 `is_partial`（是否无 TOP 角色）、`scope_name`（`soc_full` 或入口 CRG ID）、`rel_hier_by_crg`（剥离 LCA 后的相对层次路径）及 `mode_map`。 |
| `_SdcLineage` | `gen_sdc.py` | 记录每个节点当前活跃的 SDC 时钟名、根源、异步域及 MUX 分支标签。`gen_sdc.py`、`gen_constraints.py`、`gen_diagram.py`、`gen_docs.py` **共用同一套 `_compute_sdc_lineages()`**，确保 SDC、CTS Skew Group、架构图与 IR YAML 100% 同步。 |

---

## 3. 跨模块强耦合契约（二次开发必读）

修改任何生成器或 `crg_lib` 原语前，必须核对以下 **4 条强耦合契约**，否则可能导致综合/STA/CDC/DFT 静默漏约束：

### 3.1 RTL 层次与引脚命名契约（`crg_lib` $\leftrightarrow$ `gen_rtl` $\leftrightarrow$ `gen_sdc` $\leftrightarrow$ `gen_constraints`）

| 路径/实例模式 | 依赖方 | 说明 |
| :--- | :--- | :--- |
| `*u_icg_cell*`, `*u_clk_buf*`, `*u_clk_inv*`, `*u_clk_and2*`, `*u_clk_or2*`, `*u_mux_cell*`, `*u_dft_rst_mux*`, `*u_rst_and*`, `*u_rst_or*` | `dont_touch.tcl` | `CRG_TECH_ASIC_STD` 叶单元必须保留上述实例名，以自动命中 `size_only`。 |
| `*u_occ_macro*`, `*u_sync_cell*`, `*u_rst_sync_ff*` | `dont_touch.tcl`, `gen_sdc.py` | 2-FF MTBF 同步器与 OCC 宏必须保留上述实例名，以命中 `dont_touch` 及 4 级 CDC `set_max_delay <ns> -datapath_only` 通配符（`u_sync_*/.../u_sync_cell/D` 与 `s1_q*/D`）。 |
| `u_clk_tree/u_<mux>/gen_gf_n/gen_ch[i]/u_ch_icg/en` | `gen_sdc.py`, `dont_touch.tcl` | `GF_MUX` 锁定/剪枝支路时的 `set_case_analysis 0` 路径。 |
| `u_clk_tree/u_<div >/u_div_out_mux/sel`, `u_odd_even_mux/sel` | `gen_sdc.py`, `dont_touch.tcl` | 动态分频器 `/1` 与奇偶分频的静态 `case_analysis` 路径。 |
| `u_clk_tree/u_sync_grp_<g>/gen_sync_50duty/gen_ch[i]/u_div_mux/sel` | `gen_sdc.py`, `dont_touch.tcl` | `SYNC_50DUTY` 分频组各通道的静态 `case_analysis` 路径。 |
| `u_clk_tree/u_pll_gate_*/u_sync_{pll_lock,pll_en}/*` | `dont_touch.tcl` | PLL 预门控同步器的 CTS ignore pin 路径。 |
| `u_clk_tree/u_dft_scan_mux_*`, `u_clk_tree/u_dft_pll_bypass_*` | `gen_sdc.py`, `dont_touch.tcl` | 无 OCC 支路 At-Speed `-source` 锚点及综合 ungroup 保护路径。 |
| `load_pending` / `upd_pending` / `do_atomic_upd` | `gen_constraints.py` | VC SpyGlass `configure_cdc_data_sync -des_qual` 绑定的接收端使能网名。 |

### 3.2 PeakRDL `hwif` 与冷/暖复位契约（`gen_rdl.py` $\leftrightarrow$ `gen_rtl.py`）
* `gen_rtl.py` 通过 `has_hwif_in` / `has_hwif_out` 条件决定是否在 `u_csr` 端口列表声明 `.hwif_in` / `.hwif_out`，必须与 `gen_rdl.py` 中实际生成的字段方向（`hw = r/w/na`、`hwset`/`hwclr`、`cold_arst_n`）严格一致。
* 冷复位信号 `cold_arst_n` 在 RDL 中声明为 `activelow = true; async = true;`，由顶层 `por_rst_apb_sync_n` 驱动。
* `ASYNC_RO_KINDS`（`PLL_LOCK`、`MUX_ACT`、`DIV_BUSY`、`SYNC_DIV_BUSY`、`CBC_BUSY`、`CLK_EN_STAT`、`RST_STAT`）均由 `gen_rtl.py` 自动在顶层例化 `crg_cdc_sync #(.SYNC_STAGES(cdc_sync_stages)) u_sync_*` 同步进 APB 域，自动命中 SDC/dont_touch/nonscan 的 `*u_sync_*` 规则；`clk_en_stat_*` 与 `rst_stat_*` 均为目标域 1-cycle 稳态 FF Q 端输出，严禁接入组合逻辑或越过同步器直连 `u_csr`。

### 3.3 At-Speed MUX 选通一致性契约（`graph.py` $\leftrightarrow$ `gen_rtl.py` $\leftrightarrow$ `gen_sdc.py`）
* `_atspeed_sel_for_mux()`（优先选 `PLL`/`LOCAL_PLL`，其次选最高 `freq_mhz_max`）在 `graph.py`（7b-2 DRC）、`gen_rtl.py`（`DFT_ATSPEED_SEL` 与 `_src_has_downstream_occ`）及 `gen_sdc.py`（At-Speed 捕获 SDC）三处必须保持完全一致的评分规则。

### 3.4 Excel 公式引擎列映射契约（`excel_template.py`）
* 隐藏页 `_MC` 与 `_MD` 由常量 `_MAX_MUX_PARENTS = 8` 参数化驱动（`_MC` 占 `A..AD`，`_MD` 占 `A..BD`）。若未来需扩展到 16 路 MUX，只需修改 `_MAX_MUX_PARENTS` 与 `_MODE_DD_SEC_PAIRS`，切勿硬编码列字母。

---

## 4. `crg_lib` 工艺库移植指南（Foundry Porting）

在仿真与架构验证阶段，无需定义任何宏（默认走可综合行为级 SV）。进入综合与 PnR 流片阶段时，按以下步骤移植到目标工艺库：

1. **替换 `CRG_TECH_ASIC_STD` 叶单元**：在 `crg_lib/` 下对应文件中，将通用占位单元名（如 `TECH_CLK_ICG`、`TECH_CLK_BUF`、`TECH_CLK_MUX2`、`TECH_CDC_SYNC2_ARST`、`TECH_CDC_SYNC2_ASET`、`TECH_RST_SYNC_FF`）替换为目标工艺库的平衡时钟单元与低 MTBF 非扫描同步器单元。
2. **严禁修改叶单元实例名**：例如 `crg_icg.sv` 中必须保持 `u_icg_cell`，`crg_cdc_sync.sv` 中必须保持 `u_sync_cell`，以确保 `*_dont_touch.tcl` 和 `*_func.sdc` 自动生效。
3. **验证异步置位同步器**：`crg_cdc_sync.sv` 在 `RESET_VAL[i] == 1` 时必须例化带异步置位端（`SDN`）的专用同步器，严禁在同步器首级 D 端前加反相器（否则会触发 CDC `Ac_glitch03` 毛刺违例）。
4. **商业 DFT OCC 接入**：
   * 推荐使用默认的 `dft_occ_mode = PLACEHOLDER`（RTL 例化 `crg_occ_stub` 占位，由 Tessent/Modus 原位替换，无需修改 `crg_occ.sv`）。
   * 若使用 `dft_occ_mode = INTERNAL` 并启用 `+define+CRG_TECH_DFT_OCC`，在 `crg_occ.sv` 中将 `dft_occ_macro` 映射为目标 DFT 工具生成的 OCC 宏。

---

## 5. 常见二次开发扩展指南（How-To）

### 5.1 新增一个 `[CONFIG]` 全局配置项
1. **`schema.py`**：在 `GlobalConfig` dataclass 中增加带默认值的字段；在 `_build_global_config()` 中解析并校验；在 `spec_to_yaml_dict()` 与 `export_spec_to_xlsx()` 中补齐序列化/导出逻辑。
2. **`excel_template.py`**：如为枚举项，在 `write_crg_excel()` 的 `[CONFIG]` 循环中补充 `DataValidationRule` 下拉菜单。
3. **`gen_docs.py`**：在 `analyzed_crg_to_ir_dict()` 中导出该配置项。

### 5.2 新增一条 DRC 规则
* **单块级 DRC**（如时钟拓扑、复位模式、CSR 冲突）：添加到 `graph.py` 的 `analyze_crg()` 中。致命硬件错误（如死锁、环路、越界）追加到 `errors`（抛出 `SpecValidationError`）；设计建议追加到 `warnings`。
* **跨块级 DRC**（如跨 CRG 频率/极性/APB 地址冲突）：添加到 `soc_stitch.py` 的 `stitch_soc_crgs()` 中。

### 5.3 新增或修改 STA / CDC / DFT 约束
* **纯静态功能/DVFS SDC 约束**（Track A）：修改 `gen_sdc.py` 中的 `_emit_func_or_mode_body()`。**严禁**在 Track A 中引入 `proc`、`eval`、`sizeof_collection`、`get_attribute` 等非标准 Tcl 逻辑，也**不再生成** `*_scan_*.sdc`（测试时钟完全归属商用 DFT 工具）。
* **顶层动态集成约束**（Track B）：同步修改 `gen_sdc.py` 中的 `_emit_integ_func_or_mode_tcl()`。
* **商业 DFT 6-Mode（含 MBIST）交接**：同步维护 `gen_sdc.py`（`generate_dft_crg_case_tcl`）、`gen_constraints.py`（`generate_dft_handoff_yaml`）与 `gen_docs.py`（`DFT 6-Mode Pin Truth Table`）。
* **综合/PnR/CDC/DFT 脚本**：修改 `gen_constraints.py`，注意所有路径必须通过 `$_hp`（`[_crg_hp <crg_id>]`）拼接，保持单块与多块模式一致。

---

## 6. 测试、Lint 与实机签核回归规范

每次修改工具链代码或 `crg_lib` 原语后，必须依次通过以下验证门禁：

1. **Python 单元测试与回归**：
   ```bash
   .venv/bin/python -m unittest discover -s tests -v
   ```
   重点覆盖：Excel $\leftrightarrow$ YAML 双向无损往返、8 路 `GF_MUX` 公式缓存、3 级 `[SUB_CRGS]` + 信号级双向 DAG + `Sub Modes` 跨层重解 + Partial Stitch、极简无 `hwif_in` CRG、无锁门控 PLL（`Lock Gate=N`）、`OSC` 混接 OCC 的 At-Speed 场景、以及 10:1 快慢时钟（200 MHz APB vs 20 MHz 目标时钟）`CLK_EN_STATUS_*` / `RST_STATUS_*` 实机仿真。
2. **PeakRDL + Verilator `-Wall` 联编回归**：
   对生成目录执行 `bash csr/gen_csr.sh` 产出 `*_csr_pkg.sv` 与 `*_csr.sv`，再运行：
   ```bash
   verilator --lint-only -Wall -f rtl/crg_filelist.f
   ```
   确认 **0 Error / 0 Warning**（包括 `UNUSEDSIGNAL` 与 `SYNCASYNCNET`）。
3. **商业 EDA 实机闭环检查点**（每次大版本发版前必跑）：
   * **Genus / DC**：核对 `gen_gf_n/gen_ch[i]` 与 `gen_sync_50duty/gen_ch[i]` 综合后的实际网表路径名是否与 SDC 一致。
   * **Tempus / PrimeTime**：分别加载 Track A（`read_sdc *_func.sdc`）与 Track B（`source *_top_integ.tcl`），检查零 `unconstrained_endpoint` 与零时钟冲突。
   * **JasperGold / VC SpyGlass**：核对 `crg_clk_mux_n` 多 bit 同步重汇聚（`other_en_sync`、`sel_1hot_sync_ch0 & dead_clr_sync_ch0`）及 `crg_rst_cause` 双 POR 同步器的预期 waiver 清单。