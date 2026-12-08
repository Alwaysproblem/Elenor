# CN-G1：合同生成、容量实证与联合封印（C009–C020）

阅读[执行总指南](../execution_guide.md)后逐卡执行。以下源文件均为未来创建目标；`cn unit --suite contracts` 的 runner 已由 C003/C008 提供，**每卡新增自身的实际 validator 和正负例**，不能让空 suite 返回成功。合同草稿可用于构建校验工具和 bootstrap ELF；正式运行仅消费 C020 联合封印。

<a id="c009"></a>

## C009 — 边界身份、消息、预算与 CSR 空间合同

- **任务**：W1-01
- **前置**：C008
- **建议 commit**：`feat(coral-protocol): define typed boundary identities and lifetime budgets`
- **输入/先读**：[W1 计划](../implementation/W1_Boundary_Cosimulation_Plan.md) §7；总计划 §3.3；`V/execution_ir.py` 的 Grid/Task 身份与上游 `Csr.scala` 占用表。
- **修改边界**：新增 `H/protocol/{cn_protocol_v1.yaml,channel_budgets.yaml,lifetime_bounds.yaml,csr_name_map.yaml,extract_upstream_csr.py}`、contracts suite 的身份/预算测试；本卡不改 TileGroup 运行路径。
- **实现步骤**：
  1. 定义 wire ID 与恢复映射：Task、Context、指令、子操作、事务和 transport 序列分别有域；重复表达的 root/grid generation 必须相等，不能按 PC 匹配完成。
  2. 登记 CTRL/EVENT/PROGRAM/MEMORY/DEBUG 五通道及独立预算，已有 Stream 消息归 MEMORY 子队列。P1 唯一接受、P3 只提交 P1 快照、P4 下拍响应写入协议。
  3. 从固定来源提取已占 CSR，新增声明只登记逻辑名和权限；按容量/发射率/消息寿命的同单位上界推导约束，禁止把“条目数＋周期数”直接相加或写死 0x7c0 可用。
- **验证**：本卡增加 contracts case；同一个 txn 的 HOLD/FINAL 必须是不同合法阶段，transport 重放不能重复副作用。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：合法身份往返后仍能区分同 PC 双 Context、同 slot 不同代；重复 stage/stale generation/CSR 冲突各有明确错误，单 Context 不产生零宽字段。C010–C017 消费 draft schema；此时未封印、不启动 CS1。

<a id="c010"></a>

## C010 — 原生 owner、指令、配置与退休合同

- **任务**：W2-01
- **前置**：C009
- **建议 commit**：`feat(coral-contract): specify native owner tags and retirement boundaries`
- **输入/先读**：[W2 计划](../implementation/W2_Context_UCE_Plan.md) owner/接口任务；上游 `hdl/chisel/src/coralnpu/RetirementBuffer.scala`，不是错误的 `scalar/scoreboard.scala` 路径。
- **修改边界**：新增 `H/rtl/scalar/doc/{rob_tag,ctx_ctrl,retire_record,oracle_requirements,perctx_issue}.yaml`、`H/protocol/field_requests/w2.yaml`、contracts 验证。不得在本卡只改 Core IO 而留调用方不可编译。
- **实现步骤**：
  1. 定义覆盖 scalar store/fault/长延迟写回/RVV 子操作的完整 owner tag；ROB slot 必有 generation 或等价 op_seq，不用 Context＋裸 slot 防复用。
  2. 指定四 lane 同 Context 前缀接受、eligible RR、定向 fetch epoch；架构配置退休提交、操作 dispatch snapshot、flags delta 先存条目后在退休时合并。区分普通 GPR completed 写回与 CSR 提交时刻。
  3. 给 W3/W4/W6/W7 提供明确 ready/valid、cancel、park、retire-record 字段和 ownership；非译码/上下文对象不跨 C ABI。Context 复用须旧义务关闭与可靠 completion 消费。
- **验证**：使用合法/错配的结构化样本校验 consumer 解码及资源边界，不以搜索 OwnerTag 字符串作证明。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：同 Context 重用 ROB slot 的旧结果不能被解释成新 op；C1 常量退化、C2 双分区均可表达。W2-01 自身合同完成；C020 对齐全部包，C026 起才修改实际 RTL。

<a id="c011"></a>

## C011 — 精确数值合同与固定上游 KAT

- **任务**：W3-01
- **前置**：C009
- **建议 commit**：`feat(coral-numeric): specify bit semantics before implementing the oracle`
- **输入/先读**：[W3 设计 §6/§8](../components/W3_RVV_VME.md)、[W3 计划](../implementation/W3_RVV_VME_Plan.md) 数值任务、C006 原核基线。旧草稿中的示例向量必须重新按数值合同计算，不能原样抄成 golden。
- **修改边界**：新增 `H/protocol/w3_numeric_profile_v1.yaml`、`H/verification/numerics/{numeric_contract.md,known_vectors.json,upstream_probe/}`、相应 contracts/numeric-bootstrap suite；W7 的独立 oracle 不在本卡实现。
- **实现步骤**：
  1. 明确有限宽乘树、jam、TK 分组、内部 ROD、乘级 widening 溢出 Inf、累加 ROD 溢出 max-normal、signed zero/NaN/subnormal/mask。最终 BF16 RNE 是另一边界，VME OF/NV 不限制其他 RVV 指令自身的异常位。
  2. 对固定上游生成参数和小型实际 RTL 单元作定向探针，保存输入/期望/actual bits 与参数证据；它是 DUT 合同核对，不冒充独立 oracle。
  3. 用可独立推导的精确向量及边界值固定规范；masked Inf/NaN 不参加 special 分类、不因乘零生成 NV。KD-01 登记 raw Spike/MPACT 的累加溢出差异，不改已选 RTL 合同来迎合参考。
- **验证**：本卡实现 numeric-bootstrap suite（用 C004 已锁上游工具，不需要 CS1 target）。

```bash
cn unit --suite contracts --out "$EVIDENCE/contract"
cn unit --suite numeric-bootstrap --config "$P0" --out "$EVIDENCE/numeric"
```

- **通过/交接**：规范每条规则有定向输入与可复核结果；覆盖真实溢出、mask、抵消、TK 分组，不能以 grep 常量或高精度“接近”替代。产物标 experimental；C047 独立重建 oracle，尚不标数值能力 supported。

<a id="c012"></a>

## C012 — E1/E2 区域声明与 kernel 级模式表

- **任务**：W3-01
- **前置**：C010、C011
- **建议 commit**：`feat(coral-contract): separate prequeue lease requests from declaration consume`
- **输入/先读**：W3 设计 §3.2；[W3 计划 §16/§20](../implementation/W3_RVV_VME_Plan.md) 最新勘误；[W5 设计 §4.2.1](../components/W5_Kernel_Image_Runtime.md)。
- **修改边界**：新增 `H/protocol/w3_vme_decl_abi_v1.{md,json}`、`field_requests/w3.yaml`，扩展 numeric profile 的模式表 schema、contracts case；实际 CSR 数字仍归 C017。
- **实现步骤**：
  1. 定义 E1：目标指令到 Context 发射头且 valid、未进共享 RVV 队列时申请 lease；无实例由 W3 登记唯一 waiter 并 park。E2：grant 后真正被前端接受时一次消费 pending。E1 可读 pending，不可消费；不能等 accepted 才登记等待。
  2. 定义 grant 后下游背压、取消/redirect、未消费声明与已接受操作的不同清理路径；grant 已取得的资源即便目标尚未 accepted 也必须结算，不宣称“未 accepted 必然无副作用”。FINAL 不自动 drain，END 不自动释放，可靠 region_done 后才转交。
  3. 模式/转移表绑定当前封印 kernel。参考 seed/drain `(16417,18)`、BF16 `(16418/16450,265)` 仅属参考模板；块间 CLEARED→恢复合法，其他尾块有自己受检表。通用拒绝针对超出当前表/权限/精度，不做三编码全局白名单。
