# Coral Nexus 仓库工作约定

## 先确定要交付什么

- 按用户指定范围工作。问答或只读评审以证据和结论为交付，不启动仿真、不改文件。只要设计时，用中文写计划，说明需求、不变量、取舍和验收办法；设计确认不等于授权实施。
- 已授权的局部修改可直接查证、实施、运行相关本地检查、修复本次引入的问题并复验，不逐步请示。重大架构取舍、公共接口、冻结合同、验收标准或资源预算变化，先说明影响和推荐方案并取得授权。遇阻时推进不依赖该决定的工作。
- 接续任务卡时，读取对应设计、台账和最近有效收据，核对当前工作区，从未完成处继续。遵循卡片依赖、暂停和复审条件；需要独立评审时不可自签。完成后在原记录更新状态、验证证据、阻塞项和下一步。不要把一次性进度写回本文件。
- 保留他人正在进行的修改、暂存区和历史证据。未获授权不提交、不推送、不删除或重置现有工作。需持久终端时用 `shpool`。只并行处理相互独立的工作，测试和取证期间不改其输入。

## 按任务找依据

- **运行时、编译器和 IR**：查 [Validator 手册](pipeline_validator/README.md)、[IR 合同](pipeline_validator/IR_SPEC.md)或[模型边界](pipeline_validator/Limitation.md)。当前行为以 `pipeline_validator/` 源码为准，其次是对应测试、配置及文档，再看架构主规格和提案。目标需求与实现有差距时分别说明，不能用实现改写需求。
- **实例与生成器**：从[实例矩阵](examples/README.md)定位 workload、生成器和运行参数。Python 模型为 1 Group × 4 Tile；模拟周期不是芯片时序，不能代替 RTL 数值证据。
- **芯片设计**：以 [ELENOR 主规格](design/ELENOR_Architecture_Design_v1.md) 为集成入口。修改 ABI 或 descriptor 时核对[跨文档评审](review/ELENOR_Document_Review.md)。设计正文用中文，保留英文术语；模块规格沿用定位、职责、微架构、接口、数据与时序、配置与性能、实现、验证、风险九节。结构图用 `text` 围栏的 ASCII 或已有渲染图，不用 Mermaid。草案标 `v0`，列清 ownership 和 `patch_mask`；未定值写“由后续规格冻结”“由 SRAM profile 冻结”或“由 PPA exploration 冻结”，不猜编码。
- **Coral Nexus**：环境与离线依赖见[维护手册](hardware/coral_nexus/MAINTENANCE.md)，C 系列卡看 [execution](design/coral_nexus_tile/execution/)，CU 卡看[任务表](design/coral_nexus_compute_utilization/tasks.md)和[验证手册](design/coral_nexus_compute_utilization/quickstart.md)。C2 指两个 Context，N 指 VME 数；都不代表多 Tile RTL。

## 验证与交付

命令从仓库根运行。Python 使用 [elenor-validator](pipeline_validator/environment.yml)（Python 3.11）。遵循 [ruff.toml](ruff.toml)：两空格、108 列、双引号、导入排序、`from __future__ import annotations`；通过 mypy，不靠屏蔽告警过门。

- Python 实现：新增功能前先查找并复用仓库已有的函数或工具；多处重复的逻辑提取为共享函数，各调用方统一使用。
- Python 行为改动：`conda run -n elenor-validator python -m pytest -q -n0 <相关测试文件>`，覆盖直接调用方和用户点名的边界。默认 pytest 使用 `-n auto`，共享 RTL 构建走注册套件。
- 运行实例：`bash examples/run.sh list`，再用 `bash examples/run.sh <case> --json`。改 MLIR 用 `conda run -n elenor-validator python scripts/format_mlir.py --check <文件>` 检查 100 列换行；改生成器需比较再生结果。
- 文档和静态检查：检查链接、示例参数、受影响的格式和类型。用 `conda run -n elenor-validator pre-commit run --files <变更文件>`，留意自动改写。只有进入仓库提交门时，先 `conda run -n elenor-validator pre-commit run -a`，再 `conda run -n elenor-validator python -m pytest pipeline_validator/tests/ -v`；共享工作区用仅含拟提交内容的隔离副本。卡片另有必过门时照常执行。
- 报告改了什么、实际检查及结果、未验证范围。评审逐项给严重度、位置、影响、反例或触发条件及通过标准。检查未运行、采集缺失、执行失败和验收通过是不同结论。

