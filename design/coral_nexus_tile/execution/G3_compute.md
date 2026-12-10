# G3 计算执行（C042..C054）

> 本页复用总入口 `execution_guide.md` 定义的 `H/V/C1/C2/P0/EVIDENCE/cn()` 约定；每个 `cn` 子命令在本卡验证节标注提供者（前置供给或本卡实现）。阶段范围：RVV/VME 多 Context 执行与区域 lease（C042..C046）、独立 bit oracle（C047，可先行）、全部真实计算 kernel 族（C048..C052）、数值/区域正负闭环与 CN-G3 门（C053/C054）。
>
> 全页统一口径：数值/声明/模式判据唯一来源是 C011/C012 供给、C020 联合封印的固定合同：numeric 主文 `H/verification/numerics/numeric_contract.md`、profile `H/protocol/w3_numeric_profile_v1.yaml`、decl ABI `H/protocol/w3_vme_decl_abi_v1.{md,json}`（hash 随 C020 `PROTOCOL_FREEZE.json` 记录）。本页不新造 KAT 位值、不造 CSR 位值（逻辑名经 C017 `csr_name_map.yaml`）；模块级 tb/unit 证据只算 unit 证据，不算 CS1 证据（CS1 证据=真实 Tile target cosim）。产物约定：每个 `cn` run 的 `--out` 目录产 run 级 `manifest.json`，多 run 汇总为 `cs1_manifest.json`（aggregate）；gate 类命令从自身 `out/inputs.json` 显式读前置路径+hash+检查类型（先生成/取 receipt 设置输入，不指向任意 manifest）。每卡的 `EVIDENCE` 由总入口按新 attempt 设置、卡内不覆写，验证块统一用 `: "${EVIDENCE:?按总入口设置本卡新attempt}"` 守卫；测试输入/期望向量落 `H/verification/`，运行报告一律进 `$EVIDENCE`、不进源码树。

<a id="c042"></a>

## C042 — RVV VRF、队列与 ROB 的 Context 化

- **任务**：W3-02
- **前置**：C041
- **建议 commit**：`feat(coral-rvv): context-ize RVV VRF/shared queues/ROB with owner tags (W3-02)`
- **输入/先读**：`../implementation/W3_RVV_VME_Plan.md` §6（W3-02 步骤与退出）、§3.1（上游共享状态证据：`rvv_backend_define.svh:89/113-117/134-138`、`rvv_backend.sv:1194-1309/411/466/512/800/1059-1083`）；`../implementation/W2_Context_UCE_Plan.md` §7（W2-03 头部预译码/分级资源 probe、`w2-to-w3-rvv-rob-owner` 划分要求）；C041 的 oneTile 标量闭环场景（`verification/unit/w2/scenarios/nativescalar_c2.yaml`；c1 变体 `nativescalar_c1.yaml` 同目录、config 分别 cs1_c2/cs1_c1）与 cosim/unit 入口；C011/C012 固定合同与封印 hash（随 C020 联合封印记录）。
- **修改边界**：H=`hardware/coral_nexus`：`patches/w3/0201-rvv-owner-context.patch`＋`patches/w3/series` 新条目（逐上游文件 `file:lines`+意图随条目注释）、`rtl/vme/percontext/{tb_vme_pcctx.sv,tb_driver.py}`、`rtl/vme/unit/{tb_rvv_rob_slice.sv,tb_rvv_owner_cancel.sv}`；运行报告落 `$EVIDENCE` 不进源码树；SRC=out 物化上游 `rvv_backend.sv`/`rvv_backend_dispatch.sv`/`rvv_backend_rob.sv`/`rvv_backend_vrf.sv`/`RvvFrontEnd.sv` 的 owner 分片补丁（最终提交 patch，不改 submodule）；V：无（只读）。
- **实现步骤**：
  1. producer：枚举 `rvv_backend.sv` 全部共享可变状态（multi_fifo/RS/VRF/ROB/retire 路径），逐条登记处置（复刻/分片/共享+owner 换绑/fail-stop 保留/删除）成 `patches/w3` series 条目清单；`ZVT_RS_t`/`PU2ROB_t`/`RVFEXP_t` 末尾加 `owner_id` 字段（Context 维度宽度取 C019 cs1_c2 冻结值）。
  2. VRF 按 Context 隔离，共享队列与 ROB entry 带完整 owner。定向 flush 只能移除发起者尚未接受的操作；已接受的流水/访存义务继续完成或隔离，不能清 FIFO 就抹掉在途。fflags delta 保存在所属 ROB，按 C027 有序退休合并。
  3. consumer：`tb_vme_pcctx.sv` 在同一 Verilator 实例双 Context 轮换注入 UOP 层，5 case 逐个给期望写事件序与 fflags 位图：(a) 同 rd 双写不互写；(b) flags 不合并；(c) 一 Context ROB 分片等待不阻塞另一 Context 发射（无 HOL）；(d) 单 Context 取消不清另一 Context 队列；(e) 定向 flush 只作用发起者。
  4. 负例：剥掉某一条 fifo 的 owner 标签重跑，(a)/(d) 必须 FAIL（先失败后通过，报告成对留证）；随后重跑 C041 标量闭环场景确认 RVV 改动不破坏标量路径。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn unit --suite w3 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 percontext+unit cases
  cn cosim --scenario "$H/verification/unit/w2/scenarios/nativescalar_c2.yaml" \
       --backend rtl --rtl-tile-mask 0x1 --config "$C2" --out "$EVIDENCE/cosim-regress"   # 场景=C041 供给（c1 变体 nativescalar_c1.yaml+cs1_c1）；cosim 入口=C040
  ```
- **通过/交接**：`$EVIDENCE` 内 pcctx 报告 5 case 位图全 PASS+owner 剥离负例 FAIL 成对留证；`patches/w3/0201` 条目被 C043/C044/C046 消费；W3-02 任务级 DONE 以 master 关闭表为准（需 C042+C043 全部 commit+端到端 acceptance C053），本卡单独不是 DONE。

### C042 交接：RVV VRF、队列与 ROB 的 Context 化（unit 级闭环）

- **已验收（限 unit + 标量回归）**：`patches/w3/series` 登记全部 `rvv_backend.sv` 共享可变状态处置表，`patches/w3/0201-rvv-owner-context.patch`（SHA-256 `fc8b3e575ce2569897d32ee75c47b3339fffa3cc822432d49c36f5b01b085a4b`，已注册至 `patches/series` 且 `cn sources verify` 单一 owner 通过）在 `RVFEXP_t`/`UOP_QUEUE_t`/`*_RS_t`/`LSU_MAP_INFO_t`/`PU2ROB_t`/`DP2ROB_t`/`ROB2DP_t`/`ROB2RT_t`/`RT2VRF_t`/`RT2RVS_t`/`ZVT_RS_t` 末尾追加 `owner_id`（宽度由 `CN_CONTEXT_COUNT` 参数化，C2=1 bit）并在全部 RS/PU/LSU_REMAP/ROB 写回路径携带每 Context `flush_gen`（默认 `CN_FLUSH_GEN_WIDTH=4`、支持编译宏缩宽覆盖验证回绕），实现按 Context 隔离的 `rvv_backend_vrf`、per-Context `CQ/LCQ/DE2/UQ` + `rvv_backend_rob` 分片（写回与 LSU trap 均按完整身份 `{owner_id, rob_entry, flush_gen}` 匹配，并维护精确每 Context/每 epoch 在途义务账本 `c_epoch_inflight` 与 `multi_fifo_owner.cleared_rob_count` 对账：当 `ctx_flush` 绕回至仍有在途义务的 epoch 时锁存 `c_epoch_reuse_blocked`，仅阻塞该发起 Context 复用该 epoch 直至旧义务排水归零，不影响对端 Context 发射）、`multi_fifo_owner` 共享 RS 定向 `clear_owner` 及 `rvv_backend_retire` 取消静默排水与精确 5-bit `fflags` 提取（未触碰任何数值算术通路）。
- **Direct unit + pcctx 6 case 正反例成对留证**（`cn unit --suite w3 --config cs1_c2.yaml --out out/coral_nexus/C042/attempt-004/unit`，6 passed，报告 `c042_w3/c042_w3_report.json` SHA-256 `1074401de6f866efa72e6cd23329ee695e6f40c6c122d435317a76b1dc80e35f`，物化树摘要 `fa21cb2c1eda79312014bed26de682fd69f42ebf84ff90ff78a0a695aba642b0`）：
  - 直接模块单测 `tb_rvv_rob_slice.sv`（分别在默认 `CN_FLUSH_GEN_WIDTH=4` 及缩宽 `-DCN_FLUSH_GEN_WIDTH=2` 下各跑 1 遍，覆盖 Test 3 单次 flush 槽位 0 立即复用+旧代写回拒绝、Test 4 强制 `2^CN_FLUSH_GEN_WIDTH` 次 flush 回绕静默守卫与对端无 HOL）、`tb_rvv_owner_cancel.sv` 均 PASS。
  - `tb_vme_pcctx.sv` 在同一 Verilator 实例双 Context（`CTX=2`，`ZVE32F_ON+ZVT_ON+ARBITER_ON+DISPATCH3`）于默认宽度（`CN_FLUSH_GEN_WIDTH=4`）及缩宽回绕配置（`-DCN_FLUSH_GEN_WIDTH=2`，4 次 flush 强制回绕）均 6 项全 PASS：(a) 同 `v2` 轮换双写 `ctx0=0x11110006`、`ctx1=0x2222000d`（各 2 次 VRF 写事件，无串写）；(b) `fflags` 位图 `ctx0=0x10(NV)`、`ctx1=0x03(UF|NX)` 互不合并；(c) `ctx0` 填满 16 条 ROB 分片阻塞于 LSU load 时 `ctx1` 先行退休 4 条写回并读回 `0x33330035`，释放后 `ctx0` 16 条 load 正常排水（无 HOL）；(d) `ctx_cancel[0]` 后 `ctx0` 零写回/零 flags 且保留 `v5=0xaaaa0001`，`ctx1` 完整提交 `v5=0xbbbb0099` 与 `fflags=0x03`；(e) `ctx_flush[0]` 期间保持已接受的 `vdivu.vx` 在 `u_div` 在途并立即在同一 ROB 槽位 0 分配替换 `vle32.v`（扣住外部 LSU 响应）：实测旧除法在扣押窗口内真实完成且命中槽位 0（`saw_stale_div_wb=true`）但被 `flush_gen` 完整身份匹配拒绝（`ctx0_wr_before_lsu_release=0`），`ctx1` 保序完成 `v6=0xdddd0077`，随后释放替换 `vle32.v` 自身完成并读回 `0xcccc0042`；(f) CTX-06 强制 epoch 回绕静默守卫：将 `ctx0` 的 `vle32.v` 扣留在 `u_lsu_map_info`（槽位 0）并连续施加 `2^CN_FLUSH_GEN_WIDTH` 次定向 flush（缩宽实测 `width=2, flushes=4`；默认 `width=4, flushes=16`）迫使 `c_flush_gen` 精确回绕至旧代，期间对端 `ctx1` 照常完成 `0x66660011`（`ctx1_completed_while_blocked=true`），首笔投毒响应 `0xbad09999` 静默丢弃且解除阻塞（`ctx0_wr_after_stale_lsu=0`），随后替换 `vle32.v` 分配槽位 0 并凭自身响应退休 `0x55550099`。C1（`CTX=1`）sanity 同步 PASS。
  - 成对负例与正交消融证明：(1) `patches/w3/mutants/0201-strip-fifo-owner.patch`（SHA-256 `780ceec8394b73e02dd7127b3f3453c9cc756d13f9ffdc9ee0f10bcdabd42a3d`，剥离 `u_alu_rs` 的 `owner_id`）在同一 harness 重跑：`a_same_rd_dual_write`（`wr_ctx1=0`）与 `d_single_ctx_cancel`（以及 `b`/`c`/`e`）全部 FAIL；(2) 剥离 `flush_gen` 写回匹配（`out/coral_nexus/C042/attempt-004/ablations/pcctx_abl_no_gen_match_w2_c2.json`，SHA-256 `2c74874cb8cea9258f854e4394665c06bb7cae3241269baaaec01789a6437db`）：全 `RvvCore` Case (e) 立即 FAIL RED（旧 `vdivu` 碰撞复用槽位 0 写入 `0x28f59999`，`ctx0_wr_before_lsu_release=1`）且 `tb_rvv_rob_slice` Test 3 FAIL；(3) 剥离 `c_epoch_reuse_blocked` 回绕静默守卫（`out/coral_nexus/C042/attempt-004/ablations/pcctx_abl_no_quiesce_w2_c2.json`，SHA-256 `f58920ebf962eb0cd2175ee0cf8e6fbcbcb368083bde845aeb26dadbf5eda166`）：缩宽 `-DCN_FLUSH_GEN_WIDTH=2` 全 `RvvCore` Case (f) 立即 FAIL RED（`CTX-06 WRAP BUG: stale load hijacked rolled-over slot 0! wr_after_stale=1 rd0=0xbad09999`）且 `tb_rvv_rob_slice` Test 4 FAIL。
- **C041 标量闭环回归 PASS（C1 + C2 双目标从最终物化树独立离线重建）**：基于含 W3-02 补丁的同一最终物化树（manifest SHA-256 `204395b56d84a2ec11f1c8f5b5b88cb4506076fefca83be4fc977c213224a731`）分别离线重建 `cs1_c2`（`out/coral_nexus/C042/attempt-004/build_c2/libcn_cosim.so`，SHA-256 `9acea779e54767a433e8e71ed5c760f406ef3fcb6b67eae6efb631292c0d6702`）与 `cs1_c1`（`out/coral_nexus/C042/attempt-004/build_c1/libcn_cosim.so`，SHA-256 `e55ea4cb8f5ebb0b238407fca40894cf2042a5cb926b1fc59ab3ede5a8a92d1a`），并分别重跑完整标量闭环：`nativescalar_c2.yaml`（`attempt-004/cosim-regress`，12/12 PASS，`report.json` SHA-256 `b9b564118c10c338d9050067eeac0afc7339ccc727bb740d483df37bf10d1a0c`）与 `nativescalar_c1.yaml`（`attempt-004/cosim-regress-c1`，7/7 PASS，`report.json` SHA-256 `4f41d412ddfbe9b8f4646625807069d103a34088fc978d195df80ab9e7d1f5f4`），均 `failed=[], blocked=[]`。本卡属 unit + 标量回归证据，不声明 CS1 RVV/VME 数值执行完成；W3-02 任务级关闭以 C043 及 C053 验收为准。

<a id="c043"></a>

## C043 — RVV 配置、flags、访存与 owner 取消

- **任务**：W3-02
- **前置**：C042
- **建议 commit**：`feat(coral-rvv): per-context vtype/mtype/frm settlement, fflags ledgers, LSU owner path and cancel (W3-02)`
- **输入/先读**：`../implementation/W3_RVV_VME_Plan.md` §6、§3.1（`RvvFrontEnd.sv:198-345` vset*/mset* 结算与 kmax 钳位、`:173` frm 采样、`Csr.scala:843-856` frmBypass、`Decode.scala:976-993` CSR 串行化）、§17（frm 非法集 {5,6,7}）；G2 页 C031（多 Context LSU 在途/完成）、C028（发射）；C017 `csr_name_map.yaml`（逻辑名 `cn_vdecl` 等，地址不手写）。
- **修改边界**：H：`patches/w3/0202-rvv-cfg-flags-lsu-cancel.patch`＋series 条目、`rtl/vme/unit/{tb_rvv_cfg_flags.sv,tb_rvv_lsu_owner.sv,tb_rvv_owner_cancel.sv}`；运行报告落 `$EVIDENCE`；SRC：`RvvFrontEnd.sv`（结算点 per-Context 配置态+字段界挂点）、`rvv_backend.sv`（flags 账本、LSU 端口 owner 标签）、`rvv_backend_retire.sv`（fcsr 按 Context 回写）；V：无。
- **实现步骤**：
  1. per-Context vtype/mtype/vl/frm 结算状态（结算点按 Context 寻址；frm 每指令前端装配拍采样，不随在途 CSR 写抖动）；字段上下界与 vill 规则挂点就位——"按当前驻留 kernel 封印表校验"在 C045 接上，本卡落状态容器与静态界；运行期结算点拒绝 `frm∈{5,6,7}`（FRDYN=7 的构建期/Loader 静态拒在 C037/C038 侧）。
  2. flags：RVV FP 指令实际产生的 flags 全集（NV/OF/UF/NX/DZ 等、按指令）经 C027 ordered-ROB retire 有序合并进该 Context 账本，不是前端直接 fcsr 累积；不施加 VME 的 OF/NV-only 限制（后者只限 VME 出口、在 C046）；FCSR 写按 owner 归属。
  3. 访存：RVV `vle/vse`（含掩码）与 Zvt `vtle/vtse` 发射挂 C031 LSU，携带 owner/txn 标签；完成按 owner 归属、背压不跨 Context 顶替 credit。
  4. cancel：取消只打标记——**不得同拍清已接受 in-flight/外写**：已发 LSU 事务继续真实返回或按合同隔离，结清后才释放 credit/槽位；本 Context 队列只清未接受项；其他 Context 继续执行直到真实 Group fail-stop（C034 合同），不伪造局部恢复；`ctx_generation` 同拍失效旧代记录、不跨代保活；负例=同拍清在途变体（在途丢失/credit 泄漏断言 FAIL）与去 LSU 完成 owner 标签变体（归属错误 FAIL）。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn unit --suite w3 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 cfg/flags/lsu/cancel cases
  ```
- **通过/交接**：cfg/flags/LSU/cancel 4 组 tb 全 PASS+负例对；消费者 C044（E1 gate 用 mode_snapshot）、C046（VME flags 出口）、C049（RVV kernel 执行路径）；W3-02 的 commit 在本卡收齐，任务级 DONE 以 master 关闭表为准。

### C043 交接：RVV 配置、flags、访存与 owner 取消（unit 级闭环）

