# SoC CRG 自动化工具链（V2.2.1）详细用户使用手册

> **适用对象**：SoC 架构师、RTL/DV 工程师、综合/PnR/STA 后端工程师、DFT 工程师、CDC/RDC 签核工程师、嵌入式固件（FW）工程师。
> **核心架构**：零外部依赖 Python 工具链 + 23 模块硅片级 `crg_lib` 原语库 + Open-Source PeakRDL（SystemRDL 2.0）。

---

## 1. 工具链概述与产出物清单

本工具链以 **3-Sheet Excel（`.xlsx`）** 或 **Git 友好型 YAML（`.yaml`/`.yml`）** 作为唯一真实数据源（SSOT），一键生成并严格对齐以下全流程交付物：

| 目录 | 核心产出文件 | 目标团队与用途 |
| :--- | :--- | :--- |
| `csr/` | `<mod>_csr.rdl`、`gen_csr.sh`、`soc_crg_top.rdl` | **RTL / DV / FW**：SystemRDL 2.0 寄存器描述（支持原子 `_SET`/`_CLR` 与冷/暖复位分离），经 PeakRDL 生成 APB3 RTL、UVM RAL、C Header、HTML、IP-XACT |
| `rtl/` | `<mod>.sv`、`<mod>_clk_tree.sv`、`<mod>_rst_tree.sv`、`crg_filelist.f`, `crg_filelist_abs.f` | **RTL / DV / 综合**：SystemVerilog-2012 可综合 RTL（含 1-bit Toggle CDC 握手、4 态 CBC、相对齐分频组、DFT 旁路） |
| `sdc/` | `<mod>_vc_cdc.sdc`, `<mod>_func.sdc`、`<mod>_mode_<m>.sdc`、`<mod>_top_integ.tcl` | **STA / 综合 / PnR**：100% 功能与多 Mode DVFS 签核（Track A 纯静态标准 SDC 2.1 + Track B 顶层动态集成脚本；测试时钟归属商用 DFT 工具） |
| `constraints/` | `<mod>_dont_touch.tcl`、`<mod>_vc_spyglass.tcl`、`<mod>_jaspergold_cdc.tcl`、`<mod>_jg_cdc_waiver.tcl`、`<mod>_jg_superlint_waiver.tcl`、`<mod>_dft_nonscan.tcl`、`<mod>_dft_crg_case.tcl`、`<mod>_dft_handoff.yaml`、`<mod>_upf_handoff.yaml` | **PnR/CTS / CDC/RDC / DFT / 低功耗**：三厂商（Synopsys / Cadence / Siemens Tessent）自适应约束、无时钟 6-Mode（含 MBIST）商业 DFT 交接三件套与 UPF 电源域交接清单 |
| `dv/` | `<mod>_sva.sv`、`<mod>_sva.f` | **DV / Formal**：零侵入 `bind` 10 类并发断言与功能覆盖率（默认不自动绑定，需加 `+define+CRG_SVA_AUTO_BIND` 启用；独立于综合 `crg_filelist.f`） |
| `diagram/` | `<mod>_{clock,reset}_tree.{html,svg,drawio}` | **架构 / 评审**：零 CDN 离线交互式原理图（支持搜索、溯源、时钟域高亮）、纯 SVG 与可编辑 Draw.io |
| `docs/` | `<mod>_spec.md`、`<mod>_ir.yaml`、`soc_full_overview.md` | **全团队 / FW**：Markdown 架构规格书、固件 Bring-Up 编程序列、机器可读后分析 IR |

---

## 2. 命令行工具参考（`crg_gen.py`）

### 2.1 基本语法

```bash
python3 tools/crg_gen.py <spec1.xlsx|yaml> [spec2.xlsx|yaml ...] [OPTIONS]
```

### 2.2 全部选项详解与影响

