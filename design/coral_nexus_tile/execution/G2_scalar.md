# CN-G2 标量执行阶段执行指南（C021–C041）

本页把 CN-G2 的标量执行工作拆成 21 张 commit 卡。公共规则与 shell 变量见[执行总指南](../execution_guide.md)；每卡使用新的 `EVIDENCE` 目录。所有 `cn` 命令均在其 producer commit 交付后才可调用。文末记录相对包计划的执行顺序澄清，不改变已批准架构范围。

阶段总原则：

- 完整 CS1 = 4 真实 RTL Tile + Python Group/L2/HBM；CN-G2 只要求 oneTile（`--rtl-tile-mask 0x1`）标量闭环，不等全 CS1。
- 现有 Python validator 行为保持的切分（如 C022 TilePort 接缝）与真实 cutover（producer 与 consumer 同 commit 迁移）分开；任何接口切换 commit 必须迁移全部 caller，不留双轨。
- 独立 RTL module 可在模块 tb 上真实验证（unit 证据）；`cn build`/`cn cosim` 的完整真实 Tile target 自 C040 才可运行；stub（`cn_protocol_stub.sv`/`libcn_cosim_stub.so`）仅限 unit，永不作 CS1/final top 证据。
- 证据交接约定：每个 `cn` run 的 `--out` 目录产 **run 级 `manifest.json`**；多 run 汇总为 `cs1_manifest.json`（aggregate）；gate 从自身 `out/inputs.json` **显式**读前置 run 的路径+hash+检查类型——先从前置 run 的 `manifest.json` 取 receipt 填入 `inputs.json`，不接受"指向任意 manifest"式引用。

<a id="c021"></a>

## C021 — 独立 scalar ISA 参考驱动与 bit oracle 基础

- **任务**：W7-02（子步 W7-02a/02b/02c/02d/02e 中标量相关部分）
- **前置**：C020
- **建议 commit**：`feat(coral-verify): independent scalar ISA reference driver and bitwise oracle core`
- **输入/先读**：`../implementation/W7_Verification_Trace_Plan.md` §7（W7-02 全节）；C020 的 `PROTOCOL_FREEZE.json` 联合封印 hash（`cn_protocol_v1.yaml`/`csr_name_map.yaml`/W3-01 数值合同文本 hash）；W0-01 锁定的 `riscv-isa-sim@93a10ae6` tarball（sha256 `064f4c1f…`，C001 物化）。
- **修改边界**：H=`hardware/coral_nexus`。新增 `H/verification/oracle/spike_ref_driver.py`（**固定 pin Spike 为主 scalar ISA 参考**：`LoadProgram/Step/IsHalted/Read*/Write*` API，只执行上游 ISA 语义）、`bitwise_scalar.py`（**窄集补充，不重造整 RV32IMF**：仅 Spike 无法独立给出或需 delta 级信息的语义——fflags/vxsat delta、frm 舍入、CSR 读写期望值；纯整数位运算，禁 numpy 浮点、禁读 Zvt RTL）、`oracle_main.py`、`nexus_extend.py`（scalar CSR/helper 适配，不假称上游支持；向量/数值参考扩展由各消费卡补）、`oracle_capability.json`/`coverage_matrix.json` 生成、`selftest/` 固定向量、`known_oracle_deviation.md`。BF16/ROD/mt bit oracle 归 C047（G3），本卡对这些类登记 `NONE→BLOCKED(归 C047)`，CN-G2 不等待。注册 `cn unit --suite w7` 的 oracle 自测 case（runner 由 C019 提供）。
- **实现步骤**：
  1. `spike_ref_driver.py`：加载 ELF→逐条 Step→读寄存器/内存快照，产出 per-lane retire 参考；`bitwise_scalar.py` 只补 delta/CSR 语义；能力探针逐指令分类 `oracle_kind∈{ISA_REF,BIT_ORACLE,BOTH,NONE}`，Nexus 私有面直接 NONE 并走 `nexus_extend.py` 扩展（非 TODO）。
  2. 用独立可手算的 scalar ELF 验证整数/浮点边界、分支、访存与陷阱；从固定 Spike 接口取得实际参考结果，再按 C010 退休记录格式归一化。私有 helper 的完成/事件输入是显式环境输入，不从 DUT 的目的寄存器值反推参考输出。
  3. 生成门：`oracle_capability.json`/`coverage_matrix.json` 生成；**判据＝逐条实际已覆盖指令产出期望输出 bits**（寄存器/内存/flags 终态逐位比对），不以"向量数≥3"或"非空"作通过；`oracle_main.py` 暴露 `oracle.check(t_id, run_dir) -> verdict` 供 C4 checker 与 C041 消费。负例：G2 mandatory 行 NONE→`BLOCKED(oracle 证据不足)` 条目；BF16/VME 类 BLOCKED 注明 `归 C047`、不计入 G2 阻塞。
- **验证**：runner 与 suite 注册由 C019 提供，oracle case 本卡添加：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w7 --config "$C2" --out "$EVIDENCE/unit"
  ```

  断言固定自测的寄存器、内存和 flags 位模式均与独立预期一致；翻转结果或破坏一条舍入/异常规则必须定位具体不等位，不能以向量条数或文件非空代替判据。

- **通过/交接**：`oracle_capability.json` 标量域逐条非空且每条附已覆盖指令的输出 bits 证据、BF16/VME 类逐条 `BLOCKED(归 C047)`、生成物 hash 稳定；一项负例如上。消费者：C038（scalar kernel helper 适配）、C041（C1/C2 逐条 retire 对拍）、C047（BF16/ROD/mt/VME bit oracle 扩展，G3）。W7-02 本卡只覆盖标量子集，DONE 需后续 commit 齐全。

<a id="c022"></a>

## C022 — Python TilePort 无行为改变接缝

- **任务**：W1-02（TilePort/PythonTileBackend 与 tile_group 拆分）
- **前置**：C020
- **建议 commit**：`refactor(coral-cosim): introduce TilePort seam with byte-identical Python behavior`
- **输入/先读**：`../implementation/W1_Boundary_Cosimulation_Plan.md` §8（W1-02 全节，含 §8.2 拆分表与行号锚点）；C017 生成的 `pipeline_validator/cosim/wire.py`；C020 封印 hash。
- **修改边界**：V=`pipeline_validator`（新 `cosim/tile_port.py`、`python_backend.py`——**仅完整 Python 侧 TilePort Protocol 与 PythonTileBackend**；`rtl_backend` 本卡不创建，真实 RTL adapter 归 C025（stub 驱动）与 C040（真 top），不对外提供空 API/占位通道；`memory/program/event/caps/reset_phase` 服务文件留 C023/C024）；共享接线 `simulator.py`/`tile_group.py`/`device.py`/`runtime/group_port.py`/`cli.py`（W1 唯一集成点，按 §8.2 表拆分：`__init__` 工厂按 `backend_kind`、`_step_tiles` 拆 `_step_python_tiles` 等）。H 侧无改动。
- **实现步骤**：
  1. 完整实现 `TilePort` 与 `PythonTileBackend`；`send()` 不推进模拟，`step(cycle)` 每 Tick 只推进一次。切分不能引入额外排队周期；保留既有父控制阶段与 Tile 推进的相对次序。跨界仅接受声明的值类型，不传运行对象。
  2. 按 §8.2 表切分 `tile_group.py` 各函数（`_step_task_admission` 移交协调器这一步**留给 C035**，本卡仅引入 `backend_kind` 分派与 `_step_python_tiles` 保语义等价）；逐 tick 断言通道 credit 守恒。
  3. 改造前后各跑 pytest 全集与四个既有 runner：`l2-admission-wait`、`transformer-prefill-attention`、`transformer-prefill-attention-baseline`、`profile-reconfiguration`。保留各 runner 的配置/fidelity，登记 cycles、逐 Tile PMU、credit 与 trace 偏序到 `H/protocol/baseline_python.json`；输出实物在本卡证据目录。旧 launch/Context generation 的 TASK_PLAN 必须拒绝且无副作用，不能拿指令 op_seq 代替 launch 身份。
- **验证**（当前可执行，不依赖任何新 cn 命令；参数按 `pipeline_validator/cli.py` 实际支持项）：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/ -q
  conda run -n elenor-validator python -m pipeline_validator \
    --ir-file examples/scenarios/l2_admission_wait.mlir \
    --hw-config examples/configs/profile_l2_256k.yaml \
    --hw-override num_dma_channels=2 --hw-override hbm_fixed_latency_cycles=10 \
    --context-mode 2 --device-context-mode 2 \
    --input-binding A_IN=0x100000:131072:rw --input-binding A_OUT=0x200000:131072:rw \
    --input-binding B_IN=0x300000:131072:rw \
    --sim-override fidelity=full_memory --memory-trace \
    --compiled-output "$EVIDENCE/a.json" --trace-json "$EVIDENCE/t.json" \
    --json --report "$EVIDENCE/r.json"
  for scenario in transformer-prefill-attention transformer-prefill-attention-baseline profile-reconfiguration; do
    bash examples/run.sh "$scenario" --trace-json "$EVIDENCE/$scenario.trace.json" \
      --json --report "$EVIDENCE/$scenario.report.json"
  done
  ```

  四个场景前后输入、配置和 fidelity 必须相同；按稳定身份比较 trace 偏序，不比较含路径/时间戳的整个文件摘要。保留原样例 timing-only 与 full_memory 的证据边界，不宣称这些模型执行了数值 kernel。

- **通过/交接**：pytest 通过、四场景的定义字段逐项相等；旧 generation 请求无副作用，发送不推进且每 Tick 不双推进。消费者 C023/C024/C035/C040；W1-02 的关闭以总指南 §8 为准。
- **冲突上报**：旧 W1 计划把 `_step_task_admission` 移交也写在 W1-02；本指南按共享表移至 C035（准入协调器真实现），避免接口破坏分两 commit。

<a id="c023"></a>

## C023 — 真实 Tile 外部内存腿服务分离

- **任务**：W4-02（外段腿部分）
- **前置**：C022
- **建议 commit**：`feat(coral-mem): external memory leg service split from TransferManager`
- **输入/先读**：`../implementation/W4_Memory_Subsystem_Plan.md` §5.2（W4-02）、§4.2 表（L1 腿切除）；`../implementation/W1_Boundary_Cosimulation_Plan.md` §8.2 `memory_service.py` 行；C022 的 TilePort 端口。
- **修改边界**：V（新 `cosim/memory_service.py` 与真实 API 的字节验证 `tests/test_w1_memory_service.py`；拆分 `memory/transfer.py` 外部腿并原子迁移调用方）。W4 提供外部传输实现，W1 是本跨包 commit 的 Python 接缝集成 owner。只分离 Tile 外部腿；L1 执行仍只在对应后端，RTL bank/cache/MSHR 在 C029/C030。
- **实现步骤**：
  1. `memory_service.py`：MEM_REQ（L2 地址/范围/权限）→ 合同校验（C013 语义）→ TransferManager/ByteStore 真实读写 → MEM_RSP 带 write visibility scope → MEM_TERMINAL_ACK 归还终态引用。
  2. `transfer.py` 外部腿按 §4.2 表拆出服务边界；纯 Python 路径回归不破（C022 基线仍 equality）。
  3. 负例闭环：伪造已释放 view 的 txn_id→拒绝且账本不变；伪造 credit 归还→守恒断言失败。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/ -q                                  # 回归基线保持
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/test_w1_memory_service.py -q        # 本卡新建：真实 bytes/终态/credit 断言
  ```

  新建测试断言输入 bytes 与 oracle 相等、`unclosed_l2_objects()` 清零；负例（伪造已释放 view txn_id、伪造 credit 归还）在新建测试内注入并先 RED 后 GREEN。

- **通过/交接**：外腿事务逐条终态、终态引用账本清零、基线 equality 保持；消费者：C024（program/event 服务同层）、C031（LSU 外部腿桥）、C032（MFE 外侧路径）。

<a id="c024"></a>

## C024 — MEMORY/PROGRAM/EVENT 与 Stream 外侧服务

- **任务**：W1-02（外侧服务 completion）
- **前置**：C023
- **建议 commit**：`feat(coral-cosim): program/event/stream outer services on TilePort`
- **输入/先读**：`../implementation/W1_Boundary_Cosimulation_Plan.md` §8.2（program_service/event_service/caps/reset_phase/stream 逻辑子队列）；C017 生成 `wire.py`；C015 事件合同。
- **修改边界**：V（新 `cosim/{program_service,event_service,caps,reset_phase}.py` 与 `tests/test_w1_services.py`）。PROGRAM 服务提供真实 image 字节、消费 Tile 安装 ACK，不伪造安装完成；事件服务连接 Group 表与 PHASE_SIGNAL 聚合。权限取符合 C014 schema 的不可变已校验元数据，正式 sealed Loader 在 C037 原子接入，不先实现假 Loader。STREAM 使用 MEMORY 的独立逻辑子队列；EVENT_RETIRE 广播的 producer/callers 同卡迁移。
- **实现步骤**：
  1. 四个服务文件落地并注册到 TilePort 入站分发（`_service_rtl_inbound`）；每个服务消息逐字段走 `wire.py`，禁裸 dict。
  2. PHASE_SIGNAL 聚合/duplicate/stale 保留 `_on_phase_signal` 现语义（duplicate→协议故障计数恰 +1）；Stream 子队列与 MEMORY 主队列背压独立。
  3. 负例：未授权 POST_EVENT→拒绝+计数；重复 PHASE_SIGNAL→`tile_signal_duplicate` +1（复用现测试口径）。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/ -q                          # 回归基线保持
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/test_w1_services.py -q       # 本卡新建
  ```

  新建测试直接驱动四个服务的真实 API：PHASE_SIGNAL 聚合恰一次、重复→协议故障计数恰 +1（断言本卡服务计数器/事件表状态）、Stream 子队列背压独立、未授权 POST_EVENT 拒绝——不依赖既有测试文件名/用例名。

- **通过/交接**：服务级消息 round-trip、事件表终态、Stream 背压独立可观测；负例如上。消费者：C025（五相位驱动消费服务）、C035（admission/retirement 协调器）、C039（program_service 真实驻留接入）。W1-02 的 DONE 以总计划 master §8 更晚消费者门为准，此处不提前宣告闭合。

<a id="c025"></a>

## C025 — 八函数 C ABI 与五相位单元驱动

- **任务**：W1-03
- **前置**：C024
- **建议 commit**：`feat(coral-sim): cn_abi eight-entry C ABI with stub-backed five-phase unit driver`
- **输入/先读**：`../implementation/W1_Boundary_Cosimulation_Plan.md` §9（W1-03 全节，`cn_abi.h` 最终权威命名：bp_abi_info/bp_begin/bp_layout/bp_drive/bp_tick/bp_collect/bp_status/bp_destroy；bp_end/FREEZE_INDEX/cn_wire.h 命名作废）；C017 的 `H/protocol/generated/{cn_messages.h,cn_offsets.svh,cn_layout.json}`；C002 容器 Verilator 工具链。
- **修改边界**：H（`sim/cabi/{cn_abi.h,cn_abi.cc,BUILD.bazel}` 与 `sim/unit/cn_protocol_stub.sv`）；产物 `libcn_cosim_stub.so` 只用于单元端点，正式 `.so` 到 C040 才链接真实 Tile。V（`cosim/abi.py`、单元用 `rtl_backend.py`、`tests/test_cn_abi_phase.py`/`test_cn_abi_crash.py`）。固定容量缓冲预分配，steady-state 每 Tick 无可避免分配/整容量复制；不引入回调、CMake 或别名 ABI。
- **实现步骤**：
  1. 按 C020 合同实现八函数的参数、长度、生命周期和错误映射；`bp_drive` 独立执行 P0，`bp_tick` 只执行 P1–P3，`bp_collect` 在 P3 后/P4 前。布局只读查询不能改变功能状态；init 输入生命周期和复制范围按 ABI 固定，不能擅自增加“查询一次后禁止再查”的限制。
  2. `cn_abi.cc` 封装 stub top：P1 唯一握手判定点、每 tick 恰一上升沿、P3 只提交 P1 接受集；staged 输出仅下 tick 候选。
  3. Python 五相位驱动接 `rtl_backend`（stub 模式）：正例随机 ready 拉低（固定 seed）断言 payload 稳定/接受集恰一次/credit 守恒；负例：漏 bp_drive 调 bp_tick→`CN_ERR_STATE`、双 collect→`CN_ERR_STATE`、collect 缓冲不足→`CN_ERR_RANGE` 不截断、可捕获 fatal→`CN_ERR_FATAL_DUT`+落盘 INCOMPLETE、stub `abort()` 真 crash→外层以无 `run_end.json` 判 INCOMPLETE。
- **验证**（stub 单元；runner 由 C019 提供，本卡注册 w1 case）：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w1 --config "$C2" --out "$EVIDENCE/unit"
  ```

  断言 stub ABI hash 与 `bp_abi_info()` 匹配、每 tick `posedge_count` 恰 +1；负例五条全命中。

- **通过/交接**：正负例全 PASS + crash 注入 INCOMPLETE 证据文件落盘；消费者：C035（admission 经真 ABI stub 对拍）、C039（PROGRAM 通道）、C040（真 top 替换 stub）。stub 永不进 CS1 判定（`backend_kind=stub` 标记，任何 CS1 场景引用 stub 报告即 FAIL）。

<a id="c026"></a>

## C026 — Context RF/ROB 与全路径返回身份

- **任务**：W2-02
- **前置**：C020
- **建议 commit**：`feat(coral-scalar): per-context RF/CSR/ROB with OwnerTag return identity`
- **输入/先读**：`../implementation/W2_Context_UCE_Plan.md` §6（W2-02 全节，含上游锚点 L28/L467-483/L493-495/L587-589）；C017 的 `csr_name_map.yaml`、C010 实际产物 `rob_tag.yaml`/`ctx_ctrl.yaml`/`retire_record`/`oracle_requirements`/`perctx_issue`（无 banked_rf.yaml；region 语义取 C012 `w3_vme_decl_abi_v1.json`）；SRC=out 物化上游源码（patch 最终提交，不改 submodule）。
- **修改边界**：H（**W2 为本切换集成 owner，同 commit 迁移全部实际返回 producer 与 consumer**：patch `H/patches/w2/0201-core-ctx-ports.patch`（Core/SCore/Parameters per-Context 端口，caller 全迁移、编译闭合）、`0202-rob-owner-tag.patch`、`0203-rf-banks.patch`、`0204-csr-ctx-bank.patch`，以及 W4 侧 LSU `storeComplete` **接口 patch**（仅 bundle 字段扩展+握手；Lsu 多在途内部实现归 C031）；新 `H/rtl/scalar/{UopTag,BankedRf,CtxCsr,RetirementPartitionBank}.scala`；spec ×3）。匹配键：store/fault/scalar-float 长延迟写回（MLU/DVU/FloatCore 写回调携带 owner 字段）用 `(ctx_key, owner_op_seq)`，**vector/VME 写回按 C010 合同用 `(ctx_key, rob_tag)`**；FaultManager fault 匹配同 commit 迁移。不留悬空新 port；上游未改路径行为原样保留；per-Context flags ordered 路径在 C027 完整接（本卡 CtxCsr 不引入 flags 直写临时变体）。
- **实现步骤**：
  1. patch 0201+LSU 接口 patch：暴露 per-Context 状态端口并在同一 commit 接通 SCore/LSU/FaultManager 全部 caller（无悬空 port）；`UopTag` 定义 `OwnerTag(ctx_key, owner_op_seq)`/`RobTag(ctx_bits, rob_tag+slot_generation)`（`contextCount==1` 显式 specialization 不生成 0-width）。
  2. patch 0202：替换 RetirementBuffer 四处匹配键——store/fault/scalar-float 写回 `(ctx_key, owner_op_seq)`、vector/VME 写回 `(ctx_key, rob_tag)`；flush 只清选中 Context 分区（RET-06）；保留上游断言与 `CircularBufferMulti` 结构。
  3. `BankedRf`（per-Context Regfile/FRegfile/scoreboard，写回按 ctx_key 派发）、`CtxCsr`（trap CSR per-Context，接口按 C010 `ctx_ctrl`）、`RetirementPartitionBank`（full 模式分区 demux，共享输入按 OwnerTag demux）。
  4. spec ×3（同 PC 双 Context store 并发、owner tie 常量负例、换代拒收旧 delta，先 RED 后 GREEN）+ **集成级证据**：patch 后 Core 级编译闭合/ChiselSim 冒烟证明真实 producer 携带 tag 传播，不以模块 tb 喂 tag 代替。
- **验证**（runner C019 提供，本卡注册 w2 case；模块级 ChiselSim tb 属 unit 证据）：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w2 --config "$C2" --out "$EVIDENCE/unit"
  cn sources verify
  ```

- **通过/交接**：spec+集成冒烟全 PASS（含负例先失败留证）、`sources verify` patch hash 入 manifest、无悬空 port；不跑 G2 gate。消费者：C027/C028（消费 owner 键）、C031（LSU 多在途内部实现）、C040（顶层组装）。

**2026-11-13 静态验收复核（未重跑 C026）**：用户确认现有测试通过；但当前
`test_w2_c026.py` 及三个 Scala spec 尚不足以证明本卡“全路径返回身份”全部完成：
Core 冒烟仅执行 ALU/MLU/store，未执行 DVU、FloatCore、load 返回及 FaultManager
生产链；FPR 用例虽名为 stale-generation rejection，正文未注入旧代写回；
mutation 判定仅检查非零退出码，未区分行为断言失败与构建/工具失败。因此本卡的
**已有覆盖有效，但完整功能验收证据仍有缺口**，不能把 pytest 绿灯等同于整卡完成。
ROB 同 PC 双 Context store、错误 op_seq、独立退休、局部 fault flush、slot ABA，
以及 GPR/CSR 换代隔离已有行为断言；本轮继续 C027，不据此改写 C026 已通过的结果。

<a id="c027"></a>

## C027 — 架构配置提交与 ordered flags

