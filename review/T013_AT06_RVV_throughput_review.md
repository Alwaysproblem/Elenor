# T013 / AT-06：RVV 有效吞吐验收评审

**建议将 AT-06 定向结论从 `PASS` 调整为 `INCOMPLETE`，修正验证器后复判。** 两组双 Context 融合用例都把其他 Context 的 FALU 发射计入了 ctx1 的同拍重叠。错误已出现在正式统计中，不只是理论风险。现有证据不足以判定 RTL 功能错误，也不能据此否定所有重叠。

评审依据：[CU-07](../design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L62)、[AT-06](../design/coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L95)、[T013 原结论](../design/coral_nexus_compute_utilization/guides/T013.md#L56)及 [at06-WeYzGF 收据](../out/coral_nexus/T013/at06-WeYzGF/receipt.json)。本次只读核对源码和既有记录，未重跑 RTL，未改原收据或任务状态。`out/` 链接指向本地证据。

- 目标：`cu_c2_n2`，原版 RVV，`NUM_FALU=2`，`VLEN=128`。收据的 `work_tree_digest` 为 `5e2d07975628267cc021677bb4bd16d907fcc3a3828935baa47d5ff418008c41`。
- 保留：既有用例的输出与 `fflags` 对照、尾部写入字节范围、双 FALU 实际发射和单 Context 融合重叠证据。两个 FALU 不等于两个独立 RVV 实例。
- 待复判：双 Context 逐主重叠、背压期间对端 FALU 发射归属、同时访存覆盖和吞吐统计口径。收据为 `facts_only`，未评价 D 变体、E3 或性能提升。

## R1 · P0：把全 Tile 的 FALU 发射当成某个 Context 的 C0 操作

[验证器](../hardware/coral_nexus/verification/checkers/rvv_at06_check.py#L610)汇总全 Tile 的 `FALU_CMP` 发射拍，再用每个 Context 的 C0 等待指令退休拍和 C1 结束拍划出时间窗，与[该 Context 的 C1 有效 MAC 拍求交](../hardware/coral_nexus/verification/checkers/rvv_at06_check.py#L685)。VME 一侧核对了 owner、实例和有效掩码，但 [RVV 服务探针](../hardware/coral_nexus/rtl/top/rvv_service_probe_inc.svh#L42)没有给出逐 uop 的 Context 和指令身份。落在同一时间窗内，不能证明这条 `vfmax.vv` 属于该 Context，更不能证明它处理的是 C0。

以下均为 DUT 上升沿。前后边界取 ctx1 上一条 `vfmax.vv` 退休、下一批 `vfmax.vv` 被前端接受的拍；两者之间不存在可在 FALU 发射的 ctx1 `vfmax.vv`。

| 用例                                                                                                         | 报告的 ctx1 重叠拍数 |                                                                                                   上一条退休 | 确认误计的拍 |                                                                                                        下一批接受 |
| ------------------------------------------------------------------------------------------------------------ | -------------------: | -----------------------------------------------------------------------------------------------------------: | ------------ | ----------------------------------------------------------------------------------------------------------------: |
| [fused_drain_base](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_base/at06_fused.json#L310) |                   35 | [19452](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_base/passive/retirements.jsonl#L3922) | 20267、20268 | [20285](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_base/passive/probe/issue_raw.jsonl#L24425) |
| [fused_drain_hold](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/at06_fused.json#L350) |                   35 | [19454](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/passive/retirements.jsonl#L3922) | 20269、20270 | [20287](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/passive/probe/issue_raw.jsonl#L24426) |

以 `fused_drain_hold` 为例，ctx0 的 `op_seq=2558` 于 [20213 拍被接受](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/passive/probe/issue_raw.jsonl#L24339)，[20277 拍退休](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/passive/retirements.jsonl#L4204)。其间 [FALU 在 20269、20270 拍确有比较发射](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/passive/probe/rvv_service.jsonl#L20270)，[VME1 也在为 ctx1 计算](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/passive/edges.jsonl#L40539)。这是同拍活动，不是 ctx1 自身的 `vfmax(C0) ∩ MAC(C1)`。

另一个独立矛盾：[ctx1 的 C0 仅退休 32 条 `vfmax.vv`，却记有 85 个不同发射拍](../out/coral_nexus/T013/at06-WeYzGF/accepted_fused/fused_drain_hold/at06_fused.json#L289)。按该配置每条 2 个 uop，即使全部串行也至多 64 拍。不能只从 35 中扣掉已找到的两拍，把 33 当成正确结果。

[背压窗口判据](../hardware/coral_nexus/verification/checkers/rvv_at06_check.py#L761)也用全 Tile 的比较发射推断对端进展。12257–12320 拍内可保留 ctx0 的退休和向量完成证据；12317、12319、12320 三个 FALU 发射拍需要独立核对归属，不能直接判错或判对。

**复验条件：** 在 FALU 发射与返回记录中保留 `ctx_slot`、`ctx_generation`、`op_seq`、`uop_idx`，关联动态指令、输出块及有效元素。只统计同一 owner 的 C0 有效 `vfmax` 与 C1 有效 MAC 的同拍交集。重算全部双 Context 融合用例和背压窗口。新增反例：保持全 Tile 发射拍、类型和总数不变，仅交换 owner 或 C0/C1 归属，验证器必须拒绝错误交集。

## R2 · P1：服务流内部守恒不等于覆盖了本次执行

[现有合成正例](../hardware/coral_nexus/verification/checkers/test_rvv_at06.py#L997)将 30 拍的双 Context 执行配给仅 2 拍、2 个 uop 且带完整结束记录的 `rvv_service.jsonl`，[预期仍是 `PASS`](../hardware/coral_nexus/verification/checkers/test_rvv_at06.py#L1089)。[纯 RVV 判据](../hardware/coral_nexus/verification/checkers/rvv_at06_check.py#L218)分别检查 DUT 窗口和服务流内部守恒，却没有把两者的边界及实际工作量绑定。这是测试和判据缺口，不是说正式运行的原始流已经截短。

**复验条件：** 纯 RVV 和融合用例都要把服务流绑定到同次运行的 DUT 采样范围，核对首拍、连续性、末拍与 `posedge_count`，并按指令类型和动态身份核对 FALU uop 与退休账本。正例应提供完整匹配流；另测保留合法结束记录的截短流、等长但错配的服务流。两者均不得通过。

## R3 · P1：吞吐分母应标为服务窗口，不是有发射的拍数

[pure_dual_stream 报告](../out/coral_nexus/T013/at06-WeYzGF/accepted_pure/pure_dual_stream/at06_pure.json#L61)的 3569 拍来自[首次派发请求至最后一次结果有效](../hardware/coral_nexus/verification/checkers/rvv_service_check.py#L199)，即 17568–21136 拍，含首尾。发射直方图为 `[3333, 88, 148]`：3333 拍无发射，88 拍单发，148 拍双发，实际有发射的是 236 拍。

| 指标                         | 分子 | 分母（DUT 拍） |  元素/拍 |
| ---------------------------- | ---: | -------------: | -------: |
| 服务窗口内的有效运算元素     | 1536 |           3569 | 0.430373 |
| 服务窗口内的最终输出元素     |  768 |           3569 | 0.215186 |
| 完整观测窗口内的有效运算元素 | 1536 |          21957 | 0.069955 |

`0.430373` 算术正确。1536 计入加法和收窄转换两类运算，不等于写出的 768 个输出元素。完整观测窗口也不自动等于从任务接纳到输出可见的端到端时延。

**复验条件：** 报告分别标注运算元素、输出元素、服务窗口、实际发射拍和完整观测窗口，说明元素数来自工作负载推导还是逐 lane 实测。保留空拍，不用发射拍替换连续时间窗来提高报告吞吐。

## R4 · P1：同时访存缺少两个 Context 请求同时在途的见证

[W3 测试台](../hardware/coral_nexus/rtl/vme/unit/tb_rvv_at06.sv#L966)标注为并发掩码存储，但先发射 ctx0 并调用两次 `service_one_rvv_lsu`，之后才发射 ctx1。这个顺序能检查数据和字节掩码，不能单独证明两个 Context 的访存请求同时在途。最终输出正确也不能排除整个访存过程串行执行。

**复验条件：** 对每个 owner 记录 LSU 请求接受及对应完成事件，证明至少一拍两侧均有未完成请求，并核对各自地址、掩码、返回值和 `fflags`。增加输出完全相同、但两侧访存严格串行的负例，要求同时访存判据拒绝。

## 复判交付

保留原始收据和原始流。补齐探针后重新采集缺少身份的窗口，确认 normal/passive 的退休、输出和窗口一致，再交付逐 Context 重叠拍清单、元素与时间窗明细、同时在途见证和新增负例结果。[原有 18 项变异](../out/coral_nexus/T013/at06-WeYzGF/mutations.json)不能替代上述反例；`cn_cu_drain_gate` 的 LeanHardware 组合逻辑证明也不覆盖整机事件归属和时序。证据不足的项目保留 `INCOMPLETE`。

---

## 评审回复与复验结论

经逐条核对，R1、R2、R3、R4 **全部成立**，已按复验条件在原版授权 RVV（`cu_c2_n2`，`rvv_service_variant: original`，`NUM_FALU=2`，`VLEN=128`）上完成修复、冷启动重采与离线归档。原始尝试目录 [at06-WeYzGF](../out/coral_nexus/T013/at06-WeYzGF/receipt.json)（收据 SHA-256 `28d74e0a1302bd549eecb8fd1e657bb34cfa919db8764fb4a54e4443813a6eff`，归档 SHA-256 `88032403f0b79b85610ad10ed6cd9c96b2ac24ad5572020f7d477bb0f5e17902`）**原样保留、未做任何修改**；全部复验产物交付于新尝试目录 [at06-r2-iYUbGF](../out/coral_nexus/T013/at06-r2-iYUbGF/receipt.json)（收据 SHA-256 `cb4587c74b4743f314fc44abce6657d99052c4daa4ce7c7ce61f737d9faa8c7c`，`work_tree_digest` `6937f9aabd2d5fe8c38645ab67fb38c13e9447118fc71ff29d51fe734ebb2fe1`，`libcn_cosim.so` SHA-256 `73f7dd31441316533d4a36742efcdedc20e704cbdde16ac48b20d163bd580977`），离线归档 `~/.local/share/coral-nexus/archives/T013/at06-r2-iYUbGF.tar.gz`（SHA-256 `ef73e57d6cbec23718ffd51b708420db8f9067d84ee7a6e399e4c613865ec055`）。

### R1（P0，接受并已修复）：被动逐 uop FALU 身份探针与严格同属主归因

- **修复实现**：
  - 在 [rvv_service_probe_inc.svh](../hardware/coral_nexus/rtl/top/rvv_service_probe_inc.svh) 增加纯只读 `wire` 抽头（`!SYNTHESIS && VERILATOR`，标量无 RVV 目标 `cs1_c1` 保留置零桩并已编译验证通过），从 `u_falu` 与 `u_rob.gen_rob_ctx[c].u_uop_info_fifo.mem[r]` 导出每台 FALU 发射/返回沿的 `ctx_slot`、`ctx_generation`、`op_seq`、`rob_entry`、`uop_idx`、`last_uop`、`uop_type`、`active_byte_mask` 与 `sew`，零功能 RTL 改动。
  - 在 [cn_abi.cc](../hardware/coral_nexus/sim/cabi/cn_abi.cc) 与 [cn_rvv_service_probe.inc](../hardware/coral_nexus/sim/cabi/cn_rvv_service_probe.inc) 保持原有 `cn_probe_rvv_service/v1`（`rvv_service.jsonl`）及 C-ABI 签名 100% 不变，新增伴随流 `cn_probe_rvv_falu_uop/v1`（`rvv_falu_uop.jsonl`），返回时校验 `(ctx_generation, op_seq)` 与发射缓存一致（失配则省略尾记录 fail-closed）。
  - 在 [rvv_at06_check.py](../hardware/coral_nexus/verification/checkers/rvv_at06_check.py)（`cn_at06_fused_report/v2`）中，`falu_c0_vfmax_edges` 与 `drain_hold` 对端 FALU 发射严格按 `(ctx_slot, ctx_generation, uop_type==FALU_CMP, op_seq ∈ c0_vfmax_seqs, active_elems > 0)` 逐 uop 过滤，强制校验每 Context 的 C0 `vfmax.vv` 为 64 uop / 256 有效元素且发射拍数 `<= 64`。
- **复验结果（修正前 vs 修正后）**：
  - 全部 12 组 oneTile 运行（8 纯 RVV + 4 融合）均确认 normal/passive 的 `window.json`、`retirements.jsonl`、`services.json` 与 `ctx*_Y.bin` 逐字节一致，零观测扰动。
  - 双 Context 融合用例中，原误计的跨 Context 拍（不仅包含评审指出的 `20267/20268` 与 `20269/20270`，而是全部跨主 `FALU_CMP` 发射拍）已完全剔除，每 Context `falu_c0_vfmax_edges` 全部落回 32–35 拍（严格 `<= 64`）：

| 用例                                                                                                       | 原报告 `falu_c0_vfmax_edges`（ctx0 / ctx1） | 修正后 `falu_c0_vfmax_edges`（ctx0 / ctx1） | 原报告重叠拍数（ctx0 / ctx1） | 修正后同属主同拍 `vfmax(C0) ∩ MAC(C1)`（ctx0 / ctx1） |
| ---------------------------------------------------------------------------------------------------------- | ------------------------------------------: | ------------------------------------------: | ----------------------------: | ----------------------------------------------------: |
| [fused_single](../out/coral_nexus/T013/at06-r2-iYUbGF/accepted_fused/fused_single/at06_fused.json)         |                                      32 / — |                                      32 / — |                        24 / — |                                            **24** / — |
| [fused_dual](../out/coral_nexus/T013/at06-r2-iYUbGF/accepted_fused/fused_dual/at06_fused.json)             |                                     32 / 32 |                                     32 / 32 |                       21 / 24 |                                       **21** / **24** |
| [fused_drain_base](../out/coral_nexus/T013/at06-r2-iYUbGF/accepted_fused/fused_drain_base/at06_fused.json) |                                     49 / 85 |                                 **32 / 35** |                       21 / 35 |                                       **21** / **27** |
| [fused_drain_hold](../out/coral_nexus/T013/at06-r2-iYUbGF/accepted_fused/fused_drain_hold/at06_fused.json) |                                     49 / 85 |                                 **33 / 35** |                       22 / 35 |                                       **22** / **27** |

- `fused_drain_hold` 背压窗 `[12257..12320]`（ctx1/VME1 64 拍 `drain_hold`）内，`12317`、`12319`、`12320` 三拍的 5 个 FALU `vfmax.vv` uop 经 `rvv_falu_uop.jsonl` 逐条核验全部归属 `ctx_slot=0, ctx_generation=0`，动态身份为 `op_seq ∈ {1117, 1118, 1119} ⊂ c0_vfmax_seqs[0]`（每 uop `active_elems=4`，共 20 有效 FP32 元素）。
- **新增 R1 真实流反例**：在 [negative.py](../out/coral_nexus/T013/at06-r2-iYUbGF/negative.py) 新增 `m19`（`fused_dual/swapped_falu_owner_on_overlap`：保持 `rvv_service.jsonl` 逐字节不变，仅将 ctx1 重叠 uop 的 `ctx_slot` 改为 0）与 `m20`（`fused_single/swapped_c0_c1_op_seq`：保持 `rvv_service.jsonl` 逐字节不变，仅互换一条 C0 与一条 C1 `vfmax.vv` 的 `op_seq`），以及 [test_rvv_at06.py](../hardware/coral_nexus/verification/checkers/test_rvv_at06.py) 单元测试反例，均被 `FAIL` 拒绝。

### R2（P1，接受并已修复）：服务流采样范围绑定 DUT 全窗并与退休账本 1-to-1 对齐

- **修复实现**：[rvv_at06_check.py](../hardware/coral_nexus/verification/checkers/rvv_at06_check.py) 的 `_read_falu_uop_stream` 与 `_bind_service_uops_to_retirements` 现强制纯 RVV 与融合用例共同满足：(1) `rvv_service.jsonl` 严格覆盖 `[1..posedge_count]`，且 `rvv_falu_uop.jsonl` 尾记录满足 `first_edge=1, last_edge=posedge_count`；(2) `rvv_service.jsonl` 的每拍每 unit `q`/`u` 与 `rvv_falu_uop.jsonl` 的 `issue`/`return` 逐拍 1-to-1 精确匹配；(3) 每条 `issue` 与 `return` 按 `(ctx_slot, ctx_generation, op_seq, rob_entry, uop_idx, uop_type)` 1-to-1 配对且满足 `issue_edge < return_edge <= retire_edge`；(4) 与 `retirements.jsonl` 中每条退休的 FALU 指令 1-to-1 绑定，`uop_idx` 连续、`last_uop` 完备、`uop_type` 与指令解码形式精确一致。
- **测试与真实流反例**：[test_rvv_at06.py](../hardware/coral_nexus/verification/checkers/test_rvv_at06.py) 的合成正例已改为完整 30 拍匹配流（`edge 1..30 == posedge_count`），并新增「带合法结束记录的截短流（10 < 30）」与「等长但 `uop_type` 错配流」两个主机反例；真实流 [negative.py](../out/coral_nexus/T013/at06-r2-iYUbGF/negative.py) 新增 `m21`（`pure_dual_stream/truncated_valid_trailer_service`，`[1..21142]` vs DUT `[1..21957]` -> `INCOMPLETE`）与 `m22`（`pure_dual_stream/full_length_mismatched_uop_type`，`vfadd.vv` 改为 `FALU_CMP` -> `FAIL`），均被拒绝。

### R3（P1，接受并已修复）：消除吞吐口径歧义，分别标明元素来源与三类时间窗

- **修复实现**：`cn_at06_pure_report/v2` 与 `cn_at06_fused_report/v2` 删除了易误解字段 `effective_elements_per_active_falu_edge`，改为显式分列：
  - `falu_effective_elements`（来源标注为 `hardware_uop_active_byte_mask_verified_against_oracle`：由硬件 `rvv_falu_uop.jsonl` 逐 uop `active_byte_mask` 实测累加并与 oracle 交叉核对）；
  - `output_effective_elements`（纯 RVV 来自 `committed_frame_store_byte_enables_verified_against_oracle`，融合来自 `verified_final_y_bf16_elements`）；
  - `service_window_edges`（连续服务窗口 `[first_o..last_u]`，含空拍 `falu_idle_edges`）、`falu_issue_edges`（实际有发射拍数，不作吞吐分母）以及 `observation_window_edges`（`[first_edge..posedge_count]`，明确附注 `cosim DUT observation window [first_edge..posedge_count]; not L2-visible end-to-end latency`）。
- **代表性口径对照（[receipt.json](../out/coral_nexus/T013/at06-r2-iYUbGF/receipt.json)，`facts_only`）**：

| 用例                   | 实测有效运算元素 | 实测有效输出元素 | 连续服务窗（拍） | 实际发射拍 / 空拍 | 完整观测窗（拍） | 运算元素 / 服务窗拍 | 输出元素 / 服务窗拍 | 运算元素 / 观测窗拍 |
| ---------------------- | ---------------: | ---------------: | ---------------: | ----------------: | ---------------: | ------------------: | ------------------: | ------------------: |
| `pure_single_stream`   |              768 |              384 |             1849 |        120 / 1729 |            19946 |            0.415360 |            0.207680 |            0.038504 |
| `pure_dual_stream`     |             1536 |              768 |             3569 |        236 / 3333 |            21957 |            0.430373 |            0.215186 |            0.069955 |
| `pure_dual_mixed_tail` |              778 |              394 |            16964 |       122 / 16842 |            19970 |            0.045862 |            0.023226 |            0.038958 |
| `fused_single`         |             1536 |              512 |            14898 |       320 / 14578 |            23251 |            0.103101 |            0.034367 |            0.066062 |
| `fused_dual`           |             3072 |             1024 |            15800 |       647 / 15153 |            25343 |            0.194430 |            0.064810 |            0.121217 |
| `fused_drain_base`     |             3072 |             1024 |            19692 |       644 / 19048 |            28117 |            0.156002 |            0.052001 |            0.109258 |
| `fused_drain_hold`     |             3072 |             1024 |            19694 |       645 / 19049 |            28119 |            0.155987 |            0.051996 |            0.109250 |

### R4（P1，接受并已修复；附 oneTile 硬件边界说明）：双 Context 同时在途访存证明与串行负例

- **修复实现**：
  - [tb_rvv_at06.sv](../hardware/coral_nexus/rtl/vme/unit/tb_rvv_at06.sv) Subtest B 改为连续发射 ctx0 与 ctx1 的掩码 `vse32.v`、在 `RvvCore` 同时保持两侧 4 个 `rvv2lsu` beat 在途、通过 `c031_dual_word_write` 同步驱动真实 C031 `lsu_mslot` 双通道写入（验证 `lsu_outstanding[0] > 0 && lsu_outstanding[1] > 0`）、并跨 owner 交错回传 `lsu2rvv` 完成事件。
  - **实测在途见证（[at06_unit.json](../out/coral_nexus/T013/at06-r2-iYUbGF/unit/evidence/at06_unit.json)）**：`lsu_both_inflight_cycles = 21`（C031 `lsu_mslot` 两侧同时在途 21 拍）、`rvv_both_inflight_cycles = 50`（`RvvCore` 两侧同时在途 50 拍）；逐 owner 接受/完成区间严格重叠：
    - `ctx0` beat 0：`addr=0x00001100`, `byte_mask=0x0f0f`, `[894..944]`；beat 1：`addr=0x00001110`, `byte_mask=0x000f`, `[896..946]`；
    - `ctx1` beat 0：`addr=0x00002100`, `byte_mask=0x00ff`, `[895..943]`；beat 1：`addr=0x00002110`, `byte_mask=0x00ff`, `[897..945]`；
    - 两侧掩码外哨兵字节均未改写，`frm`（RTZ `0x3f800000` vs RUP `0x3f800001`）与 `fflags`（`0x05` vs `0x03`）保持隔离。
  - **严格串行负例**：新增 `+AT06_SERIAL_MEM` 运行模式（产出完全相同的 L1 输出与 `fflags`，但两侧访存严格串行），[test_w3_rvv_at06.py](../hardware/coral_nexus/verification/unit/w3/test_w3_rvv_at06.py) 的 `test_serial_memory_negative_rejected` 确认其被 `AT06_ASSERT CONCURRENT_MEM` 拒绝（`rc=1`，日志摘要 `576b6c8162d5d8802d5d325f9c4ceef4753d23399e51adcfd0b73eeb6c87b5d4`）；W3 单元套 9/9 通过（含全部 6 个 RTL 变异）。
- **关于 oneTile 顶层访存并发的架构边界说明（Comment）**：在当前 oneTile 集成顶层（`coral_tile_scalar_top.sv`）中，Core 向量 DBus 桥接端口（`vec_dbus_bridge` / `LsuSuperSlot`）是单槽位跨 Context 复用的，因此在不修改 Core/LSU 架构的前提下，双 Context 向量 LSU **同时在途**（`lsu_outstanding[0]>0 && lsu_outstanding[1]>0` 与 `rvv_lsu_pending[0]>0 && rvv_lsu_pending[1]>0`）由 W3 级真实 `RvvCore` + 真实 C031 `lsu_mslot` + C029 `l1_bank` 独立证明；oneTile 级则独立验证双 Context 并发执行、多 Context MFE + RVV 内存路由与 `rvv_frame_store` 逐字节使能隔离。两部分证据分列报告，不互相替代或拼接。

### 复判总结

- **复判结论**：在授权原版 RVV（`cu_c2_n2`，`rvv_service_variant: original`，`facts_only`）范围内，R1–R4 复验条件全部满足，AT-06 定向验收恢复为 **`PASS`（授权原版 RVV 事实观测）**；仍未实施 D 变体（`cu_c2_n3_rvv`）、未设性能阈值、未评估 E3，`T011` 与 `T013` 维持未勾选状态。
- **回归与归档核验**：`cn sources verify` 全过、`unit --suite contracts` 1805 passed（24 skipped）、`unit --suite w7` 656 passed、定向 JUnit 130 项（`unit.xml` 9 + `checks.xml` 121，含 `test_rvv_service_check.py` 与 `test_w3_c043.py`）0 失败 0 跳过；[22 项真实流变异](../out/coral_nexus/T013/at06-r2-iYUbGF/mutations.json)全杀；LeanHardware `cn_cu_drain_gate` 冷重放 `PROVED`；断网只读容器离线复判通过，13 项缺件（含 `rvv_falu_uop.jsonl`）逐一被拒，恢复后复判收据逐字节一致。