| 选项 | 默认值 | 含义与具体影响 | 推荐场景 |
| :--- | :--- | :--- | :--- |
| `excels`（位置参数） | 必填 | 一个或多个 `.xlsx` / `.yaml` / `.yml` 规格文件。单文件进入**单块模式**；多文件或含 `[SUB_CRGS]` / `[INSTANCES]` 展开出多个实例时自动进入**多 CRG 拼接模式**（生成 `soc_overview/` 或 `<scope>_overview/`）。 | 单子系统开发传 1 个文件；全芯片装配传顶层文件（配合 `[SUB_CRGS]`）或平铺传多个文件 |
| `-o`, `--out-dir` | `output` | 输出根目录。单块模式下直接在该目录下生成 `csr/ rtl/ sdc/ ...`；多块模式下为每个**唯一 RTL 模块**生成 `<out-dir>/<module_name>/`，并生成 `<out-dir>/<scope>_overview/`。 | 建议按项目/版本隔离输出目录，如 `-o build/crg_v2` |
| `--no-recurse` | 关闭 | **禁用 `[SUB_CRGS]` 递归展开**。开启后仅解析命令行显式传入的规格文件，不自动加载其 `[SUB_CRGS]` 中挂载的子表。 | 仅需独立检查或生成父级单个 CRG 模块（不想触发子系统拼接）时使用 |
| `--crg-lib-rel` | 自动计算相对 `rtl/` 的路径 | 写入 `crg_filelist.f` 中的 `crg_lib` 相对路径。多块模式下工具会自动为子目录与 `overview/rtl/` 补加一级 `../`。 | 根据你的仓库目录深度调整，确保仿真/综合直接 `-f crg_filelist.f` 即可编译 |
| `--export-yaml <DIR>` | 不导出 | 将解析后的顶层规格导出为 Git 友好的 `.yaml` SSOT 文件到指定目录。 | 架构师用 Excel 编辑后，导出 YAML 提交 Git 做 Code Review 与 Diff |
| `--export-xlsx <DIR>` | 不导出 | 将解析后的规格反向导出为带下拉菜单、条件灰显和隐藏公式引擎的 3-Sheet `.xlsx` 工作簿。 | 从 YAML SSOT 重新生成精美 Excel 发给跨团队评审或填写 |
| `--run-peakrdl` | 关闭 | 生成 `.rdl` 后自动调用环境中的 `peakrdl`（自动搜寻 `PATH`、当前 Python 环境及仓库 `.venv/bin`），直接产出 `*_csr.sv`、UVM RAL、C Header 和 HTML 文档。 | 本地或 CI 已安装 `peakrdl` 时强烈推荐开启，一步出齐完整可编译 RTL |
| `--mux-policy <POL>` | 空（按表内配置） | 全局覆盖 MUX 的 STA 约束策略：<br>• `LOCK_MAX` / `LOCK_FIRST` / `EXPAND`：仅覆盖 `MUX Policy` 留空的 MUX 行（等价于覆盖 `CONFIG.default_mux_policy`）。<br>• `FORCE_LOCK_MAX` / `FORCE_LOCK_FIRST` / `FORCE_EXPAND`：**强制覆盖所有 MUX 行**（忽略表内单行设置）。 | 综合/PnR 阶段若希望收敛时钟数量，可用 `--mux-policy LOCK_MAX`；全场景签核用默认 `EXPAND` |
| `--check-only` | 关闭 | 仅执行解析、拓扑分析和全量 DRC 检查，**不写出任何文件**。DRC 失败返回非零退出码。 | Git Pre-commit Hook 或 CI 门禁快速校验规格表合法性 |
| `--json-report` | 关闭 | 向 `stdout` 输出纯结构化 JSON（`{"status","errors","warnings"}`），过程日志重定向至 `stderr`。 | LLM Agent / CI 自动解析 DRC 与报错建议 |
| `--print-contract` | 关闭 | 打印 [CRG_LLM_YAML_CONTRACT.md](CRG_LLM_YAML_CONTRACT.md) 路径与完整 YAML Schema 契约后退出。 | 供 AI Agent 一键拉取枚举与白名单规范 |
| `--init-yaml <OUT>` | 无 | 生成一份可直接通过 `--check-only` 的最小合法 YAML 模板后退出。 | 新建子系统 CRG 或 LLM 增量开发的起点 |
| `--hier <PATH>` | `None`（使用表内 `hier_instance`） | **仅影响单块模式**的 SDC/约束层次前缀。<br>• 省略时：默认使用表内 `block_hier/crg_hier`。<br>• 传 `--hier ""`：强制生成**裸顶层端口级 SDC**（`get_ports`），用于 CRG 单独作为 Top 综合/仿真。<br>• 传 `--hier u_sub/u_crg`：强制覆盖为指定层次路径。 | 子系统 Owner 单独综合 CRG 本身时传 `--hier ""`；在子系统顶层跑 STA 时保持默认即可 |

> **ABI 防漂移审计**：`python3 tools/crg_diff.py old_ir.yaml new_ir.yaml [--fail-on-breaking] [--json]` 支持单块 `crg_block_ir` 与全芯片 `soc_full_crg_ir`，自动区分 `BREAKING` 与 `NON-BREAKING` 变更。

---

## 3. 规格表填写详解（3-Sheet Excel & YAML SSOT）

Excel 包含 3 个可见工作表（`1_Overview`、`2_Clock_Tree`、`3_Reset_Tree`）和 2 个纯公式隐藏引擎（`_MC`、`_MD`，**切勿手动编辑**）。YAML 字段名与下表一一对应。