- **任务**：W2-04
- **前置**：C026
- **建议 commit**：`feat(coral-scalar): retire-point config commit and ordered fflags delta merge`
- **输入/先读**：`../implementation/W2_Context_UCE_Plan.md` §8（W2-04：0401 ordered-flags / 0402 csr-interlock / 0403 core-clock-gating / 0404 context-lifecycle、`Context.scala` FSM）；C026 产物。
- **修改边界**：H（`patches/w2/0401..0404`、`rtl/scalar/`、六个 `W2_04_*_spec.scala`）；原生返回接线按 W3 文件所有权落 `patches/w3/0402..0404`，覆盖 RVV/VME flags、配置 snapshot 与完整 parent identity，不改变张量算术算法。私有细节落 `rtl/scalar/doc/ctx_owner_cancel_impl.yaml`；**C020 一次封印后不向 PROTOCOL_FREEZE 追加任何 hash**。本卡完成配置/flags、Context FSM/park/cancel 与 CoreAxi/CoreTlul `gate_ctl` 端口暴露；完整 oneTile 顶层组装仍按原分工归 C040，gate-control 算法归 W6/G4。
- **实现步骤**：
  1. patch 0401：每 ROB 条目 5 bit fflags delta+1 bit vxsat delta，retire 拍合并（`fflags_arch |= entry.fdelta`），早完成 delta 驻留不丢；`csrw fflags/fcsr/vxsat` 替代动作同样在自身 retire 拍生效。
  2. patch 0402：同 Context "无在途 flags delta / `vset/mset` 未 retire" gate；架构配置（vset*/mset*/frm/vtype/vl/mtype）本 Context retire-point commit，dispatch 拍 snapshot 供 younger；管理类 CSR 单独 dispatch 拍（per-CSR 分类清单入 patch）；删除跨 Context `rvvIdle` 判据。
  3. `Context.scala` FSM（`FREE→HELD→ACCEPTED/INIT→READY→WAIT_*(子状态)→DONE/FAULT`）+ `ctx_generation` 旧代拒收；patch 0403/0404 park 拆分与 cancel 隔离（cancel 只作用本 Context，B 的 scoreboard/ROB 位图逐 bit 不变）。
  4. spec：`older FP→csrw fflags 0→younger FP` 终值恰为 younger delta（逐条 delta 落日志）；槽位复用旧 owner 注入全拒收+计数。
  5. 原生配置返回携带字段 mask，零值仍是有效写入；早到 GPR 写回不能因配置未到而丢失。原生身份使用含 Context generation、op_seq、slot generation 的私有完整键，不凭共享标量 slot 推断 owner；VME 每个 PE block 独立携带异常键，不能跨指令 OR 混合。
- **验证**（独立 C027 入口不重跑 C026；`cn unit --suite w2` 是包含两卡的全量入口）：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  mkdir -p "$EVIDENCE"
  conda run --no-capture-output -n elenor-validator python -m pytest \
    hardware/coral_nexus/verification/unit/w2/test_w2_c027.py \
    -n0 -v --basetemp="$EVIDENCE/pytest"
  cn sources verify
  ```

- **通过/交接**：六个 Scala spec、三个原生 SV tb 与 CoreAxi elaboration 全 PASS；四个 mutant 必须为实际行为断言失败，构建失败不算检出；cancel 下的完整退休记录与 C021 pinned Spike 独立单跑逐条对拍。私有元数据落盘且未改任何已冻结合同；SCH-03 由本卡仲裁 tb 按 C019 Context 数证明 N 个 accepted eligible 机会内服务，不等待 C030，也不把它声称为内存延迟界。消费者：C028（park/ready）、C040（顶层）、G4 C059/C060（gate_ctl 算法）。

**本轮执行结果：C027 完成。**

- 全量基线（attempt-045）：独立入口 `test_w2_c027.py` **3 passed**；六个 Scala spec 共 **38 个行为用例**、三个原生 SV tb、CoreAxi elaboration 全通过。四个 mutant 均由真实行为断言检出，不以构建失败充数。
- 真 Core 验证覆盖 FloatCore ordered flags／动态舍入、RVV 配置提交／VXSAT／浮点 flags；独立 native 控制用例覆盖 fault 与 peer CSR 同拍、旧 generation 拒收和退休拍 VSTART 清零。cancel 场景的完整退休记录与 pinned Spike 独立执行逐条一致。
- 主证据：`out/coral_nexus/C027/attempt-045/pytest/c0270/evidence/`；含逐 target 日志、JUnit、native tb 日志、`result.json` 和 `cancel-oracle/comparison.json`。
- `sources verify`：`out/coral_nexus/C027/attempt-044/sources/sources_report.json` 为 PASS；upstream 保持 pristine，patch ownership 唯一。`PROTOCOL_FREEZE.json` 前后 SHA-256 均为 `1673ce7799832fdbe8aaa9139c74302fa2e19590eff0d55e093a8e334212707c`。
- 未重跑 C026，未运行 G2 gate；C026 的静态覆盖缺口仍按上节记录。原生资源仿真保留上游 warning，不将本结果称为 lint 零警告；策略见 `hardware/coral_nexus/MAINTENANCE.md`。
- 补充修复（attempt-046）：延迟 clear 只登记赢得本 Context VSTART 仲裁的请求，避免同拍 fault／CSR 更新胜出后仍被下一拍清零。定向 native 回归 **1 passed**，同时检查 `csr.vstart` 与 `configState.bits.vstart`，覆盖两类同拍更新、正常 clear、旧代拒收与复用；证据为 `out/coral_nexus/C027/attempt-046/vstart-priority.{log,xml}`。本次补充未重跑全量 C027 或 C026。

<a id="c028"></a>

## C028 — 定向取指、eligible RR 与前缀发射

- **任务**：W2-03
- **前置**：C027
- **建议 commit**：`feat(coral-scalar): directed per-context fetch, eligible RR and prefix issue`
- **输入/先读**：`../implementation/W2_Context_UCE_Plan.md` §7（W2-03 全节）；C026/C027 产物；`H/patches/reqs/w2-to-w4-ibus-port.md` 需求（物理端口仲裁归 C030）。
- **修改边界**：H（新 `H/rtl/scalar/Scheduler.scala`、`PerCtxFetchMux.scala`；SRC patch `0302-dispatch-ctx-mux.patch`、`0303-fetch-ctx-mux.patch`、`0304-bru-csr-phases.patch`；`rtl/scalar/doc/perctx_issue_impl.yaml`（本卡私有实现元数据，字段名与 C010 已封印的 `perctx_issue.yaml` 合同一致，不改旧合同）；spec `W2_03_{fetch_epoch,dispatch_prefix,core_issue}_spec.scala`；`H/patches/reqs/w2-to-w1-issue-phase.md`）。**本卡不依赖任何 VME RTL 实现**：Scheduler 头部预译码的分级 resource probe 中 region/VME 相关项仅消费 C012 冻结的 `w3_vme_decl_abi_v1.json` 投影（合同字段），不实例化 VME；VME 实装归 G3。
- **实现步骤**：
  1. `Scheduler.scala`：RR 选 Context（选中才 next）、每 bundle 4 lane 程序序连续前缀、park 只挡发射不清 RF/ROB、stall 原因计数（含新增 WAIT_REGION/WAIT_CSR/WAIT_FETCH）进 PMU manifest。
  2. patch 0302/0303/0304：DispatchV2 输入由选中 Context bank 提供；`PerCtxFetchMux` 的 per-Context reorder ledger 用 `(ContextKey, fetch_epoch, fetch_reqid)` 键，定向 flush、指令缓冲 bank 化，替换旧单流 fetch 路径。每 Context 在途上界取重开后 C019 已生成的 `constraints.fetch_outstanding_per_context`，不硬编码 2，也不等待 C030 再冻结。BRU 的请求拍 CSR 目标读取、执行拍中断读取和 fault 更新分别保留原 owner，避免通过组合 fault owner 反馈到调度。
  3. spec：迟到旧 epoch 响应拒收+信用归还+他 Context 缓冲不变；partial accept payload 稳定 ≥100 拍抖动；分支重定向拍后缀不发射；A 头长期停靠 B 连续服务、A 恢复 RR 从 A+1 继续。负例：旧 PC-only flush 复活、非前缀发射必须先 FAIL。
- **验证**（独立 C028 入口；`cn unit --suite w2` 会同时运行 C026/C027）：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  mkdir -p "$EVIDENCE"
  python3 hardware/coral_nexus/scripts/lib/gen_frontend_params.py --check
  conda run --no-capture-output -n elenor-validator python -m pytest \
    hardware/coral_nexus/verification/unit/w2/test_w2_c028.py \
    -n0 -v --basetemp="$EVIDENCE/pytest"
  cn sources verify --out "$EVIDENCE/sources"
  ```

- **通过/交接**：spec 全 PASS、`perctx_issue_impl.yaml` 私有元数据不改冻结合同；饥饿/有界性由本卡独立仲裁 tb 以 C019 容量约束证明（N eligible 机会数=k\*N+c），C030 只验证真实端口满足该界（失败→回修或重做 target，不回填旧 seal），本卡 PASS **不等待 C030**。消费者：C040（顶层取指接线）、C041（partial accept CS1 级注入）、G3 C042/C043（RVV 侧消费）。

**本轮执行结果：C028 完成。**

- 全量基线（attempt-010）：独立入口 `test_w2_c028.py` **2 passed**；取指 **15**、前缀发射 **8**、真实 Core／BRU-CSR **3** 个 Scala 行为用例全部通过，合计 **26**。两个 mutant 均为真实行为断言失败（Bazel exit 3 + failing JUnit），不以构建失败充数；CoreAxi elaboration 通过。
- 覆盖旧 epoch／generation、乱序与重复回包、信用守恒、同拍响应、1000 拍 A 延迟时 B 的服务、≥100 拍 partial-accept 抖动，以及真实 MLU／长延迟 DIV 依赖／LSU SW-LW／分支回环／Context RF 隔离。park 时未完成的取指仍阻止安全复用与关钟；未 accepted 的空槽只在自身义务已排空时计入 quiescence。
- BRU 读侧定向用例用不同 Context 的非零 MTVEC／MEPC 验证 ECALL、MRET、fault 与中断目标；请求拍目标读取与已寄存执行拍中断读取不互借，未靠延迟或屏蔽故障消除组合环。
- 主证据：`out/coral_nexus/C028/attempt-010/pytest/c0280/evidence/`，含逐 target 日志、JUnit、两个负例和 `result.json`。`sources verify` 证据：`out/coral_nexus/C028/attempt-009/sources/sources_report.json` 为 PASS，upstream pristine、patch ownership 唯一。
- 消费 C019 重开后的 `protocol_seq=3`；本卡验证前后 seal SHA-256 均为 `5cd30e2e080a6c3ea46e152e295560b100b0a13151e30c691a87f3815ef2ef46`。旧单流前端及其实现专属 specs 已移除，既有 W2 调用方已迁移到新 lifecycle／debug 角色。
- 未重跑 C026/C027，未运行 G2 gate；本结果不关闭 C030 的真实物理端口仲裁或 C040 的完整 Tile 顶层。C1 elaboration 仍有单元素 Vec 索引宽度提示，不将功能通过称为零警告 lint。
- 补充修复（attempt-011）：执行控制写 `mode/halt/fault/wfi` 按 `bruExecOwner` 路由，`mcause/mepc/mtval` 按 trap/fault payload owner 路由；两类旧代拒收分别归属，同一旧指令同时占两组时不重复计数。扩展后的 BRU 定向回归 **1 passed**：A 分别执行 WFI、MPAUSE、EBREAK、MRET，与 B 同拍 fault，检查两个 bank 的 WFI／halt／fault、MEPC／MCAUSE；MRET 还验证 A 从 Debug 返回 Machine、B 保持 Debug。证据：`out/coral_nexus/C028/attempt-011/bru-write-owners.{log,xml}`。本次补充未重跑全量 C028 或 C026/C027。
- 全量复验（attempt-012，含上述 BRU 写侧修复）：由 subagent 运行未过滤的独立入口，**2 passed in 288.85s**；取指 **15**、前缀发射 **8**、真实 Core／BRU-CSR **3**，合计 **26** 个 Scala 行为用例全部通过。两个 mutant 均以真实行为断言失败检出，CoreAxi elaboration 通过；seal SHA-256 不变。主证据：`out/coral_nexus/C028/attempt-012/pytest/c0280/evidence/`；本次 `gen_frontend_params.py --check` 与 `sources verify` 也通过，证据分别为同 attempt 的 `frontend-params.log` 与 `sources/sources_report.json`。未重跑 C026/C027 或 G2 gate。
- C035 重跑 W2 暴露了两处原测试夹具问题，未改 Core RTL。第一，C026/C027 以 `rfObserve=true` 固定读 x0，却通过 `dm.scalar_rs.idx` 请求其他 GPR；改为 DM 模式。C2 WFI 用例也明确让对端持有已接受、等待 `PROGRAM_READY` 的 Task，而非误把空槽当运行中的对端。第二，修正读口后 C026 的 Context 0 读出 x5=99：旧指令镜像在 A 和 B 之间只填 NOP。独立 Spike 从 A 启动，在 PC 偏移 `0x04` 写 x5=42，在 `0x44` 又写 x5=99，且单个 Context 就能产生两个预期 store。现于各自四条原指令后放置 WFI；要求每 Context 精确退休五条、Tile 排空，两笔 store 的地址和值均正确。原始失败与独立见证：`out/coral_nexus/C035/accept-B6QOqhkR/{w2/pytest.log,w2-observer/pytest.log,c026-isa-witness/result.json}`。
  修正后，注册入口 `cn unit --suite w2` 在同一 v4 封印下 **8 passed**、无跳过；C026 两个变异体 Bazel 退出码为 3，原程序为 0。最终证据：`out/coral_nexus/C035/accept-B6QOqhkR/{w2-programs/summary.json,w2-programs.xml}`。

<a id="c029"></a>

## C029 — L1 bank、Frame 与 hold/bind/retire

- **任务**：W4-02, W4-05（bank/Frame/arena/hold-retire 部分）
- **前置**：C020
- **建议 commit**：`feat(coral-mem): L1 banks, slot frames and hold-bind-retire arena ledger`
- **输入/先读**：`../implementation/W4_Memory_Subsystem_Plan.md` §5.2 步骤 1–3、§5.5 步骤 3（hold-retire）；`V/memory/l1_slot_frame.py:127-295`、`V/memory/arena.py:1424-1435` 基线；`V/memory/byte_store.py:75-84` 的 L1 allocation/generation/profile 独立有效性域；C013 合同 fragment hash。
- **修改边界**：H（新 `H/rtl/memory/{l1_bank,slot_frame,arena_ledger}.sv`（ledger 含 hold-retire 扩展）+ 各 tb；`scripts/lib/gen_memory_params.py` 将已封印 C013/C019 参数消费为私有 `rtl/memory/c029_params_pkg.sv`，不形成第二套容量权威；注册 `cn unit --suite w4` case；`V/tests/test_w4_hold_retire.py` 新增）。共享表把 W4-02 的 cache/MSHR/程序端口拆到 C030、外腿拆到 C023；本卡 = bank/Frame/ledger。
- **实现步骤**：
  1. `l1_bank.sv`：逐 bank busy/holder、`try_issue` 多 bank 同步占用/释放；SPM/cache 分区和保留容量取 C013/C019 生成参数。模型默认值是来源证据，不直接复制为新的 RTL 固定容量。
  2. `slot_frame.sv`：prepare/bind_view/bind/release/assert_slot_binding；"8 态×1 cycle"是 Python 模型估时参考，RTL 按实际检查/握手推进。Slot 容量只约束同时 live 的绑定，不约束整程序 buffer 数；PREPARE 流式验证 immutable layout，VIEW_BIND 消费对应的只读 layout lookup，允许不同 lifetime 复用 Slot/地址并改变 shape。tb 测量 latency，以实际 layout record 数与 C013/C019 bank/Slot 容量给出工作量界，输入背压单独计量。新绑定发布时范围必须无旧有效字节：reset 初态、此前 VIEW_FREE 的精确范围清理 ACK、以及 RETIRE 的整 Arena 清理 ACK 维持此不变量；不必清空 SRAM 字节，不得清掉 peer 范围的有效性。
  3. `arena_ledger.sv`：HOLD/COMMIT/COMPENSATE 迁移 + hold-retire 链（HOLD→COMMIT_FINAL→RETIRE_READY→RETIRE 授权→本地回收 view/Frame/Arena）；逐 bank `allocated+free==user_spm_per_bank`、`allocated=held+bound`。每 Context/bank 至多一个 reserve extent，空闲区由保留表的补集导出；分配 ID 由 ledger 单调产生，禁止重绑定产生 ABA。执行排空信号须匹配当前 Context generation；Frame shadow lookup 对外提供真实绑定，closing view 不再可查。Profile FSM 仍归 C058，本卡只消费选定的 sourced profile。
  4. tb：按已知 48 B indexed fixture 的地址/字节序列驱动 bank 端口，验证读回与竞争；此处只证明 bank，不声称尚未实现的 gather/scatter FSM 已执行。越界/越 reserved 下限/双 free、hold 期间重复预留均须拒绝。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  python3 hardware/coral_nexus/scripts/lib/gen_memory_params.py --check
  cn unit --suite w4 --config "$C2" --out "$EVIDENCE/unit"
  conda run -n elenor-validator python -m pytest \
    pipeline_validator/tests/test_memory_invariants.py -n0 -q \
    -k "double_release or stale_generation"
  ```

- **通过/交接**：tb 正负例 PASS（先 RED 后 GREEN）；消费者：C030（cache/MSHR 挂 bank 端口）、C035（准入 hold 消费 ledger）、C040（顶层）。

**本轮执行结果：C029 完成。**

- 实际命令入口 `cn unit --suite w4 --config cs1_c2.yaml`：**6 passed in 169.17s**，含完整 RTL 验收驱动及 5 个 Python 参考回归。`double_release or stale_generation` 定向回归另有 **2 passed，74 deselected**。
- `tb_l1_bank`、`tb_slot_frame`、`tb_arena_ledger` 在 C1/C2 下共 **6 次完整执行全 PASS**；**11 个 mutant** 均先编译成功、再由真实 RTL 行为断言检出，构建失败／超时不算检出。全套没有跳过用例，也没有运行 C026/C027/C028 或 G2 gate。
- bank 已验证全 bank 原子占用、无效请求不抢占仲裁、disjoint 进展、背压、实际 48 B 字节序列，以及同 txn ID 跨 lifetime 的旧 fin 拒收。bank 自己生成 holder generation；profile commit 与新请求／invalidation 不同拍接收；精确有效性清理逐 word 推进并等待当前 holder 排空。
- Frame 已验证整程序 buffer 数大于 live Slot 数、不同 lifetime 改变 shape 后复用 Slot、当前 live view 的 overlap 拒绝、真实 shadow lookup、Context/profile/Arena identity、空 Frame 和响应背压。准备时间按实际 record 数、bank 数与输入等待计量，不把模型 8 cycles 冒充 RTL 时序。
- ledger 驱动真实 Frame 和真实 bank：first-fit／capacity／fragmentation、HOLD 不超卖、授权后禁止补偿、引用未闭合拒绝 FREE、分配 ID 不发生 ABA、旧 generation 排空信号拒收、精确 tail 清理保留邻居有效字节、RETIRE 后回收 Arena／Frame，以及 completion 保留到精确 ACK 均通过。Python 只用既有参考对象，无第二套 L1 执行账本。
- 主证据：`out/coral_nexus/C029/attempt-006/unit/pytest/c0290/evidence/`（`result.json`、`source-sha256.json`、逐 case build/run 日志与 rc）；命令摘要为同 attempt 的 `unit/summary.json`；定向回归为 `memory-invariants/pytest.log`。`out/` 为 gitignored 运行证据，不等同归档。
- C013/C019 与 `protocol_seq=3` seal 未改；验证前后 SHA-256 均为 `5cd30e2e080a6c3ea46e152e295560b100b0a13151e30c691a87f3815ef2ef46`。C029 变更路径的 pre-commit hooks 通过（mypy 局部类型声明修正后通过）。不声明 cache/MSHR、Gather/Scatter FSM、运行期 Profile FSM 或完整 Tile top 已完成；消费者边界仍为 C030/C035/C040/C058。

<a id="c030"></a>

## C030 — L1 cache/MSHR 与程序物理端口

- **任务**：W4-02（cache/MSHR/程序端口部分）
- **前置**：C029, C028
- **建议 commit**：`feat(coral-mem): L1 cache, MSHR table and program physical port arbitration`
- **输入/先读**：W4 计划 §5.2/§4.4、`V/memory/mshr.py`/`cache.py`；C013/C019 的冻结端口/容量约束与 C028 实际取指接口。C028 已完成自身有界性验证，本卡把它接到真实物理端口后再验证，不存在回填前置 BLOCKED。
- **修改边界**：H（新 `H/rtl/memory/{mshr_table,cache,transfer_outbridge,l1_program_port}.sv`（含 `tile_program.sv` 安装/取指端口仲裁）+ tb；`V/tests/test_w4_mshr_cache.py`）。profile 12 步 FSM 本体归 G4 C058；本卡 cache 的 `reconfigure`/`begin_maintenance` 语义就位供其消费。
- **实现步骤**：
  1. `mshr_table.sv`：token 分配/合并/cancel、fill 缓冲及 validity、profile generation 分域；line 长度与表容量取 C019，不再自定常量。全部 waiter/响应/终态闭合前 token 不复用。
  2. `cache.sv`：tag+validity+data+dirty 行、refill/clean/invalidate 携 generation、`reconfigure` 仅 commit 后生效。
  3. `l1_program_port.sv`：安装/取指共享端口公平仲裁（RES-12）、如实计数；text 写入仅在无执行引用（FET-06 改写保护）；per-Context 取指在途以 **C019 容量约束与 C028 已证之界**为准，本卡只验证真实端口满足该界——不满足则回修模块或重做 target（新 hash），不回填旧 seal。
  4. tb：MSHR token 早复用/早释放注入负例；program 端口安装与取指并发公平性计数。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w4 --config "$C2" --out "$EVIDENCE/unit"
  cn sources verify
  ```

  交接：附真实安装/取指端口符合 C019 资源界与 C028 仲裁规则的证据；若失败修复本卡实现，不能原地改 seal 或追认未通过的前置。

- **通过/交接**：tb 全 PASS、token 生命周期断言常开；消费者：C031（LSU miss 走 MSHR leader）、C039（安装服务消费端口）、C058（profile FSM）。

**本轮执行结果：C030 完成（RTL 验收）。**

- 实际命令入口 `cn unit --suite w4 --config <绝对路径>/cs1_c2.yaml`：**21 passed in 870.86s**。`--config` 必须是路径，裸文件名 `cs1_c2.yaml` 会在每个 runner 的 setup 阶段 `FileNotFoundError`（耗时 3 s，未触及 Docker）。此前 `commands.yaml` 的 `w4` 只登记 C029 与 hold-retire，C030 的 4 个 runner 与 `test_w4_mshr_cache.py` 不会被该入口执行，本卡已登记。
- 四个 RTL 切片均在 CONTEXT_COUNT 1 与 2 下跑绿：MSHR（831 checks，16 entries）、程序端口（C1 339 / C2 404 checks）、集成 miss path（35932 checks）、原生 C028 取指集成（C1 196 / C2 271 checks，`fetch_outstanding=2`、`fetch_bytes=32`，对真实生成的 `PerCtxFetchMux` 在 contextCount 1/2、sealed 256 位取指宽度下驱动真实端口）。
- 行为 mutant 全部先成功编译、再由已执行的断言以退出码 1 检出（构建失败不计）：C030 四个 runner 共 47 个死于 `C030_ASSERT`（MSHR 9、程序端口 8、cache+bridge 22 [15+7]、取指集成 8）；另有 bank 的 cache 数据端口 11 个 `bank-cp-*`，由 C029 runner（`bank-*` family）执行、死于 `C029_ASSERT`，该 family 共 13 个 bank mutant 在同一次套件运行中全部检出。cache 的 15 个按重写后的 `cache.sv` 重新生成，旧 7 个对新源码全部无法 apply。
- cache 为顺序行扫描、slot 条带化到真实 `l1_bank`、容量取已封印 profile 的聚合值；miss bench 驱动真实 bank，覆盖多 lane victim 选择、cache 与 SPM 持有者在同一 bank 上的仲裁（cache 操作在持有期内等待而非静默跳过）、以及 bank profile 与 cache profile 不一致时拒绝并保持行状态。
- 已知限制：集成 miss bench 的 `CONTEXT_COUNT` 只放大 SPM 侧，两个 Context 数下 check 数相同（35932），C1 仅证明可 elaborate 与运行，不增加第二 Context 覆盖；mutant 02/08/09 同被“原行被淘汰”断言检出，未单独证明跨 lane 组折叠的失败模式。
- C013/C019 与 seal 未改；`cn sources verify` 通过（`out/coral_nexus/C030/final-008/`），作用于所属文件的 pre-commit 全部通过且未改写任何冻结产物。主证据：`out/coral_nexus/C030/final-007/pytest/`。`out/` 为 gitignored 运行证据，不等同归档。未重跑 C026/C027/C028，未运行 G2 gate；runtime Profile FSM 归 C058，完整 Tile top 归 C040。

