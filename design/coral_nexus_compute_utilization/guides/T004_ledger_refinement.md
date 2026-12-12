# T004：N1 搬运账本的时序精炼合同

对象是生产 `cu_move_ledger` 的 2 Context × 32 event 实例和实际 `c033_event_pkg`。不改 T002 wire、T003 包或 `FrozenRefinement.Refines`。功能验收的 `build-10` 不是逐拍证明。

## 已裁决的边界

- 一个时间步是实际时钟的一个上升沿。先观察旧状态的组合输出，再提交这个沿的转移。同步低有效 reset 在该沿清除所有活账目、两个背压保持、tag 空间与 event incarnation；不添加隐藏 reset 前缀。官方 `systemCycle` 的 `clockedInitial` 使用零初始快照，不声称证明任意物理上电初值。规范不依赖无效范围输出在 reset 时清零。
- reset 不是 Task cancel。一个 reset epoch 内不得复用可迟到的 transport tag；跨 epoch 的迟到安全需要系统侧的 link/MFE quiescence 证据。不得在账本单体定理中假称回包携带了不存在的 epoch。
- 成功/失败在真实 MFE terminal 时决定。cancel 早于或同拍命中 terminal 得失败；若 cancel 较晚，不改已确定、可能正在背压的旧 W6 payload。W6 应单独撤销已取消 owner 的 WAIT，不发成功唤醒。
- 输入为所有物理位宽内的值，不假定只有合法提交、不假定 ready 最终上升。ready 仅有能力意义，非 valid 的 submit、terminal 或 WAIT 不得被当作握手。下游是否真的写完 L1 或撤销 WAIT 不由这份账本单体定理证明。

## 独立机器

一个事务的逻辑地址是 `(ctx_slot, local_event_id)`；实际 owner 是完整的 `context_key + task_key`。记录保存其私有事件键、程序/Frame/binding 代际、单调 transport tag、搬运方向/字节范围、依赖集合、同 owner 的动作序号及 WAIT 引用。物理行 `32*ctx_slot + local_event_id` 是对应关系，不是使用 FIFO 顺序定义逻辑 producer。

| 边界 | 旧状态判定和可观察后果 |
| --- | --- |
| submit | 不可路由、已有同名活记录或 tag 已耗尽：fault，不能预留或接受。合法动作在八个可靠信用、方向信用、排序及非 cancel 时可请求预留。W6 和执行端均就绪才发放唯一 tag；同 Context 的同向在途搬运限一笔。控制动作不登记本地字节范围。 |
| terminal | 只匹配仍在途的精确 transport tag；不存在报 stale，不影响任一新代。物理搬运到真实终态才卸掉范围义务。 |
| publish | 一次 W6 接收只对应一条已结算记录。成功受同 owner 的依赖生产序号约束，错误和已取消的旧记录能排空。多条候选按物理行升序仲裁，已对外有效且背压的记录优先保持。W6 接收不等于 WAIT 消费，不得提前释放 terminal 信用。 |
| WAIT | 只有物理 slot/事件可路由、完整 owner 相符、有活 producer、未取消且无重复引用才允许呈现。W6 实际接受才记引用；直接消费、park 解除或匹配的取消释放该引用。无 producer 当拍拒绝；不能靠超时收尾。 |
| cancel | 按 Context 输入分别全 owner 匹配。不接受该 owner's 新提交；每笔仍在途的物理搬运最多一次取消握手。请求不等于确认。旧记录在能收其 terminal 并放回 W6/WAIT 信用后释放。 |
| 重用和耗尽 | 每次真实受理递增对应 event incarnation，旧 terminal/错 Task 不得满足新 WAIT。32 位 tag 的最大值只能用一次，随后本 reset epoch 拒绝新提交，无回绕复用。 |

观察包括每一条出口的 valid/ready-qualified 行为、实际 key/owner/代际、成功/失败、占用与每个有效范围；不能只证明计数或最后状态。不把从未写过的无效范围数据当作已初始化的业务输出。动作为同拍时，决定谓词均读旧快照：新入账不构成该拍已有的 producer；取消先于同拍 terminal 的成功判定；同拍 W6 发布和引用消费可以共同释放旧记录。

## 导入与验收

输入必须是实际 RTL 和实际 package 的字节，保留 source SHA、默认参数、端口布局/方向和 importer 版本。映射须覆盖复合 packed owner/event、定长 unpacked 账目、生成循环、优先级选择、动态行号及 nonblocking 的前态读取；未知或越界的读/写不得伪装成行 0。必须同时覆盖无符号和有符号索引及嵌套元素。不得以手写的小 RTL、只改模型的布局断言、定深仿真、`sorry` 或新 axiom 换取 PASS。

冻结状态对应及独立可执行规格后，才可扩展 importer。需要原始源码上的导入回执、固定目标的 init/step/observe 证明、独立冷重放及 axiom audit。反例至少区分高位 owner、错序回包、WAIT 未消费时重用、取消与 terminal 同拍、取消晚于 terminal 的背压保持。修改 importer 后必须让错误布局或错误转移产生不同结果，不能把“不再抛异常”当成验证。