- **已验收（限 unit + 标量回归）**：`patches/w3/0202-rvv-cfg-flags-lsu-cancel.patch`（SHA-256 `3647ca3732777a4b78b5cbe4b67c1a744415ce336e3af009c711b93995637316`，已注册至 `patches/series` 与 `patches/w3/series`，`cn sources verify` 21/21 补丁单 owner 校验通过）落地 W3-02 后半全部硬件机制：
  1. **per-Context 配置结算与运行期静态界**（`RvvFrontEnd.sv`）：per-Context `vtype`/`mtype`/`vl`/`frm` 结算态与 per-Context trap 隔离（不再全局串扰对端）；接受拍采样 `frm_q[i]` 锁定指令舍入模式、对后续 live CSR 写免疫；运行期结算点对 vector/VME FP 指令拒绝 `frm∈{5,6,7}`（`trap_reason_o=4`）并拒绝已禁用 INT8 张量模式（`mtwiden==2'd3`，`trap_reason_o=5`）；导出 `ctx_config_state_o[CONTEXT_COUNT]` 供 C044 E1 gate 读取 `mode_snapshot`，导出 `mode_check_{valid,state,ctx}_o` 与输入 `mode_policy_reject_i`（`trap_reason_o=6`）供 C045 接封印表校验。
  2. **ordered-ROB 全集 flags 账本与按 owner 归属 FCSR 写**（`rvv_backend.sv`、`rvv_backend_retire.sv`）：新增 `cn_flags_owner_o` 与 `rt2vcsr_owner_o`，per-Context `cn_ctx_fflags_o`/`cn_ctx_vxsat_o` 账本仅在 C027 ordered-ROB 退休拍按程序序合并全部 5 位 IEEE 异常（NV/DZ/OF/UF/NX，不施加 VME OF/NV-only 限制），且软件 `ctx_fcsr_wr_*` 严格按 owner 写各自账本。
  3. **owner/txn/generation 追踪的 RVV + Zvt 访存路径**（`rvv_backend.svh`、`rvv_backend_dispatch.sv`、`rvv_backend_lsu_remap.sv`、`rvv_backend.sv`、`Zvt/{zvt_ctrl,zvt}.sv`、`RvvCore.sv`）：`u_lsu_rs` 分片为 per-Context 队列并以 `uop_lsu_ctx_ready_i` 做非 HOL 轮转发射（一 Context 背压不顶替对端 credit）；`UOP_RVV2LSU_t`/`UOP_LSU2RVV_t` 与 `UOP_VME2LSU_t`/`UOP_LSU2VME_t` 均携带 `{owner_id, rob_tag, rob_entry, flush_gen, ctx_generation, isolated}`；`rvv_backend_lsu_remap` 改为 per-Context 关联追踪表，支持按完整身份乱序完成归属与未匹配完成告警（`lsu_unmatched_rsp_o`）；`zvt_ctrl` 校验 `uop_lsu2vme` 的 owner/generation 并对错归属响应触发 `vme_lsu_owner_err_o`（数值 FP lane 未触碰）。
  4. **非破坏性 cancel 排水与同拍 `ctx_generation` 失效**（`rvv_backend_lsu_remap.sv`、`rvv_backend.sv`）：`ctx_cancel_i[c]` 仅标记未发射/ROB 条目并在 `u_lsu_rs` 本地排水未发射项，**绝不同拍清除已接受发出的在途 LSU 事务**，待真实 C031 LSU 返回 `COMPLETED`/`ISOLATED` 后再释放 slot/credit；对端 Context 在真实 Group fail-stop 前继续执行并完成提交；`ctx_gen_i[c]` 递增同拍组合失效旧代在途槽位（`lsu_inflight_cnt_o[c]==0`）并丢弃迟到旧代响应（`lsu_stale_gen_drop_o[c]`）。
- **4 组 Verilator unit tb 全 PASS + 双成对负例证明**（`cn unit --suite w3 --config cs1_c2.yaml --out out/coral_nexus/C043/attempt-003/unit`，13 passed = C042 6 项 + C043 7 项，报告 `c043_w3/c043_summary.json` SHA-256 `aab4d77361d8cb675bcea7ea48ff26d4c6ee96d4bf667e7aaad8c3094deb88b6`，物化树摘要 `83b81f12bb35c9cb720fd7e6ae40d0b3ece9e49bce9a3523c82aa29a21c385a4`）：
  - **Group 1 (`cfg`) & Group 2 (`flags`)**（`tb_rvv_cfg_flags.sv`，C2 与 C1 双配置 PASS）：`1a_cfg_settle`、`1b_frm_snap`（`rtz=0x3f800000`, `rup=0x3f800001`）、`1c_frm_illegal`（`frm∈{5,6,7}` 3/3 trap）、`1d_mode_hooks`（`ctx_config_state_o`、INT8 拒、`mode_policy_reject_i` 拒）；`2a_all5_flags`（`ctx0=0x1d(NV|DZ|OF|NX)`、`ctx1=0x03(UF|NX)`）、`2b_ordered_rob`（慢指令在途期间 `mid_ledger=0`，退休后按序 `first_fflags=0x08`→`second_fflags=0x03`）、`2c_fcsr_owner`（清 `ctx0` 后 `ctx0=0x00`、`ctx1=0x10` 不变）。
  - **Group 3 (`lsu`)**（`tb_rvv_lsu_owner.sv`，接真实 C031 `lsu_mslot` + 真实 C029 `l1_bank`）：`3a_rvv_masked`（含 `v0` 掩码 `vle32/vse32` 双 Context 精确字节读回）、`3b_bp_ooo`（`ctx0` 背压扣押时 `ctx1` 率先完成且 `unmatched_rsp=0`）、`3c_vme_lsu`（`vtle/vtse` 双 Context 完整读回与错 owner 注入 `foreign_owner_errs=1`）；C031 守恒实测 `inv_err=false`、`out0=out1=0`、`acc0=term0=30`、`acc1=term1=28`。
  - **Group 4 (`cancel`)**（`tb_rvv_owner_cancel.sv` `-DC043_FULL_CANCEL`，接真实 C031 `lsu_mslot` + `l1_bank`）：`4a_cancel_inflight`（cancel 同拍后 `inflight_after_cancel=1`、`c031_out_after_cancel=4`、对端 `ctx1` 在 `ctx0` 排水前先完成并得 `0x22220010`、`ctx0` 排水后 `unmatched_rsp=0` 且 `v4=0xaaaa0001` 零泄漏）、`4b_ctx_gen_inval`（`ctx_gen` 1→2 同拍 `inflight_same_beat=0`、`stale_drops=1`、gen-2 正常加载 `0x22227777`）。
  - **双成对负例（先红后绿）**：(1) `patches/w3/mutants/0202-cancel-clear-inflight.patch`（SHA-256 `9b3d7613e5038fdfde8ee265592d17a218fcc804b28b916a0655cbb4ecf82dba`，cancel 同拍清已发出在途槽位）在 `tb_rvv_owner_cancel` 触发 `4a_cancel_inflight` FAIL（`inflight_after_cancel=0`, `unmatched_rsp=1`, `ctx0_v4=0x00000000`, exit 1）；(2) `patches/w3/mutants/0202-strip-lsu-rsp-owner.patch`（SHA-256 `33b690f0159ed7f4742814b637240012f4481082f8c6b326412a33bae392c457`，剥离 LSU/VME 完成 `owner_id`）在 `tb_rvv_lsu_owner` 触发 `3a`/`3b`/`3c` 全部 FAIL（`unmatched_rsp=4`, `foreign_owner_errs=0`, `ctx1_vtse=0x0`, exit 1）。
- **C041 标量闭环回归 PASS（C1 + C2 双目标独立离线重建）**：基于含 `0202` 补丁的同一最终物化树（manifest SHA-256 `83b81f12bb35c9cb720fd7e6ae40d0b3ece9e49bce9a3523c82aa29a21c385a4`）离线重建 `cs1_c2`（`out/coral_nexus/C043/attempt-003/build_c2/libcn_cosim.so`，SHA-256 `9acea779e54767a433e8e71ed5c760f406ef3fcb6b67eae6efb631292c0d6702`）与 `cs1_c1`（`out/coral_nexus/C043/attempt-003/build_c1/libcn_cosim.so`，SHA-256 `e55ea4cb8f5ebb0b238407fca40894cf2042a5cb926b1fc59ab3ede5a8a92d1a`），并重跑完整标量闭环：`nativescalar_c2.yaml`（`attempt-003/cosim-regress`，12/12 PASS，`report.json` SHA-256 `374136db1cf0bee0097c70e1dca60ae115e6ba497343d560b8c7ce678c0a2a6d`）与 `nativescalar_c1.yaml`（`attempt-003/cosim-regress-c1`，7/7 PASS，`report.json` SHA-256 `e92eda39072d79a6dd3a54f250f9782fc66410bf8bdae71f99b65c094f7d00a2`），零回归；W3-02 两卡代码与单测均已收齐，任务级 DONE 仍待端到端验收（C053）。

### C043 oneTile 补验：双 Context `matmul_kblock`

旧 C049 库上，ctx0 单跑退休 408 条；同一镜像固定在 ctx1 时，超时前仅退休 19 条，未产出 HBM 结果。原 C043 unit 直接给 RVV core 驱动带身份的响应，未覆盖真实 Chisel `LsuSuperSlot` 到 `RvvCoreWrapper` 的回包接线。无掩码 load 不一定有取 VRF 数据的请求；其返回身份必须来自 LSU 接受该指令时保存的 `OwnerTag`，不能从返回当拍的 DBus owner、目标寄存器或 ctx0 的 FIFO 推测。

原生 C2 按 Context 采集已完成的 flags 窗口，每个结果仍用原 `CN_REC_VME_RESULT` 布局。直接搬运的 binding 保留至其 owner 退休，表容量按 `CONTEXT_COUNT × LC_DESC_SLOTS` 配置。只修回包而保持四项 binding 时，两个三视图 matmul 能各自算对，但 ctx1 直到 ctx0 退休后才能进入 Core；该版本未通过并发检查。

`matmul_dual_onetile.yaml` 的三个模式各自冷启动。双跑使用同一份封印的 slot A 镜像、两组不同输入及不重叠的输出，分别对拍 C047 oracle。`attempt-004/build-002` 上，ctx0/ctx1 各退休 408 条（含 16 次 VTFMM）、各输出 512 B；RVV flags 分别为 `NX` 和 `0`，VME flags 均为 `0`。两者退休窗口分别为 DUT 上升沿 `1690–3219`、`1710–4740`；单 VME lease 仍是独占的，并非两条矩阵指令同时占用阵列。

```bash
H=hardware/coral_nexus
E=out/coral_nexus/C043/attempt-004
"$H/scripts/cn.sh" cosim --scenario "$H/verification/scenarios/matmul_dual_onetile.yaml" \
  --config "$H/configs/cs1_c2.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --library "$E/build-002/libcn_cosim.so" --out "$E/replay-new"
```

使用新的空输出目录。原始输出、归属到各自 Task 的快照和退休流见 `attempt-004/acceptance/{ctx0,ctx1,dual}/`。这是 C053 竞争场景的一项输入，不代替取消、故障或整个 G3 gate 验收。
同一库上 C048 VME 八例、C049 RVV 十二例和原生标量 C2 十二例全部通过。`attempt-004/C043-onetile-dual-matmul.tar.gz` 保留本次三模式的模型、封印包及原始观测；解包后重算的 `receipt-final.json` 与原件逐字节相同。

覆盖边界：该场景证明两个原生矩阵 Task 的生命周期和退休窗口均重叠，不证明任意两个 RVV store 同时向 LSU 送数据时的请求侧顺序。`LsuSuperSlot.vectorData.ready` 根据 `W_DATA` 和操作类型选择输入，不能用本次返回侧 `OwnerTag` 验收代替请求侧的多 owner 仲裁验证。

<a id="c044"></a>

## C044 — E1 头部 lease 请求与 E2 一次消费

- **任务**：W3-03
- **前置**：C043
- **建议 commit**：`feat(coral-vme): region lease FSM with E1 pre-queue park and E2 accepted-consume (W3-03)`
- **输入/先读**：`../implementation/W3_RVV_VME_Plan.md` §7（W3-03）、§16（E1/E2 两事件定义与 U1..U6）、附录 B.4（A1..A7）；C012 供给、C020 封印的 `H/protocol/w3_vme_decl_abi_v1.{md,json}`（位域与 fault 清单）；G2 页 C033（region_done 事件记录）、C034（可靠终态/取消）；`../implementation/W2_Context_UCE_Plan.md` §7（W2-03 头部停靠/资源 probe、region START 停在头部语义）。
- **修改边界**：H：`rtl/vme/vme_region_lease.sv`（新）、`rtl/vme/unit/{tb_vme_region_lease.sv,tb_driver.py}`、`H/verification/unit/w3/tb_region_expectations.md`（期望位图=测试输入）、`patches/w3/0301-vme-region-lease.patch`＋series 条目（W2 dispatch gate 请求线与 RvvFrontEnd accepted 消费线——本卡是集成 owner，两侧 callers 一次迁移完）；V：无。
- **实现步骤**：
  1. waiter 记录 `(ctx_id,region_id,requested_at_tick,head_inst_seq,mode_snapshot,generation)`：每 Context 至多 1 条、不可共享、不占共享执行队列；W3 是唯一 waiter writer；无 grant 不入队。实例表 busy/owner/region/last_grant 为 N 维接口+N=1 实现（位宽按 cn_protocol ABI，不自行指定硅位宽）。
  2. E1 请求/停靠：declared-target 指令到达该 Context 发射头且 valid、**进入共享 RVV 队列之前**，dispatch gate 向 lease 发 START——有空闲实例当拍授予并放行；无空闲当拍登记 waiter 并回 parked，指令停头部不进共享队列（MAT-12/20）。**waiter 登记不以 accepted 为前提**：先入队再 park=HOL、gate 后等 accepted=livelock，两种实现都被冻结合同排除，tb 必须各有检出用例。只读 predecode 可在 E1 读 pending，但不可消费。
  3. E2 消费：授予放行后，该指令被 RvvFrontEnd accepted（`inst_ready_o&&inst_valid_i` 进 `valid_inst_q` 那拍）原子消费 pending，唯一消费点；stall 保持 ARMED、不早绑不重绑（U1..U4）。
  4. 公平与唤醒：等待者授予严格按到达序 old-FIFO（不饥饿、不重排），多实例时空闲实例选择按实例固定轮转 RR（N=1 退化），同周期先释放后授予、不重复授予；成功链在可靠 region_done 后事件驱动唤醒 W2 头部，不逐 tick 轮询（U6；W6 侧 ack=终态记录可靠入队保留，不等软件消费）；owner 只在可靠 region_done 后改绑（MAT-12；失败链释放见步骤 5）。
  5. parked 取消移除 waiter；普通 redirect 与 Task 取消/故障分开，后者不恢复执行。grant 后取消停止新操作，保留旧 owner/generation 的排空记录，真实完成或隔离后发布唯一失败终态，不发布成功 region_done；尚未 accepted 也必须释放已取得的 grant。Context 及实例资源在全部义务闭合前不可复用，不以清 generation 代替结算。
  6. 12 组注入（正常/竞争/冲突 × grant/park/wake/state_free 序列，含取消/故障组），期望 waiter 位图与终态位图（成功=region_done、失败=FAILED）逐格比对（`H/verification/unit/w3/tb_region_expectations.md`，仅 N=1 适用者显式标注）。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn unit --suite w3 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 region lease cases
  ```
- **通过/交接**：12/12 注入过+负例对（"accepted 后才登记 waiter"变体在竞争用例 FAIL；"grant 后 cancel 不经失败终态结算直接释放"变体实例泄漏断言 FAIL；"取消路径误发布成功 region_done"变体终态断言 FAIL）；A7 计数器（grant/park/wake/state_free/终态）出口供 C054 PMU；消费者 C045/C046/C053（T-28/T-62/T-68）。

### C044 交接：E1 头部 lease 请求与 E2 一次消费（unit 级闭环）

- **已验收（限 unit + W2 Chisel + C2 标量回归）**：新增 `H/rtl/vme/vme_region_lease.sv`（SHA-256 `a92e93a78ee73de517cbebe498f8c45765e117ad9068179ded130ec2243570b2`）与集成补丁 `patches/w3/0301-vme-region-lease.patch`（SHA-256 `fda1404859180efb4a6f424046e5d015f3de739ccc7e8cb29a55bf55db49340a`，已注册至 `patches/series` 与 `patches/w3/series`，`cn sources verify` 22/22 补丁单 owner 校验通过），一次迁移完成 W2/W3 两侧 callers：
  1. **E1 头部预入队请求/停靠（`Scheduler.scala`、`UopTag.scala`、`SCore.scala`、`vme_region_lease.sv`）**：`Option.when(p.enableVme)` 导出 `vmeE1ReqValid`/`vmeE1HeadOpSeq`/`vmeE1Redirect` 并接入 `vmeE1Allow`/`vmeE1RegionParked`（纯标量 `enableVme=false` 构建 IO 零变化）；目标指令位于发射头且 valid、进入共享 RVV 队列之前向 `vme_region_lease` 请求，只读检视 `pending_q[c]`（永不消费）；有空闲实例当拍授予放行（`PHASE_GRANTED`），无空闲实例当拍登记该 Context 唯一 waiter 记录 `(ctx_id,region_id,requested_at_tick,head_inst_seq,mode_snapshot,generation)`（`requires_accepted=false`，不占共享 RVV 队列、无 HOL）并返回停靠。
  2. **E2 `RvvFrontEnd` 接受拍唯一原子消费（`RvvFrontEnd.sv`、`RvvCore.sv`、`RvvCore.scala`、`RvvInterface.scala`）**：在 `RvvFrontEnd` `inst_accepted` 拍精确导出 `e2_accept_{valid,ctx,is_tile,rob_tag}_o` 与停靠误入监测 `e2_parked_accept_err_o`，`vme_region_lease` 仅在 E2 原子消费 `pending_q[c]`（U1/U2/U4 成立，stall 保持 ARMED 且幂等重呈不重授）。
  3. **公平唤醒、有序释放与分离清理链（`vme_region_lease.sv`）**：等待者严格按到达序 old-FIFO 唤醒，实例表（`busy/owner/owner_gen/region_id/last_grant_tick`）按 N 维接口实现并固定 RR 选择空闲实例（D-29 下验证交付配置为 `N=1`）；同周期先释放后授予（`wake_coalesce` 零重复授予）；`state_free` 仅回收状态不释实例不唤醒，仅在真实 W6 `event_table`（`EV_KIND_REGION_DONE`）可靠入队 ack 后释放实例并事件驱动单拍唤醒（U6）；普通 redirect 清 pending/移 waiter/结算未接受 grant 回 IDLE，而 Task cancel/fault 永不恢复、永不发布成功 `region_done`，保持旧 `{owner,gen,region_id,inst}` 排空直至在途操作全结算且 W6 可靠确认唯一失败终态（`EV_ERROR`），拒绝以提前 `advance_gen` 绕过结算；导出 10 项 A7 PMU 饱和计数器供 C054 消费。
- **12 组必测注入 + 期望位图逐格核对 + N=2 接口 sanity + 4 组配对负例全 PASS**（`cn unit --suite w3 --config cs1_c2.yaml --out out/coral_nexus/C044/attempt-001/unit`，**20 passed** = C042 6 + C043 7 + C044 7；期望矩阵 `H/verification/unit/w3/tb_region_expectations.md` SHA-256 `2f41a7b3d40b27a0f9952c4ea1b1a2b73aac42eb1eb8c02e381f4a51aca2f308`；汇总 `attempt-001/unit/pytest/c044_w30/c044_summary.json` SHA-256 `987827227c43e3aa7ad3fd5acbfb524cec988f2826d61257da9869b08e61cb82`，物化工作树摘要 `527caf6348fb7f8b086eb11c36e8ab6bef39aabc4dfe18ef200d4b9785077dec`）：
  - **真实联合仿真**：`tb_vme_region_lease.sv` 同时实例化真实 post-0301 `RvvCore`（`ZVT_ON`、`ctx_config_state_o` 供给 `mode_snapshot`、`e2_accept_*` 直连 E2 消费线）、真实 C033 `event_table` 与 `vme_region_lease.sv`；12/12 必测用例（`01`–`12`）逐格匹配 `tb_region_expectations.md`（`expectation_errors=[]`，`N=1_only` 用例已显式标注），另含 Case `13_iface_n2_rr_free_instance`（显式标注 `N>1_iface_only`，不宣称 N>1 硅级闭环）。
  - **4 组成对负例（先红后绿，均 `sim_exit_code=1`）**：(1) `patches/w3/mutants/0301-waiter-on-accepted.patch`（SHA-256 `235dc4cbdb809f384904e96c6edd5cb957d11232815cb85e539309b9e0a1fa34`，accepted 后才登记 waiter）在竞争用例 `03`/`04`/`05`/`06`/`09`/`10`/`11`/`12`/`13` FAIL（`03` `waiter_bitmap_peak=00` 活锁）；(2) `patches/w3/mutants/0301-cancel-direct-release.patch`（SHA-256 `93506102982a9ed607871d3676556ea4b6bd16b5f71372f284accbcb97a15b27`，grant/active 后 cancel 不经排空与失败终态直接释实例）在 `07`/`08`/`11`/`12` FAIL（`drain_held_before_ack=false`、`held_while_inflight=false`）；(3) `patches/w3/mutants/0301-cancel-publishes-region-done.patch`（SHA-256 `46cf64a636e2bc4b4be01788465a65dcde6db8be0e8d90817c422f934eb0ed79`，取消路径误发成功 `region_done`）在 `07`/`08`/`11`/`12` FAIL（`w6_ev_ctx0=EV_DONE`）；(4) `patches/w3/mutants/0301-queue-before-park.patch`（SHA-256 `c34c7913d0bc8275afb7316d8696e9d3794a6f2916e64f0226640ec8f509bd8f`，先入队再 park 致 HOL）在 `03`/`04`/`06`/`09`/`10`/`11`/`12` FAIL（`rvv_e2_while_parked>=1`）。
- **回归验证 PASS**：基于含 `0301` 补丁的同一物化树（manifest SHA-256 `460fdfbbaadbf2e171664912cd022effdd0236825d1f79a23cb58b0b56ffc8db`）离线重建 `cs1_c2`（`attempt-001/build_c2/libcn_cosim.so`，SHA-256 `ec3454a10b989fc98eec7a57f0834847eb0c26b9253990185cc0666adde13378`）并重跑 `nativescalar_c2.yaml`（`attempt-001/cosim-regress`，12/12 PASS，`report.json` SHA-256 `28cb6f9d5bd6b3eabd8f6185e7218de208babb1ec33199519edbffad1baa0e9c`）；W2 Chisel 回归 `w2_03_dispatch_prefix_spec` PASS（184.1s）。W3-03 本卡代码已收齐，任务级 DONE 待 C045 策略表/链声明与端到端验收（C053）。

<a id="c045"></a>

## C045 — seed/chain 与每 kernel 配置转移检查

- **任务**：W3-03
- **前置**：C044
- **建议 commit**：`feat(coral-vme): per-kernel sealed mode/transition policy store and chain declaration checks (W3-03)`
- **输入/先读**：`../implementation/W3_RVV_VME_Plan.md` §7 步骤 4..6、§20（模式/转移表：模板级参考实例非全局白名单；旧稿 FP32-MAC 16386 为笔误、正确 16417）、附录 B.5（F1..F8）；C039（多 slot 驻留生命周期）；C011 供给、C020 封印的 `H/protocol/w3_numeric_profile_v1.yaml`（参考模板 modes/transitions 行：FP32-MAC `(16417,18)` seed/drain、BF16-MAC `(16418,265)` TK=1 与 `(16450,265)` TK=2、INT8 `(16419,256)/(16515,256)` 登记存在禁用）。
- **修改边界**：H：`rtl/vme/vme_policy_store.sv`（每 program slot 转移表/链描述符/drain 白名单/等待事件白名单）、`rtl/vme/vme_decl_front.sv`＋`RvvFrontEnd.sv` 结算点校验、`patches/w3/0302-vme-policy-store.patch`＋series 条目、装载链接线（C039 install_service→transport→policy_store 实际装载当前驻留 kernel 的表，本卡接通 producer/consumer，不让表无供给）、`rtl/vme/unit/{tb_vme_policy.sv,tb_chain_decl.sv}`；V：`pipeline_validator/package/` Loader 侧把封印 manifest 的 modes/transitions/chain 表随安装链下发（消费 C014/C037 既有 manifest 结构，不新造 schema）；运行报告落 `$EVIDENCE`。
- **实现步骤**：
  1. policy store 经本卡接通的装载链（Loader→transport→C039 install_service→policy_store）随程序安装装载**当前驻留 kernel 封印 manifest 声明**的 modes/transitions；判定表驱动——mt 使用时配置必须落在当前封印表内。参考模板 4 行只是登记进 profile 的首个实例，不是全局 3 值白名单：后续封印模板（C048 尾块模板）合法声明的组合不是非法。
  2. 合法路径包含 `模式→CLEARED→模式`；块间清配置后下一计算块必须恢复。拒绝当前 kernel 表禁止的块内转移、未恢复就使用 mt、非法字段界和本版禁用 dtype；不要把参考模板的 `vset*` 限制误施加到所有其他受控模板。fullFP32 计算另由 C046 的指令级 gate 拒绝，FP32 seed/drain 配置仍合法；非法 frm 按冻结合同拒绝。
  3. 链声明：FIRST/CONTINUE/FINAL 提交进 chain table（chain_id↔dst mt 组）；单条 FIRST|FINAL 要求 dst mt 组内全部 tile 已 seed（vtzero/vtmv/vtle，无隐式清零）；FINAL 不释放、无 auto-drain；FINAL 后仅 drain 白名单指令（`vtmv.v.t`/`vfncvtbf16.f.f.w`+`vse16.v`）；END 在最终输出操作提交之后、本身不释放（释放走 C044 region_done）。
  4. F1..F8 按冻结合同作为**声明/序列类**协议故障执行（fail-stop；静态可识别者由 Loader/构建拒，归 C037/C038 消费本卡合同表）；算术溢出/数值事件不属协议 fault（由 C046 数值路径 flags 与 KD 体系处理），不借 F1..F8 把数字类异常当协议故障；每故障类至少一对先失败后通过用例；A7 计数接 OBS。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn unit --suite w3 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 policy/chain cases
  ```