<a id="c031"></a>

## C031 — 真实多 Context LSU 在途与完成

- **任务**：W4-03
- **前置**：C026, C030, C023
- **建议 commit**：`feat(coral-mem): real multi-context LSU with in-flight settlement and owner keys`
- **输入/先读**：`../implementation/W4_Memory_Subsystem_Plan.md` §5.3（W4-03 全节）；上游 `Lsu.scala:2029-2036`（单 SuperSlot）、`Parameters.scala:172`（txid=8）锚点；C026 OwnerTag、C029/C030 端口。
- **修改边界**：H（新 `H/rtl/memory/lsu_mslot.sv` + tb；`V/tests/test_w4_lsu.py`）。本卡交付**真实 LSU RTL**（非模型桩）：per-Context ingress FIFO、InFlightOp FSM、bank/cache/MSHR 接线、外部腿经 C023 `memory_service`。
- **实现步骤**：
  1. per-Context ingress + bank 端口 RR（先非阻塞 head 后 blocked-but-wakeable，禁全局队首串行化，MEM-02）。
  2. InFlightOp 状态机 `REGISTERED→ISSUING_L1→{COMPLETED|REFILLING→COMPLETED}→TRANSFERRED→CREDIT_SETTLED→COMPLETED`；**已 accepted 的本地 op 在本卡内闭合 settle 接口**（cancel 标记→本地三终态结算→credit 归还，unit 测试覆盖），跨模块 cancel_tracker 接线与外侧取消扩展归 C032——本卡不引用未来模块。
  3. store 完成/写回匹配键 `(ContextKey, owner_op_seq)`（与 C026 ROB 消费对拍断言逐条落地）；per-ctx credit 独立计数/终态归还，下溢/双释放断言常开。
  4. tb：双 ctx 独立 load/store 逐 bank 忙位、单 ctx 长延迟不阻塞其余；负例 credit 下溢/双释放/泄漏、`WAIT_L1_BANK`/`WAIT_MSHR` 归因不丢请求响应。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w4 --config "$C2" --out "$EVIDENCE/unit"
  python -m pytest pipeline_validator/tests/test_tile_indexed.py -q
  ```

- **通过/交接**：tb 全 PASS、storeComplete 键断言落地、无队首串行化回归；消费者：C032（MFE 共享 bank 端口）、C040（顶层 LSU 实例）、G3 C043（RVV 访存）。

**本轮执行结果：C031 完成（RTL 验收）。**

- 交付两个真实 RTL owner 与两个 slice：`rtl/memory/lsu_mslot.sv`（per-Context 16 槽记录表、RR 分配、真实 `l1_bank` 实例、fence、逐记录取消、owner/代验证、跨 stripe 分段、符号/零扩展、精确 bank 完成代捕获）与 `rtl/memory/lsu_cache_path.sv`（C030 cache/MSHR/outbridge 的真实并发读客户端，完整 96 位 provenance key，settle 按 `(slot, entry_gen)` 匹配，取消只标记本地 waiter）。`l1_miss_path` 增 `MSHR_KEY_W`、`m_rsp_data/m_rsp_mask/m_rsp_waiter`、filled/cancelled/refill-pend 掩码、settle/fault 脉冲与 MEMORY ctx/arena/scope sideband；`mshr_table` 只增只读掩码与 settle 脉冲；`transfer_outbridge` 的 MEM_REQ/TERMINAL 改为最早 txn 选择，避免背压下字段跳变。
- 每 Context 在途上限取已封印 `configs/w4_capacity_decisions.yaml` 的 `per_ctx_outstanding_credit_cap=16`（`LSU_CREDIT_CAP`），保留 waiter 预算 `LSU_MSHR_WAITERS=32`；未沿用上游单 Context 的 `lsuSlotTxidEntries=8`，也未另立容量权威。
- 单元验收：`lsu_mslot` slice 在 CONTEXT_COUNT 1/2 下 `C031_PASS checks=664/777`；`lsu-cache` 集成 slice（真实 C023 `MemoryService` FIFO 字节与终态 ACK）`C031_PASS checks=27456/44996`，外部请求 15/33 与终态 ACK 15/33 一一闭合、零残留引用。集成 bench 覆盖跨行 1/2/4 字节、暖命中零外发、旧 refill 挂起时同伴推进、MSHR 满 16 项 + 32 保留 waiter 合并、同 line 取消隔离、终态背压、注入 FAULTED、重复响应、fence 有序、binding_id/代不可别名。
- 行为 mutant 全部先成功编译、再由已执行断言检出（构建失败不计）：`lsu-core-*` 10 个（fence 阻断、fence 过宽、取消同拍气泡、credit 在 valid 而非 fire 释放、最新终态呈现、单记录 bank 引擎、符号扩展、CWAIT 记录 id、ben gating、profile 传递）与 `lsu-cache-*` 10 个（含 drain 提前、fault→ISOLATED、取消杀死共享 refill、key 截断、piece-1 丢失、leader 跳过 refill、refill 零行、waiter id 归零、同拍取消遗漏、bridge 选择回退）全部检出。`lsu-cache-03` 初版为等价变异（取消 token `{0,0}` 永不匹配 MSHR 代），已重写为真实转发 cancelled leader token 到 bridge cancel 端口后检出。
- 真实原生返回键：memory slice 运行期从 materialized Core 重新发射**完整** C026 `RetirementPartitionBank`（`--enableVerification=True`，不是 C030 的 mini ROB），同 PC/同 rd/同 seq 的双 Context store/load/FLW 独立退休；错误 op_seq 与旧 `ctx_generation` 的注入完成被真实 partition 拒收并计数。
- 该集成测试发现并修复了一个真实 RTL 缺陷：`lsu_cache_path` 两处 `else` 误绑定到内层 `if (b < r_n0)`，导致 piece-0 消费同时污染 `r_p1d`、piece-1 与命中路径不写入，跨行读返回错字节。修法为显式 `begin/end`；修前所有 mutant 都死于同一条坏 bench 断言，修后 10 个 mutant 的杀死断言才分散到各自语义。另修正 drain 不变量：OP_TERMINAL 在释放槽的同拍发 settle 脉冲，排空记录晚一拍采样，原不变量会在该拍误报；改为容忍该记录自身在途、token 匹配的 settle 脉冲（未删除断言，脉冲可达性由构造保证）。
- 参考回归：`pipeline_validator/tests/test_w4_lsu.py`（bank 全占原子性/旁路进展、终态 ACK 不可替代、旧 binding 代拒绝）与 `test_tile_indexed.py` 通过；只作独立 oracle，不执行 RTL、不建第二套 L1 执行账本。
- 全量入口：`cn unit --suite w4 --config <绝对路径>/cs1_c2.yaml` **26 passed in 1268.84s**（含 C029/C030 原有测试）；`cn sources verify` 通过。作用于所属文件的 pre-commit 通过。
- 已知限制：本卡是模块级 LSU/缓存客户端，不是 C040 完整 Tile top；runtime Profile 12 步 FSM 归 C058；外侧取消/`cancel_tracker` 与 MFE 直搬归 C032；页授权逐段 lease 归 C055–C057。`mem_rsp` 的延迟/乱序/重复由 bench 注入，`MemoryService` 只提供真实外部字节与终态引用；没有任何仿真数值 kernel。主证据：`out/coral_nexus/C031/acc-core/`、`acc-mem4/`、`full/`、`sources/`；`out/` 为 gitignored 运行证据，不等同归档。

<a id="c032"></a>

## C032 — MFE 直搬与逐事务结算

- **任务**：W4-04, W4-06
- **前置**：C024, C031
- **建议 commit**：`feat(coral-mem): MFE direct-move engine with per-txn settlement and cancel isolation`
- **输入/先读**：W4 计划 §5.4/§5.6；`V/engines.py` 的直搬语义、`V/memory/transfer.py` 的取消/隔离路径；C031 端口、C024 外侧服务。
- **修改边界**：H（`rtl/memory/mfe_top.sv` 直搬路径、`cancel_tracker.sv` 逐事务终态与 tb）；V（`memory/transfer.py` 的真实隔离触发点及其全部 caller，`tests/test_w4_cancel_isolation.py`）。segment/lease/页授权扩展归 C055–C057；直搬必须已有合法 binding 检查与真实外写结算，未实现的 indexed 不接生产、不留空模块。
- **实现步骤**：
  1. mfe_top 直搬 FSM：descriptor 解析→分段 L2↔L1 搬运→逐事务 `COMPLETED|ISOLATED|FAULTED` 终态；`CANCEL_REQUESTED` 只在真实完成或隔离确认后结算，无"超时→成功结算"捷径。
  2. `confirm_isolation` 生产触发点接入；隔离失败 poison（拒新启动至显式静止复位，poison 状态 Group 独占）；同周期 cancel/complete 恰一终态、重复终态/双释放全拒。
  3. 授权 binding 门：直搬 descriptor 逐字段按 C013 合同校验（范围/权限），未授权→fault 不静默。
  4. tb：直搬实际字节与 `V/engines.py` 参考一致；越权 descriptor、重复终态、cancel 后伪成功结算必须被检出。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w4 --config "$C2" --out "$EVIDENCE/unit"
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/test_w4_cancel_isolation.py -q
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/test_memory_invariants.py -q -k "cancel"
  ```

- **通过/交接**：直搬 byte 相等、三终态/取消结算语义、零泄漏终局断言；消费者：C034（drain 判据消费传输静止）、G4 C055–C057（indexed/segment/页授权在其上扩展）。

**本轮执行结果：C032 完成。**

- 交付 `rtl/memory/mfe_top.sv`（直搬 FSM：S_PARSE→S_AUTHORIZE→S_SEGMENT→S_MOVE→S_WAIT→S_TERM→S_DONE；分段 L2↔HBM binding、写 payload 取本事务真实读回字节）、`rtl/memory/transfer_cancel_tracker.sv`（每 txn 恰一终态、obligate/ack 计数、release 前置、sticky poison）与 `rtl/memory/c032_mfe_pkg.sv`。`tb/tb_mfe_top.sv` 通过 FIFO 接真实 C023 `MemoryService`（读写双向），断言字节相等、三终态、重复终态/未 ACK 释放被拒、poison 拒新启动直到 quiescent reset、账本闭合。
- 取消语义两域一致：已接受并完成的**外写** leg 把事务绑定到 COMPLETED（效果已发生），纯入向或未发外写才可 ISOLATED；同拍 cancel/settle 只产一个终态；reset 在非静止时被拒且不清 poison。Python 侧以 `terminal_ack` 作为边界 TERMINAL_ACK 接缝（ISOLATED→`confirm_isolation`、COMPLETED→真实完成路径、FAULTED→fault 终态且永不伪装隔离），新增 `isolation_failed`/`clear_poison`（仅静止可清）并把 `_advance_leg` 的取消结算改为"外写已完成即为 DONE"；`tile_group.release_context_memory` 遇 poison 直接抛出，不再永久返回 False。
- 真实缺陷（Python，先 RED 后 GREEN）：原 `_advance_leg` 把取消后完成的**外写**事务结算成 CANCELLED（违背 MEM-09/MEM-12）；边界宣告 COMPLETED 后仍会被 `_finish_cancelled` 覆盖。新增 `pipeline_validator/tests/test_w4_cancel_isolation.py` 6 用例钉住：写腿取消→COMPLETED 且可见提交、读腿唯一终态、COMPLETED 绑定完成路径、FAULTED≠ISOLATED、poison 到静止清除、非取消态确认被拒。
- 初次验收（`c6cb756909`）：C032 slice `C032_PASS tb_mfe_top contexts=1 checks=2224 external=18 terminals=18 absorbed=1`，18 个服务引用均由唯一 ACK 关闭。当时 8 个 `mfe-*` 都编译成功且运行退出码为 1，但 `acc-mfe2/c032mfe0/evidence/red-0.log` 中的 `mfe-01` 仅耗尽等待终态的 30000 拍上限；按「超时不计行为检出」规则，初次结果为 **7 个行为检出、1 个进展超时**。`mfe-03` 由取消后不得授予 wire txn 的不变量检出，`mfe-05` 则实际触发了带活跃记录的 reset 拒绝。
- 初次全量入口：`cn unit --suite w4 --config <绝对路径>/cs1_c2.yaml` **33 passed in 1294.26s**；`cn sources verify`、作用域 pre-commit、validator 全量均通过。这些是当时的结果，不包含后加的乱序 ACK 场景。
- 已知限制：只做直搬；indexed/gather/scatter 与页授权逐段 lease 归 C055–C057（未接生产、未留空模块）；`mem_rsp` 的延迟/背压由 bench 注入，`MemoryService` 只提供真实外部字节与终态引用；没有任何数值 kernel。主证据：`out/coral_nexus/C032/acc-mfe2/`、`full/`、`sources/`；`out/` 为 gitignored 运行证据，不等同归档。

**补验：同拍取消与乱序 wire ACK。**

- 对同一笔已接受的单段 `TILE_LOAD`，Python 分别先送 `COMPLETED` ACK、先送取消，再排空真实 L1 写腿。`test_w4_c032.py` 用 RTL 同拍场景返回的 64 B 驱动这两种顺序，对比本地终态和写入数据：均为 `DONE`（RTL `COMPLETED`），ACK 本身不提前发布目标字节。出向写腿已完成但下一腿尚未发出的取消、只读 DMA 与拒收事务的 ACK 另有 Python 回归。
- 两笔请求以 wire ID 20、21 发出，21 的响应先到。原先 20 的响应会替换正在背压的 ACK；修复后 valid 和完整 payload 保持到握手，服务按 **21、20** 各释放一次。C032 定向 slice：2422 checks，20 请求 / 20 唯一 ACK / 零残留引用。9 个 mutant 均以成功构建后的行为断言检出；重选停置 ACK 的 `mfe-09` 命中稳定性断言，重写的 `mfe-01` 命中外写后错误终态而非超时。证据：`out/coral_nexus/C032/ack-order-final-ia6q89ME/rtl/c032mfe0/evidence/`。
- T30（超时后的 cache clean）：命令受理 500 拍后如期报告故障，issue gate 仍关闭。8 条脏行中 5 条在故障前已完成出向 DMA，必须通过唯一 HBM 信用逐笔写回；其余 3 条不得写入。回归在取消前记录这些范围，逐笔检查排空进展，并在排空后、显式恢复后各核对全部 512 B。同一测试在旧提交 `c6cb756909` 首次字节不一致位于偏移 64（应为 `0x02`，实为 `0x00`）；修复后通过。红/绿对照：`out/coral_nexus/C032/ack-order-final-ia6q89ME/{t30-before-fix,t30}.log`。
- 补验后的 validator 全量：**608 passed，1 skipped**（`out/coral_nexus/C032/ack-order-final-ia6q89ME/validator-final.xml`）。本次 RTL 只重跑 C032 定向 slice，未重跑整个 W4 或 G2 gate。

<a id="c033"></a>

## C033 — 本地持久事件、WAIT 与阶段信号

- **任务**：W6-02
- **前置**：C020, C026
- **建议 commit**：`feat(coral-event): persistent local events, wait records and phase signals`
- **输入/先读**：`../implementation/W6_Events_Fault_Reset_Plan.md` §5.2（W6-02 全节，U2-a..i）；`V/tile.py:978-992,569-588,1298-1318`、`V/runtime/event_table.py` 锚点；C015 事件合同 hash。
- **修改边界**：H（新 `H/rtl/w6/event_table.sv`（**本地事件表真实实现**：持久终态存储+`consumer_refs`/`future_uses` 两计数字段——对齐 W6 计划 §4.1 与 `V/runtime/event_table.py:183-200`；**槽回收仅当 `terminal && consumer_refs==0 && future_uses==0`**）、`wait_record.sv`（读该真实表，非空表引用）、`completion_bus.sv`、`terminal_store.sv` + tb；注册 `cn unit --suite w6` case）。INPUT_RELEASED/OUTPUT_READY 是 PHASE_SIGNAL 消息语义，不登记本地事件表、不分配 local_event_id。
- **实现步骤**：
  1. wait record：完整键 CAM（ContextKey+local_event_id+event_generation+sequence+scope，不含字符串键）、原子 check-register、armed 位整记录裁决后才清；WAIT/WAITALL acquire 时对逐操作数 `consumer_refs++`，裁决/唤醒后递减；编译期已知的后续消费者登记 `future_uses`，消费者实际注册时 frontier 迁移（`future_uses--`、`consumer_refs++`）。**负例：事件已终态但未来 consumer 尚未注册（`future_uses>0`）时不得复用槽位**——提前复用即丢唤醒/串代，tb 注入必须检出。
  2. WAIT/WAITALL：先到直接命中不 park、同拍完成广播优先判决、后到完整键匹配逐操作数终态、WAITALL 任一 ERROR/RESET/TIMEOUT 走失败出口不伪装成功；TIMEOUT 命中与 ERROR 同路径且排空判据永不含 timeout。
  3. SIGNAL_PHASE：一次 accepted 指令→恰一条 PHASE_SIGNAL（逐次发射逐次发，Tile 无抑制门）；重复由 Group 侧 `tile_signal_duplicate` 判协议故障。
  4. terminal_store：TASK_COMPLETION/RETIRE_READY 可靠保存，通道满时稳定保存不丢（状态可查、无丢失计数器）；终态集合 `{DONE,ERROR,TIMEOUT,RESET}`。
  5. tb 覆盖 U2-a..i（同拍/后到/键失配/背压/RETIRE*READY 后取消介入），场景 YAML 本卡生成：`H/verification/scenarios/w6/u2{a..i}*\*.yaml` 显式 seed 数据与期望状态（armed/wake/计数/consumer_refs/future_uses 终值）。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w6 --config "$C2" --out "$EVIDENCE/unit"
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/test_runtime.py \
    -q -k "duplicate_signal_faults_without_advancing_phase"
  conda run -n elenor-validator python -m pytest pipeline_validator/tests/test_transformer_multicontext.py -q
  ```

- **通过/交接**：U2-a..i 全 PASS（负例键失配四类分别计数且状态不变）；消费者：C034（first-fault/drain 消费终态）、C035（退休链消费 terminal_store）、C038（kernel WAIT helper）。

**C033 完成（本地 RTL 单元验收）。** C020 joint seal 的两份 C015 fragment 是事件和终态语义来源。C1/C2 来自封印 target；C019 没有冻结本地事件表深度或 WAITALL 上限。`FRONTIER=2`、`OPERANDS=3` 取自 C015 测试夹具，另用 `OPERANDS=2` 验证最小合法 WAITALL；4 位计数器只用于实测饱和，不代表硅参数。

- 终态存储只接收 W2/W4/Group 的排空、退休授权和回收证据，不生成这些证据。`RETIRE_READY` 不是成功；`TIMEOUT` 不是隔离证据。已接受但还未发出的 `PHASE_SIGNAL` 阻止本 Context 报告排空，不阻塞其他 Context。终态端口背压时保留被选槽号，直到握手后才允许复用身份。
- Group 侧使用现有实现判重复与聚合，不在 Tile 去重。原有重复信号回归 1 passed；Transformer 多 Context 阶段偏序回归 7 passed、1 skipped（prefill 不适用 decode 分区交接测试）；validator 全量 608 passed、1 skipped。这些是 Python 结果，不能替代 RTL 验收。对应收据在 `out/coral_nexus/C033/accept-OFmQmTbq/`。
- 实测反例：把 WAITALL 操作数计数缩回一位，等待者在第一个 DONE 即错误唤醒；相同 Verilator 探针用 `$clog2(OPERANDS+1)` 后只在第二个 DONE 释放两个引用（`width-probe/results/minwidth0/evidence/`）。修正前把非法 WAIT 操作数计入完成通知的错误类别，集成 bench 在 U2-e 第 53 拍检出（`order-before/semantic.log`）。以上路径相对于本次收据目录。
- 注册入口 `cn unit --suite w6 --config "$C2" --out "$EVIDENCE/unit"`：**1 passed in 148.77s**。常规测试（`OPERANDS=3`）：C1 **708**、C2 **837** 项检查；最小测试（`OPERANDS=2`）：C1 **708** 项检查。每次均执行全部九个 YAML 场景；C2 另验证同名事件跨 Context 不串扰、同一共享事件在一拍唤醒两个等待者并归还两个引用，以及一方阶段消息被背压时另一方仍能发送终态。三个仿真分别回放实际握手的 PHASE_SIGNAL 到真实 Group：重复的两条只触发一次协议故障；合法的八条在各自四个 Task 到齐后才完成相应阶段。此回放比较消息与状态，不比较 Python/RTL 周期。
- **9/9 行为 mutant** 均先成功编译，再由非 watchdog 的 `C033_ASSERT` 检出（运行退出码均为 1）。覆盖提前回收、漏掉同拍完成、WAITALL 误作 WAIT_ANY、错误 scope、遗漏 frontier 迁移、阶段指令与排空同拍、遗漏同拍取消、未等 W4 证据即完成，以及背压中撤回终态。证据：`unit/pytest/c033w60/evidence/` 内各 `red-*.log`、`green-*.log` 和 32 项源码哈希；`cn sources verify` **57/57**。本卡不宣称 C034 复位、C035 退休链、C040 完整 Tile top 或 G2 gate 已通过。

<a id="c034"></a>

## C034 — 可靠终态、first-fault 与基础安全排空

- **任务**：W6-03
- **前置**：C032, C033
- **建议 commit**：`feat(coral-event): first-fault latch, tile reset endpoint and safe drain`
- **输入/先读**：`../implementation/W6_Events_Fault_Reset_Plan.md` §5.3（W6-03 全节，U3-a..i）；`V/runtime/reset_domain.py:11-233`、`V/runtime/fault_ring.py:16-115`、`V/tile_group.py:2364-2375` 锚点。
- **修改边界**：H（`rtl/w6/first_fault_latch.sv`、`reset_endpoint.sv` 与 tb）；V（`runtime/reset_domain.py` 加入真实 Tile 执行/ACK 观察）。保留当前 watchdog 语义，显式配置字段由 C035 接入；生产 fault domain 仍为 GROUP，不把诊断 tile_id 当局部恢复授权。
- **实现步骤**：
  1. first-fault latch：复位未激活且未完成才触发；first-fault-wins，同拍多 fault 按 `source_id→engine_id→ctx_slot→op_seq` 字典序仲裁（不用哈希）；保留至 Host 显式 clear，复位不清。
  2. reset endpoint FSM：`FAULT/RESET_CMD→FREEZE_ISSUE→CANCEL_UNISSUED→DRAIN→MARK_EVENTS→INVALIDATE_RESIDENCY→REBUILD_CREDIT→RESUME/DONE`；Group 唯一顺序权威，Tile 被动执行并 ACK；MARK_EVENTS 由 Tile 实改本地表（PENDING→RESET 计数进 ACK），Group 只写 Group 表；DRAIN 判据只门控真实义务闭合（accepted 计数、MSHR/传输静止、无未发 PHASE_SIGNAL/POST_EVENT），**PENDING 事件不进 DRAIN 判据**（防 MARK_EVENTS 死锁）。
  3. CANCEL_TASK：live-未知 vs stale 严格区分（stale 幂等 ACK 计数；live 冲突→协议错误不任意丢）；已接受外写不可撤销，三终态结算后回收；隔离失败 poison（Group 独占 poison 状态）。
  4. tb 覆盖 U3-a..g、U3-i；U3-h（VME region 失败）在本卡以 terminal_store 注入 `kind=region_done, status=ERROR` 等价驱动（真实 VME 场景归 G3 C046），不靠 BLOCKED 声称通过；注入场景期望"安全失败"本身 PASS（fault_record_idx≥0、reset DONE、终态唯一非成功、零泄漏），缺陷 mutation 才 FAIL；场景 `H/verification/scenarios/w6/u3*.yaml` 显式注入计划与期望状态。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w6 --config "$C2" --out "$EVIDENCE/unit"
  python -m pytest pipeline_validator/tests/test_runtime.py -q -k "TestFaultReset or TestCycleCap or TestSuccessExitClosure"
  ```

