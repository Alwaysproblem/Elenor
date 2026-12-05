# C048 设计决策：封印的 VME 策略如何到达 oneTile

**状态：已实施。** 首批 matmul full/tail 在 `attempt-002` 通过；`attempt-003` 在同一份最终 C2 oneTile 库上完成四族八例、INT8 和两类错 seed 的受控拒绝。见 [C048 验收记录](G3_compute.md#c048)。下文保留原决策依据和备选项；`attempt-001` 仍仅是 G1 v9/ISA 证据。数值语义、PROGRAM wire 和既有 C ABI v2 结构未改。

## 在哪里失去信息

1. [Loader](../../../pipeline_validator/package/loader.py) 验证包、ELF 和目标，再编译该 kernel 的模式、转移、chain 与 drain 策略。[ProgramService](../../../pipeline_validator/cosim/program_service.py) 的 `TrustedVmeProgramSetup` 用 `(program_id, version, package_hash, program_epoch, slot_address)` 将 64-bit 策略字流绑定到一次安装。`to_c039_setup()` 仅投影原有安装字段，不携带这些字。
2. [C ABI v2](../../../hardware/coral_nexus/sim/cabi/cn_abi.h) 的 `CnBeginCfg.setups` 指向 `CnProgramSetup[]`。这些记录表达身份、slot/text 放置、长度、摘要及入口；没有策略指针、长度或传输操作。[RtlTileBackend](../../../pipeline_validator/cosim/rtl_backend.py) 将这一数组交给 `begin`。`package_hash` 承诺内容但不是内容本身，RTL 不能由 hash 还原模式表。
3. [PROGRAM wire](../../../hardware/coral_nexus/protocol/wire_schema_v1.yaml) 的 `PROGRAM_READ_RESP` 虽有 blob，[生产者](../../../pipeline_validator/cosim/program_service.py) 提供的是已登记的 `image.text`，`PROGRAM_INSTALL_ACK` 核对这段 text 的长度和摘要。追加 policy、把它伪装为代码、复用保留字段，都会改变既有解释。`PROGRAM_READY` 发布 local handle，不发送声明表。
4. [C045 RTL adapter](../../../hardware/coral_nexus/rtl/vme/vme_program_policy_adapter.sv) 要求真实的 `policy_load_valid_i/ready_o/word_i` 和相同安装身份。unit bench 可以驱动这些端口；它不证明生产 oneTile 能驱动。C ABI v2 的退休记录也只有一个 `fflags` 字段，不能把它同时充作 RVV 与 VME 两个独立账本。
5. [C046 的 VME 账本](../../../hardware/coral_nexus/patches/w3/0401-vme-bf16-gate-drain.patch) 从 `cn_zvt_flags_valid_o` 和带 owner 的 delta 累计 OF/NV，按 Context reset 清零；它不是 v2 `CN_REC_RETIRE` 内的 `fflags`。单纯增加退休记录采样频率不能补这个缺口。

## 启动门的信任边界

`CN_VME_NATIVE` 表示库有执行能力，不表示所有 Task 都是 VME。对生产 Loader 验证的 VME 包，`bp_vme_attach` 在首个 tick 前，把策略和区间表绑定到 `bp_begin` 的一条确定 setup。**需要两张表**来自这次 attach 的身份；**两张表已经可用**来自 DUT 对相同驻留身份的实际激活。两者不可用同一个 `slot_is_vme` 位代替：若用「策略已激活」来决定「是否需要策略」，缺策略的情形恰好会绕过检查。同库的标量和普通 RVV 包仍走 v2 setup，不要求 VME 表。

边界：裸 `CnProgramSetup` 没有 kernel class。若调用者只给 v2 字段、从未声明 VME attach，RTL 不能单凭哈希或 descriptor 数判断包应属于 VME。生产 Loader 已拒绝把 VME 包交给标量 launch 路径；这不等于裸 ABI 客户端也有同样保证。若要求在该边界外仍能在取第一条指令前拒绝，须独立评审带可信 class 的安装身份；不能复用保留位或把所有未 attach 的包判错。

oneTile 对照（`out/coral_nexus/risk-review-8rICO6/attach-{full,truncated}/observation.json`）：同一份 `matmul_kblock` 的 text 安装均已 ACK，6 个 range beat 均到齐。完整 policy 的 21 字均握手后，实测一次 entry、408 条退休、HBM 输出正确；省去末尾 COMMIT 时，20 字已握手但 `policy_active=0`，至 Group cycle 5232 仍为零 entry、零退休。后者是**禁止执行、等待激活**，预算耗尽为 `INCOMPLETE_TIMEOUT`，不是受控 fault，也不是成功终态。单元覆盖还要求迟到的合法表可以解除等待，且等待不阻塞另一 Context 的非 VME Task。

## v9 的停线条件（历史基线）

- 包层可登记 kernel 与自有表、检查 launch、校验 ELF 与资源。它只证明包是否合法；oneTile 运行时不得落回 `reference` 表，不得用编译期常量或测试文件驱动 DUT。
- 停止需要新策略传输或新 flags 出口的 RTL/cosim 接线。不得扩写 v2 struct、偷用保留位、另加未批准的导出函数，或以校验器/Spike/单元 RTL 代替 oneTile。没有 DUT 输出及 flags 时，C048 数值验收保持 **BLOCKED**。
- W5 的 launch 合法性不等于给 W3 指令分配字段。[C012](../../../hardware/coral_nexus/protocol/w3_vme_decl_abi_v1.json) 规定声明种类与 E1/E2 消费点，但 `carrier.bit_positions`、`width_bits` 仍是 `unresolved`。C017 已分配的 CSR **地址**不是新的 `chain_id` 位域授权；不能用 testbench 直接驱动的信号反推一个软件 ABI。

## 已选实施路径与未选备选项

G1 v9 已回答“**这份 binding 合法吗**”，没有回答“**哪个生产端点执行它**”。[C048 验收记录](G3_compute.md#c048) 中，四族两个形状的实际 ELF 在 Spike 上比较了 3056 个输出字节，零差异；没有可安装包，也没有 oneTile DUT 输出。下面是设计提案，不改变 v9 封印、PROGRAM wire、C ABI v2 或数值语义。

### 1. W3 声明载体与 W5 原生入口：解除 `NO_ABI`

**推荐**：保留 C017 已分配的五个逻辑 CSR，以 CSR 名区分 START、END、FIRST、CONTINUE、FINAL。另行审批 W3 的写指令形式、哪些声明无操作数、哪些操作数选择封印链、越界与保留值如何拒绝。不要把 RTL 的 `decl_wr_chain_id_i` 宽度当作软件编码。备选是按 PC 绑定声明表，但还需冻结重定位、循环、重放与 redirect 的匹配规则；同一 MAC 指令地址可执行多次，PC 本身不能区分 FIRST 与 FINAL。

W5 从同一计算模板生成独立 native entry，把声明放在**实际种子、各次 MAC 和 drain 边界**；不是在已链接 leaf 两端各加一条 START/END。leaf 的 `ret` 是返回调用者，不是 Task 完成。发布时审计最终 ELF、两槽放置、资源及 `policy_pin`/`slot_pin`，只对新的原生映像计算包身份。

**受控 asm 块的边界也须封印。** 推荐从受控模板的起止标签，经最终链接生成相对 text 的半开指令区间 `[begin, end)`；Loader 核对区间有序、不重叠、端点位于指令边界且不越出该映像，随该包身份安装、失效。这个区间只说明“指令是否在受控块内”，不编码动态链位置。备选是显式的块进入/退出指令，但要另行定义其在跳转、取消和重放时的状态恢复。两种方案都需审批，v9 当前不携带该边界信息。

**放行条件**：反汇编与实际执行均可核对 START → 合法模式下 seed → FIRST/CONTINUE/FINAL → 受控 drain/输出 → END；E1 等待不消费声明，E2 对同 owner 仅消费一次。未知链、缺恢复前导、重复 FIRST、未闭链 END 必须拒绝；单纯收齐 CSR 名称不能通过。

### 2. Loader 到 Tile 的策略安装：解除 `VME_POLICY_TRANSPORT_UNAVAILABLE`

**推荐**：在 PROGRAM wire 之外，单独版本化 trusted setup；协商能力后，由 Loader 按 `(program_id, version, package_hash, program_epoch, slot_address)` 提交有界 policy 字流。复用 C045 的 staging/commit：text 安装与摘要校验、策略完整提交、驻留身份三者均成立后，才允许该 slot 执行。缺能力时在启动前拒绝；旧标量客户端继续走原 v2。即使不改旧 struct，新增入口也属于接口变更，须单独审批。

**备选**：版本化 PROGRAM 安装消息，定义策略分帧、完整性与 ACK；优点是走统一安装通道，代价是重开 wire 及各语言 codec，并重新证明可信来源。不能把 policy 附到 `PROGRAM_READ_RESP` 的 text blob。**放行条件**：相同数值 profile 下分别冷装 full 和 tail、热用及失效重装；背压不丢字，错代、错 slot、截断和旧表残留均不得激活，历史标量包仍可加载。

### 3. L2 与 Frame 的数据搬运：确定谁保证输入就绪、谁发布输出

[W5 `vme_frame` 合同](../../../hardware/coral_nexus/protocol/w5_package.contract.yaml) 将 `native_mover` 留为 `unresolved`；控制面 descriptor 指定搬什么，不证明搬过。**推荐**由 Tile launch agent 驱动现有 MFE：按已校验的 role、Task 绑定与 Frame generation 解析两条输入和一条输出。两条输入的真实完成事件齐备才启动计算；最后一次本地 store 可见后才能从 Frame 搬出，输出搬运完成后才发布 `output_ready`。scratch 留在本地，不进入输出搬运。

**备选**由 kernel 自发 `mfe_submit/wait`；当前 v9 对 `vme_frame` 明令禁止，选它必须先重开 W5 helper/descriptor 权责，不能两边都提交。**放行条件**：用同形但内容不同的 A/B 检出交换；延迟一路输入或输出 ACK 不得提前启动或发布；取消后在途请求结清或隔离，不得越过 Frame 生命周期。

### 4. 生产 oneTile 与共享 L1：让 VME 真正执行并安全退休

[当前 Core 生成器](../../../hardware/coral_nexus/rtl/scalar/NexusScalarCoreEmit.scala) 默认关闭 RVV/VME；[标量 top](../../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv) 使用两个 descriptor，并把 `region_ended_i` 接常真。[向量 LSU](../../../hardware/coral_nexus/rtl/scalar/NexusScalarLsu.scala) 经 `LsuV3` 的 legacy 总线，不是 C031 标量小宽度传输。仅打开生成开关不能完成接线。

**推荐**保留标量 target，另生成 C2 VME oneTile；使真实 Core 的 E1/E2、mode settle、cancel、store 可见和 retire 与 C044–C046 模块握手。向量 LSU 与 MFE 访问**同一** W4 Frame；在尚有 owner 的发起点保存 Context/generation 与请求关联，匹配真实响应，不从地址或当前运行 Context 反推 owner。共享现有端口仲裁还是增加 requester 是实现取舍，两者都不能用影子 RAM 或固定延时 ACK。

**块边界的生产者**：[策略前端](../../../hardware/coral_nexus/rtl/vme/vme_decl_front.sv) 对 `vset*` 用 `ctx_inside_asm_block_i[c]` 区分块内与块间；当前 adapter 只透传，unit bench 驱动它，标量 top 没有生产者。按 §1 的推荐方案，在 mode check 时用**该指令**的 PC、owner 与驻留映像身份查询区间，而非用 fetch PC 或可跨 redirect 残留的 Context 布尔值。若同拍同 Context 多 lane 跨块，须逐 lane 传分类，或拆拍后再使用现有每 Context 一位的接口。查不到匹配的已安装区间表时拒绝 launch，不能默认“块外”。

**必须有一拒一过的 native 用例**：块内 `vsetivli` 应报 `PFLT_VSET_INSIDE_ASM_BLOCK`；若把输入接常低，这个负例会漏掉。反之，[matmul full](../../../hardware/coral_nexus/kernels/library/matmul/matmul_kblock.S) 和 [tail](../../../hardware/coral_nexus/kernels/library/matmul/matmul_kblock_tail.S) 的逐行 drain 都在 `vtmv.v.t` 后、`vfncvtbf16.f.f.w` 前执行 `vsetivli`；把输入接成 `region_active` 会误拒合法的块间切换。正例必须观察当前封印表允许的 `模式 → CLEARED`、RVV 收窄和 store，再观察下一行首次访问 mt 前由 `mset*` 经 restore 转移恢复到本模板的模式；去掉恢复前导应报 `PFLT_MISSING_RESTORE_PREAMBLE`。只在 TB 手工切换该输入不计为接线通过。

**放行条件**：用延迟响应、部分写掩码、同 slot 换代验证读写归属及未写字节；A 取消不污染 B。[lease](../../../hardware/coral_nexus/rtl/vme/vme_region_lease.sv) 必须观察 END、已接受工作结清、`state_free` 和可靠 `region_done`；`state_free` 不得提前唤醒下一 owner。错误路径不能产生成功退休，原 C1/C2 标量回归不得退化。

### 5. 两套 flags 与 run 证据：让成功可独立判定

**推荐**在同一版本化能力边界上提供只读的任务级观察：绑定 Task、Context/generation 和包身份，在最后相关更新完成、Context 复用或清零之前锁存 **VME OF/NV** 与 **RVV IEEE flags**。须定义每次任务的初态及更新窗口；不能把两个累计值简单相减作为 delta，粘滞位可在前后两次任务中重复置位。备选是版本化 trace 事件，复用验证通道，但必须证明无丢失且窗口完整。两者都不能从 Spike 合并的 `fflags` 拆出 DUT 的两个账本。

**放行条件**：分别用仅触发 VME flag、仅触发 RVV flag、两者均为零的定向输入检出串账；相邻任务重复置同一位不得漏记。每个正例同时保留两份 flags、实际输出字节、原生退休与资源闭包；缺一个证据项均不判 PASS。

## 审批与执行顺序

1. **先定接口**：W1/W2/W3/W5 确认声明载体、策略安装和 flags 观测；W4/W5 确认唯一 mover 与 owner 传递点。位宽、字段和编码由后续规格冻结。任一方案要求改 wire 或 C ABI 时先独立评审，不在 C048 内隐式重开。
2. **再打通一条真实路径**：以 `matmul_kblock` 的双输入、共享 Frame、原生入口和可读回输出为第一例；紧接 `matmul_kblock_tail`，证明选中的是当前封印表而非全局 reference。单元握手通过不代替这两次运行。
3. **最后关闭 C048**：四族 × full/tail 全部走 `cn package → Loader → cn cosim --backend rtl`；以 C047 独立期望逐字节、分账本核对。INT8 在真实运行时拒绝，错误输出 dtype、缺 ins/outs 在构建期拒绝；翻转一个实际输出位或任一 flags 位必须使判定失败。归档绑定、包/RTL 摘要、实际值和终态后才向 C052/C053 交接。在此之前保持 `BLOCKED`，不把已有 ISA 证据重新标为 DUT 证据。
