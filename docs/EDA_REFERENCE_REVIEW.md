# CRG V2.2.1 工具兼容性核对

## 结论与范围

按 `reference/` 中 11 份 PDF 的版本、命令索引、参数说明和示例核对了生成器、四个示例模块及全芯片输出。页码采用 PDF 页序号。以下结论限于文档与本地回归，商业工具尚未实机签核。旧版手册无法证明新版命令在所有环境中可用。

## 手册与代码对应关系

| 本地 PDF 和版本 | PDF 页 | 核对结果 |
|---|---:|---|
| `genus-attref_compress.pdf`，Genus 23.1 | 913–914、947、965–966、971、974、1237、1301 | `.boundary_opto` 的对象为 module，先读取 hinst 的 `.module`。`.ungroup_ok` 直接作用于 hinst。叶单元使用 `.preserve size_ok` 或 `true`，DFT 非扫描约束以 `.is_flop` 筛选触发器。 |
| `innovus-userguide_compress.pdf`，Innovus 21.11 | 2–6、68–69 | 这份 69 页节选包含 CCOpt 目录，缺少相应命令正文。脚本检查 `create_skew_group` 可用性。时钟源、忽略引脚及偏斜组的命中情况待实机核实。 |
| `jasper-cdc-reference_compress.pdf`，Jasper CDC 2022.03 | 13–23、31、61、77–78、114–116、143–144、259 | 核对检测参数、根复位极性、最小同步级数、动态分频使能声明顺序及 CDC 豁免过滤语法。同步使能必须属于目的域，工具仍需识别其同步链。 |
| `eetop.cn_jasper_superlint_userguide.pdf`，Superlint 2022.03 | 23–25、65、69、83 | 需在展开前启用要求重新展开的规则。独立模板按 `-hierarchy crg_dft_rst_mux` 加标签与说明。该范围可包含子层次，加载前核对实际命中。 |
| `eetop.cn_JasperGold Apps User’s Guide.pdf`，2015.09 | 146–148 | 核对形式环境的时钟和全局复位假设。顶层形式环境仍须按实际 POR、热复位和测试模式设置。 |
| `jaspergold_apps_command_reference_manual.pdf`，2015.09 | 163–168、173、305 | 核对 `analyze -sv12 -f`、`+incdir+` 和 `elaborate -top`。新版 CDC 应用参数以目标安装版本的帮助和日志为准。 |
| `vcsg-cdc-ug_compress.pdf`，VC SpyGlass CDC W-2024.09 | 43–44、191、225–226、231、1286、1414–1415、1467–1469、1500–1502、1517–1519、1699–1700、1732–1733 | 修正异步复位、静态信号、NFF 级数、毛刺检查、数据使能和检查命令。增加 VC CDC 专用 SDC。 |
| `eetop.cn_VC SpyGlass Reset Domain Crossing User Guide.pdf`，U-2023.03 | 44–45、126、149、499 | 在读设计前启用 RDC。检查共享根复位与有效极性。保留同步器内部逻辑可见性，未把 CBC 状态机声明为同步器。 |
| `vc-spyglass-rdc-userguide_compress.pdf`，T-2022.06-SP1 | 44–45、123、228 | 交叉核对旧版 RDC 流程、复位语法及同步器约束适用范围。 |
| `eetop.cn_SpyGlass® CDC Rules Reference Guide.pdf`，R-2020.12-SP2 | 64、1545 | 核对未同步路径和毛刺检查风险。传统 SpyGlass 的 `Ac_glitch03` 规则名不能直接当作 VC SpyGlass 命令使用。 |
| `vc-spyglass-lint-userguide_compress.pdf`，P-2019.06-SP2 | 11、15、23–26 | 核对 RTL Lint 的独立流程。项目现有回归用 Verilator，尚未执行 VC 的 `check_lint` 和 `report_lint`。 |

## 本次变更的使用边界

- STA 和 JasperGold 继续使用 `*_func.sdc`。VC SpyGlass CDC 读取 `*_vc_cdc.sdc`。手册第 225–226 页说明 CDC 会忽略物理及逻辑互斥选项。专用文件保留原时钟、模式常量、异步分组，省略互斥分组。未把同源互斥分支转换成异步时钟。第 502 页另述复位路径可能受互斥影响，复位分析须复核新增路径。
- 在 `vc_static_shell` 读设计前按流程设置 `set_app_var enable_cdc true` 和 `set_app_var enable_rdc true`。完成分析与展开后，从 `constraints/` 加载 `*_vc_spyglass.tcl`。先运行 `check_cdc -type setup`，再按已启用的应用运行 `check_cdc`、`report_cdc`、`check_rdc`、`report_rdc`。单块以 CRG 本身为顶层时生成命令需带 `--hier ""`。全芯片需另行提供实际封装顶层。
- 动态分频、CLKEN 和同步分频组共用同一份 RTL 实例信息。VC 的 `-des_qual` 分别绑定 `load_pending`、`upd_pending`、`do_atomic_upd`，并通过 `-from_obj` 限定对应的 `div_ratio` 或 `div_ratios`。Jasper 使用点分层次。未将软件开关时钟、动态分频数据或软件复位等运行时信号归为静态。
- Genus 的边界优化属性会影响使用同一个 module 的其他实例。若各实例的优化策略不同，应在综合流程中先区分模块。全芯片 CDC 与复位检测使用各块配置的最小值，更严格的块需单独检查。