- **通过/交接**：U3-a..g/i 及 U3-h 注入等价全 PASS、`is_quiescent_snapshot` 字段可被 Python 侧消费；消费者：C035（退休链/复位接线）、C040（顶层端点）、C046（真实 VME region 失败场景）、G4 C059（完整复位/poison 扩展）。

**C034 完成（W6-03 端点验收）。** Group 仍是复位顺序与 poison 的唯一所有者。生产 `FAULT_REPORT` 的 `tile_id` 保留在故障记录中，但只触发 `GROUP` 域复位。Tile 只执行收到的阶段；DRAIN 检查同一拍的六项证据，MARK 的 ACK 取本地事件表实际提交的 PENDING→RESET 数量。错代、越序请求不能推进 FSM；已确认阶段的重复请求不重做资源操作。

- C033 的终态存储区分两个时点：FREEZE 前已保存的结果保持到握手；FREEZE 时尚未保存的成功不能抢在 CANCEL 扫描前发布。之前已锁存的失败保留原始故障引用。复位只关闭新工作，不截断已发出的阶段消息或外写。
- U3-e/f 将 DRAIN 接到真实 C032 `mfe_top`，内含 `transfer_cancel_tracker`；C023 `MemoryService` 在观测到 MEM_REQ 和 TERMINAL_ACK 的握手后更新实际字节和引用。U3-f/h/i 通过独立 FIFO 让实际 Python Group 发阶段请求、接收 RTL ACK。U3-h 注入的是失败 `region_done` 事件与 Task 终态路径，不是 C046 的真实 VME。W2 未接受队列、驻留引用与信用重建在此验证所有者握手条件，不替代 C035/C040 整 Tile 接线。
- 三个回归约束：DRAIN ACK 延迟 101 拍只升级取消，不把超时当作隔离失败；宿主侧空闲不能清除尚未被 Tile 排空证据覆盖的隔离失败；同一已结束 epoch 的七个旧 ACK 不能证明第二次排空。原始反例收据：`out/coral_nexus/C034/accept-RuTJy9UO/{boundary-review-red.log,external-isolation-red.log,same-epoch-review.log}`。
- Python validator 全量 **611 passed、1 skipped**；原有 Group 故障/超时/退出闭包回归 **8 passed**；`cn sources verify` **57/57**。C015 合同回归 **208 passed**，31 处引用全部回读：基线已偏移 6 处，本卡移动 4 处。对这 10 处，检查器先核对封印的原引用，再在同一类和方法中定位唯一的原语句；注释、同名内层函数和替换原行号均不能充作证据。没有更改 C015 fragment 或 C020 封印。
- 每种 Context 配置的三个实时 Group 复位都收到七个有序 ACK；U3-f/h/i 的 MARK 数分别为 **1/0/1**，与各自 Tile 的实际事件表一致。U3-f 第一次显式恢复被拒且 poison 保持；真实排空后再次恢复才清除 poison。两个外存窗口共五个请求，每个都由唯一 ACK 关闭，末态零引用；已接受写的八个 HBM 字节 `03 14 25 36 47 58 69 7a` 在取消与排空后不变。
- 注册入口 `cn unit --suite w6 --config "$C2" --out "$EVIDENCE/unit-final"`：**5 passed in 554.97s**。C034 的九个 U3 场景均在 C1/C2 通过（分别 1041/1040 项检查）；8 个 `reset-*` 均构建成功，再被行为断言检出，不计 watchdog。C033 同套件回归：三个配置全部通过，9/9 个 `event-*` 由行为断言检出。最终收据为本卡证据目录下 `unit-final/pytest/{c033w60,c034w60}/evidence/` 与 `validator-final.xml`。早先 `unit/pytest.log` 因 C033 的输入 `tile_group.py` 在验收中变化，被源码围栏拒绝，不计作整套通过。未运行 G2 gate，未开始 C035。

**补验：普通 `RUN_BEGIN` 不得让代次倒退。** 基线 `351ea558b1` 的 RTL 将「不同」当成「更新」，允许静止 Tile 重新接纳 `N−1`；Python Group 则拒绝不高于已退役代次的请求。两端现均按无符号 64 位数比较：冷启动可从 0 开始，此后只接纳严格更大的代次。阶段请求仍须与当前代次**相等**；普通 `RUN_BEGIN` 不授权回绕或复用。

- U3-f 在无活跃 Task、六项排空证据全真且 poison 已清除时送入 `RUN_BEGIN(N−1)`，下一拍送入 `FREEZE(N−1)`。修复后两者均被拒绝，`DONE` 保持，`MARK_EVENTS(N)` 重放返回原计数且不重写事件表；随后可从 `0x7fffffffffffffff` 进入 `0x8000000000000000`。U3-g 另覆盖冷启动首代为 0。
- C034 定向 RTL：C1 **1049**、C2 **1048** 项检查，**9/9** 个变异体由行为断言检出。`reset-09` 编译的模块体与 `351ea558b1` 一致，U3-f 第 532 拍实测 `RUN_BEGIN(N-1) fire=1 FREEZE(N-1) reject=0 DONE=0`。Python validator 全量 **611 passed、1 skipped**。收据：`out/coral_nexus/C034/epoch-order-bXfLItKl/rtl/c034w60/evidence/`、同次 `validator.xml`；本次未重跑整个 W6 或 G2 gate。

<a id="c035"></a>

## C035 — 跨边界准入、补偿与剩余资源退休

- **任务**：W1-04（admission/retirement 部分）
- **前置**：C025, C029, C034
- **建议 commit**：`feat(coral-cosim): cross-boundary admission with compensation and residual-resource retirement`
- **输入/先读**：`../implementation/W1_Boundary_Cosimulation_Plan.md` §10（W1-04 全节）；`V/tile_group.py:1229-1350`（admission 现块）、`:970-1025`（pin/unpin）、`:1523-1548`（retire_context_arena）锚点；C024 服务端点。
- **修改边界**：V（新 `cosim/admission.py`、`retirement.py`；`tile_group.py` 的 `_step_task_admission`/`_commit_route_task` 整块移交协调器——producer 与全部 caller 同 commit 迁移，`route.admissions` 对 python Tile 保留、rtl Tile 由 coordinator 票据替代；`config.py` 新增显式 `max_drain_cycles: int = 100` 且 `reset_domain.py:89` 改读显式字段去 getattr fallback；测试 `V/tests/test_w1_{admission,phase_signal}.py`）。gate 唤醒拆到 C036。
- **实现步骤**：
  1. `AdmissionTicket`：`PLAN→PARENT_PREP（父 L2 pin 预留+R 扣减立即入账）→HOLD_REQ→FINAL_COMMIT→ACCEPTED`；授权前失败→COMPENSATE（父 unpin/退 R/释放事件预留；票据保持到各补偿 ACK 收齐）；最终授权后不 ROLLBACK，取消走 CANCEL/drain 两分支皆测。
  2. HOLD 与 FINAL 同 txn_id 不同 message_type 不得误去重（FINAL 独立执行）；ticket 队列有界允许多 ticket 并发、hold 占用实时入账、FINAL 不超卖。
  3. `retirement.py`：链序 `EXEC_DRAINED→RETIRE_READY→RETIRE 授权（不等父资源结清——禁环）→本地回收→TASK_COMPLETION→清剩余父资源（_unpin_task_l2 幂等+R remove）`；root/Grid 收尾须等**全部 Route/tasks 退休、自身 L2 views 释放、outstanding jobs 清零**后才 `retire_context_arena`（不因单个 Task TASK_COMPLETION 即 retire root）；Python 不再执行 L1 retire（rtl Tile 经 TilePort 消息）。
  4. 输入早释放：`PHASE_SIGNAL(input_released)` 每 Task 每方向 ≤1（软件/Loader 静态保证）、收齐 all_tasks 后 `_unpin_grid_readers`；部分 Tile 不解除；重复 input_released 由 **Group** 判协议故障（Tile 每次逐条发、无抑制门，C033 口径）；安全退休另清剩余 pin 幂等；早释放不还 L1/Frame/UCE/R/程序引用。
  5. 负例：HOLD 失败必须完整补偿，FINAL 后失败只走真实取消/排空；空输入阶段按实际绑定核对 pin 效果。gate 变化唤醒与“恒关不轮询”的完整证明留 C036，不把未来行为写成本卡前置。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w1 --config "$C2" --out "$EVIDENCE/unit"
  python -m pytest pipeline_validator/tests/ -q
  ```

  断言补偿后 `unclosed_l2_objects()` 全零、`max_drain_cycles=3` 时 drain **超过 3 步**即强制 cancel（现源语义为超过上限触发，非恰 N 步；显式字段生效负例）。

- **通过/交接**：Python 侧与 stub 驱动版对拍（相同背压/取消注入下相同接受集、补偿终态、unclosed 清零）；消费者：C036、C039（INSTALL 经准入）、C040（oneTile 全链）。本卡不宣称 CS1 级 PASS。

**C035 已通过 W1-04 准入/退休单元验收。** 本卡使用[版本化重开的 G1 合同](G1_contracts.md#c035-g1-reopen)。旧 seal 和消息 0–47 的编号保留；`TICKET_ROLLBACK` 为 48。`CANCEL_TASK` 不充当票据回滚，MEMORY `TERMINAL_ACK` 不充当 Task 退休凭证。`RETIRE` 所带 Arena generation 来自 Tile 的 `RESOURCE_UPDATE`，不是 Group 根据 Context generation 推算的。

- 未替换的 Tile 保留 `route.admissions`；显式绑定 `TilePort` 的位置不构造 Python `ComputeTile`。两种后端通过同一 Group 收尾逻辑归还剩余 L2 pin、R 和 Route；外部 Tile 的 Frame/Arena 只由端点回收。Group 在真实 `TASK_COMPLETION` 前不释放这些剩余父资源。
- Loader 与 `IR_SPEC.md` §4.10 对齐：有实际读写必须发相应阶段；没有访问时可显式声明空阶段，两方向仍各至多一次。独立 verifier 同时核对编译后实际指令、dispatch policy 和事件标签；一个没有 L2 输入的阶段可以聚合，但不会创造或解除一个 pin。
- 纯 Python 双任务用例与基线 `a98e47f9de` 均在第 541 拍结束，五条生命周期记录逐项相同。对含四个 L2 读绑定的 Grid，最后一个输入信号到达后才统一解剩余纯读 pin；若一个 Task 已先退休，先清它自己的 pin。四个空输入 Task 同样能完成一次聚合，读 pin 始终为 0。这里验证 Group 账本，不代表 stub 执行了四次真实内存读取。
- v4 W1 定向覆盖十三个准入/退休和五个阶段场景，均使用锁定容器中的 Verilated C ABI 单元端点。FINAL 前撤销：接受集为空，收到 `COMPENSATED`，无 Task 终态；FINAL 后取消：一个已接受 Task 以 `RESET` 退休，无回滚。FINAL 安装失败与取消的两种到达次序均保留原故障引用 1，最终为 `ERROR` 而非 `DONE`。单 Tile 的 R 峰值在 R=1/2 配置下分别为 1/2。
  单独阻塞 EVENT 链路时，`COMPENSATED` 可以先到，但此时还不能回 `DRAIN`；释放背压后先观测到旧 HOLD 的 `RESOURCE_UPDATE`，再收到 `DRAIN` 的六位全真 ACK。这个负例防止用“没有票据”冒充“所有链路已排空”。
- ADM-02：两个 Context 真实地以 pool version 0 发 PLAN；第一个 HOLD 占用资源后，第二个 HOLD 返回 `STALE` 而不是 root fault。父资源全退，`COMPENSATED` 与同代 `RESOURCE_UPDATE(version=1)` 均收到后才用新事务号重做 PLAN；该 Task 和 Context generation 不变。分别阻塞 CTRL 与 EVENT 验证两种顺序，最终都是两个 `DONE`、无残留，过期票据从未发 FINAL。
- ADM-05：当 `RUN_BEGIN` 占用唯一的 CTRL credit，而指定 Context 1 空闲时，Route 报 `WAIT_CONTROL_RESOURCE`，不领取票据、R 或 L2 pin；credit 归还后仍在 Context 1 提交并以 `DONE` 退休。旧代码误报 `WAIT_SLOT`，红/绿收据为 `free-slot-ctrl-{red,green}.log`。
- C035 stub 历史收据：该单元端点在 HOLD 分配 Arena，因此必须上报本拍新值；首版读了非阻塞赋值前的旧值，导致 `RETIRE(0)` 无终态。**这不是 C029 的分配时点**：C040a 的真实 ledger 在 HOLD 只保留资源、报告 Arena 0，在 FINAL/COMMIT 分配并上报非零代号。Group 只在对应请求已过 P1 后接受阶段变化，不能用忽略 Arena generation 来消除停顿。
- G1 v4 seal SHA-256 为 `b3a0ed7cf674a9e185b86f15ecf29da575af555f36c5a4ece6076bbdd16646ea`；`PROTOCOL_FREEZE.v3.json` 与旧 seal 逐字节一致。G1 gate 通过，contracts 1330 项通过，`sources verify` 57/57。独立 oracle 的能力等级与预期位串均未变，只更新引用摘要后重新验收；不能用旧 seal 的结果替代 v4 的通过记录。
- v4 注册入口全部通过：W1 35、W2 8、W4 39、W6 5、W7 220。W2 采用已修正的独立测试夹具 `55111edcc3`；原始失败、修正观测口后的失败和独立 Spike 对照都保留在证据包中。全量 validator 为 616 passed、1 skipped（split-KV 分区交接只适用于 decode）；全量及变更文件 pre-commit 通过。
- 验收包：`out/coral_nexus/C035/accept-B6QOqhkR/C035-evidence.tar.gz`，SHA-256 `9fc2d21b6423df4919d48fcdbf2576bf6d2be73517189eefae5a492ae42cd430`。包内含注册入口结果、Verilated 端点收发记录和源文件摘要。本卡未运行 CN-G2 gate，不是 CS1 或 oneTile 整链验收；C036 的 gate 唤醒不在此结论内。

<a id="c036"></a>

## C036 — gate 版本变化唤醒 Route 与 Task

- **任务**：W1-04（gate 唤醒部分）
- **前置**：C035
- **建议 commit**：`feat(coral-cosim): event-driven L1-gate wake for routes and task submission`
- **输入/先读**：`../implementation/W1_Boundary_Cosimulation_Plan.md` §10.1 项 3、§10.2 步骤 6；`V/profile_controller.py:713-715`（OPEN_ISSUE 置 gate 开）、`V/runtime/group_port.py:355-377`（唤醒令牌）、`V/tile_group.py:2070-2078`（admission_version 无 L1 gate 的实证缺口）锚点。
- **修改边界**：V（新 `cosim/gate_wake.py`；`V/group_scheduler.py` 仅限 gate 事件唤醒共享接线——受阻 BACKPRESSURE 记录打 `wait_gate_epoch` 暂离扫描队列、`gate_wake.register(level)` 推回并广播 GATE_NOTIFY，**非 gate 类重试的既有因果与顺序保持不变**；调度语义/准入行为改造归 owner 包；`runtime/group_port.py` 令牌**统一 tuple shape**（增 `gate_epoch` 维）并在同 commit 迁移全部 consumer——不保留 cosim/非 cosim 双 shape 兼容分支；测试 `V/tests/test_w1_gate_wake.py`）。
- **实现步骤**：
  1. `gate_wake.py`：`profile_controller._profile_gates` 翻转/`OPEN_ISSUE` 一步内触发 register；Route 登记（dispatch_role BACKPRESSURE 路径）与 Task 提交（hold 请求）两条等待路径重试，事件驱动非逐 tick 轮询。
  2. GATE_NOTIFY（G→T）通知 Tile 侧 hold/issue 状态机（消息字段走 C017 wire）。
  3. 正例：gate 关→Route BACKPRESSURE 登记；OPEN_ISSUE→唤醒→登记恰一次成功；负例：gate 恒关+无 OPEN_ISSUE+反复 tick→断言无重试探针（无轮询）。纯 Python 基线经 C022 等价门复验。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w1 --config "$C2" --out "$EVIDENCE/unit"
  python -m pytest pipeline_validator/tests/ -q
  ```

- **通过/交接**：唤醒恰一次、无轮询探针、group_scheduler 改动最小 diff 供 parent 复核；消费者：C040（oneTile gate 路径）、G4 C058（profile 12 步真 FSM 消费同名唤醒）。W1-04 的 DONE 以总计划 master §8 更晚消费者门为准，此处不提前宣告闭合。

### C036 实证与验证范围

- **C036 已通过 W1-04（gate 唤醒部分）单元验收。** 本卡不修改 G1 封印（沿用 C035 v4 封印），不改 RTL，也不提前宣告 W1-04 DONE、CN-G2 或 CS1/oneTile 闭合。
- 新增 `pipeline_validator/cosim/gate_wake.py`（`GateWakeCoordinator`）维护按层（`l1`/`l2`）单调递增的 `gate_epoch`：`ProfileController` 作为 `_profile_gates` 唯一写者在状态翻转步内（含 `CLOSE_ISSUE`、`OPEN_ISSUE`、fault 及初始化/恢复）调用 `gate_wake.register(level, ...)`，不依赖逐 tick 轮询。
- Route 登记唤醒：`GroupScheduler` 仅做最小 gate 唤醒接线——因 `profile L1/L2 issue gate` 返回 BACKPRESSURE 的 `RegisteredAction` 记录 `wait_gate_level`/`wait_gate_epoch` 并暂离 `_queued`（仍计入 `queued` 动作表容量与 `s0` 队首约束），gate 恒关期间零重试探针；同层 `OPEN_ISSUE` 推进 epoch 后 `wake_gate_waiters` 一次性推回扫描队列。非 gate 类 BACKPRESSURE（如 `dispatch_capacity` 满）保持原有顺序与行为，不进入 gate park。
- Task 提交与 HOLD 唤醒：`AdmissionCoordinator.step()` 在 L1 gate 关闭期间仅记录一次 `WAIT_CONTROL_RESOURCE` 并抑制后续 tick 候选扫描；`AdmissionCoordinator.advance()` 在 `PARENT_PREP`→`TASK_COMMIT`（HOLD）路径同样检查 L1 gate——PLAN 已 ACK 后若 L1 关门，则 park 该票据（零父资源获取、零 `TASK_COMMIT`），待 L1 `OPEN_ISSUE` 唤醒后发起恰一次 HOLD，同时保持 `TICKET_ROLLBACK` 补偿与已接受任务的 `RETIRE`→`TASK_COMPLETION` 退休通路畅通。在 CTRL 背压期间（`CTRL=1`），新 `TASK_PLAN` 与唤醒后的 `PARENT_PREP`→`TASK_COMMIT` 等待同 Tile 未发送的 `GATE_NOTIFY(l1)` 先行入队（保证同 FIFO 上 `GATE_NOTIFY(open)` 严格先于 `TASK_COMMIT`，实测 seq 4 < seq 5），而 `TICKET_ROLLBACK` 与退休通路不受未发 `GATE_NOTIFY` 阻塞。
- 统一唤醒令牌：`GroupPortAdapter` 统一采用 3 元组 `(admission_version, _slot_version, gate_epoch)`（无 cosim/非 cosim 双 shape 分支），`TileGroup.admission_version` 同步补齐 L1 gate 状态；gate 不变时零重试探针，gate 翻转时合并为单轮重试。
- `GATE_NOTIFY`（G→T，CTRL，C017 wire 字段 `level`/`state`/`profile_generation`）：门状态变化时按 `(tile_id, level)` 排队并刷新至全部外部 `TilePort`；CTRL 背压期间连续翻转就地合并（coalesce），冷初始化/静态恢复不注入冗余通知。cosim 侧 gate trace 事件（`Cosim:GateWake`、`group_action_gate_park`/`group_action_gate_wake`）仅在存在外部 `boundary_ports` 时写入，保证纯 Python 基线 trace 零偏移。
- 注册入口与 C022 等价门验证结果：
  - C022 历史基线四场景的 `cycles`、`checks`、`credit_invariant_ok` 与 trace 偏序 SHA-256 逐项相等（对照 `hardware/coral_nexus/protocol/baseline_python.json`）。**范围限定：该基线中 `pmu` 为 `{}`、`tiles` 为 `[]`**——`python_baseline_summary.py` 读取的 `pmu`/`group_snapshot`/`tiles` 键并不存在于 JSON 报告（报告仅含 group 级 `events`、`scheduler`、`resources` 与引擎合计），因此该基线本身**不**证明逐 Tile PMU 相等。历史基线保持不改；逐 Tile PMU 由下一条独立见证覆盖：
    - `l2-admission-wait`：21686 cycles，3395 events，`3fca9f83a6a0b0470d131515f20915ddd4e16b36a56188f36bfc8f58e8f830e5`；
    - `profile-reconfiguration`：403 cycles，148 events，`4bbd34033917635c0c71a985af30b15753ca66eba1c8ea49cd8b51c5151dd557`；
    - `transformer-prefill-attention`：314565 cycles，7979 events，`9803d7151351870fe3767668d307b757a48e56489f03ae05ca7ccefd54dd3867`；
    - `transformer-prefill-attention-baseline`：386656 cycles，8142 events，`5993096f3c7aaf70322be8a9e15e9d6a66381a11fddc9c02568f30f7369e6ca9`。
  - **逐 Tile PMU 见证**（C035 `157049cb47` 干净树 vs 当前树，同四个 runner，同参数）：`hardware/coral_nexus/scripts/lib/tile_pmu_witness/` 通过 `PYTHONPATH` 注入的 `sitecustomize` 在 `TileGroup._aggregate_pmu` 合并前累计每个 Tile 的真实 `events`/`named_cycles`/`stall_cycles`（不改验证器源码），`compare.py` 逐 Tile 比较且对空遥测判失败。结果四场景均**逐 Tile 完全相等**且遥测非空（Tile 0–3）：`l2-admission-wait` 合计 1003760；`transformer-prefill-attention` 15134781；`transformer-prefill-attention-baseline` 18039460；`profile-reconfiguration` 16198。收据：`out/coral_nexus/C036/pmu-TryPVGUJ/C036-pmu-witness.tar.gz`，SHA-256 `e9b1f57d927d55e3ced06c206276a6dbeb894dbcef5ccd254ec4e2221c8d708e`。该见证对照 C035 而非 C022 原始提交，不重新签发 C022 基线；`baseline_python.json` 的 PMU 空缺仍是 C022 遗留缺口，待其 owner 修复摘要键后再登记真实 PMU。
  - `cn unit --suite w1 --config "$C2"`：**45 passed, 0 failed**（含 `pipeline_validator/tests/test_w1_gate_wake.py` 10 项，覆盖真实 12 步 `ProfileController` `CLOSE_ISSUE`→`OPEN_ISSUE` Route 唤醒、Task 准入零轮询（park 期间控制器读数为 0）、L1 转换锁存独立驱动准入、PLAN 后 HOLD 前关门零父获取/零 HOLD 与开闸单次 HOLD、关门期回滚与已接受任务退休畅通、连续翻转 coalesce、统一 `GroupPortAdapter` 令牌、非 gate 背压不变性、故障清理、L1/L2 层隔离以及 Verilated C ABI 边界 `GATE_NOTIFY` 实发）。
  - `cn unit --suite contracts --config "$C2"`：**1330 passed, 0 failed**（全部 C009–C020 合同与行号锚点零漂移）；`cn sources verify`：**57/57 pass**。
  - 全量 `pipeline_validator/tests/`：**626 passed, 1 skipped**（split-KV 分区交接仅适用于 decode）；变更文件 pre-commit 全绿。
