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

### T024：执行库与入口授权

同一目标可以构建不同执行库。`CN_BUILD_CU_R5=1` 显式选择 `cn_cu_exec/v3`，限原版 RVV、单 Tile、两个 Context 的四个正式目标。省略开关仍是原执行版本（N=1 用 v1，其余用 v2）。`CN_BUILD_CU_TRANSPORT=1` 只做暂存，不能转为执行会话。以下命令针对开发验证，不授予部署、桥接扩槽或性能测量许可。

```bash
H=hardware/coral_nexus
mkdir -p out/coral_nexus/T024
E=$(mktemp -d out/coral_nexus/T024/replay-XXXXXX)
CFG=$H/configs/cu_c2_n1.yaml
"$H/scripts/cn.sh" package --binding "$H/kernels/bindings/cu_affine_frame_v3.yaml" \
  --config "$CFG" --out "$E/program"
CN_BUILD_CU_R5=1 "$H/scripts/cn.sh" build --config "$CFG" --out "$E/build"
(cd "$E/build" && sha256sum build_meta.json) > "$E/build.pin"
```

在构建受信时单独保存 `build.pin`，执行时不能从待验收的目录自行补签。将该摘要交给 `RtlTileBackend` 的 `exec_receipt_sha256`；`exec_target` 取独立目标，`exec_projections` 按 A、B 固定次序传入两份 Loader 投影。参见[实库见证入口](../../../hardware/coral_nexus/verification/unit/cu/run_n1_execution.py)的 `--receipt-sha256`。必须同时核对构建来源、实库读回、两槽的完整身份、策略、进展及执行表；仅扩展 ABI 的版本号为 3，基础会话 ABI 仍为 2。两槽均通过校验后才允许驱动；单槽独立完成接收，不能借另一槽的 READY。

单槽计数与索引均为 11 位，独立容量上界为 1,191 个 64 位字。台架的 1,023、1,024、1,025 字流只检验表 RAM 和时序，不主张同等大小的策略能装入 7,888 B 的正文。`MOVE` 按实际发射 PC 和完整 Frame 区间检查活动视图。v3 的 VRF 来源不从事件边推断预装；当前执行见证为零矩阵需求和全块 TK2。

授权看实际门控启动脉冲，不把 Task 获准、入口准备或首次退休当作启动。以下为同一 N=1 仿射程序 B 槽的 DUT 上升沿；对 READY 和 FINAL 的延迟从 Group cycle 计，不能直接拿 2,400 当 DUT 拍号。

| 暂扣的条件     | 门控启动 | 首次 UCE 搬运受理 |
| -------------- | -------: | ----------------: |
| PROGRAM_READY  |    2,425 |             2,440 |
| W1 FINAL       |    2,424 |             2,439 |
| B 槽表末字     |    2,527 |             2,542 |
| Frame 代次匹配 |    2,402 |             2,417 |

四组在缺条件期间均未进入，恢复后逐字节得到 `2X+1`；旧 mover 无请求。N=2 首次实跑在 `0x1038` 选链前停止，14 条退休后超时，不能算作受控拒绝。接回 `cu_parent_route` 的握手、错误与挂起反馈后，同一 B 槽程序退休 1,577 条；N=3/4 的单链对照也逐字节等于 N=1 融合结果。这些单链对照不证明多实例同时计算。

形式化只对[生产入口组合门](../../../hardware/coral_nexus/rtl/top/cu_entry_class_gate.sv)的固定目标记 `PROVED`。[流式资格规格](../../../hardware/coral_nexus/verification/formal/cu/R5Entry.lean)单独检查身份、未完成前缀和撤权，假定上游已认证。完整表状态机和两份实编 SCore 的时序导入分别因非默认端口布局、非整型或非打包 AST 值 `BLOCKED`。台架、实库逐拍反证与抽象定理均不代替整机时序证明。

**证据与复判。** `CN041_PROBE_DIR` 在 R5 执行会话生成独立的 `r5_entry.jsonl`（`cn_probe_r5_entry/v1`），先写逐拍资格，再写同拍各 Context 的实际 Frame store，尾记录的 `records` 含首尾。用 `read_r5_entry` 核对外部窗口和完整性；它不是 `cn_cu_edges/v2` 的性能流。旧 C049 路径不改。九组实库的 `issue_raw.jsonl` 均通过原版严格读取器；[拆流对照](../../../out/coral_nexus/T024/entry-3LvUC5/split-equivalence.json)覆盖 59,050 拍、202 次 Frame 写，原有样本无遗漏，退休、flags、窗口和输出字节均一致。[Perfetto 与逐槽反汇编](../../../out/coral_nexus/T024/entry-3LvUC5/derived/)使用 DUT 拍，不把退休点当发射点。

[收据](../../../out/coral_nexus/T024/entry-3LvUC5/receipt.json)：`sources verify` 224 项。注册 contracts、CU、W2、W3、W7 及调用方按节点去重共 2,916 项通过。W2 外层中断后完整复跑 244 项；W3 首轮一个 Verilator 构建缺文件、一个宿主 glibc 跳过，原节点分别重建和锁定容器补跑后共 177 项。隔离提交门另计：validator 1,741 项通过（含 29 项容器复跑），prefill 不适用的一项 split-KV 跳过。改动文件钩子通过；[全仓钩子](../../../out/coral_nexus/T024/entry-3LvUC5/submission/gate.log)保留与 T015 同样的 Prettier、mypy、clang-format、Ruff 失败，不记全仓绿灯。

归档 `~/.local/share/coral-nexus/archives/T024/entry-3LvUC5.tar.gz`，SHA-256 `206994ee231c692a826b38ca05d236e0b1a620ce701cd1308b154ea4b4c7b0e3`。空目录解包后执行 `bash out/coral_nexus/T024/entry-3LvUC5/archive.sh replay`。断网只读两次重算一致；分别撤去实库、B 槽控制面、入口侧流、被动原始流和形式收据均返回 2。

### T025：只给输入的执行与离线判定

`cn_cu_inputs/v1` 用于单 Tile 功能调试。它直接引用双槽 release，不查算式名，不接受 `case`、注入、物理实例号、期望输出或 oracle 路径。它要求独立给出的 `receipt_sha256` 绑定 v3 实库的 `build_meta.json`，不能从待测库旁现算一个值来充当信任根。`package_root` 与各输入路径相对仓库根；`slot` 选择实际链接版本，和 `pins` 的 Context 编号无关。`pins` 的次序就是派发次序。

```bash
H=hardware/coral_nexus
E=out/coral_nexus/T027/short-TqsC0B
O=$(mktemp -d out/coral_nexus/input-replay-XXXXXX)
"$H/scripts/cn.sh" cosim --scenario "$E/trial-1/plans/B.yaml" \
  --config "$H/configs/cu_c2_n1.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --library "$E/libs/n1/libcn_cosim.so" --out "$O"
```

