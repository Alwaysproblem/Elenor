# 逻辑 ABI v0：程序、Frame 和受检搬运

面向 kernel 作者、包构建器/独立 Loader、W1 可信启动和 W2/W4。以下动作名用于设计、实现测试和反汇编对照，不是已分配的 CSR、RISC-V 助记符或当前 YAML 语法。字段身份见[数据模型](../data-model.md)。

| 请求/边界                                                          | 必备输入                                                                                                                                     | 成功可观察结果；失败/等待                                                                                                                                                                |
| ------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `SEAL/LOAD(cu_frame)`                                              | 实际 compiled control plane、两槽的实际 ELF/链接布局、entry、支持的指令/分支、Frame 总界与 L2 能力、phase/chain/事件预算、目标及数值 profile | 构建与 Loader 分别复算静态资源和控制流；以目标侧能力交叉核对。policy/range digest 绑定 program identity/slot；未知字段版本、重封坏图、超界、无合法进展证明均拒绝，不能发布可执行 release |
| `ENTER`                                                            | Task 接纳、程序槽 ready、同代 policy/range、Frame window 和 MFE binding 就绪                                                                 | 初始化本 Task 的 PC 与 Frame 基址；**不等 mover 把输入填好**。缺任一信任前提则不启动。旧 `vme_frame` 仍等 mover，旧 `rvv_frame` 仍走其声明的 helper                                      |
| `MOVE(direction, binding, l2_offset, frame_offset, length, token)` | 两端相对范围、owner、权限、有效 Frame 预算，token 槽已预留；可用预封印静态索引或有界运行时参数                                               | 只有 descriptor 被唯一 MFE 接受才记一次 inflight；无 credit 时请求稳定且 PC/序号不重复前进。对旧未解析别名等候；越界/错代/错向不产生数据面副作用                                         |
| `WAIT(token)` / `PHASE`                                            | token 完整身份；等的是已受理且能自主完成的 producer                                                                                          | 已到达事件立即满足；检查并挂起原子化；只阻塞调用 Context。局部输入半区 token ≠ 整 Task `INPUT_RELEASED`；最终 Y 的远端写完成才允许 `OUTPUT_READY`                                        |
| `END_CHAIN` / `TASK_RET`                                           | 前者关闭特定矩阵链，后者提交 Task 停止发令的意图                                                                                             | END 后同一 Frame 可运行普通 RVV 后处理；仍不可操作已经关闭的 AM。区分 STOP 指令退休、最终 Y 可见与 Task `RETIRE_READY`；STOP 本身不能发布成功或免除已接受的义务                          |

**区间裁决**：用无溢出的比较（例如先 `offset ≤ limit`，再 `length ≤ limit-offset`）同时检查两端、方向与对齐。负长度/地址截断拒绝；零长度若所选 wire/class 不支持则在构建或提交边界显式拒绝，不发请求也不假报完成。动态 Frame 子区可以用于 scratch/原地变换，绝不等价于动态申请公共 L1。先取快照再按真实 accept 消费；多 Context 相邻配置写不得改已受理事务。区间身份基于实际 backing/Frame 及 generation，而非逻辑 buffer 名；两个不同名字指向同一字节不能逃过互锁。

**参数如何交付**：静态动作以封印表的索引选择能力；动态动作采用同一能力索引加每 Context 的受保护参数记录 `{l2_offset, frame_offset, length, token}`。UCE 按序准备记录，submit 将能力、参数和 owner 一起快照；若下游未 ready，则保持快照不动；只在握手时生成 txn 和引用。一条部分准备的记录不能被别的 Context 看到；redirect/cancel 丢弃未接受记录但不得丢弃已接受事务。具体字段载体需 T002 核对真实编码空间后批准，不能用旧立即数假装已传完整地址。

**同一 Context 怎样指定两条链**：在受信程序元数据中封印逻辑动作表：`逻辑执行槽、链名、输入组、输出 bank 的逻辑选择、可用 PC 区间、允许的 mode 与步骤种类`。新程序选择动作表项，不得写物理实例号；解码在对应动态指令被接受时锁存选择和配置快照，归属随 uop/子操作传到 feeder、PE、drain 和返回。不能在回包时重读 Context 的“当前槽”。重复执行同一个 PC 的有界循环，用动态 op_seq 和链 incarnation 区分。若先前动作尚未消费，不得覆盖其待用声明；FULL、park、redirect 均不能把 FIRST/FINAL 提前消费。软件可在下一条独立动作中选择另一逻辑槽；不是让 UCE 单拍发射三条指令。

