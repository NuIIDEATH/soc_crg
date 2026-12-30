# CRG 示例

在仓库根目录激活环境（`uv sync && source .venv/bin/activate`）或直接调用 `.venv/bin/python` 运行以下命令。层次示例只需指定一个入口，保留同目录的子表即可。

## 1. 推荐入口：层次多实例示例（`[SUB_CRGS]` 统一部署）

```bash
# 从 Excel 工作簿生成（默认输出全静态三方言 SDC + v1.2 清单 + RTL + RDL + 原理图 + specs/ 快照）
.venv/bin/python tools/crg_gen.py examples/hierarchical/top_crg.xlsx --run-peakrdl -o output/demo-xlsx

# 从 Git 友好型 YAML SSOT 生成（与 .xlsx 100% 等价）
.venv/bin/python tools/crg_gen.py examples/hierarchical/top_crg.yaml --run-peakrdl -o output/demo-yaml

# 交叉校验所有生成物（RTL lint + SVA 绑定展开 + RDL/IR/SDC/CTS/Manifest 核对）
.venv/bin/python tools/verify_artifacts.py output/demo-yaml
```

打开 `hierarchical/top_crg.xlsx` 的 `1_Overview`，第 36 行是 `[SUB_CRGS]`，第 38 至 41 行依次列出两个 CPU 集群、NPU 和外设。两个 CPU 共用 `subsys_cpu_crg.xlsx`。添加实例时在父表复制一行，修改 `Mount ID`、`Hier Path` 和 `APB Offset`，按需修改 `Port Map`。子表也在相同位置预留了挂载区。YAML 对应 `sub_crgs`。

| 实例 | RTL 模块 | 层次路径 | APB 基址 |
| --- | --- | --- | --- |
| top_crg | top_crg | u_top_crg | 0x40000000 |
| cpu_cluster0 | cpu_subsys_crg | u_cpu_sub/u_cluster0/u_cpu_crg | 0x40010000 |
| cpu_cluster1 | cpu_subsys_crg | u_cpu_sub/u_cluster1/u_cpu_crg | 0x40011000 |
| npu | npu_subsys_crg | u_npu_sub/u_npu_crg | 0x40020000 |
| peri | peri_subsys_crg | u_peri_sub/u_peri_crg | 0x40030000 |

在输出目录的 `soc_overview/docs/soc_full_ir.yaml` 中查看 `instances`、`sdc_clock_inputs` 及 `external_pin_bindings`，并在 `soc_overview/sdc/soc_full_sdc_manifest.yaml`（Schema v1.2）查看 `crg_instances`、按 Mode 快照及 ETM 静态锚点覆盖清单。子表的本地基址均为零（也可留空交由顶层 `soc_csr_gen` Map 统一分配），表中的实例基址由父表的 `APB Offset` 指定。两个 CPU 实例共用 `cpu_subsys_crg/rtl/` 下的一份模块定义。

## 2. 其他常用工作流

- **仅做 DRC 快速门禁**：`.venv/bin/python tools/crg_gen.py examples/hierarchical/top_crg.yaml --check-only --json-report`
- **单块子系统独立开发**：`.venv/bin/python tools/crg_gen.py examples/subsys_npu_crg.xlsx --run-peakrdl -o output/npu`
- **平铺多文件拼接（单 CPU 集群）**：`.venv/bin/python tools/crg_gen.py examples/*.xlsx --run-peakrdl -o output/flat`
- **版本间 ABI / 时序契约审计**：`.venv/bin/python tools/crg_diff.py old_ir.yaml new_ir.yaml --fail-on-breaking`
- **规格双向导出**：默认会在 `specs/`（或 `soc_overview/specs/`）同时导出标准化 `.yaml` 与 `.xlsx`；可用 `--export-yaml <dir>` / `--export-xlsx <dir>` 指定目标目录，或 `--no-export-specs` 关闭。
- **重新生成本目录示例**：运行 `.venv/bin/python examples/create_example_soc.py` 会按最新模板规范覆盖生成两套示例（8 个 `.xlsx` + 4 个 `.yaml`）。修改示例前请先复制到独立目录。

> **基线告警说明**：默认 4-CRG 示例为教学与测试刻意保留了 8 条（层次 5 实例为 9 条）非阻断提示：6 条 DFT At-Speed Shift 混合 OCC 分支提示、1 条 `clk_cpu_bus` 固定偏移 `0x0040`（仅锁定 `CLK_SEL`）提示，以及 1 条 `peri_subsys_crg` 独立动态分频器同域提示；实际芯片规格可按提示逐项收口至零告警。