上面是 [B 的短尾输入](../../../out/coral_nexus/T027/short-TqsC0B/trial-1/plans/B.yaml)，Context 0 选 A 槽。`inputs` 给出每个只读全局名的 `path` 与 `sha256`，字节数与权限均按封印检查。N=1 不改全局名；N>1 的 Context 0 仍用原名，Context 1 加 `ctx1_`。历史例子：[Context 1 选 A 槽执行 `2X+2`](../../../out/coral_nexus/T026/value-YAbJKa/trial-2/plans/novel.yaml)、[反序双 Task](../../../out/coral_nexus/T026/value-YAbJKa/trial-2/plans/quota.yaml)。多实例输出文件始终带 `ctx0_` 或 `ctx1_`，不能按回包顺序或 flags 归属。

**退出码与判定。** 此例预期返回 1（受控完成、未授予 PASS）。`report.json` 应为 `execution=DONE`，`numerics`、`performance`、`verdict` 均为 `NOT_EVALUATED`，没有 `run_end.json`。检查 `normal/`、`passive/` 的 `Y.bin`、`window.json`、`services.json` 及 `retirements.jsonl`。同为 1 的 `FAIL` 是错误，不是一次未评分的成功交付。超时返回 2；输入非法返回 3。

离线用 `cu_launch.prepare_inputs` 从原场景和独立目标重新装载，再调用 `cu_regrade.regrade_inputs(launch, out, oracle=...)`。回调只接收只读输入映射，按 Context 返回 `CuExpected`（局部输出名到字节、VME flags、RVV flags）。复判不采信已发布结论，也不改写原目录。无回调只核实执行事实；有独立回调才比较全部输出和分账 flags，不能据此获得性能资格。原 `cn_cu_onetile/v1` 的满额、三链交替及辨识数据要求仍约束原试验。

**2026-12-15 验收。** [5 组新场景](../../../out/coral_nexus/T025/runner-MiFaGx/trial-2/verified.json)都经过公开 `cn cosim`，原始结果不评分；另用独立的精确整数 oracle 复算全部 BF16 字节和两本 flags。`2X+2` 的矩阵申请数为 0；N=3 的单链只申请 1 台。两条满宽链同为零 flags、输出不同，交换两半或交换两 Task 的输出、同时改写 normal/passive 摘要仍被[离线反例](../../../out/coral_nexus/T025/runner-MiFaGx/trial-2/challenges.json)识别。沿用 v1、v2 的 13 个定向结果另行复判通过。16 个非法输入均在执行前返回 3，同目标旧包拒绝；一次短预算超时返回 2。

N=3 两 Task 各申请 2 台，首次[旧判据失败](../../../out/coral_nexus/T025/runner-MiFaGx/trial-1/runs/quota/report.json)：预留次数并不等于最终准入次数。[实际账本](../../../out/coral_nexus/T025/runner-MiFaGx/trial-2/runs/quota/normal/services.json)中事务 2 的 HOLD 返回 `STALE`，收到 `COMPENSATED` 后同一 Task 用新事务重试。两次准入、三次预留、三次归还，不能把回滚当作第三个 Task，也不能在缺回滚确认时放行。

[收据](../../../out/coral_nexus/T025/runner-MiFaGx/receipt.json)：`sources verify` 224 项、注册 W5 624 项、W7 668 项通过。120 项定向测试包含在注册结果内。隔离提交门 validator 1,764 项通过（含 29 项锁定容器补跑），另有一项 prefill 不适用。改动文件钩子通过，全量钩子失败项与 T015 一致。实库复用 T024 的已锁定构建，5 次开探针对照覆盖 81,815 拍；[17 份 Perfetto 与双槽反汇编](../../../out/coral_nexus/T025/runner-MiFaGx/trial-2/derived/)共核对 21,057 条退休记录。入口组合门冷重放 `PROVED`，不扩大 T024 形式化结论，不替代 T026 的静态最终值证明。

归档 `~/.local/share/coral-nexus/archives/T025/runner-MiFaGx-r2.tar.gz`，SHA-256 `2f29135ff5bebb40d4a15b9fa8c70c9d1c39262ae9e6a50a3a1c0e07568fbf2b`。空目录解包后执行 `bash out/coral_nexus/T025/runner-MiFaGx/archive.sh replay`。断网只读复算两次一致，撤去实库、B 槽控制面、输入、服务记录、输出或形式证明各返回 2。

### T026：最终值与交付

新包沿用已批 `cn_cu_setup_policy/v3` 和执行表 v3，链接进展收据升为 `cn_cu_progress_audit/v5`。旧 v1、v2 策略的收据不变。T025 的 v4 进展收据只能在原归档重放；当前入口须由 W5 从原始输入重新封包，不能只改版本号。上面的运行命令已指向新包。

**为什么能直接输出。** [纯矩阵程序](../../../hardware/coral_nexus/kernels/library/cu/cu_matmul_pure_v3.S)把 FP32 累加值按 RNE 收窄后，16 行直接写入 Y。`narrow_rne(chain_acc)` 是该段声明的最终值；写完还须等本链 END、WAIT 和最后一次 store 可见。融合程序则必须在 WAIT 后读取 C16，逐位扩宽、与正零做 `vfmax.vv`，再按 RNE 收窄。用加零替代、只在别处执行一次 `vfmax`、写错行、跳过中间舍入或覆盖未读 C16 都不成立。

[进展证明](../../../out/coral_nexus/T026/value-YAbJKa/trial-2/packages/cu_matmul_pure_v3/B/cu_progress.json)中，`value_nodes` 共享有序表达式，`value_versions` 用动态指令序号区分同一 PC 的不同迭代。`output_chains` 在单 Task 证明内记录静态授予序号、逻辑链、incarnation、有效形状与掩码；静态授予序号不是实机代次。`deliveries` 在提交时固定 Frame 源版本和目标字节，按动作和 incarnation 消费完成，独立核对 Frame 最后一次写和各可写 L2 区间的精确覆盖。实跑再用真实 owner、Frame/binding generation、链和握手记录复核；只读副本、计算版本和传输完成不能混为一项。

在 [N=3 纯矩阵实库窗口](../../../out/coral_nexus/T026/value-YAbJKa/trial-2/runs/pure/report.json)中，最后一次向量写应答在 DUT 第 3658 拍，提交 3671、本地读结清 3816、最后远端 ACK 3825、成功终态与 WAIT 释放 3828、`OUTPUT_READY` 3830。WAIT 自己可早于 ACK 退休；校验的是后继指令不得越过未完成的 WAIT。同拍即取的 WAIT 和释放在原始行内没有先后顺序，首轮误拒窗口保留，修正后原样复判。N=1 无独立 WAIT 释放探针，字段保留 `null`；不能把后继退休拍当作释放拍。