- **通过/交接**：policy/chain tb 全过+F1..F8 每类正反例、CLEARED→模式恢复正例过、INT8 命中拒绝负例过；消费者 C046（drain 白名单/合法性 gate）、C048（尾块模板自有表封印）、C047（region_state oracle 按冻结合同独立重建同一 FSM，不读本 RTL）、C053（尾块模板正例）；W3-03 的 commit 在本卡收齐，任务级 DONE 以 master 关闭表为准。

### C045 交接：seed/chain 与每 kernel 配置转移检查（unit 级闭环）

- **已验收（限 unit + contracts + W5 Loader/transport 回归）**：完成 W3-03 后半（每 kernel 封印模式/转移策略表、seed/chain/drain/F1..F8 前端校验及真实装载链），冻结协议 `PROTOCOL_FREEZE.json` 零修改（SHA-256 `69599f46d95747b81e7d524d3cb2cd367e8b71e681cc4bd2c19071ebb97358f9`），`cn sources verify` 通过（23/23 补丁单 owner 校验通过，报告 `out/coral_nexus/C045/attempt-002/sources/sources_report.json` SHA-256 `7e59858cd97318a2687d13e2d40669f14ce114377784b6908cc6add0352b30a0`）：
  1. **V 侧 Loader 策略编译与可复用装载适配器（消费 C014/C037 既有 manifest，不新造 schema）**：新增 `pipeline_validator/package/vme_policy.py`（SHA-256 `6264dab85bfd7bb530d2543a1badb654686cd3c52464e3b0a9a3cbd835c5c1c0`），经 `loader.py`/`program_prepare.py`/`program_service.py`/`run.py` 产出 `LoadedPackage.vme_policy`、`ProgramImage.vme_policy_words`、`TrustedVmeProgramSetup` 与 `ProgramService.{trusted_vme_setup,policy_words_for_install}`（缺失/非法策略、未武装或已作废安装一律 fail-closed），静态校验字段界/派生 LMUL/禁止启用 INT8/恢复前导/可达性/链序并序列化为 64-bit setup 字流。
  2. **H 侧硬件与可复用装载适配器**：新增 `H/rtl/vme/vme_policy_store.sv`（SHA-256 `71fd85315abf22a00a0c4eb862df3b52c85673c7462f6f33d1cd51e754a59092`）、`H/rtl/vme/vme_decl_front.sv`（SHA-256 `ad6cbc132bd7007c44d8f4e38a51bf23dd5151b538803cf950370cf8665be4c1`）、可复用生产适配器 `H/rtl/vme/vme_program_policy_adapter.sv`（SHA-256 `3c97a55b2692b71ee4d7602527ac0d8bb3b3153d92eea767e2621836d11ca082`，封装 `program_bridge <-> install_service(SHA-256) <-> l1_program_port -> vme_policy_store -> vme_decl_front` 供后续 G3 top 与单测共用）以及 `patches/w3/0302-vme-policy-store.patch`（SHA-256 `1ee18300f9d8861f2901db371a50c1e7bd3950c80130b2654006bae3b88a13d5`，在 `RvvFrontEnd.sv`/`RvvCore.sv` 导出结算点 op_class/tile_idx/seed_kind/frm/clamp_viol/mset_is_tn/prev_vl_nz/settle_fire 并接线 `mode_policy_reject_i`）。
  3. **策略表驱动与链声明/F1..F8 语义**：每 program slot 仅在 `install_service` resident+ready 且 `program_bridge` 身份 5 元组匹配后激活策略，`PROGRAM_INVALIDATE` 或 digest 失败即刻 fail-closed；支持 `reference`、`tail`（tm=9/mtype=9250）及 C048 自定义封印模板（tm=12/mtype=12321,12322）并行表驱动执行，支持 `模式→CLEARED→模式` 块间恢复、拒绝块内非法转移/未恢复使用 mt/INT8/字段越界/窄化非法 frm（含 FRDYN），并确认算术异常（`vfdiv.vf` 触发 `fflags=0x08`）不产生协议 fault；`vme_decl_front` 执行 `CHAIN_FIRST`/`CHAIN_CONTINUE`/`CHAIN_FINAL`/`FIRST|FINAL` 全 tile seed 检查、`FINAL` 不释放且后接 drain 白名单（`vtmv.v.t`/`vfncvtbf16.f.f.w`/`vse16.v`）、`END` 仅允许提交后接受且不释放（释放仅经 C044 `region_done`→W6 `event_table`），执行 F1..F8 fail-stop 并导出 A7 PMU 与 C046 drain/wait 白名单接口。
- **完整注册套件全 PASS + 4 组成对负例精准击杀**：
  - `cn unit --suite w3 --config cs1_c2.yaml --out out/coral_nexus/C045/attempt-002/unit`：**42 passed, 0 failed**（`summary.json` SHA-256 `25ded41b716b7ff3332078aa9a938f91679ed880df3567a00aac2d7288b43467`，涵盖 C042 + C043 + C044 + C045 + `test_w5_vme_policy.py`；C045 汇总 `pytest/c045_w3current/c045_summary.json` SHA-256 `94361c1e43a3fd7057776c290753bd0e260e5eb03753c07273d63eaa3acc3cca`，物化树摘要 `7ad2303ce600242f6685d4490edd83ab931418a89b21280ce45ef4d30f295378`）：
    - `tb_vme_policy.sv`（5/5 用例 PASS，`service_policy_setups_emitted=5`，`policy_install_cnt=3`、`policy_invalidate_cnt=1`、`mode_check_cnt=34`、`mode_trans_cnt=17`、`mode_restore_cnt=1`、`mode_reject_cnt=10`、`fault_f8_cnt=10`）。
    - `tb_chain_decl.sv`（5/5 用例 PASS，覆盖 F1..F8 全组正反例：`f1=2, f2=2, f3=2, f4=2, f5=1, f6=3, f7=9, f8=1, redirect_sticky=1, chain_first=3, chain_continue=1, chain_final=1, chain_sff=4, drain_ops=3`）。
    - 4 组成对 RTL 负例全击杀（4/4 KILLED）：`0302-global-whitelist-bypass.patch`（击中 `tb_vme_policy` Case 02）、`0302-cleared-no-restore-check.patch`（击中 `tb_vme_policy` Case 03）、`0302-chain-skip-seed-check.patch`（击中 `tb_chain_decl` Case 02）、`0302-final-skip-drain-whitelist.patch`（击中 `tb_chain_decl` Case 03）。
  - `cn unit --suite contracts --out out/coral_nexus/C045/attempt-002/contracts`：**1431 passed, 0 failed**（`summary.json` SHA-256 `62adc59c63306a669d50bfacb762d733db98e5080791410e7b2bb99814cfd81c`）。
- **交接口径**：本卡完成 W3-03 全部 unit + Loader/transport 闭环代码与证据；尚未构建含 VME 的 G3 CS1 oneTile top cosim，W3-03 任务级 DONE 待 C053 端到端 CS1 验收。

<a id="c046"></a>

## C046 — VME 数值路径、受控 drain 与可靠完成

- **任务**：W3-04
- **前置**：C045, C032
- **建议 commit**：`feat(coral-vme): BF16 exec gate, controlled drain, reliable completion and cancel settlement (W3-04)`
- **输入/先读**：`../implementation/W3_RVV_VME_Plan.md` §8（W3-04）、§17/§18（锚点 NA-01..14、NC-01..07——**向量本体与期望位只从 C011 供给的 `H/verification/numerics/numeric_contract.md` §5/§6 按 hash 读取，本卡与指南都不新造位值；本卡判据=该固定 KAT，不依赖 C047 oracle（oracle 交叉判在 C053）**；旧稿附录 B.3 P10"masked lane 配 Inf 对侧 0×Inf→NaN/NV"表述有误导，正确口径=masked lane 全排除）；G2 页 C031/C043（本地 LSU 输出腿：vtmv/vtle/vtse 落 L1）与 C032（L1→L2 MFE 直搬逐事务结算）、C034（可靠终态）。
- **修改边界**：H：`patches/w3/0401-vme-bf16-gate-drain.patch`＋series 条目（`zvt_pe_array.sv` 前端 fsrc*fmt 合法性 gate、drain 白名单执行点、T-62 顺序信号；\*\*不改 `zvt_pe*\*\_fp_lane.sv`/`fp_rounding.sv` 等数值本体**）、`rtl/vme/unit/{tb_bf16_exec.sv,tb_bf16_narrow.sv,tb_mode_fault.sv,tb_cancel.sv}`、期望矩阵 `H/verification/numerics/w3_04_g0_matrix.md`（测试输入）；SRC：`zvt_pe_array.sv`前端层；运行报告落`$EVIDENCE`；V：无。
- **实现步骤**：
  1. vtfmm 合法性 gate：`fsrc_fmt != FP16ALT` ⇒ 拒入 PE 队列+`mode_fault`（禁止 fullFP32 计算；与 FP32-MAC seed/drain 模式正交，后者累加器恒 32 位合法）。
  2. 数值执行：按 C011 的 KAT 与收窄向量 bitwise 0 容差判定，覆盖 widening 溢出 Inf、累加溢出 max-normal、jam/TK 分组。mask-off lane 必须从数值 special/flags 分类中排除，不能仅将一个操作数置零后仍让 `0×Inf` 产生 NV。VME 出口 OF/NV 与 RVV 收窄的 IEEE flags 分开判。
  3. 受控 drain 与可靠完成：FINAL→白名单 drain（`vtmv.v.t`→`vfncvtbf16.f.f.w`→`vse16.v`；本地输出腿经 C031/C043 LSU 落 L1，L1→L2 搬运才走 C032 MFE 逐事务结算）→END 在最终输出提交后；tb 逐信号断言 `compute_done≤state_committed≤output_visible≤state_free≤region_done≤event`（T-62），`state_free` 不是转交点、只有可靠 region_done 后改绑 owner。
  4. cancel 停止该 owner 的新发射；已接受 mt/LSU 操作按合同完成或隔离，flags 不串 Context。N=1 时不能声称另一个 Context 同时占用该 VME；其他 eligible RVV/scalar 工作可继续直至 Group fail-stop。结算后按 C044 失败路径释放，绝不以成功 region_done 掩盖取消。
  5. 产出 `H/verification/numerics/w3_04_g0_matrix.md`：每注入×(bits, OF/NV, mode) 期望矩阵——期望值来源=C011 固定 KAT 向量（本卡判据）；C047 oracle 的交叉核对延后到 C053，本卡不依赖未来卡。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn unit --suite w3 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 exec/narrow/mode_fault/cancel cases
  cn cosim --scenario "$H/verification/unit/w2/scenarios/nativescalar_c2.yaml" \
       --backend rtl --rtl-tile-mask 0x1 --config "$C2" --out "$EVIDENCE/cosim-regress"   # 数值路径改动不破坏 G2 闭环
  ```
- **通过/交接**：KAT/收窄 bitwise 全过、mode fault 3 组、cancel 3 组、T-62 序列断言全过、g0 矩阵落盘（`H/verification/numerics/`）；g0 矩阵被 C053/C054 checker 与 C047 交叉核对消费；本卡 commit 完成，W3-04 任务级 DONE 以 master 关闭表为准。

### C046 交接：VME 数值路径、受控 drain 与可靠完成（unit + 标量回归闭环）

- **已验收（限 unit + C2 标量回归）**：新增 `patches/w3/0401-vme-bf16-gate-drain.patch`（SHA-256 `8b2e3b303654c5c5ba2a5ee9aab44df3215a1239e60210cf816984f7e4ee6b61`，已注册至 `patches/series` 与 `patches/w3/series`；仅改 `zvt_pe_array.sv`/`zvt_pe_block.sv`/`zvt_ctrl.sv`/`zvt.sv`/`rvv_backend.sv`/`RvvCore.sv` 前端与控制出口，**零改动** `zvt_pe_*_fp_lane.sv`/`fp_rounding.sv` 等数值本体），冻结协议 `PROTOCOL_FREEZE.json` 零修改（SHA-256 `69599f46d95747b81e7d524d3cb2cd367e8b71e681cc4bd2c19071ebb97358f9`），`cn sources verify` 通过（24/24 补丁单 owner 校验通过，报告 `out/coral_nexus/C046/attempt-002/sources/sources_report.json` SHA-256 `00ef1defdde49bf0c13e80a763b851775f99aac7b2c4a004aeba72a158449ca9`）：
  1. **前端 `vtfmm` 合法性 gate、owner cancel 隔离与分离式 flags 台账**：`zvt_pe_array.sv` 在前端拦截 `fsrcFmt != FP16ALT`、`!altfmt` 及 `OPIVV`（拒入 PE 管线并脉冲 `vtfmm_mode_fault_o` + `peCmdDropped_o`），与 FP32-MAC seed/drain 模式正交；`zvt_pe_array.sv`/`zvt_pe_block.sv`/`zvt_ctrl.sv` 在 `ctx_cancel_active_i` 有效时停止该 owner 新发射、屏蔽在途取消项的 MT `writeEn` 且不推孤儿 `rtCmdRs`；`rvv_backend.sv` 维护独立于 RVV IEEE `cn_ctx_fflags_o` 的 per-Context VME OF/NV 台账 `cn_ctx_zvt_fflags_o`（仅导出 OF/NV 位 `5'b10100`）；`zvt.sv` 导出 T-62 顺序信号 `zvt_compute_done_o`/`zvt_state_committed_o` 与 `zvt_busy_o`。
  2. **期望矩阵落盘**：从 C011 固定 `H/verification/numerics/known_vectors.json`（SHA-256 `360b1f2dc38ed5b02455f60578d88f3a7daab195d7ac9438197530d424ce7bd8`）导出 `H/verification/numerics/w3_04_g0_matrix.md`（SHA-256 `c0b4ad76990bdaaa25a850b3a11dbb63d299fcab4f73a667aed843e90c234f8a`，39 条 C011 向量 + mode fault/cancel/T-62 矩阵，零新造位值），供 C053/C054 与 C047 交叉核对消费。