## 硬件与证据边界

- **凡涉及 RTL、硬件架构变更或硬件验证，遵循 LeanHardware 工作流**，读取 `skill://leanhardware` 和适用的 `.specify/memory/constitution.md` 条款。先冻结独立规格与假设，再导入实际生产 RTL（Chisel 先展开）。固定目标只有独立冷重放、来源和公理审计通过才可记 `PROVED`。不支持的时序标 `BLOCKED`，另做有限验证，不用仿真或 `lake build` 代签。不修改 `LeanHardware/`。
- `H=hardware/coral_nexus`，`CN="$H/scripts/cn.sh"`；[commands.yaml](hardware/coral_nexus/scripts/commands.yaml) 是唯一注册表。用锁定镜像、调用者 UID/GID、只读仓库和离线依赖，不挂 Docker socket、不启用特权。改动上游须走编号补丁、`patches/series` 和 `patches/file_owners.yaml`，不直接改或格式化 `upstream/`。保护源码锁、种子、工具链及 [字节固定件](.prettierignore)，从生成器更新，不手改生成文件。
- 在 `out/coral_nexus/<卡号>/<新 attempt>/` 留证，原始件与派生件分开。按变更执行 `"$CN" sources verify`、`"$CN" unit --suite <注册套件> --config "$H/configs/cs1_c2.yaml" --out <新目录>` 或卡片指定的目标和 gate。普通 G1 与 `G1 --scope cu` 不互代。`out/` 不是归档；交付归档需在空目录、断网只读环境复判并验证缺件拒绝。
- RTL cosim 绑定当前物化树、库、配置、实际包与输入；双 Context matmul 见[可复跑命令](design/coral_nexus_compute_utilization/quickstart.md#L5-L36)。保留报告、退休流、输出、按 owner 分账的 flags 和闭包，附实际 ELF 反汇编、文本时间线与 Perfetto。DUT 上升沿和 Group cycles 分列；无独立 oracle 不签数值，超时不算受控拒绝。

## Code Review Rules

- `compile_program → CompiledProgram → load_program → LoadedProgram → Simulator.run` 是执行边界。指出运行时偷偷重编译、修复依赖、跳过实际 binding 或只校验摘要的改动。
- 能力属于库，授权属于同一 Task 与槽。需要 VME 的入口和 mover 必须等同槽有效策略与范围表；缺表等待不能写成成功或受控 fault。未分类的裸 setup 不等于可信 VME 请求。
- 关闭 L1 发射门只挡新访问，已发首个 bank compound 的向量访问必须排空。用 `tb_vec_dbus_bridge.sv` 的 V9/V10 区分取消与排空；审查旧代回包、重复归还和提前发布。
- 指出把资源持有、busy、发射或退休窗口当作真实并行的结论。共同拍要在同一运行中按实例、owner 和代次回查实际握手；不得跨版本、跨运行拼接证据或隐去退化。

## development rules

- 需要清楚的可复现的实现方式和验证方法，确保其他开发者能够根据设计文档复现整个实现过程。并且需要详细说明每个组件的接口、数据流以及控制流，确保实现的可维护性和可扩展性。
- 搭建环境的时候最好使用 docker 的方式，或者是 dev container 的方式，确保开发环境的一致性和可复现性以及易用性
- 不要修改系统文件和和非相关文件，不要使用 apt install 这类命令安装依赖，尽量通过 docker 或 dev container 的方式管理开发环境。
- 尽量复用已有的代码和工具，避免重复造轮子。
- 当前项目是不能够使用超过300个GB的存储空间。
- 在需要我做决策的话，请你将前后文说明白，我是一个初学者，看不懂太复杂的东西，尽量利用当前项目简单的概念和理念来，简单的完整的快速的让我明白当前的决策是什么
