# 逻辑执行合同 v0：阶段、实例内流水与独立完成

这是新目标的 W2→W3→W4/W6 边界，旧 N=1 区域路径不隐式解释下面的动作。使用 [data-model](../data-model.md) 的复合身份，不把物理实例号变成程序的资源选择指令。

| 动作                                           | 接受点/拒绝条件                                                                                                                                                      | 义务归还点                                                                                                                                                          |
| ---------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `GROUP_REQUEST(owner, phase, k)`               | 所需 producer 已受理且不依赖另一个被占用的阶段，Frame/AM 预算齐全；N=1 的 k=1 是合法例外，N≥2 则 `k ≤ min(2,N-1)`。park 不占部分实例或共享发射槽，不重复消费 E1 声明 | 返回带 generation 的已授予组，一次成功建 k 条逻辑槽→物理实例映射。READY 不代表所有操作数已到达。禁止持旧组等新组                                                    |
| `PRELOAD(slot, input_block, group, views)`     | 本组有执行资格，A/B L1 范围均就绪或能安全等待，目标 group 无旧消费者；登记有界返回空间，接单一次                                                                     | 真实写入对应操作数组时计有效 beat；最后需要的 A/B lane 都就绪才可 MAC。最后一次 L1 读与操作数最后一次消费各自归还引用                                               |
| `SEED/MAC(slot, chain, bank, seq, mode, mask)` | 匹配 owner、配置快照、合法分组及 seed；源组 ready，目的 AM 安全；E2 仅在真实接受时消费一次声明。不得在 FINAL 后继续加同链                                            | 已生效的 MAC/末次写回/flags 分别结算。不得重排同一 C 的 K；旧 bank 的读出不禁止另一 bank 做 MAC                                                                     |
| `DRAIN/END(slot, chain, destination)`          | LAST/FINAL 表明不再累加，结果真正 committed 后才可读。旧 AM→读出端的有效拍须有接收保障：预留最坏不可暂停的输出或等价保证。阻塞时 valid、数据、源身份保持稳定         | 按行/有效 lane 抽取、按 profile 收窄并写绑定 L1。输出可见、所有旧访问结清后才回收 bank；可靠存储终态后才允许实例跨 owner 转交。切下一 bank 不等于上一结果对 L2 可见 |
| `CANCEL/RESET`                                 | 先封住新申请/发射；撤销未受理请求且永不 wake。对已进入队列、PE、VRF/LSU、MFE 和待发 W6 的旧 owner 逐项结算                                                           | 接受后完成或隔离确认；持久失败终态一次，无成功唤醒。组中其他链按 Task/Group fail-stop 处理，不承诺局部故障后邻 Task 仍可继续跑                                      |

**对实现的约束**：逻辑 phase 内多个输出有独立链/终态，不用一份 `current_region[ctx]` 解释所有返回。复用同一 execute slot 的 C0/C1 时采用不同 bank 和 chain generation；C2 的输入组可以先装，不必先占第三份 AM。MAC 读改写当前 bank，读出端只取 FINAL 已提交的旧 bank。分开 input fill、compute 和 drain 的握手与有界队列；同一物理端口无法同时执行的操作必须仲裁。每个已受理且不可撤销的结果计入保留额度，`occupied + reserved ≤ capacity`；到达是 reserved→occupied，不是释放。writeback/flags/终态多源同时到达时保留全部身份或背压，不能 last-writer-wins。

**接线不能止于 allocator。** [当前顶层](../../../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L419-L451)未消费 `e1_grant_inst_o`/`wake_inst_o`，且[提交适配](../../../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L538-L547)只填 completion lane 0。新路径须把映射锁入旧操作的 tag，一直带到返回、flags、取消和 trace。保证同拍多个实例的返回可同时入账，或使用有界缓冲和可靠仲裁；不能仅扩大 `INSTANCES`。旧[策略生成](../../../pipeline_validator/package/vme_policy.py#L394-L401)默认以 chain ID 选择 mt 位，不是独立 AM 分配算法。首版可复用当前形状下两组物理不重叠且对齐的 mt，必须再提供并发读出端口及握手；不得默认 `mt0`、`mt1` 就是两个独立 FP32 块。

**发射顺序例**：先提交使输入 A0/B0 ready 的 move，再 WAIT；为 C0 提交 drain 与它必需的生产者后才等 C0 完成。同时在同实例上的另一 bank 可为 C1 执行 MAC；C2 的下一组输入走独立 preload。在这个例子中，先 WAIT C0 完成、后才提交 C0 必需的 END 不合法。队列绕开无关 head 不得违反本程序 PC 顺序——使已提交的不同路径独立前进，而不是替 UCE 发未来指令。

**检验边界**：N=2 双 Task 各一实例须能同时保持各自两份 AM；N=3 单 Task 申请二实例，另一个 Task 合法占第三实例；N=4 两 Task 各持二实例时允许用满。相同输入错路由可能掩盖问题，测试须使用各链不同值、mask、期望 flags 及交错的背压。N 个实例不是 N 段软件 busy 标签，需真实数据面回包、AM 读/写、独立数值与退役证明。
