# T004：N=1 执行 provider 增量评审（不替换 T002 修订 2）

## 决策与当前边界

仅 `cu_c2_n1` 允许新增**独立协商**的执行 provider。T002 的 `cn_cu_setup/v1` 仍为 transport-only；不得改变任一封印成员、扩大 v1 的 class mask 或将 v1 的 `envelope_active` 接到执行门。`cs1_c2`、旧 scalar/RVV/VME 不变；`cu_c2_n2/n3/n3_rvv` 的完整构建仍归 T007。目标配置中 `support` 是 T002 时的历史实现状态，不是可翻转的运行时授权位：新 provider 必须有另列的能力清单、库名和签收记录，不能覆盖原配置或冒用旧库。

[T002 接口基线](../../../hardware/coral_nexus/protocol/CU_PROTOCOL_FREEZE.v2.json) · [T003 装载验收](../../../hardware/coral_nexus/verification/contracts/cu_t003_package_receipt.json)。本文件是工程授权下的评审输入，**不是独立签核或执行许可**。

## 协商、身份和激活

| 边界 | 请求与权威来源 | 接受条件；失败效果 |
| --- | --- | --- |
| 库发现 | 新命名空间 `bp_cu_exec_caps_v1`；独立的期望版本、结构长度、T002 candidate、N1 capabilities SHA、构建/物化记录 | 版本、目标、库摘要及硬件读回一致。仅此探测不建表、不准入；无符号、截断、错目标或旧库直接拒绝，不尝试 v1 或裸 v2。只有具有实际实现的库才能返回支持。 |
| PROGRAM 配置 | 新入口 `bp_cu_exec_bind_v1`；受信 Loader 从 T003 已验证的 A/B ELF、包和编译控制面导出不可变表，按 `program_id/version/package_hash/program_epoch/slot_address/text_base/text_bytes/text_sha256/entry_pc` 对照 counted setup；完整 target、policy、Frame 区域、已证栈及有序 action/event 表绑定到该身份 | 先检查整个槽集合，再原子发布；拒绝重复槽、未知字段、截断布局、字节序/长度不符和陈旧 epoch。不得以一次请求自报的摘要证明同一请求提供的表。普通驱动无权提供替代 Loader projection 或直接写 RTL 功能引脚。 |
| 会话隔离 | 会话一旦选择 v1 暂存、旧会话执行或新 CU 执行，即不能在原会话切换模式；在第一次 CTRL offer、tick 或策略绑定后不得重新协商 | 同一 program identity 不因另一路径持有匹配 hash 而获得旧或新执行权限；混用前置调用顺序均应拒绝，无额外握手、无发射、无新搬运。 |
| 槽激活 | 双槽独立；程序服务的实际 install/ready、同槽完整 trusted identity、RTL 已接受的完整策略表、有效范围表/代际，在锁存点共同匹配 | 分段配置只能写非活动影子；整表核对成功后才可切换。失效优先于同拍 entry；在途旧操作只使用接受时的快照。A 的 READY、B 的表或上一代 commit 不能拼成一个有效槽。 |
| Task 入口 | W1 将真实 `TaskKey/tile/ctx_slot/ctx_gen`、Frame、binding 权限/extent/generation 与已驻留槽匹配；缺失是**不发射**，已确定冲突是**受控拒绝** | 原生 VME 原样等待 mover；仅合格的 CU Task 可越过 `mv_inputs_ready`，mover 不代发。非零栈的顶址/边界来自同槽 T003 审计和同代 Frame；不可接受未经证明的窄化或无来源的 SP。 |

新入口名仅是此增量的接口提案。不得把未审核的二进制编码、私有 C 结构布局或任意空闲 CSR 当成已冻结接口；`nexus.cu.*` 沿用 [T002 分配与已知向量](../../../hardware/coral_nexus/protocol/cu_carriers_known_vectors_v1.json)。生产接入前，独立 reviewer 须核对**精确**的公开头、序列化布局、长度/容量、拒绝向量、各端版本，以及冷重放证据。受信入口与非受信传输分开；编译期宏、环境变量及 testbench 绑线都不是运行时授权来源。