### 3.1 `1_Overview` — `[CONFIG]` 全局配置

| 参数名 | 默认值 | 含义与影响 | 推荐用法 |
| :--- | :--- | :--- | :--- |
| `schema_version` | `2.0` | 规格版本号，必须为 `2.x`。 | 保持 `2.0` |
| `module_name` | `soc_crg` | 生成的 SystemVerilog 模块名（`<mod>.sv`）与 RDL `addrmap` 名（`<mod>_csr`）。 | 使用全局唯一的小写下划线命名，如 `top_crg`、`cpu_crg` |
| `instance_name` | 空 | 可选。当同一 RTL 模块在 SoC 中多实例复用时，用于区分实例 ID（`crg_id`）。 | 单实例留空；多实例推荐在 `[INSTANCES]` 或 `[SUB_CRGS]` 中统一管理 |
| `crg_role` | `TOP` | `TOP`（芯片级顶层 CRG）或 `SUBSYS`（子系统 CRG）。影响全芯片拼接时的拓扑排序优先级、是否判定为 Partial Stitch 及文档展示。 | 全芯片仅 1 个 `TOP`，其余子系统均填 `SUBSYS` |
| `subsys_name` | `TOP` | 所属子系统逻辑名（大写），作为默认 `Subsystem` 归属。 | 如 `TOP`、`CPU`、`NPU`、`PERI` |
| `block_hier` | 空 | CRG 所在容器相对于当前物理 Block 顶层的路径（如 `u_cpu_sub`）。为空表示 CRG 就在 Block 顶层。 | 若独立跑子系统顶层 STA，填子系统内到 CRG 父级的路径 |
| `crg_hier` | `u_<id>` | CRG 模块自身的例化名（如 `u_cpu_crg`）。`hier_instance` 自动拼接为 `<block_hier>/<crg_hier>`。 | 与 RTL 网表中的实际例化名保持 100% 一致 |
| `apb_base_addr` | `0x0000_0000` | APB 基址（4 字节对齐）。用于 `soc_crg_top.rdl` 总地址映射及跨 CRG 地址重叠 DRC。 | **重要约定**：若被父表 `[SUB_CRGS]` 挂载，父表 `APB Offset` 会与子表 `apb_base_addr` **相加**，建议子表填 `0x0000_0000` 或相对偏移，由父表统一管基址 |
| `apb_addr_width` | `12` | APB 地址总线位宽（8..20，默认 12 位 = 4KB 窗口）。RTL 内自动生成高位越界保护（`apb_addr_oob`），防止 4KB 窗口内寄存器地址回绕别名。 | 常规子系统保持 `12`（4KB）；超大 TOP CRG 可设 `13` 或 `14` |
| `apb_clk_name` / `apb_rst_name` | `clk_apb` / `rst_apb_n` | 驱动 `u_csr`、`u_rst_cause` 及 APB 侧 CDC 胶合逻辑的时钟与复位。 | **严禁**设为默认关闭（`SW_OFF`）的 ICG 或 `SW_HOLD` 复位（工具会直接报启动死锁 DRC Error） |
| `por_rst_name` | `por_rst_n` | 芯片冷上电复位（Cold POR）。驱动 `crg_cbc` FSM、所有分频器/MUX 同步器及冷域 CSR（`RST_MASK`、`RST_CAUSE`、`AON`/`PMU`/`DBG`）。 | 必须为顶层最底层的硬复位源 |
| `default_rst_sync_stages` | `2` | 默认复位同步器级数（必须 $\ge 2$）。 | 高频域可设为 `3`，常规保持 `2` |
| `cdc_sync_stages` | `2` | 全局控制/状态 `crg_cdc_sync` 同步级数（`2..4`），同步下发至 RTL 与 VC SpyGlass / JasperGold 脚本。 | 先进工艺高频域建议设 `3`，常规保持 `2` |
| `occ_capture_pulses` | `2` | 仅在 `dft_occ_mode = INTERNAL` 时生效，控制内部 `crg_occ` 的 At-Speed 捕获脉冲数（1..16）。 | 常规 2-cycle Launch-on-Capture 保持 `2` |
| `cbc_pre_cycles` / `hold` / `post` | `2` / `4` / `2` | `crg_cbc` 状态机在关钟保护、复位保持、释放后保护阶段的 `clk_parent` 周期数。 | 常规保持 `2/4/2`；有长复位脉宽要求的模拟 PHY 请在固件中通过延时控制 |
| `enable_clk_obs` / `clk_obs_div_bits` | `N` / `3` | `Y` 时自动例化 `crg_clk_obs` 芯片回片时钟观测模块（输出纯 FF Q 端，支持子 CRG `clk_obs_out` 向父级级联，功能 SDC 自动关断并设 false path），`clk_obs_div_bits` 控制预分频位宽（1..6）。 | 建议 `TOP` CRG 开启 `Y` 便于 Silicon Bring-up，叶级小 CRG 可设 `N` |
| `enable_clk_en_status` | `Y` | `Y` 时紧跟每组 `CLK_EN_<SUBSYS>` 自动生成 4B 只读 `CLK_EN_STATUS_<SUBSYS>`（位段/字段名/ECO 锁位完全一致）：在目标时钟/CBC 域采 1 拍稳态 FF Q 端再经 `crg_cdc_sync` 同步入 APB；轮询到 `0` 可 100% 保证后续无时钟沿。 | **强烈推荐保持 `Y`**（仅极简旧协议兼容场景可设 `N`） |
| `enable_rst_status` | `Y` | `Y` 时紧跟每组 `SW_RST_<SUBSYS>` 自动生成 4B 只读 `RST_STATUS_<SUBSYS>`（位段/字段名/ECO 锁位完全一致）：在 `sync_clk`/`cb.parent_clk` 域采 1 拍稳态 FF Q 端再经 `crg_cdc_sync` 同步入 APB，统一语义 `1=已解复位/正常，0=仍处复位态`。 | **强烈推荐保持 `Y`**，与 `CLK_EN_STATUS_<SUBSYS>` 配对使用 |
| `export_hw_status` | `N` | `Y` 时在 CRG 顶层导出面向 PMU/GIC 的硬件状态端口（`hw_pll_lock_*`、`hw_cbc_busy_*`、`hw_rst_cause_*`）。 | 需要 PMU/GIC 硬件直连观测 PLL 锁相或复位原因时开启 `Y` |
| `default_mux_policy` | `EXPAND` | 对 `2_Clock_Tree` 中 `MUX Policy` 留空的 MUX 生效的默认 STA 策略：`EXPAND`（展开全部支路）、`LOCK_MAX`（锁定最快支路）、`LOCK_FIRST`（锁定第 1 支路）。 | 推荐默认 `EXPAND`（全覆盖），收敛阶段可用 CLI `--mux-policy LOCK_MAX` 临时切换 |
| `auto_clk_anchor` | `Y` | `Y` 时在所有 `DIV`、`INV`、出口 `MUX` 及非 `LOCK` 的 `MUX` 输出端自动插入 `size_only` 的 `crg_clk_buf` 锚点，使 `create_generated_clock` 绑定在稳定物理叶单元引脚上，免受综合打平影响。 | **强烈推荐保持 `Y`** |
| `dft_occ_mode` | `PLACEHOLDER` | 控制 `2_Clock_Tree` 中 `DFT OCC = Y` 节点的 RTL 实现方式：<br>• `PLACEHOLDER`（**推荐默认**）：例化 `crg_occ_stub` 占位壳（受 `ungroup_ok=false` 保护），由 Tessent / Modus / TestMAX 原位替换。<br>• `INTERNAL`：例化工具库自带的 `crg_occ` 并自动串接 `dft_occ_si`/`dft_occ_so` 链。<br>• `EXTERNAL`：仅插 `crg_clk_buf`，在 `dft_handoff.yaml` 标记需外部插 OCC。 | 商业 DFT 流程（Tessent/Modus/TestMAX）一律用 **`PLACEHOLDER`**；纯前端自研仿真可用 `INTERNAL` |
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
| `Lock Gate` | `Y` \| `N` | 仅 `PLL` / `LOCAL_PLL` 有效。<br>• `Y`：例化 `crg_pll_gate`（双级同步锁门控 + `PLL_STATUS` 寄存器 + 死钟自动回退 + At-Speed 静态透传）。<br>• `N`：不加锁门控，但 RTL 仍自动例化 `u_dft_pll_bypass_*` 保证 Stuck-At 扫描能切到 `dft_scan_clk`。 |
| `Source Pin` | 留空 \| 端口名 \| `u_pll/OUT` \| `CRG_PIN` | 控制 Track A SDC 中 `create_clock` 的锚点位置：<br>• **留空**：`PLL`/`LOCAL_PLL` 在层次化 SDC 下打在 CRG 边界引脚 `<hier>/<src>`，其余打在 `[get_ports <src>]`。<br>• **单标识符**（如 `i_osc_24m`）：强制打在顶层端口 `[get_ports i_osc_24m]`。<br>• **含 `/` 路径**（如 `u_pll_cpu/FOUT`）：打在容器内宏单元引脚 `[get_pins "<block_hier>/u_pll_cpu/FOUT"]`。<br>• **`CRG_PIN`**：强制打在 CRG 模块输入引脚 `[get_pins "<hier>/<src>"]`。 |

