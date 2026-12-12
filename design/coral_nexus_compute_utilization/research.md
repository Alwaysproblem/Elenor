# Phase 0：从现行 oneTile 到 CU 目标的技术决策

基线和需求不是一回事。研究对象为 `coral-nexus@aa73d64` 加 [spec 所指工作区需求](spec.md)。仅做源码、合同和既有回执核对；下列是拟实施路线，不是已通过的卡。前置审查：`.specify/memory/constitution.md` 只有未批准的模板，不把示例原则当作约束。遵从现行仓库的设计先行、单 owner patch、锁定工具链、变更封印先评审、缺证据即阻断；没有为方案申请豁免。

### R1　版本和能力身份

- **Decision**：保留 `cs1_c1/c2`、旧 `vme_frame`/`rvv_frame` 及封印包；在同一生成链增加 CU 目标族（N=1/2/3，N=4 做边界），增加新入口类 `cu_frame` 和版本化 capability。Loader 用独立目标核对包；RTL trusted setup 在**命中同一 ready 程序槽**时才选择新模式。
- **后续决策**：保留原边界探针作为负控，新增 [T014](guides/T014.md) 的独立 N=4 执行目标。N=3 不能同时兑现两份双实例请求；双 Context 的 `2+2` 需要四台真实 VME，并须验证第 4 路的返回、flags 和回收。
- **Rationale**：[gen_targets](../../hardware/coral_nexus/scripts/lib/gen_targets.py) 和 [完整构建入口](../../hardware/coral_nexus/scripts/handlers/build_config_stage.sh) 都显式识别旧目标，仅改 YAML 会被拒；[C048 决议](../coral_nexus_tile/execution/C048_policy_transport_decision.md) 已区分文本、策略、槽与执行许可。
- **Alternatives considered**：用旧包名偷偷换搬运 owner；按描述符数猜 class；手改 byte-pinned YAML。均破坏重放或造成重复提交。

### R2　公开程序而非公开任意地址

- **Decision**：程序是现有 RV32 工具链可生成的有界 ELF；新包封印 Frame 包络、L2 binding 能力、允许操作/控制流、阶段资源和事件生产消费关系。复用已实现指令集，不按算式名枚举；间接控制流或栈上界无法证明即拒绝。运行期可计算相对偏移和长度，但检查完整半开区间、权限、代际后才接受。
- **Rationale**：[instruction_coverage](../../pipeline_validator/package/instruction_coverage.py) 已有完整 text/有界循环审计，而 [VME build](../../hardware/coral_nexus/scripts/lib/vme_kernel_build.py) 把固定模板中最后一次输出 store 与 END 相绑。新模型要分别验证矩阵输出 C 和 Task 最终输出 Y，而非对所有 FINAL 后的 store 使用一个位置断言。
- **Alternatives considered**：放开所有 CSR/指令；给每个 fusion 注册例外；改 C++ 编译器；跨任务偷用上一 Frame。均不能提供可组合且有界的程序合同。

### R3　搬运发起权与内存顺序

- **Decision**：新类在策略、Frame 和 binding 可用后先进入 UCE，UCE 发出已授权的双向移动；硬件 mover 对该 Task 不 offer。先安排提前提交；若仍不能满足稳态，选择按 owner/代际的区间依赖记分表，对有冲突或尚不能解析的旧操作保守阻塞。在同一仲裁决策上遮罩 valid 和 ready，terminal 对应真实传输完成。
- **Rationale**：[顶层](../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L1767-L1788) 的旧 `hx_mfe_drain_ok` 按整个 Context 排空，[MFE](../../hardware/coral_nexus/rtl/memory/mfe_top.sv) 对本地写入与外部响应分开结算；解入口环和放行内存顺序是两个不同修改。
- **Alternatives considered**：直接移除 drain guard、靠软件延时；让 mover 与 helper 同时订阅描述符；把每次半区完成映射成 Task phase。均不能保证输出时序和一次性。

**接入核对**：旧 [scalar helper](../../hardware/coral_nexus/rtl/scalar/scalar_helper_issue.sv) 的 submit 选已装表项，不支持由此推出“任意运行时 offset 已可用”。静态表项优先复用现成载体，动态参数另由新版受检接口锁存。当前顶层把 `mv_cancel_valid/mv_cancel_txn` 接给 MFE；新 owner 必须有自己的已受理 txn 清单和取消来源，不能仅禁用 mover 就指望旧事务被清空。缺少可靠的 descriptor/terminal 信用或可证明的表界时，拒绝 launch。协议 header 的保留位不是可自由使用的空间。

### R4　资源进展：先整组再执行