[候选 C 接口](../../../hardware/coral_nexus/verification/contracts/cu_exec_n1_candidate.h)和[独立表向量](../../../hardware/coral_nexus/protocol/cu_exec_n1_candidate.json)规定本机 LP64 调用与无填充小端槽表，两者不是同一种布局。**库文件摘要由装载方从实际文件重算**，与批准的 build receipt 及物化树比对；再核对实际库返回的 contract/T002/target 摘要。旧 v1 库仍按原名与原接口回归。

`bp_cu_exec_bind_v1` **新建** exec 会话，绑定调用不接收旧 handle，不存在将 v1 会话升级为 exec 的操作。受信 [Loader 投影](../../../pipeline_validator/cosim/cu_exec_projection.py)使用 `load_file` 验证过的实际 ELF 和控制面；重新计算包摘要、可执行字节摘要及 ELF 进展报告。核对双槽的整份 `CnProgramSetup`，按 binding/action 的固定序列生成 table SHA。`bp_cu_exec_attach_v1` 的非受信输入不带「期望摘要」：接收方深拷贝、重算摘要和结构、整批匹配后才可交付影子表。T003 的每个 move 已在编译出的真实 Frame 半区内，投影保留其上界而不传无界名称；非零栈上界由实际 ELF 对 SP 的建立得到，要求获准 Frame 基址加上界满足 RISC-V 标准调用约定的 16 字节对齐。

`bp_cu_exec_drive_v1` 是新 P0，复用 `CnIoVec` 的传输布局，但 exec handle 上的裸 `bp_drive` 和 v1 mutation 均须拒绝。候选头/表消费者不导出可执行库。写满 4 GiB 的 binding 必须用可表示 `2^32` 的已授权 extent 进行两个端点的检查；旧 MFE 的 32 位 `size` 不能直接截断接线。旧目标保留原解释。

## 不依赖新 ABI 编码的 RTL 合同

- **双端范围**：对静态记录取表中两端；动态记录必须四个字段齐全，新提交的 token 等于该动作已分配的 event。每次提交同时锁存两端相对偏移、非零字节数、方向与完整 owner。两端均在同代授权 extent 及已封印子区内，BF16 按 2 字节对齐，不依赖 32 位回绕。L2 binding 可达 `2^32` 字节，不能将 extent 本身截断为零。检查失败在 credit/背压前同时遮断 valid 和 ready；合法无 credit 才是等待。
- **顺序与结算**：未知旧地址保守处理；同 backing 的 WAR、RAW、WAW 等真实结算，读/读不冲突。记录核心未上 DBus 的早期读写、已受理的 MFE 本地腿和取消后仍可能抵达的回包。标量/向量读按真正消费，写按 storeComplete 和 bank 释放，MFE 按匹配真实 terminal。不得把退休、单一 busy 或先到的任意一条终态代作所有结算。
- **身份映射**：逻辑代际沿用 T002 的 64 位容器；原 `mfe_desc_t.txn_id` / `mfe_terminal_t.txn_id` 为 32 位。新账本须保存完整 owner、logical token/incarnation、程序/Frame/binding 代际；使用受控分配的唯一传输 tag 反查，不能用低位截断代替。终态后仍需消费 WAIT 引用，取消需有确认，无生产者的 WAIT 当拍 fault。旧 tag 在迟到窗口无法证明已关闭时不可复用；穷尽则拒绝新事务，不能超时回收。旧 FIFO、旧 `desc_index_of` 不接管 CU。
- **复位与取消**：冷启动无有效授权/义务；局部取消封住新发，保留旧操作直到已完成或确认隔离。暖复位/重装不得单方面清空旧 tag 继续发新；不承诺回滚已可见外写。

## 两道验收不能合并

1. **接口增量签核**：核对固定 candidate hash、公开接口/精确字段、已知向量和负例、T002 原封印以及 CS1/v1 兼容。作者不能给自己签字。此门可准许连接实现，但绝不能报告真 DUT 已经可执行。
2. **T004 生产验收**：正式 `cn build --config .../cu_c2_n1.yaml` 输出新库和绑定当前源码的 receipt；正确包及旧包/错槽/错代/截断表/mixed session、双 carrier 和 cancel、真实核心/MFE 结算、无 producer WAIT 与有效的行为变异。按 [T004 卡](T004.md)交付四个 RTL bench、旧路径回归和 LeanHardware 固定目标、独立冷重放及 axiom audit。只有实际库通过才开放生产执行；通过接口检查、抽象证明或 testbench 不能代替这一门。