**T002 修订 3 已分配的选链载体**（只冻结接口，不是可执行库）：`cu_c2_n2/n3/n3_rvv` 显式选择 [v2 策略](../../../hardware/coral_nexus/protocol/cu_operation_v2.yaml)，在原有逻辑动作表外增加有序 `operations`。先配置 mode，再发 `csrrwi x0, 0x7da, uimm5`，紧接同 Context 的一条获准矩阵父指令。立即数选的是整张操作表中的行；行内 `chain` 是所有 `kind=chain` 动作中的序号，不是整张动作表索引。选链指令在 ELF 中，授权表不在 ELF text 中。

例如两个已打开的链都可用 `mt0`，也可共用同一段 MAC 代码。选择行给出链、步骤、mode、输入组及父指令 PC 范围；链动作确定逻辑槽和 bank；实际 grant 确定实例。E1 或受阻的 E2 不消费，只有匹配的 E2 才生成一次不可变回执。下一条若为 WAIT、END 或另一次选择，不能挂起或覆盖。详见[参考消费者](../../../pipeline_validator/package/cu_operation.py)和[已分配向量](../../../hardware/coral_nexus/protocol/cu_operation_known_vectors_v2.json)。旧 v1 仍把该 CSR 判为未分配；`CuOperationCommit` 不能替代 T003 的 ELF/进展审核，也不签发执行权。

[修订 4](../../../hardware/coral_nexus/protocol/cu_quad_v1.json) 为 `cu_c2_n4` 沿用上述 v2 选链与原版 RVV。每个 Context 各自可选逻辑槽 0、1；物理实例 3 必须由实际授予得到，不能在程序中把逻辑槽扩到 3。仅 v1 的策略不能为这个目标暂存。

**局部顺序**：两读可并行；任一写与未完成的重叠读/写冲突。未知范围视为可能重叠，直到解析；不能用该 Context 的区间 guard 掩盖同一受授权 backing 的跨 owner 危险，跨 Task 共享仍须满足原有声明/独占写约束。新支持的无冲突路径只修改新类；旧 helper 的 backend/vector drain 保留。域内错代返回只结清旧义务，不写新 Frame。

**ELF 可编程性**：在入口可达 CFG 内按 opcode/operand、受控区间、允许目的区、真实 writer/await 和有界后跳证明；不以算子名称为 allow-list。每个退出路径都必须结清声明的链/phase；分支合流不能把仅一条前驱产生的 token 当成必定可用。循环以静态界和不变量或等价展开证明；不能证明的栈/间接跳转不接纳。相同机制至少封印 matmul→ReLU 和非内置仿射程序，二者均使用正式包，禁止 runner 代搬、预填或补算。

**兼容测试**：旧 release + 旧目标仍按旧合同运行；新包给旧库、旧 policy 给新包、slot A 的表配 slot B 的 text、以 mover 和 helper 双提交同一 move、篡改 byte_count 后重算包哈希，都不得通过。动作数、拒绝原因、外部写零副作用与实际输出 bytes 是验收，不以“报过错”替代。

### T003 已实现的包接口（仅装载）

`cn package` 以 `manifest_kernel.entry_class=cu_frame` 选择 [W5 CU 合同](../../../hardware/coral_nexus/protocol/w5_cu_package.contract.yaml)，不以算子名选择实现。两槽各自链接；每一槽的真实 ELF、编译控制面、`frame_envelope`、`setup_policy` 与 `{version, sha256}` 进展报告一起封印。Loader 从配置、已验证的控制面和 ELF 重建这些约束；构建日志不能代替复算。`cu_staging_commit` 将已装载身份和本代策略交给 [T002 staging 接口](../../../pipeline_validator/cosim/cu_abi.py)，不授予执行权。

