# CRG 自动验证

在仓库根目录运行。需要 Python 3.12、Tcl（含 tkinter）、PeakRDL、支持 JSON 导出的 Verilator、C++ 编译器和 make。形式任务还依赖系统提供的 sby、Yosys、ABC、Z3。缺少依赖时检查测试汇总里的 skipped，跳过的项目不能算作通过。

```bash
uv sync --group formal
source .venv/bin/activate
python -m unittest discover -s tests -v
```

## 生成物核对

```bash
python tools/crg_gen.py examples/*.xlsx --run-peakrdl -o output/check
python tools/verify_artifacts.py output/check
```

校验器读取原目录中的相对和绝对文件清单，执行 RTL lint 和带 SVA 自动绑定的层次展开。移动目录后先重新生成绝对路径。校验器读取生成目录中引用的本地源文件，只对可信构建产物执行。

- 对照 RDL、IR、Markdown 和时钟图内嵌的 `META.$csr`，核对地址、原子写别名、位段与复位值。硬件直驱的只读字段没有存储单元，RDL 注释记录外部初值。
- 对照 RTL、IR 和 Markdown 的端口方向与宽度。绑定展开检查连接和位宽。仿真器宏屏蔽的并发断言不在此项检查范围内。
- 根据展开后的实例和信号名称检查约束查询。生成块支持点号和斜杠。映射前后的候选名称按一次集合查询判定，至少需要一个匹配。报错给出文件、行号和查询内容。
- 检查范围限于生成器的脚本格式。运行时 Tcl 变量、工艺宏、综合重命名和物理对象仍需对目标网表复核。Tcl 模拟命令只验证脚本执行和参数展开。
- 对外部生成的 CSR 局部豁免未使用信号、未使用包参数和分字段多进程赋值告警。其余 RTL 的 lint 告警会阻断测试。

## 组合与变异

```bash
python -m unittest discover -s tests -p test_fuzz_matrix.py -v
```

100 组单块输入使用种子 2026 到 2125。失败消息包含索引和原始 YAML。在仓库根目录用以下命令重放索引 3。

```bash
PYTHONPATH=tests python -c 'from test_fuzz_matrix import TestMatrix; TestMatrix().exercise(3)'
```

多块用例另测三级继承、反向时钟连线、多挂载和局部拼接。负向测试同时检查直接调用的异常类型和 CLI 的 JSON 错误响应。破坏测试修改生成物，确认校验器拒绝无效交付。

## 原语压力与形式检查

```bash
python -m unittest discover -s tests -p test_primitive_stress.py -v
mkdir -p output/proofs
(cd formal && sby -f --prefix ../output/proofs/mux crg_clk_mux_n.sby)
```

压力仿真使用种子 2026、42，每个种子每个变体运行 5000 次事务。形式任务使用 40 步有界检查、覆盖检查及归纳证明。全局一步对应参考时钟半周期。以下结论只适用于形式模型中的参数与接口约定。

| 原语 | 检查范围 |
| --- | --- |
| 三路 GF MUX | 参考时钟持续运行，选择请求保持独热，其余两路可独立任意翻转。PDR 无界证明通道互斥（`$onehot0(active)`），覆盖检查验证各通道可达及 `ch1 -> ch2` 不误劫持通道 0。压力仿真检查 5000 次随机切换无毛刺与收敛。 |
| OCC | 复位期间扫描时钟停低并处于移位模式，四位捕获掩码。采样进入捕获后保持低使能至少 24 步，证明快慢门控不重叠。压力仿真按进入捕获时的实际移位掩码计数。 |
| 同步分频组 | 两种输出模式各四路，检查父时钟下降沿停钟电平。压力仿真检查更新确认后的相位、脉宽和使能状态。 |
| CBC | 三路使能，分别检查同步与异步复位。有效复位请求稳定 30 步后检查有界收敛、完成应答和停钟，异步复位边沿检查关钟。 |

GF MUX 的参考域在旧通道确认撤销后才发出下一次授权。快速请求可合并，切换可能多等待若干同步周期。软件应轮询切换完成状态，再关闭原时钟源。