**功能证据。** [10 组实库窗口](../../../out/coral_nexus/T026/value-YAbJKa/trial-2/verified.json)独立按 C047 比特模型核对输出和分账 flags。纯矩阵 486 条退休、16 次直接 drain store；相同输入的原地与非原地 ReLU 逐字节一致，且不同于纯矩阵。另保留不同输入的 Context 1 对照。纯矩阵、双子区仿射、反序双 Task 各 16 个反例均被拒绝，含迟到旧 ACK、错代、错误写入内容、缺读、提前发布和陈旧值图。[10 份 Perfetto 与双槽反汇编](../../../out/coral_nexus/T026/value-YAbJKa/trial-2/derived/)覆盖 121,524 个发射采样拍和 22,567 条退休记录。未评估性能。

**2026-12-15 [收据](../../../out/coral_nexus/T026/value-YAbJKa/receipt.json)。** `sources verify` 224 项、W5 646 项、W7 668 项通过，248 项定向测试已包含。隔离 validator 1,786 项通过（其中 29 项在锁定容器补跑），一项 prefill 不适用。改动文件钩子通过，全量钩子保留基线失败。LeanHardware 冷重放只覆盖现有入口组合门，不代表整机时序证明。归档 `~/.local/share/coral-nexus/archives/T026/value-YAbJKa.tar.gz`，SHA-256 `7054090cf263a66f5f1e0cbc74fc3da29e71da44f73d1d61bafa6f4a821cb6d5`。空目录解包后 `bash out/coral_nexus/T026/value-YAbJKa/archive.sh replay`，断网只读两次重算一致；实库、控制面、输入、进展证明、服务记录、输出、形式收据逐一撤去均返回 2。

### T027：短尾模式与有效范围

**重放。** 上面的 B 使用 `cu_c2_n1`。重放 [C](../../../out/coral_nexus/T027/short-TqsC0B/trial-1/plans/C.yaml) 时，换用 `C.yaml`、`cu_c2_n3.yaml`、`libs/n3/libcn_cosim.so` 和新输出目录。两个目标使用[同一算式](../../../hardware/coral_nexus/kernels/library/cu/cu_short_tail.inc)和显式 VRF 来源，不使用预装。进展证明的 `mac_steps` 记录每步之前已消耗的 K，`vector_stores` 记录动态指令、相对 PC 与 Frame 字节区间。T026 的 v5 证明尚无这两项，旧包在原归档重放；当前源码须重新封包并绑定新库。接口封印、表 v3 与旧策略不变。

**授权与有效范围。** [C048 模式表](../../../hardware/coral_nexus/protocol/w5_c048_mode_tables_v1.json)与 reference 分开。B 按唯一操作窗口核对实际父指令，不插入 selector；C 还须消费本链的相邻选择。两者都核对 E2 身份、实际模式转换、K 进度和不可重复的行号。A、B 输入分别为 K 主序 `5×12`（120 B）、`5×11`（110 B）。一次 seed 后执行 5 个 `BF16-TAIL` TK1 步，每步 132 个有效 MAC。`FP32-TAIL` 每行搬运 16 个物理元素，只对前 11 列收窄并写入，12 行正好 264 B。物理槽和填充不算有效工作。

**实测。** [8 组独立复判](../../../out/coral_nexus/T027/short-TqsC0B/trial-1/verified.json)包括两组满块对照。短尾的普通、异常和精确输入各在 B、C 运行一次，输出逐字节一致，VME/RVV flags 分别为 `0/1`、`20/5`、`0/0`。每次 12 条 store 在 SRAM 上分成 20 次写入，按动态指令逐字节比对 `probe/r5_entry.jsonl`，不能仅比较 HBM。B 逐块逐条带核对有效数量，C 还比对 PE 字节掩码。63 个反例均被拒绝，包括末行少一列、相邻哨兵多写一字节、等数量错位和错代。开关探针的窗口、退休、服务与结果相同；[反汇编与 Perfetto](../../../out/coral_nexus/T027/short-TqsC0B/trial-1/derived/)按实测拍复核 4,874 条退休记录。无性能判定。

**反证与形式边界。** [实体 Zvt 台架](../../../out/coral_nexus/T027/short-TqsC0B/poison-1/evidence/run.log)把无效行、列及第二 K 半区填为 sNaN，五步 flags 均为 0；将 sNaN 移入有效末行后五步均置 NV。两路背压下各交付 48 个子结果、192 个 FP32 字。父授权台架核对 49 对转换，额外 K、提前 drain、错误 TN 与模式族混用四个变异均被检出。[模式组合门](../../../out/coral_nexus/T027/short-TqsC0B/gates/formal/mode/cold/result.json)固定目标冷重放 `PROVED`，相同规格拒绝错族变异。K 不越界与逐行结清另有[抽象证明](../../../hardware/coral_nexus/verification/formal/cu/R5Tail.lean)。完整时序导入 `BLOCKED`：父检查和读出路径含不支持的非整数或非打包类型，展开的两个核均遇到 `DisallowedPortDefault`，不宣称整机证明。

**2026-12-15 [功能收据](../../../out/coral_nexus/T027/short-TqsC0B/receipt.json)。** 物化树 `d6d3a1f5…`，`cn sources verify` 230 项和 `cu verify` 通过。注册 W2/W3/CU/W5/W7 分别为 244/178/32/648/668 项，节点去重后 1,761 项通过。W2 首轮 242 项通过，C026 共享 fixture 超时影响 2 项；不调高超时，单独重跑[整个文件](../../../out/coral_nexus/T027/short-TqsC0B/gates/w2-c026-replay/abi.xml) 3 项通过。W3 的 1 项 ABI 跳过在锁定容器补跑通过。隔离 validator 去重后 1,804 项通过（含 29 项锁定容器补跑），1 项 prefill 不适用。改动文件钩子通过，全仓钩子仍有基线失败。

归档 `~/.local/share/coral-nexus/archives/T027/short-TqsC0B.tar.gz`，SHA-256 `30c122f67adfc4a9c85dcddfaaae1283466edfd74a93622c8f8c1635c8b77e28`。空目录解包后执行 `bash out/coral_nexus/T027/short-TqsC0B/archive.sh replay`，断网只读两次重算一致；逐一撤去库、编译控制面、输入、进展证明、服务记录、输出、写使能流或形式收据均返回 2。

### T028：US1 功能复核

**AT-03。** [11 个无注入窗口](../../../out/coral_nexus/T028/us1-JEqlgN/trial-1/verified.json)通过同一 `cn_cu_inputs/v1` 路径，重建的 N1、N3 库及物化清单与 T027 逐字节一致。`pure` 把矩阵结果直接写入 Y；同输入的 `fused` 和 `matched` 分别在独立区域和原地执行 ReLU，最终 512 B 相同且不同于 `pure`。中间 C 不外写。`novel` 与 `affine` 对相同 X 分别算 `2X+2` 和 `2X+1`，两段交付、结果不同。另有六个短尾窗口。核对每次 UCE 提交与 MFE 接受、Frame 写入可见性、外写 payload、远端 ACK、终态和发布顺序，143 个记录变异全部拒绝。

