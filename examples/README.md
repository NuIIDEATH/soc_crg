# CRG 示例

从仓库根目录运行以下命令。层次示例只需指定一个入口，保留同目录的子表即可。

```bash
python3 tools/crg_gen.py examples/hierarchical/top_crg.xlsx -o output/demo-xlsx
python3 tools/crg_gen.py examples/hierarchical/top_crg.yaml -o output/demo-yaml
```

两条命令任选其一。打开 `hierarchical/top_crg.xlsx` 的 `1_Overview`，第 36 行是 `[SUB_CRGS]`，第 38 至 41 行依次列出两个 CPU 集群、NPU 和外设。两个 CPU 共用 `subsys_cpu_crg.xlsx`。添加实例时在父表复制一行，修改 `Mount ID`、`Hier Path` 和 `APB Offset`，按需修改 `Port Map`。子表也在相同位置预留了挂载区。YAML 对应 `sub_crgs`。

| 实例 | RTL 模块 | 层次路径 | APB 基址 |
| --- | --- | --- | --- |
| top_crg | top_crg | u_top_crg | 0x40000000 |
| cpu_cluster0 | cpu_subsys_crg | u_cpu_sub/u_cluster0/u_cpu_crg | 0x40010000 |
| cpu_cluster1 | cpu_subsys_crg | u_cpu_sub/u_cluster1/u_cpu_crg | 0x40011000 |
| npu | npu_subsys_crg | u_npu_sub/u_npu_crg | 0x40020000 |
| peri | peri_subsys_crg | u_peri_sub/u_peri_crg | 0x40030000 |

在输出目录的 `soc_overview/docs/soc_full_ir.yaml` 中查看 `instances`。子表的本地基址均为零，表中的实例基址由父表的 `APB Offset` 指定。两个 CPU 实例共用 `cpu_subsys_crg/rtl/` 下的一份模块定义。

## 其他用法

- 单块验证可使用 `python3 tools/crg_gen.py examples/subsys_npu_crg.xlsx -o output/npu`。
- 平铺示例使用 `python3 tools/crg_gen.py examples/*.xlsx -o output/flat`，包含一个 CPU 集群。
- 运行 `python3 examples/create_example_soc.py` 会重新生成并覆盖两套示例规格。修改示例前请先复制到自己的目录。