- **完整注册套件全 PASS + 4 组成对负例精准击杀 + C2 标量回归全 PASS**：
  - `cn unit --suite w3 --config cs1_c2.yaml --out out/coral_nexus/C046/attempt-002/unit`：**48 passed, 0 failed**（`summary.json` SHA-256 `b918872c76c361bad3532eb8b6d73fa776ad84e40ab6c4920086420780813aaf`，涵盖 C042 + C043 + C044 + C045 + C046 + `test_w5_vme_policy.py`；C046 汇总 `pytest/c046_w3current/c046_summary.json` SHA-256 `07bcd8a0aaa37a806fb75359461b2d9336f273e6c456e1383324e1429d804fe6`，物化树摘要 `bb91d4fa03891f9bb592b338cc67554d1ccdc3ce87038ec6dbb81e08619d74ec`）：
    - `tb_bf16_exec.sv`（SHA-256 `73bf5f55db3ce7ffc1e323615b4863fc4dd477810ff7f4a1818fff4dfecdbb98`）：30/30 C011 KAT cell/grouping/ablation 向量 bitwise 0 容差全过（含 mask-off 排除、widening 溢出 `+Inf`、累加溢出 `max-normal`、jam/ROD vs RNE）、`9x11` 尾块（99 inside + 157 outside）全过、受控 drain + T-62 全链严格满足 `compute_done(2156) <= state_committed(2157) <= output_visible(2189) <= state_free(2214) <= region_done(2219) <= event(2221) == owner_rebind(2221)` 且 `state_free` 保持原 owner、L1 最终输出 `0x4000`。
    - `tb_bf16_narrow.sv`（SHA-256 `ce85124051f60f4b69bf92a3137dcbcc3644e471ef479fa6ed5a848e1255669d`）：5/5 `vfncvtbf16.f.f.w` 收窄向量 bitwise + IEEE 5-bit `fflags` 全过，双 Context VME `OF/NV` 与 RVV IEEE `fflags` 严格隔离。
    - `tb_mode_fault.sv`（SHA-256 `e1698fb8626191bff83bc75ddd4ae79d1edab42bd1daab3bd517607eb39aff37`）：3 组 mode fault 全过（Group A fullFP32 / `!altfmt` / INT8 均触发 `zvt_mode_fault_o` 且不污染 MT、Group B FP32-MAC seed/drain 正交性通过、Group C 3/3 `frm∈{5,6,7}` 非法舍入模式拒绝通过）。
    - `tb_cancel.sv`（SHA-256 `af3f8bf86d65eb9668f524e3b5af171e70bd9b406ff5712d335eb37e15b39e97`）：3 组 cancel 全过（G1 停止新发射、G2 在途 MT/LSU 隔离结算走失败路径且绝不发布成功 `region_done`、G3 `N=1` 下对端 Context 合法 RVV 工作继续且无 flags 串扰、失败释放后干净接管 VME）。
    - 4 组成对 RTL 负例全击杀（4/4 KILLED）：`0401-bypass-fsrc-fmt-gate.patch`（击中 `tb_mode_fault` Group A/B）、`0401-t62-reorder-done-commit.patch`（击中 `tb_bf16_exec` T-62 `2157 > 2156`）、`0401-cancel-allows-mt-write.patch`（击中 `tb_cancel` G2）、`0401-cancel-allows-new-launch.patch`（击中 `tb_cancel` G1）。
  - **C2 标量回归全 PASS**：基于含 `0401` 补丁的同一物化树（manifest SHA-256 `8e01878cd39e2af4ad5cde2c6eae167afbb817459b6323af1a91539e001b196b`）离线重建 `cs1_c2`（`attempt-002/build_c2/libcn_cosim.so`，SHA-256 `ec3454a10b989fc98eec7a57f0834847eb0c26b9253990185cc0666adde13378`）并重跑 `nativescalar_c2.yaml`（`attempt-002/cosim-regress`，**12/12 PASS**，`report.json` SHA-256 `f7c908e581d418ab8a343298fe3673a4ac2f79f214981bfc3eed495dad32b1ac`）。
- **交接口径**：本卡完成 W3-04 全部 unit + C2 标量回归闭环与 `w3_04_g0_matrix.md` 落盘；含 VME 的端到端 CS1 oneTile top cosim 与 C047 oracle 交叉核对归 C053，W3-04 任务级 DONE 以 master 关闭表为准。

<a id="c047"></a>

## C047 — 独立 bit oracle、RVV 收窄与 KD-01 适配

- **任务**：W7-02
- **前置**：C020, C021
- **建议 commit**：`feat(coral-verify): independent integer bit oracle for VME/RVV numerics with KD-01 policy hook (W7-02)`
- **输入/先读**：`../implementation/W7_Verification_Trace_Plan.md` §7（W7-02a..e 子步、§7.6 不变量）；C011/C012 固定合同（C020 封印 hash）：`H/protocol/w3_numeric_profile_v1.yaml`、`H/protocol/w3_vme_decl_abi_v1.{md,json}`、`H/verification/numerics/numeric_contract.md`；C021 `spike_ref_driver.py`（scalar 驱动复用）。**本卡只需冻结合同与 scalar 驱动，可与其他 G2/G3 RTL 卡并行先行；oracle 建模与自测不依赖任何 DUT 运行结果。**
- **修改边界**：H：`verification/oracle/{bitwise_bf16_f32.py,bitwise_vme_matmul.py,bitwise_rvv_fp32.py,bitwise_vle.py,region_state.py,nexus_extend.py,oracle_main.py,known_oracle_deviation.md,selftest/}`、生成物 `verification/oracle/{oracle_capability.json,coverage_matrix.json}`；V：`pipeline_validator/tests/test_w7_oracle_bitwise.py`（注册进 suite w7）。
- **实现步骤**：
  1. 按冻结合同 S1..S7 用 Python 整数位运算独立重建：BF16 乘级 widen ROD 溢出→Inf、累加级 ROD 溢出→max-normal、jam/有限宽乘树、OF·NV；RVV FP32 指令 RNE+IEEE flags 全集与 `vfncvtbf16.f.f.w` 收窄（NV/OF/UF/NX 自然产出，不受 VME 的 OF/NV-only 限制）；`vle/vtmm` 真值；region/链 FSM（E1/E2、F1..F8）从冻结 decl ABI 独立重建。**不 import numpy/scipy 浮点路径、不读 `zvt_pe_*.sv` RTL 源码推导数值**（发现 DUT 不一致按 C4 判 FAIL 写 `RTL_VS_PROFILE`，不倒向 DUT）。
  2. KD-01：DUT 永远按 normative max-normal 判定；Spike/MPACT 的 ±Inf 结果只进入独立参考诊断列。不能由运行 manifest 选择 known-deviation 模式来改变 DUT 合格条件；修改 profile 是新合同版本，不是容差开关。
  3. 对各参考真正支持且语义相同的子集，与固定 Spike/MPACT 逐位交叉核对；mask 等没有参考支持的类用独立精确向量与整数推导验证。其他参考差异逐类定位，不先假定除 KD-01 外两个参考必然一致，更不能据其修改 normative。
  4. 能力/覆盖生成：逐语义类 `oracle_kind∈{ISA_REF,BIT_ORACLE,BOTH,NONE}`；NONE 行 → `BLOCKED(oracle 证据不足)`，不写 TODO；每规则 ≥1 向量、mask/TK/溢出类 ≥3。
  5. 实现 `oracle_main.check(t_id, run_dir)` 与 `verification/checkers/c4_numeric.py`，同卡注册进已有 `cn verify` 执行路径。固定输入/独立已知输出与翻位负例通过真实 CLI 比较，证明不是孤立的 oracle 自测；不依赖 C041 的未来接线，C007 的入口已可扩展。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn unit --suite w7 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；suite w7 自 C021 起注册，本卡追加 oracle cases
  ```
- **通过/交接**：全部 mandatory 数值类都有可执行独立判据及边界自测；不存在未实现的必需 oracle。输出翻位被检出，KD-01 raw 参考差异可见且不影响 normative 裁决。消费者 C048–C054；capability/coverage 是证据索引，不能以有条目替代精确结果。

### C047 交接：独立 bit oracle、RVV 收窄与 KD-01 适配（unit + CLI 闭环）

- **已验收（`cn unit --suite w7` 全绿 + `cn verify` 实跑正负闭环）**：基于 C020 封印合同（`PROTOCOL_FREEZE.json` SHA-256 `69599f46d95747b81e7d524d3cb2cd367e8b71e681cc4bd2c19071ebb97358f9` 零修改）完成纯整数/有理数独立 bit oracle、独立 region/chain/mode FSM 与 `c4_numeric` CLI 接入：
  1. **纯整数 bit oracle（AST 断言零 `float`/零 `numpy`/`scipy`/零 DUT RTL 源码读取）**：新增 `H/verification/oracle/bitwise_bf16_f32.py`（SHA-256 `ba6f2a720113ce4cea71976ab8b656157636afe4cfd8466d2c6d2bb306889f40`）、`bitwise_vme_matmul.py`（SHA-256 `a8bb0d601930afb74db0fd36df45d6149e608b54880efcb9d852db5c25767a03`）、`bitwise_rvv_fp32.py`（SHA-256 `53347f146d8787de1e8e06e1b5ef021bff2d27c08c7198c7fedf6c8cb01793f1`）、`bitwise_vle.py`（SHA-256 `12d0a1c74043ffcf110bdfbf76aae6bb0694768710f898f96c9460a689c9295a`）与 `region_state.py`（SHA-256 `97f9fed91af771c0ed6078fb1321cfa4a33c65911a41b2c95796369460edc3a3`），覆盖 BF16 乘级 26-bit 有限宽对齐+jam+widen 溢出→`±Inf`、累加级 ROD 溢出→`max-normal`（`0x7f7fffff`/`0xff7fffff`）、mask-before-special、TK=1/2 分组、尾块 `Tm/Tn`、RVV FP32 与 `vfncvtbf16.f.f.w`/`vfwmaccbf16` 全 IEEE flags 及 `vle/vse/vtzero/vtmv/vtle/vtse/mset*`，以及从 `w3_vme_decl_abi_v1.json`/`w3_vme_mode_tables_v1.json` 独立重建的 E1/E2、`state_free <= region_done <= wake` 与 F1..F8 FSM。
  2. **真实固定 Spike 交叉核对与 KD-01 政策钩子**：新增 `selftest/vme_rvv_bf16_selftest.S` 与 `selftest/vme_rvv_vectors.json`（每规则 ≥1 向量，mask/TK/溢出类各 ≥3 向量），在固定 `SpikeSimulator` 实跑 16 字输出：14/14 同语义字（`vfncvtbf16.f.f.w`、`vfwmaccbf16.vv`、`vfadd.vv`、`vfdiv.vv`、`vtfmm.alt.tvv` TK2/jam/ROD-vs-RNE/乘级溢出）与纯整数 oracle 逐位一致；KD-01 累加级溢出实测 raw Spike 返回 `0x7f800000`（`+Inf`）而 normative 判据锁定 `0x7f7fffff`（`max-normal`），只落独立诊断列 `kd01_diagnostics`，拒绝任何 manifest 放宽开关；同时与 C011 `known_vectors.json` 全量向量及 C006 实测 RTL `c006_bf16_kat_record.json` 全部 1024 cell（含 `tm=9, tn=11` 尾块）逐位 0 差异。
  3. **能力/覆盖生成物与 `cn verify` C4 接入**：升级 `oracle_main.py`（SHA-256 `f199d779978b30e9a6a7a5cb99cf9bc06bf18ce5edc103c8f6b60b36b7a6c5ef`）并重生成 `oracle_capability.json`（SHA-256 `dab047cf41fd289a938fc2f8a4e9667fea41e5f03901897f7b2886f225fc0ca2`，`g2_ready=true, g3_ready=true, c047_blocked_classes=[]`，10 个 G2 类 + 8 个 G3 C047 类全部携带实测 `evidence_bits`）与 `coverage_matrix.json`（SHA-256 `626f7b830dec63c497ebd781d924950734532e88cd1b7efea89c6ce6867dc9e4`）；新增 `H/verification/checkers/c4_numeric.py`（SHA-256 `5b5e3efa0642b3dc38d55d98dae0b5acbd7d8e2028ad1ad8a3c3f7867266d792`）并接入 `H/scripts/handlers/verify.sh`（`cn verify`）。
- **验证结果**：`cn unit --suite w7 --config cs1_c2.yaml --out out/coral_nexus/C047/attempt-004/unit`（含新增 `pipeline_validator/tests/test_w7_oracle_bitwise.py`）：**309 passed, 0 failed**（`summary.json` SHA-256 `92193c63a3ca879b96454a951dc47c196ae16676dd171e47656f34727659fb43`），通过真实 `cn verify` CLI 验证正例 PASS（含 `kd01_diagnostics`）、1-bit 翻位 FAIL（`RTL_VS_PROFILE` + `lsb_diff_bit=0`）、DUT 冒充 raw Spike `+Inf` FAIL、manifest 放宽开关 FAIL（`POLICY_VIOLATION`）与 digest 篡改 FAIL（`HASH_MISMATCH`）。

<a id="c048"></a>

## C048 — BF16 matmul/conv/QK/AV 与尾块模板

- **任务**：W5-03
- **前置**：C046, C047, C038
- **建议 commit**：`feat(coral-kernels): real VME BF16 kernels (matmul/conv/QK/AV) with sealed tail template (W5-03)`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.3、§1.3；`../implementation/W3_RVV_VME_Plan.md` §20（尾块模板须独立 modes/transitions，非参考表复制）；G2 页 C038（scalar 控制 kernel 与 ISA helper 适配）；C047 oracle；`examples/workloads/transformer_*`（QK/AV 形状语料）。**依据**：conv/QK/AV 均出自已批设计语料——W5 组件设计风险表"多归约 conv 链"（与 W3 联评、以 MAT-10 表示法为准）与 W3 组件设计 §8 transformer 系 q/k/v（QK^T/AV 形状来源），本卡按共享表 C048 标题落成 VME 张量族，非新增范围。
- **修改边界**：H：`kernels/library/{matmul,conv,attention}/{*.S,*.c,binding*.yaml,链接脚本}`（attention=QK^T 与 AV 变体）、尾块模板 `kernels/library/matmul/tail_tmpl/`（自带 modes/transitions 声明）、`kernels/bindings/cs1_reference.yaml` 登记；V：`pipeline_validator/tests/test_w5_vme_kernels.py`（注册 suite w5）。
- **实现步骤**：
  1. 实现 matmul K 分块累加：START→合法 seed 模式及 seed→计算模式→FIRST/CONTINUE/FINAL→受控 drain→最终输出→END；不能先访问 mt 再恢复模式。conv 的布局/im2col、QK^T/AV 的实际张量视图、形状与方程均由 binding 显式给出，不猜 operand。
  2. 尾块模板：独立受控模板+自有 modes/transitions（不复制参考模板 3 行白名单），构建期静态检查（字段界、`mset*` 位宽一致）+封印；正例路径=Loader 接受、运行时按其自有表通过、输出 bitwise 对（见步骤 3，不全量推迟到 C053）。
  3. 数值判据本卡闭合：每族 ≥1 可独立精确计算正例（matmul/conv/QK/AV 输出由 C047 oracle 整数模型按封印指令序精确算出，expected bytes 经 `oracle_main` 生成嵌进场景）——oneTile cosim 真跑后 outputs+flags 与 oracle bitwise 比对，不以"执行到 TASK_COMPLETION"替代数值判定；每族 ≥2 形状变体（含 K 尾/mask 边界）同判；BF16 入出/FP32 内部/尾部显式 `vfncvtbf16.f.f.w`；负例=INT8 行命中运行时拒绝、输出 dtype f32 冒充 bf16 构建拒、缺 ins/outs 字段构建拒。
  4. 封印+资源实测（text/静态数据/stack/scratch/spill）进 slot 台账，供 C052 复核。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn package --binding "$H/kernels/bindings/cs1_reference.yaml" --config "$C2" --out out/coral_nexus/C048/packages
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 VME kernel cases
  CN_BUILD_VME_NATIVE=1 cn build --config "$C2" --out "$EVIDENCE/build"
  cn cosim --scenario "$H/verification/scenarios/w5_matmul_smoke.yaml" \
       --backend rtl --rtl-tile-mask 0x1 --config "$C2" --library "$EVIDENCE/build/libcn_cosim.so" --out "$EVIDENCE/cosim"
  ```
- **通过/交接**：每族封印 package 可加载、binding 校验全过、每族 ≥1 精确正例 outputs+flags bitwise 过+尾块变体过；负例三拒留证；消费者 C052（资源复核/节点映射）、C053（全量交叉+区域）；W5-03 族由 C048..C051 合成，本卡后 VME 张量族完成。

**验收边界**：W5 包合同与真实 oneTile 是两道门。[独立设计决策](C048_policy_transport_decision.md) 已获批准，第一批仅验收 `matmul_kblock` 和 `matmul_kblock_tail`。只有在生产 C2 RTL 上按 Task 核对 HBM 输出字节、退休流、VME/RVV 两套 flags 和资源闭包，才记 oneTile PASS。

### 历史基线：G1 v9 通过，CS1 oneTile 尚无可安装包