**AT-04。** [停顿与首拍前拒绝](../../../out/coral_nexus/T028/us1-JEqlgN/stall-check.json)单独记录，不与无扰动数据混用。`novel`、`pure`、`fused` 各延迟输入和输出一次：前者分别对 2 段读延迟 21 拍、2 段写延迟 19 拍；后两者各对 16 段读延迟 17 拍、8 段写延迟 23 拍。逐段核对实际握手，输入消费和输出发布按相应停顿后移，提交、结算、退休身份、Y 和分账 flags 不变。三程序各拒绝 16 种 bind 和 11 种 attach 错误；缺可信策略时零 tick、零退休。`run` 不带 oracle，仅离线 `check` 给数值判定。[17 份轨迹和双槽反汇编](../../../out/coral_nexus/T028/us1-JEqlgN/trial-1/derived/)对齐 14,090 条退休记录。

**证明边界。** 入口、选路、模式和 owner 关闭使用各自的固定目标。[发布保护](../../../hardware/coral_nexus/verification/formal/cu/publication/)只投影实际 `cu_tile_issue` 已解码的 `OUTPUT_READY` 分支。对任意 16 位代次与 32 位事件集，须为当前 owner、代次相等、输入已释放且尚未发布，所有要求的成功 WAIT 都已消费。三份 Lean 反例分别见证放行错代、忽略输出掩码和重复发布。[时序台架](../../../hardware/coral_nexus/rtl/top/tb/tb_cu_publication.sv)用真实 issue 与 ledger，外部驱动 MFE 终态和 W6 握手，另检出复用事件时保留旧 WAIT 的变异。不把组合证明外推为 CSR 解码、事件生产或整机时序证明；不签动态子区、预装、D 或 W7 性能。

**2026-12-15 [功能收据](../../../out/coral_nexus/T028/us1-JEqlgN/receipt.json)。** 五个固定目标均经 LeanHardware 冷重放，内核检查无意外公理。11 个重算过摘要的坏包、4 个真实发布路径变异均被拒绝。`cn sources verify` 230 项和 `cu verify` 通过。注册 CU/W5/W7 共 1,360 项通过；隔离 validator 1,815 项通过（含锁定容器补跑 29 项），1 项 prefill 不适用。改动文件钩子通过，全仓钩子保留基线失败。首次停顿复判记录生成后，采样分析增加了 WAIT 后继的实际发射拍；最终收据绑定更新后的脚本及重新采集的六个窗口。

归档 `~/.local/share/coral-nexus/archives/T028/us1-JEqlgN.tar.gz`，SHA-256 `cbb7a5e0fa4a9583762bf8069a9810ae165fad000c157ecb3466d224954e6a0d`。空目录解包后执行 `bash out/coral_nexus/T028/us1-JEqlgN/archive.sh replay`，断网只读两次复算一致；逐一撤去实库、控制面、输入、进展证明、服务记录、输出、停顿侧流、缺策略证据、发布证明或错代反例均返回 2。

### T029：显式来源与 K 分片

**程序写法。** v3 的每条链用 `source` 选择 `vrf` 或 `preload`。前者不携带预装字段；后者须给出 `slice_k`、A/B 两侧 view、相对偏移、字节步长及各自的半开 load PC 窗口。PC 相对本槽 text，取自实际链接的 VLE；两条链读同一地址时，每个消费者须能独立定位。`events.after` 只表达因果依赖。旧 v2 仍按直接输入依赖选用原来的双缓冲规则。不要用旧版 `operand_moves` 推导 v3 的私有 MOVE 对。

```bash
H=hardware/coral_nexus
O=$(mktemp -d out/coral_nexus/preload-XXXXXX)
for name in cu_dense_k256_pair_n3_v3 cu_preload_tail_n3_v3; do
  "$H/scripts/cn.sh" package --binding "$H/kernels/bindings/$name.yaml" \
    --config "$H/configs/cu_c2_n3.yaml" --out "$O/$name"
  jq '.operand_slices' "$O/$name/B/cu_progress.json"
done
```

**两级身份。** [进展复算](../../../pipeline_validator/package/cu_operand.py)在每个 Task 内以授予序号、链序号和 incarnation 确定输出链。`operand_slices` 再记录逻辑槽、输入块、片号、组和组代次；不编码物理实例。组按 `slice_index % 2` 轮换，AM bank 不随片轮换。每步只要求本步的 A/B 行都已安排且来源正确。下一组可先读，但不能让阻塞的预装挡住尚未发出的旧组末次消费。`last_load_seq`、`last_mac_seq` 是程序顺序，**不是**读响应交接或 VMERT 返回拍。

**双槽见证。** [K=256 双链](../../../hardware/coral_nexus/kernels/bindings/cu_dense_k256_pair_n3_v3.yaml)只搬一次 8,192 B 的 A，每条链独立执行 256 次 A 读取和 256 次 B 读取。各链一次 seed、8 片、128 个 TK2 步、一次完整 drain。将 `slice_k` 从 32 改为 16 后，两链总片数从 16 变为 32，仍为 6 个动作、6 个操作窗口、每槽 1,648 B 执行表。[短末片](../../../hardware/coral_nexus/kernels/bindings/cu_preload_tail_n3_v3.yaml)与 T027 对照共用 260 B 指令正文。`2+2+1` 片依次使用组 0、1、0，末片只消费 K=4；不能用一个跨片 TK2 凑数。

**授权边界。** [独立 C 读取器](../../../out/coral_nexus/T029/slice-Z8KjuL/native.json)对两种预装表的 A/B 槽均允许暂存、拒绝执行；相同短尾指令的 VRF 表通过两种检查。此处不授予执行权，不计真实 `L` 或 `M`。物理读回、末步 VMERT、取消与阻塞下的回收交由后续硬件验收。

**2026-12-15 [静态收据](../../../out/coral_nexus/T029/slice-Z8KjuL/receipt.json)。** 3 组双槽分别重建两次，ELF、控制面、策略和证明字节相同。13 个错误程序或策略被 seal 和 Loader 拒绝，另检验预读下一组可行、跨两组提前覆盖不可行。移除源寄存器、PC、代次递增或重复行保护的 [4 个生产变异](../../../out/coral_nexus/T029/slice-Z8KjuL/mutants.json)全部检出。[Lean 抽象模型](../../../hardware/coral_nexus/verification/formal/cu/R5Slices.lean)冷重放覆盖连续片、消费边界、交替和复用前提，不是 RTL 等价证明。`sources verify` 230 项与 `cu verify` 通过。CU/W5/W7 共 1,379 项通过；隔离 validator 1,834 项通过（含容器补跑 29 项），1 项 prefill 不适用。改动文件钩子通过，全仓钩子保留基线失败。