- **验证**：本卡增加可执行的状态/合同校验样本；同一合法尾块表必须能被 generator 与 loader schema 接受，缺恢复前导的访问拒绝。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：样本覆盖 E1 未 grant 时队列为空、grant 后 stall pending 不被吃掉、一次 E2 后重复消费拒绝；尾块表正例和 CLEARED 正例通过。C020 收录完整 W3 合同；真实进展证明在 C044/C053，不把合同校验当 RTL PASS。

<a id="c013"></a>

## C013 — 内存、页授权、资源预算和端口合同

- **任务**：W4-01
- **前置**：C010
- **建议 commit**：`feat(coral-contract): define memory ownership and bounded resource lifetimes`
- **输入/先读**：[W4 计划](../implementation/W4_Memory_Subsystem_Plan.md) 合同任务；`V/memory/{transfer,arena,page_pool,mshr}.py`、`hardware_config.yaml` 的现状。先读既有 AccessLease 事务集合，不把已存在的 acquire/release 再实现一遍。
- **修改边界**：新增 `H/protocol/{w4_memory.contract.yaml,field_requests/w4.yaml}`、`H/configs/w4_memory_constraints.yaml`、`H/scripts/derive_w4_bounds.py`、contracts tests。
- **实现步骤**：
  1. 声明 L1 bytes/cache/MSHR/Frame/hold/bound 归 RTL、L2/NoC/HBM 归 Python；返回字段包括 Context/事务/分片/视图分配代，不能以普通 binding 名替代实际 allocation provenance。
  2. 固定 scalar/RVV 本地窗口、MFE typed binding＋offset 全宽外地址、逐页原子 acquire 与终态 ACK release；取消、确认隔离、旧响应、信用和在途引用分别记账。
  3. 用静态包络计算 bank/Frame/MSHR/响应/窗口预算。输入早释放按 Task/all_tasks，剩余 pin 退休幂等；不修改 L2 物理回收粒度。Profile gate 只挡新数据 issue，不挡完成/维护/程序通路。
- **验证**：本卡新增推导器与 contracts suite，输出与独立小规模手算一致，越界/负容量/权限/单位混淆拒绝。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：完整生命周期和守恒式能覆盖 hold→bind→retire、refill waiter 存活、外写真实结算；本卡合同完成，W4-01 到 C020 联合 seal 才关闭。C023/C029/C055 消费，不能另建 Python L1 执行账本。

<a id="c014"></a>

## C014 — 映像包、显式 binding 与 helper 合同

- **任务**：W5-01
- **前置**：C012、C013
- **建议 commit**：`feat(coral-contract): specify sealed kernel bindings and resource manifests`
- **输入/先读**：[W5 计划](../implementation/W5_Kernel_Image_Runtime_Plan.md) W5-01、W5 设计 CMP-18～20；当前 schema3/v3 控制产物。
- **修改边界**：新增 `H/protocol/{w5_package.contract.yaml,field_requests/w5.yaml}`、`H/kernels/bindings/schema.json`、contracts validation；本卡不伪称 package runtime 已存在。
- **实现步骤**：
  1. 定义独立 `cn_package/v1`：真实 image、entry/link layout、完整 control artifact、kernel/source-node 映射、actual views、shape/dtype/alias/init、workspace/clobber/事件/模式表、target/profile/hash/patch_mask。
  2. 固定多预链接 slot 与 mutable 参数区隔离、按包身份驻留、zero-ref＋失效 ACK 后复用；raw 控制产物的估算 text_bytes 不得当真实 ELF 长度。
  3. 列出每个 helper 的可观察语义、编译器重排屏障、参数读写和资源约束，CSR 仅引用 C017 生成名；无 runtime 猜 operand 或补 await。为 C018 提供候选 linker/资源约束格式，不要求先有 sealed package。
- **验证**：contracts suite 对完整绑定正例接受，对缺实际 view、非法 alias、未声明资源、未知字段、错误版本域和没有受控来源的 image 拒绝。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：consumer 有足够信息生成真实调用与检验 effect，不以字段非空代行为验证。W5-01 的运行时编解码/Loader 仍在 C037，不能提前把整任务标 DONE。

<a id="c015"></a>

## C015 — 事件、终态、取消与复位合同

- **任务**：W6-01
- **前置**：C010、C012、C013、C014
- **建议 commit**：`feat(coral-contract): close event wait and safe reset ownership`
- **输入/先读**：[W6 设计 §3/§5](../components/W6_Events_Fault_Reset.md)、`V/runtime/{event_table,reset_domain}.py`、当前 fault 路径。
- **修改边界**：新增 `H/protocol/{w6_event_facility.contract.yaml,w6_terminal_reset.contract.yaml,field_requests/w6.yaml}`、contracts cases；不改运行中的复位域。
- **实现步骤**：
  1. 定义完整事件键、PENDING/四终态、frontier 两计数和 WAIT/WAITALL 完成优先原子登记；PHASE_SIGNAL 是方向通知，TASK_COMPLETION 是外部终态，不强行合为一个 local-event kind。
  2. 指定 Group 复位顺序与 watchdog 唯一权威；DRAIN 检查真实操作/传输义务，**不要求 PENDING=0**，随后 MARK_EVENTS 授权 RTL 写本地表并 ACK。RETIRE 授权前不能等父 R/pin 先归零。
  3. 按静态 live-event frontier/响应上界推导槽预算；运行期满表背压、静态超包络加载拒绝。POST_EVENT 只准 sealed manifest 授予的 Group producer，旧代拒收/完整键恢复、first-fault 明确。debug 门控、FIFO 深度推导与受限导出字段均在本卡完整登记，不留到 C061 追加旧 seal。
- **验证**：本卡实现合同验证的合法与冲突图输入；制造 DRAIN→PENDING→MARK_EVENTS 环、缺少 terminal reserve、混淆 Group/Tile writer 都须拒绝。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：无循环等待且每个 accepted 类都有成功/取消/失败结算归属；本卡合同完成，W6-01 到 C020 联合 seal 才关闭。C033/C034 仍须实际并发/背压验证，合同通过不当功能通过。

<a id="c016"></a>

## C016 — 日志封窗、T 矩阵和证据适用性合同

- **任务**：W7-01
- **前置**：C014、C015
- **建议 commit**：`feat(coral-verify): specify trace windows and complete acceptance applicability`
- **输入/先读**：[W7 计划](../implementation/W7_Verification_Trace_Plan.md) trace/checker/T 矩阵；根需求 T-01～T-68。
- **修改边界**：新增 `H/verification/contracts/{trace_window,log_record,checker_verdict,replay_bundle,perf_gates}_contract_v1.yaml`、`H/verification/matrix/t_matrix.yaml`、`H/protocol/field_requests/w7.yaml`、schema validators/tests。
- **实现步骤**：
  1. 定义整数 cycle/phase/seq、双向实际握手、payload/blob、初态、source/image/config 身份、捕获边界与封窗计数；记录 seq 与 transport message_seq 不混用。
  2. 逐项登记 68 条及其子项的实现任务、证据类型和 gate。BUILD/LOADER/Python 基线/真实 RTL 各有适用性，不能所有行机械要求 CS1_LOG；仅 CS2/CS3 与明确 N2 子项延期。PS 子行按批准范围登记 `not_run`，不是把 P0/P1/PN 等 mandatory 项改为延期。
  3. 校验合法故障的 case-PASS 与 DUT-ERROR、不可重放缺口与数值 FAIL 的区别；矩阵此时为待执行，禁止预置 PASS。场景来源可登记计划标识，最终 gate 必须有实际可取回 evidence。