- **Decision**：选择原子成组授予作为首个接受评审的实现，不称它为已冻结要求。Task 声明最大容量，运行到阶段才要 1 或 2 个同构实例；旧组完全结清才能换组。新请求不持有部分实例；相同服务级按 FIFO、公平推进已有 drain/完成。编译/加载检查阻塞 WAIT 的 producer 和其必需提交不依赖此 PC 的未来指令。运行期检查实际 owner、序号和预算，拒绝重复或非法增配。
- **Rationale**：[现有 lease](../../hardware/coral_nexus/rtl/vme/vme_region_lease.sv) 有 E1 park、E2 消费和可靠 region_done，当前 top 则仅接一个实例；[UCE Scheduler](../../hardware/coral_nexus/rtl/scalar/Scheduler.scala) 的阻塞等待确实停住后续发射。只限制 `min(2,N-1)` 仍可持有并等待。
- **Alternatives considered**：运行时持一等二、永久按 Context 切 e0/e1、用 watchdog 释放旧代、允许跨实例拆同一 C。均被资源反例、隔离或数值顺序排除。

### R5　每实例的三段数据面

- **Decision**：每实例采用两份成组对齐的完整累加状态、独立可背压的读出通路、两组 A/B 暂存；算术阵列本身不变。按受检的逻辑链/操作类型将命令送到 preload、MAC、drain 三条有界队列，做真实的本地端口/下游容量仲裁。L1 两个输入半区和操作数两组有不同的最后读者。复用原 BF16 内部 ROD、既定归约次序和最终 BF16 RNE；不可借用 BOA 的 FP32 FMA oracle。
- **Rationale**：上游 [`zvt_ctrl`](../../hardware/coral_nexus/upstream/coralnpu/hdl/verilog/rvv/design/Zvt/zvt_ctrl.sv) 对 `isMv2Rvv` 等使用 `!peBusy`；[`zvt_pe_block`](../../hardware/coral_nexus/upstream/coralnpu/hdl/verilog/rvv/design/Zvt/zvt_pe_block.sv) 的基址分组、RMW 与 tag 才是真实数据路径。`mt0/mt1` 不等于两个独立块。要证明新路径有效，必须有同一实例同一拍 L、M、D 三种有效进展。
- **Alternatives considered**：仅扩大表、寄存器名或 VRF；把不同实例的忙区间相加；仅预填 L1；伪造无暂停的读口。均无法得到所需见证。第一版允许独立读端口或等价分 bank 实现，但不能以仲裁为由让三段永不相交。

### R6　RVV 的新增执行能力

- **Decision**：D 方案保持 ISA/VLEN、Context 数、VME 数和精度不变，优先扩现有 FP 执行簇的物理并行服务能力，而非再建一颗带 PC 的 Core。用独立向量流测出 dispatch、FP 单元或 writeback 的瓶颈，再联动扩接受/返回端口；选择的 D 变体单独进入目标身份。若热路径不是算术，仍要分别报告有效元素/拍、融合收益与瓶颈；不降门槛。
- **Rationale**：[`rvv_backend_falu`](../../hardware/coral_nexus/upstream/coralnpu/hdl/verilog/rvv/design/rvv_backend_falu.sv#L75-L130) 不是只有一个标量乘法器：有两路优先选择逻辑、按单元生成运算和 result→ROB。仅把 `NUM_FALU` 调大并不能让新增通路接到工作。
- **Alternatives considered**：只增加 VLEN/Context、只加 FIFO；复制完整 RVV Core/私有 VRF。前者不证明提高吞吐，后者增加配置、回写与恢复复杂度；验收不把实例数作为成功条件。

**接入核对**：上游 [VRF 结构冒险](../../hardware/coral_nexus/upstream/coralnpu/hdl/verilog/rvv/design/rvv_backend_dispatch_structure_hazard.sv#L28-L48) 在 DISPATCH3 下把六个读口优先分给前两个 uop，第三个只可使用兼容组合。D 先用独立寄存器、足够长的向量循环测稳态，不用短 `rvv_pow` 的外围标量 widen 循环代替 FALU 吞吐；需要分开采 operand read、FALU 执行和有用结果写回。改变 VLEN 还会影响 VME 几何，不能归因为“只增强 RVV”。

### R7　观测、阈值与工具

- **Decision**：复用锁定 `cn`、独立 C047/向量 oracle、现行 run 归档，给 CU 建新版本观测合同；观测时钟是 DUT rising edge，采集完整窗口并绑定 ELF、库和输入身份。保存每拍有效输入写、有效 MAC lane 与旧 AM→drain 实际交付；缺原始流拒绝，不能从 retirement 反推。登记 A/B/C/D 及单双缓冲消融，先由责任人登记阈值、依据与哈希再测候选。
- **Rationale**：旧 [perf 合同](../../hardware/coral_nexus/verification/contracts/perf_gates_contract_v1.yaml#L165-L197) 明禁多 VME 利用率结论；[C043 记录](../coral_nexus_tile/execution/G3_compute.md#L74-L93)是旧 N=1 数据正确性证据，不是 CU 的吞吐门。
- **Alternatives considered**：用 Python Group cycles、probe 打开后扰动的吞吐、候选跑分后挑阈值、以相邻拍两两交集代替三交集。均不能用于验收。位宽/CSR 编号、SRAM 宏、资源上限、性能阈值属于有 owner 的**实施前冻结输入**，不由本轮虚构；没有批准不得进入相应实现或性能判定。