归档 `~/.local/share/coral-nexus/archives/T029/slice-Z8KjuL.tar.gz`，SHA-256 `1875e1a5a32cad1565d1f00ab5186a15617a1cdea3e4f93b3cb0ea12fdcb1e79`。空目录解包后执行 `bash out/coral_nexus/T029/slice-Z8KjuL/archive.sh replay`，断网只读两次重算一致；逐一撤去 ELF、进展报告、对照控制面、表字节、C 读取器、公理记录或变异结果均返回 2。

### T030：预装交接与回收

**怎样运行。** v3 预装可以在已授权的单 Tile 开发库上执行。按上面的 `CN_BUILD_CU_R5=1` 建库和 `cn package` 封包；N=3 的[短尾](../../../hardware/coral_nexus/kernels/bindings/cu_preload_tail_n3_v3.yaml)和[两组预读](../../../hardware/coral_nexus/kernels/bindings/cu_preload_ahead_n3_v3.yaml)分别使用原版 TK1、TK2。旧 v1/v2 不经过此路径。下例使用同次归档的输入、库与构建收据；换物化树时必须重新建库并更新输入清单中的收据摘要。

```bash
H=hardware/coral_nexus
E=out/coral_nexus/T030/load-aQcBGD
O=$(mktemp -d out/coral_nexus/r5-preload-XXXXXX)
"$H/scripts/cn.sh" cosim --scenario "$E/trial-2/plans/pre32_ahead.yaml" \
  --config "$H/configs/cu_c2_n3.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --library "$E/libs/n3/libcn_cosim.so" --out "$O/run"
```

**谁能覆盖什么。** `MOVE` 可以先于授予；受理读时必须已成功等待对应阶段和输入事件。按实际槽的读窗口、完整行区间、进度、链次与槽映射确认唯一去向。跨线的两拍按同一父指令重组，不把一次响应当作整行。共享输入要等全部消费者交接最后一行才可重写；此时 Frame 仍在用。交接后，每次实际写入覆盖 1–4 个有效字节，最后一字到达才可读该行。只有实际 MAC 消费才能推进 K。最后一步对应的 VMERT（VME 返回）和本组其他引用都结清，后续片才能复用同一组；AM 的 END 与 W6 终态仍独立。

**如何排除 VRF 旁路。** [两组预读程序](../../../hardware/coral_nexus/kernels/library/cu/cu_preload_ahead_n3_v3.S)连续两次装入相同的向量寄存器，再连续发两次 TK2。第一步所需的 A、B 已不在寄存器中。实测保留站输入与封印输入逐字相同，错误地将第二对 K 重算两次得到另一份 Y。[13 组正常窗](../../../out/coral_nexus/T030/load-aQcBGD/trial-2/verified.json)逐项复核 Y、两类 flags、退休与服务；上述公开命令返回 1、`DONE / NOT_EVALUATED`，独立数值复评才给出功能结论。N=3 短尾每窗 10 次行交接、60 次有效写（230 B）、5 次消费、3 次组释放；N=1 不借用多实例探针计数。K=32 分 8 片与 16 片均写 512 字、消费 16 次、交付相同的 512 B。另有 [5 组延迟窗](../../../out/coral_nexus/T030/load-aQcBGD/trial-2/stalls.json)：单拍读及消费各延迟 64 拍，跨线末行两次各延迟 64 拍。比较各阶段顺序和同组依赖，不要求不同组的独立事件保持全局顺序。

**反证与证明边界。** [台架](../../../out/coral_nexus/T030/load-aQcBGD/gates/mutants/r5_operand.json)跨两个实例核对 52 行、14 次消费和 10 次组释放，检出共享源提前解锁、串事务、首字提前有效和只等最后返回四种变异。[释放门](../../../out/coral_nexus/T030/load-aQcBGD/gates/formal/slice_release/cold/result.json)、操作数就绪门、模式门经 LeanHardware 冷重放；忽略早一步未归还引用的实现无法通过同一证明。时序导入仍为 `BLOCKED`：读入和存储模块受四态端口布局限制，展开核受 `rs_cleared_rob_cnt_i` 的端口默认值限制。Verilator 还报告回收链 `UNOPTFLAT`：账本在同一组合块计算占用与发布，前者仅取决于寄存状态。未据此宣称时序收敛、长 K 共同拍或吞吐达标。

**2026-12-15 [功能收据](../../../out/coral_nexus/T030/load-aQcBGD/receipt.json)。** 两个 C 读取器接受 16 个合法槽，均拒绝 72 张破坏表。旧版仿射和双 Context 共 13 例，其中缺策略一例在驱动前拒绝。`sources verify` 233 项、`cu verify` 通过；W2/W3/CU/W5/W7 分别 244/179/33/678/668 项，去重后 1,793 项通过，含 W3 容器补跑一项。隔离 validator 1,834 项通过，含按 ID 补跑的 29 个 ABI 用例；一项 prefill 不适用。改动文件钩子通过，全仓钩子保留基线失败。

归档 `~/.local/share/coral-nexus/archives/T030/load-aQcBGD.tar.gz`，SHA-256 `a5b507d2eb1784d4b9da34699865cbd56d8dfd2d5c3ff511c868a10636e0be45`。空目录解包后执行 `bash out/coral_nexus/T030/load-aQcBGD/archive.sh replay`，断网只读两次重算一致，逐一撤去 10 个关键成员均返回 2。原始窗口在 `trial-2/runs/` 和 `trial-2/stalls/`；[反汇编与 Perfetto](../../../out/coral_nexus/T030/load-aQcBGD/trial-2/derived/)按 DUT 拍对齐。

### T031：长 K 双链的片间共同拍

**功能门，不是吞吐门。** 同一 Tile 两个获授槽各保持一个输出，K 片只轮换输入组，不切换 AM。[双链 v3 程序](../../../hardware/coral_nexus/kernels/library/cu/cu_dense_k256_pair_n3_v3.S)把两个 TK2 步的 MAC 连续发出，接着读下一对数据。两条链分别提前取 A、B，使共享 A 的两个读者有不同的 PC 范围。42 轮每轮 3 个 TK2，末尾另 2 个；两链总计 6 个动作、6 个授权窗口、1,024 次真实 VLE。一次 MOVE 搬入 8,192 B 的 A，两条链分别读 256 行。B 的两个 8,192 B 子区共用另一笔 MOVE，不按地址推测消费者。

```bash
H=hardware/coral_nexus
E=out/coral_nexus/T031/slices-teMaT1
O=$(mktemp -d out/coral_nexus/r5-slice-XXXXXX)
"$H/scripts/cn.sh" cosim --scenario "$E/trial-2/plans/dense.yaml" \
  --config "$H/configs/cu_c2_n3.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --library "$E/libs/n3/libcn_cosim.so" --out "$O/run"
jq '.slices.chains[] | {instance, l_fires, m_valid_lanes, common_edges}' "$O/run/report.json"
```