- **验证**：本卡向 C007 evidence checker 加入 schema/适用性负例；前缀连续但无正确封窗、缺 blob、非授权 deferred 均应拒绝。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：T-01～T-68 唯一完整、每个 mandatory 子项有类型正确的验收要求，未运行项不可能被解析成 PASS。本卡合同完成，W7-01 到 C020 联合 seal 才关闭；C041/C054/C064 等逐步实现 C1–C7 的真实运行判据。

<a id="c017"></a>

## C017 — 协议生成器、codec 与 CSR 分配校验

- **任务**：W1-01
- **前置**：C009、C010、C012、C013、C014、C015、C016
- **建议 commit**：`feat(coral-protocol): generate checked codecs and collision-free CSR bindings`
- **输入/先读**：C009–C016 全部 field requests/合同；W1 最终 C ABI 名称。缺一个必需 fragment 就失败，不能 `w1-inferred` 代替。
- **修改边界**：`H/protocol/{gen_protocol.py,derive_widths.py,csr_allocator.py,csr_lint.py,freeze_check.py}`、`generated/{cn_messages.h,cn_offsets.svh,cn_layout.json}`、新增 `V/cosim/wire.py`；contracts suite 的 C/SV/Python consumer tests。
- **实现步骤**：
  1. 合并完整逻辑 schema，固定排序生成布局/消息长度/错误枚举与 CSR helper，未知字段/非法长度/保留位/溢出在入口拒绝。
  2. 构建真实 C 与 SV 解码消费者，用同一输入驱动有效消息、截断、错代、重放与双阶段事务；验证跨语言解析的行为，而非只比较生成文本或做 Python 自己 pack/unpack。
  3. 生成器幂等，碰撞/不支持容量失败且不污染既有生成物。实现 freeze checker，但**本卡不写正式 PROTOCOL_FREEZE**，C018/C019 还需完善资源与配置输入。
- **验证**：contracts suite 已可运行，C004 已提供其 C/SV 工具链；新增测试必须至少包含错误消息的消费端拒绝与 ledger 不变。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：C/Python/SV 一致理解同一真实字段与错误边界，CSR 与原核占用/权限不冲突。C018 消费 draft 生成器构建测量 helper；C020 负责一次 seal，不能此时声称 ABI 已最终冻结。

<a id="c018"></a>

## C018 — bootstrap helper ELF 与静态资源测量

- **任务**：W5-02
- **前置**：C017
- **建议 commit**：`build(coral-kernel): measure bounded bootstrap ELF resources before target seal`
- **输入/先读**：W5 设计 CMP-20、C014 包 schema、C017 生成的 helper 声明、C004 原生工具链。
- **修改边界**：新增 `H/kernels/bootstrap/` 的真实 C/asm helper 源、候选 linker 输入、`H/scripts/lib/measure_kernel.py`、`H/verification/kernel_bootstrap/` 测试；注册 `unit --suite kernel-bootstrap`。不实现假 package loader。
- **实现步骤**：
  1. 生成最小可审的 control sequence 与资源测量 ELF；它只用于测量，不作为可装载 CS1 包。候选地址来自待验证布局，不能把随机常量写进固定位编码。
  2. 从真实 ELF/map/调用图计算 text、静态数据、stack/spill/scratch 的可证明上界，证明至少两个不同链接区域可同时容纳；动态峰值不足以证明上界。
  3. 输出与 C013 静态资源包络相容的候选布局/参数，超限回到构建阶段重新规划，绝不在 Loader 修补。后续真实 kernel 仍须逐个复核，超出候选 target 需新 target hash，而非扩容同一身份。
- **验证**：本卡提供独立 bootstrap 构建测量 suite，不调用 C037 才实现的 `package`。

```bash
cn unit --suite kernel-bootstrap --out "$EVIDENCE/unit"
```

- **通过/交接**：实际 linked ELF 资源报告、两个不重叠地址布局和超限/重叠拒绝负例通过。C019 消费测量值；C038/C052 才完成可实际执行的 kernel 链，W5-02 尚未关闭。

<a id="c019"></a>

## C019 — C1/C2 实验配置生成与容量证明

- **任务**：W0-04
- **前置**：C008、C017、C018
- **建议 commit**：`feat(coral-config): generate sourced C1 and C2 experimental targets`
- **输入/先读**：全部包预算与 C018 ELF 资源；C1/C2、N=1、full RetirementBuffer 决策。P0 是独立 `kind: p0_upstream`。
- **修改边界**：新增/完善 `H/configs/{cs1_c1.yaml,cs1_c2.yaml,params.d/}`、`H/rtl/targets.bzl`、`H/scripts/handlers/build_config_stage.sh`、module suite registry；保持根源码不产生 Bazel 缓存。
- **实现步骤**：
  1. 汇总实际来源/量纲与每 bank/slot/credit/事件约束，生成 Scala/SV/C/包配置所消费的同一 target 指纹；缺来源、缺预算或相互冲突拒绝生成。
  2. 实现 `build --prepare-only`，只输出生成配置与合法性 verdict；不谎称完整 Tile 已能编译。module suite 构建只使用已实现的独立模块目标，后续卡原子注册其真实 tests。
  3. 将实验 target 与 numeric/kernel 支持状态分开；协议逻辑字段内容摘要可预计算，正式 `PROTOCOL_FREEZE.json` 下一卡生成。禁止目标文件引用包含自身摘要的 freeze 文件而形成 hash 环。
- **验证**：本卡实现 prepare-only 与按 target 的 module runner；可运行性通过实际编译生成配置消费者，而非仅字段相等。

```bash
cn build --prepare-only --config "$C1" --out "$EVIDENCE/c1"
cn build --prepare-only --config "$C2" --out "$EVIDENCE/c2"
cn unit --suite contracts --out "$EVIDENCE/unit"
```

- **通过/交接**：C1 不产生零宽索引，C2 资源包络可装入，两者同源生成且失配被拒。C020 冻结本版合同；完整 `build`/`cosim` 目标由 C040 提供，不能抢先用不存在的 top。

**2026-11-14 授权重开（C028 前置）**：

- C1/C2 新增 `constraints.fetch_outstanding_per_context`，从锁定上游 `UncachedFetch.scala` 的 `Fetcher.maxConcurrentTx` 唯一正整数字面量读取；本版为 2。目标指纹、`params.d/coral_cs1.json`、`rtl/targets.bzl` 与 prepare-only C 消费者同步消费，缺来源／非字面量／歧义／零容量拒绝生成。
- 首次 contracts 为 1297 passed、21 failed；失败暴露 C013/C015 的 validator 源码锚点漂移。逐处核对语义后仅修正引用；L1 安全退休改指实际正常退休路径，未改变 validator 行为或放宽 checker。
- 修正后的 C013/C015/C020 定向验证 **353 passed**，G1 **8/8 PASS**；C1/C2 的真实 C 消费者编译通过。证据：`out/coral_nexus/C019/attempt-003/`；其中 `cs1_c1/`、`cs1_c2/` 保留首次 contracts 的成功编译产物，未重复编译。
- 联合 seal 经既有 `seal --bump` 升至 `protocol_seq=3`，SHA-256 为 `5cd30e2e080a6c3ea46e152e295560b100b0a13151e30c691a87f3815ef2ef46`。v1 与未通过合同验收的 v2 均已原样归档；v2 不构成 G1 通过证据。新目标只使用本轮新 G1 结果，旧 C027 运行记录仍属于当时的 v1 基线。

<a id="c020"></a>

## C020 — 一次性联合封印与 CN-G1 门

