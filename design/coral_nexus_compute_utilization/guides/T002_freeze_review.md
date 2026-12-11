# T001 → T002：兼容边界与定向重开申请

**本轮裁决**：允许版本化扩展 PROGRAM wire，不得改变任何旧消息的字节、旧包的解码或把 policy 塞进指令 text。已选 full-block 预算；下述资源为新目标的要求，而非已实现的 Tile 能力。允许工程实现、独立 reviewer 对具体编码、预算与兼容证据逐项签核；独立审查及公开门禁实际通过之前不执行定向 G1 reseal。旧 G1 基线 `protocol_seq=13`，SHA-256 `9920b459fbf8847a70e59fd21a3fec5f9ed42f38da8d50075914b1ae7c3ba939`。

| 边界 / owner                | 必须保留与恢复的旧行为                                                                                                              | 拟变更与验收                                                                                                                                                               |
| --------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| W1：Task 准入、可协商 setup | 旧 TaskKey、Frame/generation、READY、退休账本及 v2 `bp_begin` 不变                                                                  | 在独立 `cu_frame` 能力下，一次性预留整个 Task 的 pairs 和完成记录；等待者无部分持有。先暂停新 CU 准入、排空旧义务并验证账本归零后方能回到 A。                              |
| W2：PC、ROB、写回归属       | 正常发射取 `issueCtx`，debug 取 `ctxSelect`；已受理操作不得按返回当拍的选槽重打标签                                                 | 新动作提交锁存 owner、代际、逻辑槽/序号；拒绝自锁 WAIT。形式目标包括旧代返回不写新代，而不仅是 trace 出现过两种 owner。                                                    |
| W3：组、链、AM              | MAT-08 的旧实例状态、MAT-13/21 禁嵌套和单 Context 单区域的旧正负例照跑                                                              | **并列版本化**新链/组语义，不放开旧 START。N≥2 的单 Task 配额 `min(2,N-1)`，N=1 例外为 1；同 owner 旧组未结清不增配、等待新组不占实例，commit/wake/返回必须携实例身份。    |
| W4：Frame/LSU/MFE           | 旧 `vme_frame` 的自动 mover、入口 gate、已开始访问的排水不改                                                                        | 仅新入口改为 UCE 提交，MOVE 两端范围、权限和寿命在接受前核验；中间 C 不得当最终 Y 发布，同笔动作不能由 mover 和 UCE 双发。                                                 |
| W5：包与 Loader             | 旧 A/B ELF、编译布局、v13 包和 installed text 的身份不变                                                                            | **受控重开** W5 包/能力协商的新增路径；目标能力由库和独立目标提供，而不是读取包的自报。不同代、错槽、缺字段、截断 setup 在副作用前拒绝；不得把新表附在旧 PROGRAM text 后。 |
| W6：事件与终态              | 保留 Group fail-stop、唯一可靠终态和已经可见的外写                                                                                  | 区分 AM 可复用、实例可交接、L1 可见、最终 L2 ACK 和 Task 退休；有界完成信用，取消后确认或完成，杜绝重复终态。                                                              |
| W7：观测与判定              | [旧性能合同](../../../hardware/coral_nexus/verification/contracts/perf_gates_contract_v1.yaml)的 forbidden claims、P0/P1/PN/PS 不改 | **并列版本化** CU 观测与性能合同；若需进入 G1 哈希集则**须单独审批**。只按真实同实例 DUT edge 的 L/M/D 三交集验流水；测量负责人签核阈值摘要前不跑候选性能。                |

## 已核对的冻结输入

- [目标生成器](../../../hardware/coral_nexus/scripts/lib/gen_targets.py) 只生成原 C1/C2，旧 `vme_instances=1`；[构建分派](../../../hardware/coral_nexus/scripts/handlers/build_config_stage.sh)只接受已有 target/Context 配对。CU N=1 的新搬运语义也需要**新身份**，不能覆盖 A。
- N=1/2/3（N=4 边界）对应的每 Task 最大实例数是 1/1/2/2。按已选双 AM、双操作数组设计，最多同时映射 `N` 个执行实例、`2N` 个 AM bank 和 `2N` 组输入。以 16×16 FP32 完整输出为例，**每 AM 有效状态下限为 1024 B**；这是有效载荷，不是 SRAM 宏或已实现端口。不能以这些数量直接推导事务代际位宽或 terminal FIFO 深度。
- [旧扩展](../../../hardware/coral_nexus/sim/cabi/cn_vme.h)是 `CN_VME_ABI_VERSION=1`，现有上限 256 policy words、8 个 ASM ranges、4 个 result lanes；它们约束旧表或接口，不是新组数或不可暂停的突发长度。顶层 `vme_native_engine.sv` 现在是 `INSTANCES(1)`，实例 grant/wake 号未作为新路由消费，commit 只装载 lane 0。
- 使用[现有 allocator](../../../hardware/coral_nexus/protocol/csr_allocator.py)对当前 `csr_name_map.yaml` 与 `upstream_csr_occupied.json` 实算：原窗口 20 个地址，声明占 12 个，余 8 个。**空闲不等于已分配**；不基于此清单擅自挑地址。[寿命表](../../../hardware/coral_nexus/protocol/lifetime_bounds.yaml)明确排除以超时或并发容量冒充 generation 的复用速率／寿命。永久背压须安全停顿，不允许按超时回收。

