# SoC CRG 自动化工具链（V2.2.2）详细用户使用手册

> **适用对象**：SoC 架构师、RTL/DV 工程师、综合/PnR/STA 后端工程师、DFT 工程师、CDC/RDC 签核工程师、嵌入式固件（FW）工程师。
> **核心架构**：Python 工具链 + [`soc_csr_gen`](https://github.com/NuIIDEATH/soc_csr_gen)（SystemRDL 2.0 / 进程内 PeakRDL 后端）+ 23 模块硅片级 `crg_lib` 原语库。

---

## 1. 工具链概述与产出物清单

本工具链以 **三表工作簿（`.xlsx`）** 或 **Git 友好型 YAML（`.yaml`/`.yml`）** 作为唯一真实数据源（SSOT），一键生成并严格对齐以下全流程交付物：

| 目录 | 核心产出文件 | 目标团队与用途 |
| :--- | :--- | :--- |
| `specs/` | `<mod>.yaml`、`<mod>.xlsx` | 单块位于输出根目录下，全芯片位于 `soc_overview/specs/`，局部拼接位于 `<scope>_overview/specs/`。每份源规格导出一对文件。 |
| `csr/` | `<mod>_csr.rdl`、`<mod>_csr.xlsx`、`gen_csr.sh`、`soc_crg_top.rdl`、`soc_crg_top.xlsx`、`gen_soc_csr.sh` | **RTL / DV / FW**：由 `soc_csr_gen` 生成 SystemRDL 2.0 与可视化 CSR Block/Map Excel，支持 `apb3-flat`/`apb4-flat`/`axi4-lite-flat`、可选外移基地址、原子 `_SET`/`_CLR` 与冷/暖复位分离，经进程内 PeakRDL 生成 RTL、`*_hwif.rpt`、UVM RAL、C Header、单文件离线 HTML 与 IP-XACT |
| `rtl/` | `<mod>.sv`、`<mod>_clk_tree.sv`、`<mod>_rst_tree.sv`、`crg_filelist.f`、`crg_filelist_abs.f` | **RTL / DV / 综合**：SystemVerilog-2012 可综合 RTL（含 1-bit Toggle CDC 握手、4 态 CBC、相对齐分频组、DFT 旁路） |
| `sdc/` | `{synopsys,cadence,vivado}/modes/<scope>_{default\|mode_<m>}_{core\|standalone}.sdc`、`{synopsys,cadence,vivado}/dft_modes/<scope>_dft_<mode>.sdc`、`<scope>_sdc_manifest.yaml`（v1.2）、`<scope>_vc_cdc.sdc` | 编译期全静态三方言时序/DFT 约束、v1.2 按 Mode 快照清单与独立结构检查视图 |
| `constraints/` | `<mod>_dont_touch.tcl`、`constraints/*_cts_*.tcl`、`<mod>_dft_nonscan.tcl`、`<mod>_dft_handoff.yaml`、`<mod>_{vc_spyglass,vc_cdc,jaspergold_cdc}.tcl`、豁免模板（`*_vc_cdc_waiver.tcl`、`*_jg_{cdc,superlint}_waiver.tcl`）；拼接总览另含 `<scope>_upf_handoff.yaml` | 保护层次与时钟锚点，配置 CTS 偏斜组与忽略引脚，配置 CDC/RDC 检查，提供 DFT 扫描排除与电源域交接清单 |
| `dv/` | `<mod>_sva.sv`、`<mod>_sva.f` | **DV / Formal**：零侵入 `bind` 10 类并发断言与功能覆盖率（默认不自动绑定，需加 `+define+CRG_SVA_AUTO_BIND` 启用；独立于综合 `crg_filelist.f`） |
| `diagram/` | `<mod>_{clock,reset}_tree.{html,svg,drawio}`、`<mod>_clock_tree_mode_<m>.svg` | **架构 / 评审**：零 CDN 离线交互式原理图（支持搜索、溯源、时钟域高亮、DVFS 切换）、按模式静态 SVG 与可编辑图形文件 |
| `docs/` | `<mod>_spec.md`、`<mod>_ir.yaml`、`soc_full_overview.md` | **全团队 / FW**：Markdown 架构规格书、固件 Bring-Up 编程序列、机器可读后分析 IR |

### 1.1 规格输入与交互式交付物预览（`examples/hierarchical/top_crg.xlsx --run-peakrdl`）

| Excel 输入 — `1_Overview`（`[SUB_CRGS]` / `[CLK_SOURCES]` / `[RST_SOURCES]`） | Excel 输入 — `2_Clock_Tree`（MUX / DIV / ICG / OCC 与 DVFS 档位） |
| :---: | :---: |
| ![Excel 输入 1_Overview](images/excel_input_overview.png) | ![Excel 输入 2_Clock_Tree](images/excel_input_clock_tree.png) |

| 全芯片交互式时钟树（`TURBO` DVFS 跨层映射） | 子系统 DVFS（`LP` 档位）+ CSR Overlay & Inspector |
| :---: | :---: |
| ![全芯片交互式时钟树](images/soc_clock_tree_interactive.png) | ![子系统时钟树 LP DVFS 与 CSR 检视器](images/cpu_clock_tree_dvfs_lp.png) |

| 交互式复位树与 Cold-POR `RST_CAUSE` | 单文件离线 CSR 文档与 Trace Workbench（`soc_csr_gen` v1.1） |
| :---: | :---: |
| ![交互式复位树](images/soc_reset_tree_interactive.png) | ![离线 CSR 地址映射与 Trace Workbench](images/soc_csr_workbench.png) |

---

## 2. 命令行工具参考（`crg_gen.py`）

### 2.1 基本语法

```bash
python3 tools/crg_gen.py <spec1.xlsx|yaml> [spec2.xlsx|yaml ...] [OPTIONS]
```

### 2.2 全部选项详解与影响

| 选项 | 默认值 | 含义与具体影响 | 推荐场景 |
| :--- | :--- | :--- | :--- |
| 输入文件（位置参数） | 必填 | 一个或多个 `.xlsx` / `.yaml` / `.yml` 规格文件。单文件进入**单块模式**；多文件或含 `[SUB_CRGS]` 展开出多个实例时自动进入**多 CRG 拼接模式**（生成 `soc_overview/` 或 `<scope>_overview/`）。 | 单子系统开发传 1 个文件；全芯片装配传顶层文件（配合 `[SUB_CRGS]`）或平铺传多个文件 |
| `-o`, `--out-dir` | `output` | 输出根目录。单块模式下直接在该目录下生成 `csr/ rtl/ sdc/ ...`；多块模式下为每个**唯一 RTL 模块**生成 `<out-dir>/<module_name>/`，并生成 `<out-dir>/<scope>_overview/`。 | 建议按项目/版本隔离输出目录，如 `-o build/crg_v2` |
| `--no-recurse` | 关闭 | **禁用 `[SUB_CRGS]` 递归展开**。开启后仅解析命令行显式传入的规格文件，不自动加载其 `[SUB_CRGS]` 中挂载的子表。 | 仅需独立检查或生成父级单个 CRG 模块（不想触发子系统拼接）时使用 |
| `--crg-lib-rel` | 自动计算相对 `rtl/` 的路径 | 可指定相对或绝对库路径。绝对路径原样写入文件清单。多块模式下仅对相对路径自动为子目录与 `overview/rtl/` 补加一级 `../`。 | 根据你的仓库目录深度调整，确保仿真/综合直接 `-f crg_filelist.f` 即可编译 |
| `--export-specs` / `--no-export-specs` | 开启 | 校验后默认导出两种格式。`--check-only` 跳过自动导出。 | 关闭后仍可显式指定任一格式的目录。 |
| `--export-yaml <DIR>` | `specs/` | 校验通过后，将根规格与递归加载的子表导出为 Git 友好的 `.yaml` SSOT 文件到指定目录。 | 架构师用工作簿编辑后，导出 YAML 提交 Git 做 Code Review 与 Diff |
| `--export-xlsx <DIR>` | `specs/` | 按源文件递归导出根规格及挂载的子规格，保留原始配置并更新挂载文件名。临时命令行覆盖不写回工作簿。 | 从 YAML SSOT 重新生成工作簿，供其他团队评审或填写 |
| `--run-peakrdl` | 关闭 | 通过 `soc_csr_gen` 在进程内调用 PeakRDL 编译器，直接产出 `*_csr_pkg.sv`、`*_csr.sv`、`*_csr_hwif.rpt`、UVM RAL、C Header、单文件离线交互式 HTML 与 IP-XACT。 | 本地或 CI 已通过 `uv sync` 安装 `soc_csr_gen` 时强烈推荐开启，一步出齐完整可编译 RTL |
| `--mux-policy <POL>` | 空（按表内配置） | 全局覆盖 MUX 的 STA 约束策略：<br>• `LOCK_MAX` / `LOCK_FIRST` / `EXPAND`：仅覆盖 `MUX Policy` 留空的 MUX 行（等价于覆盖 `CONFIG.default_mux_policy`）。<br>• `FORCE_LOCK_MAX` / `FORCE_LOCK_FIRST` / `FORCE_EXPAND`：**强制覆盖所有 MUX 行**（忽略表内单行设置）。 | 综合/PnR 阶段若希望收敛时钟数量，可用 `--mux-policy LOCK_MAX`；全场景签核用默认 `EXPAND` |
| `--check-only` | 关闭 | 仅执行解析、拓扑分析和全量 DRC 检查，默认不写文件，显式指定的规格导出除外。DRC 失败返回非零退出码。 | Git Pre-commit Hook 或 CI 门禁快速校验规格表合法性 |
| `--json-report` | 关闭 | 向 `stdout` 输出纯结构化 JSON（`{"status","errors","warnings"}`），过程日志重定向至 `stderr`。 | LLM Agent / CI 自动解析 DRC 与报错建议 |
| `--print-contract` | 关闭 | 打印 [CRG_LLM_YAML_CONTRACT.md](CRG_LLM_YAML_CONTRACT.md) 路径与完整 YAML Schema 契约后退出。 | 供 AI Agent 一键拉取枚举与白名单规范 |
| `--init-yaml <OUT>` | 无 | 生成一份可直接通过 `--check-only` 的最小合法 YAML 模板后退出。 | 新建子系统 CRG 或 LLM 增量开发的起点 |
| `--cdc-constraint-mode` | `layered` | 选择内置分层 CDC 约束（`layered`）或纯异步组（`strict-async`）。 | 常规签核保持 `layered`；由外部统一接管跨域延迟时用 `strict-async` |
| `--strict-async-groups` | 关闭 | `--cdc-constraint-mode strict-async` 简写。 | 旧版（< v21.x）工具或外部统一约束 CDC 延迟时使用 |
| `--cdc-default-max-delay` | `20.0` ns | 异步组间 Layer 1 双向兜底最大延迟上限。 | 常规保持 `20.0` ns；严格审计漏约束路径时设为 `0` |
| `--cdc-strict-audit` | 关闭 | `--cdc-default-max-delay 0` 简写，暴露未收紧跨域路径。 | 流片前定期运行确认零漏约束 CDC 路径 |
| `--cdc-sync-margin` | `0.8` | 多比特握手总线预算比例系数，范围 `(0, 1]`。 | 常规保持 `0.8`，有更严苛裕量要求时按签核规范下调 |
| `--cdc-target-flow` | `asic` | 元数据标记与 `*_vc_cdc.sdc` 停传开关（静态三方言模式下始终同时输出 `synopsys/`、`cadence/` 与 `vivado/`）。 | ASIC 流片保持 `asic`；纯 FPGA `*_vc_cdc.sdc` 审计可切 `fpga` |
| `--emit-manifest / --no-emit-manifest` | 开启 | 控制是否输出 `<scope>_sdc_manifest.yaml`（Schema v1.2）。 | 自动化顶层集成脚本默认保持开启 |
| `--legacy-sdc` | 关闭 | 兼容保留参数（已废弃，打印提示后仍输出全静态三方言 SDC 与 Manifest v1.2）。 | 新流程无需传入 |
| `--hier <PATH>` | — | 覆盖单块配套脚本默认实例路径（静态 `*_core.sdc` 与 `dft_modes/*.sdc` 使用 `CRG_HIER_PREFIX` / `CRG_BLK_HIER_PREFIX`）。 | 子系统顶层脚本传 `--hier`；静态核心约束加载时设置 `CRG_HIER_PREFIX` |

> **规格快照导出说明**：显式 `--export-yaml` / `--export-xlsx` 仅覆盖对应格式，导出结果保留临时 CLI 覆盖前的源规格配置。递归导出按格式改写 `spec_file`（使用 `--no-recurse` 时仅导出当前层并保留子表引用）；同名规格依次使用源文件名与数字后缀区分。自动导出跳过输入路径，显式目录请避开原文件。工作簿不提供列映射的 YAML-only 字段（`hw_clk_ack`、`hw_req_src_clk`、`allow_lower_asil: true`、复位树 `active_low: false`）在导出 `.xlsx` 时会输出告警，请保留 YAML 作为完整 SSOT。
>
> **ABI 防漂移审计**：`python3 tools/crg_diff.py old_ir.yaml new_ir.yaml [--fail-on-breaking] [--json]` 支持单块 `crg_block_ir` 与全芯片 `soc_full_crg_ir`，自动区分 `BREAKING` 与 `NON-BREAKING` 变更（含 `hw_req_src_clk` 与根时钟占空比漂移）。

---

## 3. 规格表填写详解（三表工作簿 & YAML SSOT）

工作簿包含 3 个可见工作表（`1_Overview`、`2_Clock_Tree`、`3_Reset_Tree`）和 2 个纯公式隐藏引擎（`_MC`、`_MD`，**切勿手动编辑**）。YAML 字段名与下表一一对应。

### 3.1 `1_Overview` — `[CONFIG]` 全局配置

| 参数名 | 默认值 | 含义与影响 | 推荐用法 |
| :--- | :--- | :--- | :--- |
| `schema_version` | `2.0` | 规格版本号，必须为 `2.x`。 | 保持 `2.0` |
| `module_name` | `soc_crg` | 生成的 SystemVerilog 模块名（`<mod>.sv`）与 RDL `addrmap` 名（`<mod>_csr`）。 | 使用全局唯一的小写下划线命名，如 `top_crg`、`cpu_crg` |
| `crg_role` | `TOP` | `TOP`（芯片级顶层 CRG）或 `SUBSYS`（子系统 CRG）。影响全芯片拼接时的拓扑排序优先级、是否判定为 Partial Stitch 及文档展示。 | 全芯片仅 1 个 `TOP`，其余子系统均填 `SUBSYS` |
| `subsys_name` | `TOP` | 所属子系统逻辑名（大写），作为默认 `Subsystem` 归属。 | 如 `TOP`、`CPU`、`NPU`、`PERI` |
| `block_hier` | 空 | CRG 所在容器相对于当前物理 Block 顶层的路径（如 `u_cpu_sub`）。为空表示 CRG 就在 Block 顶层。 | 若独立跑子系统顶层 STA，填子系统内到 CRG 父级的路径 |
| `crg_hier` | `u_<id>` | CRG 模块自身的例化名（如 `u_cpu_crg`）。`hier_instance` 自动拼接为 `<block_hier>/<crg_hier>`。 | 与 RTL 网表中的实际例化名保持 100% 一致 |
| `apb_base_addr` | 可选（默认 `0x0000_0000`） | APB 基址（按自身窗口大小对齐）。留空可将全局基址托管给上层 `soc_csr_gen` SoC Map；块内寄存器偏移仍独立分配。 | **重要约定**：被父表 `[SUB_CRGS]` 挂载时父表 `APB Offset` 会与子表 `apb_base_addr` **相加**，建议子表留空或填 `0x0000_0000`，由父表或顶层 SoC Map 统一管基址 |
| `csr_cpuif` | `apb3-flat` | CSR 从总线接口协议：`apb3-flat`、`apb4-flat` 或 `axi4-lite-flat`。 | 默认 `apb3-flat`；需 APB4/AXI4-Lite 总线时按目标子系统切换 |
| `apb_addr_width` | `12` | APB 地址总线位宽（8..20，默认 12 位 = 4KB 窗口）。RTL 内自动生成高位越界保护（`apb_addr_oob`），防止 4KB 窗口内寄存器地址回绕别名。 | 常规子系统保持 `12`（4KB）；超大 TOP CRG 可设 `13` 或 `14` |
| `apb_clk_name` / `apb_rst_name` | `clk_apb` / `rst_apb_n` | 驱动 `u_csr`、`u_rst_cause` 及 APB 侧 CDC 胶合逻辑的时钟与复位。 | **严禁**设为默认关闭（`SW_OFF`）的 ICG 或 `SW_HOLD` 复位（工具会直接报启动死锁 DRC Error） |
| `por_rst_name` | `por_rst_n` | 芯片冷上电复位（Cold POR）。驱动 `crg_cbc` FSM、所有分频器/MUX 同步器及冷域 CSR（`RST_MASK`、`RST_CAUSE`、`AON`/`PMU`/`DBG`）。 | 必须为顶层最底层的硬复位源 |
| `default_rst_sync_stages` | `2` | 默认复位同步器级数（必须 $\ge 2$）。 | 高频域可设为 `3`，常规保持 `2` |
| `cdc_constraint_mode` / `cdc_target_flow` | `layered` / `asic` | 分层时序约束及目标流程 | 可选 `strict-async` 和 `fpga` |
| `cdc_default_max_delay` / `cdc_sync_margin` | 20 ns / 0.8 | 异步延迟上限和握手总线系数 | 上限为 0 时检查遗漏的跨域路径 |
| `cdc_sync_stages` | `2` | 全局控制/状态 `crg_cdc_sync` 同步级数（`2..4`），同步下发至 RTL 与 CDC/RDC 脚本。 | 先进工艺高频域建议设 `3`，常规保持 `2` |
| `occ_capture_pulses` | `2` | 仅在 `dft_occ_mode = INTERNAL` 时生效，控制内部 `crg_occ` 的 At-Speed 捕获脉冲数（1..16）。 | 常规 2-cycle Launch-on-Capture 保持 `2` |
| `cbc_pre_cycles` / `hold` / `post` | `2` / `4` / `2` | `crg_cbc` 状态机在关钟保护、复位保持、释放后保护阶段的 `clk_parent` 周期数。 | 常规保持 `2/4/2`；有长复位脉宽要求的模拟 PHY 请在固件中通过延时控制 |
| `enable_clk_obs` / `clk_obs_div_bits` | `N` / `3` | `Y` 时自动例化 `crg_clk_obs` 芯片回片时钟观测模块（输出纯 FF Q 端，支持子 CRG `clk_obs_out` 向父级级联，功能 SDC 自动关断并设 false path），`clk_obs_div_bits` 控制预分频位宽（1..6）。 | 建议 `TOP` CRG 开启 `Y` 便于 Silicon Bring-up，叶级小 CRG 可设 `N` |
| `enable_clk_en_status` | `Y` | `Y` 时紧跟每组 `CLK_EN_<SUBSYS>` 自动生成 4B 只读 `CLK_EN_STATUS_<SUBSYS>`（位段/字段名/ECO 锁位完全一致）：在目标时钟/CBC 域采 1 拍稳态 FF Q 端再经 `crg_cdc_sync` 同步入 APB；轮询到 `0` 可 100% 保证后续无时钟沿。 | **强烈推荐保持 `Y`**（仅极简旧协议兼容场景可设 `N`） |
| `enable_rst_status` | `Y` | `Y` 时紧跟每组 `SW_RST_<SUBSYS>` 自动生成 4B 只读 `RST_STATUS_<SUBSYS>`（位段/字段名/ECO 锁位完全一致）：在 `sync_clk`/`cb.parent_clk` 域采 1 拍稳态 FF Q 端再经 `crg_cdc_sync` 同步入 APB，统一语义 `1=已解复位/正常，0=仍处复位态`。 | **强烈推荐保持 `Y`**，与 `CLK_EN_STATUS_<SUBSYS>` 配对使用 |
| `export_hw_status` | `N` | `Y` 时在 CRG 顶层导出面向 PMU/GIC 的硬件状态端口（`hw_pll_lock_*`、`hw_cbc_busy_*`、`hw_rst_cause_*`）。 | 需要 PMU/GIC 硬件直连观测 PLL 锁相或复位原因时开启 `Y` |
| `default_mux_policy` | `EXPAND` | 对 `2_Clock_Tree` 中 `MUX Policy` 留空的 MUX 生效的默认 STA 策略：`EXPAND`（展开全部支路）、`LOCK_MAX`（锁定最快支路）、`LOCK_FIRST`（锁定第 1 支路）。 | 推荐默认 `EXPAND`（全覆盖），收敛阶段可用 CLI `--mux-policy LOCK_MAX` 临时切换 |
| `auto_clk_anchor` | `Y` | `Y` 时在所有 `DIV`、`INV`、出口 `MUX` 及非 `LOCK` 的 `MUX` 输出端自动插入 `size_only` 的 `crg_clk_buf` 锚点，使 `create_generated_clock` 绑定在稳定物理叶单元引脚上，免受综合打平影响。 | **强烈推荐保持 `Y`** |
| `dft_occ_mode` | `PLACEHOLDER` | 控制 `2_Clock_Tree` 中 `DFT OCC = Y` 节点的 RTL 实现方式：<br>• `PLACEHOLDER`（**推荐默认**）：例化 `crg_occ_stub` 占位壳（受 `ungroup_ok=false` 保护），在 DFT 插入阶段原位替换。<br>• `INTERNAL`：例化工具库自带的 `crg_occ` 并自动串接 `dft_occ_si`/`dft_occ_so` 链。<br>• `EXTERNAL`：仅插 `crg_clk_buf`，在 `dft_handoff.yaml` 标记需外部插 OCC。 | 计划在后端替换 OCC 时使用 **`PLACEHOLDER`**；纯前端自研仿真可用 `INTERNAL` |
| `rst_mask_mode` | `ALWAYS` | 车规功能安全预留，控制 `WDT`/`DBG` 复位源的软件屏蔽权限：<br>• `ALWAYS`（默认）：软件随时可写 `RST_MASK`。<br>• `DEBUG_GATED`：保留 `RST_MASK` 并在顶层导出 `lcs_debug_en`（高有效，量产态硬拉低 `0`），硬件用 `reg_rst_mask & lcs_debug_en` 门控屏蔽。<br>• `DISABLED`：不生成 `RST_MASK` 与 `crg_rst_or2`，物理禁止软件屏蔽复位。 | 非车规保持默认 `ALWAYS`；车规按生命周期策略选 `DEBUG_GATED` 或 `DISABLED` |
| `asil_level` | `QM` | CRG 实例功能安全等级（`QM` / `ASIL_A` / `ASIL_B` / `ASIL_C` / `ASIL_D`）。跨块拼接时自动检查免受干扰（FFI）：低等级 CRG 驱动高等级 CRG 非共享时钟/复位报 DRC Error（外部已挂载安全监控时可在目标 `TOP_IN` 行配 `allow_lower_asil: true` 降级为 Warning）。 | 非车规保持默认 `QM`（零硬件开销，仅非 `QM` 时在总览表显示 `ASIL` 列） |
| `dft_*`（10 个端口名） | `dft_scan_mode` 等 | 自定义 10 个工业级 DFT 控制端口名（`scan_mode`、`atpg_mode`、`atspeed_mode`、`scan_en`、`cg_en`、`rst_bypass`、`rst_n`、`scan_clk`、`occ_bypass`、`pll_bypass`）。 | 仅当项目顶层有强制 DFT 命名规范时修改 |

---

### 3.2 `1_Overview` — `[CLK_SOURCES]` 与 `[RST_SOURCES]`

#### `[CLK_SOURCES]` 字段说明

| 列名 | 可选值 / 格式 | 含义与影响 |
| :--- | :--- | :--- |
| `Source Name` | 标识符 | 根时钟源名（如 `osc_24m`、`pll_cpu`）。 |
| `Type` | `OSC` \| `PLL` \| `LOCAL_PLL` \| `TOP_IN` \| `PAD` \| `SCAN` | • `OSC` / `PAD`：外部晶振或管脚时钟，RTL 自动插 `u_dft_scan_mux_*` 扫描旁路。<br>• `PLL` / `LOCAL_PLL`：片上 PLL（`LOCAL_PLL` 在全芯片架构图中归入所属子系统泳道）。<br>• `TOP_IN`：来自上游 CRG 的输入时钟（拼接时自动继承上游时钟谱系）。<br>• `SCAN`：DFT 扫描时钟（仅用于定义 `dft_scan_clk` 频率/占空比，不画入功能时钟树）。 |
| `Max MHz` / `Duty %` | 数值 / `(0, 100)` | 最高工作频率（MHz）与占空比（默认 `50`），决定 `create_clock` 周期与波形。 |
| `Async Group` | 标识符（默认 `grp_<name>`） | 异步时钟域名称。**同组内同步，不同组间自动生成 `set_clock_groups -asynchronous`**。 |
| `Provider CRG` | `top_crg` 或 `top_crg:up_sig` | 仅 `TOP_IN` 有效。指定上游 CRG ID；若上下游端口名不同，用冒号做别名映射（如 `top_crg:clk_sub_ref`）。 |
| `Ref Clock` | 时钟名 | 仅 `PLL` / `LOCAL_PLL` 有效。记录参考时钟（用于架构图虚线连接与文档清单）。 |
| `Lock Gate` | `Y` \| `N` | 适用于 `PLL` / `LOCAL_PLL`（默认 `Y`）及 `PAD`（默认 `N`）。<br>• `Y`：例化 `crg_pll_gate`（导出 `<src>_lock` 端口 + 双级同步门控 + `PLL_STATUS` 寄存器 + At-Speed 静态透传）。<br>• `N`：不加锁门控；PLL 仍插 `u_dft_pll_bypass_*`。 |
| `Source Pin` | 留空或指定锚点 | 独立验证（`*_standalone.sdc`）使用同名输入端口；核级静态集成（`*_core.sdc`）时 `u_pll/OUT` 相对 `CRG_BLK_HIER_PREFIX` 解析（默认为空，不会自动推导 `CRG_HIER_PREFIX` 的父目录）。拼接视图按实际源位置解析。 |

#### `[RST_SOURCES]` 字段说明

* `Type`：`POR`（冷上电复位）、`WDT`（看门狗，自动进 `RST_CAUSE` 与 `RST_MASK`）、`DBG`（调试复位，自动进 `RST_CAUSE` 与 `RST_MASK`）、`SW_GLB` / `EXT`（自动进 `RST_CAUSE`）、`TOP_IN`（来自上游 CRG）。
* `Active Low`：`Y`（低有效，默认）或 `N`（高有效，RTL 自动取反归一化）。

---

### 3.3 `1_Overview` — `[MODES]` 与 `[CLOCK_GROUPS]`

* **`[MODES]`（自动联动 `2_Clock_Tree` 表头与下拉菜单，默认模板预留 8 档并随实际 Mode 数动态扩展）**：
  * `Mode Name` 指定档位名，每个档位生成独立的静态 `<scope>_mode_<m>_{core,standalone}.sdc` 文件与 Manifest v1.2 快照。
  * `Voltage (mV)`：对应电压角（如 `750`、`800`、`900`），写入文档与 IR。
  * `Sub Modes`（跨层档位映射）：在父级 CRG 中指定各子 CRG 在该顶层档位下对应的子档位，格式为 `cpu=TURBO, npu=NOM`（键支持 `mount_id`、`crg_id` 或 `module_name`）。留空时默认同名匹配；若子 CRG 无同名档位（或无 `[MODES]`）但上游 `TOP_IN` 频率/门控发生变化，自动派生 `inherited` 透传模式沿用默认配置并重解下游分频/MUX（绝不误回退到低功耗档位）。
* **`[CLOCK_GROUPS]`（自定义 SDC 覆盖）**：
  * `Relation`：`ASYNC`、`LOGICAL_EXCL`、`PHYSICAL_EXCL`。
  * `Clock Sets`：用分号 `;` 分隔不同组，组内用逗号 `,` 分隔时钟名（如 `clk_a,clk_b; clk_c`）。已被自动异步域覆盖的冗余 `ASYNC` 规则会自动去重。

---

### 3.4 `1_Overview` — `[SUB_CRGS]`

* **`[SUB_CRGS]`（递归多级子系统挂载，支持 3 级及以上层次）**：
  * `Mount ID`：挂载实例名（如 `cpu`、`pcie0`），多级嵌套自动拼接为 `pcie0_lane0`。
  * `Spec File`：子 CRG 规格文件相对路径（相对于当前表所在目录，支持 `.xlsx` 或 `.yaml`）。
  * `Hier Path`：子系统容器在当前层的相对例化路径（如 `u_cpu_sub`）。
  * `APB Offset`：子系统基址偏移，**与子表 `apb_base_addr` 相加**得到最终芯片级基址。
  * `Port Map`：可选，重映射子表的 `TOP_IN` 端口（如 `clk_ref=top_crg:clk_pcie0_ref; rst_sys_n=top_crg:rst_pcie0_n`）。
* **多实例复用**时在父表中每个实例填一行，重复引用同一个 `Spec File`，分别指定挂载名、路径和地址偏移。
  * 例如 `examples/hierarchical/top_crg.xlsx` 第 38、39 行都引用 `subsys_cpu_crg.xlsx`。两个实例共用一份 RTL 和 RDL 类型。

---

### 3.5 `2_Clock_Tree` — 时钟树规格（1 行 = 1 条时钟通道）

每行按固定物理顺序自动展平为 **`MUX -> DIV/SYNC_DIV/CLKEN -> ICG -> OCC`**（若全为 `NONE` 则插 `BUF`）。**OCC 永远位于分频器之后**，确保 2-pulse At-Speed 捕获脉冲不被下游分频器吞噬。

| 列名 | 可选值 / 语法 | 含义与硬件 / SDC 影响 |
| :--- | :--- | :--- |
| `Subsystem` | 标识符 | 逻辑子系统归属，决定 `CLK_EN_<SUBSYS>` 寄存器分组与架构图泳道。 |
| `Clock Name` | 标识符 | 通道名（最终级网线/端口名），供下游行及 `3_Reset_Tree` 引用。 |
| `Source Clocks` | 单源或逗号分隔多源（最多 8 路） | 上游时钟源或已定义通道名。多源时自动启用 MUX。 |
| `MUX Type` | `NONE` \| `GF_MUX` \| `MUX` | • `GF_MUX`（**强烈推荐**）：无毛刺 2-FF 互斥切换（由通道 0 串行仲裁，禁止重叠导通与毛刺）。<br>• `MUX`：纯组合静态多路器（仅用于非动态切换场景）。<br>• **注意**：`GF_MUX` 的第 1 路（`sel=0`）作为仲裁参考时钟必须全程常开（上电默认与各 `[MODES]` 均不可关断，即使已切离通道 0 仍需保持其运行）；计划停钟或重锁旧源前，软件/PMU 必须先切离并确认 `switch_busy == 0` 且 `active_sel == (1 << sel)`。 |
| `MUX Policy` | 留空 \| `EXPAND` \| `LOCK_MAX` \| `LOCK_FIRST` \| `LOCK:<p>` \| `<p1>,<p2>` | 单行覆盖 STA 对该 MUX 的处理策略：留空继承 `CONFIG.default_mux_policy`；填单个父时钟名则锁定该支路；填逗号分隔子集则仅展开指定支路并剪枝其余支路。 |
| `Div Type` | `NONE` \| `INT` \| `ICG` \| `SYNC_ICG` \| `SYNC_50DUTY` \| `CLKEN` \| `CLKEN_ALIGN` \| `INV` | • `INT`：50% 占空比奇偶整数分频器（静态用 `crg_clk_div_fixed`，动态用 `crg_clk_div_int`，0° 上升沿对齐）。<br>• `ICG`：单通道脉冲门控分频（自动封装为单成员 `SYNC_ICG`）。<br>• `SYNC_ICG` / `SYNC_50DUTY`：多通道**相对齐同步分频组**（`crg_sync_div_grp`，LCM 边界原子更新，自动生成 CTS Skew Group）。<br>• `CLKEN` / `CLKEN_ALIGN`：同步时钟使能脉冲（前导沿/对齐沿），**不产生新时钟树**，SDC 自动输出消费者 FF 的 MCP 模板注释。<br>• `INV`：180° 时钟反相器（`crg_clk_inv`）。 |
| `Div Ratio` | 固定：`3` 或 `/3`<br>动态：`2-8 3` 或 `2-8` | 固定整数生成无 CSR 的定比硬件；范围 `min-max [default]` 生成带 `CLK_DIV_*` / `DIV_STATUS_*` 寄存器与 1-bit Toggle CDC 握手的动态分频器（硬件自带 `[min, max]` 钳位）。 |
| `Sync Group` | 标识符 | 仅 `SYNC_ICG` / `SYNC_50DUTY` 必填。同组所有成员必须共享同一上游时钟源与同一 `Div Type`。 |
| `ICG Mode` | `NONE` \| `FIXED_ON` \| `SW_ON` \| `SW_OFF` \| `SW_ON_HW` \| `SW_OFF_HW` | • `NONE`：不插门控。<br>• `FIXED_ON`：常开 ICG（无 CSR）。<br>• `SW_ON` / `SW_OFF`：带 `CLK_EN_*` 原子 SET/CLR 与 `CLK_EN_STATUS_*` 只读稳态状态寄存器，复位默认开/关。<br>• `*_HW`：额外引出 `hw_clk_req_<channel>` 顶层端口，与软件使能相或实现硬件自动门控。<br>• 可选 YAML-only 字段：`hw_clk_ack: true` 导出 `hw_clk_ack_<channel>` 应答端口；`hw_req_src_clk`（`EXTERNAL` / `<local_clk>` / `<src_crg_id>.<clk_name>`）声明 `hw_clk_req_*` 发射时钟，在编译期静态闭合 Layer 2 CDC（含向量同步器按位精确展开）。 |
| `DFT OCC` | `N` \| `Y` | `Y` 时在通道输出边界插入 OCC（具体形态由 `CONFIG.dft_occ_mode` 决定）。`CLKEN` 通道不可设 `Y`。 |
| `Export` | `Y` \| `N` | `Y` 导出为 CRG 顶层输出端口；`N` 仅作内部时钟节点。 |
| `Reg Offset` | `0x0040` \| `bit:5` \| `0x0040, bit:5` | 可选 ECO 锁定：`0xXXXX` 锁定 `CLK_SEL_*`/`CLK_DIV_*` 寄存器偏移；`bit:N` 锁定在 `CLK_EN_<SUBSYS>` 中的比特位。 |
| `Async Group` | 标识符 | 仅时钟生成级可覆写，例如分频器或保留多路的 `EXPAND`。纯门控、缓冲、OCC 和锁定 MUX 沿用上游域。 |
| `Mode: <NAME>` | `OFF` \| `/4` \| `1600` \| `600 MHz (src/2)` \| `pll@1600/1` | 留空表示继承默认配置；`OFF` 要求该通道有 `SW_*` 门控；填频率或下拉选项时工具自动反推 MUX 选通、分频比及 PLL 目标频点，并做 2-pass 跨通道冲突检查。 |

---

### 3.6 `3_Reset_Tree` — 复位树与 CBC 规格

| 列名 | 可选值 / 语法 | 含义与硬件影响 |
| :--- | :--- | :--- |
| `Subsystem` | 标识符 | 决定 `SW_RST_<SUBSYS>` 寄存器分组与架构图泳道。 |
| `Reset Name` | 标识符 | 复位名（习惯以 `_n` 结尾，统一低有效）。 |
| `Source Resets` | 单源或逗号分隔多源 | 上游复位源/节点。多源自动构建无毛刺 `crg_rst_and2` 树（任一源拉低即触发复位）。 |
| `Sync Clock` | 时钟名 \| `ASYNC` | 同步释放时钟。若指向带 SW ICG 或 OCC 的通道，工具会自动回溯其上游**未门控同域时钟**驱动 `crg_rst_sync`，杜绝关钟导致复位无法释放的死锁。 |
| `Sync Stages` | 整数 $\ge 2$ | 同步触发器级数，留空使用 `CONFIG.default_rst_sync_stages`。`ASYNC_PASS` 时置灰禁用。 |
| `Reset Mode` | `SYNC` \| `ASYNC_PASS` \| `CBC_ASYNC` \| `CBC_SYNC_CLKON` | • `SYNC`：标准异步置位、同步释放（`crg_rst_sync`）。<br>• `ASYNC_PASS`：干净组合透传（`crg_dft_rst_mux`），供自带复位同步器的 IP 使用。<br>• `CBC_ASYNC`：异步复位 IP 专用 CBC——复位前先关时钟（`PRE`），拉低复位保持（`HOLD`），释放后延时再开时钟（`POST`）。<br>• `CBC_SYNC_CLKON`：同步复位 IP 专用 CBC——复位保持期间**强制开钟**使同步复位 FF 采到复位，保持结束后自动停泊关钟（`ST_RST_PARK`）省电。 |
| `CBC Clocks` | 单时钟或逗号分隔多 ICG | 仅 `CBC_*` 模式有效。支持 1 个复位联动门控 1 个或多个共享同一父时钟的 ICG 通道；留空默认使用 `Sync Clock`。 |
| `SW Reset` | `NONE` \| `SW_REL` \| `SW_HOLD` | • `NONE`：仅硬件复位。<br>• `SW_REL`：带 `SW_RST_*` 原子 SET/CLR 与 `RST_STATUS_*` 只读稳态状态寄存器，上电默认释放（`1`）。<br>• `SW_HOLD`：上电默认保持在复位态（`0`），需软件写 `_SET` 释放。 |
| `Active Low`（YAML-only: `active_low`） | `Y` \| `N`（默认 `Y`） | `Y` 输出低有效复位（常规）；`N` 在末级反相输出高有效复位（如部分高速 PHY，需使用 YAML SSOT）。注意 `RST_STATUS_*` 始终保持 `1=已解复位/正常，0=仍处复位态`。 |
| `Bit Pos` | `5` 或 `bit:5` | 可选 ECO 比特位锁定（同时锁定 `SW_RST_<SUBSYS>` 与 `RST_STATUS_<SUBSYS>` 中的位号）。 |
| `Export` | `Y` \| `N` | 是否导出为 CRG 顶层输出端口。 |

---

## 4. 典型场景与跨团队推荐用法

### 场景 A：子系统 Owner 独立开发与验证

```bash
# 1. 以 CRG 自身为顶层，默认使用裸端口并联编 CSR
python3 tools/crg_gen.py specs/cpu_crg.xlsx -o build/cpu --run-peakrdl

# 2. 以子系统为顶层时，显式指定配套脚本的实例路径；加载静态 core/dft SDC 前设置 CRG_HIER_PREFIX
python3 tools/crg_gen.py specs/cpu_crg.xlsx -o build/cpu_subsystem --hier u_cpu_crg --run-peakrdl

# 3. 导出 YAML 提交 Git 做版本管理
python3 tools/crg_gen.py specs/cpu_crg.xlsx --check-only --export-yaml specs_yaml/
```

### 场景 B：Top Owner 全芯片多级装配（`[SUB_CRGS]`）

在 `top_crg.xlsx` 的 `1_Overview[SUB_CRGS]` 中挂载所有子系统规格表，并设置各子系统的 `Hier Path`、`APB Offset` 和 `Port Map`：

```bash
# 一键递归展开全部子系统、执行跨 CRG DRC、生成去重后的各模块 RTL 及 soc_overview/ 全芯片交付物
python3 tools/crg_gen.py specs/top_crg.xlsx -o build/soc_full --run-peakrdl
```

* **产出特点**：每个唯一 RTL 模块仅在 `build/soc_full/<mod>/` 生成一次；支持**信号级双向 DAG 拼接**（例如 PHY CRG 恢复时钟回送至 TOP CRG，或子 CRG `clk_obs_out` 向父级级联），自动校验无信号级环路及**跨 CRG DFT 端口命名一致性**；`build/soc_full/soc_overview/` 下自动产出全芯片去重 filelist、总 `soc_crg_top.rdl`、全芯片三方言静态 `sdc/{synopsys,cadence,vivado}/` 与 `soc_full_sdc_manifest.yaml`（Schema v1.2）、全芯片 CDC/DFT/UPF 交接清单与全芯片交互式原理图。

### 场景 C：局部子系统拼接（Partial Stitch，无 TOP CRG）

当仅需联合签核某几个子系统（如 `pcie_sub` + `pcie_lane`）而无 `TOP` CRG 时，直接传入子系统顶层表即可：

```bash
python3 tools/crg_gen.py specs/pcie_sub_crg.xlsx -o build/pcie_partial
```

* 工具自动识别为 Partial Stitch：自动计算各子 CRG 的最近公共祖先（LCA）相对层次路径，自动合并共享外部 `TOP_IN` 边界时钟/复位为单条 `create_clock` / `create_reset`，并在控制台打印外部边界引脚清单。

### 场景 D：全静态三方言 SDC、ETM 锚点与顶层集成

工具在编译期完成全静态展开，按 `sdc/{synopsys,cadence,vivado}/modes/` 一次性输出三种方言的默认与各 Mode 约束：

* **独立验证（`*_standalone.sdc`）**：直接加载 `<scope>_{default|mode_<m>}_standalone.sdc`，自包含根时钟、异步/互斥分组、Layer 1/2 CDC 约束与 `vclk_async_rst`（单块中本块已解析 `hw_req_src_clk` 的 `hw_clk_req_*` 自动绑定到实际发射时钟；其余异步输入默认 0 ns 边界预算）。
* **顶层集成（`*_core.sdc` + Manifest v1.2）**：不含 `set_clock_groups` 与 `vclk_async_rst`，仅保留根/派生时钟、Mode `set_case_analysis` / 停传、内部复位例外与 Layer 2 同步器/阴影总线约束。集成时直接设置 `CRG_HIER_PREFIX`（单块含外部宏引脚时可选设置 `CRG_BLK_HIER_PREFIX`），或由上层工具剥离 `# @crg_preamble_begin`~`# @crg_preamble_end` 后做字面路径替换。
* **零正则 ETM 裁剪锚点（三方言 `modes/*` 与 `dft_modes/*` 统一覆盖）**：
  * `# @crg_inst_begin <crg_id> <rel_hier>` ~ `# @crg_inst_end <crg_id>`：包裹单个 CRG 独有约束，严格不嵌套；
  * `# @crg_ext_root_begin <port>` ~ `# @crg_ext_root_end`：Partial Stitch 外部边界时钟（位于容器顶层）或单块 `TOP_IN` 根（标注 `scope: external_top_in`）；
  * `# @crg_shared_root_begin <clock>` ~ `# @crg_shared_root_end`：跨多 CRG 共享根时钟（位于容器顶层，独立于 `owner_crg` 锚点之外，配合清单 `shared_root_clocks` 的 `period_ns`、`duty_cycle`、`target_kind`、`pins` 支持零反查重发或保留）；
  * `# @crg_hw_req_cross_begin <dst_crg_id> <src_crg_id> <port>` ~ `# @crg_hw_req_cross_end ...`：跨 CRG `hw_req` Layer 2 CDC 块（位于容器顶层，避免裁掉发射方 ETM 后残留悬空 `-from` 时钟）。

```tcl
# 示例：子系统核级静态集成（Cadence / Synopsys 方言用 read_sdc，Vivado 方言用 read_xdc -unmanaged）
set CRG_HIER_PREFIX u_cpu_sub/u_cpu_crg
read_sdc [file join $CRG_SDC_DIR cadence modes cpu_subsys_crg_default_core.sdc]
```

仅当读取器限制诊断命令时才设置 `CRG_WARN_EMPTY=0`，并另行核查同步器和握手端点。

`--emit-manifest` 默认启用。清单版本 **1.2** 导出顶层 `crg_instances`（含 `rel_hier`、`all_clocks`、`drives_clocks`）、按 Mode 完整快照（`default_view` 与 `modes[]` 均包含 `clock_periods_ns`、`clock_sources`、`output_clocks`、`domains`、`inst_clocks`、`hw_req_dst_clocks`、`external_boundary_clocks`、`shared_root_clocks`、`exclusive_pairs`、`explicit_async_pairs`、`gated_off_outputs`、`output_periods_ns`、`clken_ratios`、`clken_parent_clocks`，满足三路时钟守恒），并记录 `artifacts.sdc.dialects`、`domain_metadata`、`hw_req_inputs`（含 `crg_id`、`resolved_in_crg`、`src_clk`、`src_crg_id`、`is_vector`、`bit_index`、`data_pin_suffixes`、`sync_inst_variants`）、`reset_inputs` 与 `internal_cdc_pairs`。所有静态 `*_core.sdc`、`*_standalone.sdc` 与 `dft_modes/*.sdc` 零 `proc`/`foreach`/`switch`/`::CRG_*`/`$_view`，Vivado 产物统一使用 `read_xdc -unmanaged <file>` 加载。`--no-emit-manifest` 关闭清单。当同一寄存器同时存在同步和异步捕获分支时，单元级例外无法区分捕获时钟，生成器会保留同步检查并输出注释，请在确定 MUX 选择的 Mode 下复核异步预算。

#### CDC 延迟配置

命令行参数覆盖 YAML `config` 或工作簿中的对应配置。拼接视图采用 TOP 配置，局部拼接缺少 TOP 时采用命令行首个输入对应的入口块（`entry_crg_id`）。各块同步级数取自实际 RTL 配置。

| 命令行 | 配置键 | 默认值与用途 |
| --- | --- | --- |
| `--cdc-constraint-mode` | `cdc_constraint_mode` | `layered` 在 ASIC 异步组上使用 `-allow_paths`。`strict-async` 只声明异步组，由外部接管跨域时序。 |
| `--cdc-default-max-delay` | `cdc_default_max_delay` | 双向兜底预算 20 ns。设为 0 或使用 `--cdc-strict-audit` 暴露未收紧路径。 |
| `--cdc-sync-margin` | `cdc_sync_margin` | 握手总线系数，默认 0.8，范围 (0, 1]。 |
| `--cdc-target-flow` | `cdc_target_flow` | 元数据标记与 `*_vc_cdc.sdc` 停传开关（默认 `asic`）。静态三方言模式下始终同时输出 `synopsys/`、`cadence/`（ASIC `-ignore_clock_latency` + 保持豁免）与 `vivado/`（FPGA `-datapath_only`，跳过层次停传，因含非空集合保护 `if` 块须使用 `read_xdc -unmanaged <文件名>` 加载）。受约束的时钟对不再额外声明异步切断或保持例外，互斥组和虚拟复位组保留。 |

单比特同步器预算取源和目标周期的较小值。动态分频、时钟使能和同步分频组的握手总线预算为 `cdc_sync_margin × (cdc_sync_stages − 1) × 目标周期`。模式切换会重新计算预算。同域和互斥时钟对保留原时序关系，独立块的外部输入不参与端点收紧。结构检查使用 `*_vc_cdc.sdc`，其中只保留普通异步分组。

早于 v21.x 的布局布线环境可能仍计入时钟延迟。请升级或使用 `--strict-async-groups` 并补充物理约束。映射后检查 `report_exceptions -ignored`、路径分段、异步保持违例和每条阴影寄存器到加载寄存器的实际预算。审计视图中的兜底违例需要逐条排查。

#### 块级与顶层一致性

仅在独立视图的顶层端口设置输入延迟。运行 `compare_block_to_top` 前，核对独立视图中 `vclk_async_rst` 的周期（100 ns）、复位输入延迟（0 ns）、时钟源引脚和层次前缀。已从上游连接的复位在顶层属于内部路径，不重复声明。**严禁对时钟输出端口 `clk_*_o` 施加 `set_output_delay`**，避免 `CLK_0026`。

在层次引脚建立生成时钟或施加 `set_case_analysis` 时可能触发 `HIER_001`。生成的保护脚本设置 `ungroup_ok=false` 和 `boundary_opto=false`。只有确认映射前后目标引脚都存在、主时钟和分支选择一致后，才能按单个对象申请豁免。SDC 末尾已自动按真实路径生成以下 **默认全注释** 签核模板（零默认生效，请按前提审阅后启用）：

* **CBC 复位释放多周期路径（`# set_multicycle_path ... -rise_from`）**：仅在确认 `rst_out_n` 在 CRG 外部**无任何非 CBC 常开扇出**后按需开启；
* **奇分频 / 动态分频 / `SYNC_50DUTY` 半周期复核（`# report_timing -rise_from ... -fall_to`）**：用于高频最高工作点下核验 `clk_neg_q*` 占空比失真（DCD）；
* **`HIER_001` 锚点豁免示范（`# create_waiver -rule HIER_001`）**：基于真实 `u_anchor_*` 路径给出单对象示范，启用前须核验 `ungroup_ok=false`、`boundary_opto=false` 与映射前后引脚一致。

所有生成的 RTL、SVA、RDL、SDC、约束脚本与 `*_ir.yaml` 文件头均携带输入规格的字节级 `Spec-SHA256` 溯源摘要（`crg_diff.py` 自动忽略 `provenance` 差异）。

多 CRG 拼接统一在 `soc_crg` 内完成（通过 `[SUB_CRGS]` 生成 `soc_full`）。FPGA 静态 XDC（`vivado/` 目录）含非空集合保护 `if` 块，统一使用 `read_xdc -unmanaged` 加载。

### 场景 E：DFT 交接

MBIST 中拉低 `dft_rst_n` 会通过 `por_rst_dft_n` 清除锁定同步链，`crg_pll_gate` 的输出可能停钟。先暂停总线事务，保持参考时钟和 PLL 运转。释放复位后，用独立时钟等待锁定同步完成并确认门控重新打开，再启动存储器测试。不要用已停钟的 APB 轮询恢复状态。

迁移到硬件仿真平台时，核对奇数分频的双边沿逻辑、负沿门控及低电平锁存器的映射。转换后复查占空比、脉冲数与半周期路径。

1. **配置约定**：规格表中 `CONFIG.dft_occ_mode` 保持默认 **`PLACEHOLDER`**。
2. **三件套交接包**（位于 `constraints/` 与 `sdc/<dialect>/dft_modes/` 目录）：
   * `*_dft_handoff.yaml`：机器可读清单，完整列出所有 OCC 插入点（`inst_path`、`fast_clk_pin`、`clk_out_pin`、`max_freq_mhz`）、9 个 DFT 控制端口在 6 态（含 `MBIST`）下的真值表、复位旁路映射与非扫链清单。
   * `*_dft_nonscan.tcl` 根据可用命令设置扫描排除项，覆盖时钟、复位、同步器、CBC、复位原因和顶层 APB 跨域逻辑。保留 `u_csr` 配置寄存器的可扫描性。
   * `sdc/<dialect>/dft_modes/<scope>_dft_<mode>.sdc`（单块同时产出裸模块专用的 `*_standalone.sdc`）：5 个纯静态 CRG 内部 `set_case_analysis` 与例外文件（`stuckat_shift`、`stuckat_capture`、`atspeed_shift`、`atspeed_capture`、`mbist`），**绝不定义任何时钟或时钟组**（将时钟定义权 100% 留给 DFT 流程），`dft_scan_en` 行尾标注 `;# @dft_scan_en` 方便按需过滤：
     ```tcl
     set CRG_HIER_PREFIX ""
     # 按目标工具方言（synopsys / cadence / vivado）加载对应静态 DFT 模式文件：
     read_sdc [file join $CRG_SDC_DIR cadence dft_modes soc_full_dft_stuckat_shift.sdc]
     read_sdc [file join $CRG_SDC_DIR cadence dft_modes soc_full_dft_stuckat_capture.sdc]
     read_sdc [file join $CRG_SDC_DIR cadence dft_modes soc_full_dft_atspeed_shift.sdc]
     read_sdc [file join $CRG_SDC_DIR cadence dft_modes soc_full_dft_atspeed_capture.sdc]
     read_sdc [file join $CRG_SDC_DIR cadence dft_modes soc_full_dft_mbist.sdc]
     ```

### 场景 F：综合 / PnR / CTS 与工艺库移植

1. **工艺库映射**：流片综合前，编辑 `crg_lib/crg_lib_defines.svh`（或在综合命令加 `+define+CRG_TECH_ASIC_STD`），将 12 个工艺原语（`TECH_CLK_ICG`、`TECH_CLK_BUF`、`TECH_CLK_MUX2`、`TECH_CDC_SYNC2_ARST`/`TECH_CDC_SYNC2_ASET`、`TECH_RST_SYNC_FF` 等）替换为目标 Foundry 标准单元。
2. **加载保护约束（综合阶段）**：在综合展开后、映射后分别加载 `constraints/*_dont_touch.tcl`（支持 `CRG_HIER(<crg_id>)` 数组、标量 `CRG_HIER` 或 `CRG_SDC_HIER`，与静态三方言 SDC 同会话任意先后顺序加载均无冲突）：
   * 逐级保护 CRG 容器及其祖先封装壳，避免综合展开丢失层次引脚；
   * 对时钟/复位叶单元设 `size_only`（允许 CTS/PnR 调驱动与修 DRV）；
   * 对 `u_sync_cell` / `u_rst_sync_ff` / `u_occ_macro` 设 `dont_touch`；
   * 禁止自动展开时钟树、复位树和 OCC 占位层次，关闭模块边界优化。单独保护直通时钟锚点，允许 CTS 在时钟树中插入缓冲器。
3. **加载 CTS 约束（布局布线阶段）**：`*_dont_touch.tcl` 不包含 CTS 命令。在 PnR/CTS 建好时钟后、每个场景执行一次 `constraints/*_cts_*.tcl`：
   * 为 `SYNC_DIV` 组按主时钟分支自动创建 CTS Skew Group（自动适配现代/旧版 CTS 接口，多实例复用单块脚本时自动带实例前缀区分组名）；
   * 为预门控同步器、OCC 扫描复位同步器与 `clk_obs` 创建 CTS Ignore Pin；
   * 加载后请核对工具实际创建的 Skew Group 数量与多通道 `SYNC_DIV` 组预期一致。

映射前仅对具有时序模型的工艺叶单元设置尺寸调整权限，行为级直通锚点单独保留。

### 场景 G：CDC / RDC 签核

使用 `*_vc_spyglass.tcl` 时，在读取和展开设计前启用 CDC、RDC。展开后只加载一次该脚本，脚本内含 RDC 配置。所有时钟、复位和同步器配置都应在首次检查前完成。脚本默认相对自身定位 SDC 目录，也可显式设置 `CRG_SDC_DIR`。核对 CBC 的先关钟再复位顺序，以及子复位与 POR 的关系。若系统允许复位独立断言，应按实际协议修订顺序约束。

* 设计展开前初始化跨域检查。展开后按脚本头部的路径说明加载约束，核对时钟域配对、根复位极性、同步级数、准静态信号和动态分频握手；先保存未豁免的报告，再按实例逐项审阅豁免模板。
* **实机常见预期 Waiver（按设计意图确认即可）**：
  * 工具链在 `constraints/` 下同时生成**默认全注释、绝不自动 `source`** 的精确实例级豁免模板（`*_vc_cdc_waiver.tcl` 与 `*_jg_cdc_waiver.tcl`），请务必先保存未豁免报告再逐项审阅启用：
  1. `crg_clk_mux_n` 内 `other_en_sync` 与 `sel_1hot_sync_ch0` 的多比特同步后重汇聚（硬件由通道 0 互斥授权与负电平锁存 ICG 保证无毛刺）；
  2. `crg_rst_cause` 独立 `u_sync_por_rst` 与顶层 `u_sync_por_apb` 之间的冷 POR 释放 1 拍偏斜（`sw_clr_*` 复位为 `0` 且软件远晚于复位释放后才访问），以及异步原因捕获触发器的 `SETUP_RESET_ASSERT_MISSING`。

### 场景 H：固件（FW）Bring-Up 使用指南

`_SET` 或 `_CLR` 写完成后，主寄存器读回有一个 APB 时钟周期的延迟。等待一拍后再核对主值，随后轮询稳态状态。上电时复位原因采集会屏蔽同步 POR 释放后的 `RST_SYNC_STAGES + SYNC_STAGES` 拍，持续有效的请求在窗口结束后仍会被记录。

* 每个模块 `docs/<mod>_spec.md` 末尾已自动生成**基于精确寄存器名与偏移量的 Bring-Up 编程序列**，涵盖：
  1. 冷启动 `RST_CAUSE` 读取与 `RST_CAUSE_CLR`（W1P）清除；
  2. 多核无锁原子门控（写 `CLK_EN_*_SET` / `_CLR` 后轮询 `CLK_EN_STATUS_*` 确认 `== 1` 开启或 `== 0` 彻底停钟后再执行 ISO/断电）；
  3. 无毛刺 MUX 切钟（查 `PLL_STATUS` -> 写 `CLK_SEL_*` -> 轮询 `MUX_STATUS_*.switch_busy == 0` 且 `active_sel == (1 << sel)` 后方可关闭/重锁旧源，超时严禁关源）；
  4. 动态分频与相对齐分频组原子更新（写 `CLK_DIV_*` -> 写 `SYNC_DIV_CTRL_*.sync_update=1` -> 轮询 `grp_busy == 0`）；
  5. CBC / SW 安全复位与释放（写 `SW_RST_*_CLR`/`_SET` -> 轮询 `CBC_STATUS.<rst> == 0` 与 `RST_STATUS_*` 确认 `== 0` 复位生效或 `== 1` 已解复位）；
  6. DVFS 升频先升压、降频先降频标准流程。

---

## 5. 内置 DRC 检查与常见问题排查（FAQ）

工具链在生成任何文件前会自动执行以下关键 DRC，拦截常见流片隐患：

| 报错 / 告警类型 | 触发原因 | 解决方法 |
| :--- | :--- | :--- |
| **APB Boot Deadlock Error** | `apb_clk` 依赖默认关断的 `SW_OFF` ICG，或 `apb_rst` 依赖 `SW_HOLD` 复位 | 将 APB 时钟链改为 `FIXED_ON` / `NONE`，APB 复位链改为 `SW Reset = NONE` |
| **GF_MUX Dead-Clock Lockup Error** | `GF_MUX` 的第 1 路（`sel=0`）挂在默认关断的 ICG 上（或告警挂在需 Lock 的 PLL 上） | 调整 `Source Clocks` 顺序，把常开 `osc_24m` 放在第 1 位 |
| **DFT OCC Warning (Post-OCC DIV)** | 分频器放在了 OCC 之后 | 在 `2_Clock_Tree` 中将 `DIV` 与 `OCC` 写在同一行（工具自动保证 `DIV` 在 `OCC` 前），或把 `DFT OCC = Y` 移到末级分频行 |
| **DFT At-Speed Shift Warning** | `OSC`/`PAD` 源在 At-Speed 选通下同时直驱 OCC 支路和无 OCC 的 `apb_clk`/导出支路 | 为同源所有导出支路补齐 OCC，或将无 OCC 支路拆分到独立根时钟源 |
| **CLKEN Misuse Error** | 将 `CLKEN` 通道作为下游时钟节点或 `sync_clk` 的父时钟 | `CLKEN` 是同步数据使能而非时钟，请改接其上游真实父时钟 |
| **Cross-CRG APB Overlap Error** | 多个 CRG 的 `[apb_base_addr, apb_base_addr + 2^apb_addr_width)` 窗口重叠 | 检查 `[SUB_CRGS]` 的 `APB Offset` 与子表 `apb_base_addr` 的叠加结果，拉开地址间距 |
| **Cross-CRG DFT Port Mismatch / Signal Cycle Error** | 拼接后的多个 CRG 自定义 `dft_*` 端口名不一致，或双向时钟/复位连线形成信号级闭环 | 统一全芯片 `dft_*` 端口名；断开时钟/复位跨 CRG 闭环依赖 |
| **Duty-Cycle Warning** | `INT` 或 `SYNC_50DUTY` 分频器级联在 `SYNC_ICG`（非 50% 占空比）之后 | 避免在 `SYNC_ICG` 下游级联 FF 分频器，改用 `SYNC_50DUTY` 或直接从根时钟分频 |