输入入口不带答案，正常执行完成返回 1、`DONE / NOT_EVALUATED`。使用 `prepare_inputs` 从已签输入重建 `launch`，调用 `regrade_inputs(launch, dest, oracle=...)` 独立计算数值；再对复算结果的 `slices` 调用 `require_slice_overlap`。后者要求每条目标链有多个片、非零有效写和可回查的相邻片共同拍。它不认证用户提供的报告。短末片仅验正确性和回收，不强求重叠。

**如何读拍。** 仅多实例 R5 库在 `L` 与 `operand` 的每个事件内增加 `cn_cu_fragment/v1`，不改 `cn_cu_edges/v1` 外层帧。`group_generation`、`group_live` 为该事件所指组的上升沿前态，首次写入首字后才换代。实际 `phase_generation` 取同一 owner 的 `phase_open`，不能直接等同于静态 WAIT 序号。`cn_cu_slices/v1` 在同一原始行内连接 `L(s+1)` 与完整 tag 所指的有效 PE `M(s)`，不把填充响应、等待、消费或退休当作计算。`indexes` 中的 `row_index` 从 0 起；JSONL 行号另加 2，`L`、`compute` 为对应数组下标。旧 R5 预装样本缺少新字段时仅以旧归档复算。

**实测。** [A 槽、Context 0](../../../out/coral_nexus/T031/slices-teMaT1/trial-2/runs/dense/report.json)和 [B 槽、Context 1](../../../out/coral_nexus/T031/slices-teMaT1/trial-2/runs/dense_peer/report.json)各自独立冷启动。每条链 8 片、128 个 TK2、4,096 次有效字写、65,536 个有效 MAC，一次 seed 和一次完整的 16 行 drain。两链各有 10 个相邻片共同拍，覆盖 7 个片边界中的 5 个。实例 0 首拍 11,577（[原始流](../../../out/coral_nexus/T031/slices-teMaT1/trial-2/runs/dense/passive/edges.jsonl)第 34,730 行），实例 1 首拍 11,745（第 35,235 行）；两拍分别是下一片 B、A 的第 1 行第 6 字与上一片有效 MAC 同拍。[同库、同输入串行对照](../../../out/coral_nexus/T031/slices-teMaT1/trial-2/runs/serial/report.json)每链也写 4,096 字，输出与分账 flags 相同，但共同拍均为 0。新程序完整冷窗 27,085 个 DUT 上升沿，对照 26,498 个；**多 587 拍**。片间重叠并不保证整窗加速，也不代替三个独立块的 AT-05a。

[旧组末步保持实验](../../../out/coral_nexus/T031/slices-teMaT1/trial-2/hold-run.json)按封印动态指令选择链 0 第一片的末次 MAC。受阻 64 拍期间另一组继续写入 18 字。末消费由 11,580 推至 11,644，末次返回和释放由 11,591 推至 11,655；同组重填在 13,129。保持窗不参与正常窗的交集。另有 `2+2+1` 的普通和异常短尾：每窗 60 次有效字写、660 个有效 MAC，264 B 输出；VME/RVV flags 分别为 `0/1`、`20/5`。每次独立核对有效输入、所有 FP32 读出字、每步异常及最终 BF16 输出。[Perfetto 与反汇编](../../../out/coral_nexus/T031/slices-teMaT1/trial-2/derived/)保留实际 DUT 拍，SQL 按原始行独立求交。

**证明边界。** [前缀定理](../../../hardware/coral_nexus/verification/formal/cu/slice_release/NoEarlyReuse.lean)使用 `check_leaf.py` 冷重放得到的生产释放门定理；假设 `last_pending` 仅由已消费的 TK1/TK2 累进至实际片尾时置位。对任意长度的未完成前缀，直至末次消费的上升沿，释放均为 0，即使提前看到 `final_seen` 也是如此。去掉 `last_pending` 检查，同一命题被内核否定。真实 ingress、store 的时序导入仍受四态端口布局限制，未证明整个记分板的无界时序；其寄存器对应和禁止提前覆盖另用实体验证。

[真实组复用反例](../../../out/coral_nexus/T031/slices-teMaT1/gates/mutants/r5_operand.json)从第 419 拍开始请求同组覆盖。旧组第 420、422 拍消费，末步先返回但早先引用仍未结清；第 430 拍才释放，431 拍接收新片。放宽首个消费前的覆盖条件后，第 419 拍即被检出。5 个 RTL 变异及 [33 个原始证据反例](../../../out/coral_nexus/T031/slices-teMaT1/trial-2/mutations.json)均被拒绝。`rv_done` 按原始退休槽和边沿与逐条记录核对，不能套用 E2 的四路上限。

**2026-12-15 [收据](../../../out/coral_nexus/T031/slices-teMaT1/receipt.json)。** `sources verify` 233 项和 `cu verify` 通过。W3/W5/W7 分别 179/678/684 项，去重 1,532 项通过，含 W3 在锁定容器补跑 1 项；W2 构建集成另验 11 项。原 v2 库与 T030 逐字节相同，两个单跑和双跑的输出、退休、服务、窗口均一致。隔离 validator 1,834 项通过，含 29 个容器 ABI 节点；一项 prefill 不适用。改动文件钩子通过，全仓钩子保留基线失败。

归档 `~/.local/share/coral-nexus/archives/T031/slices-teMaT1.tar.gz`，SHA-256 `8c8b79154d0e105e1de084883e1ca9bca8024b895d79d549062b7d6b4698bec7`。空目录解包后运行 `bash out/coral_nexus/T031/slices-teMaT1/archive.sh replay`；只读断网两次复算一致，12 个独立缺件反例均返回 2。此命令重算收据，不重编 DUT 或替代独立冷证明。

### T032：有界动态选择

[程序](../../../hardware/coral_nexus/kernels/library/cu/cu_range_select.S)先把 `S` 的 32 B 搬入 Frame，WAIT 后用 `lhu` 读 `S[2:4]` 的小端无符号整数 `i`，不取低位、不作 BF16 转换。选择 `X[32i:32i+32]`，落在 Frame 的 `[1024+32i,1056+32i)`，再通过向量读写和一次回传交付 `Y`。**索引不合法时，允许已完成的选择源 S 读；被拒的 X 搬运必须是零字节，不得写 Y。**

```bash
H=hardware/coral_nexus
E=out/coral_nexus/T032/range-K8m5BI
O=$(mktemp -d out/coral_nexus/range-check-XXXXXX)
for name in left right outside; do
  rc=0
  "$H/scripts/cn.sh" cosim --scenario "$E/trial-2/plans/$name.yaml" \
    --config "$H/configs/cu_c2_n1.yaml" --backend rtl --rtl-tile-mask 0x1 \
    --library "$E/libs/n1/libcn_cosim.so" --out "$O/$name" || rc=$?
  test "$rc" = 1 || exit 1
  jq '{execution, selections, faults}' "$O/$name/report.json"
done
```