#### `[RST_SOURCES]` 字段说明

* `Type`：`POR`（冷上电复位）、`WDT`（看门狗，自动进 `RST_CAUSE` 与 `RST_MASK`）、`DBG`（调试复位，自动进 `RST_CAUSE` 与 `RST_MASK`）、`SW_GLB` / `EXT`（自动进 `RST_CAUSE`）、`TOP_IN`（来自上游 CRG）。
* `Active Low`：`Y`（低有效，默认）或 `N`（高有效，RTL 自动取反归一化）。

---

### 3.3 `1_Overview` — `[MODES]` 与 `[CLOCK_GROUPS]`

* **`[MODES]`（自动联动 `2_Clock_Tree` 表头与下拉菜单，默认模板预留 8 档并随实际 Mode 数动态扩展）**：
  * `Mode Name`：档位名（如 `LP`、`MID`、`NOM`、`TURBO`），每个档位都会生成独立的无状态 MMMC SDC（`*_mode_<name>.sdc`），且**保持与 `*_func.sdc` 完全一致的时钟名**。
  * `Voltage (mV)`：对应电压角（如 `750`、`800`、`900`），写入文档与 IR。
  * `Sub Modes`（跨层档位映射）：在父级 CRG 中指定各子 CRG 在该顶层档位下对应的子档位，格式为 `cpu=TURBO, npu=NOM`（键支持 `mount_id`、`crg_id` 或 `module_name`）。留空时默认同名匹配；若子 CRG 无同名档位（或无 `[MODES]`）但上游 `TOP_IN` 频率/门控发生变化，自动派生 `inherited` 透传模式沿用默认配置并重解下游分频/MUX（绝不误回退到低功耗档位）。