- **任务**：W1-01、W0-04、W7-06
- **前置**：C011、C017、C018、C019
- **建议 commit**：`feat(coral-protocol): seal complete contracts and enforce the G1 gate`
- **输入/先读**：C009–C019 的产物及其实际校验记录；执行总指南的不可变 seal 与任务关闭规则。
- **修改边界**：`H/protocol/PROTOCOL_FREEZE.json`、`freeze_check.py` 的 seal/check 入口、C007 gate evaluator 新增 `H/verification/gates/G1.yaml`、所有生成物引用；本卡是共同合同的集成 owner。
- **实现步骤**：
  1. 重验全部 fragment、numeric、helper、target、预算和生成物的内容/hash，producer/consumer 均存在且可消费；不能以“包状态 DONE”代替实际产物一致。
  2. 一次性生成 seal：内容清单摘要不包含自身字段，也不要求把未来 commit SHA 写进自身；新内容新 hash，不向已封印文件追加。新版本必须迁移全部消费者并重新跑受影响 gate。
  3. G1 evaluator 验证实际 codec/资源/CSR/生成参数证据；缺字段、旧 artifact、半封印、篡改生成物、未关闭预算各非零。冻结不改变后续数值能力的 experimental 状态。
- **验证**：seal/check 入口由本卡完成；gate 命令骨架已在 C007，G1 在本卡注册完整判据。

```bash
cn unit --suite contracts --out "$EVIDENCE/unit"
cn gate --stage G1 --out "$EVIDENCE/gate"
```

- **通过/交接**：全部必需合同和资源证据闭合；联合 seal 的故意缺项/陈旧输入负例拒绝。W1-01 可关闭；W0-04 静态目标生成完成但其生成到真实 RTL 的消费者证明仍由 C040/C065 验收。CN-G1 关闭，C021 以后实现只消费明确的 frozen 输入。

<a id="c035-g1-reopen"></a>

## C035 版本化重开（seal v3 → v4；仅协议面，C035 卡的一部分）

用户批准的 G1 版本化重开：归档 v3、追加事务回滚、显式化 watchdog、重生成后重新封印。本节只记录协议面事实；准入/退休协调器与行为测试归 C035 主体（G2_scalar.md #c035），不在本文件展开。

- **追加 `TICKET_ROLLBACK`（CTRL/G2T，owner W1，request `field_requests/w1.yaml`）**：字段 `[task_key 组, txn_id, ctx_slot, ctx_generation]`，8 payload words，id=48。成功 ACK 仅在本地释放真实发生后发出：`ACK(txn_id, ack_for_message_type=TICKET_ROLLBACK, outcome=COMPENSATED)`；FINAL 授权后不再回滚（ADM-04，取消走 CANCEL_TASK/drain）。**旧索引全部保留**（含 host-only PROGRAM_REGISTER=47）：`wire_schema_v1.yaml` 新增 `index_reservation`（v3 已封 48 名单 + `reserved_fingerprint` sha256 绑定），生成器强制有效消息序以该名单为前缀且名单与指纹一致，重命名/删除/插入/截断即拒绝。
- **watchdog 显式化**：`HardwareConfig.max_drain_cycles: int = 100`（YAML 路径 `control.group_reset.max_drain_cycles`，模型基线，非硅冻结）；`runtime/reset_domain.py` 改读显式字段（严格大于语义保留，getattr fallback 移除）。`channel_budgets.yaml` 新增顶层 `watchdog` 段（恰一条，value/unit/bounds/comparison 逐字面校验，source=config 显式字段声明行）；`freeze_check.py` 新增 `verify_watchdog()` 并接入 seal 拒绝与 `verify_seal`：预算记录↔显式默认值↔字段声明行↔`ResetDomain.step` 内恰一条 `if self.drain_cycles > cfg.max_drain_cycles:`（AST 精确，注释/`>=`/方法外同文均拒绝；坏输入报错不抛栈）。C015 合同 `w6_terminal_reset.contract.yaml` 的 `config_key_exists` 改 true 并引用显式键；value 仍 `unresolved`（硅值仍归 C019 容量证明）。
- **引用迁移**：C013 的 L1 退休证据改为 `RetirementCoordinator.step_python` 中实际执行的 `retire_arena`，不是复位清扫路径。C015 的事件表引用随真实 participant ref 迁移；watchdog 引用改为 `ResetDomain.step` 的显式字段比较。`task_commits_per_tile_per_tick` 引用协调器限制同一 Tile 每拍至多一个 FINAL 的分支；它不是消息到达率。

<a id="c038-g1-reopen"></a>

## C038 版本化重开（seal v4 → v5；仅协议面，C038 卡的一部分）

用户批准的 G1 版本化重开：归档 v4、登记四个 scalar helper CSR 与载体 ABI、扩展索引保留名单、重生成后重新封印。本节只记录协议面事实；kernel/ELF/oracle 侧适配归 C038 主体（G2_scalar.md #c038），w5 包合同正文与其消费器归 package owner，不在本文件展开。

- **新增 4 个 scalar helper CSR（仅逻辑名，地址仍由 C017 分配器产出）**：`nexus.mfe.submit`（owner W4，request `field_requests/w4.yaml`）、`nexus.event.wait` 与 `nexus.phase.signal`（owner W6，`field_requests/w6.yaml`）、`nexus.task.ret`（owner W2，`field_requests/w2.yaml`），kind 分别为 `MFE_SUBMIT / WAIT / SIGNAL_PHASE / TASK_RET`；`field_requests/w5.yaml` 的 `helpers` 段登记同一四元 `{name, csr, kind, why}` 供包合同交叉引用。生成结果 `0x7d0–0x7d3`，顺序即 `csr_name_map.yaml` 声明顺序；全部 `access: write`、`scope: per_context`，禁止出现手写地址。
- **新增封印输入 `protocol/scalar_helper_abi_v1.json`（`cn_scalar_helper_abi/v1`）**：helper 载体语义 + operand 域 + descriptor 记录合同的唯一权威。载体只允许 `CSRRW x0, csr, rs1` 与 `CSRRWI x0, csr, uimm` 两种形式，rd 恒为 x0，任何其它访问形状 = `HELPER_ACCESS_FORM`；operand 仅索引、绝不携带地址（`OPERAND_OUT_OF_DOMAIN`）。domain：`mfe_submit` → `launch_descriptors[index]`（slot-local 不可变描述符表，0=in/1=out 由 binding 声明）、`wait` → `wait_events[index]`、`signal_phase` → phase enum `{0: input_released, 1: output_ready}`、`task_ret` → `{0: normal_retire_drain}`。descriptor_record 必填字段 `{index, direction, handle, bytes, slot_offset, frame_offset}`，`direction` ∈ `{l2_to_frame, frame_to_l2}`，索引寻址 `index_only`、slot-local 不可变、kernel 写即 `DESCRIPTOR_MUTATION`、可运行期改写仅限 `patch_mask`。reference_kernel 记录 K-SCALAR-ADD7 `mode_table:"none"`、`initial.method:"none"`、`region{start:false,end:false,chains:[]}` 的事实头；域值与实例表归包合同 `scalar` 块为消费方权威，ABI 不重复编号。
- **`index_reservation` 升级**：`reserved_through: v4`、名单扩至 49（v3 全 48 + `TICKET_ROLLBACK`@48），`reserved_fingerprint` 更新为 49 名 sha256；`gen_protocol.py` 同步增加 `V4_RESERVED_COUNT/FINGERPRINT` 双不变量——前 48 不得回退到 v3 指纹、前 49 必须匹配 v4 指纹，消息总数恒为 49，无新消息加入。
- **迁移与再封印**：`freeze_check.REQUIRED_INPUTS` 增列该 ABI；`verification/gates.py` 在 `C014 package` 之后插入 `("G1v5 scalar helper ABI", vsh.validate)` 于 C015 之前；contracts suite 新增 `test_scalar_helper_abi.py`（17 用例：全锚点回读、载体/operand/descriptor/coverage/fault 变异负例、owner request 交叉校验、索引冻结不变量）。联合 seal 经既有 `seal --bump` 升至 `protocol_seq=5`，SHA-256 为 `cc1a6703cd2378bea9d05d04fc1458034068a6b295d9823783501f7c6330c2bb`；v4 已按既有流程原样归档为 `PROTOCOL_FREEZE.v4.json`。
- **验证计数（seal 落盘时）**：`cn unit --suite contracts` **1410 passed**（v4 时 1330，新增 scalar ABI 17 用例 + 包合同 scalar 覆盖用例）；G1 gate **8/8 PASS exit 0**。`pipeline_validator/tests` 672 passed / 1 skipped / 1 failed——该失败为 Kernel 侧构建产物 RECHECKED `INSTRUCTION_NOT_ALLOWED`（scalar image 内 0xf0028053 OP-FP），属 C038 kernel 修复项，非合同面回退。