`static_index` 选择已封印的搬运记录；`dynamic_range` 在同一 Context 准备四个寄存器参数，submit 时作为一次提交消费。名字和编码来自 [CU carrier 向量](../../../hardware/coral_nexus/protocol/cu_carriers_known_vectors_v1.json)，动作/事件字段遵循 [策略验证器](../../../pipeline_validator/package/cu_policy_contract.py)。WAIT 不能依赖本 Context 将来的发射，包括被同方向 credit 挡住的 submit。链的终结顺序是 drain C → END → WAIT → RVV 读 C、写 Y；最后一次写 Y 后还要完成对应的输出搬运，才能发布 OUTPUT_READY。

发布必须有两份独立的静态证明：Frame 输出区最后一次写入之后已搬出；每个可写 binding 从零到 `byte_length` 的 **L2 目的字节**都由相应 WAIT 结算过。审计记录每次 submit 锁存的真实两端偏移和长度；重复写同一 L2 半区不补另一半的缺口。该证明检查覆盖，不替代 T005 对输出内容与顺序的数值验证。

目前 ELF 审计支持直线代码和互不嵌套、已知界的倒计数循环；动态偏移逐迭代核对。未知跳转、间接返回、未知栈深及未建立的 producer 一律拒绝。`LOADED` 不是 RTL 执行或数值正确性的证据；这两项分别由 T004/T005 交付。

### T007 的多实例执行接口

多实例 `cu_frame` 绑定使用 `cn_cu_setup_policy/v2`，只能以对应的 `cu_c2_n2` 或 `cu_c2_n3` 执行。作者指定行序、链序、步骤、mode 和输入组；构建器逐槽从链接后的 `select` 位置推导父指令范围，Loader 逐条核查实际路径、模式切换、每条链的 16 个不同 drain 行、END/WAIT 与最终输出覆盖。区间内的其他 PC 不会自动获权。

加载后 `project_exec` 才能生成[内部固定宽度表](../../../hardware/coral_nexus/protocol/cu_exec_multi.json)。v2 按序增加操作行计数和授权表，原 `cu_c2_n1` 仍使用 v1 的表。两个版本共用 host 记录布局，但对方的版本、目标或封印摘要都不能通过协商。程序安装和 Task 准入仍是两件事：只有同一槽的完整表、READY 身份和本代 Frame、W1 配额都成立，执行库才允许进入。公开复跑命令见[验证手册](../quickstart.md)。

### T008：同一执行槽的两条输出链

`logical_slot` 选择在本组获授的一台 VME，`bank` 选择其内部的 AM。两者都不是 `mt` 号。要在同一实例上轮换 C0 → C1 → C2，可选择 `(slot, bank)` 为 `(0, 0)`、`(0, 1)`、`(0, 0)`，三条链各有自己的事件与操作行；`phase.instances` 仍为 1。三次 `vtzero` 可以写同一个对齐的架构名 `mt0`。不要把 `mt1` 当作第二份 FP32 AM。

在 C0 的 END 前打开 C1。C0 的读出未结束时可以为 C1 发 seed 和 MAC，但同一实例只有一份 drain 暂存，必须先发齐 C0 的 16 行 `vtmv.v.t`，不能插入 C1 的读出。C0 的各行写入对应的 Frame 字节后执行 END 和匹配的 WAIT；此时 C1 必须还未 END，才能在原组内打开 C2。最后一条链已经 END 时，先前的授权不能重新启用，须重新申请阶段。

单 AM 对照使用同一目标和相同计算量，每次只开同一个 bank，在前一组结束后再申请下一组。双 AM 版本用上述两路交替。选择写入封印策略，不是运行时覆盖地址；即使两个版本的 ELF 字节相同，策略不同也必须重新打包。见 [T008 的端口与回收条件](T008.md)。

### T009：为下一块预装操作数

在 v2 策略中，让 `chain` 事件的 `after` **直接**引用这条链的 A、B 搬入事件和本组的 `phase` 事件。只有经 `phase` 间接依赖输入的旧程序继续使用原 VRF 路径。选用预装路径后，一个阶段内每条链都需要自己的两个 `static_index` 搬入动作，不能共享事件。两者按 binding 序号从小到大对应 A（`vs2`）和 B（`vs1`），而不是按提交先后。见[绑定实例](../../../hardware/coral_nexus/kernels/bindings/cu_pipeline3.yaml)与[完整程序](../../../hardware/coral_nexus/kernels/library/cu/cu_pipeline3.S)。