- [G1 v9](G1_contracts.md#c048-g1-reopen) 登记 matmul、conv、QK、AV 四族各两个 ID；尾块用 `c048_tm12` 自有表。正式 G1 gate 8/8，`cn unit --suite contracts` 1482 passed，`cn unit --suite w5` 225 passed。15 个历史包按原字节、原 hash 经生产 Loader 重载。
- `cn package --binding …/cs1_reference.yaml` 对 8 个计算函数均生成双槽 ELF 和实测 Frame 账本；没有发布可安装包。用固定 Spike 执行实际 slot A ELF，8/8 正常返回，3056 个 BF16 输出字节对 C047 oracle 零差异。Spike 的合并 `fflags` 不是 DUT 的两套独立 flags。INT8 禁用行已在真实 `RvvCore` 单元复跑拒绝。
- `cn package` 以 `NO_ABI`（exit 1）拒绝发布；`cn cosim` 以 `VME_POLICY_TRANSPORT_UNAVAILABLE`（exit 3）在启动前拒绝，没有 oneTile PASS。C048 不标 DONE，不向 C052/C053 提供虚构的 native release。
- 可复核证据：`out/coral_nexus/C048/attempt-001/C048-w5-g1-evidence.tar.gz`，SHA-256 `5537014c8f2b9875332e39c06157497e2a4de40ba29ba65cebf715ef83be5173`。逐例输入、两槽映像、原始输出、门禁记录和摘要见同目录 `receipt.json` 及归档。

### 首批 G1 v10 发布记录：matmul full / tail 原生包

- W5 原生入口使用[声明载体 v2](../../../hardware/coral_nexus/protocol/w3_vme_decl_carrier_v2.json) 和最终链接 ELF 的半开指令区间。两个 binding 均可生成 A/B 两槽安装包并由生产 Loader 加载；tail 仍使用独立 `c048_tm12` 表，不回退到 reference。其余六个变体尚无原生入口。
- `out/coral_nexus/C048/attempt-002/`：`g1.log` 记录 G1 8/8；contracts 回归 1494 passed，W5 回归 231 passed；`published-legacy-loads.json` 记录 15 个历史包的重载结果。v10 封印 SHA-256 `7bba4138c9699ab948be5890e93ddc532d65fdc86c5916a30103f1d242d1913e`；保留 v9 及 `attempt-001` 原证据。PROGRAM wire、数值 profile 及 C ABI v2 布局不变。
- 可重载归档：`C048-matmul-g1-release-v10.tar.gz`，SHA-256 `d1fa8e6441e26c91f32136ce2908bb2845220545b76ed037d96b5e89912b69aa`；解包后，生产 Loader 从两个 `release.yaml` 验证四个映像。此归档不含 oneTile 数值验收。
- oneTile 判据见 [`matmul_onetile.yaml`](../../../hardware/coral_nexus/verification/scenarios/matmul_onetile.yaml)。独立期望由 C047 提供；运行侧只播种输入。不以包加载、Core elaboration 或单元握手替代 DUT 结果。

### C2 oneTile：matmul full / tail 通过（C048 部分验收）

锁定容器内用 `build-017/libcn_cosim.so`（SHA-256 `42fa16589a0fd95e095d1fcb90f90ad5c3532ee85a94ad6a90f6e8441627cb91`）执行下列两个冷启动。两例都只播种输入；表中是从实际 HBM 读回的输出，不是 Frame 探针或 Spike 的结果。

| 原生包               | 安装模式表  | HBM 对 C047    | 退休的 VTFMM / 全部指令 | VME OF/NV / RVV IEEE |
| -------------------- | ----------- | -------------- | ----------------------- | -------------------- |
| `matmul_kblock`      | `reference` | 512/512 B 一致 | 16 / 408                | `0x00` / `0x01`      |
| `matmul_kblock_tail` | `c048_tm12` | 264/264 B 一致 | 5 / 246                 | `0x00` / `0x01`      |

每例独立核对 TaskKey、Context/generation、包身份、退休流和两份 flags；自然结束，credit 与消息序号闭合，`unclosed=[]`。在各例实际采集记录的副本上，分别翻转输出位、VME 位和 RVV 位，六次均被判据拒绝。

- 原始记录：`out/coral_nexus/C048/attempt-002/onetile-017/`。同级 `matmul-oneTile-receipt.json` 固定两份 `run_end.json`、输出和库摘要；可携归档 `C048-matmul-onetile-017.tar.gz` 的 SHA-256 为 `21d46d4fcc0ef1a46316264a34fd6f7964fa7e9372f035a5599570a1c394fc42`。
- 当时的边界：`attempt-002` 未运行其余六例，错 seed 的 tail 包留有取消中的 ticket 和 program 引用（`negative-final/run/`，`INCOMPLETE_TIMEOUT`）。保留这次失败；修正后的端到端证据见下文。

从仓库根目录复现这两个独立的冷启动。`$EVIDENCE` 用新的空目录以保留历史运行；`package_root` 由场景指定。

```bash
H=hardware/coral_nexus
C2="$H/configs/cs1_c2.yaml"
ROOT=out/coral_nexus/C048/native-matmul/native-release
for k in matmul_kblock matmul_kblock_tail; do
  cn package --binding "$H/kernels/bindings/$k.yaml" --config "$C2" --out "$ROOT/$k" || exit
done
CN_BUILD_VME_NATIVE=1 cn build --config "$C2" --out "$EVIDENCE/build" &&
  cn cosim --scenario "$H/verification/scenarios/matmul_onetile.yaml" \
    --backend rtl --rtl-tile-mask 0x1 --config "$C2" \
    --library "$EVIDENCE/build/libcn_cosim.so" --out "$EVIDENCE/onetile"
```

### C2 oneTile：四族八例的数值验收

`cs1_reference.yaml` 登记的 8 个 binding 均已生成 A/B 两槽原生包并通过生产 Loader；没有增加 Kernel ID 或改变 G1 v10。卷积在 Frame 中实际执行 im2col，QK 执行双转置，AV 转置概率矩阵之后使用原始 V。三族共享受控的 seed、MAC、drain 和 STOP 实现；full 卷积的第 27 个 K 元素单独运行 TK1，不补读第 28 个。暂存数据属于编译后的 Frame，不计作 DTCM slot scratch。

`out/coral_nexus/C048/attempt-003/onetile-build017/` 使用上述 build-017 在 C2 上分别冷启动八次。下表为最终 HBM 与 C047 逐字节匹配数及实际退休的 VTFMM 指令数，不是 Spike 输出。

| Kernel 族    | HBM full / tail（B） | VTFMM full / tail |
| ------------ | -------------------- | ----------------- |
| matmul       | 512 / 264            | 16 / 5            |
| conv im2col  | 512 / 216            | 14 / 27           |
| QK transpose | 512 / 264            | 16 / 5            |
| AV product   | 512 / 264            | 8 / 5             |

每例实测 VME OF/NV=`0x00`、RVV IEEE=`0x01`，匹配已接收的 TaskKey 和包身份；无 trap、未决票据或未释放资源。`baseline-receipt.json` 核验 16 个槽包、8 份运行封印及 24 个翻位负例。原始数据归档 `C048-eight-native-build017.tar.gz`，SHA-256 `75a5771af27f4fffc6874e2ccc5311ff827b3e8f2aa1d0bfa6e49c539ec85867`。这一收据只裁定正例，不裁定错 seed 后的取消回收。

复现全部正例：用 `cn package --binding "$H/kernels/bindings/cs1_reference.yaml" --config "$C2" --out <package_root>` 生成集合；以 `verification/scenarios/w5_matmul_smoke.yaml` 作为 `cn cosim --scenario` 参数，指定 `--library`、C2 和 mask `0x1`。若包另存于新目录，复制场景，仅更改 `package_root` 为该目录的仓库相对路径；加载时重新验证全部 C047 期望。

### C048 关闭：同库重放与拒绝回收

**C048 DONE；不代表整个 W5-03 或 G3 gate 已通过。** `attempt-003/build-final/libcn_cosim.so`（SHA-256 `75a4b29171c703af4d635cc195c230fe3c231d5338b97981f0d7442bac160bf8`）重新跑完上表八例，并在同一库上执行三份由生产 Loader 接受的负包。下表的 fault 是独立只读探针采到的 RTL policy code，不是把超时翻译成拒绝。

| 拒绝场景                                               | 首条 trap PC | 实际 RTL 判据                                          |
| ------------------------------------------------------ | ------------ | ------------------------------------------------------ |
| FP32 seed 写未对齐的 `mt1`                             | `0x20`       | `0x1c FIELD_BOUND_VIOL`：未产生 ZVT 工作，不记作已播种 |
| seed 写合法对齐的 `mt4`，首个 MAC 使用未初始化的 `mt0` | `0x60`       | `0x14 UNSEEDED_DST_TILE`                               |
| reference 表中已登记但禁用的 INT8 模式                 | `0x34`       | `0x1b DISABLED_MODE`                                   |

三例均为受控 `FAIL`（exit 1）：没有 HBM 成功输出或 flags 快照，每例恰有实际故障记录。七阶段 reset 均收到真实 ACK，`unclosed=[]`、`residual_pending=[]`。取消后，只有在 Region 义务已结清且同代 Context 已取消或不能发射时，FAILED 才不再阻塞后端 drain；INVALIDATE 仍等程序引用、活动事件和 consumer pin，未来用量由授权的 abandon 释放，随后 REBUILD 再检查事件表已空。

G1 封印维持 v10。W5 回归 236 passed（含 f32 伪装输出与缺失 ins/outs 的构建拒绝），contracts 1494 passed；C045 回归 4 passed，5/5 个 mutant 被检出。C052 可使用 `packages/<kernel>/slot_freeze.json` 与 `native_build_report.json` 核对两槽代码、DTCM 和 Frame 台账；C053 使用 `final/positive-receipt.json` 与 `final/` 下的 `seed1-receipt.json`、`seed4-receipt.json`、`int8-receipt.json`。

范围：上述八个程序的 MAC 目的均为 `mt0`。未把 VTZERO 的分组对齐检查扩为所有 MAC 的新合同；`tb_chain_decl` 的 `mt1` / `mt2` 是逻辑 chain 测例，不是这些编号可用作物理 BF16 MAC 目的的证明。

`out/coral_nexus/C048/attempt-003/C048-final-onetile.tar.gz`（SHA-256 `9eb0655fc5c434246a3fcb4aec44f7750e2660107c5e9d519c1a84716bdd2534`）包含所选 `.so`、物化清单、槽包、实际输出、退休流、策略故障采样及运行封印。从归档重新核验的正例与三份负例收据均与原件逐字节相同。

<a id="c049"></a>

## C049 — RVV elementwise/reduce/RoPE 与 packing

- **任务**：W5-03
- **前置**：C043, C047, C038
- **建议 commit**：`feat(coral-kernels): RVV elementwise/reduce/RoPE/packing kernels (W5-03)`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.3；`../implementation/W3_RVV_VME_Plan.md` §17（RVV FP flags 全集口径）；G2 页 C038；C043（RVV 配置/flags/访存 owner 路径）、C047（`bitwise_rvv_fp32` 指令级 oracle）。**依据**：RoPE 属 transformer 前置旋转 elementwise 族（语料 `transformer_prefill_attention_*`），按共享表 C049 标题落成，非新增范围。
- **修改边界**：H：`kernels/library/{elementwise,reduce,rope,packing}/{*.S,*.c,binding*.yaml,链接脚本}`、`kernels/bindings/cs1_reference.yaml` 登记；V：`pipeline_validator/tests/test_w5_rvv_kernels.py`。
- **实现步骤**：
  1. 实现 elementwise 的 add/relu/pow；reduce_sum 固定归约顺序；RoPE 实现声明旋转方程，cos/sin 表及来源进 binding；packing 实现真实尾块 mask/布局变换。各算子都有明确输入、独立预期与实际输出，不以某个代表算子代替整族。
  2. 全 BF16 入出/FP32 内部/RNE 收窄尾；每族 ≥2 形状变体（含尾部/掩码边界）；所用指令必须全部在 C047 `oracle_capability` 覆盖集内——`oracle_kind=NONE` 的指令不得出现在封印 kernel（构建期拒）。
  3. 数值判据本卡闭合：每族 ≥1 可独立精确计算正例（elementwise/reduce/packing 逐元素/归约精确可算；RoPE 由封印 cos/sin 表+旋转方程精确可算）——oneTile cosim 真跑后 outputs+flags 与 C047 oracle bitwise 比对，不以"执行到 TASK_COMPLETION"替代数值判定；尾块/掩码边界变体同判；封印+binding 校验（场景同 C048 形态）。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  # 从仓库根目录执行，EVIDENCE 为仓库内新的相对路径。单个 reduce_sum 包不足以跑 12 例。
  cn package --binding "$H/kernels/bindings/reduce_sum.yaml" --config "$C2" --out "$EVIDENCE/package"
  cn package --binding "$H/kernels/bindings/cs1_reference.yaml" --config "$C2" --out "$EVIDENCE/packages"
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit"
  CN_BUILD_VME_NATIVE=1 cn build --config "$C2" --out "$EVIDENCE/build"
  python - "$H/verification/scenarios/w5_rvv_smoke.yaml" "$EVIDENCE" <<'PY'
  import sys
  from pathlib import Path
  import yaml
  scenario, out = map(Path, sys.argv[1:])
  plan = yaml.safe_load(scenario.read_bytes())
  plan["package_root"] = str(out / "packages")
  (out / "rvv.yaml").write_text(yaml.safe_dump(plan, sort_keys=False))
  PY
  cn cosim --scenario "$EVIDENCE/rvv.yaml" --backend rtl --rtl-tile-mask 0x1 \
    --config "$C2" --library "$EVIDENCE/build/libcn_cosim.so" --out "$EVIDENCE/cosim"
  ```
- **通过/交接**：四族封印可加载+每族 ≥1 精确正例 bitwise 过+尾块/掩码变体过；负例=binding 缺方程/表源字段→构建拒、使用 oracle 未覆盖指令→构建期拒；消费者 C050/C051（复用原语与 packing）、C052、C053。

### C049 的包和 oneTile 证据

`rvv_frame` 不是 VME launch。add 和 RoPE 有两项输入，其余四个算子只有一项；不得补虚拟输入以凑成三个 descriptor。输出在最后一项，传输范围等于 BF16 逻辑字节数。生产 C2 库启用 RVV 硬件，但本类包不安装 VME policy，也不启动 VME mover。`cs1_reference.yaml` 同时发布原有 VME 和新的 RVV 镜像；两槽都经过只读 Production Loader。

验收分开检查三件事：

- **算什么**：`pow` 是平方；`reduce_sum` 从 `+0` 按索引递增逐项 FP32 加法；RoPE 从封印的交错 cos/sin BF16 表读取第二操作数；packing 将 `[N,2]` 转置为 `[2,N]`。场景取 `N=8` 和 `N=5`。每例独立比较实际 HBM 字节和任务所属 RVV 退休流的 IEEE flags，而非 VME 的 OF/NV 账本。
- **能否发布**：构建和 Loader 对真实 ELF 的可执行段做相同的指令覆盖检查。缺方程、缺 RoPE 表源、指令未获 oracle 覆盖都不能生成发布包。
- **有没有越界写**：只读回 Y 不足以验证写掩码，因为输出 DMA 不传 Y 后面的 Frame 字节。原生探针在 L1 bank 实际写握手处取逐字节使能；packing 尾块两次 store 必须分别只写 10 字节。第一行误写第二行的活数据，即使随后被第二次 store 覆盖，也应失败。

G1 已从 v10 定向重开为 v11（SHA-256 `68e3720d15f0ea6906c69202f24264b3f8497244de9a0915c7702659e52a955d`）。封印输入中只有 `w5_package.contract.yaml` 改变，八份生成物逐字节不变；v10 原件保存在 `protocol/PROTOCOL_FREEZE.v10.json`。正式 Loader 重读 15 个旧包，C048 的 16 个 A/B 包哈希与原验收相同。

正式 C2 库 SHA-256 为 `b780bca09d486eb8e1ceb586c976917d0ece79cde51b08864e76c90629b8f1e3`。六种算子的 full/tail 共 12 例均冷启动成功，186 个实际 HBM 输出字节与 oracle 相同。add、reduce_sum、RoPE 的 RVV flags 为 `NX`，pow 为 `OF|NX`，ReLU 和 packing 为零。每次实际 SRAM 写使能均按所属退休 store 核对，而不是只取所有写地址的并集。同库 C048 八例、原生标量 C2 十二例均通过，含双 Context 同时执行；未把整个 G3 gate 标为完成。

**C049 DONE；可向 C050/C051/C052/C053 交接。** 两个能被生产 Loader 接受的 `packing_tail` 缺陷包在同一库上给出互补证据：仅去掉两次收窄的 mask，HBM 和实际写使能仍正确，但多出 `NV`（`0x10`）；仅去掉两次 store 的 mask，HBM 与 flags 仍正确，但第一行多写第二行的 6 字节，第二行另越界 6 字节。两者均被拒绝。`out/coral_nexus/C049/attempt-001/acceptance/{receipt,negative-receipt}.json` 记录正反结果；`C049-acceptance.tar.gz` 包含正式模型、两槽发布包、实际输出、退休流与逐字节 SRAM 探针，供独立复核。

正式封印后 G1 为 8/8，`contracts-official/` 为 1494 passed，最终 `w5-official-final/` 为 305 passed。归档 SHA-256 `a0ccf08ad623219f684b4f79aba06af71693dbf9522be7397d69bafd0ef520fb`；从归档中的 ELF、输出、退休流及 SRAM 探针重算的收据与 `acceptance/receipt.json` 逐字节相同。

<a id="c050"></a>

## C050 — softmax/online softmax/norm kernel

- **任务**：W5-03
- **前置**：C049
- **建议 commit**：`feat(coral-kernels): stable softmax, online softmax and norm kernels (W5-03)`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.3；`examples/workloads/transformer_*`、`reduce_sum_*`（语料与形状）；C049（reduce/elementwise/packing 原语与封印惯例）。
- **修改边界**：H：`kernels/library/softmax/`（含 online 变体）、`kernels/library/norm/{*.S,*.c,binding*.yaml,链接脚本}`、`kernels/bindings/cs1_reference.yaml` 登记；V：`pipeline_validator/tests/test_w5_softmax_norm.py`。
- **实现步骤**：
  1. 数值稳定 softmax（max-subtract+由封印 RVV 指令序列组成的确定性 exp 近似——算法/系数/近似范围随 binding 封印，并对精确 softmax 声明可验证的误差上界）；online softmax（running max/sum 重标定，界内状态窗口由 binding 声明）；norm（mean/var 归约+scale/shift）。
  2. 方程、初值、界、事件与完成声明全部进 binding manifest（缺字段=构建拒，不猜）；每族 ≥2 形状变体（含长序列/尾块）。
  3. 数值判据本卡闭合，双层：(a) ISA 层——C047 oracle 按封印指令序重放 outputs+flags bitwise；(b) 数学 sanity 层——softmax/online softmax 对高精度精确参考的误差在封印近似界内（**ISA 对拍单独不能证明实现的是 softmax**）；norm/reduce 给 ≥1 独立精确可算正例；每族 ≥2 形状变体（含长序列/尾块）；封印+oneTile 场景本卡生成。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  # 从仓库根目录执行，EVIDENCE 为仓库内新的相对路径。单个 softmax_online 包不足以跑 6 例。
  cn package --binding "$H/kernels/bindings/softmax_online.yaml" --config "$C2" --out "$EVIDENCE/package"
  cn package --binding "$H/kernels/bindings/cs1_reference.yaml" --config "$C2" --out "$EVIDENCE/packages"
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit"
  CN_BUILD_VME_NATIVE=1 cn build --config "$C2" --out "$EVIDENCE/build"
  python - "$H/verification/scenarios/w5_softmax_smoke.yaml" "$EVIDENCE" <<'PY'
  import sys
  from pathlib import Path
  import yaml
  scenario, out = map(Path, sys.argv[1:])
  plan = yaml.safe_load(scenario.read_bytes())
  plan["package_root"] = str(out / "packages")
  (out / "softmax.yaml").write_text(yaml.safe_dump(plan, sort_keys=False))
  PY
  cn cosim --scenario "$EVIDENCE/softmax.yaml" --backend rtl --rtl-tile-mask 0x1 \
    --config "$C2" --library "$EVIDENCE/build/libcn_cosim.so" --out "$EVIDENCE/cosim"
  ```
- **通过/交接**：softmax/online/norm 三族封印可加载+双层判据（bitwise+数学 sanity）过+负例（缺方程/系数/界字段→构建拒）留证；消费者 C052（族闭合）、C053（全量交叉）。

### C050 的包、双层数值判据与 oneTile 证据

三族六个内核（`softmax`、`softmax_tail`、`softmax_online`、`softmax_online_tail`、`norm`、`norm_tail`，`N=16` 双 8-lane 窗口与 `N=13` 的 `8+5` 尾块窗口）复用 C049 的 `rvv_frame` 契约，BF16 入出、FP32 内部算术、显式 RNE `vfncvtbf16.f.f.w` 收窄、零 scratch 向量 store。指令覆盖审计新增 `vfdiv.vv`（属既有 `READY` 类 `rvv.fp32_vector_ieee_and_flags`），未放宽未覆盖指令拒绝边界。

双层数值判据由纯整数/`Fraction`（含 `math.isqrt`，零 `float`/`libm`）独立 oracle（`verification/oracle/softmax_norm_scenarios.py`，入口 `oracle_main.py w5softmax`）闭合，场景文件为 `verification/scenarios/w5_softmax_smoke.yaml`：

- **(a) ISA 层**：按封印指令序逐条重放真实 RVV FP32 算术、RNE 收窄与 IEEE `fflags`，与 oneTile C2 RTL 实跑的 HBM 输出字节、任务所属 RVV 退休流 `fflags` 账本、逐指令退休 witness 计数及被动 L1 SRAM 写使能探针（`store_guard`）全量比对。
- **(b) 数学 sanity 层**：独立计算高精度精确 `softmax(X)` 与精确 `LayerNorm(X, scale, shift)`，且 `check_input_domain` 强制核验全部输入有限且 `X` 落在声明域 `[-256, +256]` 内（即使重算全部 pin，超域 `X` 如全 `+512.0` 仍以 `INPUT_OUT_OF_DOMAIN` 拒绝）。`v12` 仅对 `softmax` / `softmax_online` 封印有理误差上界 `1/256 ≈ 0.00390625`（四例实测 `0.000135457`、`0.000432624`、`0.000479594`、`0.000975636`）；`norm`（`N=16` full）提供本卡要求的独立精确零误差正例（16 个 lane 精确有理误差全为 **`0`**）；`norm_tail` 在 `v12` 中无全域常数误差封印（两趟 FP32 `mean`/仿射相减在域内高杠杆抵消如 `X=[128]*12+[129], scale=256, shift=74` 时，FP32 均值舍入会按 `O((max|X|*|scale|/std)*2^-24)` 放大，实测 lane 0 误差 `0.003246852` 但与 C047 ISA oracle `0x3de2` 逐位一致），因此 `norm_tail` 采用第一性原理条件感知前向舍入界 `norm_fp32_bf16_forward_bound` 而非不成立的抵消后 `|e|` 启发式。反自洽单测同时证明篡改多项式系数（`c1=0`）、省略 online 重标定、篡改 `norm_tail` 输出或用 `cn_softmax_onetile/v1` 包装 C049 `w5_rvv_smoke.yaml`（如 `pow`）均会被对应判据或驱动直接拒绝（跨族 wrapper 退出码 `3` 且无 `cs1_manifest.json`）。

G1 已从 v11 定向重开为 v12（SHA-256 `7b7f967cae31a7f12e92a58e63b9d302ffd66bb7f5c01ac52b73a2942ca9dd6c`；v11 原件保留为 `protocol/PROTOCOL_FREEZE.v11.json`），仅 `w5_package.contract.yaml` 变化，八份生成物与 `coverage_table_projection` 摘要逐字节不变；C048+C049 共 40 个历史槽包哈希 0 差异，`attempt-002` 全量重打包的 52 个槽包（104 份 `package.json`/`image.elf`）与 `attempt-001` 逐字节一致。

**C043 集成缺陷修复（W3-02 真实 kernel 闭合）**：首次在 oneTile RTL 上实跑 `softmax` 时，未掩码 unit-stride `vle32.v` 在长依赖 `FALU` 链（`CN_EXP_APPROX`）之后从 `LsuV3` 提前返回 native parent-key 响应，而该指令仍排队在 `RvvCore` 的 `CQ/LCQ/UQ` 中尚未抵达 `rvv_backend_dispatch`，导致 `rvv_backend_lsu_remap.sv` 误判 `rsp_unmatched` 并弹出丢弃完成包。已在 `patches/w3/0202-rvv-cfg-flags-lsu-cancel.patch` 中为 `rvv_backend.sv` 暴露 `u_command_queue`/`u_legal_command_queue`/`u_uop_queue` 的 `fifo_data`/`entry_count`，按每个 LSU 响应 lane 的精确待发射父身份 `{owner_id, ctx_generation, owner_op_seq}`（并在 `UQ` 叠加方向与目的寄存器 `dst_index`）计算 `lsu_res_predp_hit`，由 `rvv_backend_lsu_remap.sv` 在 `u_lsu_res` 保持 `multi_fifo` 前缀弹出并仅在 `txn_parent_valid && !txn_tag_valid && subop_id==0 && n_cand==0 && lsu_res_predp_hit_i[i]` 时暂留早到响应——不再以粗粒度 Context 占用阻塞队头未匹配响应，也不改变 `3f_parent_reject` 外部非法 key 拒绝与 stale generation 丢弃语义。已在 `rtl/vme/unit/tb_rvv_lsu_owner.sv` / `verification/unit/w3/test_w3_c043.py` 新增永久回归 `3i_parent_predp_hold` 与 `3j_predp_foreign_head`（`u_lsu_res` 队头外来响应在 Context 0 持续忙且含 RAW 阻塞 `vfmul.vv` 时立即弹出记 `foreign_unmatched=1` 且不阻塞后续有效早到拍；`cn unit --suite w3`：**74 passed, 1 skipped**，3/3 C043 mutant 检出）。

正式 C2 库 `out/coral_nexus/C050/attempt-002/build/libcn_cosim.so`（SHA-256 `d410db931cb0ca7d850ff9c2f8417924bcf3e3bb749ee42e8564a4d623e18592`，`materialize_manifest_sha256` `1ef41d17b2ed70d84f1949ee6e183bfa09d5c77c7dcaac5594e96be224ac74a1`，`work_tree_digest` `acf4386f8785016b8ca8da7e1ff21d6ed0334296099df1502fbd3ef458c3b688`；历史 `attempt-001` 完整保留未改）上按本卡已发布验证配方全量实跑结果：

- **C050 六例（`attempt-002/softmax.yaml`）**：全部冷启动 **PASS**（exit 0，31s），共 174 字节实际 HBM 输出与 oracle 逐字节一致，RVV `fflags` 账本均为 `0x01`（`NX`），每例 `store_guard.status == "verified"`（精确两次 store 写使能，尾块第二窗精确 10 字节）、`unclosed == []`、`residual_pending == []`、`fault_records == []`。
- **评审探针（同库）**：`wrong_family.yaml`（`cn_softmax_onetile/v1` + `w5_rvv_smoke.yaml` / `pow`）在启动前以 exit `3` 拒绝且无 `cs1_manifest.json`；域内仿射抵消 `norm_tail` 探针（`X=[128]*12+[129], scale=256, shift=74`）在真实 RTL 上 **PASS**（exit 0，lane 0 为 `0x3de2`，与 ISA oracle 逐位一致）。
- **同库回归闭包**：C049 十二例（`w5_rvv_smoke.yaml`）、C048 八例（`w5_matmul_smoke.yaml`）、双 Context 并发 matmul（`matmul_dual_onetile.yaml`，`ctx0`/`ctx1`/`dual` 全过且生命周期与退休窗口重叠）均在同一 `.so` 上 **PASS**（exit 0）；未把整个 W5-03 或 G3 gate 标为完成。

**C050 VERIFIED_NOT_COMMITTED；可向 C052/C053 交接。** 正式封印后 G1 为 **8/8 PASS**，`contracts` 为 **1495 passed**，`w7` 为 **309 passed**，`w3` 为 **74 passed / 1 skipped**，`w5` 为 **347 passed**。最新验收收据见 `out/coral_nexus/C050/attempt-002/acceptance/receipt.json`（SHA-256 `1b9f4cf7edb13d3751eec03f7fdb54aaad6b05a6fbe806361d71e6a302f88ad5`）；证据归档 `out/coral_nexus/C050/attempt-002/C050-acceptance.tar.gz`（SHA-256 `ed7783b47093726ba7ce4801031d18d141b5a128927d704cf959b5d3ae81c71a`）包含正式 `.so`、物化清单、两槽发布包、正反构建收据、六例实际输出/退休流/SRAM 探针、评审探针及同库回归摘要；`attempt-001`（收据 `bf733161…`、归档 `80874a01…`）原样保留。

<a id="c051"></a>

## C051 — 有界 scan/recurrence 状态 kernel

- **任务**：W5-03
- **前置**：C049
- **建议 commit**：`feat(coral-kernels): bounded scan/recurrence state kernels with declared equations (W5-03)`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.3（recurrence=KV 累加/状态机类）；T-56 口径（直线受控循环合法、非法控制流静态拒）；C049 原语。
- **修改边界**：H：`kernels/library/recurrence/`（含 scan 变体：`*.S/*.c`+binding+链接脚本）、`kernels/bindings/cs1_reference.yaml` 登记；V：`pipeline_validator/tests/test_w5_recurrence.py`。
- **实现步骤**：
  1. **真实 scan/recurrence 方程源自所选 kernel 的 binding 声明**：如 `s_t = α·s_{t-1} + x_t`（α、x_t 为声明 inputs 的逐步入界乘加）与 prefix_sum（profile 显式声明：定长步、逐步入界加法、无累加重排）；KV-cache 状态累加为每步真实 FMA 更新的状态方程实例——binding 必须声明状态方程、初值、步数上界、状态窗口与期望每步 FP 操作计数，输出状态与声明 inputs 按方程一致；**不把 KV 字节搬运当计算**：纯 `vle/vse` 搬运（KV append）不满足方程/计数声明，族校验必须拒绝。
  2. 有界性：迭代数与状态窗口按 manifest 上界静态可查（超界=构建拒）；直线受控循环形态（T-56）；`ctx_generation`/代际无关的纯计算体（区域/事件语义由外层 scalar helper 包裹，复用 C038）。
  3. 数值判据本卡闭合：≥1 独立精确可算正例（scan 方程逐步精确可算）——oneTile cosim 真跑后输出状态/outputs+flags 与 C047 oracle 按封印指令序 bitwise 比对＋方程一致性（状态=方程(声明 inputs)）；≥2 变体（不同方程/界）；封印+oneTile 场景本卡生成；负例=KV 拷贝冒充 recurrence → 族校验 FAIL（方程/FP 计数不匹配）、界超限 → 构建拒。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  # 从仓库根目录执行，EVIDENCE 为仓库内新的相对路径。单个 recurrence_kv 包不足以跑 4 例。
  cn package --binding "$H/kernels/bindings/recurrence_kv.yaml" --config "$C2" --out "$EVIDENCE/package"
  cn package --binding "$H/kernels/bindings/cs1_reference.yaml" --config "$C2" --out "$EVIDENCE/packages"
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit"
  CN_BUILD_VME_NATIVE=1 cn build --config "$C2" --out "$EVIDENCE/build"
  python - "$H/verification/scenarios/w5_recurrence_smoke.yaml" "$EVIDENCE" <<'PY'
  import sys
  from pathlib import Path
  import yaml
  scenario, out = map(Path, sys.argv[1:])
  plan = yaml.safe_load(scenario.read_bytes())
  plan["package_root"] = str(out / "packages")
  (out / "recurrence.yaml").write_text(yaml.safe_dump(plan, sort_keys=False))
  PY
  cn cosim --scenario "$EVIDENCE/recurrence.yaml" --backend rtl --rtl-tile-mask 0x1 \
    --config "$C2" --library "$EVIDENCE/build/libcn_cosim.so" --out "$EVIDENCE/cosim"
  ```
- **通过/交接**：方程声明+每步 FP 计数校验+精确正例 bitwise/方程一致过+搬运冒充负例 FAIL 留证；消费者 C052（族闭合）、C053（全量交叉）。

### C051 的包、T-56 循环/FP 计数审计、双层数值判据与 oneTile 证据

两族四个内核（`recurrence_kv` `T=8,N=8`、`recurrence_kv_tail` `T=8,N=5`、`scan_prefix` `T=16,N=8`、`scan_prefix_tail` `T=16,N=5`）复用 C049/C050 的 `rvv_frame` 契约，BF16 入出、FP32 内部状态维护（禁止中途截断回 BF16）、显式 RNE `vfncvtbf16.f.f.w` 收窄、零 scratch 向量 store（每例 scratch 均 544 B）。指令覆盖审计新增 `vfmacc.vv`（属既有 `READY` 类 `rvv.fp32_vector_ieee_and_flags`），未覆盖的 `vfnmacc.vv` 等仍以 `INSTRUCTION_NOT_COVERED` 拒收。

**T-56 受控循环与反 KV 搬运审计（构建 + 只读 Loader + 运行时三道防线）**：

- **静态受控循环审计（`audit_controlled_loops`）**：全段始终经过 `coverage_report` 指令白名单校验；仅允许互不重叠的后向 `bne reg, x0, header`、循环入口计数器静态常量证明（`1..4096`）、循环体内唯一 `addi reg, reg, -1`，且禁止任何 scalar helper CSR（`0x73`）出现在循环区间内，违规分别以 `UNCONTROLLED_CONTROL_FLOW` / `HELPER_IN_BRANCH` 拒收；循环出口健全保留未被循环体改写的常量寄存器（R3）；动态指令计数 `effective_forms` 严格仅累计从真实 `e_entry` 可达至首条 `nexus.task.ret` 终止符为止的区间，终止后尾段或入口前死代码贡献 `0` 次（R2）。
- **反 KV 搬运与逐输出步计数门禁（`verify_recurrence_fp_ops` + `grade_recurrence_fp_steps`）**：根据可达区间静态证明的动态执行次数精确校验 `effective_forms[op] == T * fp_ops_per_step[op]`（`recurrence` 须恰有 8 次 `vfmacc.vv` + 8 次 `vfncvtbf16.f.f.w`；`scan` 须恰有 16 次 `vfadd.vv` + 16 次 `vfncvtbf16.f.f.w`）。真实 `clang + ld.bfd` 装配的纯 `vle16.v`/`vse16.v` KV 字节搬运 ELF 以及“`CN_TASK_RET` 前 7 步 + 终止后不可达 1 步补齐”ELF，在构建审计与独立只读 `Loader` 均对同一份链接产物以 `RECURRENCE_FP_COUNT_MISMATCH` 拒收（源码 `.S`、命令、`.elf`/`.dis` 与摘要均归档，R2/R6）；运行时 cosim 驱动同步按每次退休输出 store（`vse16.v`）切分步界核验每步精确 FP 计数并禁止末次 store 后的尾随 FP 操作（`per_step_fp_ops_match: true`、`observed_output_steps == steps`、`trailing_fp_ops_after_last_store: {}`，可拒绝 `[0, 2]` 相邻步拼批，R2）。

双层数值判据由纯整数/`Fraction`（零 `float`/`numpy`/`libm`）独立 oracle（`verification/oracle/recurrence_scenarios.py`，入口 `oracle_main.py w5recurrence`）闭合，场景文件为 `verification/scenarios/w5_recurrence_smoke.yaml`：

- **(a) ISA 层与身份绑定**：场景与 `plan_from_case` 强校验 `name == case_name_for(family, variant)`（严格绑定 `(family, variant, kernel, package_dir)`），且 `native_rvv.run_plan` 在检查/加载 RTL 库前先完成 schema 与全部 case 校验——保留 `recurrence_kv_tail` 名称但复制 full 内容的错标场景在加载 RTL 库前即以 `BAD_CASE_IDENTITY`（exit `3`）拒收且零成功收据（R1）。按封印指令序逐条重放 `bitwise_rvv_fp32.vfmacc_vv` / `vfadd_vv` / `vfncvtbf16_f_f_w` 与 IEEE `fflags`，与 oneTile C2 RTL 实跑的 HBM 输出字节、任务所属 RVV 退休 `fflags` 账本、逐指令退休 witness、逐输出步 `recurrence_fp_audit` 与被动 L1 SRAM 写使能探针（`store_guard`）全量比对。
- **(b) 数学 sanity 与区分向量层**：`check_input_domain` 强制核验全部输入有限且位于声明域（`recurrence`：`X∈[-64,+64]`、`α∈[-1,+1]`；`scan`：`X∈[-256,+256]`；超域输入即使重算全部 pin 仍以 `INPUT_OUT_OF_DOMAIN` 拒收）；通用 `math_sanity_check` 按封印方程与第一性原理 FP32 递推 + BF16 RNE 前向舍入界 `recurrence_fp32_bf16_forward_bound` 判定任意合法域内输入（如 `α=0` 时 `Y==X` 或含舍入的 full scan `[1, 1/256, ...]` 均合法通过，R5）；“精确零误差”与“与搬运可区分（`Y != X`）”则通过 `check_canonical_vector_properties` 显式绑定到指定验收向量——`scan_prefix`（`16×8` 共 128 格）精确有理误差全为 **`0`**（`rvv_flags_delta == 0`），`recurrence_kv` Lane 1 第 2 步以域内 `α = 0.5 + 2^-8 (0x3f01)`、`x = -(0.5 + 2^-8) (0xbf01)` 实测 `0x3381`（同时区分非融合 `0x3380`、BF16 截断状态 `0x0000` 和 KV 搬运 `0xbf01`），`scan_prefix_tail` Lane 0 第 3 步实测 `0x0000`（严格区分重结合求和）。跨族 wrapper 单测同时断言实际/期望 schema 拒绝原因与正确配对对照（R4）。

G1 已从 v12 定向重开为 v13（SHA-256 `9920b459fbf8847a70e59fd21a3fec5f9ed42f38da8d50075914b1ae7c3ba939`；v12 原件保留为 `protocol/PROTOCOL_FREEZE.v12.json`），仅 `w5_package.contract.yaml` 变化，八份生成物与 `coverage_table_projection` 摘要逐字节不变；`attempt-002` 全量重打包的 60 槽包与 `attempt-001` 逐字节一致，C048+C049+C050 共 52 个历史槽包哈希 0 差异（`compat/hash_check.json`）。

正式 C2 库 `out/coral_nexus/C051/attempt-002/build/libcn_cosim.so`（SHA-256 `d410db931cb0ca7d850ff9c2f8417924bcf3e3bb749ee42e8564a4d623e18592`，`materialize_manifest_sha256` `84228c1bd5665c5d67f6d05be199b59eacf1802ebd776ff255ebecfffa9bf8c6`，`work_tree_digest` `c56ff2c1d6236d2869a45b94df01351f7612c00c4f64c271646381e9bd5b7b01`，与新鲜 `sources_tool.py materialize` 一致；历史 `attempt-001` 与 `reviewer-duA015` 完整保留未改）上全量实跑结果：

- **C051 四例（`attempt-002/recurrence.yaml`）**：全部冷启动 **PASS**（exit 0，11s），共 624 字节实际 HBM 输出与 oracle 逐字节一致（`recurrence_kv` 128 B / 4747 周期 / ledger `0x01`；`recurrence_kv_tail` 80 B / 4464 周期 / ledger `0x01`；`scan_prefix` 256 B / 4638 周期 / ledger `0x00`；`scan_prefix_tail` 160 B / 4210 周期 / ledger `0x01`），每例 `store_guard.status == "verified"`（含尾块跨 32 B 行边界的 10 B 步长写使能）、逐输出步 `recurrence_fp_audit.verified == true`（`per_step_fp_ops_match: true`，48/48 步完全吻合且无尾随 FP 操作）、`unclosed == []`、`residual_pending == []`、`fault_records == []`。
- **评审负例探针（同库，`attempt-002/negatives/`）**：`mislabeled_tail_as_full.yaml`（R1）在加载 RTL 库前以 exit `3` / `BAD_CASE_IDENTITY` 拒收且无成功收据；`wrong_family.yaml`（R4）以 exit `3` 拒收且无 `cs1_manifest.json`；真实 `clang + ld.bfd` 装配的 `kv_byte_copy_slot_A.elf` 与 `post_task_ret_fp_pad_slot_A.elf`（R2/R6）均在构建审计与只读 Loader 双双以 `RECURRENCE_FP_COUNT_MISMATCH` 拒收；4 类缺字段/超步界构建负例全部退出 1 且零产物。
- **同库回归闭包（`attempt-001` 同库基线）**：C050 六例（`w5_softmax_smoke.yaml`）、C049 十二例（`w5_rvv_smoke.yaml`）、C048 八例（`w5_matmul_smoke.yaml`）、双 Context 并发 matmul（`matmul_dual_onetile.yaml`，`ctx0`/`ctx1`/`dual` 全过）均在同一 `.so` 上 **PASS**（exit 0）。

**C051 VERIFIED_NOT_COMMITTED；已响应 `review/C051_completion_review.md` R1–R6 并可向 C052/C053 交接。** 正式封印后 `cn sources verify` PASS，G1 为 **8/8 PASS**，`w5` 为 **374 passed**（`attempt-001` 基线 `contracts` **1496 passed**、`w7` **309 passed**）。最新验收收据见 `out/coral_nexus/C051/attempt-002/acceptance/receipt.json`（SHA-256 `8b908ab514f7f80b138db54e678423baa8bd0887d8ba055ab1cea31109683c6c`）；证据归档 `out/coral_nexus/C051/attempt-002/C051-acceptance.tar.gz`（SHA-256 `5f6f26704da432ea7df29a02f12b48a295240a44015fb814d69d498f6cab7a47`）包含正式 `.so`、物化清单、两槽发布包、可独立复现的负例材料（`.S`/`.elf`/`.dis`/错标场景/收据）、四例实际输出/退休流/SRAM 探针及 G1 报告；`attempt-001`（收据 `976880dc…`、归档 `9ae6a79a…`）与 `reviewer-duA015` 原样保留。

**复审尾项闭合（`review/C051_attempt_002_rereview.md` N1/N2）**：`pipeline_validator/package/seal.py` 与 `instruction_coverage.py` 已补齐 `entry_addr == text_base` 强约束（与 Builder 对齐，违例报 `ENTRY_MISMATCH`）并对 `[0 .. 首条 nexus.task.ret]` 可达前缀及全段双检 `verify_helper_sequence`（N1）；`pipeline_validator/cosim/native_rvv.py` 仅在 `case.recurrence_bounds` 存在且指令位于被跟踪集合时累计 `retired_forms_in_order`（N2）。`test_w5_recurrence.py` **23/23 PASS**，补充收据见 `out/coral_nexus/C051/attempt-003/n1_n2_receipt.json`（`attempt-001`/`attempt-002` 原样保留）。

<a id="c052"></a>

## C052 — 计算库资源再核验与源节点到映像映射

- **任务**：W5-02, W5-03
- **前置**：C048, C050, C051
- **建议 commit**：`feat(coral-kernels): library-wide resource re-freeze and source-node to image mapping (W5-02, W5-03)`
- **输入/先读**：`../implementation/W5_Kernel_Image_Runtime_Plan.md` §4.2（slot_freeze 机制与负例）、§4.3；C038/C048..C051 已封印 package 全集；C019 容量证明与 cs1_c2 slot 参数。
- **修改边界**：H：`kernels/bindings/cs1_reference.yaml` 闭合（集合唯一入口；冻结 slot 参数与映射本体写进 manifest/`cs1_reference.yaml`，消费方读 manifest 不读报告）；实测原始报告与映射报告落 `$EVIDENCE` 不进源码树；V：`pipeline_validator/tests/test_w5_library_closure.py`。
- **实现步骤**：
  1. 全族重测 text/静态数据/stack/scratch/spill 上界（readelf/map+受控模板调用图静态分析），对 cs1_c2 slot 容量逐 bank/指令存储累计复核（越限=构建拒；阈值取 manifest 注入，不硬编码）。
  2. 源节点→映像映射：`cs1_reference.yaml` 中每个抽象计算节点→kernel id→封印映像 sha256+binding hash；映射与实际映像反汇编/map 一致（T-32 口径）；映射报告落 `$EVIDENCE`（本体在 `cs1_reference.yaml`）。
  3. 计算族闭合：matmul/conv/QK/AV、add/relu/pow/reduce/RoPE/packing、softmax/online softmax/norm、scan/recurrence，加 G2 scalar 控制基础集；正例与边界变体必须实际执行。MFE indexed/gather/scatter 在 C055/C056，不能称其已由 G2 提供，也不能用它阻塞本计算库验收。
  4. `cs1_reference.yaml` 全集 package round-trip 重放（封印/加载/重载 hash 一致）。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn package --binding "$H/kernels/bindings/cs1_reference.yaml" --config "$C2" --out "$EVIDENCE/package"  # package=C037；全集重放
  cn unit --suite w5 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 library closure cases
  ```
- **通过/交接**：容量复核/映射一致/族闭合检查全过（证据在 `$EVIDENCE`）+负例（删族 FAIL、容量越限拒、同 (program_id,version) 不同 manifest_hash 登记拒）留证；消费者 C053（场景引用唯一库入口）、C054（族完整性 gate 输入）；W5-03 全族与 W5-02 资源面在本卡收口，任务级 DONE 以 master 关闭表为准。

### C052 的全库资源再核验、T-32 源节点映射、全集重放与 31 内核实跑证据

`hardware/coral_nexus/kernels/bindings/cs1_reference.yaml` 作为 `cs1_c2` 唯一计算库入口已完成族闭合、冻结 `slot_parameters` 与 31 项 T-32 `source_node_map` 封印，并在 `out/coral_nexus/C052/attempt-002` 中逐项闭合了 `design/coral_nexus_tile/execution/C052_acceptance_review.md` 的 R1–R5 全部评审意见（`attempt-001` 与 `reviewer-1DTULX` 原样保留；原始实测报告与映射报告严格输出至 `$EVIDENCE/package/`，不落源码树；`PROTOCOL_FREEZE.json` 保持 v13 逐字节不变）：

- **全族闭合、变体身份绑定与延后边界（R2/R3）**：闭合 15 个 G3 计算族 × `[full, tail]`（4 族 8 个 VME 核：`matmul_kblock`、`conv_im2col`、`qk_transpose`、`av_product`；11 族 22 个 RVV 核：`add`、`relu`、`pow`、`reduce_sum`、`rope`、`packing`、`softmax`、`softmax_online`、`norm`、`recurrence`、`scan`）外加 G2 `scalar_foundation` 控制基础集（`scalar_ctl_v1` / `K-SCALAR-ADD7`，`variant: base`），合计 **31 个内核 / 62 个两槽发布包**。MFE indexed 族 `gather` 与 `scatter` 在 `deferred_families` 中显式标记 `status: deferred_to_g4`、`owner_cards: [C055, C056]`，与 `w5_package.contract.yaml` `required_kernel_families` 构成无遗漏划分，既不误宣称由 G2 提供也不阻塞本计算库验收。`vme_kernel_build.contract_variant_map` 与 `library_closure._physical_variant_for_package` 独立从已封印 W5 合同注册身份及 A/B 实物形状/`mode_table` 建立 `(family, variant, kernel_id)` 一一对应（对调 `scan_prefix`/`scan_prefix_tail` 的 `full`/`tail` 标签以 `VARIANT_MISMATCH` 拒收，R2）；`package_build._build_collection` 将预检解析行直接透传给 VME/RVV/scalar 子构建并在编译前校验源码存在性与 stem 一致性（缺失源码报 `NO_SOURCE`、错指源码报 `IDENTITY_MISMATCH`，R3）。
- **全库静态资源重测与编译 Frame 预留核对（R1/R4，manifest 注入阈值、零硬编码）**：对全部 62 个链接 ELF 逐个执行 `riscv64-unknown-elf-readelf -SW`、`llvm-objdump -d`、`SHT_SYMTAB`，以及闭合支持指令集（RV32I/Zicsr + RVV + `zvt_disasm` Zvt）操作数语义解码与 CFG 必经 `a0` 派生基址不动点证明（覆盖 `ra`/`sp` 的**读与写**、`a0` 覆写、调用/未建模编码及非 `a0` 派生访存基址，违例均报 `STACK_BOUND_UNPROVEN`，R4）；并逐槽读取 A/B 两份已封印 `compiled_program.json` 的 `tile_program.layout.reserved_bytes` 与 `per_bank_bytes`，与 `package.json` `resource_manifest` 及发布 `slot_freeze.json` 逐项对齐（R1）：
  - `max_text_bytes` = **1412 B**（`softmax_online_tail`）<= **4096 B/slot**；两槽最坏累计 ITCM = **2824 B** <= **8192 B**；
  - `max_static_data_bytes` = `max_stack_bytes` = `max_spill_bytes` = **0 B**；
  - 分列逻辑活跃范围（`frame_live_bytes_per_context`）、最小条带对齐值（`frame_min_aligned_bytes_per_context`）与 `TASK_COMMIT` 实际发送的编译预留（`frame_reservation_bytes_per_context = layout.reserved_bytes`）：`softmax`/`softmax_tail`/`softmax_online`/`softmax_online_tail` 为 `2944 < 3072 < 4096 B/Context`（双 Context 保守单 bank 需求 **8192 B**），`scan_prefix`/`scan_prefix_tail` 为 `2592 < 3072 < 4096 B/Context`（双 Context 保守单 bank 需求 **8192 B**）；全库峰值仍由 `qk_transpose` 决定（`max_frame_scratch_bytes` = **2048 B**，`max_frame_live_bytes_per_context` = `max_frame_reservation_bytes_per_context` = **5120 B**，`context_count=2` 单 bank 最坏占用 = **10240 B** <= **63488 B**）。
- **T-32 源节点映射、62 槽包 round-trip 重放与兼容性证明**：`cs1_reference.yaml` 的 31 条 `source_node_map` 与实测 ELF 符号表、反汇编、两槽编译布局及封印包逐字段核对一致；62/62 槽包经独立只读 `Loader` 重载与 `seal()` 重算哈希零差异（`reload_identical: true`）且逐核通过两槽 `ProgramResidencyManager` 共存校验。原始报告落盘 `out/coral_nexus/C052/attempt-002/package/resource_verification_report.json` 与 `source_node_mapping_report.json`。`out/coral_nexus/C052/attempt-002/compat_vs_attempt001.json` 证明相较 `attempt-001`：62/62 份 `image.elf` 与 62/62 份 `compiled_program.json` 逐字节完全一致，50/62 份 `package.json` 逐字节完全一致，仅受 R1 影响的 6 个内核（12 槽，`softmax*` 与 `scan_prefix*`）因 `slot_freeze.json` 预留由 `3072` 修正为 `4096` 而更新 `package_hash`。
- **31 个内核、32 次 OneTile C2 RTL 实跑闭合**：复用已核验新鲜度的 C2 RTL 库 `out/coral_nexus/C052/attempt-002/build/libcn_cosim.so`（SHA-256 `d410db931cb0ca7d850ff9c2f8417924bcf3e3bb749ee42e8564a4d623e18592`，`work_tree_digest` `c56ff2c1d6236d2869a45b94df01351f7612c00c4f64c271646381e9bd5b7b01`，`build_freshness.json` 确认 `matches_current_sources: true`），直接消费 `out/coral_nexus/C052/attempt-002/package` 执行全部 **31 个内核、32 次运行**（30 个计算核 Slot A 共 4,040 B 实际 HBM 输出逐字节对拍 + G2 `scalar_ctl_v1` Slot A/B 两次运行，不宣称 62 个槽均上过 RTL），全部 **PASS**（exit 0）：
  - `cosim/vme`（`w5_matmul_smoke.yaml`，8/8 PASS）、`cosim/rvv`（`w5_rvv_smoke.yaml`，12/12 PASS）、`cosim/softmax`（`w5_softmax_smoke.yaml`，6/6 PASS，覆盖 4 个 R1 更新核）、`cosim/recurrence`（`w5_recurrence_smoke.yaml`，4/4 PASS，覆盖 2 个 R1 更新核 `scan_prefix`/`scan_prefix_tail`）；
  - G2 `scalar_ctl_v1`（`K-SCALAR-ADD7`）双槽实跑 `cosim/scalar_slot_a` 与 `cosim/scalar_slot_b` 均 **PASS**（各 1213 周期、精确 36 条退休记录、逐字节命中黄金输出）。
- **负例拒收留证（23/23 全部拒收，`out/coral_nexus/C052/attempt-002/negatives/negative_receipt.json`，R1–R5）**：删族/删尾块/删 G2 scalar 基础集经真实 `cn package` 退出 1（`MISSING_FAMILY`）且零发布包；R1 旧 `3072 B` 映射与篡改 `slot_freeze.json` 分别以 `SOURCE_NODE_MAP_MISMATCH` / `FRAME_RESERVATION_MISMATCH` 拒收；R2 对调 `scan_prefix` full/tail 标签经真实 `cn package` 退出 1（`VARIANT_MISMATCH`）；R3 集合副本缺失源码与错指源码经真实 `cn package` 在编译前退出 1（`NO_SOURCE` / `IDENTITY_MISMATCH`）；R4 实装 `lw t0, 0(sp)`、`vse16.v v4, (sp)`、非 `a0` 基址 `sw` 及未建模 `auipc` 四个 ELF 均报 `STACK_BOUND_UNPROVEN`；manifest 注入阈值越限触发 `TEXT_EXCEEDS_CAPACITY`（单槽与两槽累计）、`BANK_CAPACITY` 与 `UPPER_BOUND_MISMATCH`；真实 `clang` 编译的超限源码 `oversized_rvv_pow.S` 在**链接前可重定位目标文件阶段**（`rvv_pow.o`，SHA-256 `2be1487e719bdfb0e55259dd2d7a690237fef5cff0aaf7f7e55be663abeef378`，`.text = 4400 B > 4096 B`）以 `TEXT_EXCEEDS_SLOT` 提前拒收且未产出链接后可执行 ELF（R5）；4 项 T-32 映射篡改均以 `SOURCE_NODE_MAP_MISMATCH` 拒收；同 `(program_id=1, version=1)` 不同 `package_hash` 在 `ProgramResidencyManager`（`IDENTITY_CONFLICT`）与 `ProgramService`（`IMAGE_IDENTITY_CONFLICT`）双双拒收。

**C052 VERIFIED_NOT_COMMITTED；已闭合 `design/coral_nexus_tile/execution/C052_acceptance_review.md` R1–R5，W5-03 全族与 W5-02 资源面已收口，可向 C053/C054 交接。** `cn sources verify` PASS，原始 `g1_final/g1_gate_report.json` 为 **8/8 PASS**（R5 汇总核对 `passed_checks: 8 / total_checks: 8`），`cn unit --suite w5 --config hardware/coral_nexus/configs/cs1_c2.yaml` 为 **393 passed, 0 failed**（含 `pipeline_validator/tests/test_w5_library_closure.py` 19 项闭环正负用例）。最新验收收据见 `out/coral_nexus/C052/attempt-002/acceptance/receipt.json`（SHA-256 `a9382081e878467a243d1f1420fcdd9007dda5c3e90107c8d04e93c900c897a7`）；证据归档 `out/coral_nexus/C052/attempt-002/C052-acceptance.tar.gz`（SHA-256 `b05d8735a377dd7455f6e4762c3dc7425a12624e75b225b569c56996dd4830b8`）；`attempt-001`（收据 `20f47bef…`、归档 `1de061a2…`）与 `reviewer-1DTULX` 原样保留。

<a id="c053"></a>

## C053 — 数值、区域与尾块正负端到端用例

- **任务**：W3-05
- **前置**：C052
- **建议 commit**：`feat(coral-verify): G3 malignant numeric/region scenarios with bitwise and lease-closure verdicts (W3-05)`
- **输入/先读**：W3 计划 §9/§11、W7 的 G3 适用 T 行；C041 的 C1–C3 基础、C047 数值比较 API、C046 固定矩阵、C052 实际计算库。完整系统 checker 在 C064，行为重放在 C069，本卡不得依赖它们。
- **修改边界**：H（`verification/scenarios/w3_*.yaml`、`verification/matrix/w3_scenarios.yaml` 清单、`scripts/w3_aggregate_manifests.py`）。本卡补齐并注册 G3 区域/终态判据，消费 C047 的 C4 adapter；C6 此时只验证窗口完整性。汇总按显式清单收集预期 run，缺任何场景失败。V 无新增执行路径。
- **实现步骤**：
  1. 场景矩阵：逐 T 写期望终态（成功链 region_done 序、取消/故障链唯一 FAILED 终态、协议故障类型、flags delta 位图；期望 bits 由 C047 oracle 产出、不手写）；仅 N=1 适用注入显式标注；竞争类用 cs1_c2 双 Context。
  2. 每场景真实 oneTile 执行，调用已实现的 C1–C3、C047 数值比较与本卡区域/终态判据。成功链检查 T-62 闭包顺序；取消/故障检查唯一失败终态、真实排空或隔离、不误发成功 region_done。超时未闭合不能通过。预期安全故障可以 case-PASS，但 DUT outcome 仍为故障，不要求它走成功输出链。
  3. 负例：每个合法场景配"去掉声明字段/缺 mset 前导恢复"变体必须被拒（Loader 或运行时 fault 二者之一，按合同定位）；对 checker 期望做 mutation（翻期望位）必须 FAIL，证明 checker 缺陷可检出。
  4. 尾块模板正例：C048 封印的参考表之外尾块模板——Loader 接受、运行时按其自有表通过、数值 bitwise 过，证明模式表非全局白名单；KD-01 向量按 oracle normative 判，raw Spike 差异记诊断不判 FAIL；任何 deviation 逐条列 KD，不静默。
  5. 双 Context 竞争必须包含同一 Tile 上的 `matmul_kblock`：先固定 ctx1 单跑，再让 ctx0、ctx1 同时持有已接受的 Task，使用同一已封印镜像、不同输入和私有输出。两个 Context 的 HBM 字节、RVV/VME flags、退休记录和完成身份分别对拍；超时、丢结果、串 owner 或未归还资源均失败。N=1 的 VME lease 可以串行授予，不要求两个 Context 同拍占用 VME。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  for s in "$H"/verification/scenarios/w3_*.yaml; do
    cn cosim --scenario "$s" --backend rtl --rtl-tile-mask 0x1 --config "$C2" \
       --out "$EVIDENCE/cosim/$(basename "$s" .yaml)"            # cosim=C040；场景本卡生成；每 run 产 run 级 manifest.json
  done
  python "$H/scripts/w3_aggregate_manifests.py" --matrix "$H/verification/matrix/w3_scenarios.yaml" \
    --runs "$EVIDENCE/cosim" --out "$EVIDENCE/cosim/cs1_manifest.json"
  cn verify --manifest "$EVIDENCE/cosim/cs1_manifest.json" --out "$EVIDENCE/verify"   # C047 的数值 adapter＋本卡 G3 判据；无 C069 行为重放
  ```
- **通过/交接**：全场景 verdict 闭合（无 pending/超时）、bitwise 全对、lease 闭包全过、负例与 mutation 成对留证、`$EVIDENCE` 内 malignant 报告偏差逐条列 KD；消费者 C054；本卡 commit 完成，W3-05 任务级 DONE 以 master 关闭表为准。

### C053 的 RTL 取消排水最小修复、全族端到端与评审闭环证据（attempt-002）

**提交状态：`COMMITTED`（W3-05）。** 以下 `VERIFIED_NOT_COMMITTED` 是 `attempt-002` 收据签发时的状态；提交与原收据通过 commit 正文中的归档摘要关联。

**C053 `VERIFIED_NOT_COMMITTED`；已全面闭合 `design/coral_nexus_tile/execution/C053_acceptance_review.md` 全部 R1–R10 评审意见与 W3-05 数值/区域/尾块正负端到端用例，可向 C054 交接。** 本卡基于新鲜重建的原生 `cs1_c2` RTL 库 `out/coral_nexus/C053/attempt-002/build/libcn_cosim.so`（SHA-256 `6387f96575f79826f4fd67a25276a0c19ba7b6cfe91b46d8eaa2888522713a87`，`materialize_manifest_sha256` `fc5fb52f903fa1573f1f092c9e999db12cdedfb9d8c45a5b8084bd7e95bf82ca`，`work_tree_digest` `3cc8fd2e1305f085ba3a033cf74220580e75fdebd7af21b6cec09a858275894d`，`build_freshness.json` 校验与当前源码重物化一致；未改动 `upstream/` 与 `protocol/`，`freeze_check.py verify` 为 `ok`）及同源码现打包生成的 31 内核 / 62 槽发布包（`package_compat.json` 验证与 `attempt-001` 逐字节一致）：

- **真实 RTL 缺陷修复与被动硬件探针（闭合 R2/R3/R8）**：
  1. `vec_dbus_bridge.sv` 在 `B_IDLE`/`B_LAUNCH` 对不撤回 `vdbus_valid_i` 的已取消 Context DBus beat 隔离应答（`rdata=0`、`canc_q++`、零 SRAM 副作用），`coral_tile_scalar_top.sv` 将 `u_lsu.cancel_i` 改为 `vec_cancel` 上升沿单拍脉冲 `lsu_cancel_pulse`；`tb_vec_dbus_bridge.sv` 新增 `V12a`（真实 `br_cancel[0]=1` 在多 compound store 银行在飞期间注入且 `issue_enable_i=1`）与 `V12b`（`br_cancel[0]=1` 与 `vec_rsp_valid_o[0]` 同拍碰撞），`test_w4_c048_vec.py` 全过（含 5 个 `vecbus-*.patch` 突变全杀）；
  2. `patches/w2/0410-c053-rob-cancel-cf-drain.patch`（已登记 `patches/series`，W2 单一 owner 检查通过）经 `RetirementPartitionBank.scala` 引入 `perCtxCancelled`，允许被取消 Context 处于 ROB 尾部的控制流指令干净排水；
  3. **R3a/R3b RTL 修复**：`vme_native_engine.sv` 周期对齐导出 `df_fault_pulse_o`/`df_failed_o`/`df_fault_code_o`/`df_fault_group_o`/`df_fault_op_seq_o` 并将非 range 故障码改为 `CN_FAULT_CODE_ENGINE_INTERNAL_FAULT (6)`；`coral_tile_scalar_top.sv` 在 `CN_VME_NATIVE` 下扩至 `FAULT_SOURCES=8`、新增任务级 `flt_valid[7]`（`source=8`、`engine_id=6`、`severity=1`、`code=6`、精确 `ctx_slot`/`op_seq`/`offending_addr={group,code}`）并在 `df_fault` 生效时屏蔽通用标量 freeze 通道同时修正 `flt_vec[3]` 归属；`vme_flags_window.sv` 新增 `cancelled_q[c]`，消除 `w3_vme_cancel` 在 `RETIRE` 后误报 `UNSUPPORTED_ABI` 虚假故障（`tb_c048_native_units.sv` 经 Verilator 实跑 `C048_UNIT_PASS`，`w3_vme_cancel` 线面 `fault_report_wire_count=0`、`task_completion_statuses=["RESET"]`（封印 C017 `TS_RESET`）、`task_completion_fault_refs=[0]`、`vme_results_count=0`）；
  4. **R2 被动硬件探针**：`c041_probe_inc.svh` / `cn_abi.cc` / `cn041_probe.inc` 仅在 `CN_VME_NATIVE` 下零功能扰动输出 `probe/vme_region_raw.jsonl`（`cn_probe_vme_region/v1`），直接采样 `u_vme_engine.u_lease`、`u_mode`、`final_store_visible_q` 与 `mv_output_ready` 真实硬件握手信号（C ABI 与协议头零改动）。
- **11 场景 / 40 次 OneTile C2 RTL 端到端实跑与零豁免 `cn verify`（闭合 R1/R2/R4/R5/R6/R10）**：7 个正向场景全部 **PASS**（`exit 0`），4 个取消/注入故障场景全部达成目标终态（`exit 1`，`outcome_satisfied: true`：`w3_vme_cancel` 1849 周期 `CANCELLED`、`fault_report_wire_count=0`、真实 DUT `trigger_edge_ordinal=1576` 与 `trigger_group_cycle=1607` 分离记录；`w3_vme_missing_mset_fault` 1715 周期 `FAULT`、`context_id=0, severity=1, source=8, engine_id=6, aux0=26` 且探针实测 `df_fault_pulse(ctx=0, fault_group=8, fault_code=25)` + 唯一 `w6_fail_term_ack`；`w3_vme_bad_digest_fault` 1133 周期 `FAULT`；`w3_scalar_bad_digest_fault` 700 周期 `FAULT`）。`c2_partial_order.py` 修复预 FINAL `TICKET_ROLLBACK` 二次释放与 `unjoined_tile` 优先检查，**彻底移除负例 C2/C3 豁免**；`c4_numeric.py` 对 C053 manifest 缺 `g3_runs` 强制 fail-closed；`g3_region_terminal.py` 强制 `matrix_sha256`、`scenario_sha256`、唯一 `run_dir`、一致 `library_sha256`、`manifest.json` 身份一一对应及 RVV/softmax/recurrence 全量 `output.bin` 独立 oracle 校验，并直接基于 `probe/vme_region_raw.jsonl` 与封印 `c048_tm12` 策略表（`w5_c048_mode_tables_v1.json`）校验 T-62/T-68 硬件偏序与 `oracle_main.py` 实测 HBM `vme_hbm_matmul`（零伪造 flags/常量）。汇总 40 次运行 / 292 份证据（`cs1_manifest.json` SHA-256 `a14ddc0b38138cbc8afba1bf8c9cb491eff16ef486a3803e0fa1fa12439d2822`）后，`verify` 与编辑锁定后的最终零漂移 `verify_final`（`verify_report.json` SHA-256 `00309c742784386b8ee907666fbb13c7f2ac0d892642520bd63190e056f69ffc`，`g3_verdict_summary.json` SHA-256 `0d61f8aeeadfd28fdf782dc813e947a875e5fb00dc974d0a0d69bc706f958170`）双双实测 **`verified: true`**（**334/334 checks PASS**、**40/40 runs 全量 `C1=C2=C3=PASS`**、`c048_tm12_verified_count: 5`、`dual_n1_verified: true`、`kd01_hbm_verified_count: 2`、`cancel_verified: true`、`runtime_faults_verified_count: 3`）。明确延后至 CS2 的 T 行保持为 `T-28/n2`、`T-31/cs2_completion`、`T-68/n2`。
- **恶意数值报告与全量负例/突变/回归门禁（闭合 R7/R9）**：`w3_malignant_report.md` 将 `KD-01..KD-04` 严格一一映射至 `known_oracle_deviation.md`（并将 `FLG-01`/`JAM-01`/`ROD-01`/`SPC-01`/`CAN-01`/`SUB-01` 独立归入 Non-KD 节）；`w3_scenarios.yaml` 显式列出全部 8 个 VME 模板负例配对及非 VME 族 `not_applicable` 说明；`w3_run_negatives_and_mutations.py` 闭合 **40/40 静态 Loader 拒收**（8 VME 模板 × 5 变体）、**4/4 RTL 运行期取消/故障**与 **17/17 checker 突变全杀**（`M1..M7` + 新增 `M8a`/`M8b`/`M9a`/`M9b`/`M9c`/`M10a`/`M10b`/`M11`）。全套回归门禁：`cn sources verify` PASS、`G1` **8/8 PASS**、`contracts` **1496 passed**、`w7` **318 passed**、`w5` **393 passed**、`w4` **41 passed**（另 `test_w4_c048_vec` V1–V12b PASS）、`w3` **83 passed, 1 skipped**（另 `tb_c048_native_units` PASS）、`test_w3_c053_checkers` **4 passed**、`test_w3_c053_e2e` **9 passed**、`pipeline_validator/tests/` 全集 **1215 passed, 2 skipped**。最新验收收据见 `out/coral_nexus/C053/attempt-002/acceptance/receipt.json`（SHA-256 `6ad2681addd461486108577704105051f86a5021fd7421654a58a7410221b801`）；轻量证据归档 `out/coral_nexus/C053/attempt-002/C053-acceptance.tar.gz`（54 MB，SHA-256 `c474e6a0ae4a468519644e6ef22e9bc8be06d5e0a078d5ae849be9b855e6e738`）；`attempt-001`（收据 `a7f7a5ba…`、归档 `bcd74b2a…`）与 `reviewer-O2oIJn` 原样保留未改动。

<a id="c054"></a>

## C054 — C4 数值证据与 CN-G3 门

- **任务**：W7-02, W7-03, W7-06
- **前置**：C053
- **建议 commit**：`feat(coral-verify): G3 numeric evidence aggregation and CN-G3 gate (W7-02/03/06)`
- **输入/先读**：`../implementation/W7_Verification_Trace_Plan.md` §8（C4 判据与负例：bit 翻转/精度放大/FP16 替换/以 RVV 冒充 VME 均 FAIL）、§10.4（门形态）、§5（非空 PASS/证据分级/可重放）；C053 全量产物与 manifest；C052 族台账。
- **修改边界**：H（`scripts/handlers/gate_g3.sh`、`verification/gates/g3_gate.py`），聚合 C047 已注册的 C4 adapter 与 C053 判据，复用同一 oracle；验证实际精度、flags、执行引擎和期望值。先由 C053 receipts 生成本 gate 的 `inputs.json`。V 新增 `tests/test_w7_g3_gate.py`，报告只入证据目录。
- **实现步骤**：
  1. C4 数值证据聚合：G3 mandatory 行（T-28 N=1、T-29、T-32、T-62、T-68 N=1 及计算族行）逐行 verdict+evidence hash **重算重跑**（re-hash+重跑 checker，不只看文件存在）；oracle 结果与 KD 清单（KD-01 normative=max-normal、raw 参考差异已登记）进 manifest。
  2. 族完整性 gate（**不省族**）：C052 四族+scalar 基础集全部有已执行场景与非空 PASS 证据；任一族缺席 → gate FAIL 并点名该族（BLOCKED 不顶替 PASS、不静默跳过）。
  3. checker mutation 证据：在 G3 证据集上重放至少各一例 bit 翻转/期望篡改/manifest dangling 引用 → 对应 checker 必须 FAIL（检出能力证明，成对留证）。
  4. CN-G3 门：先生成/取 receipt——把 C053 的 run 级 manifest.json 与 cs1_manifest.json 的路径+hash+检查类型显式写进 `$EVIDENCE/gate/inputs.json`（不指向任意 manifest），`cn gate --stage G3` 从该 inputs.json 读入后校验非空 PASS、证据引用闭合无 dangling、lease 闭包、KD 已裁；退出码语义与总入口一致（0=成立，1=FAIL，2=BLOCKED，3=证据缺失/hash 不符）。
- **验证**：
  ```bash
  : "${EVIDENCE:?按总入口设置本卡新attempt}"
  cn gate --stage G3 --out "$EVIDENCE/gate"        # gate 框架沿 C007/C041 模式，G3 stage 由本卡实现
  cn unit --suite w7 --config "$C2" --out "$EVIDENCE/unit"        # runner=C019；本卡注册 g3 gate cases
  ```
- **通过/交接**：全部 G3 mandatory PASS、计算族齐全、mutation 可检出、窗口完整且可取回。缺证据/bit 翻转/缺族分别被具体拒绝；本卡不宣称已完成 C069 的行为重放。C055 仅依赖 C020/C032，可提前执行；C064 明确消费本 G3 gate，随后 G4 汇合全部结果。原 W 任务关闭以总指南为准。

### C054 修复后验收与交接（attempt-003）

**提交状态：`COMMITTED`，可向 C064 交接。** [复验意见](C054_acceptance_review.md) R1–R7 已关闭；[正式结果](../../../out/coral_nexus/C054/attempt-003/gate/cs1_g3.json) 9/9 通过。复用 C053 封印的 40 次 oneTile 运行，重跑 334 项 checker，覆盖 31 项绑定和 8 行 T verdict。[T-05 在途见证](../../../out/coral_nexus/C054/attempt-003/gate/dual_witness.json)按 Context、op_seq、PC、指令字关联真实发射与无 trap 退休，不再以退休交错代替在途证明；保留 lease 和退休流、推迟 A 发射的负例只使 T-05 失败。12/12 个突变命中预定原因；W7 套件 379 passed，见[原始验收收据](../../../out/coral_nexus/C054/attempt-003/acceptance/receipt.json)。本次交付 W7-02 的 C054 出口，W7-03、W7-06 仅完成 G3 部分，最早仍分别在 C067、C076 关闭。

复验已有收据：在仓库根目录将 `out/coral_nexus/C054/attempt-003/gate/inputs.json` 作为 `cn gate --stage G3 --evidence-index` 的参数，并用 `--out` 指定新目录。若输入或 evaluator 已变，先用 `verification/gates/g3_gate.py`（位于 `hardware/coral_nexus/` 下）依次执行 `--build-inputs --c053-attempt ...`、`--run-mutations --evidence-index ...`，再以 `--build-inputs --g3-mutation-proof ... --c053-attempt ...` 生成最终索引；各步均须传 `--out`。没有配对证明或 dual issue 流的索引不能用于最终放行。

### C054 的 C4 数值聚合、族完整与 CN-G3 门禁证据（attempt-001）

**历史结论（attempt-001）：退回修订。** 当时正常输入能通过，但 T 行证据、上游收据、突变证明与缺件退出码不满足交接条件。以下保留该次运行记录，不作为当前交接收据。C6 仅验证窗口完整性，不宣称已完成 C069 行为重放。

- **门禁实现与命令行接入**：新增声明式规格 `hardware/coral_nexus/verification/gates/G3.yaml`（`cn_gate_config/v1`，9 项强制检查项与 `0/1/2/3` 退出码语义）、评估器 `hardware/coral_nexus/verification/gates/g3_gate.py`、可执行处理器 `hardware/coral_nexus/scripts/handlers/gate_g3.sh`，并在 `hardware/coral_nexus/scripts/handlers/gate.sh` 接入 `cn gate --stage G3`、在 `hardware/coral_nexus/scripts/commands.yaml` 的 `unit.suites.w7.tests` 注册 `pipeline_validator/tests/test_w7_g3_gate.py`（12 项永久用例）。未改动 `upstream/`、`protocol/`、`rtl/`、`env/` 及 `out/coral_nexus/C053/**`（`freeze_check.py verify` 为 `ok`；C053 `attempt-002` 收据 `6ad2681addd461486108577704105051f86a5021fd7421654a58a7410221b801` 哈希未变）。
- **C4 数值聚合、引擎真伪、族完整与窗口完整性（实时重算重跑）**：基于 C053 `attempt-002` 显式生成 `$EVIDENCE/gate/inputs.json`（SHA-256 `90bb647cc530c1e5491ccccb27f442af3d7f17037cb01ca5630ac49626cfa332`，10 项顶层输入 + 40 份运行级 `manifest.json`）后，`cn gate --stage G3 --out out/coral_nexus/C054/attempt-001/gate`（`cs1_g3.json` SHA-256 `318189528b89118ec171befa75a0299079ec46f11995d101123b72b63af3df3e`）与绑定 10 项实时 G3 突变证明后的最终零漂移重跑 `out/coral_nexus/C054/attempt-001/gate_final`（`inputs.json` SHA-256 `2e2b5e54121fd91155e61e6f7b5a397ebfcfeb9d1f1a9e2c232b99820b53bc86`，`cs1_g3.json` SHA-256 `ebd6adce9604f0abb79e0dd7d8b4b18c3780fecd894842ef49e03d2f74057259`）均以 **exit `0` / `verdict: "PASS"`（9/9 检查项 PASS）** 通过：
  1. `c4.verify_rerun`：实时重算 334/334 项校验与 40/40 次 G3 运行（`C1=C2=C3=PASS`，2 项 C4 数值目录 `T-29` / `T-62` 均 PASS）；
  2. `engine.authenticity_and_precision`：验证唯一 RTL `libcn_cosim.so`（`6387f965…`）、13 次正向 VME 运行在 `retirements.jsonl` 中存在真实 `VTFMM_ALT` 退休指令且 `vme_install` 与被动探针 `probe/vme_region_raw.jsonl` 握手闭合、22 次正向 RVV/softmax/recurrence 运行存在真实 `OP-V` 退休指令，严禁 FP16 替换、ULP/精度放宽与以 RVV 冒充 VME；
  3. `family.completeness`：C052 15 个计算族 × `[full, tail]` + `scalar_ctl_v1` 共 **31/31** 绑定全部非空 PASS 且与封印 ELF / `package_hash` 逐项一致，`gather`/`scatter` 显式标注延后至 G4（C055/C056）；
  4. `t_rows.mandatory_and_not_empty`：输出 `cn_verdict/1` 格式 `t_row_verdicts.json`，覆盖 8/8 项 G3 T 行（`T-05`、`T-06`、`T-28/n1`、`T-29`、`T-31/cs1_subset`、`T-32`、`T-62`、`T-68/n1`）全为非空 PASS，`T-28/n2`、`T-31/cs2_completion`、`T-68/n2` 显式列为 `DEFERRED_NOT_APPLICABLE`；
  5. `window.c6_integrity` & `kd.adjudication`：40/40 运行 C6 窗口完整性通过（`dropped_by_quota=0`、`probes.txt` 完整结尾、所有声明文件与 blob 哈希闭合、无 `incomplete.json`，仅验窗口完整而不宣称 C069 行为重放）；`KD-01..KD-04` 全部裁定登记、`silent_deviations: 0`（6 个 `KD-01` 恶性元素执行 `OVF-ACC-01:max-normal_no_relaxation` 且已记录 raw 参考差异）。
- **成对负例与 10 项实时 G3 门禁突变检出证明**：聚合验证上游 C053 的 40/40 静态 Loader 拒收、4/4 运行期取消/故障、17/17 checker 突变，并在隔离临时副本上实跑 10 项 G3 门禁突变 `out/coral_nexus/C054/attempt-001/mutations/mutation_proof.json`（SHA-256 `cbd08137ad27029dc05fa25a0f2f9f976858972463a07cc74e1b4af5fbfe56f1`），**10/10 全杀**（`G3M1_bit_flip` / `G3M2_precision_widening_ulp` / `G3M3_fp16_substitution` / `G3M4_rvv_impersonating_vme` / `G3M5_expected_tamper` / `G3M6_missing_family` 退出 `1`；`G3M7_dangling_manifest_ref` / `G3M8_hash_tamper` / `G3M9_truncated_window_c6` 退出 `3`；`G3M10_blocked_not_promoted` 退出 `1` 且 BLOCKED 永不升格 PASS）。
- **回归门禁与验收收据**：`freeze_check.py verify` 为 `ok`、`cn sources verify` PASS、`G1` **8/8 PASS**、`cn unit --suite w7` **330 passed**、`cn unit --suite contracts` **1496 passed**、`pipeline_validator/tests/` 全集 **1227 passed, 2 skipped**；`cn unit --suite dispatch` 中 6/7 直接分发用例与 27/28 嵌套 `environment` 用例均通过，唯一失败为 C004/C005 `test_seed_export_completes_from_cache` 因既有宿主机 `bazel_vendor_cache` 树摘要漂移（`da382a36… != a64beb68…`，与 C054 无关且未触碰 `env/` 锁），已如实记录于 `out/coral_nexus/C054/attempt-001/regression/dispatch/` 与验收收据。验收收据见 `out/coral_nexus/C054/attempt-001/acceptance/receipt.json`（SHA-256 `ae3c544b2d3641e82086bd8c11605184ced7ff04a001686a72a0e9b88a0cfade`），证据归档见 `out/coral_nexus/C054/attempt-001/C054-acceptance.tar.gz`（29 KB，SHA-256 `9e871c338b9d837608b1f261b6351e5ff0c2afe5f319461122dad84061d05d3d`）。
