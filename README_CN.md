# 推理引擎软件工厂

[English](README.md) · **简体中文**  |  [工厂源码][source] · [快速开始](#快速开始) · [DGX Spark 实测](#dgx-spark-实测)

**为指定的大语言模型、芯片和工作负载，自动构建并测试定制化推理引擎。** 工厂把性能目标转化为构建计划，由 AI 智能体修改 `llama.cpp` 等引擎，再将候选版本交给实验室，在目标硬件上与基线对比。

以需要从存储设备按需加载权重的混合专家模型（MoE）为例。压缩专家权重可以腾出内存，让引擎在预填充（Prefill）阶段一次处理更多 token。处理长提示词所需的批次减少后，引擎就有机会少读几次相同的专家权重。工厂可以组合测试这两项改动，并把结果追溯到具体的代码、权重和启动参数。

> **请从 [`M2` 分支][m2] 开始。** 工厂源码、示例和实验室工具都在该分支。仓库默认打开的 `AI4Research-Main` 分支保留了 [AI4Research M1 版本](releases/AI4Research-M1.md)。

## 工作原理

```mermaid
flowchart LR
    P["任务规划"] --> B["构建与验证"]
    B --> L["实验室测试"]
    L --> R["性能报告"]
    R -.-> S["可选的 RSI"]
    S -.->|优化后续规划| P
    S -.->|改进能力胶囊| B
```

1. **明确验收条件。** [意图编译器][intent]借助[系统本体（System Ontology）][ontology]识别模型、引擎、硬件和约束，将需求转成可验证的合同。[规划器（Planner）][planner]生成任务图，明确节点依赖、预期产物和验收条件。
2. **构建并验证。** 每个节点执行前，[调度器（Scheduler）][nodes]选定能力胶囊及其版本，形成最终节点合同。调度器只能保持或收紧验收条件。[检查][checks]未通过时，工厂可以把具体问题交回执行者修复。
3. **在目标硬件上实测。** 实验室管理器（[Lab Manager][lab]）核验源码包或引擎镜像及测试输入。Lab Agent 执行指定负载，返回测量结果和日志。交付回执用于确认收到了哪个版本，性能是否改善要看基准测试结果。
4. **改进后续任务。** 可选的[递归自改进模块（RSI）][rsi]分析历史运行记录和实验室报告，定位失败原因，提出对能力胶囊或规划逻辑的修改。改动通过验证后才能用于后续任务。

**[能力胶囊（Capability Capsule，CC）][ccs]** 把一项工程方法及其操作权限、工具和验证规则封装在一起。一次构建可以同时调整计算、数据和运行时三个方面，例如[选择量化矩阵乘法内核][kernel]、[调整权重打包方式][pack]和[确定预填充批次大小][prefill]。

## 快速开始

在 Linux 上准备好 Git 和 Python 3.12。以下两个示例均无需 GPU、模型权重或 API 密钥。

**校验 Muse 示例的八节点任务图。** 这一步只使用 Python 标准库。

```bash
git clone --depth 1 --branch M2 https://github.com/Stellven/Inferece-Engine-SW-Factory.git
cd Inferece-Engine-SW-Factory
python3 scripts/factory/make_muse_2bit_demo_r8.py --check && echo "Muse contract OK"
```

脚本会检查[任务合同][contract]、输入文件的哈希值，以及[任务定义][task]和[执行计划][plan]是否与合同一致。校验成功后会显示 `Muse contract OK`，文件内容保持不变。打开执行计划即可查看从固定输入（`pin_inputs`）到交付实验室（`deliver_to_lab`）的全部步骤。

**运行离线演示。** 在同一目录下执行以下命令，安装依赖时需要联网。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r deploy/factory/requirements.txt httpx==0.28.1 openai==2.32.0
python scripts/factory/demos.py --only muse,repair,delivery,pack-resend
```

预期看到四行 `PASS`。这组[演示][demos]会校验 Muse 合同、修复不合规的量化方案、在本地交付测试包，并模拟传输中断后的续传。演示使用预设响应和模拟数据，不执行真实模型推理。

如需另行运行[调度器冒烟测试][smoke]，还需要安装仓库内的 `jiuwenbox` 包和 `libseccomp`，并使用支持 Landlock 的 Linux 环境。

## DGX Spark 实测

在 2026 年 11 月 26 日的 [Muse Spark Open 816B-A42B 实验][muse]中，工厂为单台 NVIDIA DGX Spark（GB10）适配了 `llama.cpp`。它接入每个专家的独立缩放因子，校验混合 2-bit 权重包，并调整预填充批次，使 2,048 个输入 token 能在一个微批次内处理完毕。

| 指标 | NVFP4 基线 | 混合 2-bit 量化与预填充优化 |
| --- | ---: | ---: |
| 首 token 延迟（TTFT），输入 512 个 token | 201.6 秒 | **71.4 秒** |
| 首 token 延迟（TTFT），输入 2,048 个 token | 606.7 秒 | **85.7 秒** |
| 解码吞吐量 | 0.33 tokens/s | **1.59 tokens/s** |
| 请求总耗时，输入 2,048 个 token | 996.8 秒 | **105.2 秒** |

**如何解读结果。** 数据来自单机单次实验，服务已预热，每个请求生成 32 个 token。延迟由客户端计时，解码速度由服务端统计。实验沿用了 11 月 25 日的基线数据，并复用了此前的权重转换和量化记录。仓库提供了结果摘要，未包含原始运行日志。由于量化精度和预填充配置同时改变，无法单独归因，也无法据此判断模型质量是否保持不变。

另一项 [DeepSeek V4.1 Flash 专家缓存实验][deepseek]展示了延迟与启动成本之间的取舍。在 60 GiB 专家缓存预算下，研究团队用 2,048 个输入 token 做了 10 组配对测试。与原生缓存相比，预加载专家使首 token 延迟缩短了 **92.07 秒**（配对差值的中位数），但服务启动时间增加约 **88 秒**，解码速度没有明显提升。

## 在真实硬件上运行与参与贡献

- 先[配置引擎源码和模型文件][sources]，再[部署工厂和 Studio][deploy]，并[接入 Lab Agent][agent]。[Muse 示例说明][muse]列出了该实验所需的额外输入。
- 查阅[工厂架构][architecture]和[测试用例][tests]。提交性能相关的 [Pull Request][pulls] 时，请附上引擎版本、模型与量化方式、硬件、工作负载、对比基线和正确性检查结果。
- 底层 JiuwenSwarm 平台提供了[中文使用指南](docs/README.md)。AI4Research M1 的[架构说明](docs/architecture/README.md)和[部署手册](deploy/m1/OPERATIONS.md)也可单独查阅。

## 许可证

[Apache License 2.0](LICENSE) · [第三方开源软件声明](OPEN_SOURCE_SOFTWARE_NOTICE.md)

模型权重需另行提供。使用者应遵守相应的模型许可条款和适用法规，包括在适用情形下的《欧盟人工智能法案》。

[source]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2/jiuwenswarm/factory
[m2]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2
[intent]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/intent_compiler.py
[ontology]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/system-ontology/README.md
[planner]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/PLANNER.md
[nodes]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/NODE-CONTRACTS.md
[checks]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/NODE-CHECKS.md
[lab]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/LAB-MANAGER.md
[rsi]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/packages/software-factory-rsi/README.md
[ccs]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2/jiuwenswarm/factory/ccs
[kernel]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/ccs/quantized_matmul_kernel/GUIDE.md
[pack]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/ccs/weight_pack_compiler/METHOD.md
[prefill]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/ccs/prefill_batch_sizing/METHOD.md
[contract]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/contracts/muse-2bit-demo-r8-rev9.json
[task]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/tasks/muse-2bit-demo-r8.json
[plan]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/jiuwenswarm/factory/tasks/muse-2bit-demo-r8.plan.json
[demos]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/DEMOS.md
[smoke]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/scripts/factory/smoke_scheduler.py
[muse]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/167e1a25eb135dfb53bd54e7bae3ef24fe085067/docs/architecture/factory/EXAMPLE-MUSE-2BIT.md
[deepseek]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/167e1a25eb135dfb53bd54e7bae3ef24fe085067/ops/spark/demo-20261120/README.md
[sources]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/REPOS.md
[deploy]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/deploy/factory/README.md
[agent]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/deploy/lab_agent/README.md
[architecture]: https://github.com/Stellven/Inferece-Engine-SW-Factory/blob/M2/docs/architecture/factory/README.md
[tests]: https://github.com/Stellven/Inferece-Engine-SW-Factory/tree/M2/tests/factory
[pulls]: https://github.com/Stellven/Inferece-Engine-SW-Factory/pulls