* **`[CLOCK_GROUPS]`（自定义 SDC 覆盖）**：
  * `Relation`：`ASYNC`、`LOGICAL_EXCL`、`PHYSICAL_EXCL`。
  * `Clock Sets`：用分号 `;` 分隔不同组，组内用逗号 `,` 分隔时钟名（如 `clk_a,clk_b; clk_c`）。已被自动异步域覆盖的冗余 `ASYNC` 规则会自动去重。

---

### 3.4 `1_Overview` — `[SUB_CRGS]` 与 `[INSTANCES]`

* **`[SUB_CRGS]`（递归多级子系统挂载，支持 3 级及以上层次）**：
  * `Mount ID`：挂载实例名（如 `cpu`、`pcie0`），多级嵌套自动拼接为 `pcie0_lane0`。
  * `Spec File`：子 CRG 规格文件相对路径（相对于当前表所在目录，支持 `.xlsx` 或 `.yaml`）。
  * `Hier Path`：子系统容器在当前层的相对例化路径（如 `u_cpu_sub`）。
  * `APB Offset`：子系统基址偏移，**与子表 `apb_base_addr` 相加**得到最终芯片级基址。
  * `Port Map`：可选，重映射子表的 `TOP_IN` 端口（如 `clk_ref=top_crg:clk_pcie0_ref; rst_sys_n=top_crg:rst_pcie0_n`）。
* **`[INSTANCES]`（同构模块多实例复用）**：
  * 同一份 CRG RTL（如 `cluster_crg.sv`）仅生成 1 份 RTL 与 RDL 类型，但在 `[INSTANCES]` 中列出 `cluster0`、`cluster1` 等多个实例各自的 `Hier Instance`、`APB Base Addr` 与 `Port Map`，全芯片 SDC、RDL、架构图会自动展开为多个独立实例。

---

### 3.5 `2_Clock_Tree` — 时钟树规格（1 行 = 1 条时钟通道）

每行按固定物理顺序自动展平为 **`MUX -> DIV/SYNC_DIV/CLKEN -> ICG -> OCC`**（若全为 `NONE` 则插 `BUF`）。**OCC 永远位于分频器之后**，确保 2-pulse At-Speed 捕获脉冲不被下游分频器吞噬。