- 验收包（L1 转换锁存改动后全量复验）：`out/coral_nexus/C036/latch-5A7ngGcc/C036-evidence.tar.gz`，SHA-256 `41d52f6329e41b01fbdc1e0302493693c424556003c878e3a202743f5c3e6554`（内含 `c022/` 四场景 report/trace（四场景全相等）、`unit/`（w1 45/45）、`contracts/`（1330/1330）、`sources/`（57/57）与全量 `validator.xml`（626 passed, 1 skipped））。已登记路由的 Task 准入路径由 `GateWakeCoordinator.register()` 在每次 L1 转换时写入的 `AdmissionCoordinator._l1_closed` 锁存驱动，`step()` 不再读取 `ProfileController`；测试断言 park 期间控制器读数为 0，且移除 `wake_on_l1_gate` 后仅凭锁存即可恢复准入。消费者交接：C040（oneTile gate 路径）与 G4 C058（12 步真 FSM）。

<a id="c037"></a>

## C037 — 严格包编解码、封印与只读 Loader

- **任务**：W5-01（实现部分；合同已由 C014 冻结）
- **前置**：C020
- **建议 commit**：`feat(coral-image): strict package codec, seal and read-only loader`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.1（W5-01）；C014 冻结的 `w5_package.contract.yaml` hash；C012 的 helper/CSR 语义引用。
- **修改边界**：V（新 `V/package/binding_ir.py`（编解码+严格校验：未知字段/重复键/非有限数拒绝）、`V/package/seal.py`（sha256 覆盖 image+binding+resource+target+patch_mask；重放加载一致；篡改合同层即使重算 hash 也语义拒绝）、只读 Loader `V/package/loader.py`——统一放 pipeline_validator 包内，不在 `H/kernels/cn_package` 建第二套包）；H（`cn.sh package` handler 由本卡实现（C003 只注册已实现命令）：**真实执行 构建→资源复核→封印 链，不只 roundtrip**；本卡生成最小自测 binding `H/kernels/bindings/selftest_roundtrip.yaml` 与其 ELF（构建产物由本卡工具链产出，可复用 C018 bootstrap ELF 则显式引用其来源与 hash）；`cn unit --suite w5` 注册 codec case）。
- **实现步骤**：
  1. `cn_package/v1` schema 编解码 round-trip 逐字段相等。
  2. 封印/重验：hash 不符、篡改 binding、target 不符→加载拒绝且错误指名字段。
  3. 负例（先失败后通过）：缺 ins/outs、alias 非法、重复键、未知字段、非有限数全部拒绝。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit"
  cn package --binding "$H/kernels/bindings/selftest_roundtrip.yaml" --config "$C2" --out "$EVIDENCE/package"
  ```

- **通过/交接**：round-trip 与封印重载一致、负例全检出；消费者：C038（scalar kernel 封印）、C039（安装消费封印产物）、G3 C048–C052。`cn package` 命令自本卡起可用。

### C037 实证与验证范围

- **C037 已通过 W5-01 实现部分验收。** 新增 `pipeline_validator/package/{binding_ir,seal,loader}.py`（严格编解码、封印、只读 Loader；规则在导入时读取 C014 合同，不另存副本）与 `cn package`（真实链接 C018 bootstrap ELF → 资源复核 → 封印 → 重载）。不改 G1 封印、RTL 与 C014 合同。
- **控制面本体必须随包携带，并经编解码器与语义 Loader 两层校验（合同 `control_plane.rule`、CMP-14）**：`cn package` 把真实序列化的 `CompiledProgram`（pow 工作负载）写成 `compiled_program.json` 与包同放；`seal(package, compiled_text=…, hw=…, sim=…, actual_bindings=…)` 与 `load_text/load_file` 先调用 `parse_compiled_program`（编解码器：严格 JSON、schema/ABI、结构、重算 `artifact_hash`，只证明本体自洽），再调用 `pipeline_validator.loader.load_program`（语义 Loader：真实验证器目标 `HardwareConfig/SimConfig` 与实际 launch bindings），最后要求 `control_plane` 四个字段与该程序逐项相等。错误码：`CONTROL_PLANE_INVALID`（编解码器）、`CONTROL_PLANE_REJECTED`（语义 Loader）、`CONTROL_PLANE_MISMATCH`。此前只校验摘要语法，其后只过编解码器；篡改合同步骤后重算内层摘要与外层 hash 的本体可加载，现为语义拒绝。回归：`test_a_semantically_forged_body_with_fresh_inner_and_outer_seals_is_refused`（`test_double_release_rejected` 夹具插入重复 `RELEASE_L2`，`seal_program` 重算内层摘要，再重算外层 `package_hash`；编解码器与 `verify()` 均接受，`seal` 与 `load_text` 均以 \"already released L2 view\" 拒绝，真实程序为对照）、`test_the_semantic_loader_also_checks_the_actual_bindings`、`test_a_substituted_digest_with_a_recomputed_outer_hash_is_refused`、`test_a_body_edit_without_a_recomputed_inner_digest_is_refused_by_the_codec`（仅编解码器层，未重算内层摘要）、`test_a_control_plane_body_that_is_not_a_compiled_program_is_refused`；移除语义加载、吞掉语义错误、不传 bindings、seal 侧/loader 侧跳过、忽略逐项比较六种破坏均被检出。
- **安装证明不可缺项**：`load_text/load_file` 的 `image_bytes/image_path` 与独立 Coral `target` 为必填关键字（缺省即 `TypeError`），Loader 一并校验 ELF 字节与独立 Coral 指纹；仅需元数据检查时用 `verify()`。测试中的 Coral 目标取自已提交的 C014 示例，不取自被测包自身；`cn package` 重载原本已同时提供二者。回归：`test_load_text_requires_the_image_and_the_independent_coral_target`、`test_load_file_requires_the_image_and_the_independent_coral_target`、`test_a_wrong_image_or_a_foreign_target_is_refused_at_load_text`；`load_text` 图像可选、移除图像校验、移除目标校验、`load_file` 图像可选四种破坏均被检出。
- **manifest 执行元数据必须与实际 ELF 一致**：`package_hash` 只覆盖 `image_sha256`，`image.entry` 与 `image.link_layout` 不在覆盖内，原先只做范围检查（`entry` 0→4 通过且封印不变）。`verify_image` 现在读取随包 ELF 的头与 `PT_LOAD` 段（不分析机器码，不改变 hash 覆盖），逐项比对：`entry`↔`e_entry`、`text_base`/`text_bytes`↔可执行段、`data_base`↔数据段、ELF 自带初始化数据字节数≤声明的 `data_bytes`、声明数据+已证栈+scratch≤已链接数据区。非 32 位小端 RISC-V ELF、可执行段不唯一、程序头表越界一律 `IMAGE_NOT_ELF`。每个 `PT_LOAD` 还须自洽：`p_filesz≤p_memsz`、`p_offset+p_filesz` 不超出所给字节、`p_vaddr+p_memsz` 不越出 32 位地址空间，否则同样 `IMAGE_NOT_ELF`（以截断后字节自身的 hash 命名的截断 ELF 因此被拒；真实 ELF 末尾不被加载的符号/节头可被丢弃）。回归：`test_pt_load_ranges_must_be_consistent_with_the_file_that_was_hashed` 与真实构建测试中的截断副本；四种破坏（filesz≤memsz、文件范围、地址空间、重新丢弃 `p_offset`）均被检出。错误码 `ENTRY_MISMATCH`/`LAYOUT_MISMATCH`/`TEXT_BYTES_MISMATCH`/`IMAGE_NOT_ELF`；`load_text/load_file` 经 `verify_image` 一并受约束。回归：参数化 `test_manifest_execution_metadata_must_match_the_linked_elf`（五项均先断言封印不变且 `verify()` 接受）、`test_a_stack_or_scratch_bound_larger_than_the_linked_data_region_is_refused`、`test_a_file_that_is_not_a_coral_elf_is_refused_even_when_its_hash_matches`、真实构建 `test_real_build_manifest_metadata_is_the_real_elf_and_an_edited_entry_is_refused`；八种破坏（各项比对、ELF 解析、machine 检查）均被检出。测试用 ELF 由 `make_elf` 构造，只含 `verify_image` 读取的字段。
- **C014 参考消费者与示例的同一捷径未改**：`scripts/lib/package_contract.py` 与 `kernels/bindings/examples/k_vme_bf16_acc.package.json` 仍只校验摘要语法，其示例的 `control_plane` 为占位值；两者受 G1 封印，本卡不改。C037 测试夹具用真实程序的摘要替换占位值后重封印，示例文件字节不变。需要把参考消费者也拉到同一规则时应另立卡并重新封印。
- **Loader 目标独立于 binding**：`cn package` 重载时 `rvv_vlen` 取自 `configs/params.d/upstream_coralnpu.json`（`rvv_vlen_bits`），`context_count` 取自 `--config`；三个字节宽度没有独立来源，仍取自 binding。Loader 拒绝的包会被删除，不留 `package.json`。回归：`test_real_build_checks_vlen_against_the_pinned_upstream_not_the_binding`，恢复旧行为后该测试失败（构建退出 0 且报告 `reload_identical`）。
- **C014 参考消费者对照**：接受/拒绝逐项一致，错误码逐项一致，唯一例外是手写数字 CSR（`0x7c0`）——本实现报 `HAND_WRITTEN_ADDRESS`，参考实现先报 `HELPER_CSR_MISMATCH`，记于 `KNOWN_CODE_REFINEMENTS`。
- **变异检验**：8 处破坏（重复键、未知字段、只读别名、目标不符、image 字节不校验、measured peak 当作界、非有限数、hash 不符被忽略）均被测试检出，还原后全绿。
- **ELF 加载段不可重叠**：Loader 按虚拟地址排序所有非空 `PT_LOAD` 的半开区间 `[p_vaddr, p_vaddr + p_memsz)`，不区分段权限。回归保持 manifest 声明的 text/data 区间不变，只改变 ELF 中可执行段的内存长度，并更新镜像摘要和封印：恰好与数据段相邻时可加载，多覆盖一个字节时以 `IMAGE_NOT_ELF` 拒绝。修复前后一字节重叠用例由失败转为通过。
- 注册命令：`cn unit --suite w5`（45 passed）；`cn unit --suite contracts`（1330 passed）；`cn sources verify`（pass）；全量 `pipeline_validator/tests/`：671 passed + 1 skipped。
- `cn package` 产物 `package_hash` `cb4cf5dd4b179859a84c99c10ac9ebdeb89f3d7e0483e77a930b19f58d64928b`，image sha256 `42b83d9d0efcf40aab2eb328795082210a96ee74c3ecbd3344da87d9af1e786d`。
- **范围边界**：镜像是 C018 bootstrap 控制序列，不是可加载的 CS1 计算 kernel；Loader 只证明合同层、image 字节与目标，不证明机器码本身；未做程序安装（C039）与 oneTile 执行（C040）。
- 验收包：`out/coral_nexus/C037/segments-155115/C037-evidence.tar.gz`，SHA-256 `7d8f5acf687f361bff666a573f9c53fe459e2e50fce8783c3fd71cd8ab9ff485`。消费者：C038、C039、G3 C048–C052。
- 加载段重叠回归及最终验证包：`out/coral_nexus/C037/overlap-122757/C037-evidence.tar.gz`，SHA-256 `e915928cb06f6e4eb79f592dd07aad6da7c739e6794bffb98f1593757e5ea53e`。

<a id="c038"></a>

## C038 — 真实 scalar 控制 kernel 与 ISA helper 适配

- **任务**：W5-02, W7-02（scalar kernel 侧）
- **前置**：C018, C021, C033, C037
- **建议 commit**：`feat(coral-kernel): real scalar control kernels with sealed slot freeze`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.2（W5-02）；C018 bootstrap ELF 测量（不得装载正式 CS1）；C021 oracle（`oracle_requirements.yaml` 输入/retire_record 口径）；上游 `coralnpu_v2_binary` 链接脚本与 RV32 工具链（C001/C002）。
- **修改边界**：H（`H/kernels/library/` 首批真实 kernel——**标量+MFE helper 搬运控制集，不含任何 RVV/VME 指令；标量不得自由发起 L1↔L2 load/store，所有跨 L1/L2 搬运经 MFE descriptor helper**（W4 §4.1：普通 scalar 只能访问 Frame 本地窗口）：结构＝「MFE L2→L1 → WAIT → 标量 L1 内 load/算术/store（含 fflags 路径）→ MFE L1→L2 → WAIT → 阶段信号 → 正常退休链」；**G2 不使用矩阵/region helper（不 emit VME END 无 START）**，task 终止走退休链而非 C012 的 END_REGION helper；每 kernel binding yaml；两个不同链接地址脚本；`scripts/handlers/package.sh`；实测报告 `slot_freeze.json`；oracle 侧 helper/CSR 名→汇编封装适配入 `nexus_extend.py`）。本卡产出**首个真正 sealed kernel**（区别于 C018 bootstrap）。RVV/VME kernel 归 C048（G3）。
- **实现步骤**：
  1. 写 kernel（asm/C，RV32IMF+Zicsr+Zbb+Coral 内置控制指令：MFE descriptor 发起/WAIT/标量 L1 循环/SIGNAL_PHASE/退休链终止，helper 白名单与 C012/C015 合同一致）；**golden 用例**：输入 8×i32（L2，小端）= 1..8，MFE L2→L1 后标量 `x+7`，MFE L1→L2，期望输出 8×i32（小端）= 8..15（padding 按 binding 声明逐字节固定），golden bytes 随 package selftest 落盘并供 C040/C041 场景引用；编译→两个固定地址链接→readelf/map 提取实测 text/静态数据。
  2. 静态分析 stack/scratch/spill 上界（受控模板调用图）；逐 bank Arena/指令存储累计复核→冻结 slot 参数进 manifest；封印两个 package。
  3. oracle 适配：helper 名→CSR 逻辑名→Spike custom-instruction 扩展，逐条 retire_record（pc/inst/rd_wr/trap/flags_delta/ctx_key）可产。
  4. 负例：slot 容量越限 kernel→构建拒绝；地址重叠→链接期拒绝；同 (program_id,version) 不同 manifest_hash→登记拒绝。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn package --binding "$H/kernels/bindings/scalar_ctl_v1.yaml" --config "$C2" --out "$EVIDENCE/package"
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit-w5"
  cn unit --suite w7 --config "$C2" --out "$EVIDENCE/unit-w7"   # oracle helper 适配 case（独立目录避免覆写）
  ```

- **通过/交接**：两 package 并存不重叠、封印/重载 hash 一致、`slot_freeze.json` 落盘；消费者：C039（安装）、C040/C041（oneTile 执行与对拍）。RVV/VME 数值 kernel（matmul/gather-scout 的向量路径等）归 G3 C048–C051，其 RTL 前置 C042–C046 亦在 G3，CN-G2 闭合不依赖它们。

### C038 交接：`scalar_ctl_v1`