<a id="c040a-g1-reopen"></a>

## C040a 版本化重开（seal v5 → v6；Task launch binding）

用户批准在真实准入端点之前补齐 launch 合同。旧 v5 seal 原样保存在 `PROTOCOL_FREEZE.v5.json`；本节不代表 C040a RTL 或 C040 oneTile 已验收。

- `TASK_COMMIT` 末尾追加 `l1_reserved_bytes`、`l1_stripe_bytes`，原字段偏移不变；这两个值来自编译后的 Frame layout，不是测试端点猜测的容量。消息从 9 增至 11 payload words。
- `TASK_BIND_DESC`（CTRL/G2T，id=49）逐条传送不可变 launch descriptor：事务、Context 槽位及代、descriptor index、方向、binding id/generation/offset/bytes、读写权限、Frame offset 和传输字节数。每帧 13 payload words；`desc_index` 参与同事务同消息类型的去重，不能把第二个 descriptor 当作第一条的重放。
- `TASK_BIND`（CTRL/G2T，id=50）携带完整 `program_id/version/package_hash/program_epoch`、`txn_id/ctx_slot/ctx_generation` 和 descriptor 数量。TaskKey 由已建立的 HOLD ticket 恢复，避免重复携带使帧超过既有 17-word transport 容量。该帧有 11 payload words。
- Group 在 HOLD_READY 后发送 descriptor 集及 TASK_BIND；收到匹配且已穿越 P1 的 `ACK(TASK_BIND, ACCEPTED)` 才可发 FINAL。零 descriptor 仍须 BIND；缺 launch 注册、非法 descriptor 或 BIND FAULT 均先补偿，不得静默跳过。安装与绑定可并行，绑定成功不证明 PROGRAM_READY。
- Frame base 由 Tile 自己的 Arena 放置决定；首取指入口使用 Loader 核对的已链接程序 text base。PROGRAM_READY 的本地 handle 不作为 Group 任填的启动地址；真实顶层仍须同时检查 accepted、Frame 就绪、READY 身份及取指 gate。
- CTRL.G2T slab 从 104 B 增至 136 B；总帧最大值仍为 17×64 bit。旧消息编号 0–48 与四个 helper CSR 地址保持不变，Python/C/SV consumers 使用同一再生成布局。
- C038 包的 freeze provenance 包含生成 header/layout 的摘要，因此重新生成 v6 后必须重建包并更新 T58 固定摘要；旧 C038/C039 归档保留，不能声称它们原来就是 v6 证据。
- **协议面复验**：最终注册 W1 49 passed、contracts 1417 passed、G1 8/8 PASS；包/驻留消费者 39 passed。最后将 BIND 负例改为向实际 RTL 发送越界 descriptor，而不是改写返回 ACK；`test_w1_launch_binding.py` 再验 4 passed，观察到真实 BIND FAULT 和补偿，FINAL 从未发出。相关 pre-commit hooks 通过。这些结果不声称真实 Core 执行。
- **最终 seal**：`protocol_seq=6`，SHA-256 `53c7d0aeff8418f20182d09946edb21f4c78fd96081651a23935e11191aa48d1`。重建 A/B 包的 package hash 分别为 `cd223bc6b807da5eb57e66de5d948ef7abd40a0f3e50020b7a62505e1a53722f`、`a454f48d23275993a055543a97b66cecf166b5cb6cf969717babd212d23ebec9`；ELF 摘要仍为 C038 attempt-002 的值。
- **归档**：`out/coral_nexus/C040a/reopen-v6-OSmkTN/C040a-v6-evidence.tar.gz`，SHA-256 `24522a754a26a42ed6397c1b14e3da313df9524822bac826b473a6bba103469e`。保留最初失败及修正后的日志；最终绑定负例证据为 `bind-real/`，注册门结果为 `w1-final/`、`contracts-final/`、`g1-final/`。

<a id="c041-g1-reopen"></a>

## C041 版本化重开（seal v6 → v7；仅包注册表新增 scalar 内核）

用户批准的 G1 版本化重开：归档 v6、仅向包注册表加入 `K-SCALAR-FLAGSCLR` v1（family `scalar`、class `scalar`），保留 `K-VME-BF16-ACC` 与 `K-SCALAR-ADD7`；不新增消息号、helper、wire/CSR/ISA 字段。本节只记录协议面事实；FLAGSCLR 的镜像构建/发布与行为证据归 C041 主体（G2_scalar.md #c041），不在本文件展开。

- **注册表精确增量**：`protocol/w5_package.contract.yaml` 的 `binding_manifest.supported_kernels` 只新增
  `{ id: K-SCALAR-FLAGSCLR, version: 1, family: scalar, class: scalar }`；`K-SCALAR-ADD7` 与
  `K-VME-BF16-ACC` 原条目逐字保留。FLAGSCLR 复用既有的 `binding_manifest.scalar` 规则块：同一组
  `mfe_submit/wait/signal_phase/task_ret`、同一 `scalar_helper_abi_v1.json` descriptor/operand 合同、
  同一 slot A/B 身份与 freeze 校验，不引入第二套 class 或 ABI。
- **C014 / 消费者迁移**：`scripts/lib/validate_package_contract.py` 的 `REQUIRED_KERNELS` 显式加入同一
  身份（“未注册内核必须显式登记”检查保留；未注册 id 仍拒绝，错误版本仍 `KERNEL_VERSION_MISMATCH`）。
  `pipeline_validator/package/binding_ir.py` 在导入时从封印 YAML 读取注册表，不持有第二份 allowlist；
  `kernels/bindings/schema.json` 只描述 entry 结构，注册表不在其中，保持字节不变。C014 validator 仍
  `valid: true`（10 个 anchor 回读）。
- **旧证据行号漂移按 C015 模式精确重定位，不改封印合同字节**：重开前 v6 的 G1 已因 8 条旧证据行号报
  exit 11（C013 的 6 条引用指到 4 个物理 source，G1v5 的 2 条引用指到同一条 MFE descriptor 声明）。
  `derive_w4_bounds.py` 与 `validate_scalar_helper.py` 按“合同身份 + 旧 `(file, line, needle)` +
  owner 方法/结构 + 完整原文”绑定现有位置：C013 要求唯一的 `TileGroup` 直接方法及精确 header，
  G1v5 要求该注释行是唯一 `} mfe_desc_t;` typedef 紧邻注释块中的精确一行。旧引用先验，错误/歧义/
  缺失/重复/其它 owner 全部拒绝；没有模糊搜索，也不为保行号改源码。`w4_memory.contract.yaml`、
  `w4_memory_constraints.yaml` 与 `scalar_helper_abi_v1.json` 字节保持不变（旧 ADD7 包 provenance
  不受影响）。