| 列名 | 可选值 / 语法 | 含义与硬件 / SDC 影响 |
| :--- | :--- | :--- |
| `Subsystem` | 标识符 | 逻辑子系统归属，决定 `CLK_EN_<SUBSYS>` 寄存器分组与架构图泳道。 |
| `Clock Name` | 标识符 | 通道名（最终级网线/端口名），供下游行及 `3_Reset_Tree` 引用。 |
| `Source Clocks` | 单源或逗号分隔多源（最多 8 路） | 上游时钟源或已定义通道名。多源时自动启用 MUX。 |
| `MUX Type` | `NONE` \| `GF_MUX` \| `MUX` | • `GF_MUX`（**强烈推荐**）：无毛刺 2-FF 互斥切换 + 死钟自动回退到 `sel=0`。<br>• `MUX`：纯组合静态多路器（仅用于非动态切换场景）。<br>• **注意**：`GF_MUX` 的第 1 路（`sel=0`）必须是上电常开安全时钟（如 `osc_24m`），严禁挂默认关断的 ICG。 |
| `MUX Policy` | 留空 \| `EXPAND` \| `LOCK_MAX` \| `LOCK_FIRST` \| `LOCK:<p>` \| `<p1>,<p2>` | 单行覆盖 STA 对该 MUX 的处理策略：留空继承 `CONFIG.default_mux_policy`；填单个父时钟名则锁定该支路；填逗号分隔子集则仅展开指定支路并剪枝其余支路。 |
| `Div Type` | `NONE` \| `INT` \| `ICG` \| `SYNC_ICG` \| `SYNC_50DUTY` \| `CLKEN` \| `CLKEN_ALIGN` \| `INV` | • `INT`：50% 占空比奇偶整数分频器（静态用 `crg_clk_div_fixed`，动态用 `crg_clk_div_int`，0° 上升沿对齐）。<br>• `ICG`：单通道脉冲门控分频（自动封装为单成员 `SYNC_ICG`）。<br>• `SYNC_ICG` / `SYNC_50DUTY`：多通道**相对齐同步分频组**（`crg_sync_div_grp`，LCM 边界原子更新，自动生成 CTS Skew Group）。<br>• `CLKEN` / `CLKEN_ALIGN`：ARM AMBA 风格同步时钟使能脉冲（前导沿/对齐沿），**不产生新时钟树**，SDC 自动输出消费者 FF 的 MCP 模板注释。<br>• `INV`：180° 时钟反相器（`crg_clk_inv`）。 |
| `Div Ratio` | 固定：`3` 或 `/3`<br>动态：`2-8 3` 或 `2-8` | 固定整数生成无 CSR 的定比硬件；范围 `min-max [default]` 生成带 `CLK_DIV_*` / `DIV_STATUS_*` 寄存器与 1-bit Toggle CDC 握手的动态分频器（硬件自带 `[min, max]` 钳位）。 |
| `Sync Group` | 标识符 | 仅 `SYNC_ICG` / `SYNC_50DUTY` 必填。同组所有成员必须共享同一上游时钟源与同一 `Div Type`。 |
| `ICG Mode` | `NONE` \| `FIXED_ON` \| `SW_ON` \| `SW_OFF` \| `SW_ON_HW` \| `SW_OFF_HW` | • `NONE`：不插门控。<br>• `FIXED_ON`：常开 ICG（无 CSR）。<br>• `SW_ON` / `SW_OFF`：带 `CLK_EN_*` 原子 SET/CLR 与 `CLK_EN_STATUS_*` 只读稳态状态寄存器，复位默认开/关。<br>• `*_HW`：额外引出 `hw_clk_req_<channel>` 顶层端口，与软件使能相或实现硬件自动门控。<br>• 可选 YAML 字段 `hw_clk_ack: true`：额外导出 `hw_clk_ack_<channel>` 硬件时钟使能应答端口。 |
| `DFT OCC` | `N` \| `Y` | `Y` 时在通道输出边界插入 OCC（具体形态由 `CONFIG.dft_occ_mode` 决定）。`CLKEN` 通道不可设 `Y`。 |
| `Export` | `Y` \| `N` | `Y` 导出为 CRG 顶层输出端口；`N` 仅作内部时钟节点。 |
| `Reg Offset` | `0x0040` \| `bit:5` \| `0x0040, bit:5` | 可选 ECO 锁定：`0xXXXX` 锁定 `CLK_SEL_*`/`CLK_DIV_*` 寄存器偏移；`bit:N` 锁定在 `CLK_EN_<SUBSYS>` 中的比特位。 |
| `Async Group` | 标识符 | 可选。覆写该节点及下游的异步时钟域归属（例如隔离两个不同步的独立动态分频器）。 |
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
# 1. 在子系统顶层视角生成全套交付物（含 PeakRDL CSR 联编）
python3 tools/crg_gen.py specs/cpu_crg.xlsx -o build/cpu --run-peakrdl

# 2. 若需单独把 cpu_crg 作为 Top 综合或跑单元测试，覆盖 --hier "" 生成裸端口 SDC
python3 tools/crg_gen.py specs/cpu_crg.xlsx -o build/cpu_standalone --hier "" --run-peakrdl