`cn_cu_inputs/v1` 不带答案，返回 1 时要区分 `DONE / NOT_EVALUATED`、`FAULT` 与 `FAIL`。用 `prepare_inputs` 重新打开双槽包和输入，给 `regrade_inputs` 传独立 oracle，按实际输入切出完整 32 B，同时检查两份 flags 均为零。合法选择的 `selections` 来自认证输入、逐 Context 的退休寄存器、P1 接受记录和线上的 MEM_REQ，不是对四个暂存寄存器的直接探测。

**Loader 边界。** [选择证明](../../../pipeline_validator/package/cu_selection.py)要求单一已完成的选择源、可证明全 u16 域无回绕的非减仿射映射、固定长度和 token。对每个合法索引运行完整解释器，分别核对两端授权、初始化、依赖、实际输出覆盖和每个输出元素的来源。第一项非法索引必须已经从至少一端越过上界；非减性排除后缀重新进入。无法证明的地址或控制流直接拒绝。只有含 `binding_select` 的 v3 包使用 `cn_cu_progress_audit/v6`，公共字段与 `selection.cases[i]` 合并才是单条路径。无选择的 v5 包及封印不变。

**实测。** [两种合法输入与域外对照](../../../out/coral_nexus/T032/range-K8m5BI/trial-2/audit.json)中，A 槽、Context 0、同一库、同一 ELF、同一 X，只改 S 第 2 字节。第 852 拍 S 终态入 W6，863 拍 `lhu` 退休；第 869 拍分别接受 `(L2, Frame, 长度) = (0, 1024, 32)` 和 `(32, 1056, 32)`，第 890 拍存入对应终态。两次 Y 均与选中子区逐字节相同，包含 NaN、符号零、非正规数和无穷。另验 B 槽 Context 1、N=3 双 pin 正反顺序和相反选择；两条退休窗不重叠，不作并发或性能主张。[Perfetto 与反汇编](../../../out/coral_nexus/T032/range-K8m5BI/trial-2/derived/)只标实际观察拍。

**拒绝如何认定。** N=1 的 `2 / 256 / 65535` 在目标提交前报 `INVALID_DESCRIPTOR`，以带 trap 的提交指令结束。N=3 单 pin 的域外选择没有这条退休：第 869 拍拒绝，随后物理隔离取消未退休项。复判要求完整前缀、对应 helper、故障环、真实隔离、W6 和 ERROR 排空，不能补造退休或把丢记录当拒绝。四个拒绝窗与 [12 种注入](../../../out/coral_nexus/T032/range-K8m5BI/trial-2/injections.json)都只有 S 读；注入身份不能作公开输入窗。混合正常与错误的多 pin 不是单 pin 拒绝证据。

**硬件与反证。** 首个参数绑定完整 owner、程序 epoch 和 Frame 代次；W1 的绑定代次在解析实际 action 时核对。可接受握手只消耗本 Context 的一份快照。无信用或 MFE 背压时内容不变，[换头实验](../../../out/coral_nexus/T032/range-K8m5BI/gates/preempt-1/run.log)中对端先接受，原请求再次呈现后也只接受一次。未分配的候选事务号不属快照。重定向或取消丢弃未接受的参数，不撤销已接受的义务。[提交器穷举](../../../out/coral_nexus/T032/range-K8m5BI/gates/domain-1/run.log)对两种方向各遍历 65,536 个 u16：共 4 次合法接受、131,068 次拒绝，另拒绝 30 种缺参组合。不是 131,072 次整机运行。

[区间门推论](../../../hardware/coral_nexus/verification/formal/cu/span/Selection.lean)使用真实 `cu_move_span` 的独立冷重放证明，覆盖域外后缀、零长和越过 4 GiB 的端点。截掉授权上界进位后同一固定证明不再成立，RTL 反例也检出。完整 `cu_move_submit` 的时序导入因未打包数组仍为 `BLOCKED`。两组 RTL 台架共杀死 13 个变异；[四个软件守卫变异](../../../out/coral_nexus/T032/range-K8m5BI/trial-2/software.json)中，跳过映射检查仍被独立输出来源检查拦截，其余三个各自放过非法输入。[52 个复判反例](../../../out/coral_nexus/T032/range-K8m5BI/trial-2/challenges-replay.json)均被拒绝。

**2026-12-15 [收据](../../../out/coral_nexus/T032/range-K8m5BI/receipt.json)。** 新物化树与五份库一致。`sources verify` 233 项及 `cu verify` 通过。contracts / CU / W3 / W5 / W7 分别 1,877 / 33 / 179 / 707 / 684 项，五套件去重 3,258 项通过（含容器补跑 28 + 1 项）；W2 构建调用方另验 11 项。旧版两库重新编译，未声称库文件相同；与 T030 对比，88 份输出、退休、服务和窗口文件逐字节一致。T031 的 v5 短尾包逐文件相同，5 个 TK1 按 `2+2+1` 分片，VME/RVV flags 为 `20/5`。隔离 validator 1,863 项通过，含容器补跑 29 项；一项 prefill 不适用。改动文件钩子通过，全仓 mypy、clang-format 和 Ruff 沿用基线失败。

归档 `~/.local/share/coral-nexus/archives/T032/range-K8m5BI.tar.gz`，SHA-256 `c30cdcfd2c549b3a2ae5610169c56a45cda7633bf1e9694ae898aa9406fd7f14`。空目录解包后执行 `bash out/coral_nexus/T032/range-K8m5BI/archive.sh replay`。断网只读复算两次收据逐字节相同，13 个缺件试验均返回 2。将 `right` 的报告伪改为索引 0 并重算成员摘要，仍被基于原始输入和实际请求的复判拒绝。归档复算不重新构建 DUT 或代替独立冷证明。

### T033：Frame 输入转 scratch

[双行程序](../../../hardware/coral_nexus/kernels/library/cu/cu_recycle_input.S)在同一物理 Frame 内交换两行，每行 16 个 BF16。先读 X1，最后读 X0，再把 X1 写进 X0 原来的字节，重读后交付 `Y = X1 || X0`。程序只需原有的 2,048 B Frame，未增加 scratch 分配。外部仍只有两条 64 B 权限：X 只读、Y 只写。内存角色转换、`INPUT_RELEASED`、W1 实体退休是三个不同的时点。

[有效窗口](../../../hardware/coral_nexus/kernels/bindings/cu_recycle_input_v3.yaml)按相对链接 PC 授权：`[0,24)` 供原输入使用，`[24,32)` 只复用开头 32 B，`[40,52)` 写回 Y。转换清除旧定义，不清零物理字节；未由新用途完整写过的部分不能读。单个全程可写的输入视图本身不授予普通 store。Loader 在实际执行路径上验证每次访问，禁止跨期旧读、重叠授权、复用后再搬入旧输入或回跳复活旧代。只签能证明顺序的向量复用，不接受无交接证据的标量与向量交叉覆盖。旧输入未转用时，原有标量路径不变。

