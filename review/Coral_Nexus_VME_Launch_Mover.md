# Coral Nexus：VME Launch Mover 与双缓冲边界

以 oneTile RTL cosim 的 `matmul_kblock` 和 `rvv_pow` 为例。**当前 mover 管的是一个 Task 的整块输入和输出，不管 VME 阵列内部的累加，也不在 Task 运行期间给 L1 双缓冲续料。** 下文区分现有 RTL 行为与后续设计选择。

## MLIR、ELF 和 MFE 各管什么

- [`matmul_kblock.mlir`](../hardware/coral_nexus/kernels/library/matmul/matmul_kblock.mlir#L10-L26) 描述 L1 Frame 布局和 L2 ↔ L1 搬运。`tile.load.async` / `tile.store.async` 被用来[生成搬运描述符](../pipeline_validator/execution_ir.py#L537-L560)，不是交给 RTL Core 逐条执行的指令。Python Group 从 `nest.*` 调度 HBM ↔ L2、Task 派发和事件依赖。
- [`matmul_kblock.S`](../hardware/coral_nexus/kernels/library/matmul/matmul_kblock.S#L62-L82) 单独汇编和链接成 ELF。由 [runner](../pipeline_validator/cosim/native_vme_dual.py#L615-L624) 把 dispatch 的 role 绑定到已验证的程序身份及描述符，不是 MLIR 通过同名符号直接调用 ELF。程序安装走 [`PROGRAM_INSTALL` / `install_service`](../hardware/coral_nexus/rtl/w5/install_service.sv#L3-L13)，把 `.text` 装进独立的 Program SRAM；不经过张量 MFE。
- **mover 决定何时把描述符交给 MFE；MFE 实际搬张量；UCE 从入口取指并发射计算指令。** [Tile 顶层](../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L1994-L2009)把 mover 和 CSR helper 的描述符仲裁到同一个 MFE。mover 不是 VME 阵列内部的 loader，也不需要 UCE 先执行一条指令才能启动。

## matmul：mover 到底怎么触发

Group 预取 A、B 到 L2，再随 Task 下发 `TASK_BIND_DESC`，用 `TASK_BIND` 封闭表。冷启动时等 `PROGRAM_READY` 被 Tile 接收后才发 [`TASK_COMMIT_FINAL`](../pipeline_validator/cosim/admission.py#L505-L569)。**FINAL 是授权，不是 mover 的启动脉冲，更不是 Core 的取指脉冲。**

对同一个 Context，[`vme_launch_mover`](../hardware/coral_nexus/rtl/top/vme_launch_mover.sv#L452-L518) 在 `S_IDLE` 的上升沿检查以下全部条件：

| 信号                                     | 表示什么                                                                                                                                                                                                                        |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ctx_accepted_i && !ctx_cancelled_i`     | [Tile 控制端](../hardware/coral_nexus/rtl/w1/tile_ctrl_endpoint.sv#L1487-L1518) 已把此 Task 推到 `T_RUNNING`，且未取消。仅收到 FINAL 不够：ledger 要完成 COMMIT，ACCEPTED ACK 要握手，控制端再经 `CMD_START` 进入 `T_RUNNING`。 |
| `launch_closed_i && launch_count_i == 3` | 已接收并封闭的 launch 表里恰有三条记录，不再追加。mover 还检查两进一出、Frame owner/generation、权限、合法范围和不重叠。                                                                                                        |
| `place_valid_i && setup_ready_i`         | Frame 已绑定，[`launch_ctl`](../hardware/coral_nexus/rtl/top/launch_ctl.sv#L738-L747) 已完成本地 placement 和 MFE binding 安装。`setup_ready_i` 到 `LS_WINDOW` 即可成立，不等于 Core 的所有入口准备都完成。                     |
| `ctx_native_vme_i`                       | [`launch_ctl`](../hardware/coral_nexus/rtl/top/launch_ctl.sv#L395-L435) 已按可信程序身份认定该 Task 需要 VME，而且同一驻留 slot 的 VME policy 和 sealed range table 都已激活。不是根据描述符数量猜类型。                        |

先满足的条件可以继续保持；最后一个条件到齐，不需要 Group 再发命令。检查通过后，mover 锁存表和 owner，进入 `S_IN0`。**进入 `S_IN0` 不等于 MFE 已接单**：先提出描述符，`valid && ready` 握手后才转 `S_IN1` 提交第二条；两条都接单后进入 `S_WAIT_IN`。

以输入 A 为例，描述符指定 L2 binding、源偏移、Context 的 Frame 偏移 `+0` 和 `1024 B`。MFE 分段发 `MEM_REQ`，cosim 的 [Python L2 服务](../pipeline_validator/cosim/native_services.py#L8-L23)读出绑定的真实字节，经 `MEM_RSP` 回给 Tile。RTL 再经 `mfe_l1_port → lsu_mslot → l1_bank` 写入 Frame；[MFE](../hardware/coral_nexus/rtl/memory/mfe_top.sv#L21-L41) 等本地写完成，不能把收到 `MEM_RSP` 当作 L1 已就绪。B 的 Frame 偏移为 `+1024`，结果 C 在 `+2048`，最终搬出 `512 B`。[Frame 与计算布局](../hardware/coral_nexus/kernels/library/matmul/matmul_kblock.S#L12-L25)

```text
输入：Task 接纳 / Frame 与绑定就绪 / VME policy 和范围激活
        → mover 提交 A、B → MFE 写 L1 → 两路均完成
        → INPUT_RELEASED 请求握手 → inputs_ready → 放行 Core 入口

计算：vle16.v 读 L1 → 向量寄存器 → vtfmm 累加到 mt0
        → 逐行读出、转换为 BF16 → vse16.v 写 C 到 L1

输出：task_ret（STOP 指令）退休 → Core / 向量访存排空
        → mover 提交 C → MFE 写回 L2 → OUTPUT_READY 请求握手
        → mover 不再挂起工作后，Task 才具备 RETIRE_READY 的一项前提
```

[入口和输出门](../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L2032-L2055)与 [mover 的输入、输出状态机](../hardware/coral_nexus/rtl/top/vme_launch_mover.sv#L583-L621)使用真实完成条件。`MREGION_FIRST` 是累加链声明，不等 MFE；`vtfmm` 依赖 `vle16.v` 的寄存器结果，由 RTL 等待。`OUTPUT_READY` 使 Group 可继续 L2 → HBM；不等同于 Task 完成。整个 Task 的排空还有[独立门槛](../hardware/coral_nexus/rtl/w1/tile_ctrl_endpoint.sv#L557-L565)：顶层把 `mv_work_pending` 并入 `launch_pending_i`，因此不能在输出 mover 尚有义务时提前报告 `RETIRE_READY`。

## 对照：pow 为何在汇编里写 MFE helper

[`rvv_pow.S`](../hardware/coral_nexus/kernels/library/elementwise/rvv_pow.S#L23-L59) 是 `rvv_frame`：Core 先启动，入口 `CN_MFE_SUBMIT 0` / `CN_WAIT 0` 提交并等待输入 X；之后从 L1 读 X、发 `CN_SIGNAL_PHASE 0`（`input_released`），计算并写 Y，再用 `CN_MFE_SUBMIT 1` / `CN_WAIT 1` 搬回 L2，最后发 `CN_SIGNAL_PHASE 1`（`output_ready`）和 `CN_TASK_RET`。helper 的立即数是描述符或事件索引，不是地址。

这不是 RVV 的硬件限制，[包合约](../hardware/coral_nexus/protocol/w5_package.contract.yaml#L349-L359)选择让 RVV 复用标量 helper；[`vme_frame`](../hardware/coral_nexus/protocol/w5_package.contract.yaml#L306-L318) 把相同职责交给 mover，禁止 kernel 再发 `mfe_submit/wait`。不能让两边都提交同一笔搬运。无论谁提交，MFE 管 L2 ↔ L1，kernel 的 load/store 管 L1 ↔ 寄存器；替换前者不消除后者。

## AM 扩容不等于 L1 双缓冲

这里的 AM 指累加器侧存储；现有 Coral VME 例子用 `mt0` 做 FP32 累加，不把它和 L1 Frame 或 BOA 的 AM 实现视为同一块存储。

| 目标                                                                    | 能否保留现有 mover                                                                                                                                                   |
| ----------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **累加器 ping-pong**：一组在算下一块 C，另一组把上一块 C 排到 L1        | **可以保留**，前提是 A/B 仍在入口前整块到齐，所有 C 仍在 STOP 后统一从 L1 搬回 L2。能否重叠取决于 VME 内部端口、流水线和指令/region 支持，容量增加本身不是并发证明。 |
| **L1 输入 ping-pong**：VME 用当前 K 块，MFE 同时给另一半 L1 填下一 K 块 | **现有 mover 不支持运行中续料。** 对同一个 C 块，相邻 K 分片通常累加到同一份 AM；轮换的是 A/B 的 L1 输入缓冲，不是累加器。                                           |
| **L1 输出 ping-pong**：MFE 把上一块 C 搬回 L2，VME 同时计算下一块 C     | **现有 mover 不支持逐块搬出。** 不是 L1 多分一半就行，当前输出触发仍等 STOP 退休及排空。                                                                             |

**后续设计选择，尚未实现：** 保留 MFE 数据通路，扩展 mover 或由 kernel 分块提交，择一作为每笔搬运的 owner。每个输入半缓冲至少要有「填满可读」和「最后一次读已完成、可覆盖」两个边界；输出半缓冲要有「store 已可见、可搬」和「MFE 已完成、可复用」两个边界。握手必须归属正确 Task/Context generation 和缓冲，不能把局部分块完成当作整个 Task 的 `INPUT_RELEASED`、`OUTPUT_READY` 或退休。背压、取消和晚到回包同样不能使在途半缓冲被提前复用。

## 风险：单 Context 的 matmul + ReLU 融合

**同一 Task 内，RVV 可以直接从 L1 读 matmul 的中间结果 C，不需要绕经 L2。** `MREGION_END` 结束的是 VME region，不回收这个 Task 的 L1 Frame。当前原生 `vme_frame` 路径不支持的是下面这条**完整融合序列**，不是 L1 → RVV 的读取，也不是 mover 的搬运：

```text
vse16.v          将 matmul 的 BF16 结果 C 写入 L1
MREGION_END      结束 VME region，保留当前 Task 的 Frame
RVV load + ReLU  从同一个 Frame 读 C，计算 Y
vse16.v          将 Y 写回 L1（可以是 C 的原地址）
task_ret
```

如果 A/B 的预搬运和最终 Y 的输出描述符不变，mover 仍可在 Task 的最终写回可见之后把 Y 搬到 L2；它不需要知道 Y 是否经过 ReLU。

- **ReLU 放在 `CHAIN_FINAL` 之后、`MREGION_END` 之前**：当前单链 matmul 进入 final drain，[RTL 白名单](../hardware/coral_nexus/rtl/vme/vme_decl_front.sv#L638-L648)不放行 `vfmax.vv`，会进入 `PFLT_DRAIN_WHITELIST_VIOL` 拒绝分支。把中间结果先写进 L1，或把 `vfmax.vv` 挪到受控 asm 区间之外，都不改变这道检查。
- **ReLU 放在 `MREGION_END` 之后、`task_ret` 之前**：合法 END 被接受后，[final-drain 条件](../hardware/coral_nexus/rtl/vme/vme_decl_front.sv#L342-L355)不再成立，`END_DRAIN` [也不置 `region_busy`](../hardware/coral_nexus/rtl/vme/vme_region_lease.sv#L315-L328)。这两道门不拦 RVV 读 L1 或做 ReLU；**拦住的是第二条 `vse16.v`**。[原生构建审计](../hardware/coral_nexus/scripts/lib/vme_kernel_build.py#L811-L828)扫描 `CHAIN_FINAL` 之后的所有 `vse16.v`，不区分写的是中间 C 还是最终 Y，也不看两条 store 的地址是否相同。只要有一条在 `END` 之后，就报 `NATIVE_ENTRY_MISMATCH`。
- **拆成两个 Task**：即使固定在同一颗 Tile、同一个 Context，前一个 Task 的 [L1 Frame 也随任务退休回收](../hardware/coral_nexus/rtl/w1/tile_ctrl_endpoint.sv#L52-L58)，后一个 Task 不能直接接着读前一个 Task 的 Frame。

**证据边界：** 以上是源码核对，不是融合 ELF 的 RTL 实跑结果，也不等于所有可能的汇编写回方式都已验证或排除。若后续要支持该融合，应先明确 `END` 前后允许的普通 RVV 操作和最终输出 store 的位置，再用同一 Task、单 Context 的正式构建和 RTL cosim 验证最终 Y，并确认 `OUTPUT_READY` 不早于 Y 搬回 L2。

## 后续需求：多个 VME 与多个 RVV

**目标，尚未实现：** 在同一 Tile 内支持多个 VME 实例和多个 RVV 执行实例，使 UCE 执行的静态有界 C++ kernel 能使用它们；L1 Frame、scratch 和必要的栈仍须在 Task 准入前声明最大预算。实例数量、同一 Context 能否同时使用多个实例，以及 C++ 如何选择实例或交由硬件调度，均需后续规格冻结，不能由 C++ 语法本身推定并行。

**当前基线：** 现有 oneTile native 路径的 [`vme_region_lease` 实例数固定为 1](../hardware/coral_nexus/rtl/top/vme_native_engine.sv#L419-L423)；Core 的 [RVV wrapper 实例化一个 `RvvCore`](../hardware/coral_nexus/patches/w3/0404-native-parent-identity.patch#L182-L189)，上游 RVV backend 中 [VME 也只有一个 `zvt`](../hardware/coral_nexus/upstream/coralnpu/hdl/verilog/rvv/design/rvv_backend.sv#L1056-L1060)。两个 Context 共享这些执行资源，不等于有两套 VME 或 RVV。设计中 N 维 lease 接口不等于多 VME 数据面已经实现或通过验收。

- **多 VME**：需要每实例的执行路径、矩阵状态和队列，以及带实例身份的 lease、返回、退休、异常和取消；不能只把 `INSTANCES(1)` 改大。需要证明不同 Context 的矩阵计算真正重叠，且结果与单实例参考一致。
- **多 RVV**：需要明确实例选择、寄存器和配置状态的归属，扩展 UCE 发射、结果写回与访存仲裁；需验证不同实例的计算实际重叠，以及依赖、取消和 flags 不串 Context。多个执行实例不自动意味着 UCE 能同周期发出多条指令。
- **共享边界**：L1 bank 带宽、Frame 隔离、MFE 搬运、背压和输出完成仍需统一处理；当前 `state_free` 还要求 [MFE 全局 outstanding 为零](../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L2543-L2547)，不能把它当作纯 region 局部条件。扩展后要验证一个实例等待或取消时不误阻塞、不污染其他实例。

**验收边界：** 至少覆盖双 Context 的独立输入和输出、真实指令执行窗口重叠、L1 争用、乱序返回、取消与晚到回包；单独验证 C++ kernel 的资源上界、程序复用和融合。增加实例数量本身不是并行或性能提升的证明。

## 效率与证据边界

整块 mover 省的是 UCE 的提交、等待和通知指令，不提高 MFE 带宽，也不保证更低端到端延迟。现有路径在 Task 内先搬足再算、算完再搬出；Task 之间可以重叠。现有[双 Context 验证](../design/coral_nexus_tile/execution/G3_compute.md#L74-L93)证明两个 Task 的生命周期和退休窗口重叠，但单 VME lease 仍独占；这不是 AM 双缓冲或同一 Task 计算/搬运流水的证据。该 cosim 的 L2 侧是 Python 模型，也不能用它的周期直接推断硅上 L2 或互连延迟。
