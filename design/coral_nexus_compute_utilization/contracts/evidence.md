# CU 观测与判定合同 v0

目标消费者是 independent grader 和性能评审者。生产代码的报告不是自身 oracle。新只读流拟命名 `cn_cu_edges/v1`；语义/宽度与 bounded capture 深度由 T002 评审，不改变现行 `cn_probe_issue/v1` 等流的含义。

**一次运行的身份**：清单含源码和物化树摘要、RTL 库与 build receipt、独立 target、release/两个槽的 ELF、program/Task/Frame generation、场景及输入字节摘要、oracle/profile 版本、冷/热、正常/观测模式、阈值登记摘要；保存原始二进制输出、分账 flags、完整事件流、闭包和 verdict。拒绝跨 run 拼接。原生 ABI 握手/edge ordinal 是 DUT 时基；若测量边界发生在 Python L2，需把真实远端写 ACK 对齐到采样的 DUT edge，Group 时间另列，不能用固定比例换算。

| 记录      | 何时采样                                                                                      | 禁止代用                                         |
| --------- | --------------------------------------------------------------------------------------------- | ------------------------------------------------ |
| `L`       | 下一块实际 operand 写入使能/接收握手，逐实例＋操作数组＋块＋有效字节                          | MFE 已提交、L1 回包、VRF 尚未交付的队列项        |
| `M`       | 当前块 PE 内有效且未取消的 MAC 进展，含有效 lane/K、工作标识，拒绝重复计数                    | 指令 issue/retire、一个 busy level、padding/重算 |
| `D`       | 上一块旧 AM 被真实读出并交付到有接收保障的 drain 通路，含 bank、行/beat 和链                  | `END`、仅发读请求、后续 L1→L2 store              |
| 传输/终态 | 两级 input ready、最后消费者、L1 store 可见、远端结算、W6 持久记录、信用增减与 cancel-confirm | 一律用一个 `done` 或 trace 写入成功代替          |

**严格交集**：组键 `(run, tile, instance, owner, phase_generation)`；给定三块映射（C2 装入、C1 算、C0 排出），比较的是 DUT edge 数值的集合，不是起止区间。逐实例输出 `|L∩M|`、`|M∩D|`、`|L∩M∩D|`、共同拍号及能回查的三个原始记录。合格流水例至少一个三交集共同拍，且三块结果全对、旧状态安全轮回。正例 edge 10 有 L/M/D；反例 edge 10 仅 L/M、11 仅 M/D，即使两个两两计数非零仍 FAIL；将 D 改到另一实例或代际也 FAIL。MFE→L1 与消费的第一级重叠另计。不要求故障注入窗口或每个 DUT 拍都满载。

**数值与进展门**：由独立 oracle 从实际输入重建每条链预期字节、flags 与初始化/有效 mask；最终 Y 包含 RVV 后处理，不能只比矩阵 C。多个输出须用不同输入和非对称 tail。按 owner/动作核对 accepted、terminal、confirmed cancel、outstanding、late response；运行结束无 residual，故障 run 要有唯一错误、无新代污染。只有 retire trace 或缺失一条有效 lane 来源，不得判为并行 PASS。

**N=4 双 Context 功能门**：按 [T014](../guides/T014.md) 分别保存两个 Context 的单跑和双跑。双跑按同一 DUT edge 复原两份互斥的双实例授权，逐实例对账有效 MAC、读出、返回与 W6。报告两侧各自的双链共同拍、跨 Context 工作交集及四路共同拍；不能用相邻窗口或持有位声称四路同拍计算。缺失最后一路、串写对方结果、取消后旧代误归还都必须拒绝。此功能门不改变已登记的性能分组。

**性能门**：A 旧 N=1 mover，B 单实例新搬运（串行和分块双缓冲），C 是 N=3 同 Task 合法双实例，D 为同 C 增强 RVV；另跑 N=2 双 Task，N 固定时做串行、仅输入双缓冲、仅 AM 双缓冲、二者皆开。整 Task/批首接纳→最终 Y 的 L2 可见；另报接纳前排队、稳定块间隔、有效 RVV 元素/DUT 拍。每配置理论 MAC/拍要有几何、指令模式、算术并行/发射节拍的可复核推导与饱和 microkernel 交叉检查，分子基于参考工作量与有效 PE 记录一致。注入端口拥塞须使相应 stall/稳态间隔有可解释变化。旧 P0/P1/PN/PS 不被本矩阵取代。

无观测丢失、无未知归属、阈值/工作集/窗口/容忍退化幅度已在候选运行前封印、完整同身份输入才允许判收益。原始材料不全标 INCOMPLETE，错误输入标 input error，功能错标 FAIL，不去掉失败行。观测不得反压数据面；若需分开采集，分别证明输出、flags、退役序列、可比周期与正常 run 一致；不能把不同 run 的 L/M/D 事件拼成一个共同拍。使用旧 A 时不可观测的新指标记不适用，不补估算值。未批准新绩效合同之前，[现行禁令](../../../hardware/coral_nexus/verification/contracts/perf_gates_contract_v1.yaml#L185-L197)仍有效。
