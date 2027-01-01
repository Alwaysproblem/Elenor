# Coral Nexus 单 Tile：N=4 示例、Policy v4 与 R5 修缮联合实施计划

**状态：设计方向已确认，待实施。** 本文是给实现者的交接，不是接口签批、RTL 运行收据或性能授权。先按[第 8 章](#cards)串行修齐，再用最终版本联合验收。**五例不能先行签收；机器复评通过后，用户还要打开 Trace 核对设计。**

- [交付范围与依据](#scope) · [评审问题和历史证据](#review) · [版本、值图与 Frame](#policy) · [硬件时序与资源](#execution)
- [五例与附加负载](#examples) · [Trace 阅读和复核](#trace) · [验收矩阵与 profile](#acceptance) · [任务卡](#cards) · [复跑与签收](#handoff)

<a id="scope"></a>

## 1. 交付目标与边界

原始需求是在四台 VME（矩阵执行单元）上交付 `pow`、`matmul`、带 K 循环的 `matmul`、`matmul + ReLU` 和 `matmul + add + matmul`。五例统一使用 `cn_cu_setup_policy/v4`，每例能单 Context 和双 Context 运行，提供实际 ELF 反汇编和 Perfetto。**五例用来检验编程模型，不定义硬件可执行的算式白名单。**

本版合并[上轮 R5 评审](../../review/T002_R5_CU_requirements_review.md)和三轮设计裁决，取代原稿的零 RTL、复用旧执行身份、只跑 `ctx0/dual`、满授予即满载、每本 flags 都须非零等约定。原稿的 Advisor 结论不覆盖新范围。

| 决策 | 必须交付                                                                                                                              | 不可替代项                                                                                         |
| ---- | ------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| 五例 | 一个物理 Tile、两个驻留 Context、N=4、原版 RVV。每例 `ctx0`、`ctx1`、`dual` 各一对独立 normal/passive，合计 **15 对、30 次 RTL 执行** | 单跑不能合成双跑；压力、变异、profile 和架构专项另计                                               |
| 编程 | 已授权 Frame 内按受检字节寻址、选择工作次序、组合多级数据流；本地已可见 BF16 和外部输入均可作为 A 或 B，经 VRF 或 PRELOAD 消费        | 不增加逐算式后端、隐式搬运、FP32 跨区域直通或读取旧 AM 残留                                        |
| 硬件 | 新 CU 的 N=1、2、3、4 逐实例验证双 AM、两级输入缓冲和三独立块 L/M/D；另有 N=4 四路有效 MAC 同拍硬门                                   | 各实例三交集可在不同拍；四路 M 必须同一拍。不要求每个矩阵例都四路同拍                              |
| 资源 | 31,744 B/Context 上限不变；最后一次矩阵使用结清后可提前归还专属信用，不在阶段间借出                                                   | 不增 SRAM、端口、桥槽、ISA 或 RVV 算力。确需扩大资源或编码空间，先停线另审                         |
| 性能 | 正确性、实际并行、端到端得失分列；重跑 A/B/C、N=2 对照、N=4 扩展、四格消融和峰值诊断                                                  | `perf_verdict=facts_only`，`thresholds=null`，`E3=NOT_EVALUATED`。保留退化，不要求正收益，不恢复 D |
| 交付 | 可脱机复判，用户能从全窗 Trace 追到真实拍、指令、数据和原始证据                                                                       | 只给报告、截图、退休点或文件路径都不足以签收                                                       |

**依据和范围。** [需求正文 CU-01 至 CU-08、AT 矩阵](../coral_nexus_tile/Coral_Nexus_Tile_Compute_Utilization_Requirements.md#L18-L105)决定目标；[原 Tile 的 MAT 约束](../../Coral_NPU_to_Nexus_Tile_Requirements_v0.1.md#L591-L645)保留所有权、显式写回和进展约束。现状以实际生产路径、冻结件和对应版本原始证据为准。冲突列入新版本评审，不把现状反写成需求。本文不改 [SpecKit 台账](tasks.md#L1-L12)及其六张挂起卡，不重开 RVV 硬件优化、G4/G5 多 Tile 或 gather，不改 G3；oneTile profile 继续。N 是 VME 数，不是 Tile 数。

下文 `H` 为 `hardware/coral_nexus/`，`P` 为 `pipeline_validator/`，`K` 为 `H/kernels/library/cu/`，`V` 为 `H/verification/`。W1 管准入，W2 管 UCE 发令，W3 管矩阵和向量执行，W4 管本地存储与搬运，W5 管封包和加载，W6 管可靠终态，W7 管观测与独立判定。所有新增文件名、协议字段及命令接口均为**拟议实现**，不表示已存在。

<a id="review"></a>

## 2. 从 R5 评审到修缮任务

**L2 是外部数据边界，不是每次 Matmul 的来源要求。** R5 的 `source` 选取数通路；[入站 WAIT](../../pipeline_validator/package/cu_progress.py#L1256-L1261)才生成 `input`，而 [VRF 读操作数](../../pipeline_validator/package/cu_progress.py#L839-L853)只认该标签。[预装证明](../../pipeline_validator/package/cu_operand.py#L311-L353)与 [W4 读请求](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L605-L640)又各自要求存活的 MOVE。只放宽一层会造成封包、执行和复评不一致。旧纯矩阵的“直出”实际仍是 AM → VRF → BF16 Frame → MFE → L2；外部 Y 只写，不能回读充当中间输入。

| 评级 / 需求          | 基线 `0715fa7` 的限制                                                                                                                                                                                                                                                                     | 修缮与决定性反证                                                                                       | 任务卡                            |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ | --------------------------------- |
| P1-01 · CU-01        | [区域和生命周期](../../pipeline_validator/package/cu_frame.py#L176-L213)约束同一访问；[动态选择](../../pipeline_validator/package/cu_selection.py#L103-L145)只选字节，不改变工作顺序                                                                                                      | 同一 ELF、两个输入次序、同一 PC 跨授权子区；延迟最后读者，禁止提前覆盖。更大 Frame 不在本轮            | V4-04、V4-10、V4-17               |
| P1-02 · CU-02        | [输出认领](../../pipeline_validator/package/cu_values.py#L54-L64)拒绝合流和扇出；[整数扩宽](../../pipeline_validator/package/cu_progress.py#L266-L315)绑定特定 ReLU 序列                                                                                                                  | 逐 lane 重建来源和显式舍入；两种入口、四类组合、共享结果、中间链不发布。错行、少转换或重放旧值必须拒绝 | V4-03、V4-05、V4-11、V4-17、V4-21 |
| P1-03 · CU-06        | [组号只取片号奇偶](../../pipeline_validator/package/cu_operand.py#L348-L377)，三条单片链都从 G0 开始                                                                                                                                                                                      | 链首组独立选，保留组代次与末返回；长 K 相邻片和三独立块分开验证。相邻两拍拼接必须失败                  | V4-12、V4-19、V4-22               |
| P1-04 · CU-04        | [N=1 构建器](../../hardware/coral_nexus/scripts/lib/cu_kernel_build.py#L50-L97)按 step 去重，[发射端](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L149-L161)按槽而非槽加 bank 索引；[旧检查器](../../hardware/coral_nexus/verification/checkers/cu_n1_check.py#L309-L321)排斥双链 | 新 N=1 保持无 selector，却能区分同类父指令和两份 AM；歧义窗口拒绝，背压中仍见计算与排空                | V4-05、V4-13、V4-22               |
| P1-05 · CU-03、CU-06 | [END](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L319-L326) 等待同 Context 的所有在途 MOVE，不只是旧链债务                                                                                                                                                                       | 分别延迟相关写、本 Context 不相交预取、对端搬运；前者必须挡，后两者不得形成额外依赖                    | V4-14、V4-22                      |
| P2-01 · CU-03、CU-08 | [W1](../../pipeline_validator/cosim/admission.py#L1079-L1095) 到票据退出才归还，W3 释放阶段不改变 W1 预算                                                                                                                                                                                 | 新版本最后使用回执；证明等待者真的获授，Ex5 中段、旧代、重复和取消均不多还                             | V4-15、V4-16、V4-26               |
| 复验 · CU-05         | 旧入口、动态范围与连续换代的证据分属不同路径                                                                                                                                                                                                                                              | 同版追踪每笔 MOVE 唯一提交者、在途结算、越权零搬运及同号复用                                           | V4-07、V4-16、V4-17               |
| 保留观测 · CU-07     | 原版 RVV 能验证有效元素与并行行为，不能证明增强 RVV 算力提升                                                                                                                                                                                                                              | AT-06 只验原版功能和观测；缺同 owner 的真实重叠不得用其他 Context 的工作补足                           | V4-08、V4-25、V4-26               |
| 复验 · CU-08         | 跨流关联、峰值和端到端收益不能从旧总分推导                                                                                                                                                                                                                                                | AT-08 重跑逐链归因、完整工作集和对照；公布缺口和退化，不给 E3 结论                                     | V4-23 至 V4-28                    |

### 2.1 历史事实只作对照

- [T036](guides/T009.md#L47-L64) 的旧 N=4 `2+2`：两侧各自双实例共同 MAC 为 5、2 拍，跨 Task 共同 MAC 为 52 拍，四台同时有效为 **0**。[现有检查器](../../hardware/coral_nexus/verification/checkers/cu_multi_check.py#L850-L882)记录 `all_four`，不要求非空。旧 N=2 两台各有 12、10 个 M/D 拍，各有 8 个三交集拍；不能代签新 N=1 或 N=4。
- [T031](guides/program.md#L231-L248) 的长 K 双链各有 10 个相邻片 L/M 拍，串行为 0；完整冷窗却从 26,498 增至 27,085 拍。[T034](quickstart.md#L227-L235) 的 N=3 等待 18,736 拍中，3,552 拍有租约，15,184 拍三台空闲；112 拍有效 MAC **含在**租约内。这说明值得做对照，不预设唯一瓶颈。
- [路线 A 复评的版本拆分](../../review/T002_R5_CU_requirements_review.md#L144-L187)：24 行功能中仅 `quota_r5` 用 R5 执行库；`11/11` 是多版本功能前置项。222 对测量中 174 对有物理 MAC 观测，实际使用多台的 42 对均未见多台同拍有效 MAC。82 项对照保留 45 项退化，P/Q 各 `21/24 REACHED`，不能代签利用率。历史归档可复算，不追认独立采样。
- [T035](guides/T010.md) 的取消链和 [U4-d](../../hardware/coral_nexus/verification/scenarios/w6/u4d_cancel_reuse.yaml#L1-L15) 的台架回波不是连续 oneTile 换代。固定目标证明也只覆盖命名目标，不代表整机时序已证。

<a id="policy"></a>

## 3. 版本、数据来源和可执行证明

### 3.1 新身份，不给 v3 扩权

[R5 执行合同](../../hardware/coral_nexus/protocol/cu_exec_v3.json#L320-L366)明确绑定 v3；[Python 联合摘要](../../pipeline_validator/cosim/cu_abi.py#L164-L201)、[重新投影](../../pipeline_validator/cosim/cu_abi.py#L801-L827)和 [C++ 接收器](../../hardware/coral_nexus/sim/cabi/cn_abi.cc#L1922-L1958)各有独立检查。不得把 `version == '3'` 改成接受 `'3'` 或 `'4'` 就复用旧授权。

| 家族  | 策略与进度审计                                                                 | 执行和观测边界                                                                                                                          |
| ----- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------- |
| 既有  | v1、v2 与各自原配置；R5 为 `cn_cu_setup_policy/v3`，进度 v5 或带选择的 v6      | 旧表、ABI、seal、capability、旧拒绝集合不变。`CN_BUILD_CU_R5=1` 只作 R5 对照                                                            |
| 新 CU | `cn_cu_setup_policy/v4` + `cn_cu_progress_audit/v7`；纯 RVV 也显式选 v4        | 独立 `cn_cu_exec/v4`、`cu_exec_v4_n1` 至 `cu_exec_v4_n4` provider、能力查询与 bind/attach；复用不变字段、解码器和数据面，不靠旧库猜版本 |
| 采样  | 原生 `cn_cu_edges/v1` 保留原字段语义；扩展数据、预算与阻塞另立带版本的只读侧流 | 逻辑 W7 度量合同、原生文件头、程序执行表是不同版本域；缺必要侧流不得回退到退休推断                                                      |

1. 在 `H/protocol/cu_program_policy_v4.yaml`、`cu_exec_v4.json` 及新控制回执、观测规格中明确必填字段、宽度、上限、拒绝类别、复位与兼容。沿 [CU 冻结流程](../../hardware/coral_nexus/protocol/cu_freeze.py#L186-L244)增量承接 `CU_PROTOCOL_FREEZE.v5.json`，分别评审容量/操作和兼容性；两票绑定同一候选与证据摘要。新修订号、传输编码和数值之外的机器位**由后续规格冻结**。不改旧成员、`cn_cu.h`、旧 CS1 和 W7 封印；原合同核验保留，新合同另验。接口批准不授予生产执行或性能候选资格。
2. W5 每槽重新链接；从实际 ELF 提取 entry、装载段、指令字、PC 窗口和栈。`seal`、Loader 用实际 `CompiledProgram` 正文、`actual_bindings`、独立 target 及 ELF 重算语义，不信 `package_hash` 或生成器报告。验证两槽相对 PC 和重定位后绝对 PC，逐槽绑定程序 ID、版本、epoch、包、ELF、Frame、控制面、策略、v7 报告、表字节与长度；运行前独立绑定新 seal、前驱、库、readback 和构建收据。
3. **先校验两槽，再一次发布**。A 后 B，版本同族，分别检查，不以相同源码替代第二份 ELF。错序、重复、混槽、只坏 B、截断、尾随、错 ABI 大小、旧承诺配新表、重签后非法控制面均不得改变 live 槽或产生 entry/退休。拒绝旧库带新包、新库降级旧包和按长度猜版本。[旧 mixed_version 与 downgrade 回归](../../pipeline_validator/tests/test_cu_package_build.py#L1116-L1214)保留：伪 v4、缺 `chain_inputs` 或家族不符报 `CU_POLICY_VERSION`；v3 内 v6 降 v5 仍报 `CU_PROGRESS_MISMATCH`。
4. 分清三种容量：[原表推导](../../hardware/coral_nexus/protocol/cu_exec_v3.json#L255-L318)为 `8 × (9 + 3B + 14A + 8O + 6V + 19C)` 字节，依次是 binding、action、operation、view、chain 数。**9,528 B 是 v3 表上限，不是 v4 无条件可用的空间。** v4 逐段列出新来源索引、首组、生命周期与末使用证明的设备可见部分，按实际行宽重新推导最坏及可达组合，独立 Python/C/SV 解码 known vectors，逐槽实测。首选不超过现有资源；沿用 envelope 时 canonical UTF-8 正文不超过 7,888 B（总 8,192 B，含 304 B 头），每槽 `.text` 不超过 4,096 B。分别测界内、恰好到界、首个越界和计数溢出；超限先共享节点、收紧表示或调整程序，仍需扩容则停线复审，不截断、不把元数据藏进 text。

### 3.2 有界值图：证明值，不匹配算式名

在 v3 的 `schema/target_sha256/entry_class/frame_bytes/bindings/actions/events/task_pairs/operations/views/chains/outputs` 上增加 `values`、`chain_inputs` 和逻辑/物理布局声明。下表是逻辑接口，序列化由 V4-02 冻结；**不用两套执行解释器**。复用 [Term 与值版本](../../pipeline_validator/package/cu_values.py#L21-L46)、[SliceProof](../../pipeline_validator/package/cu_operand.py#L248-L306) 和真实指令解码，替换 v4 分支中的来源、合流和有界路径规则。

| 对象              | 语义与强制检查                                                                                                                                                                                                                                                          |
| ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `values[i]`       | 索引是不可变表达式节点；仅引用既有节点。叶为有权限、对齐且有确切 shape 的 `binding_in` 切片、受检 `binding_select`、常量位型或 `chain_acc(chain,occurrence)`。声明 occurrence 从 0 起，对应运行 incarnation 从 1 起；实际值版本按动态指令序号和路径区分，不能按 PC 合并 |
| `chain_inputs[c]` | 与 `chains` 一一对应，A、B 分别引用值节点。A 要求 BF16 `[K,M]`，B 要求 BF16 `[K,N]`，轴、有效 mask、逻辑坐标和实际字节次序均吻合；同元素数不够。`source=vrf/preload` 决定消费通路，A/B 的生产者独立，可以一边本地一边外部                                               |
| `chains[c]`       | phase 序号、逻辑槽对应的 chain action、AM bank、有效几何/模式、`source`。PRELOAD 保留 `slice_k`、两侧 view、offset、stride、两对实际 load PC 窗口，增加首组和两侧来源见证。VRF 不携带预装专用授权。`task_pairs=0` 时矩阵行、`chain_inputs` 和矩阵阶段均空               |
| 变换              | `copy`、原位布局映射、`transpose` 和 `concat(axis=0/1)` 保留位型和来源；拼接至少两项、非拼接轴相同。`widen_bf16_fp32` 是位扩展；`fadd/fmul/fmax` 等以受支持指令的精确语义生成新版本，`narrow_rne` 不可省略。除显式标量常量外不得靠形状猜广播                            |
| `outputs`         | 逐段给出 binding、字节区间、物理布局、逻辑坐标映射、类型和最终值节点。每个输出的所有分段一起验证，无洞、无交叠、无换块、无重复写。允许多链进入一个输出、一值扇出给多链；每条实际链次必须结清且沿真实消费路径可达最终 Y                                                  |

值图和事件图要**联合检查**。将 `chain_acc(c,occ)` 连回本次 A/B 两个根；对扩展后的依赖图查自环、跨链环、死链、漏分支和假扇出。`events.after` 表示因果，不能授权读值；程序次序和资源等待图还要排除“先等待，后发唯一 producer / END / 释放旧组所需的 MAC”。同一条链的 `seed → MAC 覆盖 [0,K) → drain → END → W6 实存 → 匹配 WAIT` 不可省，WAIT 可先挂起，最终按实际成功释放点判定。跨矩阵区域只能经已结清并显式写回的 BF16 Frame，下一链重新 seed。

**实现算法。** 先验证节点类型、维度、权限和无溢出边界，再沿链接指令做 reaching-definition 分析。Frame/L2 坐标以字节计，VRF 坐标以元素计。连续 stripe 仍用区间和首 lane；`lhu/sh` 分拆到被触及的 2 B 元素。`get_lanes` 聚合一次实际加载的有效 lane，允许各 lane 来自不同写者，逐项校验实际地址、writer、版本、依赖、`frm`、SEW、LMUL、VL、mask 与目的地。禁止把所有 `data` 重命名为 `input`。独立复评器用原始行重建，不读取 Loader 生成的“通过”判断。

```text
resolve(transpose(x), r, c) = resolve(x, c, r)
resolve(concat(xs, axis), r, c):
  locate the child by its prefix extent on axis
  subtract that child's origin on axis; resolve the child coordinate
verify_mac(c, k, tk):
  require seed live, k == cursor[c], k + tk <= K and no slice crossing
  for j in [k, k + tk): compare live A[j, :] and B[j, :] against resolved lanes
  advance cursor only on the matching authorized operation
```

**空间上限也是拒绝合同。** [binding 切片长度](../../pipeline_validator/package/cu_policy_contract.py#L487-L503)和 [K](../../pipeline_validator/package/cu_policy_contract.py#L778-L820)可写到 U32 域；小 JSON 不保证小矩阵。先按实际 ELF、已证明循环界和每步 TK 推出可覆盖 K 上界，按 `offset ≤ limit`、`length ≤ limit - offset` 检查乘积、末行、端点和前缀和。禁止按未验证的 K、shape、binding 长度构造列表、位图、笛卡尔积或逐元素树。按节点数存图、按实际 Frame 存区间、只展开本次访问的行/lane；共享子图不递归复制，缓存有上界。首版保留单表达式深度 16、节点 32 和[单循环上限](../../pipeline_validator/package/instruction_coverage.py#L229) 4,096，给整图、路径数和总展开步数独立设限，V4-02 用最大程序实测后冻结。反例：字段可编码的 `byte_length=4294967294` BF16 切片、`K=4294967295`、深层共享 concat 和溢出 stride；在有限内存子进程中检查有类型拒绝、峰值空间不随虚报维度增长，而非等待 OOM 或超时。

### 3.3 Frame 视图、动态执行顺序和精度

- **外层不可越权。** [编译器](../../pipeline_validator/compiler/resources.py#L72-L162)产出真实条带布局，[Loader](../../pipeline_validator/package/cu_frame.py#L216-L325)从控制面重建。外部 BF16 binding 保持完整、只读输入或只写输出、互不别名；MOVE 两端和方向受已编译 descriptor 限制。不可把 padding、系统区、栈或邻 Task 的地址当作普通 scratch。保留 [MFE 本地上限](../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L183-L186)与保守封包检查；31,744 B 是本合同每 Context 上限，不是整 Tile 容量。
- **内部按有效字节授权。** 视图指定相对半开区间、权限、PC 范围和生命周期。证明每个有效字节被当前视图覆盖；同一 PC 可在不同迭代落入不同合法子区。按真实 backing、Frame generation 和区间求交，不按 buffer 名判别。两读可共享；RAW 等写可见，WAR 等最后旧读响应，WAW 等旧写结清。未知别名保守等待；永久无法证明的路径在入口拒绝。改用途时清旧定义；部分写只初始化实际字节。标量、向量、MFE 同用此约束。
- **最小动态正例。** 同一个 ELF 读已完成输入的 `uint16`，用现有 `bne` 的零/非零两条有界路径确定两个独立块的首地址和正/负步长，再进入同一两轮循环，分别执行 `P→Q` 和 `Q→P`，输出按原逻辑位置放回。输入改变顺序而不改块集合、静态 tiling 或算法。记录两次相同 load/store PC 的实地址、事件、写值和结算次序。两路之外另测原 `binding_select` 首个越域值，拒绝该 MOVE、零部分传输。
- **控制流证明。** 同步改 `instruction_coverage.py`、`cu_progress.py`、`cu_selection.py` 与 `cu_lifetime.py` 的 v4 规则。只允许有证明的前向分支和有界倒计数回边；检查每个可达目标、循环归纳量、路径预算、两路初始化、未消耗事件、半写参数和栈界。合流时只保留各前驱均成立的事实，不能证明等价则分路径验证。拒绝间接跳转、跳进 SELECT/父指令之间、仅一支有 token 和不收敛循环。整数 `vzext.vf2` 加 `vsll.vi 16` 按活跃寄存器组与扩宽语义证明，不要求下一条必须是 ReLU。

<a id="execution"></a>

## 4. 真实执行路径与安全复用

### 4.1 所有权和执行边界

```text
W5 sealed ELF + compiled bindings -> Loader -> v4 trusted A/B setup
                                                 |
W1 ticket + Frame + credits -> W2 UCE issue -> W3 phase / route / AM
                               |                  |             |
                               |             L -> M         D -> VRF
                               v                  ^             |
L2 binding <-------- MFE <---- W4 Frame / LSU ----+<----- RVV / scalar
                       |              |                         |
                       +--------------+-------------------------+--> W6
```

- 入口沿用[同槽就绪检查](../../hardware/coral_nexus/rtl/top/cu_exec_integration.svh#L158-L187)：Program ready、可信策略和表、W1 最终接纳、同代 Frame/栈、全部实际 binding 到位后 UCE 可先执行；不等自动 mover。新路径只有 UCE 提交，旧 `cs1_c2` 自动 mover 单列。Ex5 每 Task 五个 descriptor，双跑共十个；[CU 顶层](../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L184-L185)每 Context 32 个、共享 MFE 64 个，静态容量不是实际双跑证明。
- 身份按[目标合同](../../hardware/coral_nexus/protocol/cu_target_v1.yaml#L53-L108)传递：`owner=(tile,TaskKey,ctx_slot,ctx_generation)`，关联 program/epoch、Frame 与 binding 代次；矩阵操作再加 phase generation、逻辑槽、链次、实际 grant、bank、完整父 tag；搬运区分 descriptor 与分段事务。受理时锁存，晚到时回查原 owner。逻辑身份不截断、不回绕；窄索引须证明在途唯一和复用静默期。
- `task_pairs` 是单 Task 同时持有上限，N=1 例外取 1，其他为 `min(2,N-1)`；实际需求可为零。按可推进的 phase 原子整组授予或无占用等待，禁止持一等二、静态分池、迁移活链、跨实例 split-K 和重复计算。W2 保持同 Context 程序序，W3 只能调度已接受的合法工作。无死锁推论限定在已声明的有限服务、公平仲裁和无环依赖前提下。

### 4.2 统一生产者，分开消费通路

| 生产者              | 允许读取之前                                                                                           | 最早可覆盖时点                                                                                      |
| ------------------- | ------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------- |
| 外部 MOVE           | 对应 binding/Frame 代次正确，实际入站 L1 写完，W6 同次成功且 WAIT 已消费                               | 覆盖区间全部普通读、预装读与跨行片段已交付；共享 A 不能由第一个读者释放                             |
| 标量或 RVV 本地结果 | 授权 writer 的有效字节全部对相应读口可见，所有来源和转换可证；中间矩阵结果还须对应 END、W6 成功及 WAIT | 全部消费者完成该区间的旧读，未丢弃的未来读者、跨行片段和已接受请求清零                              |
| 最终 Y              | 最终 store 对 MFE 可见后才可搬出，不能因 issued 或 retired 就认定可读                                  | 本地读完可按授权复用子区；全量远端写 ACK 和成功 WAIT 后才允许 `OUTPUT_READY`，Task 退出另等所有义务 |

**实现切口。** 在 [W4 ingress](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L443-L489)扩展同一份来源锁，键为 `owner + frame_generation + view/epoch + producer_kind + producer_version + span`。外部附真实 MOVE 和 WAIT 身份；本地由受信的写者窗口、真实 store 的 byte enable、完成/可见回执及声明的消费者登记，不能捏造 MOVE 或用一次相同地址命中代替完整覆盖。来源锁的读者集合从当前版本的已证消费计划建立，按链次、side、K 行和有效字节逐笔释放；复用同址的未来块不能被提前算入旧代。分支未选读者不得留下永久引用。

1. VRF（向量寄存器文件）沿普通向量加载和依赖检查，追至实际源寄存器组、lane、有效 K 与 PE。PRELOAD 由[请求时匹配](../../hardware/coral_nexus/rtl/memory/cu_operand_ingress.sv#L605-L681)唯一定位逻辑槽、链次、side、PC、行、组及 live 生产者，保存到响应；匹配无误才写操作数组。两侧可分别选本地/外部，不能因一侧合格而给另一侧授权。普通 VLE 不得被地址相同的预装窗口误截走。
2. 跨行请求须对齐拼回同一条指令的有效字节；重复、错序、旧代、缺半行不能使行就绪。`valid && !ready` 保持身份和数据；取消停止新受理，已开始的复合访问仍需排空或确认隔离。原有 W4→VRF 副作用不可悄悄消失。读者交付、操作数组最后消费、旧 AM 回收是三个不同事件。
3. Ex5 要在同一真实窗口实测 `sw → vle32.v`、`vse16.v → lhu`、`sh → vle16.v` 的可见顺序。先核查既有 LSU 排序；若不足，在 W4 对未结清的重叠字节做按年龄互锁，禁止用 NOP、固定延迟或等整个 Tile 空闲补缝。旧读、旧写分别施压，另用不相交地址证明可推进。

### 4.3 每实例的两组 A/B、两份 AM 与三块流水

每个 VME 有两组 2,048 B 操作数和两份 1,024 B FP32 累加状态（AM），仅为有效载荷约束。**组与 bank 独立。** 每条 PRELOAD 链显式声明 `first_group`，`g=(first_group + slice_index) mod 2`；逻辑组经本次 grant 定位到物理实例。`(block, chain_incarnation, slice_index, group_generation)` 不能互相替代。W5、Loader、投影、W4 路由、W3 写入/消费/回收、probe、复评器共享这一条定义，不只改 [SliceProof](../../pipeline_validator/package/cu_operand.py#L350-L399) 的取模。

- **长 K。** 同一输出只 seed 一次，所有片按 K 累加到同一 bank。TK2 每步要 A、B 各两行均实际写齐；TK1 只用有效行。不得跳 K、跨片拼步、读 padding 或把片末当链末。组末消费、末次匹配 VMERT 和该组旧引用清零才可回写。参见[当前物理组校验](../../hardware/coral_nexus/rtl/vme/cu_operand_store.sv#L542-L604)。
- **独立输出。** 每逻辑槽编排三条 `16×16×32` 单片链，每链独立 seed、K、终态和 Y。三条链首组 `0,1,0`，AM `0,1,0`；另测首组反相而 bank 不变。先装 C0，再在算 C0 时装 C1；C0 末次输入消费结清后允许在 G0 预装 C2，**不分配第三份 AM**。先启动 AM0 的真实读出，使 C1 消费 G1 写 AM1，同时填 C2。保留仍可发令的 sibling；C0 最后返回、END、W6 持久化、匹配 WAIT 和旧访问清零后才为 C2 重开 AM0。若该槽已关完，就必须另开 phase，不能复活旧授权。
- **满池构造。** N=1 一任务一槽，N=2 两任务 `1+1`，N=3 `2+1`，N=4 `2+2`。一个双槽 Task 的首选构造是同一 phase 内 6 条静态链、18 个 seed/MAC/drain 操作授权，A、B、Y 各一个外部连续 binding，分块描述 MOVE；若每块两入一出，共 `1+6+18=25` 个 action/event，**并非同时占 25 个终态**。L1 两半按槽轮用，C2 对应的入站要等 C0 半区末读，Y 复用等旧出站本地读完。每槽 load PC/来源和实际目标可区分。先核算每槽 ELF、策略和表；以循环和共享代码保持尺寸，不能把跨 Task 或分次执行拼成满池。
- **排空与公平。** 完整不可停 drain 前为全部 16 行保留接收空间。旧 bank 等写回不能阻断另一 bank 已就绪的独立 MAC；同拍多路返回不覆盖。共享端口先保障已接受的不可阻塞回包，其余按现有公平仲裁，背压锁定选择，记录冲突与等待年龄。有限延迟后必须恢复，无永久服务承诺时只证明安全停顿。

**新 N=1。** 旧单链和 `cs1_c2` 兼容基线原样保留。新路径仍无 `SELECT`，按 `(phase,step,slot-relative parent_pc)` 唯一命中已开链，允许同 phase 同 step 的不相交 PC 窗口。W5 从链接符号和实际指令导出窗口，Loader 逐动态使用核实；E2 锁存链次、bank 与完整 tag，返回不再固定取槽 0 的首链。用同一套按 `(logical_slot,bank)` 索引的状态机，N=1 只有一个有效逻辑槽；不要直接打开要求 N≥2 的宏。N≥2 保持 `SELECT` 紧邻同 Context 父指令，只有匹配 E2 接收消耗一次；检查模式、地址、序号、redirect、背压与重复选择。

### 4.4 缩小 END 依赖，分离四个释放点

1. **链 END。** 从 [transfer_closed](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L321-L326)、[实际 END 门](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L409-L410)及[顶层排空输入](../../hardware/coral_nexus/rtl/top/cu_exec_integration.svh#L349-L389)反追所有汇总项。以旧链 owner、父 tag、bank、目的字节区间和旧事务快照判断。等待相关计算提交、读出和交付、相关 store 可见及冲突访存关闭；不等无关下块预取。不能把需要 END 后才能发出的 MOVE/WAIT 设成 END 前提。取消和 Task 全局排空另保留，不共用缩窄后的成功谓词。
2. **bank 复用与阶段转交。** 旧 bank 在同一授权中重开须匹配旧终态消费和安全释放；跨 owner 转交须全组槽已停止、终态已实存、组的访问/指令/返回引用已结清。旧 WAIT 仍按原键消费，不能靠新映射推断。`phase_release` 不是 Task 释放，不保证对端立即用上实例。
3. **W1 最后使用回执。** W5 和 Loader 为每条合法路径证明一个不可能再开矩阵阶段的切点，投影可核验的末阶段/最后链 WAIT 身份。硬件在该点已不可撤销、全部相关链 WAIT 成功、阶段已释放、无挂起选择、组/AM/父操作/相关写回已清后，锁住本 Task 再申请矩阵的入口，向 W1 发送版本化、带键的 `MATRIX_LAST_USE` 回执。字段含 owner、program epoch、Frame/phase generation、票据关联键、释放序号和原受信额度。只认功能通道，不读 probe、不由 Python 看 PC 或退休拍猜测。背压保持，收到确认前不得复发为另一笔；同键重送幂等，错代/错额拒绝。回执通路须有保底服务，不依赖下一 Task 获准。**Ex5 第一阶段结束绝不触发。**
4. **Task 退休。** 原始 `CuTaskBudget` 不变；在唯一的 W1 ticket 上记录尚欠额度，W3 的 [funded](../../hardware/coral_nexus/rtl/vme/vme_phase_group.sv#L35-L66) 和 [issue budget](../../hardware/coral_nexus/rtl/top/cu_tile_issue.sv#L162-L174)也要反映已封闭的矩阵资格，不能只改 Python 计数。无回执时宁可暂时少用，不能重复授予。保留 Frame、Context、程序引用、MOVE/phase/Task 信用直至各自结清。回执与取消、回滚、退休同拍按同一 ticket 原子结算；先撤销未提交的成功归还，已确认只清剩余量。不得重复扣账、复活已终结的票据或在旧消息仍可能混淆时复用身份。

[预算依据](../../pipeline_validator/cosim/cu_budget.py#L49-L66)：每 Task 的保底为两方向 MOVE、phase、Task 各一，共 4；每个 pair 另占两个链终态和两份 AM。设剩余 pair 为 `p`，全 Tile 要求 `Σp ≤ N`，`Σ(4 + 2p) ≤ 2N + 8`（按仍持有票据计，预留转占用不重复计费）。N=3 时 A、B 各申请 2，原需 4 对和 16 个终态，超过 3 对/14 个；A 最后使用后从 8 减到 4，B 的 8 才能同时放入。对照必须看到 B 在 A 的 RVV 尾段、A 未退休时从 `WAIT_CAPACITY` 前进到实际授予；两槽都占用时不能凭此塞入第三个 Task。

### 4.5 取消和连续换代

保留 Group fail-stop。覆盖两侧先取消、待发/已受理 MOVE、跨行读、PRELOAD 部分写、MAC、旧 AM 读出、W6 反压、最后使用回执在途。冻结后不再接受新操作；已接收的操作各有一次完成或隔离确认，已持久结果不可改写，失败不得成功唤醒或冒充完整 Y。按 owner 对账 `accepted = completed + confirmed_cancelled + outstanding`，关闭时最后一项为零。

同一 DUT、同一连续采集窗口完成取消、[七阶段 RESET 握手](../../pipeline_validator/cosim/reset_phase.py#L15-L45)、重建、同号 Context 与相同 Frame 物理范围的重新准入。逐次核对 `DRAIN` 证据、`MARK_EVENTS` 计数、信用重建、驻留失效与新代号；向真实接收边界回放已结清旧代的迟到副本，拒绝其写入、归还、flags 或 wake，随后核对新 Task 正确完成。**不得为制造晚到包而越过仍有真实义务的 DRAIN。** [旧驱动](../../pipeline_validator/cosim/native_cu.py#L290-L305)对每 pin 只接受一次的假设不能沿用；支持按 Task/代次关联多个窗口，不能销毁再新建仿真器冒充连续运行。

<a id="examples"></a>

## 5. 五个正式示例和专项程序

### 5.1 标准输入输出，明确布局转换

用户侧为连续行主序 BF16。适配器在运行前做 `pack`，在最终真实输出后做 `unpack`；分别保存逻辑与物理字节、shape、dtype、映射版本、处理字节数、拷贝量及主机耗时。无变换时用原视图。主机耗时不折算 DUT 拍。MLIR、binding、Frame 与 MOVE 的实际布局必须相同；检查整个分段映射而不是只比总长度。`m,n` 为块内坐标，`b=0,1` 是列块，`k` 是归约坐标：

```text
A_pack[k, m]       = A[m, k]                 # [K,16]
B_pack[b*K+k, n]   = B[k, 16*b+n]            # [2K,16]
D_pack[b*16+m, n]  = D[m, 16*b+n]            # [32,16]
W_pack[b*32+k, n]  = W[k, 16*b+n]            # [64,16]
Y[m, 16*b+n]       = Y_pack[b*16+m, n]       # [32,16] -> [16,32]
```

每个 `[16,16]` BF16 块 512 B，行步长 32 B，符合[当前 drain 行约束](../../pipeline_validator/package/cu_progress.py#L494-L512)。用非对称、单热点、行列编码和尾掩码验证正逆映射；交换两半、错轴、错步长、错声明即使字节总数相等也拒绝。独立参考从用户逻辑输入计算，不和被测适配器共用同一套索引实现，避免 pack/unpack 同错抵消。

### 5.2 每 Context 的程序规格

表中 `M(A,B)` 表示按规定 K 次序执行的 FP32 矩阵累加，`N(x)` 是 RNE 收窄到 BF16，`W(x)` 是 BF16 原始位扩宽为 FP32。`W` 作矩阵名时指第二级权重。下列是预期逻辑工作与**候选布局**，不是测得的拍数或链接结果。

| ID / 文件主名                 | 用户算式与形状                                                           | phase / 通路 / `task_pairs` | 有效 MAC / 输出字节 |
| ----------------------------- | ------------------------------------------------------------------------ | --------------------------- | ------------------: |
| Ex1 `cu_n4_pow`               | `Y=N(W(X) × W(X))`，8 个元素，平方而非通用指数                           | 无矩阵 / RVV / 0            |              0 / 16 |
| Ex2 `cu_n4_matmul`            | `A[16,32] @ B[32,32] → Y[16,32]`                                         | 一阶段双链 / VRF / 2        |      16,384 / 1,024 |
| Ex3 `cu_n4_matmul_kloop`      | `A[16,256] @ B[256,32] → Y[16,32]`                                       | 一阶段双链 / PRELOAD / 2    |     131,072 / 1,024 |
| Ex4 `cu_n4_matmul_relu`       | Ex2 后 `N(fmax(W(N(M(A,B))), +0.0))`                                     | 一阶段双链加 RVV / VRF / 2  |      16,384 / 1,024 |
| Ex5 `cu_n4_matmul_add_matmul` | `A[16,32] @ B[32,32]`，逐元素加 `D[16,32]`，再右乘 `W[32,32] → Y[16,32]` | 两个顺序双链阶段 / VRF / 2  |      32,768 / 1,024 |

每例提供 `K/<主名>.S`、`K/<主名>.mlir` 与 `H/kernels/bindings/<主名>.yaml`，复用公共宏和生成逻辑。以下为相对 Frame 基址的 `offset:length`（B），按当前 1,024 B 条带整轮计算无栈预留。以编译布局复算结果为准；不一致时同时修正声明和指令，不让 runner 搬到预期位置。

| ID  | 输入                                                    | 输出 Y       | scratch                                                       | 预留 B |
| --- | ------------------------------------------------------- | ------------ | ------------------------------------------------------------- | -----: |
| Ex1 | X `0:16`                                                | `1024:16`    | wide `2048:32`                                                |  3,072 |
| Ex2 | A `0:1024`，B `1024:2048`                               | `3072:1024`  | 无                                                            |  4,096 |
| Ex3 | A `0:8192`，B `8192:16384`                              | `24576:1024` | 无                                                            | 25,600 |
| Ex4 | 同 Ex2                                                  | `3072:1024`  | C `4096:1024`，zero `5120:32`                                 |  6,144 |
| Ex5 | A `0:1024`，B `1024:2048`，D `3072:1024`，W `4096:2048` | `6144:1024`  | C `7168:1024`，T `8192:1024`，TK `9216:1024`，wide `10240:64` | 11,264 |

- **Ex1**：只发 X 入站和 Y 出站，等待入站后以 `lhu → slli 16 → sw` 形成 8 个 FP32 值，`vle32.v → vfmul.vv → vfncvtbf16.f.f.w → vse16.v`。核对 RVV 有效元素、真实出入字节与 `vme_flags=0`，无矩阵授予、无 L/M/D。不得照搬会自动提交两项输入的 [CU_BEGIN](../../hardware/coral_nexus/kernels/library/cu/cu_fuse.inc#L13-L24)。
- **Ex2**：A 只搬一次，两链分别读 A 与 B0/B1。phase 申请两台，匹配 WAIT 后开两条独立链，分别 seed；各做 16 个 TK2 父操作，交错但不重排同链 K。两块直接收窄到 Y 的两个物理半区，不插恒等算术。参考 [cu_quad.S](../../hardware/coral_nexus/kernels/library/cu/cu_quad.S#L29-L70) 的交错，不复制它的尾列缩减、输入偏移或后处理。
- **Ex3**：`slice_k=32`，每链 8 片、128 个 TK2、65,536 MAC。A 一次 8,192 B 入站，两条链各自读 256 行 A 和 256 行 B，行宽/步长均为 32 B；B 视图内偏移 0、8,192。按[长 K 先例](../../hardware/coral_nexus/kernels/library/cu/cu_dense_k256_pair_n3_v3.S#L20-L62)可采用 42 个三步组加两步尾声。两槽分别从链接后 ELF 提取 A/B 的半开 load PC 范围并解码核实，禁止手填拍号或照抄旧偏移。每条目标链要求至少一个真实相邻片 `L(j+1) ∩ M(j)` 共同拍，另跑串行对照；不替代三块见证。
- **Ex4**：C 写回 BF16，成功等完两条链后按 8 元素一条带做 64 次 RVV 处理，`vzext.vf2 → vsll.vi 16 → vfmax.vv → vfncvtbf16.f.f.w`，核对向量模式切换和寄存器上半组。另做合法原地覆盖与异址对照，证明最后旧读之前不写、不对 L2 发布 C，结果与纯矩阵可区分。
- **共同收尾**：全部外部输入搬完、没有后续外部读取后发一次 `INPUT_RELEASED`。所有目标 Y 字节都在最后一次可见 store 后交给 MFE，覆盖全部远端写 ACK 和成功 WAIT 后发一次 `OUTPUT_READY`；最后 `TASK_RET`，核对真实 `RETIRE_READY → RETIRE → TASK_COMPLETION` 和零残留。阶段申请与这两个 Task 信号是不同协议。

### 5.3 Ex5：一条 Task，两次独立授权，中间值只在 L1

`D` 不是 bias，不广播。对 `b=0,1`，首先 `C_b=N(M(A,B_b))`，再 `T_b=N(fadd_RNE(W(C_b),W(D_b)))`。在本 Task 将 T 转置排成 `TK[k,m]=T[m,k]`；第二级 `Y_b=N(M(T,W_b))`。`TK` 是 T 的物理 K-major 表示，不是再对逻辑 T 做一次数学转置。中间两次收窄和第二级最终收窄均是可观察边界。

下表为可实施的静态索引分配。`event` 与 action 在本例同号，`phase`、`chain` 是各自子序列的序号，`END` 操作数是链序号，`WAIT` 操作数是事件号。`after` 不代替真实成功等待。

| action/event | 类型及目标                  | after         | 程序操作与证据                                                                  |
| ------------ | --------------------------- | ------------- | ------------------------------------------------------------------------------- |
| 0、1、2、3   | A、B、D、W 各一次入站       | 各自为空      | 首版依次提交并等待，遵守一个读 MOVE 信用；四者共 6,144 B。完成后可释放外部输入  |
| 4            | phase 0，2 台               | 0、1          | `SUBMIT 4; WAIT 4`，锁存 grant，不能以动作号当物理 ID                           |
| 5、6         | 链 0、1，槽 0、1，各 bank 0 | 各依赖 4      | 先开两链；每链 16 个 TK2，drain 至 C；`END 0/1; WAIT 5/6`，核对全组结清         |
| 无新动作     | 同 Task RVV Add 与标量转置  | 数据依赖 C、D | 核验 C/D 扩宽、加法、收窄、T store、转置及 TK 可见性；不占 W3 租约，不提前还 W1 |
| 7            | phase 1，重新申请 2 台      | 2、3、5、6    | TK 可见后 `SUBMIT 7; WAIT 7`，新 phase generation；不得假定沿用原物理实例       |
| 8、9         | 链 2、3，槽 0、1，各 bank 0 | 各依赖 7      | 重新 seed，逐 K 读同一 TK 和各自 W；drain 至 Y，`END 2/3; WAIT 8/9`             |
| 10           | 唯一出站 Y                  | 8、9          | 只写 1,024 B，等远端可见、W6 和 `WAIT 10`；检查无 C、T、TK 的外部事务           |

**转置落地。** 每块用单层 16 轮倒计数，内层 16 对 `lhu/sh` 静态展开，源行指针每轮加 32 B，目标列指针每轮加 2 B。设 `k=16b+n`：

```text
src = 8192 + 512*b + 32*m + 2*n
dst = 9216 + 32*k + 2*m
TK[0:32,0:16] = concat(transpose(T0), transpose(T1), axis=0)
```

检查 512 个 BF16 源和目的坐标一一对应。两次矩阵计算各需两条 seed、32 个 MAC 父指令和两次完整块读出。阶段 1 的 A 来自两个上游链次及 D 的合流，扇出给链 2、3。静态图中 `chain_inputs[2].a` 与 `[3].a` 引用同一 `TK` 节点，最终 `outputs` 只引用链 2、3 的收窄结果。**另跑第二级改为 PRELOAD 的等价对照**，分别核对本地 TK 与外部 W 两个生产者，不能拿 VRF 成功代签。改变 TK 某一 `sh` 目的地址、漏一次 narrow 或跳过 Add，必须能找到首个错误元素。

### 5.4 证明是通用模型，而不是第五例特判

以下专项不抵扣 15 对。除静态拒绝外，采用同版正式 ELF、独立输入、真实 RTL 与逐位复评。`@` 之间均按声明写回 BF16 再读，矩阵相加按显式扩宽、FP32 加法、收窄执行。

| 构造                               | 必须分辨的行为                                                                                                  |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------- |
| `Matmul(RVV(X), B)` 及本地右操作数 | 左右互换、双本地、单侧外部；VRF/PRELOAD 各验，拒绝误把未写 scratch 当外部输入                                   |
| `(A @ B) @ C`                      | 无恒等后处理的矩阵接力，前级结果不发布，复用 bank 也要重新 seed                                                 |
| `(A @ B) + (C @ D)`                | 异源链合流，不得抹掉任一路 flags；一条结果可扇出，多次引用不能重复记 MAC                                        |
| `Matmul → RVV → Matmul`            | Ex5 和不同布局/寄存器分配的变体；验证两阶段、扇出和中间可见性                                                   |
| 非模板与尾部                       | 同 ELF 交换独立工作次序；非方阵转置、两轴拼接、未见合法组合；`12×11×5` 的 `2+2+1` 恰好 660 MAC，不触碰无效 lane |

<a id="trace"></a>

## 6. 先设计如何看 Trace，再开始正式采集

**最终交接首页是 `derived/README.md`，不是日志列表。** 每行给出用例、Context/Task、实际槽、可直接打开的全窗 `*.perfetto.json`、`*.trace.txt`、`*.disasm.txt`、关键拍书签与原始证据相对链接。首页置顶下列观察问题；点击文件或在 Perfetto 搜索书签名即可定位。不能等用户自行猜测哪条 track 对应哪台物理实例。

| 搜索书签       | 用户应当看到什么                                                                           | 必须能追到的反证                                                                          |
| -------------- | ------------------------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------- |
| `FOUR_MAC`     | 同一竖线上四条物理 M 轨都有有效 PE 握手，分别属于两个 Task 的两份互斥 grant                | 另给满授予但有实例没有有效 MAC 的窗口，列出缺的实例和当拍事实                             |
| `LMD/i`        | 在实例 i 的三条独立轨，同拍分别是 C2 操作数写、C1 计算、C0 读出；显示组代次和两个 AM       | 相邻拍仅两两重叠、错实例、延迟末读和 C2 等待 AM0 安全释放                                 |
| `EX5/TK`       | 选一个 `(m,k)` 从 C、D 的原始位型追到 Add、T、`lhu/sh`、TK，再到两条下一阶段父指令实际消费 | 原始表支持所有 512 项；首末元素、`k=15/16` 和非对角元素有书签，错转置或错误舍入有首个差异 |
| `END_SCOPE`    | 旧链 END、相关 store 可见、W6、WAIT、phase release 分开；不相交预取仍在途                  | 同范围延迟时 END 被保护，对端延迟时本链仍能前进                                           |
| `LAST_USE`     | Ex5 中段只有租约归还；N=3 最后使用后 W1 余额改变，B 在 A 的 RVV 尾段获授                   | 旧整 Task 对照、回执背压、重复消息和未结束的后继阶段                                      |
| `CANCEL_REUSE` | 旧操作受理、冻结、结清、复位、同号新代与迟到副本的处置，新代输出正确                       | 伪造旧回波污染新代要被拒；不把两个冷窗首尾拼接                                            |
| `Y_VISIBLE`    | 最后有效写、MFE 本地读、远端 ACK、发布和 Task 退休的真实边界                               | 延迟最后 ACK 着重展示不可提前发布；另标队列与首接纳                                       |

### 6.1 采什么，在哪里采

| 轨道组                         | 数据源与要补的证据                                                                                                                                                                                                                                                                                                                                                                                |
| ------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `Task / ctx0,ctx1`             | W1 `PLAN/HOLD/BIND/FINAL`、接纳/排队、Program 驻留及 epoch、Frame/票据、pair 和各类信用变化、phase grant/release、取消与退休。Group 记录用真实 link beat 映射 DUT 边沿，无法映射的时间另列                                                                                                                                                                                                        |
| `UCE / ctx`                    | [C041](../../hardware/coral_nexus/sim/cabi/cn041_probe.inc#L510-L555) 逐 lane `valid && ready` 为发射；另画等待、E2、返回与每条退休点。用 generation、`op_seq`、PC、指令字和完整父 tag 串联；不能把退休时间当发射或固定发射至 E2 延迟                                                                                                                                                             |
| `VME i / lease, L, M, D, wait` | [物理行](../../hardware/coral_nexus/sim/cabi/cn_cu_probe.inc#L421-L487)按 i 分组，每实例独立显示 owner、chain、bank、组、K、mask、有效工作、drain 行/字和背压。区分 fill 接受与 [L 实写](../../hardware/coral_nexus/sim/cabi/cn_cu_probe.inc#L347-L374)，VRF 来源另记实际交付，不伪造 RAM L。零 mask/取消接受留诊断，不计有效工作                                                                 |
| `Frame / W4`                   | 逐请求、bank 实际读写、byte mask、byte enable、有效 payload、返回数据/状态、可见和最后读者。现有 [scalar 侧流](../../hardware/coral_nexus/sim/cabi/cn_rvv_service_probe.inc#L265-L286)缺数据，须从[真实请求和交付](../../hardware/coral_nexus/rtl/top/coral_tile_scalar_top.sv#L1967-L2024)及实际 bank、向量返回/VRF/PE 消费端补只读 tap。标量 store 请求不等于实写，drain 后快照不能还原逐次覆盖 |
| `RVV / ctx`                    | 原版 `rvv_service.jsonl`、`rvv_falu_uop.jsonl`、`rvv_supply.jsonl` 联结配置、源/目的寄存器组、有效元素、RS 发射、返回、写回和 flags。按 owner 和实际数据追 Ex5；硬件值、静态推导、oracle 期望分栏                                                                                                                                                                                                 |
| `MFE / W6`                     | 每笔 submit、分段 request、response、local close、远端写 ACK、terminal、W6 alloc/store、WAIT 挂起/释放。共享记录按各自 selector、事务和 owner 关联，不把共享记录所在的实例行当作事务归属                                                                                                                                                                                                          |

所有新 tap 只读，同一个 P1 采样点、同一 DUT 时基；不能生成 ready、修改发令、影响回收或扩大带宽。每条侧流独立版本、声明来源与完整性规则。识别 `cn_cu_edges/v1` 真实头，不把 [exec/v3 中的观测版本声明](../../hardware/coral_nexus/protocol/cu_exec_v3.json#L25-L31)直接当文件头。若旧字段不能无损表示本地 producer 或多 bank 身份，扩展流显式承载，禁止填假 MOVE ID。检查新库实际导出的能力；缺轨先修采集，不用退休、推断值或不同次运行补齐。

### 6.2 捕获、复评和 Trace 生成

1. 由独立外部见证在采集前固定目标、物化树、库/收据、两槽、程序、输入、调度、资源、oracle/profile、采集限额、批次和启动 nonce。每个 normal/passive 会话独立；passive 首次 drive/tick 前启用全部必要 probe，写入专属目录。比较输入、实际身份、输出字节、每 owner 双账本、退休序列和边沿、边界事务及可比窗口。只排除事先列明的采集元数据差异。禁止 debug/注入窗口顶替基线。
2. 用独立 `first_edge` 与最终 `status["0"].posedge_count` 定窗口，`edges.jsonl` 每拍每实例恰一行。[严格 reader](../../hardware/coral_nexus/verification/checkers/cu_edges_check.py#L87-L140)验证 `last < max_edges`、`N × (last-first+1) ≤ max_edge_records`、单行和总字节、请求摘要、trailer、EOF。测试 `2^32−1` 合法计数与下一次溢出；完整窗口不可静默截短。Ex3 dual 的 4 GiB/800,000 Group cycles 仅为旧稿试算，当前[默认额度](../../pipeline_validator/cosim/native_cu.py#L267-L273)不同。先用小样测行宽、磁盘及峰值内存，独立协商各流上限；不足作 `INCOMPLETE`，用新 attempt 重新登记并采全窗。
3. [read_pair_window 与 iter_pair_rows](../../hardware/coral_nexus/verification/checkers/cu_edges_check.py#L403-L470)后按 edge 聚齐 N 行，顺序归并各流；维护在途身份表、区间、计数、行号和首个差异。可多遍流读或使用可重建的磁盘索引，不把 [check_r5_delivery](../../hardware/coral_nexus/verification/checkers/cu_execution_check.py#L631-L658) 等下游继续接到全量 `list`。必须消费到 EOF 再判定。用 Ex3 dual 记录最大 RSS、行数和各文件字节数，尾部丢一行也必须拒绝。
4. `llvm-objdump -d image.elf | python hardware/coral_nexus/scripts/zvt_disasm.py` 解实际 A/B，保留原始字和 Nexus CSR 友好名，零 `<unknown>`。逐槽检查 `.text` 覆盖，核对每条发射/退休 PC 与当次映像中的机器字。按实际 pin/epoch/handle 关联，不能假定 `ctx1` 天然使用 B。每个样本索引两槽原件与实际执行槽，未执行的槽标明未执行。
5. `trace.txt` 列完整窗口、阶段、实测关键拍与空洞、首错、输入输出、flags 和证据索引。`bookmarks.json` 每项含 `case/mode/run/edge/track/owner/instance/phase/chain/PC/tag` 的适用字段及 `file:line`、行内下标、原件 SHA-256。主 Perfetto 全窗可直接打开；密集数据允许分轨/分卷，保留绝对拍号、同 run 键、范围和反查索引，不下采样掉短事件。按位 payload、64 位 ID 和掩码用无损字符串，数值计数器另列。
6. `1 µs = 1 DUT posedge` 只是显示比例，Chrome JSON 的 `ts=edge`，Perfetto SQL 的 `ts=1000×edge`（ns）。瞬时握手画点；连续状态按 `[first,last+1)`，不同并发阶段分轨。相邻退休段共享边界时，下一段保留实测首拍，前段提前一拍结束；无剩余宽度则画原拍点。已发未退休区间可分道，不能推迟起点消除重叠。逐项反查首末拍和原始行；Group cycles 不按常数换算。

### 6.3 Perfetto 的独立交叉检查

用[仓库钉住的工具](../../hardware/coral_nexus/env/seed_targets.json#L61-L68) `examples/artifacts/tools/trace_processor_shell` 对每份主文件和分卷执行 SQL。约定每个有效物理进展拍每实例每种类型恰一个聚合点 `CU.L`、`CU.M`、`CU.D`，保留下钻原始子记录；`args.instance` 为整数，`args.scope_key` 为同 run、tile、owner、phase、instance 的无损键，`args.block` 为本槽独立输出序号。以下查询仅对已验真实有效性、单次运行的指定正例执行：

```sql
SELECT name, value FROM stats
WHERE value != 0 AND severity IN ('error', 'data_loss');

SELECT ts / 1000 AS edge FROM slice WHERE name = 'CU.M'
GROUP BY ts HAVING COUNT(DISTINCT extract_arg(arg_set_id, 'args.instance')) = 4;

WITH e AS (
  SELECT ts, name, extract_arg(arg_set_id, 'args.scope_key') AS scope,
         extract_arg(arg_set_id, 'args.block') AS block_id
  FROM slice WHERE name IN ('CU.L', 'CU.M', 'CU.D')
)
SELECT scope, ts / 1000 AS edge FROM e
WHERE (name = 'CU.L' AND block_id = 2) OR (name = 'CU.M' AND block_id = 1)
   OR (name = 'CU.D' AND block_id = 0)
GROUP BY scope, ts HAVING COUNT(DISTINCT name) = 3;
```

第一条必须空，后两条分别与**独立原始流复算的完整集合**一致，专项正例还要满足第 7 章的非空条件。一般负载无三块时不运行三块断言。若同拍同类涉及多个逻辑块，按块拆点并以不同实例去重，不能丢掉第二个块。另核对各类型点、切片、counter 数值项、flow（若有）与源记录的多重集合，逐轨检查错道、溢出道、首末漂移和无依据的重叠。只过 SQL 不算用户已看过。

<a id="acceptance"></a>

## 7. 独立验收合同

### 7.1 从程序到物理工作的证据链

- **合法性**：从两份已链接指令和控制面复算 v7。覆盖错转置、跳过 Add、交换 A/B、在已关 phase 重开、未 WAIT 早读、死链、混版本七类原稿负例，再测错精度、过期写者、跨代、未初始化、跨界、寄存器上半组破坏、同值不同来源和异常路径。重算内外摘要后仍须在目标语义检查点拒绝，不能只测 checksum。
- **数值**：以独立、预先登记的算式和输入为准，不能把被测 policy 自己当预期。复用 [C047 `vtfmm_tile`](../../hardware/coral_nexus/verification/oracle/bitwise_vme_matmul.py#L268-L320) 与 [RVV 原语](../../hardware/coral_nexus/verification/oracle/bitwise_rvv_fp32.py)，整数/有理数按 TK 顺序复现乘积树和 FP32 累加 ROD，乘法溢出与累加饱和分开；现场 `frm=RNE`，逐次收窄、加法、maxNum、符号零和 NaN 按[冻结数值合同](../../hardware/coral_nexus/protocol/w3_numeric_profile_v1.yaml#L404-L457)。逐字节核对每个中间见证、最终物理 Y 及逻辑矩阵。
- **归属**：按 Task 与代次分别 OR 每操作增量，VME 只导出 OF/NV，RVV 核对实际 IEEE flags 和适用的 `vxsat`；不做 sticky 终值相减。使用不同、非对称、可重放的两侧和两块输入，普通有限值能分辨换块、换轴、漏 Add，另用定向 NaN、溢出及临界舍入区分 flags。双跑要能识别串账，允许合法零值，不要求无除法程序产生 DZ。指定相同角色在单跑/双跑的输入相同，要求结果与 flags 相同，不要求时长相同。
- **真实工作**：按 `issue → E2 → 物理接受 → 对应返回/退休` 核对父操作和所有子工作，不硬编码延迟。M 只计有效、非取消、非重算且符合 mask 的 PE 乘数对，按 `(owner,链次,m,n,k)` 精确去重，合计须等于数学工作。L 是实际写入该实例操作数组的有效字，D 是旧 AM 数据在有接收保障的通路交付；请求、持有、busy、退休都不能代替。

```text
key = (run, tile, owner, phase_generation, physical_instance)
triple[key] = L[key,C2] & M[key,C1] & D[key,C0]
four[run,tile] = M[instance 0] & M[instance 1] & M[instance 2] & M[instance 3]
```

第一行集合逐槽核明链次、代次、G0/G1 与 AM0/AM1，**同一满池运行的共同持有区间内每台至少一次**，不要求各台的三交集拍相同。四路专项在一个无注入 `2+2` 窗口内验四个不同物理实例、两个不同 Task、各两台且均有有效 MAC，至少一拍。不能把同实例多个 PE/两个 bank 计成多台，也不要求四台同拍都有 L、M、D。未取得见证且窗口完整是能力未达，不能写成“缺采样”。

### 7.2 同版 AT 矩阵

矩阵逐行固定 `AT、N、策略/表/库、程序、两槽 ELF、Context、输入、对照、注入点、预期判据、原始件和复判路径`。新 CU 行全部走 v4；旧 A、v1–v3、旧回归各自列出，不填新行。`N/A` 仅用于结构上不适用并有预先记录的理由。未启动、缺件、功能失败和已暂停不合并。

| 用例   | 正例及覆盖配置                                                                     | 拒绝或压力对照                                                                   | 任务卡              |
| ------ | ---------------------------------------------------------------------------------- | -------------------------------------------------------------------------------- | ------------------- |
| AT-01  | N=1/2 单 Task 一台；N=3/4 同 Task 双实例真实 MAC 交集                              | N=2 单 Task 申请二台；重算或把子块计成实例                                       | V4-13、V4-23        |
| AT-02  | N=2 `1+1`、N=3 `2+1`、N=4 `2+2`，双 AM 容量、长短链和两侧工作；N=4 另验 `FOUR_MAC` | 反向提交、单侧背压、错绑返回与第四路空掩码                                       | V4-22、V4-23、V4-24 |
| AT-02a | 合法 producer 已提交后等待可恢复，W1 不能部分预留后卡住                            | 超额、跨 owner 环、持一等二、先 WAIT 后 producer/END、等未来释放                 | V4-04、V4-15、V4-25 |
| AT-02b | N=1..4 满池逐实例 `M(C1) ∩ D(C0)`，AM0→AM1→AM0                                     | 延迟旧读出和最终返回；不准 C2 抢占，其他合法工作有进展                           | V4-13、V4-14、V4-22 |
| AT-03  | 正式纯矩阵、两种 ReLU、非内置仿射、四类组合及可变次序                              | 跨链错值、中间 C 外写、越权或早发布                                              | V4-17 至 V4-21      |
| AT-04  | 每配置有真实 UCE 先入再搬入，停顿解除后只提交一次                                  | 缺可信表零 entry；错 token、方向、代次或动态范围零目标搬运                       | V4-06、V4-07、V4-17 |
| AT-05  | 同一 Task 实见 MFE 写下一半区与计算、读旧 Y 与下一块计算分别重叠                   | 旧 store、最后旧读、远端 ACK 延迟，别名必须挡、不相交能前进                      | V4-10、V4-14、V4-22 |
| AT-05a | N=1..4 单独验 MFE 填另一半与当前 L1 读交付同拍；满池逐实例三块 `triple` 非空       | `t` 仅 L/M、`t+1` 仅 M/D、错代、迟到输入、延迟消费、错行号                       | V4-11、V4-12、V4-22 |
| AT-06  | 原版 RVV 纯向量、尾掩码、双侧访存、相异配置和同 owner RVV/独立矩阵真实重叠         | 串账、跨 Context 假重叠、只排队无执行。增强吞吐目标暂停，不以 Ex4 串行后处理代签 | V4-08、V4-25、V4-26 |
| AT-07  | N=1..4 适用窗口，含 N=4 双向取消和连续同号换代                                     | 迟到回波、漏终态、错误唤醒、重复归还、部分写污染                                 | V4-15、V4-16、V4-25 |
| AT-08  | A/B/C、N=2 与 N=4、消融、峰值、旧包回归、冷热及失败全集                            | 混批、伪预登记、改窗、丢退化、换 provider。仅测量事实，不代签正式性能            | V4-25、V4-26、V4-27 |

### 7.3 性能只报事实，调度按证据修改

1. **先登记再采样。** 参考 [W7 测量合同](../../hardware/coral_nexus/verification/contracts/cu_perf_observation_contract_v2.yaml#L151-L334)新建独立 v4 事实批次，不改旧登记。A 为旧 N=1 自动 mover，B 为 v4 N=1，N=2 为 pool control，C 为 v4 N=3，v4 N=4 单列。登记完整行键、适用关系、同工作布局和资源、profile、端口、带宽、基线、对照、注入和温度。每个测量行冷、热各三对，分别取中位数再算比率；与 15 对功能样本分开。冷态每个身份首次 miss，热态须同会话先 prime 并证明窗内无 install/eviction。
2. **五类工作集。** 长 K `16×16×256` 共 16 块、1,048,576 MAC，预锁稳态内部块；短尾 `12×11×5` 单波和双波含间隙；三块 ReLU 融合 24,576 MAC，A 用连续非融合 Task 真写读 C，计全部额外流量；原版纯 RVV 每 Context 4,096 个独立 BF16 加法元素；双 Context 竞争每侧 8,192 MAC，比较各自单跑与双跑。N=4 的规模扩展另列，不能把两倍工作量当等量加速。
3. **四格消融。** 固定 N=3、单 Task 一台、相同工作和资源，串行无跨块交集；只开输入双缓冲须有 L/M、无 M/D；只开 AM 双缓冲须有 M/D、无 L/M；两者皆开须有三交集。另做 MFE 提前预取和 W1 整 Task/末次归还的匹配对照。调度禁用不等于物理容量变少。
4. **主窗**为首次所需 Task 接纳到最后所需 Y 的实际远端 L2 写 ACK，含首末拍、handoff 和后续接纳等待；同时报告排队、enqueue 到 ACK、各 Task、稳态间隔及各类字节。吞吐按唯一正确工作量除以窗口拍数。错结果不参与收益比较，失败行仍保留。按精确分数计算后只舍入一次，保留主窗或排队窗任一退化，不直接相加重叠等待。
5. **峰值和空洞。** 每个目标逐物理实例、可用模式、几何和发射节拍做独立饱和微内核诊断，重查历史 N=3 实例 2，并覆盖 N=4 全部实例。分别报 `REACHED/NOT_REACHED` 及原始归因；未达不是删行理由。理论上限、实测节奏和正式授权分开，不能拿候选最大值补峰值。未独立获批不计算正式利用率；未来分母须包含所有配置实例。逐链记录无 parent、缺行、AM/seed、发射、RS/ROB、回包、VRF/LSU、bank、MFE、信用等并发阻塞位及并集。主因按预登记的首个未满足前提归类，多个阻塞无法消歧时保留原始集合和未知原因，不凭计数器宣称因果。
6. **四路不达时**：先对比合法的交错发令、双链预取和 K 循环，追踪首个缺 parent、操作数、路由或返回的真实握手。再按证据一次改一个非 RVV 约束，复用[调度提案](../proposal/VME_Cluster_Scheduler_v0.1.md#L45-L99)中适用部分，不强制新增整套控制器。不能插固定等待、延迟已就绪 PE 来凑同拍、复制工作、增加空算或用注入样本签能力。设计变更后重新锁定身份并重跑受影响行。若确需扩容或新指令，交阻塞报告，不降低四路硬门。

<a id="cards"></a>

## 8. 串行任务卡：实施者从 V4-01 开始

本计划独立编号，不改 `tasks.md`。**按编号串行，每卡依赖前一卡通过；表内另列关键输入。** 卡内可分实现、独立测试和复评角色，共用文件由一个负责人集成。先写预期与反例，再实现，最后验证、留收据、单卡提交。前置卡通过只代表其声明的范围，不能提前签收示例。每张硬件卡都执行第 9 章形式验证；不是到最后补证明。

### 8.1 合同、程序和可观测执行

| 卡号  | 关键输入 / 改动落点                                                                                                                              | 本卡交付和通过条件                                                                                                                                                                 |
| ----- | ------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| V4-01 | [需求与评审](../../review/T002_R5_CU_requirements_review.md)、`V/matrix/`                                                                        | 建需求→行→反例表，记录旧版本和拒绝集合、物化树、N=1..4 资源、试验和签批边界。独立列出 15 对、四路、逐实例流水和复位，不用总 PASS 补格                                              |
| V4-02 | V4-01；`H/protocol/`、`V/contracts/`、`V/formal/cu/`                                                                                             | 写 v4 契约、已知向量、来源锁/选组/最后使用协议、拒绝矩阵和形式目标。核算 Ex5 与六链最坏资源、投影和可达边界，双槽正反向解码。独立复批新 seal 并获开发验证许可，否则停在本卡        |
| V4-03 | V4-02；`P/package/cu_policy_contract.py`、`cu_values.py`                                                                                         | 严格类型、惰性坐标 DAG 和最终覆盖；验错轴、环、死链、共享扇出、超大可编码维度和缓存上界，旧 v3 报告不变                                                                            |
| V4-04 | V4-03；`P/package/{cu_progress,cu_selection,cu_lifetime,instruction_coverage}.py`                                                                | 按路径重放、跨区访问、标量/向量版本、寄存器组和扩宽语义；同 ELF 两序合法，单支缺定义、自锁及越域失败                                                                               |
| V4-05 | V4-03/04；`H/scripts/lib/cu_kernel_build.py`、`P/package/{binding_ir,cu_frame,cu_operation,cu_operand,seal}.py`                                  | 双槽生成、链接窗口、Frame、进展和重载。N=1 允许消歧；VRF/预装、首组、最后使用计划可复算。重签非法正文、伪 v4、单槽错表拒绝，无半份 release                                         |
| V4-06 | V4-02/05；`P/cosim/{cu_abi,cu_exec_abi,cu_exec_projection,program_prepare}.py`、`H/sim/cabi/`                                                    | 独立 v4 查询、投影、可信承诺和双槽原子暂存。实测 C 与 Python 相同表字节及错误类别，B 坏时旧槽不动、零退休；不借用 `R5Commit` 授权                                                  |
| V4-07 | V4-06；`H/rtl/top/{cu_exec_tables.sv,cu_exec_integration.svh,cu_tile_issue.sv}`、构建 overlay、Bazel、`H/scripts/handlers/build_config_stage.sh` | 明确 v4 构建选择，生成 N=1..4 开发库和能力回读。实测同槽入口、缺表、错代、取消，未接通能力必须拒绝；旧 provider 和默认构建隔离                                                     |
| V4-08 | V4-02/07；`H/rtl/top/*probe*`、`H/sim/cabi/cn_*probe.inc`、`P/cosim/cu_capture.py`                                                               | 补齐第 6 章 P1、标量/向量 payload、bank、AM、PE、W1 及阻塞原始流；逐源验证合法零、缺行、截断、溢出和无反压。后续硬件卡同步接入新增真实信号                                         |
| V4-09 | V4-05 至 V4-08；`P/cosim/{run,cu_plan,cu_launch,cu_schedule,cu_execution,native_cu}.py`、`V/checkers/`                                           | 接入版本化正式场景和自定义输入，复用 `RtlTileBackend`、真实 Group、ByteStore 和双跑。流式复评按实际槽与多代 owner 工作；无 oracle 只给执行事实。先用最小合法程序及截尾负例验证入口 |

### 8.2 按评审修缮数据面与回收

| 卡号  | 关键输入 / 改动落点                                                                                                                  | 本卡交付和通过条件                                                                                                                   |
| ----- | ------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------ |
| V4-10 | V4-04/09；`H/rtl/memory/{lsu_mslot,vec_dbus_bridge}.sv`、`H/rtl/top/`                                                                | 用真实请求和 bank 完成验证跨通路 RAW/WAR/WAW。缺门才修互锁；分别延迟标量写、向量写、旧读与部分访问，验不相交前进、已启动复合访问排空 |
| V4-11 | V4-05/10；`H/rtl/memory/cu_operand_ingress.sv`、`V/checkers/{cu_execution_check,cu_pipeline_check}.py`                               | 统一外部/本地来源锁与消费计划，实测本地 A、本地 B、双本地、共享扇出和最后读者。缺半行、伪 MOVE、错代、普通 VLE 误分送均被拦截        |
| V4-12 | V4-11；`H/rtl/vme/cu_operand_store.sv`、W4 路由、`P/package/cu_operand.py`                                                           | 首组与片号独立，测试 `0→1→0` 及反相、提前装 C2 不占 AM、末消费及 VMERT 延迟、重复片和取消。旧长 K 顺序不变                           |
| V4-13 | V4-05/12；`H/rtl/top/cu_tile_issue.sv`、`H/rtl/vme/cu_r5_parent_check.sv`、`V/checkers/cu_n1_check.py`                               | N=1 同槽两 bank 选链与返回，禁 selector，验同类不相交窗口及重叠拒绝、双 AM 算排共同拍和旧库兼容                                      |
| V4-14 | V4-10/12/13；`H/rtl/top/{cu_move_ledger,cu_tile_issue,coral_tile_scalar_top}.sv`                                                     | 按真实依赖切分 END、bank、phase 与全 Task 排空。三路延迟对照分别证实阻挡/放行，移除相关 fence 的变异必须红                           |
| V4-15 | V4-02/14；`P/cosim/{cu_budget,admission,retirement}.py`、`H/rtl/w1/`、`H/rtl/vme/vme_phase_group.sv`、`V/checkers/cu_quota_check.py` | 贯通最后使用回执及 W1/W3/W6 守恒，N=3 对端提前获授，双 phase 中段不还。背压、重复、回滚及满 Context 不超额；补 C022                  |
| V4-16 | V4-15；`P/cosim/{cu_terminals,reset_phase,native_cu}.py`、`V/scenarios/w6/`、`V/checkers/cu_terminal_credits.py`                     | 连续 RTL 同号换代、两侧取消、迟到副本和终态信用全闭合；保留 fail-stop。只跑台架、两次冷启动或超时均不通过                            |
| V4-17 | V4-03 至 V4-16；`K`、`V/oracle/`、`V/checkers/`                                                                                      | 实跑第 5.4 节及动态两序，证明不按 kernel 名分派；独立数据、寄存器、逐访问、两入口和逐位数值复核。原七类负例及生产守卫变异全部命中    |

### 8.3 五例、架构专项与联合交付

| 卡号  | 关键输入 / 改动落点                                                     | 本卡交付和通过条件                                                                                                                             |
| ----- | ----------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| V4-18 | V4-09/17；`K/cu_n4_pow.*`、`K/cu_n4_matmul.*`、`H/kernels/bindings/`    | 标准矩阵适配器及 Ex1/Ex2，按第 5 章链接双槽。检查纯向量零矩阵事件、双块全宽和实际 A 共享，不以旧包代跑                                         |
| V4-19 | V4-12/18；`K/cu_n4_matmul_kloop.*` 及 binding                           | Ex3 的两链 8 片与串行对照，逐链检查相邻片共同拍、K 次序、末片和全窗流读资源                                                                    |
| V4-20 | V4-14/18；`K/cu_n4_matmul_relu.*` 及 binding                            | Ex4 原地/异址、纯矩阵对照，验舍入、ReLU、写入可见、无中间外写及末使用点                                                                        |
| V4-21 | V4-10/11/15/20；`K/cu_n4_matmul_add_matmul.*` 及 binding                | Ex5 两阶段、四链、残差、转置、双消费者；VRF 主例与本地 PRELOAD 对照同值。512 元素均可反查实际写入、重读和消费                                  |
| V4-22 | V4-12 至 V4-14；`K`、`V/scenarios/`、`V/checkers/cu_pipeline_check.py`  | N=1..4 满池逐台三块正反例，分开证明两级输入、双向 MFE、M/D 和 L/M/D。输出实测拍集合；结构缺口进入 V4-24，不得把诊断标为能力通过                |
| V4-23 | V4-08/19/22；`V/checkers/cu_multi_check.py`、`K`                        | 对 `1+1/2+1/2+2` 建真实同拍判据，先用原硬件能力和合法软件交错。给出四路见证或可定位的缺口、最小失败与配对对照；本卡签诊断完整性                |
| V4-24 | V4-22/23；`H/rtl/vme/`、W2/W4、`V/formal/cu/`                           | **能力阻塞门**。若诊断不达，先按证据开独立非 RVV 修缮子卡，逐项证明和回归；已达则只复核。逐实例三块和四路同拍都成立才过，缺任一停线            |
| V4-25 | V4-16/21/24；`V/matrix/`、`V/unit/cu/run_n4_examples.py`、`V/checkers/` | 锁最终树和新库，重建五例，独立登记并正式采完 15 对与同版本 AT 功能行、压力和拒绝行。逐键核实完整性、数值与实际执行，旧包单列                   |
| V4-26 | V4-25；`V/matrix/`、`V/checkers/cu_workload_*`、`cu_peak_*`             | 在采样前锁定独立事实登记。完成五组工作集、各 N 对照、冷/热各三对、四格、末使用和逐实例峰值诊断，出具全部退化与归因；不签性能门                 |
| V4-27 | V4-25/26；`V/checkers/`、`V/unit/cu/`                                   | 生成第 6 章全部派生件和导航，独立 SQL 与原始流复核，重签反证、缺件恢复及断网只读复判。独立 reviewer 审查后只可标 `READY_FOR_USER_TRACE_REVIEW` |
| V4-28 | V4-27；当次 `derived/README.md`、独立复审与用户裁决                     | 将首页、重点 Trace、书签、反例、归档和限制交用户。收到用户对该摘要的明确认可后才签联合验收；退回时按受影响卡重做、换新摘要并复审               |

V4-22 和 V4-23 的卡内通过条件为**完整、可信、能定位的正负诊断**，未达到的能力原样记 `FAIL`，不能带缺件进入修缮。V4-24 是两项能力的强制复验点。若 V4-24 的修缮改变先前结论，按依赖重开相关卡，不借前版结果过门。

<a id="handoff"></a>

## 9. 实施入口、证明和最终交接

### 9.1 正式入口与产物

`V/unit/cu/run_n4_examples.py` 只负责编排和收集，不持有 DUT 算法或 oracle。扩展已有 `cn package`、`cn build`、`cn cosim` 路由，复用 [CuProgram](../../pipeline_validator/cosim/cu_execution.py)、[私有重定位](../../pipeline_validator/cosim/cu_schedule.py)和[分槽组合](../../pipeline_validator/cosim/cu_asymmetric.py#L234-L274)。v4 新场景显式列出 `target/release/receipt、epoch、mode、pins、slots_by_context、inputs、budget、capture、oracle_profile` 和独立见证引用。仅把输入与授权交给 DUT；预期值只进独立 checker。不要直接把[无 oracle 的 run_inputs](../../pipeline_validator/cosim/native_cu.py#L504-L532)改成返回成功。

正式五例默认 `ctx0→A`、`ctx1→B`，双跑保持各自在单跑中的输入和槽，独立私有 L2/Frame/flags，另测交换槽位，确认程序部署与硬件 owner 不混用。分开验证“双槽装载校验”和“该 Task 取了哪个槽”。对照[当前单槽输入计划](../../pipeline_validator/cosim/cu_plan.py#L15-L40)，不能把 `pins=[0,1]` 当作已执行两份 ELF。

以下为**实施完成后**的命令合同。`CN_BUILD_CU_V4=1`、`prepare`、`verify` 和新场景由 V4-07/09/25/27 接入，不是当下可运行的 v4 命令。`prepare` 从已批准的外部清单核对源码、包、库与输入，只生成场景，不得自签。`verify` 对五例重算；架构专项与 profile 由各自预登记矩阵驱动，再做联合复评。

```bash
set -euo pipefail
H=hardware/coral_nexus
CN="$H/scripts/cn.sh"
CFG="$H/configs/cu_c2_n4.yaml"
RUN="$H/verification/unit/cu/run_n4_examples.py"
: "${V4_WITNESS:?supply an independently approved run manifest}"
: "${V4_WITNESS_SHA256:?supply its independently recorded digest}"
mkdir -p out/coral_nexus/n4-examples
E=$(mktemp -d out/coral_nexus/n4-examples/attempt-XXXXXX)
"$CN" sources verify --out "$E/sources"
CN_BUILD_CU_V4=1 "$CN" build --config "$CFG" --out "$E/build"
for case in pow matmul matmul_kloop matmul_relu matmul_add_matmul; do
  name=cu_n4_$case
  "$CN" package --binding "$H/kernels/bindings/$name.yaml" --config "$CFG" \
    --out "$E/packages/$name"
done
args=(--root "$E" --witness "$V4_WITNESS" --witness-sha256 "$V4_WITNESS_SHA256")
conda run -n elenor-validator python "$RUN" prepare "${args[@]}"
for case in pow matmul matmul_kloop matmul_relu matmul_add_matmul; do
  for mode in ctx0 ctx1 dual; do
    key=cu_n4_$case/$mode
    "$CN" cosim --scenario "$E/plans/$key.yaml" --backend rtl --rtl-tile-mask 0x1 \
      --config "$CFG" --library "$E/build/libcn_cosim.so" --out "$E/runs/$key"
  done
done
conda run -n elenor-validator python "$RUN" verify "${args[@]}"
```

上例是全绿路径；批处理器须保留每次命令、退出码、失败与未运行行，不能只枚举已有目录。若见证在构建后才能签发，先完成构建与封包，将摘要交给独立登记方，再从 `prepare` 继续，不能为对齐新收据改写旧登记。每卡使用新目录，保留原始件不变：

```text
out/coral_nexus/n4-examples/<attempt>/
  build/                libcn_cosim.so, build_meta.json, readback, work/materialize_manifest.json
  packages/<case>/      release.yaml, slot_freeze.json, A/ and B/ (ELF, package, compiled, progress)
  plans/ inputs/        logical + packed bytes, plans, launch IDs and external witness references
  runs/<case>/<mode>/   normal/ passive/ oracle_report.json report.json run_end.json
  architecture/         per-N triples, FOUR_MAC, last-use, cancel/reuse and negative controls
  profile/              registrations, cold/warm pairs, controls, raw rates and regressions
  derived/              README.md, index.json, bookmarks.json and per-run directories
  derived/<case>/<mode>/  *.disasm.txt, *.trace.txt, *.perfetto.json, sql-audit.json
  gates/ formal/        command logs, JUnit IDs, mutation controls, import and cold proof audits
  receipt.json          machine verdict, scope, member hashes, gaps and review state
```

每对保留两侧 `manifest.json`、`window.json`、`services.json`、`boundary.json`、`retirements.jsonl`、`ctx{c}_{name}.bin`，被动侧另留 `request.json`、`edges.jsonl` 及配套原始 probe。缺失、异常或超时保留原始现场与 `incomplete.json`，不补成功封印。派生导航还须链接架构见证、每个修缮反例和 profile 样本，不只列五例。

### 9.2 每卡必须执行的验证

- **硬件卡先立证明目标。** 遵循[章程](../../.specify/memory/constitution.md#L52-L76)，加载 `skill://leanhardware`。先冻结独立可执行规格、输入/复位/状态对应、假设和反例；Chisel 先展开实际目标，从物化生产 RTL 经 v2lean 导入，证明初始化、步进和输出对应；用独立固定目标检查器及[冷重放入口](../../hardware/coral_nexus/verification/formal/cu/check_leaf.py)核对来源、实现摘要、定理依赖和公理。禁止替换简化 DUT、`sorry`、`admit` 或修改 `LeanHardware/`。只有独立冷重放成功才报 `PROVED`。不支持的时序目标标 `BLOCKED`，单列有界差分、真实背压和反例；不得用仿真涂绿必需证明或宣称整 Tile 无界活性。
- **证明分工。** V4-02/06/07：容量、版本、双槽原子和入口；V4-08：tap 不影响功能；V4-10/11：范围、跨通路可见和来源锁；V4-12/13：首组、末消费者、N=1 唯一父路由与 AM 隔离；V4-14：相关义务不可漏等；V4-15/16：末使用不可逆、余额守恒、迟到代次不能影响新代；V4-24：实际变更的发射、仲裁或返回谓词。每个目标配能编译且命中对应断言的变异；编译失败、超时或只撞摘要不算检出。
- **仓库门。** 项目 RTL 改自有源；上游差异用编号补丁、对应 series 和[单一 owner](../../hardware/coral_nexus/patches/file_owners.yaml)，不改 `upstream/`。在[唯一注册表](../../hardware/coral_nexus/scripts/commands.yaml)登记新测试，按影响执行 `cn unit --suite cu`、`contracts` 和 W1–W7 对应套件，硬件至少含 W3、相关调用者和旧 `cs1_c2` matmul/RVV cosim；W4 使用真实服务端。分别执行 `cn sources verify`、`cn gate --stage G1` 与 `cn gate --stage G1 --scope cu`，核对不同 scope、完整检查名单和实际 seal。触及 admission 等共享路径时补 C022 纯 Python 等价。主机跳过的 ABI 在锁定容器按 JUnit ID 补跑去重。
- **提交门。** 只对本卡变更格式化，保护 byte-pinned 成员与行锚点。执行定向 pytest、ruff、mypy 和仓库提交检查，隔离全仓钩子避免污染共享工作区。用最终字节复核测试、变异、库与收据；记录已知基线差异，不掩盖新增失败。每卡留输入、命令、退出码、期望、实测、覆盖、缺口、证据路径与 SHA-256，按卡选择提交，不带其他改动。

### 9.3 独立复审及停止条件

复用[路线 A 已加固的复评经验](tasks.md#L171-L178)，保留[原评审 R1–R9](../../review/T013_Route_A_ABC_acceptance_review.md#L30-L98)的反证：改写批次或复制重复号、互换 G1、修改聚合或 W6 清单、误判缺件、发射晚于 E2、把批次 ID 计为会话、格式化改变封印、二次舍入、漏排队窗退化。以独立输入重算，不能只读 runner 的 PASS。对签后篡改单个语义事实的副本重建下游摘要，要求拒绝原因命中目标规则。

| 裁决              | 触发条件                                                                                                    |
| ----------------- | ----------------------------------------------------------------------------------------------------------- |
| `input_error` / 3 | 错身份、伪登记、混版本、混批、未授权变体或 debug 顶替 normal                                                |
| `FAIL` / 1        | 完整证据显示错值、错 flags、非法复用、重复工作、拼接、完整正例没有规定共同拍                                |
| `INCOMPLETE` / 2  | 截断、超预算、超时、缺原始件、必要观察点无法归属或缺运行；不得当作受控拒绝                                  |
| `PASS` / 0        | 只覆盖明确的机器检查范围；复合错误优先级为 3、1、2、0。预期负例需同时匹配层级、类别、特征原因和零非法副作用 |

归档包含原始输入、全部消费者及依赖、双槽制品、库和来源、门禁、证明、Trace/SQL、复判工具与离线依赖。归档外发布 SHA-256 和独立见证摘要。在空目录解包，断网、只读、不挂原仓库和缓存，从原始件复算机器收据并逐字节比较；逐一移除关键成员，要求非零且指出缺件，恢复后再复算一致。区分重算收据、重新跑 RTL 和冷重放证明。任何源码、授权、输入或观测变化都让相应旧结论失效。

**最终签收条件**：V4-01 至 V4-27 证据完整且必过项已过，独立复审无阻塞，用户对同一归档摘要下的全窗 Trace 和关键反例明确确认。此前只能报告已完成的卡、尚缺的见证和复审状态。用户裁决单独绑定该机器收据和归档摘要，不回写原始证据。即使联合签收，也不代表恢复 D、批准 E3、证明硅片性能或关闭其他挂起任务。