## 已裁决的传输路径与独立签核项

传输边界保留旧 session 和 PROGRAM v1；允许新版本的独立 PROGRAM setup 记录，由带长度及版本的接口协商。不能把新布局解释为旧消息、把策略放进 text 或借用旧保留位。正向握手必须报告真实接受边界，不等于 `cu_frame` 已可执行。CU 目标的 `prepare-only` 与现有库的实际能力分开签收；物理 N 路的 build/readback/cosim 归 T007。

**批准的 full-block 配置**：每实例两份完整 1024 B AM，两组完整 A/B（每组 2048 B，16×16×32 BF16），一份 16 行 drain 缓冲，每行 32 B；启动一个不可暂停的完整 drain 前一次性预留 16 行。每 Context 分别最多一个读 move 和一个写 move。每条 live chain、每个 move、phase 和 Task 各预留一项可靠终态；两个 Context 下最多 `2N + 8` 条终态，在全部归还前不复用。独立 bank/group 支持对不同 bank 的一次生产和一次消费，同一 bank 冲突则仲裁，不承诺任何 SRAM 宏或物理 N 路已建成。观测不反压功能通路，溢出必须判 INCOMPLETE；四 Tile、gather、候选跑分不在本卡。

## 各资源的复用和签核边界

| 资源             | T002 的目标合同                                                                                                               | 后续实现必须证明的行为                                                           |
| ---------------- | ----------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- |
| phase / instance | 最多两个 Context 同时各持一组；等待者零部分持有。N=3 可承诺 A:2、B:1                                                          | T006 原子授予，旧义务结清后才允许换 owner；N 路硬件和实际库能力在 T007 读回      |
| AM / chain       | 每实例两 bank，各存一个完整 16×16 FP32 输出；同一 bank 在跨链复用前必须释放                                                   | T008 对旧 bank 做 drain 时可向另一 bank 累加；不可改变数值次序                   |
| operand group    | 每实例两组，每组存一个完整 A/B K-block；每个 K-step 是 128 B，整组是 2048 B                                                   | T009 用独立组标识与有效位确保 A/B 都到齐；同 bank 端口冲突不得丢 beat            |
| MFE move         | 每 Context 分别至多一个读、一个写；各自持有终态预留。即使已经本地就绪，仍需等待所欠的远端确认                                 | T004/T010 按 Task、Frame 与 binding generation 匹配，旧 ACK 不给新 move 归还信用 |
| drain / terminal | 每实例至多一个已启动的完整 drain；`N` 份本地 16 行预留不可相互借用。另计 `2N` 个 chain、4 个 move、2 个 phase、2 个 Task 终态 | T008/T010 须兑现同时返回的独立存储或预留；到达不是 free，永久背压时不因超时释放  |

`2N + 8` 约束的是**已预留加已存储但未消费**的可靠记录，不是从“当前活动链数”推算历史待收记录。即使旧 bank 可以释放，若旧终态仍占额度，新 incarnation 在拿到新额度前不能受理不可撤销动作。16 行数据缓冲和一项 chain 终态属于不同账本，不能用前者当后者。最坏同时到达时，要么每个生产者有已预留的独立落点，要么能保持完整 payload/身份直到仲裁接收；柜台容量本身不证明写端口数。这里证明安全停顿，不承诺下游永久不接收时还能前进。

[抽象容量规格](../../../hardware/coral_nexus/verification/formal/cu/CapacityReview.lean)检查 `occupied + reserved ≤ capacity` 在同拍释放、交付和准入下保持，以及 grant 不超配、不部分持有。它的前提是消费者只归还已有可见记录、生产者只交付已预留项；没有证明将来的 RTL 接线满足这些前提，也不证明端到端无死锁。