```bash
H=hardware/coral_nexus
E=out/coral_nexus/T033/lifetime-LiZVuQ
O=$(mktemp -d out/coral_nexus/reuse-XXXXXX)
rc=0
"$H/scripts/cn.sh" cosim --scenario "$E/trial-2/plans/primary.yaml" \
  --config "$H/configs/cu_c2_n1.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --library "$E/pinned/n1/libcn_cosim.so" --out "$O/run" || rc=$?
test "$rc" = 1 || exit 1
jq '.execution, .frame_reuse.ranges' "$O/run/report.json"
```

输入入口无预置答案，`DONE / NOT_EVALUATED` 经独立行交换 oracle 和逐项 flags 比对后才可签功能通过。`cn_cu_frame_reuse/v1` 是已签进度证明中的可选子记录；`cn_cu_frame_reuse_execution/v1` 是复判从实际 owner、指令、响应、字节使能和探针重建的运行见证。`seq` 从 1 起，物理 `op_seq` 从 0 起。R5 读响应带实际 `mask`，写请求与保持拍还区分 `injected`、`interlock`；写入以 `probe/r5_entry.jsonl` 的真实 SRAM 使能核实。既不能把测试保持认作互锁，也不能把同一总线行内不相交的字节判为同址覆盖。

**如何核对交接。** 在[主样本](../../../out/coral_nexus/T033/lifetime-LiZVuQ/trial-2/verified.json)中，`old` 为最后一次旧读的请求与响应，`scratch` 为第一次覆盖请求与响应，`written` 为 SRAM 生效拍，`reload` 为新读的请求与响应。N=1 对应 `667→675`、`683→690`、`685`、`696→704`。最后一笔 Y store 在 735 关闭，744 才接受 Y 的 MOVE，765 收到外部应答，770、775 依次发布两个阶段。每个 Task 的服务记录仅有一次 64 B 读和一次 64 B 写，不是用四次行访问冒充。N=3 双 Context 按相反顺序重放，绑定号相同，物理代次分别为 1、2；两次均按各自输入重算，退休在 804、875，晚于各自第二个阶段的 789、863。

[六次受控反压](../../../out/coral_nexus/T033/lifetime-LiZVuQ/trial-2/pressure.json)分别延迟旧读、scratch 写、输出写。N=1 旧读响应推至 716，覆盖请求在 724；独立延迟覆盖时写入在 722、响应在 727，重读在 733；独立延迟 Y 时 766 关闭、774 搬出。N=3 的三个对照使用另一 Context。真实预装通路将最终交接压到 261，262 才允许复用；取消后旧回包不能解锁新一代。可按 [N1 反汇编](../../../out/coral_nexus/T033/lifetime-LiZVuQ/trial-2/derived/n1-A.disasm.txt)、[双 Context 事件](../../../out/coral_nexus/T033/lifetime-LiZVuQ/trial-2/derived/runs-dual.perfetto.json)和[延迟写事件](../../../out/coral_nexus/T033/lifetime-LiZVuQ/trial-2/derived/stalls-write_scratch.perfetto.json)对齐。时间轴单位为 DUT 边沿，不是实测微秒。11 份派生流的 1,523 个事件与实际拍逐项相符。

[原有 ping-pong 对照](../../../out/coral_nexus/T033/lifetime-LiZVuQ/regression/cases.json)独立于新程序：基线中异块的输入、输出 bank 与 PE 分别有 14、4 个共同拍。同址回填时，旧读被保持 31 拍，4323 才关闭，4331 才重新搬入；同址输出时，旧写被保持 29 拍，20145 关闭，20153 才开始搬出。两者都有真实的顺序等待。这个对照说明不相交访问仍能推进，不能用它推断新程序获得吞吐收益。

**物理边界。** W1 对每个存活 Context 分配独立 Arena；同一 CPU 地址并非同一物理存储。按已授权槽和 Arena 代次解析 backing，连续占用期间钉住完整 owner、程序 epoch 和 Frame 代次。不明确的危险访问等待；两次只读可共享。预装一笔 MOVE 供多个读者时，直到最后一行的实际交接才解锁。取消撤销未发工作，已受理的读仍保护整逻辑行，包括拆分行；即使 `live/stream` 下降也不能凭取消解除。错误回显是 ingress 的局部反例；W4 桥对违反返回身份合同的错误仍报不变量故障，不承诺整机恢复。

[区间固定目标](../../../hardware/coral_nexus/verification/formal/cu/interval/FrozenSpec.lean)对生产 `cu_interval_guard` 逐槽证明，涵盖未知 backing、读写方向、零长、别名、相邻半开区间和 33 位进位。移除 WAR 保护，独立冷重放拒绝，RTL 断言也检出。[70 槽差分](../../../out/coral_nexus/T033/lifetime-LiZVuQ/gates/formal/fold-2/receipt.json)核对 1,434 组握手；[原账本差分](../../../out/coral_nexus/T033/lifetime-LiZVuQ/gates/formal/ledger-1/receipt.json)核对 1,727 拍、43,175 个输出观测。两者均为有限实证；R5 完整 ingress 和 ledger 时序因四态导入不支持端口布局而为 `BLOCKED`。独立 [C1/C2 发射归约](../../../hardware/coral_nexus/verification/formal/cu/interval/BridgeLaunch.lean)只证明拆分 READY 归约前后对所有二态组合等价，不扩大桥的在途数。

**AT-05 签收。** [正例](../../../out/coral_nexus/T033/lifetime-LiZVuQ/at05/positive.json)与[反例](../../../out/coral_nexus/T033/lifetime-LiZVuQ/at05/negative.json)分别复评。[总收据](../../../out/coral_nexus/T033/lifetime-LiZVuQ/receipt.json)绑定四个同源库，覆盖 32 份重封拒绝、64 项运行证据扰动、4 个软件守卫变异、21 个顺序及发布变异、9 个 ingress 变异、6 个账本变异和 5 个桥变异。W4 桥独立运行 613 项检查，含取消前后和部分掩码已发分段排空。N=1、N=3 的 UNOPTFLAT 根与上卡分别相同，不代表整机零告警。

注册集合去重 3,290 项，另验 W2 构建调用方 11 项。W5 重新完整通过 739 项。W3 首次退出 1：C045 共用仿真超时导致 3 个 setup error，按原配置重跑该文件 4 项全过；最终 ingress 另跑 2 项，容器补验 ABI 1 项，按原 ID 覆盖 179 项。隔离 validator 1,895 项适用通过（含容器补跑 29 项），1 项不适用。所选路径钩子通过，全库钩子保留既有 mypy 4 处、clang-format 和 E741。功能通过，性能未评估。

归档 `~/.local/share/coral-nexus/archives/T033/lifetime-LiZVuQ.tar.gz`，SHA-256 `2457f070d3e1961c5ef5cad8d2237090a2d6303678a26f81f6b227a09733788a`。在空目录解出后执行 `bash out/coral_nexus/T033/lifetime-LiZVuQ/archive.sh replay`。断网、只读重算两次一致；分别移除 15 个必要成员均报不完整，篡改最后旧读拍并更新外层摘要仍被独立复判拒绝。