## 本地验证结果

- 从仓库外执行 `$REPO/.venv/bin/python -m unittest discover -s "$REPO/tests" -v`，47 项通过，包含真实 PeakRDL CSR、Verilator MBIST 仿真、Tcl 参数展开及 12 个 CRG 的压力测试。
- 用四份 Excel 和 `--run-peakrdl` 重新生成 `output/cadence_v2_2_1/`，生成器报告 160 个文件。四个模块和全芯片共五组 VC、Jasper Tcl 用本地 Tcl 解释器加载了各自的 SDC。厂商命令使用测试替身，仅验证 Tcl 展开与调用形式。
- 对四个模块的 10 组动态分频约束逐项比对生成的实例名、原语中的使能信号、数据输入与时钟引脚。RTL 名称可对应，综合后的对象仍须核实。

## Cadence 评估报告逐项复测

| 编号 | 变更和复测依据 |
| --- | --- |
| P0-1 | JasperGold 使用 `read_sdc`、`config_rtlds` 和五步结构提取。回归检查旧指令、点号层次及展开后的实参。 |
| P0-2、P0-3、P2-2 | 对生成的 SDC 和 Tcl 检查 `-master_clock` 与 `-add` 配对、组合时钟的 `-divide_by 1` 和延迟值位置。 |
| P0-4、P1-3、P2-1 | ICG 仿真初始化与普通锁存过程兼容，测试台先声明再引用。库、生成 RTL、PeakRDL CSR 和 SVA 统一使用 1 ns / 1 ps。Verilator 已执行库仿真和四模块联仿。 |
| P1-1、P1-2 | 生成块支持点号和斜杠两种路径。Genus 用 `.base_cell` 筛选已映射叶单元，禁止锚点模块边界优化并设置保留属性。Tcl 测试覆盖 module 和 subdesign 两种查询。 |
| P1-4 | `tb/tb_soc_dft.sv` 在四个示例模块间连接时钟与复位。复位释放后等待 10 µs，再统计 30 µs 的上升沿。MBIST 停扫时由 32/41 恢复到 41/41，每路 118 至 7500 个上升沿。Stuck-At Shift 和 Capture 仅驱动扫描时钟，均为 41/41，每路 2143 个上升沿。计数用于判断可达性，不校验标称频率。 |
| P1-5 | 四个块和全芯片分别执行五种 DFT 模式的 Tcl 测试。模拟缺少观测引脚与时序端点，确认跳过空集合且发出告警。签核前需逐条核实跳过项。 |
| P2-3 | 观测分频器采用有界常量索引。预处理 NPU SVA 时，仿真保留 20 条断言，定义 `FORMAL` 或 `JASPER` 后保留 19 条，排除 APB 的 X/Z 检查。 |
| P2-4、P2-5、P2-6 | 从外部目录用绝对路径文件表编译，测试可从仓库外发现。隔离 PeakRDL 和 Verilator 后 41 项通过、6 项跳过。Track B 过程名只保留一个 `_crg` 后缀。 |

## 商业工具验收仍需取得的证据

1. JasperGold 目标版本的初始化、SDC 加载和五步提取日志。检查同步使能的时钟域解析、`SYN_NO_TARG`、无效使能、静态信号、黑盒映射和 WCD001。先保留未豁免报告，再核对每条豁免的对象与数量。参考目录没有 25.09 完整命令手册。
2. VC SpyGlass 的 setup、同步级数、复位传播、共享根扇出、组合毛刺和重汇聚报告。重点复核 `crg_clk_mux_n`、`crg_rst_cause`、`crg_cbc` 和 `crg_pll_gate`。用目标网表验证总线端口、生成块及共享复位集合解析。
3. Genus 与 Innovus 的实际库、`read_sdc` 日志、时钟主从关系、层次保留和 CTS 对象命中清单。检查各分频路径与 `set_max_delay <ns> -datapath_only` 的实际覆盖范围。
4. Xcelium 四态仿真、ICG 初始化、MBIST 切换和复位旁路。参考目录没有 Xcelium 手册。Verilator 的测试结果不能排除四态传播或商用模拟器调度差异。
5. 示例 DRC 的 6 条 At-Speed Shift 告警与 1 条独立分频器相位提示仍需设计负责人确认。示例所需的外部时钟覆盖与相位关系没有在本次核对中被假定为安全。