- **封印输入变化**：唯一变化的封印输入是 `w5_package.contract.yaml`，`b841c1ea…` → `bc3bd13c…`；
  `freeze_check.verify_generated()` 的 8 个 wire/CSR/layout/targets 生成物全部逐字节不变。C013/G1v5
  重定位是校验器证据绑定（非密封输入），不改变任何消息、CSR、RTL 或 helper ABI 语义。
- **生成消费者迁移**：seal bump 后按 `scripts/lib/gen_memory_params.py` 重生成
  `rtl/memory/c029_params_pkg.sv`；diff 仅 `SEAL_SHA256` 一行（`53c7d0ae…` → `9437f113…`），
  `C013_SHA256`、几何、容量、profile 与线宽不变。W4 harness 的 seal 断言随新 seal 对齐。
- **FLAGSCLR 发布 pin**：C1 `freeze_digest` `60578626…`、`slot_freeze.json` sha256 `19d178d8…`、
  package hash A/B `22cb5b40…`/`aee81fc5…`；C2 `freeze_digest` `c4cd0c25…`、`slot_freeze.json` sha256
  `69c33339…`、package hash A/B `5f3dfcb4…`/`7f087e2c…`。两个 target 的镜像均为 A `3b46d200…`、
  B `7989e5e4…`，text 164 B / 41 words。ADD7 独立重验：C2 package hash `cd223bc6…`/`a454f48d…` 与 v6
  记录一致；C1 为该 target 的独立 pin `4b93bbc0…`/`1671dc17…`，freeze `cba6cc9c…`/`d2f42e91…`。
  注册表条目本身不要求旧包或 slot freeze 重生成；FLAGSCLR 新包由发布证据独立固定，不进入 G1 seal 的
  hash 覆盖。
- **验证（seal 落盘时）**：C014 validator `valid: true`、`anchors_read_back: 10`；C014 定向 pytest
  **347 passed**；C013/G1v5 重定位定向 pytest **153 passed**；catalog + 8 个 fragment validator 全部
  valid，generated fresh。注册表证明：FLAGSCLR v1 被 C014 consumer、strict load 与 Loader 接受，
  FLAGSCLR/ADD7 v2 → `KERNEL_VERSION_MISMATCH`，未知 VME 形状 → `UNREGISTERED_KERNEL`，未知 scalar
  形状 → `UNKNOWN_FIELD`；ADD7/FLAGSCLR C1/C2 包 pin 与其 slot freeze / indexed identity 全部一致。
  注册 G1 gate **8/8 PASS，exit 0**；旧 v6 基线失败报告完整保留在
  `out/coral_nexus/C041/flags-close-jF9WAn/g1-before/`，最终报告在 `g1-after/`。
- **最终 seal（v7）**：`protocol_seq=7`，SHA-256 `9437f113d14f2c90f907554550d53d8571a9a640b830dd26087853c9300ffbe3`；
  v6 原样归档为 `PROTOCOL_FREEZE.v6.json`，SHA-256
  `53c7d0aeff8418f20182d09946edb21f4c78fd96081651a23935e11191aa48d1`。
- **C041 完结注册增量（v7 → v8）**：为关闭 C041 剩余的 `oldfetch_redirect`（T-07）与 `isa_subset`（T-01）两项必测场景，
  再次仅向 `binding_manifest.supported_kernels` 注册 `K-SCALAR-REDIRECT` v1 与 `K-SCALAR-ISA` v1（family `scalar`、class
  `scalar`，不新增消息号、helper、wire/CSR 字段）；`v7` 原样归档为 `PROTOCOL_FREEZE.v7.json`，新 seal 为
  `protocol_seq=8`（SHA-256 `69599f46d95747b81e7d524d3cb2cd367e8b71e681cc4bd2c19071ebb97358f9`），
  `rtl/memory/c029_params_pkg.sv` 仅同步 `SEAL_SHA256` 一行，`oracle_capability.json`/`coverage_matrix.json` 同步重生成，
  G1 gate 复验 **8/8 PASS（exit 0）**。最终 C041 放行证据见 `out/coral_nexus/C041/g2-pass-qO4iMS/`。

<a id="c048-g1-reopen"></a>

## C048 版本化重开（seal v8 → v9；仅 W5 host 合同增补：C048 模式表 + 8 个 VME 内核注册）

用户批准的 W5 host 合同重开：`v8` 原样归档为 `PROTOCOL_FREEZE.v8.json`，新 seal 为 `protocol_seq=9`
（SHA-256 `3dd2c0d88781a923e506139e360f31cf61f58192ff056381396161614aea6e1d`），本条只记录协议面事实。
C048 镜像侧仍是 host-only leaf compute 模板（零 CSR、无 native publish），其行为与数值证据归 C048
主体与 W5 host-only 报告，不在本文件展开。

- **新增封印输入**：`protocol/w5_c048_mode_tables_v1.json`（SHA-256
  `bb2150ec2bf6eaa729ae06002beffa2cc4d0a93eba1f11eb537180e58f281b72`）承载 C048 tm=12 模板的两行——
  `FP32-TAIL`（tm12/tk1/mtwiden1 = mtype 12321，vtype 0xD2）与 `BF16-TAIL`（tm12/tk1/mtwiden2 =
  mtype 12322，vtype 0x1C9）。来源是 C045 policy store 已实测的同一组行（`rtl/vme/unit/tb_vme_policy.sv`
  的 “C048-specific modes tm=12” 用例），不是新造位值。
- **合同增量**：`protocol/w5_package.contract.yaml` 由 v8 记录的 `3be80f7e…` 变为
  `bef30b394ae124686c766dd0af9525b4842635facde52e19290cc46655cef182`：`binding_manifest.supported_kernels`
  增加 8 条 C048 VME 注册（`K-MATMUL-KBLOCK`、`K-MATMUL-KBLOCK-TAIL`、`K-CONV-IM2COL`、
  `K-CONV-IM2COL-TAIL`、`K-QK-TRANSPOSE`、`K-QK-TRANSPOSE-TAIL`、`K-AV-PRODUCT`、`K-AV-PRODUCT-TAIL`，
  version 1、class `vme`、`launch_rule: vme_frame`、`mode_table: reference|c048_tm12`），并把
  `binding_manifest.vme` 的 Frame 规则写实（ins-then-outs 的 `l1:<index>`、scratch 以精确逻辑字节 +
  `static_analysis` 界登记、操作数与 scratch 在 native call 期间字节区间不重叠）。
- **不变项**：不新增消息号、helper、wire/CSR/ISA 字段；声明 carrier 仍为
  `carrier.bit_positions/width_bits: unresolved`，因此 C048 镜像不写 REGION*START/END/CHAIN*\*；
  `freeze_check.verify_generated()` 的 8 个 wire/CSR/layout/targets 生成物逐字节不变。
- **生成消费者同步**：seal bump 后按 `scripts/lib/gen_memory_params.py` 重生成
  `rtl/memory/c029_params_pkg.sv`；diff 仅 `SEAL_SHA256` 一行（`69599f46…` → `3dd2c0d8…`），
  `C013_SHA256`、几何、容量与 profile 不变。
- **校验**：`freeze_check.py verify` → `ok`（inputs 35，覆盖 `w5_c048_mode_tables_v1.json`）；
  `test_w5_{package,vme_policy,scalar_package,program_prepare,vme_kernels}` = **85 passed**。
- **边界**：8 个 `kernels/library/**.mlir`、`kernels/bindings/*.yaml` 与 `.S` 不是封印输入；其 Frame
  几何由实际编译 Arena layout 决定（2 scratch 族 5120 B、1 scratch 族 4096 B、无 scratch 3072 B），
  由 host-only 报告逐区间核对。

## C048 定向重开：v9 → v10，matmul 原生入口