每侧搬入 32 行，每行 16 个 BF16，Frame 偏移按 32 B 对齐。等待阶段和两侧搬入后，分别对每行执行一次全宽 `vle16.v`。一条 `BF16-MAC-TK2` 消耗相邻两个 K 行，两个源都要准备好基寄存器及其 `+4` 的 LMUL2 组。每块按 K 递增执行 16 次，尾部 N 掩码不缩短输入行。该链所有 MAC 授权行须选择同一 `operand_group`。选择的是获授实例中的操作数组，不是 AM bank。

可在旧块最后一条读指令之后提交同半区的下一次搬入。实际覆盖还要等旧读响应全部被接收。另一组可以继续装入；复用同一操作数组则须先安排旧块最后一次 MAC，硬件等其匹配的 VMERT 才接收新块。这样 C2 可以先装入，不必等 C0 归还 AM0；C2 的 `chain` 仍须等 C0 完成 END 和 WAIT 才能使用 AM0。Loader 拒绝需要靠后续指令解除自身阻塞的重用顺序。

### T023：v3 封包与独立装载

`cn package` 仍接收 `cn_binding/v1`。显式选择 [v3 策略](../../../hardware/coral_nexus/protocol/cu_program_policy_v3.yaml)，在 `manifest_kernel.setup_policy` 中提供 `schema`、`task_pairs`、`actions`、`events`、`operations`、`views`、`chains`、`outputs`。不把 v3 字段塞入旧版本；`events.after` 不选择数据源。当前验收的三个写法是[纯向量仿射](../../../hardware/coral_nexus/kernels/bindings/cu_affine_frame_v3.yaml)、[无选择指令的单实例融合](../../../hardware/coral_nexus/kernels/bindings/cu_fuse_matmul_relu_v3.yaml)和[有选择指令的单链融合](../../../hardware/coral_nexus/kernels/bindings/cu_pair_task_v3.yaml)。

```bash
H=hardware/coral_nexus
E=$(mktemp -d out/coral_nexus/T023/replay-XXXXXX)
"$H/scripts/cn.sh" package --binding "$H/kernels/bindings/cu_pair_task_v3.yaml" \
  --config "$H/configs/cu_c2_n2.yaml" --out "$E/pair"
```

`operations` 只填 `chain`、`step`、`mode`。构建器对 A/B 各自重链接，按真实父指令求最小半开 PC 区间。N=1 的无选择指令写法须能按步骤唯一定位；N≥2 必须有相邻的选行指令。Frame 视图同时省略两端 PC 时覆盖该槽完整 text；只写一端非法。视图不能跨编译分区、占用对齐空洞或借用栈；读、写和 MOVE 分别在实际指令位置检查。

独立 Loader 不读构建器的 PASS 字段。每槽以实际 ELF、已验证的控制面和目标重建 `cn_cu_progress_audit/v4`，核对入口、Frame、每 bank 预留、栈深、选行、K 步、drain、WAIT 和交付区间。两槽相同 text 可有相同相对授权表，但入口分别为 0 与 4096，进展证明、镜像和程序身份均不同。装载后可生成 `R5Commit` 用于暂存；不等于槽已 READY 或 Task 已获执行许可。这里查验输出来源与指令覆盖，不把它当作 T026 的逐元素有序值证明。

[验收收据](../../../out/coral_nexus/T023/loader-3K7Kgd/receipt.json)覆盖 N=1 两程序及 N=2/3/4 各一份单链程序，10 个槽的入口、证明和 C 表读回独立核对。`sources verify` 223 项；注册 `contracts` 1,877 项（含锁定环境按节点补跑的 28 项）、W5 601 项、调用方 21 项，去重 2,499 项通过。归档 `~/.local/share/coral-nexus/archives/T023/loader-3K7Kgd.tar.gz`，SHA-256 `70d4f87e4f5e206409e4cd54d7a2e203d915f1f297bd8055b52f789cb4f1cc4f`。空目录解包后用 `coral-nexus-builder:c002` 断网只读挂载到 `/data`，工作目录 `/data`，给 `/tmp` 可执行临时盘，执行 `bash replay.sh`；缺控制面、B 槽镜像、R5 封印或 W5 原始结果均返回 2，恢复后收据逐字节一致。