- **协议**：[G1 v5 重开记录](G1_contracts.md#c038-g1-reopen)。四个标量 helper 使用生成的 CSR 地址，以索引选择封印的 descriptor/event，不接受自由 L2 地址。`task_ret(0)` 进入退休链，不是 TASK_COMPLETION。
- **可装载产物**：`cn package` 生成 A/B 的 ELF、`CompiledProgram`、封印包、共享 `slot_freeze.json` 及两份 golden 二进制。`linked_slot` 将 program ID、链接区间、入口、ELF 摘要和同一份 freeze 摘要纳入 `package_hash`；外部 `packages` 仅用于定位，不授予身份。seal/load 缺少或替换 freeze 均拒绝；C039 消费两个已加载包前应执行 `verify_slot_freeze`。
- **实测**：A/B 分别使用 program ID 1/2、version 1，入口 `0`/`0x1000`；每份 text 144 B，无静态数据、栈、spill 或 scratch。两个程序占 ITCM 288/8192 B。每个 Context 的输入位于 Frame +0、输出位于 +1024，均为 32 B；覆盖区间止于 +1056，条带取整后保留 2048 B。C2 即使两个 Frame 的保留量全计入同一 bank，仍剩 59392 B 用户容量。
- **ISA 证据**：两个链接地址均由锁定 Spike 执行标准 RV32 指令，Nexus 扩展处理四种控制 helper。每份 36 条退休记录；`fmul.s` 的 `flags_delta=3`（UF|NX），输出 32 字节逐字节等于 `8..15` 的小端 i32。不是 full-core RTL 数值对拍，也不宣称 C039 安装或 C041 gate 已完成。
- **验收结果**：G1 v5 通过，contracts 1416 passed，W5 151 passed，W7 230 passed，sources 57/57；validator 673 passed、1 skipped。真实 helper issue adapter 在 C1/C2 均通过 403 项检查，13 个 RTL 变异均在编译后由运行断言检出。容量越限、地址重叠、身份冲突负例均通过；两个独立输出目录中的 freeze、ELF 和封印包分别逐字节一致。
- **证据**：`out/coral_nexus/C038/attempt-001/C038-evidence.tar.gz`，SHA-256 `77e8aa66278f92abd2d8d6077483b3155dea2161527652dba1be1a286be4f931`。取归档内 `final/package/`；A/B 的 `package_hash` 分别是 `35f04ce92506db927d3edf37e05f293d4b41e4042d00d43bee1ca5622b490b98` 和 `15d26c28c3d6f7447f19378d3064ae58322e6b829e1c2028233a7dc62e2a85bf`。
- **C039 当前输入（替代 attempt-001 中的镜像）**：`out/coral_nexus/C038/attempt-002/C038-kernel-evidence.tar.gz`，SHA-256 `d5e11944fbf08fdda1b8751bc28c57f9e8370e771ee90e158c222298e7040832`，取归档内 `package/`。`lui t0,0x800` 加载最小正规 FP32 数 `0x00800000`，不再依赖次正规输入；A/B 实跑仍各退休 36 条、乘法报告 UF|NX，输出逐字节匹配。新包 hash 为 A `f062e954f3523106ec5fe8ee5729d37d419b1c68ed88d47f0aebea5e9d3f8bdc`、B `1cf65e4510afb7802601d7eba2495e3ccbc26e20a281a6f1cb14ba8b3ca4829d`。W5 152 passed，W7 230 passed；归档内 `mutation.log` 记录去掉 `_check_scalar_launch` 后，对齐的输出偏移 1024→1028 未被拒绝，恢复后回归通过。

<a id="c039"></a>

## C039 — 真实程序安装、引用与多 slot 驻留

- **任务**：W5-04
- **前置**：C025, C030, C035, C037, C038
- **建议 commit**：`feat(coral-image): real program install, reference counting and multi-slot residency`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.4（W5-04）；C030 `l1_program_port.sv`；C024 program_service；C038 sealed package；`V/runtime/program_table.py` 基线（现 analytic-only 语义）。
- **修改边界**：H（新 `H/rtl/w5/install_service.sv` + tb：四步 pull INSTALL 头→READ_REQ→READ_RESP→INSTALL_ACK（实测 hash/长度+本地句柄），有界 FIFO/分段背压，校验失败即 fault 无半驻留）；V（`program_table.py` 演进：pending install 记录、引用计数全局一份、累计容量账本、多 slot 位图、epoch；`V/tests/test_w5_residency.py`）。**范围限定**：本卡＝install module + 真实 program_service 合测（安装/引用/多 slot/失效），含真实 program fetch probe（取指端口读回 bytes 与 image 比对），不含 full core 执行；"运行 A 中安装 B"的真实并存执行归 C040/C063。**本卡先于 C041**。
- **实现步骤**：
  1. Group 驻留管理器状态机 `ABSENT→PENDING_INSTALL→RESIDENT`；invalidating 串行点后无新热命中。
  2. Tile 安装服务 RTL 消费 C030 端口；不占数据 Arena/MSHR/credit（RES-17/18）；Host 上传链：上传发生在 **cosim prepare 阶段**（场景驱动把 image bytes 写入 Python HBM source 区并登记），`cn package` 只做构建→资源复核→封印产物，不写运行内存。
  3. 冷→热→身份变更→单 Tile 失效→group 复位逐态（以 install/fetch probe 与 program_table 状态观测，非 full-core 运行）；warm＝零 Tile 外部 text 字节（边界计数器；local fetch 与 descriptor patch 合法，RES-10 口径）。
  4. 场景 `H/verification/scenarios/t58_cold_warm.yaml`：显式两个 package 引用、期望 READ_REQ 计数与 slot 位图终态。
- **验证**（本卡＝unit tb + program_service 集成 case；full-core 冷热并存执行归 C040/C063；`cn cosim` 完整真实 Tile target 由 C040 启用）：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit"
  python -m pytest pipeline_validator/tests/test_w5_residency.py -q
  ```

  正例断言：install A 完成后 install B（不同 slot）互不干扰、同映像提交只加引用共享完成点、热命中 READ_REQ=0、fetch probe bytes 与 image 逐字节相等；负例：warm 改写 resident text→拒、patch 越出 patch_mask→invalid descriptor fault、INVALIDATING 中提交→不命中、累计超容量→有界等待或拒绝。

- **通过/交接**：正负例全过 + `assert_l2_closed`；消费者：C040（顶层安装接线）、C041、G4 C063（多映像冷热/失效扩展）。

### C039 交接：PROGRAM 安装与取指

- `prepare_programs` 先核对 T58 指定的 C038 attempt-002 双包和公共 freeze，再将各 144 B 的可执行段分别上传到 Group HBM 的 `0x300000`、`0x301000`。两份包身份不同，text 的 SHA-256 相同；ACK 校验的是实收 text，不是 ELF 或外层包的摘要。
- `ProgramResidencyManager.acquire` 对同 Tile、同身份的 pending 请求只发一个 INSTALL。引用和完成点由 Group 统一持有。无引用不等于驱逐：显式失效后不再命中，待真实 `INVALIDATE_ACK` 才回收 slot。旧 epoch 回复不能完成新事务；纯 Python 的估算延迟不作为安装证据。
- T58 使用真实 Group、HBM、`ProgramService` 和 Verilated `install_service`，经 C030 读回 SRAM 字节。A 冷装 3 次请求、144 B，A 热命中 0 次、0 B；再装 B 后两 slot 位图为 `0b11`，仅失效 A 后为 `0b10`，Group reset 后为零。提交到 C030 时故意翻转字节的变异能通过传输阶段摘要校验，但在独立取指对比处失败。
- **C040 接线边界**：以 Loader 核对的地址、长度及 text 摘要提供可信 setup；执行必须消费有效的本地 handle 和 `fetch_allow_o`，不能把 SRAM byte-valid 或“已收到安装头”当作可执行。测试中的原始 SRAM probe 可在 gate 关闭时观察物理字节，不代表 UCE 获准取指。本卡未执行完整 Coral Core。
- **验收**：W5 **197 passed**；C2 实时联仿的 9 组序列均通过，最终 `l2_objects=[]`、`credits_hold=true`；独立 C1/C2 安装 bench 各 277 项检查通过，8 个安装 RTL 变异和 1 个联仿读回变异均在编译成功后由运行断言检出。W1 45 passed，contracts 1416 passed，G1、sources 通过；validator 回归 716 passed、1 skipped。最终 gate 拒绝错误 handle 后的取指，T58 覆盖 A/B 每条 fetch line；这两项以最终注册 W5 运行为准。
- **证据**：`out/coral_nexus/C039/attempt-001/C039-evidence.tar.gz`，SHA-256 `f09a310a74e7fc00e4082fdde2c457969c12f9bfb648a8d8c97ea06291d38749`；`residency-cosim.json` 记录实际读请求数、传输字节和逐步驻留位图，非性能测量。

<a id="c040"></a>

## C040 — 完整 oneTile 标量顶层与原生返回链

- **任务**：W1-03, W2-04（顶层集成部分）
- **前置**：C028, C031, C032, C034, C036, C039
- **建议 commit**：`feat(coral-top): full oneTile scalar top with native retire chain and real cosim entry`
- **输入/先读**：`../implementation/W1_Boundary_Cosimulation_Plan.md` §9.2（真 top 封装）；`../implementation/W2_Context_UCE_Plan.md` §8 步骤 6（EXEC_DRAINED 判定）；C026–C039 全部产物 hash；W2 为顶层集成 owner、W1 提供接口。
- **修改边界**：H（`rtl/top/coral_tile_scalar_top.sv` 必须实例化 C026–C028 改造后的实际 Coral Core、ALU/浮点/乘除/取指/退休链，接 C031/C032/C034/C039 的 LSU/MFE/L1/安装/事件端点；不是仅把若干账本模块拼成空核）。`sim/cabi/BUILD.bazel` 链真 top 产出 `libcn_cosim.so`，注册完整 `build`/`cosim`。V（`cosim/run.py`、`incomplete.py` 与真实 RTL backend，按命令合同传播 PASS/FAIL/INCOMPLETE/异常）。
- **实现步骤**：
  1. 顶层组装 + `bp_begin` 读 `cn_layout.json` Tile top 端口映射；P0–P3 经真 Verilator top、P4 归 Python `simulator.py`/`tile_group.py`。
  2. 原生返回链接线：EXEC_DRAINED（RetirementPartitionBank 空+launch 完成计数+W6 投影空闲）→RETIRE_READY→RETIRE 授权→本地回收→TASK_COMPLETION→C035 协调器清剩余父资源；per-Context retire 流原生导出（供 C041 oracle 逐条比对）。
  3. verdict 三态：协议 fault 走 Group fail-stop 排空（完成且账本清零→FAULT）；真 crash/无 `run_end.json`/credit 破坏→INCOMPLETE（`incomplete.py` 落残留 pending set）。
  4. smoke 场景 `H/verification/scenarios/one_tile_scalar_smoke.yaml`：引用 C038 golden 用例——显式 binding、输入 bytes＝8×i32 1..8、**期望输出 bytes＝8×i32 8..15（逐字节判据）**、期望 retire 数与终态、`--rtl-tile-mask 0x1`；run 落 `$EVIDENCE/cosim/manifest.json`（run 级 receipt，含 RTL top hash/golden hash）。
- **验证**（`cn build`/`cn cosim` 自本卡启用）：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn build --config "$C2" --out "$EVIDENCE/build"
  cn cosim --scenario "$H/verification/scenarios/one_tile_scalar_smoke.yaml" --backend rtl --rtl-tile-mask 0x1 --config "$C2" --out "$EVIDENCE/cosim"
  cn unit --suite w2 --config "$C2" --out "$EVIDENCE/unit"
  ```

  断言 `report.json`：`evidence_tier=="one_tile_rtl"`、`bp_status.fatal_code==0`、credit_ok、message_seq 完整、`unclosed==[]`、**输出 bytes 与 golden 逐字节相等（仅 completion/counter 不足为过）**；负例：断开 RETIRE 授权的 mutation 必须使 run 判 FAIL/INCOMPLETE 而非 PASS。

- **通过/交接**：真 oneTile smoke 全链 PASS（至少一条 `one_tile_rtl` 实际成功 run）；消费者：C041（C1/C2 闭环）、G3/G4 各 -05 批。stub 版仅 unit，本卡后任何 final 证据引用 stub 即 FAIL。

### C040 拆分（2026-11-26，用户确认）

前置核查发现以下 4 个接线缺口，此前各卡都未交付。C040 因此拆成 5 张有序子卡；每张须独立通过 RTL tb + 行为 mutant + 注册 suite 验收并单独 commit。只有 C040e 通过，才算 C040 完成。

| 子卡  | 缺口（代码证据）                                                                                                                 | 交付                                                                                                                                                                                              | 验收要点                                                                                                                    |
| ----- | -------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| C040a | Tile 侧 CTRL/EVENT 准入、退休端点此前仅有 unit-only stub；C035 只对 stub 验收。                                                  | `rtl/w1/tile_ctrl_endpoint.sv` 驱动真实 `arena_ledger`、`terminal_store` 和 `reset_endpoint`，发出 ACK、`RESOURCE_UPDATE`、`RETIRE_READY`、`TASK_COMPLETION`；C ABI 与 stub 的 `cfg_*` 引脚解耦。 | 同一份 Python `AdmissionCoordinator` 比对接受集、补偿终态和 `unclosed`；mutant 覆盖旧 Arena 代、提前 RETIRE、FINAL 重执行。 |
| C040b | Core 的 `CsrAddress.safe` 把 `0x7d0–0x7d3` 判为非法；`scalar_helper_issue.sv` 与 Core 之间没有通路。                             | W2 patch：dispatch 将这 4 个 helper CSR（只接受 `CSRRW x0` 和 `CSRRWI x0` 两种 carrier）连同 owner、op_seq 与 rs1 导出到 Core 外部端口，按 helper 的 ready/rsp 背压与退休；其他 CSR 路径不变。    | Scala spec + Core elaboration；mutant 覆盖 helper 未 ready 即退休、rd≠x0 被放行，以及 park 后仍发射。                       |
| C040c | 上游 `Lsu.scala` 走 DBus/EBus（下一拍固定响应、单 SuperSlot），而 C031 的 `lsu_mslot.sv` 是带 owner 的 request/completion 接口。 | W4 patch：Core LSU 的标量访存请求与写回改走带 owner 键的外部端口，在顶层接到 `lsu_mslot`。                                                                                                        | 同 PC、同 rd 的双 Context load/store 由 `RetirementPartitionBank` 独立退休；mutant 覆盖 owner 键错配与 credit 早释放。      |
| C040d | `mfe_top.sv` 使用私有 `local_mem[1024]`，`lsu_mslot` 使用 `l1_bank`；MFE 写入的字节 Core 读不到。                                | MFE local 腿改接 `l1_bank` 请求端口，删除私有 `local_mem`。                                                                                                                                       | 重跑 C032 全部 mutant 作为回归；新增“MFE L2→L1 写入后 LSU 读同一 bank 字节”的联测。                                         |
| C040e | 无顶层、无 `libcn_cosim.so`，也没有 `cn build` 和 `cn cosim`。                                                                   | 按本卡原文修改边界与实现步骤交付。                                                                                                                                                                | 按本卡原文验证与通过条件验收。                                                                                              |

### C040a 交接：真实控制端点

- **已验收，限 module-unit**：`tile_ctrl_endpoint` 实例化真实 C029 Arena/Frame、C033 终态和 C034 复位 owner；本地回收走实际 `l1_bank` invalidation。`libcn_ctrl_endpoint_unit.so` 不含 Core，不是 `libcn_cosim.so`，不能作 oneTile/CS1 执行证据。程序就绪、engine drain、phase 和 STOP 是明确的单元输入；不声称执行了数值 kernel。
- HOLD/BIND 不执行；FINAL 的真实 COMMIT 完成且 ACCEPTED ACK 对外 fire 后才登记 Task。已提交工作在 FREEZE 后仍能登记以完成取消，执行与新 phase 始终受冻结门约束。取消/故障排空不依赖一条从未执行的 `TASK_RET`。
- W6 owner 的 ready 由**外部 wire fire**驱动，不由 FIFO 入队冒充：`RETIRE_READY`、phase 和 reset ACK 均保留到真正交付。重复 FINAL 不重做 COMMIT；DRAIN/FINISH 只消费一次；ledger 的提前拒绝也会结束记录流；外部 fault 无竞争时同样被可靠接收。
- C1/C2 实际 RTL 正例及 3 个行为 mutant 通过。真实帧另经生成的 Python codec 解码，验证 message sequence 和容量/slot/control 等待原因；ACK 的可选 `wait_reason` 使用 ordinal+1，0 专用于 NONE。
- `test_w1_c040a.py` 两项 pytest 通过，已注册 W1。C1 的 5 个、C2 的 7 个 live Group 场景经同一 C ABI 和 `AdmissionCoordinator`，比较正常、FINAL 前/后取消、真实拒绝的 HOLD、R=1/2 及 slot 复用的接受集和 `unclosed`。输入缩为 128 B，仍持有真实 L2 pin/R；FINAL 前先退父资源、控制票据等到 `COMPENSATED` 才关闭。C ABI/协调器直接调用方另有 11 项通过，工作树 `sources verify` 通过，未改上游。
- 证据：`out/coral_nexus/C040a/native-accept-q7QoYs/C040a-evidence.tar.gz`，SHA-256 `7d660c0bf368f324a7584b89a0660f271efe0df188b9ec77f4f54faed93fd2f7`。包含源码快照、C1/C2 库、真实收发记录、原始 mutant 日志及调用方收据；G1 v6 seal 未变。
- C040e 用户已批准另行升级 **C ABI v2**：仍保留 8 个函数，通过可信 setup 和 collect sideband 携带真实 install handle、原生退休记录；G1 wire v6 不变。本子卡不提前声明该接口或完整 oneTile 已完成。

### C040b 交接：Core helper CSR

- **已验收，仍非完整 Tile**：W2 `0405-helper-csr-export.patch` 与 `NexusHelper.scala` 从实际 dispatch 导出合法 helper carrier、真实 rs1/uimm 和 native owner；CSR 地址及 verdict 消费生成的 C017/C038 常量。非 helper CSR 路径不变，旧 CoreAxi/CoreTlul wrapper 对 helper 显式回 FAULT，不假报成功。
- ready/rsp 的实际握手决定 native lane/ROB 消费，readiness probe 不能代替握手。rs1 使用原 RF 的同拍 write-forwarded `rwdata`；修复了先呈现旧 0、背压后变为 1/4 的真实 operand 不稳定。
- WAIT 的 PARK 只在 W6 wait projection 已出现再释放后唤醒；Task STOP 阻止年轻指令，STOP 本身仍经真实分区 ROB 退休，随后才可能 `execDrained`。每个 Context 的返回 owner 来自该分区的实际 dequeue，不由 PC 或计数器猜测。
- 注册 W2 定向 runner 的 **3 项 pytest 通过**：7 个 Scala 场景、3 个行为 mutant，以及 Core/CoreAxi/CoreTlul 三个 elaboration。覆盖同拍操作数、其他算术/CSR 不变、非法 carrier 的真实 trap、背压不提前退休、park 与 C1 降级；C1 elaboration 仍有单元素 Vec 索引宽度提示，不称为零警告 lint。
- 证据：`out/coral_nexus/C040b/final-RzqBkN/C040b-evidence.tar.gz`，SHA-256 `34849dfe42bf84204f442a192f8bc7111e2e363a190476470c6dad2ea7823b50`。含前后相同的源码摘要、ScalaTest XML、实际 mutant 断言和 elaboration 日志；作用域内 hooks 通过。

### C040c 交接：Core 的 owner-tagged LSU

- **已完成定向原生验证，仍非完整 Tile**：`externalScalarLsu` 是 elaboration 选项；Core/SCore 的标量访存经 `NexusScalarLsu` 导出 C031 request/completion，不再假设 DBus 下一拍响应。旧 Core wrapper 保持原路径；本卡的 G2 scalar 变体关闭 RVV/VME，legacy 数据总线闲置。
- 每个 Context 的有界记录保留原始 native owner，完成按完整 Context/generation/op_seq/subop 匹配，写回交给原 RF/ROB，不按 PC 或 rd 猜 owner。外部请求目前按 Context 保守串行，不能据此声称 MSHR 吞吐或器件性能。trap 退休的反馈使用寄存状态，避免 ROB→writeback→ROB 组合环。
- 实际 Core→C031 `lsu_mslot`→真实 `l1_bank`→原生 `RetirementPartitionBank` 的 C1/C2 用例通过：同 PC/rd 的 load/store 分属独立 Context；C1 有 21 个真实请求和 27 条原生退休，C2 为 42/54。Context 0 的首个请求被背压时，Context 1 仍完成；读回和 `+7` 的 GPR 结果逐一校验。owner 错配、credit 提前释放和不归还 credit 三个 mutant 均由运行失败检出。
- 修复 `FLOAT_H` 写回丢失 NaN-boxing 的回归，与上游 F2 路径一致；独立 LSU RTL 用例验证两个 half 值和一个完整 32-bit 值，共 3 个结果。它是显式 completion 刺激，不冒充浮点算术或完整 Core 执行证明。
- 注册 W2 runner 的原生阶段、helper 调用方和 C1/C2 production Core emission 成功。Python 汇总最初因生成 C header 的双空格误报；改为解析 `#define` 的值后，`check_evidence` 对同一份 XML/日志/头文件复核 PASS，未重复耗时仿真。原始失败日志与修复后的 grader 一并保留。
- 证据：`out/coral_nexus/C040c/final-6Z3FXi/C040c-evidence.tar.gz`，SHA-256 `e6d57377a75c4ca4997805239e7632e0f0acab55dc6a0b2e2a3d38cc52509dba`。包含 22 份匹配原生运行前后摘要的输入快照、所有 mutant XML/日志、浮点加载检查和生成的 Core/参数头。C031 的第二 SPM requester/invalidation 接口随本卡作为后续共享 L1 的前置落地；MFE 迁移归 C040d。

### C040d 交接：MFE 与 LSU 共用物理 L1

- **定向 RTL 联测通过，仍非完整 Tile**：删除 `mfe_top` 的私有 `local_mem`；MFE local 腿经 `mfe_l1_port` 连接 `lsu_mslot` 内同一份 `l1_bank`。Frame placement、Context/Arena generation、权限、范围和逐字节 validity 均由真实端口检查，不能用独立数组或 host 写入伪造 LSU 可见数据。
- 第二 SPM requester 位于 scalar record/credit 账本之下，按 Context 仲裁并锁存 holder，直到真实 finish ACK 才释放；MFE 不占 scalar RF/ROB credit。退休 invalidation 作用于这份共享 bank。取消只允许撤回同一事务尚未接受的 local 请求，已接受工作仍须完成排空。
- `test_w4_c032.py` 与 `test_w4_c040d.py` **2 项 pytest 通过**：C1/C2 正例、C032 的 11 个 mutant 和共享 L1 的 14 个 mutant 均由实际 RTL 行为检出。覆盖 MFE 写入后 LSU 读取同一 bank 字节、双向传输、仲裁进展、持有者隔离、未初始化读取、失效及取消；未以完成计数代替数据对比。
- 证据：`out/coral_nexus/C040d/final-FvHG7G/C040d-evidence.tar.gz`，SHA-256 `624bc8ce2441198596a8088378ef2d8128347e8326b2bccb1e38d0c576cb4e9b`。含原始 build/run/服务日志、返回码、C1/C2 正例可执行文件和 48 份匹配输入摘要的源码快照。按 C040c→C040d 顺序提交；完整 oneTile 与 C038 golden 仍由 C040e 验收。

<a id="c040e"></a>

### C040e 交接：完整 oneTile 标量顶层与原生返回链

**C040 已验收关闭。** oneTile smoke 和两个负例的实际裁决见下；最终注册套件 W1、W4、W2 均通过。此结论不包含 C041 的多 Task 闭环或 CN-G2 门。

- **真 oneTile smoke 全链 PASS（1192 cycles）**：`coral_tile_scalar_top.sv` 实例化改造后的实际 Coral Core、取指/退休链与 C031/C032/C034/C039 的 LSU/MFE/L1/安装/事件端点；`cn build` 产出 `libcn_cosim.so`（Verilator 真顶层），`cn cosim` 驱动 `one_tile_scalar_smoke.yaml`：输出 bytes 与 C038 golden 逐字节相等（`bytes_equal: true`）、恰好 36 条原生退休记录、`fatal_code==0`、credit 守恒、message_seq 完整、`unclosed==[]`，run 级 `manifest.json`（RTL library/config/golden sha256）+ `report.json` + `run_end.json` 封口完整。verdict `PASS`，evidence_tier `one_tile_rtl`。
- **顶层集成三个真实 RTL 根因，逐一修复（非语义绕过）**：(1) `ibus_fetch_adapter` 对 park/终态 Context 的越界预取永不响应造成死锁——改为未授权 offer 本地返回全零取指数据（若被执行则为非法指令；park Context 按陈旧性丢弃），Core 不再永久卡于 staged 请求；此路径不是 MEMORY body 的 ceil8 分帧；(2) `terminal_store`/`tile_ctrl_endpoint` 的 phase probe 此前是 valid-gated 握手投影，Core ownerReady 提示与握手互为因果死锁——改为 presentation-independent 探针（LS_RUN、无失败 latch、无 owed byte），实际接受仍由握手决定；(3) tile top 的 `w4_old_inflight_i` 极性反转接线（`no_old_inflight` 直驱负逻辑端口），DRAIN 永远观测“仍有在途工作”——按端口语义修正。
- **wire ABI 修复**：`mem_bridge` 与 transport peer 的 MEM_REQ WRITE body beat 改为 frozen ceil8 精确长（Python `beat_payload_bytes` 权威），取消错误的 32-byte slot minimum 补齐；末拍超长会泄漏越过精确长流并踩坏下一帧。
- **负例验收成立**：`one_tile_scalar_retire_disconnect.yaml`（断开 RETIRE 授权）run 判 `INCOMPLETE_TIMEOUT`——kernel 完整执行、36 条退休全部原生退役、Tile 无 fault，但授权链断开使 closure 永不完成，绝非 PASS；`one_tile_scalar_bad_digest.yaml` 判 `FAULT`（fail-stop 排空完成）。负向注入经 scenario contract 声明式驱动（`inject.suppress_retire_authorization` / `corrupt_program_text_byte`）。
- **归因更正**：`853f1ce72a` 的提交说明及本节先前将 C040a live Group 的 `DUT_FATAL` 称为“既有 C035 缺口”，该结论错误。只换回三个 RTL 文件，没有隔离同次变更中的 Python/C ABI。实际原因是 C040e 新增的 `sync_run_start` 向无 Tile top 的控制端点单元发送 `GATE_NOTIFY`；端点将其转发，单元的未消费帧 guard 因而正确报错。修复通过 `TilePort.gate_notify_consumer` 声明接缝，`GateWakeCoordinator._queue_notify` 同时约束冷同步和状态切换广播；C040a `ControlPort` 声明无消费者，未放松 RTL guard。
- **L1/L2 权限隔离**：真实 `ctrl_fwd_consumer.gate_q` 仅由 L1 通知更新，L2 通知仍被消费但不能打开或关闭 L1 issue gate。注册 W2 的 `test_w2_c040e_gate_consumer.py` 对实际 RTL 验证 C1/C2，以及 L1 开/L2 关和 L1 关/L2 开；忽略 level、反转 state、错误采用 L2 权限的三个 mutant 均在编译成功后被执行断言检出。
- **证据目录单次使用**：`run_cosim` 在执行前拒绝非空 `--out`（exit 3），`write_incomplete` 拒绝与已有 `run_end.json` 或诊断并存；修复此前只有 docstring、没有拒绝逻辑的问题。所有本轮运行使用新目录，归档核对封印摘要且拒绝 PASS/INCOMPLETE 混合目录。`test_cosim_run.py` 已补入 W1 注册列表；删除了仅检查 Python 源码字符串的 suppression 测试，保留实际断开 RETIRE 的联仿负例。
- **定向复核（`8f13ace76b`）**：78 项 pytest 通过，另有 1 项 C040a live Group 测试通过（C1 五个、C2 七个真实单元场景）。新库正例为 1192 cycles、36 条退休、输出逐字节相等；断开 RETIRE 得到 `INCOMPLETE_TIMEOUT`，坏 digest 在 700 cycles 得到 `FAULT`，复位后无残留。这次定向复核不是全量回归。
- **本轮证据**：`out/coral_nexus/C040e/followup-gRxAVT/C040e-followup-evidence.tar.gz`，SHA-256 `967986b7f29dd0d3b32f88ac18823f70371786d9f55afcac5456a09680ad9732`。包含新库及构建元数据、C1/C2 live Group 与 gate mutant 日志/返回码、三条联仿裁决、封印核对结果、实际执行源码快照及后续无行为变化的静态修正快照；新库 SHA-256 为 `3d10c5d4bc64a29fcff2a70527ec93fe32725ebdcde9abdc7e8b2a2738170de8`。初次归档 `out/coral_nexus/C040e/final-drgmt1/C040e-evidence.tar.gz`（SHA-256 `2b7501a301158f69d0f73989343c76016f08f314a55c73ae2609488481defaa3`）保留为历史证据，不代替本轮修复后的验收。C ABI v2 与 G1 wire v6 未变。
- **最终注册回归**：对 `cs1_c2.yaml`，`cn unit --suite w1` **126 passed**、`--suite w4` **40 passed**（`attempt-002`），`--suite w2` **24 passed**（`attempt-004`）。三个注册入口均返回 0；最终 `pre-commit run -a` 返回 0。W1/W4 记录的输入摘要与最终快照一致，W2 运行前后的输入摘要匹配。
- **W2 修复与判据**：C028 dispatch-prefix 与 C027 CSR-config 两个无 helper owner 的 harness 显式返回 `FAULT`，不再因未驱动的 `ready/rsp` 而在 elaboration 阶段失败。C040b 从 materializer 的成功收据确认 `0405` 已应用，不再要求能从后续补丁覆盖过的工作树单独反向应用 `0405`。先前的工具退出、elaboration 失败均不计为 mutant 被检出。
- **完整回归归档**：`out/coral_nexus/C040e/full-regression-vxomUZ/C040e-registered-regression.tar.gz`，SHA-256 `9bef9d46edc2b917d240badf0fc10296aebffdd04d1c7350709cae0d3c24a05c`。内含注册套件 `summary.json`、命令返回码、执行日志、已验证源码快照及失败 attempt 的诊断；oneTile 库及运行封印仍引用上一份 `followup-gRxAVT` 归档。

<a id="c041"></a>

## C041 — C1/C2 标量闭环与 CN-G2 门

- **任务**：W2-05, W7-03, W7-06（G2 子集）
- **前置**：C040, C038
- **建议 commit**：`feat(coral-verify): C1/C2 native scalar closed loop and CN-G2 gate`
- **输入/先读**：`../implementation/W2_Context_UCE_Plan.md` §9（W2-05 全节）；`../implementation/W7_Verification_Trace_Plan.md` §8（C1–C3 checker 子集）、§9（T 矩阵 G2 适用行）；C021 oracle、C038 sealed kernel、C040 oneTile top。
- **修改边界**：H（`H/verification/unit/w2/nativescalar_c{1,2}.c/.S`（c2 两 Context 独立 ELF、共享只读 code/rodata、独立 stack/data）、`W2_05_native_loop.py`（oracle 逐条 retire 对拍+终态 byte 比对）、场景 `H/verification/unit/w2/scenarios/nativescalar_c{1,2}.yaml`（显式 ELF/binding/seed/期望终态）；checker `H/verification/checkers/{c1_format,c2_partial_order,c3_conservation}.py` + `runner.py` G2 子集；`cn.sh` 扩展 `gate --stage G2`）。V 侧不动数值 oracle。
- **实现步骤**：
  1. c1/c2 分别构建与各自 target 匹配的 sealed 包，不能将 C2 manifest 直接喂给 C1。scalar 用例覆盖原核 ISA 子集与 C038 明确字节样本；c2 两 Context 使用不相交可写区，同时覆盖共享只读 code/rodata。
  2. 对拍：oracle per-lane retire_record（pc/inst/rd_wr/trap/flags_delta/ctx_key）与 RTL per-Context retire 流逐条比对 + 架构终态（RF/CSR/内存字节）比对；Python validator 只查 abstract contract 节点，不当指令 oracle。
  3. 现象级断言（设计 §8 表口径）：同 PC 两 store、同寄存器号跨 Context 不阻塞、oldfetch 拒收、partial accept 无变形、flags-clear 终值恰 younger delta、A 头延迟 B 独立退休；负例 patch（`patches/w2/mutants/0202-pc-key-store.patch` 等）必须被 case 检出 FAIL。
  4. checker G2 子集跑真实窗口（C1 格式/seq 唯一、C2 偏序含退休链/早释放链、C3 credit/Arena/终态守恒），负例注入（seq 断档/消费者早读/双重回收）先 RED 后 GREEN。
  5. `cn gate --stage G2`：先从 C040 smoke、C038 package、c1/c2 各 run 的 `manifest.json` 取 receipt，显式写入 `$EVIDENCE/gate/inputs.json`（路径+sha256+检查类型），再聚合 nativescalar_c1/c2 report + checker verdict 输出 `cs1_g2.json`；c1 与 c2 都过才 DONE（仅 c1 过=blocked）。
- **验证**：

  ```bash
  : "${EVIDENCE:?按总入口设置本卡新 attempt}"
  cn cosim --scenario "$H/verification/unit/w2/scenarios/nativescalar_c1.yaml" --backend rtl --rtl-tile-mask 0x1 --config "$C1" --out "$EVIDENCE/c1"
  cn cosim --scenario "$H/verification/unit/w2/scenarios/nativescalar_c2.yaml" --backend rtl --rtl-tile-mask 0x1 --config "$C2" --out "$EVIDENCE/c2"
  cn gate --stage G2 --out "$EVIDENCE/gate"
  ```

- **通过/交接**：oracle 逐条对拍 0 差、终态 byte 相等、负例 mutant 全被检出、`cs1_g2.json` 全 PASS 且 **blocked 清单必须为空**（任何 G2 BLOCKED 即 gate 不通过；缺失前置按退出码 2 上报 parent 处置，不放行 DONE）；场景文件名为稳定确定名 `nativescalar_c1.yaml`/`nativescalar_c2.yaml`（已与 G3 页约定为回归引用），golden bytes 即 C038 golden 用例；CN-G2 门**不等全 CS1 完成**（4-Tile/mixed 归 G4 C065）。消费者：G3 入口 C042/C047；W2-05/W7-03(G2 子集)/W7-06(G2 段) 的原任务 DONE 以总计划 master §8 关闭表（更晚消费者门）为准，本卡完成不自动等同原任务 DONE。

### C041 已知前置：mfe_top 绑定表无 per-Task 释放

**代码事实**（2026-11-28 核查）：`mfe_top.sv` 的 `bind_live_gated[]` 仅在 `rst_n=0` 时清零（L449-451），`bind_ready_o` 在 `(id, generation)` 与既有条目重复时拉低（L254-260，`bind_dup`），且没有 per-Task/per-owner 释放路径。`admission.py:_build_launch_binding` 为每张 ticket 从 1 重新分配 wire `binding_id`（`ids.setdefault(slot, len(ids)+1)`）。C040e 单 Task/Context 场景不触发死锁：`context_launch_generation` 是每次 Context 准入单调递增的计数器（`_next_launch_id`，tile_group.py:308/2227），两次 Task 不共享同一 `(launch_generation, slot)`，L2 分配 generation 不同。**但 C041/C063 同 Context relaunch**（旧 Task 退休后同 slot 重新发起、或跨 Context 共享同 L2 view）将向 `mfe_top` 提交与既有条目 `(id,generation)` 冲突的绑定，`launch_ctl.LS_BIND` 永久停等 `bind_ready_i`。

**C041 前置修复**（不接受 Task 间 reset）：`mfe_top` 增加绑定 owner 键（`(id,generation)` → 持有 Context/owner）；绑定释放挂在**已有 drain 链完成**（`launch_ctl.mfe_inflight` 归零，即 `mfe_top` 的 terminal 已通过 `term_ack_fire` → cancel tracker → `term_valid_o` 正常送达 `launch_ctl` 减计数，Core 的 `pendingLaunch` 降下，drain 完毕）之后的 matched local RETIRE 上，而非在 RETIRE 后另发新的 TERMINAL_ACK——`mfe_top` 从 `S_TERM` 退出走的是 MEMORY ACK 握手（`term_ack_fire`，L652），这正是 `launch_ctl.mfe_inflight` 减一的路径，是 drain 的一部分。`launch_ctl.LS_BIND` 对 `(id,generation)` 已被**同 owner** 持有的情况视为幂等跳过而非 stall（`bind_dup` 区分"同 owner 重装"和"跨 owner 冲突"）。负例：同 slot 第二 Task relaunch 在修复前 stall、修复后通过且首次 Task 的绑定释放可观测。

### C041 已知前置：launch_ctl 共享 setup 端口无 owner 检查

**代码事实**（2026-11-28 核查）：`launch_ctl.sv` 的 per-Context FSM 循环（L492-660，`for (int c = 0; c < CONTEXT_COUNT; c++)`）对四个共享 presenter 各只有一对 valid/ready：`placement_valid_o/placement_ready_i`（LS_PLACE，L516-531）、`bind_valid_o/bind_ready_i`（LS_BIND，L536-561）、`win_valid_o/win_ready_i`（LS_WINDOW，L567-593）、`alloc_valid_o/alloc_ready_i`（LS_ALLOC，L598-621）。同一次 always 求值内两个 Context 同时进入同一阶段时，后者的非阻塞赋值覆盖前者的 offer（`placement_context_o`、`bind_o.id`、`win_context_o`、`alloc_key_o.ctx.ctx_slot` 被最后写入者替换），但 ready/reject 到来时**两者**都消费该响应并各自推进——`placement_ready_i` 没有检查是哪个 Context 的 offer 被接受。C040e 单 Task 不触发；C041 C2 同时双 Task 将丢失先提交者的 setup offer 或让后提交者消耗不属于它的 ACK。

**C041 前置修复**：每个共享 presenter 锁存当前 owner（`placement_owner`/`bind_owner`/`win_owner`/`alloc_owner` 寄存器，offer 断言时写入 `c`），ready/reject 响应只推进 `owner == c` 的那个 Context；非 owner 的 FSM 保持原状态并等待 presenter 释放后重新 offer。或者（更简单）序列化 setup：只有一个 Context 能离开 `LS_IDLE` 进入 `LS_PLACE`，前一个到达 `LS_WAIT_INSTALL` 后才允许下一个开始。负例：C2 双 Context 同时准入，修复前至少一个 Context 的 placement/bind/window/alloc 数据被覆盖或 ACK 被错误消费；修复后各自独立到达 `LS_WAIT_INSTALL` 且 setup 数据与各 Context 的 endpoint 输入逐字段一致。

### C041 最终放行证据（CN-G2 PASS）

**C041 已闭环，CN-G2 门通过（`PASS`，exit 0）。** 五输入 [最终 G2 裁决](../../../out/coral_nexus/C041/g2-pass-qO4iMS/gate-pass/cs1_g2.json)
为 `verdict: "PASS"`、`blocked: []`、`errors: []`：

- **C1（`cs1_c1`）**：**7/7 场景全 PASS**（`P1`，`manifest_sha256` `a78a192d…`），覆盖 ADD7、relaunch、T-11 jitter、
  `flags_clear_slot_a`（41 条）、`oldfetch_redirect_slot_a`（38 条）与 `isa_subset_slot_a`（86 条），Spike 逐条对拍与 W7 C1–C3 均通过。
- **C2（`cs1_c2`）**：**12/12 场景全 PASS**（`P1`/`PN`，`manifest_sha256` `6b237620…`），覆盖全部双 Context 并发用例、
  `ab_flags_clear_dual_context`（82 条）、`ab_oldfetch_redirect`（77 条：ctx0 分支跳转 38 条输出 `x+7`、ctx1 直线 39 条输出 `x+111`）与
  `ab_isa_subset`（172 条，含 `start_cohort` 并发启动；修正原手算 `lui 0x80ff0` 借位误差为 `lui 0x81000` 后，8 个 lane 与 C021 自测向量和 Spike 逐位一致）。
- **全部 9 项定向负证据 `KILLED`**：W7 trace 变异 3 项（`seq_gap`、`early_read`、`duplicate_reclaim`）与 RTL 现象负例 6 项
  （`same_pc_store`、`independent_retire`、`partial_accept`、`banked_register`、`ordered_flags`、`old_fetch`）全部检出；
  其中 `ordered_flags` 保留原版 `0402` 单元 RED + 原版整机存活 + `0402b` 整机 Spike 定位 `op_seq=29` 三层证据。
- **`old_fetch`（T-07）两层证据**：
  1. **原版 `0303-pc-only-fetch`，`PerCtxFetchMux` 单元**：[单元回执](../../../out/coral_nexus/C041/g2-pass-qO4iMS/old-fetch-unit-v2/receipt.json)
     验证 `same PC identity is not accepted across redirects`。生产版 GREEN（`lane0_valid=false, stale_rejected=1`）；
     原版 `0303` RED（`lane0_valid=true, lane0_addr=0x100, lane0_inst=0x00028013, stale_rejected=0`，触发 `OLD_FETCH_STALE_SAME_PC_ACCEPTED`）。
  2. **伴生变异 `0303b-drop-fetch-epoch`，C2 整机 `ab_oldfetch_redirect`**：移除 `PerCtxFetchMux` 在 redirect 上的 `buf` 刷新与 `fetch_epoch` 校验。
     正反例均自然收尾且 W7 C1–C3 通过、对端 Context 1 保持 39 条直线退休与 `Y1=x+111` 不变；负例在 Context 0 的 `beq`（PC `0x10` → `0x9c`）后退休 27 条旧 epoch 顺序指令（PC `0x14..0x7c`，总计 65 条），
     Spike 精确定位 `ctx0_gen0` 的 `op_seq=5`（期望 `0x9c`、实测 `0x14`）且 `ctx1_gen0` PASS。
  3. **反向验证**：[old-fetch-ablations.json](../../../out/coral_nexus/C041/g2-pass-qO4iMS/old-fetch-ablations.json) 中，
     去掉 `old_fetch_unit` 或整行得 `BLOCKED/MISSING`（exit 2），借用 `flags_unit` 或删除 Spike 的 `op_seq=5` PC 差异均得 `FAIL`（exit 1）。
- **回归与静态检查**：G1 v8 `cn gate --stage G1` **8/8 PASS（exit 0）**；C041 覆盖套件 **779 passed**；
  全部 39 个修改/新增 Python 文件 `ruff check` 与 `mypy` 均零错误；`t11-unit`/`owner-unit`/`old-fetch-unit-v2` 均以最终 runner 重新采集并验证。

#### 阶段证据归档（历史记录）

**上一轮 T-06 / `ordered_flags` 阶段记录（历史保留）：** 当时五输入 [G2 裁决](../../../out/coral_nexus/C041/flags-close-jF9WAn/gate/cs1_g2.json) 为 `BLOCKED`（退出 2，`errors=[]`），C1 通过 5 个场景、221 条退休，C2 通过 10 个场景、694 条退休，定向负例 8 项 `KILLED`，仅余 `old_fetch` 与 `isa_subset`。以下保留各阶段原始测量与归档摘要。

**正例。** 经授权的 [G1 v7](G1_contracts.md#c041-g1-reopen) 只新增 `K-SCALAR-FLAGSCLR` v1，未扩展指令集或修改 C038 ADD7 镜像。C1 跑 41 条；C2 同时接受两个 Task，各跑 41 条。每个 owner 都先退休旧 `fmul.s` 的 `UF|NX=3`，第一次 `csrr` 读到 3；`csrrw x0,fflags,x0` 退休时替换为零，新 `fmul.s` 的 delta 为 `NX=1`，第二次 `csrr` 和最终 `fflags` 均为 1。Spike 逐条对拍、终态及 W7 C1–C3 均通过。

**负例。** 必须区分原版补丁的单元结果与整机结果：

- **原版 `0402-disable-csr-interlock`：单元检出，C2 整机存活。** 单元保持一条较老的 FP 未完成。生产 Decode 不接受本 Context 的 CSR 读，旧结果退休后再读为 8；原版变异却接受请求并返回陈旧的 0，定向断言 `ORDERED_FLAGS_READ_WITH_OLDER_FP_PENDING` 触发。整机另有 Scheduler 检查同一个条件；原版和生产版的 82 条退休记录逐字节相同，两者均通过 Spike。不能把单元 RED 写成原版整机被杀。
- **`0402b-stale-flags-read`：C2 整机检出。** 同时关闭 Decode 和 Scheduler 的 F 类读检查，不改变 FP 计算、清零或退休规则。Context 0 的第一次 `csrr` 在 edge 1315 发射，而旧 FP 到 1318 才退休；Context 1 分别为 1310、1313。Spike 只报告两个 `op_seq=29` 的 `x6` 写回错误：PC `0x74`、`0x1074` 都是期望 3、实读 0。第二次读、最终 `fflags=1`、每个 owner 的输出以及 W7 均正确。只看最终 CSR 或输出字节会漏掉这个缺陷。

**C2 捕获修复。** seed 41026 下，Context 0 在 cycle 1136 已收到 CTRL `FINAL ACCEPTED`，但 EVENT 的 Arena generation 还未到。这是两个独立通道的合法时序。观察器现在按实际 ACK 记录接受时刻和并发数，并按同一 Tile、Context generation 和 ticket 关联非零 Arena 回报；不补造 generation，不延后计数。回报缺失、owner 被替换或 descriptor 改变都不能产生成功回执。无需改准入协议或生产 RTL。

**回执与反向验证。** 证据根目录 `out/coral_nexus/C041/flags-close-jF9WAn/`。`physical-comparison.json` 按实际发射、退休和终态交叉核对。`ablations.json` 中，删除原版单元、原版整机或整机负例行均得 `MISSING`；替换原版库、借用 oracle/单元回执，以及只删掉一个 owner 的 Spike 差异并重新计算外层摘要，均被拒绝。定向 pytest **415 passed**，G1 8/8 通过。定向 mypy 仍报告既有 banked-register 和 T-11 路径的 29 个错误，不作为通过项。增量归档 `archive/C041-ordered-flags-delta.tar.gz`，SHA-256 `15b844c9babdeb60b8a5385d494deb4f949fda876681d833552a949bd810c8c3`；先恢复 `archive/base.sha256` 所列上一归档及其基础归档，再恢复此增量。

**前一轮 `banked_register`。** 五输入裁决 `out/coral_nexus/C041/bank-close-tM757z/gate/cs1_g2.json` 已给出 `banked_register: KILLED`；当时尚缺 `ordered_flags`、`old_fetch` 两项定向负证据。以下保留原测量和归档。

**`banked_register` 的两层证据。** 原版 `0203-tie-owner-const` 检查写回交给谁；整机 companion `0203b-shared-read-scoreboard` 检查一个 Context 是否等待另一个 Context 的同名寄存器。两者不可互代。

- **写回 owner（原版 `0203`）。** 同一条真实 MLU 路径接受两条写 `x5` 的 MUL。对 Context 1，生产版在两拍后写回正确乘积 `0x06260060` 并保留 `(ctx_slot=1, ctx_generation=677, owner_op_seq=499, subop_id=2)`；变异版乘积与 `rd` 不变，整个返回 tag 却为零。只有 `BANKED_WRITEBACK_OWNER_MISMATCH` 对应的定向失败计入回执，不把旧整机的 scoreboard 断言或仿真中止算作证据。
- **跨 Context 读依赖（C2 整机）。** 两份库使用相同的 A/B 程序、输入和 seed 41024。A 的真实 `lw x5` completion 从 edge 750 保留到 3750。B 在 1126 发射自己的 `lw x5`，从 1127 起呈现 PC `0x100c` 的 `addi x5,x5,7`。生产版在 1135 用本 bank 的同拍转发发射，在 1136 退休，写回 `0x80000000`。共享 RAW scoreboard 的变异版在 1135–3749 共 2615 拍内，B 的本地 `x5` 已就绪、A 的 `x5` 仍忙；B 的同一条指令始终在队首，每一拍都报告 `WAIT_OPERAND` 且计数器递增。3750 解除依赖，3751 发射。区分正负的是实际发射和每拍等待原因，而不是最终数据或仿真时长。

两次整机运行各退休 72 条，两个 owner 的退休内容和实际输出字节相同，Spike 与 W7 C1–C3 均通过。A 的 load 被保留期间，B 发射并退休的 8 条 `addi` 在正例中为 8/8、在负例中为 0/8；B 的 load 本身仍正常退休。另 8 个原有 C2 正例的原始发射流、退休流、架构探针和 W7 采样与上轮逐字节相同。

**反向复验。** 去掉原版单元回执得到 `BLOCKED`，去掉整机负例得到 `MISSING`；替换为异例的单元回执、Spike 报告或补丁和库均被拒。只在负例副本上把 edge 2442 的等待原因从 `WAIT_OPERAND` 改为 `WAIT_CSR`，重算 witness、重新封印并独立评分：72 条退休未动，Spike 和 W7 仍通过，但 grader 与 gate 均因 `CONTRARY_WAIT_CLASS` 不再计为检出。这是证据副本测试，不是新的 RTL 运行。

回执目录 `out/coral_nexus/C041/bank-close-tM757z/`：`owner-unit/receipt.json`、`measurement.json`、`single-edge-control.json`、`ablation.json`。定向 pytest 234 项通过；最终 gate 导入路径修正后，其直接调用方 57 项复验通过，`gate-replay/cs1_g2.json` 与原裁决逐字节相同。增量归档 `archive/C041-banked-register-delta.tar.gz`，SHA-256 `08e4282961b9bec5f036767fe1d0d0f8a0d22d5d8901ac8d1ce881f74e239498`；依赖的 T-11 基础归档摘要见 `archive/base.sha256`。

**T-11 正例。** 在 C038 的 scalar helper 发射端用场景 seed 扰动真实 valid/ready，并将 Context 0 第一条 `EVENT_WAIT 0` 保留 128 拍。从实际接受 PC 0 的边沿开始，逐拍跟踪原 fetch bank 中 PC 4、8、12 的指令，直到每条被按序接受并与自己的退休记录配对；未发射的 lane 不提供新的 owner 身份。C1/C2 的 Spike 与 W7 C1–C3 均通过。

| target |  seed | 接受 PC 0 的 edge | WAIT 保留区间（含两端） | 实际接受 WAIT 的 edge | 原生退休对拍 |
| ------ | ----: | ----------------: | ----------------------- | --------------------: | -----------: |
| C1     | 41015 |               717 | 718–845                 |                   846 |        36/36 |
| C2     | 41028 |              1114 | 1115–1242               |                  1247 |        72/72 |

两次运行在定向保留区间内分别观测到 70、66 次随机许可翻转；区间外分别有 4、6 次可用资源上的真实 offer 被 seed 拒绝，之后同一指令成功被接受。C2 的 Context 1 在 edge 1137–1241 退休 15 条。此前未启用 T-11 的 10 个用例，退休流、终态摘要、原始 issue 流以及 W7 wire/sample/probe 字节均未改变。

**T-11 负例采用两项缺一不可的证据：**

1. **原版 `0302-nonprefix-dispatch`，真实 Dispatch 单元。** 同一个 W2-03 用例、同一组四条指令，MUL 的 `ready` 与 `fire` 均为 0。在 beat 5，生产版只接受前两条（`fire_mask=0011`，lane 3 到 lane 0）；原版 `0302` 却消费四条（`1111`），触发定向断言 `T11_PREFIX_NONPREFIX_CONSUMPTION`。同一 filter 的 Bazel 返回码分别为 0、3；回执 `prefix-unit/receipt.json` 同时绑定原补丁、源码、物理采样和 JUnit。
2. **`0302b-held-suffix-deformation`，C2 整机。** 在同一 seed 41028 下，两次运行都在 edge 1114 接受未变形的前缀。变异从 edge 1115 起改变了 Context 0 后缀 PC `0x0c` 指令的 bit 20：`0x00728293`（`addi x5,x5,7`）变为 `0x00628293`（`addi x5,x5,6`）。WAIT 的真实握手仍在 1247；变形指令在 1257 发射、1258 退休。Spike 在同一 `(ctx=0, generation=0, op_seq=3, PC=0x0c)` 独立报告该指令差异；`x5` 写回与 `Y[0]` 均由 8 变为 7。正负例均正常收尾，各退休 72 条，W7 C1–C3 通过；Context 1 的 36 条退休和最终输出均未改变。

本轮目录为 `out/coral_nexus/C041/t11-dual-typB9D/`。`native-comparison.json` 从原始流独立复核上述对应关系；`ablation.json` 记录去掉单元回执后 `BLOCKED`、去掉整机负例后 `MISSING`、换入异例 oracle 后被拒。定向 pytest **181 项通过**。完整归档 `archive/C041-T11-dual-evidence.tar.gz`，SHA-256 `e32497a9538c1bbf07ebd1296aec7feaac37298f7fc4be701f3d656158c0abbe`。

**后缀变形不能掩盖错误出队。** 从接受前缀的下一拍到原后缀全部发射，检查器逐 lane 比对 Context 0 的实际 fetch-bank `pop` 与其 dispatch 握手；对端被选中时不能用对端的 fire 给 Context 0 出队。首次发现变形只截断 payload 摘要，不停止出队检查。保留原始 `0302b` 捕获，重放仍为 `KILLED`。另取采样副本，只改 edge 1188 上 Context 0 的 lane 1 `pop` 位（当拍实际发射的是 Context 1 的 lane 0、1）；重算 witness、重新封印并独立评分后，72 条退休、Spike 差异和 W7 结果均未变，gate 仍因新增 `suffix_popped_during_hold` 拒绝该副本（`FAIL`，退出 1）。副本仅验证 checker，不是新的 RTL 运行。定向 pytest 102 项通过；证据 `out/coral_nexus/C041/t11-pop-THNcgJ/comparison.json`，基于上一归档的增量 `archive/C041-T11-pop-delta.tar.gz`，SHA-256 `2cfdcc70d4117d19a9165efd14025697648ac26b20c13c862dee3c06a6a048a3`。

**旧整机 `0302` 只作诊断。** 第 1103 个上升沿前，Context 1 的 PC `0x1000` 发出 `MFE_SUBMIT 0`：物理资源可用、seed 拒绝、adapter 未接受。正例四个 lane 均不消费；变异却消费四个 lane，触发 `C040b: a stalled helper consumed its native lane`。运行止于 Context 0 的目标窗口之前，没有完整 probe 尾记录、`run_end.json` 或负例 Spike 裁决，未计作上述任一项证据。诊断：`out/coral_nexus/C041/t11-final-1preCL/0302-observed.json`。

**T-11 复验。** 定向 pytest 146 项通过。对真实 C1 捕获去掉最后一个空闲 tick 并修正 trailer，全部 36 条退休仍在；capture 检查以 ABI 的 1272 个物理边沿拒绝这份仅有 1271 个采样的流。C1/C2 只交换原始 issue 流，host grader 也在写入评分前拒绝。两个目标从 post-tap SV 再生的 wrapper 均与仓库版本逐字节一致。归档 `out/coral_nexus/C041/t11-final-1preCL/archive/C041-T11-native-evidence.tar.gz`，SHA-256 `380222b0d505c66a7d9bc511e3b9f704e21227f8b3bbe53ceacb0c18c1a3baaa`。

**T‑02 同 PC 双 store：`0202-pc-key-store` 已检出。** 两个 Context 运行同一份 sealed B image（8 个共同 store PC，各 8 次 store）。将真实 LSU store completion 到 ROB 的交付延迟 32 个边沿，按 `(ctx_slot, ctx_generation, op_seq, subop_id)` 分别关联源、交付与退休。正例的 16 次 store 均在各自 completion 交付后退休；变异删去 ROB 项的 owner 比对但保留外层 Context 分区，导致每个分区各 7 次提前退休。例如 Context 0 的 `op_seq=7`（PC `0x101c`）在 edge 778 发射；更老的 `op_seq=4` 在 797 交付，该 store 在 798 退休，自己的 completion 直到 818 才交付。不能用同拍、跨代或较年轻 store 的交付作此归因。两次均退休 72 条，Spike、W7 与最终字节均通过；区分正负的是退休时序，不是结果数据。

**复验入口与归档。** `verification/unit/w2/c041_negative.py` 在锁定容器内分别重新采集 `0202`、`0501`，在 host 上独立评分；用同一补丁的另一份有效库替换 capture 库，或对已评分用例再次评分，均在写入前被拒（退出 3）。另 9 个不启用 store 延迟的生产用例，其退休流、终态及 W7 的 wire/sample/probe 字节与上一轮相同。定向 pytest：117 通过。原始证据、库、输入源码快照和五输入回执：`out/coral_nexus/C041/store-verified-aMeMu6/archive/C041-store-order-evidence.tar.gz`，SHA-256 `f9a8af804c16d7182f61f30cc607a4aad17ac4ba174524c6a55298a7d0a68e36`。

负例评分入口还要求原生 `cn_cosim_run_end/v1`、严格布尔 `controlled_completion: true` 和终态 `native_execution_capture` 报告。即使摘要匹配，其他 schema、字符串 `"false"`、其他报告类型或未完成 verdict 也须在写入前拒绝。最终入口定向测试 14 项通过；在新目录用原封不动的两份 `run_end.json` 和原始数据重新评分，未重跑 RTL、未回填摘要，两个定向负例及 G2 裁决不变。相对上一归档的增量为 `out/coral_nexus/C041/control-seal-GqmtRT/C041-control-seal-delta.tar.gz`，SHA-256 `e8fa5d273a825cc25e998e3182b1bab4238963e699c051ce5ea6f9ec40ecdb6e`。

**此前 `0203` 的整机中止仅作诊断。** 在生产版 A/B 和 B/B 中，按 `op_seq`、指令字及目的寄存器 `x5` 各配对 17 次，两者都含 16 对不同数据；每条写回均与其自身 owner 的 Spike 值一致。原版 `0203-tie-owner-const` 把 LSU/MLU 回写 owner 固定为 0。在这两个已声明场景中均触发 bank 0 的 `Regfile.scala:271` 断言，最后完整采样分别为 edge 1139（A/B）、852（B/B）；均无 `run_end.json` 或负例 Spike 裁决。证据 `out/coral_nexus/C041/bank-owner-UtGPJb/verified-attempt.json`；诊断归档 `archive/C041-0203-diagnostic.tar.gz`，SHA-256 `aab482a5d27c264fc183e085b98dddfcf82d0276f304057b926bd897e1bbec8d`。

**上一轮终态封印后的 G2 为 `FAIL`。** 原生用例在 `out/coral_nexus/C041/terminal-bound-Wabvzr/{c1,c2}/report.json`：C1 的 3 项和 C2 的 7 项通过，合计 612 条退休指令与 Spike 一致，每个 target 另有 4 项 `BLOCKED`。`terminal_state_sha256` 在发布 `run_end` 前封印 `rtl/arch_raw.jsonl` 以及每个 `(ctx_slot,ctx_generation)` 的实际 HBM 输出。分别只交换两次有效运行的原始架构流或等长 `.actual.bin`，原 seal、退休流和 trace 保持不变，grader 与 gate 都拒绝。实测见 `out/coral_nexus/C041/terminal-join-ioZFaH/{sidecar-swaps,cs1_g2}.json`：T-09 负例为 `KILLED`，未施加 store completion 延迟时 `0202` 为 `SURVIVED`。增量归档 `out/coral_nexus/C041/terminal-handoff-PJOtNL/C041-terminal-state-evidence.tar.gz`，SHA-256 `771c852086aa8ce58e82aef7d6ed8c5e25648c05d92983fb806506f342d2ba20`。

首轮 `cn cosim` 入口报告保留在 `out/coral_nexus/C041/official-9GZEFK/{c1,c2}/report.json`。三个重新封印的 trace mutant（seq 断档、消费者早读、双重回收）均在真实 A/B 窗口被对应 checker 检出。旧报告不补写新的终态摘要。

`out/coral_nexus/C041/join-3YshAA/{inputs.json,cs1_g2.json}` 含五个显式输入和实际 G2 裁决：新 T-09 的 retirement-only mutant 为 `KILLED`，同 PC store 的 `0202` 为 `SURVIVED`，所以门退出 1；未齐的负证据列于 `blocked`。不以局部 hook、模拟器崩溃或正确输出代替这张门报告。归档 `out/coral_nexus/C041/handoff-Yc71hJ/C041-verified-scalar-slice.tar.gz`，SHA-256 `4119d8bb0d108bb88aa90c5f4c1e4ac5b73b38bd3ed90f241a23d9a9fb702d74`。以下记录保留各阶段的证据边界。

**回执绑定加固后的裁决仍为 `FAIL`。** 新 capture 在发布 `run_end.json` 前将 `trace/evidence.json` 的字节摘要写入 case 报告。正例及用于认定变异失败的 oracle 均核对同一份 launch spec、case seal 和实际退休流，不再仅比对 spec。对同名 T-09 两次真实运行，交换配套的 oracle + spec 或整份独立通过的 trace 都被拒绝；旧 capture 不补写摘要。双 attempt 回归同时覆盖仅退休流摘要不符以及负例借用其他失败 verdict。

新实物：`out/coral_nexus/C041/pinned-runs-u30gtF/c1/report.json`、`bound-grade-KFwl8p/c2/report.json`（后者在相同 C2 原始字节上重新运行 grader）、`bound-grade-KFwl8p/gate/{linked-cases,inputs,cs1_g2}.json`。首次 C2 评分中 `ab_wait_park_ctx0` 的 `FINAL_FREE_BEFORE_LAST_ACCESS` 保留在 `pinned-runs-u30gtF/c2`；修正 release 归属判断后复评，同一份 trace 摘要 `9c652caa74fca0981fa2149017e54f7419ae8b322f0a50f6b81b5fcf819df4bb` 通过 C1/C2/C3。10 个可执行用例的 612 条 Spike 比对仍通过，`0202` 仍存活。增量归档 `out/coral_nexus/C041/pin-handoff-hT2pIP/C041-bound-evidence-delta.tar.gz`，SHA-256 `3051095b1ce4b5a5801271ab8261637ce578f55dca82bcf93a087a26b557cba1`；库和 package 见上一归档。

直接调用方兼容回归另有 6 项 pytest 通过，覆盖 C032 MFE、C040d 共享 L1、W5 scalar helper、C034 reset/memory 和 C040a 控制端点（含真实 Group 驱动）。日志：`out/coral_nexus/C041/caller-rtl-bzoNLO/pytest.log`。这是上述接口的定向回归，不是全量 W1/W4/W5/W6 回归。

- **Python + RTL 已可联仿。** 当前 Python 配 C040e 已验收的 `libcn_cosim.so`，`one_tile_scalar_smoke.yaml` 再跑得到 `one_tile_rtl/PASS`：C2 配置、一块 Tile、一个 Task，1192 cycles、36 条退休、输出字节吻合、credit 闭合。报告：`out/coral_nexus/C041/c040e-compat-5Zx8Rq/report.json`。这不是当前 C041 RTL 的重建或双 Context 验收。
- **解除 MFE binding 生命周期阻塞的定向证据。** W4 使用真实共享 L1 和 Python MEMORY service；C1/C2 各自验证精确重复安装、拒绝权限变化、禁止在途释放、旧代拒绝、同 slot 无 reset 再发。C2 还验证同一只读 view 的两个 owner。两次最终 live bitmap 均为零，分别释放 5 / 7 条，均拒绝 1 次在途释放。8 个 mutant 均在成功编译后被运行断言检出。原始日志：`out/coral_nexus/C041/mfe-final-3Zp6js/c041bind0/evidence/`。这不是 top 的并发 setup 验收。
- **保留 G1 冻结。** `native_fixture_prepare.py verify` 验证独立生成的 C1/C2 包都被各自 target 接受、被另一 target 拒绝。`diagnose --assemble` 实测：FLAGSCLR 的 41 条指令均通过现行 decoder/audit，但注册表拒绝新身份；REDIRECT、ISA 样本另有 1 / 37 个指令字不被现有 decoder 接受。不得借用 `K-SCALAR-ADD7` 的身份替代这些用例。日志：`out/coral_nexus/C041/frozen-boundary-e8AHBS/`。
- **仅含 C038/C040 的早期门检查为 `BLOCKED`。** 当时只提供 C038 release 与 C040 smoke 的 `inputs.json`，`cn gate --stage G2` 验过两项后返回 2，明确缺 `nativescalar_c1`、`nativescalar_c2` 和 `mutation_proof`。报告：`out/coral_nexus/C041/gate-baseline-YAOPZS/cs1_g2.json`。此报告不含后续原生正反例。
- **不同 program 的冷装必须按 Tile 串行，执行不要求串行。** C039 install service 只有一个接收游标；第二个 `PROGRAM_INSTALL` 若排到第一个程序的 `READ_RESP` 或 `READY` 前，会堵住同一 PROGRAM FIFO。修复使第二张 ticket 留在 `BIND_ACKED`，不提前拿 program ref，也不把第一次冷装的正常等待误作回滚。在旧 C040e 库、相同 C2 A/B 输入和 2400 周期窗口下，修复前为 0 条退休、两张 ticket 卡在 `BIND_ACKED`；修复后为 36 条退休、第二张已 `ACCEPTED`，仍 `INCOMPLETE_TIMEOUT`。**不能**以 36/72 认定 C041 通过。
- 上述 W4 源码摘要与匹配快照、正反例日志、两套包、smoke、冻结身份拒绝与冷装前后诊断归档：`out/coral_nexus/C041/prereqs-aGTx76/C041-prerequisites.tar.gz`，SHA-256 `c26a5c411e5785926395ed3a70b0cad87ec4c4f1f702450553692dadc0a39dc8`。
- **后续完整 Tile 执行修复：** `launch_ctl` 的 trusted setup 镜像现在按完整 program identity 选择唯一行，新的 identity 只占第一个空行；A 的重放不能吃掉 B 的位置。共享 presenter 只推进握手的 owner，同一拍不得重新授予刚完成的旧 step。实测 C2 的 `LS_WAIT_INSTALL` 曾在两个 Context 上同时停住；恢复实际 `launch_gnt` 驱动后重新构建，C1/C2 原生库均成功 `dlopen`（`out/coral_nexus/C041/launch-build-yDGJJR/{c1,c2}/build_meta.json`）。
- **真实执行捕获通过，不是 oracle 裁决。** `out/coral_nexus/C041/cohort-nCE08W/{c1,c2}/capture.json` 记录 3 个 C1 和 6 个 C2 的已就绪用例均成功，其余各 4 个用例明确 BLOCKED。C2 A/B 冷装依次完成；P1/PN 对使用同一 host 启动策略：等所有本次参与者通过真实 `PROGRAM_READY` 后才允许发各自的 FINAL，仍走正常的单 Tile 逐拍提交。A/B 在第 713、1098 周期分别 ready，1098 周期放开提交；1791 周期自然结束，两条退休流交错，各 36 条，各自 HBM 输出逐字节相符。B/B 同 PC 用例有两个同时接受的 Context；A 读响应保留 3000 周期的用例观测到 B 独立退休。C1 与 C2 也均完成同 slot 无 reset 的 A→B relaunch。这些运行不能替代逐条 Spike、RF/CSR、真实 trace checker 和 mutant 的裁决，也不是芯片性能数据。
- **Spike 逐条与架构终态已实测。** 对上述 9 份真实捕获做独立 Spike 重执行：540 条原生退休记录，9 份 `oracle_report.json` 均为 `PASS`、`diffs=[]`、`blocked=[]`。同一 slot 的不同 generation 分开比较；包括每个 owner 的 GPR/FPR、`fflags/frm/fcsr`、有效 Frame 区间及 L2/HBM 字节，没有用退休流重建 RTL 最终寄存器。C2 的 A/B 和 B/B 两个用例均覆盖两条原生流；B/B 两个 Context 都退休了相同的 8 个 store PC。对拍摘要和原始证据：`out/coral_nexus/C041/oracle-proof-FFT4Iw/{proof.json,scalar-oracle-evidence.tar.gz}`，归档 SHA-256 `a700ba44d6e9a425cdeb77ad13248ca03e7c9c8e7defbe52f976e51657579a38`。**Oracle PASS 不代表 trace checker 或整个 G2 PASS。**
- `test_w2_c041_launch.py` 已在 C1/C2 正例及 5 个可执行变异上通过（`out/coral_nexus/C041/launch-verified-9i719r/`）。`test_w2_c041_native_loop.py`、C021/scalar oracle 和 G2 gate 拒绝用例共 42 项通过。扩充 R lease 日志仅记录外部 ticket 的真实身份；C022 四个纯 Python 场景的完整基线文档与 `protocol/baseline_python.json` 一致（`out/coral_nexus/C041/c022-equivalence-JZcYHB/actual.json`）。
- **三个可构建的原生 mutant 并非全部检出。** 使用 `cn build --verification-mutant` 在隔离的 materialized 副本应用补丁，`out/coral_nexus/C041/isolated-mutants-9kSrRe/` 的三个库摘要均与 production 不同。`0203-tie-owner-const` 在 A/B 用例触发真实 `Regfile.scala:271` 断言；`0404-shared-retire-head` 在 held-head 场景令两 Context 的实际退休数从 `[36,36]` 变为 `[36,2]`，第二张 ticket 仍为 `ACCEPTED`。`0202-pc-key-store` 则在 B/B 场景**存活**：退休流（含 edge）、`arch_raw.jsonl` 和两个实际输出均与正例逐字节相同。因此不能声明同 PC 负例通过或关闭 G2。早期 `native-mutants-dS4p0f` 的库与 production 相同，已排除，不能作为变异证据。
- **T-09 证据更正：** 上述 `cohort-nCE08W/c2/ab_held_head_ctx0` 的 A 于 edge 720 退休 WAIT，MFE 回复从 edge 724 才开始延迟；B 发射时（edge 1219）A 的 ROB 仍有 16 个空位。因此它证明的是 WAIT park 期间对端可运行，不证明「A 的 ROB 头在途时 B 可退休」。该旧刺激现名 `ab_wait_park_ctx0`；`0404` 丢弃 B 的写回，也不能单独证明 head-of-line 阻塞。T-09 另需在已接受的 A 标量 load completion 与 Core 写回之间注入延迟，逐边检查真实 ROB 头的 owner/PC/指令，以及同窗 B 的原生退休。
- **T-09/RET-03 定向闭环通过（非整个 G2）。** 新的 `ab_held_head_ctx0`：A 的标量 `lw x5,0(a0)` 请求在 edge 742 接受，真实 LSU completion 在 750 接受；它在测试专用单项暂存器中等待，到 3750 才交给 Core。在 750–3750 全部 3001 个采样边缘，实际非空 ROB 的首项始终为 `(ctx=0,gen=0,op_seq=2,subop=0,pc=0x8,inst=0x00052283)`。B 在 1104–1322 退休全部 36 条；A 的 load 在 3750 只退休一次并写回 `x5=1`。对照 mutant `0501-retire-coupled-to-stalled-peer` 只把 B 的退休资格耦合到 A 的 ROB，不丢 B 的写回：同一持有区间内 B 退休 **0** 条，释放后仍能自然收尾。两次都退休 72 条，输出和 Spike 终态都匹配，只有 mutant 被时间顺序检查判 `FAIL`。正反例与原始边缘证据：`out/coral_nexus/C041/t09-proof-fa0Upl/T09-evidence.tar.gz`，SHA-256 `164e43e03153ba06ec9cf44b5525e45f52addb0b63bdd04e135feff91533b65c`。

## 执行顺序与旧计划口径澄清

1. W1 旧计划把 `_step_task_admission` 移交与 gate 唤醒都写在 W1-02/W1-04 单任务内；本指南按共享表拆为 C022（接缝）/C035（准入退休）/C036（gate 唤醒）三 commit，接口破坏不分两 commit。
2. W4-02 旧计划单任务含外腿+bank+cache+程序端口；拆为 C023（Python 外腿）/C029（bank/Frame/ledger）/C030（cache/MSHR/程序端口），各自完整 module+行为才完成。
3. W2-04 顶层集成与 gate_ctl 端口暴露分散在 C027（端口暴露/park/cancel）与 C040（顶层组装），因 oneTile top 前置（C028/C031/C032/C034/C036/C039）未齐前无法构建完整顶层。
4. 场景统一在 `H/verification/scenarios/` 或 `H/verification/unit/<suite>/scenarios/`；不存在第二套 `H/scenarios/` 注册入口。各场景显式声明输入与预期结果。
5. W5-02 旧计划首批 kernel 含 matmul/K 分块与 `vtzero/vtmv/vtle` seed/VME drain（依赖 G3 的 C042–C046 RTL 与 C047 oracle）；本页 C038 改为纯标量 load/算术/store/WAIT/阶段信号控制 kernel，RVV/VME kernel 移交 C048，消除 C041 对 G3 产物的隐式等待。
6. W7-02 旧计划把 BF16/ROD/mt bit oracle 写进 W7-02b；本页 C021 只做 scalar ISA/flags/CSR 参考，BF16/ROD/mt 类在 `oracle_capability.json` 登记 `BLOCKED(归 C047)`，CN-G2 不等待 G3。
7. C026 返回键切换由 W2 作集成 owner 单 commit 迁移全部实际 producer/consumer（含 W4 LSU storeComplete 接口 patch；vector 写回按 C010 `(ctx_key, rob_tag)`），旧文"本卡不动 Lsu.scala"作废。
8. 有界性/封印口径：C019 容量约束为权威界，C027/C028 仲裁 tb 自证、C030 只验证真实端口（失败回修/重做 target，不回填 seal）；实现私有细节独立元数据，不追加 PROTOCOL_FREEZE（C020 一次 seal）。
9. C031 已 accepted op 本卡 settle 闭合、外侧取消与 cancel_tracker 归 C032；C032 仅直搬+逐事务终态/取消，segment/lease/页授权归 C055–C057；C034 U3-h 以注入等价覆盖、真实 VME 场景归 C046。
10. C022 验证命令按 cli.py 实际参数（--ir-file/--context-mode/--device-context-mode/--input-binding/--sim-override 等，conda run 环境）；C033 源锚点为 `V/tile.py`、场景统一 `H/verification/scenarios`；C033 必须含 `event_table.sv` 真实实现（两计数 frontier）。
11. C035：重复 input_released 由 Group 判（Tile 无抑制）；max_drain_cycles 语义为"超过上限"强制 cancel；root 收尾须等全部 Route/tasks/自身 views/outstanding 才 retire root；C036 令牌统一 tuple shape 单 shape 全 consumer 迁移。
12. C037 codec/seal/loader 放 `V/package/`（不在 H 建第二包），`cn package` 真实构建→资源复核→封印；C038 标量跨 L1/L2 一律经 MFE helper、G2 不用矩阵/region helper；C039 上传移至 cosim prepare、full-core 并存执行归 C040/C063。
13. C038/C040/C041 共享 concrete golden 用例（8×i32 1..8 → +7 → 8..15）与稳定场景名 `nativescalar_c{1,2}.yaml`（已与 G3 页约定回归引用）；C022/C024 等的"W1-0x 闭合"表述一律以总计划 master §8 更晚消费者门为准。
14. 证据交接统一为 run 级 `manifest.json`→aggregate `cs1_manifest.json`→gate `inputs.json` 显式 receipt（路径+hash+检查类型）；各卡示例 `EVIDENCE` 由总入口按 attempt 注入（`: "${EVIDENCE:?…}"`），不覆写旧证据。