[v9 原封印](../../../hardware/coral_nexus/protocol/PROTOCOL_FREEZE.v9.json) 与上述验收记录保留。v10 仅改变 `w5_package.contract.yaml` 并新增 `w3_vme_decl_carrier_v2.json`：用既有 CSR 地址上的 `csrrwi x0` 表达声明；原生入口的受控 asm 区间以最终 ELF 的 text 相对地址为准。仅 matmul full/tail 启用原生入口，由 launch agent 负责 Frame 输入与输出搬运。没有替换或新增 wire 消息，没有改数值表或 C ABI v2 布局。

[v10 封印](../../../hardware/coral_nexus/protocol/PROTOCOL_FREEZE.v10.json) SHA-256 为 `7bba4138c9699ab948be5890e93ddc532d65fdc86c5916a30103f1d242d1913e`。正式 G1、合同回归和生产 Loader 的向后兼容证据见 [C048 验收记录](G3_compute.md#c048)；它们不裁定 oneTile 数值是否正确。

<a id="c049-g1-reopen"></a>

## C049 定向重开：v10 → v11，RVV host 合同（仅协议面）

用户批准的 W5 host 合同重开：v10 原件保留为
[v10 封印](../../../hardware/coral_nexus/protocol/PROTOCOL_FREEZE.v10.json)，新 seal 为 `protocol_seq=11`
（SHA-256 `68e3720d15f0ea6906c69202f24264b3f8497244de9a0915c7702659e52a955d`），本条只记录协议面事实；
RVV 十二个内核的数值与 oneTile 证据归 C049 主体（[G3_compute.md#c049](G3_compute.md#c049)），不在本文件展开。

- **封印输入变化**：唯一变化的输入是 `w5_package.contract.yaml`
  （`3e305611d64619bf…` → `018a73248d57c76b…`）；八份生成物逐字节不变
  （`freeze_check.py verify_generated()` 全过）；`freeze_check.py verify` → `ok`。
- **合同增量**：新增 `binding_manifest.rvv`（`launch_rule: rvv_frame`、`mode_table: none`、
  initial `none`、空 region；`launch_descriptors`/`linked_slot`/helper 操作数/`wait_events`/
  `helpers_exact` 逐字复用 scalar 块；BF16 视图；`equations` 六条权威串按 operator key 登记，
  full 与 `_tail` 同串、形状只由视图绑定；`signatures` + handles `x`/`x,b`/`y` + `actual_view l1:<i>`；
  可选 `window_bytes`（存在时必须等于逻辑 extent，包内不携带 pad）；rope-only `table_source`
  （`bf16_le_interleaved_cos_sin`、小写 `bytes_hex`、解码后 sha256、`origin`）；build 写入的
  `instruction_coverage`（`table_sha256` 为 `{schema,classes}` 投影、`instruction_count`））。
  `supported_kernels` 增加 12 条 `K-RVV-*`（add/relu/pow/reduce_sum/rope/packing 各 full+`_tail`），
  `required_kernel_families` 增加 relu/rope/packing。
- **不变项**：不新增消息号、helper、wire/CSR/ISA 字段；C ABI v2 布局与数值 profile 不变；rvv 类不挂
  VME policy、不使用 VME mover/region；vme_frame 与 scalar 类合同字节不变。
- **生成消费者同步**：`scripts/lib/gen_memory_params.py` 重生成 `rtl/memory/c029_params_pkg.sv`，
  diff 仅 `SEAL_SHA256` 一行（`7bba4138…` → `68e3720d…`）；`oracle_main.py generate` 以真实运行重生成
  `oracle_capability.json`/`coverage_matrix.json`（20 个 class，其中两行 `owner=C049`：
  `rvv.vsetivli_config` ISA_REF、`rvv.unit_stride_memory` BOTH；两文件与候选隔离树逐字节一致）。
- **候选隔离验收**：`out/coral_nexus/C049/attempt-001/{g1-candidate-final,contracts-final,w5-final2}`
  —— G1 **8/8 PASS**、contracts **1492 passed / 2 skipped**、w5 **275 passed**；候选 seal 与正式
  v11 seal 逐字节相同。
- **正式验收**：`out/coral_nexus/C049/attempt-001/` 下的 `g1-official`、`contracts-official`、
  `w5-official-final` 和 `c014-official.json`：G1 **8/8 PASS（exit 0）**、contracts **1494 passed**、
  w5 **305 passed**（含 RVV 原生驱动/判定 host 单测，不运行 Tile）、C014 合同 CLI `valid`（errors 0，anchors 10）。
- **发布与兼容**：封印后重发布证据为 `out/coral_nexus/C049/attempt-001/packages-final/` 与其
  `packages-final.log`（生产路径重发布 20 套 A/B：8 VME + 12 RVV；正式封印前后 40 个 slot 的 ELF 及
  包哈希完全相同；另以生产 Loader 复核为 `release-reload-final/release-reload.json`）。
  `release-reload-official/release-reload.json` 记录的是**候选包**（`packages-candidate/`）经生产
  Loader 的重读，不冒充封印后重发布。每个包都通过 coverage/helper 序列/launch 表/scratch 核对；
  15 个历史旧包真实重载与 C048 八个 release 的 16 个 A/B 哈希不变
  （`compat-official/{legacy-loads.json,c048-baseline-check.json}`）。
- **负例**：缺 `equation`/`table_source` 在 AUTHORED 指名拒绝、oracle 未覆盖指令（word `2a431257`）
  在 MEASURED 拒绝且无 release（`build-negative-final/{equation,table_source,coverage}.log`）；
  另有独立复跑的三类负例（`build-negatives/build-negatives.json`）。
- **边界**：`kernels/library/**.mlir`、`kernels/bindings/*.yaml`、`.S` 与包产物不是封印输入；其
  Frame/Arena 几何由实际编译布局核对。add、relu、pow、reduce_sum、rope、packing 的 scratch 分别为
  64、64、32、64、256、96 B；full/tail 同额，RoPE 使用八个互不重叠的 32 B 窗口。

<a id="c050-g1-reopen"></a>

## C050 定向重开：v11 → v12，softmax/online softmax/norm 合同（仅协议面）

经批准的 W5 host 合同定向重开：v11 原件保留为
[v11 封印](../../../hardware/coral_nexus/protocol/PROTOCOL_FREEZE.v11.json)（SHA-256
`68e3720d15f0ea6906c69202f24264b3f8497244de9a0915c7702659e52a955d`），新 seal 为 `protocol_seq=12`
（SHA-256 `7b7f967cae31a7f12e92a58e63b9d302ffd66bb7f5c01ac52b73a2942ca9dd6c`），本条只记录协议面事实；
三族六个内核的双层数值判据与 oneTile 实跑证据归 C050 主体（[G3_compute.md#c050](G3_compute.md#c050)）。

- **封印输入变化**：唯一变化的输入是 `w5_package.contract.yaml`
  （`018a73248d57c76b…` → `23fcf8d34d456f83…`）；八份生成物逐字节不变
  （`freeze_check.py verify_generated()` 全过）；`freeze_check.py verify` → `ok`。
- **合同增量**：在 `binding_manifest.rvv` 中新增 `softmax`、`softmax_online`、`norm` 三条权威方程串
  （full 与 `_tail` 共享，形状由视图绑定）与签名；新增 `softmax`/`softmax_online` 必需的
  `approximation` 块（`algorithm: exp_taylor4_scale64_sq6_clamped_rne_v1`、`z_floor_f32_hex`、
  `scale_f32_hex`、`squarings`、`coefficients_f32_hex`、`max_abs_error: {numerator: 1, denominator: 256}`）
  与三族必需的 `reduction_bounds` 块（`max_sequence_len`、`state_window`、`domain`、`initial_state`），
  缺字段或与封印值漂移在构建与 Loader 均以 `MISSING_FIELD` / `EQUATION_MISMATCH` /
  `APPROXIMATION_MISMATCH` / `REDUCTION_BOUNDS_MISMATCH` 拒绝。`supported_kernels` 增加 6 条
  `K-RVV-{SOFTMAX,SOFTMAX-ONLINE,NORM}{,-TAIL}`；`required_kernel_families` 增加
  `softmax`/`softmax_online`/`norm`。
- **不变项**：不新增消息号、helper、wire/CSR/ISA 字段；C ABI v2 布局与数值 profile 不变；
  `vme_frame`、`scalar` 与 C049 的 12 条 RVV 合同规则不变。
- **生成消费者同步**：`scripts/lib/gen_memory_params.py` 重生成 `rtl/memory/c029_params_pkg.sv`，
  diff 仅 `SEAL_SHA256` 一行（`68e3720d…` → `7b7f967c…`）；`oracle_main.py generate` 刷新
  `oracle_capability.json`（`07c4336d…`）与 `coverage_matrix.json`（`d8811a0b…`），其中
  `coverage_table_projection` 摘要保持 `57e53e351f299ac8929400585a8173f34db5a842127160b8c392c2d6ad7978df`
  逐字节不变。
- **正式验收**：`out/coral_nexus/C050/attempt-002/`（`attempt-001` 原样保留，v12 封印与全部 52 槽包哈希不变）下的
  `g1_final`（**8/8 PASS**）、`contracts`（**1495 passed**）、`w7_final`（**309 passed**）、
  `unit`（W5 **347 passed**）；C014 合同校验 `valid: true`（errors 0，anchors 10）。
- **发布与兼容**：`cs1_reference.yaml` 生产路径发布 26 套 A/B（52 槽包，全部 `reload_identical: true`）；
  与 C049 验收基线比对，C048（16 槽）+ C049（24 槽）共 40 个历史槽包哈希 **0 差异**
  （`compat/hash_check.json`）。
- **负例**：7 类负例（缺 `equation`、`approximation`、`coefficients_f32_hex`、`reduction_bounds`、
  `state_window`、`initial_state`，以及 `N > max_sequence_len` / 系数或界漂移）均在构建期退出 1
  且零产物落盘（`negatives/negative_receipt.json`）。
- **边界**：`kernels/library/{softmax,norm}/`、`kernels/library/c050_rvv.inc`、`kernels/bindings/*.yaml`
  与包产物不是封印输入；softmax/softmax_online/norm 的 scratch 均为 896 B（full/tail 同额，每字写一次
  且无 scratch 向量 store）。

<a id="c051-g1-reopen"></a>

## C051 定向重开：v12 → v13，有界 scan/recurrence 合同（仅协议面）

经批准的 W5 host 合同定向重开：v12 原件保留为
[v12 封印](../../../hardware/coral_nexus/protocol/PROTOCOL_FREEZE.v12.json)（SHA-256
`7b7f967cae31a7f12e92a58e63b9d302ffd66bb7f5c01ac52b73a2942ca9dd6c`），新 seal 为 `protocol_seq=13`
（SHA-256 `9920b459fbf8847a70e59fd21a3fec5f9ed42f38da8d50075914b1ae7c3ba939`），本条只记录协议面事实；
两族四个有界状态内核的 T-56 受控循环/FP 计数审计、双层数值判据与 oneTile 实跑证据归 C051 主体（[G3_compute.md#c051](G3_compute.md#c051)）。

- **封印输入变化**：唯一变化的输入是 `w5_package.contract.yaml`
  （`23fcf8d34d456f83…` → `fa24d6b85017b525…`）；八份生成物逐字节不变
  （`freeze_check.py verify_generated()` 全过）；`freeze_check.py verify` → `ok`。
- **合同增量**：在 `binding_manifest.rvv` 中新增 `recurrence`、`scan` 两条权威方程串
  （full 与 `_tail` 共享，二维形状 `[T, N]` 由视图绑定）与 `equation_tokens`
  （`recurrence_fma_rne`、`scan_add_rne`、`s_init_f32`）；新增两族必需的 `recurrence_bounds` 块
  （`recurrence`：`max_steps=8`、`state_window=8`、`reassociation: forbidden`、域 `X∈[-64,+64]` /
  `α∈[-1,+1]`、初值 `state_f32_hex: "00000000"`、`fp_ops_per_step: {vfmacc.vv: 1, vfncvtbf16.f.f.w: 1}`；
  `scan`：`max_steps=16`、`state_window=8`、`reassociation: forbidden`、域 `X∈[-256,+256]`、
  初值 `state_f32_hex: "00000000"`、`fp_ops_per_step: {vfadd.vv: 1, vfncvtbf16.f.f.w: 1}`），
  新增 4 条拒收码 `RECURRENCE_BOUNDS_MISMATCH`、`RECURRENCE_FP_COUNT_MISMATCH`、
  `UNCONTROLLED_CONTROL_FLOW`、`HELPER_IN_BRANCH`；`supported_kernels` 增加 4 条
  `K-RVV-{RECURRENCE,SCAN}{,-TAIL}`；`required_kernel_families` 增加 `scan`（`recurrence` 已存在）。
- **不变项**：不新增消息号、helper、wire/CSR/ISA 字段；C ABI v2 布局与数值 profile 不变；
  `vme_frame`、`scalar` 及 C049/C050 既有 RVV 合同规则不变。
- **生成消费者同步**：`scripts/lib/gen_memory_params.py` 重生成 `rtl/memory/c029_params_pkg.sv`，
  diff 仅 `SEAL_SHA256` 一行（`7b7f967c…` → `9920b459…`）；`oracle_main.py generate` 刷新
  `oracle_capability.json`（`68e8a10a…`）与 `coverage_matrix.json`（`d8811a0b…`），其中
  `coverage_table_projection` 摘要保持 `57e53e351f299ac8929400585a8173f34db5a842127160b8c392c2d6ad7978df`
  逐字节不变。
- **正式验收**：`out/coral_nexus/C051/attempt-002/`（`attempt-001` 与 `reviewer-duA015` 原样保留，v13 封印与全部 60 槽包哈希不变）下的 `g1_final`（**8/8 PASS**）、`unit`（W5 **374 passed**）；`attempt-001` 基线 `contracts`（**1496 passed**）、`w7_final`（**309 passed**）；C014 合同校验 `valid: true`（errors 0，anchors 10）。
- **发布与兼容**：`cs1_reference.yaml` 生产路径发布 30 套 A/B（60 槽包，全部 `reload_identical: true`）；
  与 `attempt-001` 全部 60 槽及 C050 验收基线 52 个历史槽包比对均为 **0 差异**（`compat/hash_check.json`）。
- **负例**：真实 `clang + ld.bfd` 装配的纯 `vle16.v`/`vse16.v` KV 字节搬运 ELF 与 `CN_TASK_RET` 后不可达 FP 补齐 ELF 在构建审计与只读 Loader 均以 `RECURRENCE_FP_COUNT_MISMATCH` 拒收（源码 `.S`、编译链接命令、`.elf`/`.dis` 及摘要一并归档于 `negatives/`）；错标 `recurrence_kv_tail` 复制 full 内容的场景在加载 RTL 库前以 `BAD_CASE_IDENTITY`（exit `3`）拒收；缺 `recurrence_bounds`/`fp_ops_per_step` 以及超步界（`T=9 > 8`、`T=17 > 16`）在构建期退出 1 且零产物落盘（`negatives/negative_receipt.json`）。
- **边界**：`kernels/library/recurrence/`、`kernels/bindings/*.yaml` 与包产物不是封印输入；
  `recurrence`/`scan` 的 scratch 均为 544 B（full/tail 同额，每字写一次且无 scratch 向量 store）。