# 3. 导出 YAML 提交 Git 做版本管理
python3 tools/crg_gen.py specs/cpu_crg.xlsx --check-only --export-yaml specs_yaml/
```

### 场景 B：Top Owner 全芯片多级装配（`[SUB_CRGS]` + `[INSTANCES]`）

在 `top_crg.xlsx` 的 `1_Overview[SUB_CRGS]` 中挂载所有子系统规格表，并设置各子系统的 `Hier Path`、`APB Offset` 和 `Port Map`：

```bash
# 一键递归展开全部子系统、执行跨 CRG DRC、生成去重后的各模块 RTL 及 soc_overview/ 全芯片交付物
python3 tools/crg_gen.py specs/top_crg.xlsx -o build/soc_full --run-peakrdl
```

* **产出特点**：每个唯一 RTL 模块仅在 `build/soc_full/<mod>/` 生成一次；支持**信号级双向 DAG 拼接**（例如 PHY CRG 恢复时钟回送至 TOP CRG，或子 CRG `clk_obs_out` 向父级级联），自动校验无信号级环路及**跨 CRG DFT 端口命名一致性**；`build/soc_full/soc_overview/` 下自动产出全芯片去重 filelist、总 `soc_crg_top.rdl`、全芯片 `soc_full_func.sdc` / `soc_full_mode_*.sdc`、全芯片 CDC/DFT/UPF 交接清单与全芯片交互式原理图。

### 场景 C：局部子系统拼接（Partial Stitch，无 TOP CRG）

当仅需联合签核某几个子系统（如 `pcie_sub` + `pcie_lane`）而无 `TOP` CRG 时，直接传入子系统顶层表即可：

```bash
python3 tools/crg_gen.py specs/pcie_sub_crg.xlsx -o build/pcie_partial
```

* 工具自动识别为 Partial Stitch：自动计算各子 CRG 的最近公共祖先（LCA）相对层次路径，自动合并共享外部 `TOP_IN` 边界时钟/复位为单条 `create_clock` / `create_reset`，并在控制台打印外部边界引脚清单。

### 场景 D：STA 签核双轨用法（Track A vs Track B）

工具链同时提供两套完全对齐的 STA 约束，按场景二选一即可：

1. **Track A（纯静态标准 SDC 2.1，推荐用于独立 Block 与全芯片常规 MMMC 签核）**
   * 文件：`*_func.sdc`、`*_mode_<m>.sdc`（不产出 Scan SDC，避免与商用 DFT 工具测试时钟冲突）。
   * 特点：零 `proc`、零 `eval`、零工具私有命令，PrimeTime / Tempus / DC / Genus / Innovus / JasperGold 均可直接 `read_sdc`。
   * 每个 MMMC View 直接加载对应的 `*_mode_<m>.sdc`（无需先读 `func.sdc`），且所有档位时钟名保持一致。

2. **Track B（顶层集成辅助 Tcl，推荐用于集成进第三方/异构 SoC 顶层）**
   * 文件：`*_top_integ.tcl`。
   * 特点：自动探测上游 `TOP_IN` 引脚上是否已到达 0 / 1 / N 颗外部时钟，有则直接基于外部时钟派生，无则自动补建；支持 `-prefix` 防重名与 `-defer_async_groups` 避免过早切异步组。
   * **Tempus / PrimeTime 推荐调用方式**：
     ```tcl
     # 1. 先加载顶层外部/第三方时钟约束
     read_sdc top_external_clks.sdc

     # 2. 加载并应用 CRG Track B 集成脚本（支持 Functional 与 -mode TURBO 等 DVFS 档位）
     source build/cpu/sdc/cpu_crg_top_integ.tcl
     apply_cpu_crg_sdc -hier u_soc/u_cpu_sub -mode NOM -prefix cpu_ -defer_async_groups

     # 3. 所有子系统加载完毕后，统一提交异步时钟组
     apply_crg_deferred_async_groups
     ```

### 场景 E：商业 DFT 交接（Tessent / Cadence Modus / Synopsys TestMAX）

1. **配置约定**：规格表中 `CONFIG.dft_occ_mode` 保持默认 **`PLACEHOLDER`**。
2. **三件套交接包**（位于 `constraints/` 目录）：
   * `*_dft_handoff.yaml`：机器可读清单，完整列出所有 OCC 插入点（`inst_path`、`fast_clk_pin`、`clk_out_pin`、`max_freq_mhz`）、9 个 DFT 控制端口在 6 态（含 `MBIST`）下的真值表、复位旁路映射与非扫链清单。
   * `*_dft_nonscan.tcl`：三厂商自适应脚本（自动识别 Tessent `add_nonscan_instances`、Cadence Stylus `.dft_dont_scan true`、Synopsys `set_scan_element false`），**排除所有时钟/复位/同步器/CBC/ResetCause 及顶层 APB CDC 胶合 FF，同时保留 `u_csr` 配置寄存器可扫**。
   * `*_dft_crg_case.tcl`：纯 CRG 内部 `set_case_analysis` 与 CDC/MCP 例外脚本，**绝不定义任何时钟或时钟组**（将时钟定义权 100% 留给商业 DFT 工具）。支持 6 态（含 `-mode mbist`）与 `-no_scan_en` 选项：
     ```tcl
     source soc_full_dft_crg_case.tcl
     # Stuck-At 移位 / 捕获
     apply_soc_full_dft_crg_case -hier "" -mode stuckat_shift
     apply_soc_full_dft_crg_case -hier "" -mode stuckat_capture
     # At-Speed 移位（若 DFT 工具自行驱动 scan_en，加 -no_scan_en）
     apply_soc_full_dft_crg_case -hier "" -mode atspeed_shift -no_scan_en
     # At-Speed 捕获 / MBIST（零新增引脚，PLL 全速直通 + OCC 旁路 + 动态分频保守按 div_min 下发）
     apply_soc_full_dft_crg_case -hier "" -mode atspeed_capture
     apply_soc_full_dft_crg_case -hier "" -mode mbist
     ```

### 场景 F：综合 / PnR / CTS 与工艺库移植

1. **工艺库映射**：流片综合前，编辑 `crg_lib/crg_lib_defines.svh`（或在综合命令加 `+define+CRG_TECH_ASIC_STD`），将 12 个工艺原语（`TECH_CLK_ICG`、`TECH_CLK_BUF`、`TECH_CLK_MUX2`、`TECH_CDC_SYNC2_ARST`/`TECH_CDC_SYNC2_ASET`、`TECH_RST_SYNC_FF` 等）替换为目标 Foundry 标准单元。
2. **加载约束**：在 Genus / DC / Innovus / ICC2 / FC 中加载 `constraints/*_dont_touch.tcl`（必要时先覆盖 `set CRG_HIER(<crg_id>) "u_top/..."`）：
   * 对时钟/复位叶单元设 `size_only`（允许 CTS/PnR 调驱动与修 DRV）；
   * 对 `u_sync_cell` / `u_rst_sync_ff` / `u_occ_macro` 设 `dont_touch`；
   * 对 `u_clk_tree`、`u_rst_tree`、锚点与 `crg_occ_stub` 仅设 `ungroup_ok false` / `boundary_opto false`（**不设 `dont_touch`**，确保 CTS 正常插 Buffer）；
   * 自动为 `SYNC_DIV` 组创建 CTS Skew Group，为预门控同步器与 `clk_obs` 创建 CTS Ignore Pin。

### 场景 G：CDC / RDC 签核（VC SpyGlass & JasperGold）

* 在 `rtl/` 目录下运行。JasperGold CDC 先执行 `check_cdc -init`、`analyze`、`elaborate`，再加载 `../constraints/<scope>_jaspergold_cdc.tcl`。脚本使用点分层次路径，导入功能 SDC，配置同步器、根复位与准静态信号检测，在时钟域配对后为动态分频添加 `sync_enabler`。VC SpyGlass 在读入设计前启用相应应用，展开后从 `constraints/` 加载 `*_vc_spyglass.tcl`，脚本读取专用 `*_vc_cdc.sdc`。详见[工具核对报告](EDA_REFERENCE_REVIEW.md)。CDC 和 SuperLint 豁免模板需由设计负责人审阅并缩小适用范围后手动加载。详见 [Cadence 示例](../README.md#cadence-regression-example)。
* **实机常见预期 Waiver（按设计意图确认即可）**：
  1. `crg_clk_mux_n` 内 `other_en_sync` 与 `sel_1hot_sync_ch0 & dead_clr_sync_ch0` 的多比特同步后重汇聚（硬件由互斥锁与负电平锁存 ICG 保证无毛刺）；
  2. `crg_rst_cause` 独立 `u_sync_por_rst` 与顶层 `u_sync_por_apb` 之间的冷 POR 释放 1 拍偏斜（`sw_clr_*` 复位为 `0` 且软件远晚于复位释放后才访问）。

### 场景 H：固件（FW）Bring-Up 使用指南

* 每个模块 `docs/<mod>_spec.md` 末尾已自动生成**基于精确寄存器名与偏移量的 Bring-Up 编程序列**，涵盖：
  1. 冷启动 `RST_CAUSE` 读取与 `RST_CAUSE_CLR`（W1P）清除；
  2. 多核无锁原子门控（写 `CLK_EN_*_SET` / `_CLR` 后轮询 `CLK_EN_STATUS_*` 确认 `== 1` 开启或 `== 0` 彻底停钟后再执行 ISO/断电）；
  3. 无毛刺 MUX 切钟（查 `PLL_STATUS` -> 写 `CLK_SEL_*` -> 轮询 `MUX_STATUS_*.switch_busy == 0`）；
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
