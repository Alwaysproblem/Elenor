# 验证手册：现在能跑什么，CU 实现后如何签收

从仓库根运行。旧 `cs1_c2` 和 CU 的 `cu_c2_n1/n2/n3/n4` 均有单 Tile 执行路径；后面的 T013 性能矩阵不是功能验收命令。首次环境准备见[维护手册](../../hardware/coral_nexus/MAINTENANCE.md)。需要锁定 builder、对应离线 Bazel/toolchain/wheel seed、主机 conda `elenor-validator`、仓库内空间；无 seed 时先按手册恢复，不换未固定依赖。输入 scenario、config、库必须在仓库内；每次证据输出使用新目录。

## 今天：一条真实基线路径

```bash
set -euo pipefail
H=hardware/coral_nexus
CN="$H/scripts/cn.sh"
CFG="$H/configs/cs1_c2.yaml"
mkdir -p out/coral_nexus/T001
E=$(mktemp -d out/coral_nexus/T001/attempt-XXXXXX)
"$CN" env verify --out "$E/env"
"$CN" sources verify --out "$E/sources"
"$CN" package --binding "$H/kernels/bindings/matmul_kblock.yaml" \
  --config "$CFG" --out "$E/packages/matmul_kblock"
CN_BUILD_VME_NATIVE=1 "$CN" build --config "$CFG" --out "$E/build"
conda run -n elenor-validator python -c 'import sys,yaml; from pathlib import Path; src,out=map(Path,sys.argv[1:]); doc=yaml.safe_load(src.read_text()); doc["package_root"]=str(out/"packages"); (out/"scenario.yaml").write_text(yaml.safe_dump(doc,sort_keys=False))' \
  "$H/verification/scenarios/matmul_dual_onetile.yaml" "$E"
"$CN" cosim --scenario "$E/scenario.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --config "$CFG" --library "$E/build/libcn_cosim.so" --out "$E/run"
for mode in ctx0 ctx1 dual; do
  jq -e '.verdict=="PASS"' "$E/run/$mode/run_end.json"
  test -s "$E/run/$mode/retirements.jsonl"
done
for ctx in 0 1; do test "$(wc -c < "$E/run/dual/output_ctx$ctx.bin")" -eq 512; done
```

三模式各自冷启动，不是同一次 warm replay。还要核对 `report.json` 的数值/flags、两条各自有身份的退休流和无 `unclosed`/`residual_pending`，以及 `build_meta.json` 的 target、库摘要、materialize manifest 与当前 `work_tree_digest`；不能只数文件大小。旧结果见 [C043](../coral_nexus_tile/execution/G3_compute.md#L74-L93)。旧库的两个 Context 窗口重叠不是两个 VME 的并行。问题定位可用注册套件，例如：

```bash
"$CN" unit --suite w3 --config "$CFG" --out "$E/unit-w3"
```

`cosim` 结果码：0 PASS，1 FAIL/FAULT，2 INCOMPLETE，3 输入/环境错误。负例要对照预期原因；超时不等于观察到受控故障。`cn unit` 返回测试命令自己的状态，不能按 cosim 的表解释。

## 真实 CU 实例池：两 Task 与同 Task 双链

N=1 的融合、仿射和双缓冲见 [T005](guides/T005.md)。以下两个场景分别使用 [N=2 双 Task](../../hardware/coral_nexus/verification/scenarios/cu_pair_task_onetile.yaml) 和 [N=3 双链](../../hardware/coral_nexus/verification/scenarios/cu_dual_chain_onetile.yaml) 的正式包。只在场景副本中更换 `package_root`，不要重写目标、权限、oracle 或期望值。

```bash
set -euo pipefail
H=hardware/coral_nexus
CN="$H/scripts/cn.sh"
mkdir -p out/coral_nexus/T007
E=$(mktemp -d out/coral_nexus/T007/pool-XXXXXX)
for item in 2:cu_pair_task 3:cu_dual_chain; do
  n=${item%:*}
  k=${item#*:}
  cfg="$H/configs/cu_c2_n$n.yaml"
  "$CN" package --binding "$H/kernels/bindings/$k.yaml" --config "$cfg" --out "$E/packages/$k"
  "$CN" build --config "$cfg" --out "$E/build$n"
  sed "s|^package_root: .*|package_root: $E/packages|" \
    "$H/verification/scenarios/${k}_onetile.yaml" > "$E/$k.yaml"
  "$CN" cosim --scenario "$E/$k.yaml" --backend rtl --rtl-tile-mask 0x1 \
    --config "$cfg" --library "$E/build$n/libcn_cosim.so" --out "$E/run$n"
done
jq -e '.runs["dual/base"].witnesses.common_mac_edges | length > 0' "$E/run2/report.json"
jq -e '.runs["ctx0/base"].witnesses.common_mac_edges | length > 0' "$E/run3/report.json"
```

每个 `base` 目录有 normal/passive 两个独立窗口。N=2 另需 `ctx0` 和 `ctx1` 单跑均正确；两个 Context 的输入、输出和 flags 必须可区分。N=3 同一 Task 只持两个实例，不要求其独占第三个。对照 `build_meta.json` 中的实际 capability 和 `passive/edges.jsonl` 的有效 PE 掩码；不以退休窗重叠代替同拍证据。[T007](guides/T007.md) 列出采样点、判拒原因和归档。

## 同一实例的三块流水

用上一节构建的 N=3 库，新增一个**只申请一个槽**的 Task。不拼接前两个场景的证据。

```bash
cfg="$H/configs/cu_c2_n3.yaml"
"$CN" package --binding "$H/kernels/bindings/cu_pipeline3.yaml" \
  --config "$cfg" --out "$E/packages/cu_pipeline3"
sed "s|^package_root: .*|package_root: $E/packages|" \
  "$H/verification/scenarios/cu_pipeline3_onetile.yaml" > "$E/pipeline.yaml"
"$CN" cosim --scenario "$E/pipeline.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --config "$cfg" --library "$E/build3/libcn_cosim.so" --out "$E/pipeline"
d="$E/pipeline/ctx0/base"
line=$(jq -er '.witnesses.pipeline.indexes[0].line' "$d/report.json")
sed -n "${line}p" "$d/passive/edges.jsonl" | jq '{edge, instance, owner, phase_generation, L, compute, D}'
```

取同一行的 C2 操作数写入、C1 有效 PE 接受与 C0 读出。另查 `witnesses.pipeline.mfe_read_edges` 验证第一级重叠。`ctx0` 下还有迟到输入、旧读延迟和末次消费延迟三个独立冷启动窗口，不能用它们补齐基线缺失的交集。判定条件见 [T009](guides/T009.md)。

## 取消、故障和旧代信用

沿用前两节的 `E`、三份 package 与两份库。每例只改副本的 `inject.package_root`；基准计划、触发指令和期望值由 [W6 场景](../../hardware/coral_nexus/verification/scenarios/w6/)固定。每次执行使用新目录。

```bash
for src in "$H"/verification/scenarios/w6/u4?_*.yaml; do
  id=$(basename "$src" .yaml)
  case "$id" in u4b_*) n=2 ;; *) n=3 ;; esac
  sed "s|^  package_root: .*|  package_root: $E/packages|" "$src" > "$E/$id.yaml"
  "$CN" cosim --scenario "$E/$id.yaml" --backend rtl --rtl-tile-mask 0x1 \
    --config "$H/configs/cu_c2_n$n.yaml" --library "$E/build$n/libcn_cosim.so" --out "$E/$id"
  jq -e '.verdict == "PASS" and all(.runs[].witnesses.counts;
    .accepted == .stored and .bank_releases == .sf and .failed_chains > 0)' "$E/$id/report.json"
done
"$CN" unit --suite w6 --config "$H/configs/cs1_c2.yaml" --out "$E/unit-w6"
```

这里的 `PASS` 表示正确处理了预期失败，不是算出了正常的 Y。`normal/services.json` 和 `passive/services.json` 记录收发链路；`passive/edges.jsonl` 中实例 0 的 `closure` 给出全 Tile 的 W6 实际存储、逐 Context 未清义务、Task 终态和最后一笔本地信用归还。换代与迟到重放在连续运行的 RTL bench 中验证，不能把两次冷启动当成复用。见 [T010](guides/T010.md)。

## N=4 双 Context 各两台 VME

[T014](guides/T014.md) 用 `cu_quad` 绑定重建 `cu_dual_chain` 的两槽包。`assembly` 只选构建时的汇编源，不改变共享的控制程序、运行时权限或每 Task 配额。`n4_unit_only` 不是可执行配置；`--prepare-only` 也不产生执行库。

```bash
set -euo pipefail
H=hardware/coral_nexus
CN="$H/scripts/cn.sh"
CFG="$H/configs/cu_c2_n4.yaml"
mkdir -p out/coral_nexus/T014
E=$(mktemp -d out/coral_nexus/T014/paired-XXXXXX)
"$CN" package --binding "$H/kernels/bindings/cu_quad.yaml" \
  --config "$CFG" --out "$E/packages/cu_dual_chain"
"$CN" build --config "$CFG" --out "$E/build"
jq -e '.caps | [.tile_count,.context_count,.physical_instance_count] == [1,2,4]' \
  "$E/build/cu_exec_n4_readback.json"
for src in "$H/verification/scenarios/cu_quad_onetile.yaml" "$H"/verification/scenarios/w6/q4_ctx?_cancel.yaml; do
  id=$(basename "$src" .yaml)
  sed "s|package_root: .*|package_root: $E/packages|" "$src" > "$E/$id.yaml"
  "$CN" cosim --scenario "$E/$id.yaml" --config "$CFG" --backend rtl \
    --rtl-tile-mask 0x1 --library "$E/build/libcn_cosim.so" --out "$E/$id"
  jq -e '.verdict=="PASS"' "$E/$id/run_end.json"
done
jq '.runs["dual/base"].witnesses | {quad, cross:(.common_mac_edges|length)}' \
  "$E/cu_quad_onetile/report.json"
```

正常计划包含 `ctx0/base`、`ctx1/base`、`dual/base`、`dual/hold`、`dual/reversed` 五次冷启动，各有独立 normal/passive 对照。`full_grant` 是四台同时获授，`by_context` 是各 Task 内双链共同 MAC 拍，`cross` 是两 Task 均有有效 MAC 的拍数；只有 `all_four` 非空才有四路同拍计算。两次取消分别先停一个 owner，再检查对端的 Group fail-stop。仅修改 `package_root`；若重建的包、场景或 oracle 摘要变化，不得手改取消场景的期望值绕过校验。

## N=3 双 Context `2+1`

在仓库根用 `elenor-validator` 环境执行。两个绑定共用 `cu_dual_chain` 控制程序，但选用不同的指令调度和实例配额，必须分目录打包。`cu_wide_n3` 使用 `cu_quad` 汇编，不使用 N=4 库。

```bash
set -euo pipefail
H=hardware/coral_nexus
CN="$H/scripts/cn.sh"
C="$H/configs/cu_c2_n3.yaml"
mkdir -p out/coral_nexus/T013
E=$(mktemp -d out/coral_nexus/T013/at02-XXXXXX)
"$CN" sources verify --out "$E/sources"
"$CN" build --config "$C" --out "$E/build"
"$CN" package --binding "$H/kernels/bindings/cu_wide_n3.yaml" \
  --config "$C" --out "$E/packages/cu_dual_chain"
"$CN" package --binding "$H/kernels/bindings/cu_banked_n3.yaml" \
  --config "$C" --out "$E/packages/cu_banked_n3"
sed "s|^package_root: .*|package_root: $E/packages|" \
  "$H/verification/scenarios/cu_asymmetric_onetile.yaml" > "$E/scenario.yaml"
"$CN" cosim --scenario "$E/scenario.yaml" --backend rtl --rtl-tile-mask 0x1 \
  --config "$C" --library "$E/build/libcn_cosim.so" --out "$E/accepted"
sha() { sha256sum "$1" | cut -d' ' -f1; }
cat > "$E/index.json" <<JSON
{"schema":"cn_cu_gates_inputs/v1","required":["N3"],"rows":[
  {"id":"asym","configuration":"N3","kind":"cu_run",
   "run":{"path":"accepted","sha256":"$(sha "$E/accepted/run_end.json")"},
   "scenario":{"path":"scenario.yaml","sha256":"$(sha "$E/scenario.yaml")"},
   "library":{"path":"build/libcn_cosim.so","sha256":"$(sha "$E/build/libcn_cosim.so")"}}]}
JSON
PYTHONPATH=. python -B "$H/verification/cu_gates.py" --index "$E/index.json" --out "$E/gate.json"
```

`N3` 要求两次单跑、双跑、反向提交、长 drain 及两次定向取消全部可复判。查看 `facts.witnesses["dual/base"]`：同拍三台授权、四份活跃 AM、跨 Task 有效 MAC 和三路有效 MAC 分开记。此配置不替代 C/D 的三块流水。独立故障试验和归档复判见 [T013](guides/T013.md)。

**短 K 对照另跑。** 七窗口中第二条链的 TN=12 是列掩码，不改变 K 长度。另在新目录复用同一 N3 库和宽侧 A 包，用 `cu_short_n3` 汇编重建独立的 B 包。以下命令接上面的 `E`、`H`、`CN`、`C`，在仓库根执行：

```bash
S=$(mktemp -d out/coral_nexus/T013/short-XXXXXX)
mkdir -p "$S/packages" "$S/dual"
cp -r "$E/packages/cu_dual_chain" "$S/packages/"
sed 's/^assembly: cu_banked_n3$/assembly: cu_short_n3/' \
  "$H/kernels/bindings/cu_banked_n3.yaml" > "$S/banked-short.yaml"
"$CN" package --binding "$S/banked-short.yaml" --config "$C" --out "$S/packages/cu_banked_n3"
sed "s|^package_root: .*|package_root: $S/packages|" "$E/scenario.yaml" > "$S/scenario.yaml"
M=hardware.coral_nexus.verification.checkers.test_cu_short_n3
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD:/repo:ro" -v "$PWD/$S/dual:/out" -w /repo coral-nexus-builder:c002 bash -ec '
  python3 -m venv --system-site-packages /tmp/venv
  /tmp/venv/bin/pip install --no-index --find-links out/coral_nexus/cache/cosim_wheels xdsl
  /tmp/venv/bin/python -B -m "$1" --scenario "$2/scenario.yaml" \
    --library "$3/build/libcn_cosim.so" --out /out' -- "$M" "$S" "$E"
python -B -m "$M" --scenario "$S/scenario.yaml" --library "$E/build/libcn_cosim.so" \
  --out "$S/dual" --replay
```

`dual/short.json` 记录逐链 parent 数、实测工作、返回和数值摘要。`ctx1.0` 必须只有 8 个 TK2 MAC，其他链各有 16 个；旧 B 包即使有尾掩码也会在发射前被拒绝。

## AT-02a 配额与死锁反例

两个各需两台 VME 的 Task 在 N=3 必须先后获授。用上文 N3 构建的 `E/build` 和 `E/packages/cu_dual_chain`，不要把这个试验送入要求同时获授的 `2+1` 门。以下在仓库根的 `elenor-validator` 环境执行：

```bash
set -euo pipefail
Q=$(mktemp -d out/coral_nexus/T013/at02a-XXXXXX)
M=hardware.coral_nexus.verification.checkers.test_cu_quota
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD:/repo:ro" -v "$PWD/$Q:/out" -w /repo coral-nexus-builder:c002 bash -ec '
  python3 -m venv --system-site-packages /tmp/venv
  /tmp/venv/bin/pip install --no-index --find-links out/coral_nexus/cache/cosim_wheels xdsl
  /tmp/venv/bin/python -B -m "$1" --package "$2/packages/cu_dual_chain" \
    --library "$2/build/libcn_cosim.so" --out /out' -- "$M" "$E"
python -B -m "$M" --package "$E/packages/cu_dual_chain" \
  --library "$E/build/libcn_cosim.so" --out "$Q" --replay
python -m pytest -n0 -q pipeline_validator/tests/test_cu_admission.py \
  pipeline_validator/tests/test_cu_package_build.py::test_at02a_quota_and_self_wait_refused_before_launch \
  hardware/coral_nexus/verification/unit/w3/test_w3_cu_{group,inst}.py
```

`quota.json` 的 `wait_edge`、`grant_edges` 是 DUT 上升沿，`finals` 和 `done_cycles` 是 Group 时钟。对照 `passive/services.json` 中的 `ctrl` 与 `transitions` 核验旧票回滚、新票授权及资源归还。非法 WAIT、背压解除和取消由 W3 bench 直接驱动发射与 W6 端口，详见 [T013](guides/T013.md#at-02a-配额与死锁反例)。

### T034：区分准入等待、实例占用和真实工作

W1 为 Task 预留的是可兑现的 AM 和终态容量，不是执行租约。`cu_budget_snapshot()` 的 `holders` 和 `waiters` 都带完整 TaskKey、Tile、Context、代次、事务号和程序身份。仅 `holders` 扣账。处于 `PARENT_PREP / WAIT_CAPACITY` 的 `waiters` 只持 PLAN，不能先取一台或持有 L2 绑定、PROGRAM 引用和父租约。补偿中仍有旧信用的票据不等于新等待者。

同一套判据支持上面的 v2 和 `cu_dual_full_v3`。R5 要从可信构建记录取得 `build_meta.json` 的独立摘要，不能用待验库自己声称的目标名代替。以下从归档复判真实 R5 记录，无需重编 RTL。重新采集用上面的锁定容器，另设全新 `--out`，透传 `--receipt-sha256`，去掉 `--replay`。

```bash
E=out/coral_nexus/T034/quota-izi2oN
M=hardware.coral_nexus.verification.checkers.test_cu_quota
python -B -m "$M" --package "$E/packages/full" --library "$E/libs/n3/libcn_cosim.so" \
  --receipt-sha256 "$(cut -d' ' -f1 "$E/libs/n3/pin.sha256")" \
  --out "$E/runs-2/full" --replay
```

`quota.json` 的 `quota.w1` 分列 Group cycle 和 DUT 上升沿，等待窗左闭右开。`quota.groups` 对照 `phase_open`、物理映射、两链 END、W6 存储、释放和 `TASK_COMPLETION`。阶段在授予握手的下一拍才可见；旧路由只保留到整组释放，不能带入下一位 owner。`quota.while_waiting` 中，实例占用拍包含硬件忙拍，硬件忙拍又包含有效 MAC 拍，三者不能相加。全空闲要求既无 grant 也无 busy。

| N=3，两个 Task 各需两台                                                             | B 的等待窗（DUT） | A 持有拍 | 物理忙拍 | 有效 MAC 拍 | 三台全空闲拍 |
| ----------------------------------------------------------------------------------- | ----------------- | -------- | -------- | ----------- | ------------ |
| [v2，末步 TN=16/12](../../out/coral_nexus/T034/quota-izi2oN/runs-2/wide/quota.json) | `[922,20138)`     | 3,564    | 1,514    | 187         | 15,652       |
| [R5，两链全宽](../../out/coral_nexus/T034/quota-izi2oN/runs-2/full/quota.json)      | `[922,19658)`     | 3,552    | 1,972    | 112         | 15,184       |

R5 中 A 的两条链分别在 5907、6705 持久存储，6705 整组释放。随后 64 条 `vfmax.vv` 在 6979–19012 退休，每次均验证 B 仍等待且三台 VME 全空闲。这里是退休见证，不是逐拍发射计数。A 的 W1 信用到 19658 才交还，B 的事务 2 因版本过期在 19668 完成回滚，事务 3 在 19673 扣账，21036 整组获授。两 Task 使用相同实例 0、1，但 phase generation 分别为 3 和 9。两份私有输出、flags 和每份输出前的 512 个 FP32 原始读出字均已独立校验。[Perfetto](../../out/coral_nexus/T034/quota-izi2oN/runs-2/full/derived/quota.perfetto.json) · [反汇编](../../out/coral_nexus/T034/quota-izi2oN/runs-2/full/derived/A.disasm.txt)。

[反证](../../out/coral_nexus/T034/quota-izi2oN/runs-2/full/challenges.json)覆盖部分授予、旧代串入、空闲伪报、额度错归和缺失 RVV 退休。N=2 超额、跨 owner 等待、重入组和 WAIT 早于未来 producer/END 均经真实封包和 Loader 拒绝。仲裁器按先到先服务，同拍新请求按槽号打破平局。固定目标 `vme_phase_select` 冷证明通过，允许半组的变异被拒；N=1–4 各 4096 拍、共 245760 个端口观测与独立队列模型一致。四态导入仍不能处理完整仲裁器的端口布局，时序证明 `BLOCKED`，不声明无界进展或性能达标。

[签收与复算](../../out/coral_nexus/T034/quota-izi2oN/receipt.json)：W1、contracts、W7 与 W3 定向集合按 ID 去重 2,497 项，W3 仅含准入、整组、路由和 R5 选择握手。另做 376 项有交集的调用方检查、20 份重新封印的非法包、5 个版本与凭据负例、56 项运行记录扰动、4 个 W1 和 31 个 RTL 变异。C022 四场景的 cycles、checks、信用和 trace 偏序摘要与基线一致，不据此证明未记录的逐 Tile PMU。隔离 validator 1,896 项适用通过（含容器补验 29 项），1 项不适用。所选文件钩子通过；全库仍有原有 mypy 4 处、clang-format 和 E741。

归档 `~/.local/share/coral-nexus/archives/T034/quota-izi2oN.tar.gz`，SHA-256 `7b04cca1ee48bbdd34604db71610b429390d0dc3e58af6911fd22e95a0fbd284`。在空目录解包后执行 `bash out/coral_nexus/T034/quota-izi2oN/archive.sh replay`。断网只读重算两次一致，17 个逐项缺件和重算外层摘要后虚增全空闲拍的假报告均被拒绝。

## AT-02b 同实例计算与读出

在仓库根的 `elenor-validator` 环境执行。用 N=2 目标重新生成双槽包，不能复用 T009 的 N=3 库或修改旧包配额。两个 Task 各持一台，使用不同输入和可区分的输出。

```bash
set -euo pipefail
H=hardware/coral_nexus
CN="$H/scripts/cn.sh"
C="$H/configs/cu_c2_n2.yaml"
mkdir -p out/coral_nexus/T013
E=$(mktemp -d out/coral_nexus/T013/at02b-XXXXXX)
"$CN" sources verify --out "$E/sources"
"$CN" build --config "$C" --out "$E/build"
sed 's/^target: cu_c2_n3$/target: cu_c2_n2/' \
  "$H/kernels/bindings/cu_pipeline3.yaml" > "$E/pipeline-n2.yaml"
"$CN" package --binding "$E/pipeline-n2.yaml" --config "$C" --out "$E/pipeline"
mkdir "$E/accepted"
M=hardware.coral_nexus.verification.checkers.test_cu_am_rotation
docker run --rm --network none --user "$(id -u):$(id -g)" -e HOME=/tmp \
  -v "$PWD:/repo:ro" -v "$PWD/$E/accepted:/out" -w /repo coral-nexus-builder:c002 bash -ec '
  python3 -m venv --system-site-packages /tmp/venv
  /tmp/venv/bin/pip install --no-index --find-links out/coral_nexus/cache/cosim_wheels xdsl
  /tmp/venv/bin/python -B -m "$1" --package "$2/pipeline" --library "$2/build/libcn_cosim.so" --out /out' \
  -- "$M" "$E"
python -B -m "$M" --package "$E/pipeline" --library "$E/build/libcn_cosim.so" \
  --out "$E/accepted" --replay
CN_W3_T008_OUT="$PWD/$E/banks" python -m pytest -n0 -q \
  "$H/verification/unit/w3/test_w3_cu_dual_am.py"
```

`accepted/{base,hold,skew,skew_hold}/rotation.json` 中，`summary.by_context` 列出物理实例、M∩D 拍号、最后返回与安全复用边界，`witnesses.tasks.*.pipeline.md_indexes` 给出原始行号。`hold` 和 `skew_hold` 必须确实压住不同实例；实际目标见 `witnesses.am_rotation.hold`。单 AM 串行与提前复用反例见 `banks/evidence/dual_am.json`。详见 [T013](guides/T013.md#at-02b-同实例计算与读出)。

## AT-06 RVV 有效吞吐

在仓库根的 `elenor-validator` 环境执行。本试验使用授权原版 RVV（`cu_c2_n2`，`rvv_service_variant: original`，`NUM_FALU=2`, `VLEN=128`），纯 RVV `rvv_frame` 包按 `cs1_c2.yaml` 打包，融合包按 `cu_c2_n2.yaml` 打包，全部在 `build_n2/libcn_cosim.so` 上独立冷启动采集，再由主机 `--replay` 在不加载 `.so` 的条件下离线复判。所有吞吐数据均为事实观测（`perf_verdict: facts_only`），不触发性能门或 E3。

```bash
set -euo pipefail
H=hardware/coral_nexus
CN="$H/scripts/cn.sh"
CS1="$H/configs/cs1_c2.yaml"
N2="$H/configs/cu_c2_n2.yaml"
M=hardware.coral_nexus.verification.checkers.test_rvv_at06
mkdir -p out/coral_nexus/T013
E=$(mktemp -d out/coral_nexus/T013/at06-XXXXXX)
"$CN" sources verify --out "$E/sources"
"$CN" build --config "$N2" --out "$E/build_n2"
for pkg in rvv_fadd_stream rvv_add rvv_add_tail packing packing_tail rvv_pow_tail; do
  "$CN" package --binding "$H/kernels/bindings/${pkg}.yaml" --config "$CS1" --out "$E/packages_pure/${pkg}"
done
for pkg in cu_rvv_overlap cu_rvv_overlap_short; do
  "$CN" package --binding "$H/kernels/bindings/${pkg}.yaml" --config "$N2" --out "$E/packages_fused/${pkg}"
done
mkdir -p "$E/accepted_pure" "$E/accepted_fused"
for mode in pure fused; do
  docker run --rm --network none --read-only --user "$(id -u):$(id -g)" \
    --tmpfs /tmp:rw,exec,size=1g \
    -v "$PWD:/repo:ro" -v "$PWD/$E/accepted_${mode}:/out" \
    -w /repo -e HOME=/tmp -e PYTHONPATH=/repo -e PYTHONDONTWRITEBYTECODE=1 \
    coral-nexus-builder:c002 bash -ec '
      python3 -m venv --system-site-packages /tmp/venv
      /tmp/venv/bin/pip install --no-index --no-cache-dir -q --find-links out/coral_nexus/cache/cosim_wheels xdsl
      exec /tmp/venv/bin/python -B -m "$1" --mode "$2" --packages "$3/packages_$2" \
        --library "$3/build_n2/libcn_cosim.so" --out /out' -- "$M" "$mode" "$E"
done
python -B -m "$M" --mode pure --packages "$E/packages_pure" --library "$E/build_n2/libcn_cosim.so" --out "$E/accepted_pure" --replay
python -B -m "$M" --mode fused --packages "$E/packages_fused" --library "$E/build_n2/libcn_cosim.so" --out "$E/accepted_fused" --replay
CN_W3_AT06_OUT="$PWD/$E/unit" python -m pytest -n0 -q "$H/verification/unit/w3/test_w3_rvv_at06.py"
```

核对 `accepted_pure/*/at06_pure.json`（`cn_at06_pure_report/v2`）的硬件 `rvv_falu_uop.jsonl` 逐 uop 实测运算元素、有效输出元素、连续服务窗（含空拍）与完整观测窗、双 FALU 同拍、`rvv_frame_store` 尾掩码字节使能与 C047/C049 位级输出，以及 `accepted_fused/*/at06_fused.json`（`cn_at06_fused_report/v2`）的严格同属主同拍 `FALU vfmax(C0) ∩ VME MAC(C1)` 和 `fused_drain_hold` 的 `drain_hold` 区间逐 uop 对端进展。W3 单元 bench（含双 Context 同时在途访存、`+AT06_SERIAL_MEM` 严格串行负例与 6 个 RTL 变异）结果见 `$E/unit/evidence/at06_unit.json`。详见 [T013](guides/T013.md#at-06-rvv-有效吞吐)。

## 离线复评与门审计

[T012](guides/T012.md) 的 B 段把复评和分级做成只读入口，不另建 runner。先按前几节取得已封印的运行，再写索引 `cn_cu_gates_inputs/v1`：每行引用一个运行目录的 `run_end.json`、场景副本和库，路径相对索引文件；`configuration` 取 `A`、`B`、`C`、`D`、`N2`、`N3`、`N4`、`terminal` 之一，`kind` 取 `cu_run`。旧 N=1 mover 的行用 `kind: legacy_run`、`configuration: A`，不带 `library`，它的 CU 指标恒为 `N/A`。

```bash
set -euo pipefail
E=<前面各节共用的证据目录>
sha() { sha256sum "$1" | cut -d' ' -f1; }
cat > "$E/index.json" <<JSON
{"schema": "cn_cu_gates_inputs/v1", "required": ["B", "N4"],
 "rows": [
  {"id": "fuse", "configuration": "B", "kind": "cu_run",
   "run": {"path": "runs/fuse", "sha256": "$(sha "$E/runs/fuse/run_end.json")"},
   "scenario": {"path": "scenarios/fuse.yaml", "sha256": "$(sha "$E/scenarios/fuse.yaml")"},
   "library": {"path": "build-n1/libcn_cosim.so", "sha256": "$(sha "$E/build-n1/libcn_cosim.so")"}}
 ]}
JSON
python3 hardware/coral_nexus/verification/cu_gates.py --index "$E/index.json" --out "$E/gate.json"
```

其余运行各加一行。退出码 0 为 PASS、1 为 FAIL、2 为 INCOMPLETE、3 为 input error。`gate.json` 的每行给出 `grade`、`levels` 和 `facts`：复评通过即 E0、E1，该配置所欠的结构见证成立才是 E2；E3 在登记阈值之前恒为 `NOT_EVALUATED`。`required` 里的配置缺行时整体为 INCOMPLETE；C 与 D 还要求至少一行出现三块流水的三交集共同拍。

## T013：批量入口与性能候选

新增场景的路由由 T005 接入 `cn_cu_onetile/v1`；各目标、包和库必须是同一个受控变体。T013 的批量入口 [cu_validation_cases.py](../../hardware/coral_nexus/scripts/lib/cu_validation_cases.py) 现在只展开冻结的功能行 [cu_functional.yaml](../../hardware/coral_nexus/verification/matrix/cu_functional.yaml)，负责产生相对路径、调用既有 dispatcher、保存完整日志；性能候选仍被登记挡住。不得借用历史 C043 的 verdict，或把仅有 A 的运行算作整组通过。

```bash
set -euo pipefail
H=hardware/coral_nexus
CU="$H/scripts/lib/cu_validation_cases.py"
M="$H/verification/matrix/cu_prereg.yaml"
mkdir -p out/coral_nexus/T013
E=$(mktemp -d out/coral_nexus/T013/attempt-XXXXXX)
conda run -n elenor-validator python "$CU" prepare --matrix "$M" --out "$E/plan"
conda run -n elenor-validator python "$CU" run --plan "$E/plan/matrix.json" --out "$E/runs"
conda run -n elenor-validator python "$CU" grade --plan "$E/plan/matrix.json" --runs "$E/runs" --out "$E/grade"
```

`prepare` 核对登记的输入摘要；当前 v1 只用于功能对照，`--require-performance` 退出 3 且不写计划。`run` 和 `grade` 从登记重新展开矩阵，不能删行、改 AT 归属或以自填的审批字段授权测量。若移到另一台机器，保留归档内相对目录结构及登记、场景、配置、binding 和已固定的依赖，使用归档里的入口复评。`runs/manifest.json` 保存每条 `cn build/package/cosim` 调用的参数与退出码；未执行的行不能补用旧文件。`grade` 只给功能行分级：CU 复评通过即 E0、E1，相应结构见证成立才是 E2。A 行不评 CU 指标，但要核对原始输出、退休流摘要和分账 flags。字段与判据见[证据合同](contracts/evidence.md)。

**覆盖限制**：原 18 行中的 `pair` 是 N=2 的 `1+1`，`quad` 是 N=4 的 `2+2`；N=3 同 Task 双链不是两个 Task 的 `2+1`。后者由[单独的 N3 门](#n3-双-context-21)验收。[AT-02a](#at-02a-配额与死锁反例)验证配额和等待进展，[AT-02b](#at-02b-同实例计算与读出)验证每台 VME 的双 AM 轮换，[AT-06](#at-06-rvv-有效吞吐)在授权原版 RVV 上提供纯 RVV 与融合有效吞吐事实观测，固定 N 四格消融与五项预登记负载的 `facts_only` 实测归档见 [workloads-ablation-9ka18K](../../out/coral_nexus/T013/workloads-ablation-9ka18K/receipt.json)（离线复判：`PYTHONPATH=. python -B out/coral_nexus/T013/workloads-ablation-9ka18K/verify.py`，待签批草案见 [W7_Perf_v2_and_T002_R5_Proposal.md](W7_Perf_v2_and_T002_R5_Proposal.md)），均不追改旧登记或批次。

| 检查点         | 最短能推翻结论的试验                                                        | 正确结果                                                                                   |
| -------------- | --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| 新入口可编程   | 同一正式加载链跑 matmul+ReLU 与非内置仿射程序；旧目标载新包                 | 两种最终 Y 逐位一致，无中间 C 往返 L2；错目标在执行前拒绝                                  |
| 实例池         | N=2 单 Task 超额、N=3 的 `2+1`、N=4 的 `2+2`，再移除第 4 路的返回           | 超额无部分持有；两种满载分别有物理工作证据；缺一路不能通过                                 |
| 单实例真实流水 | 三块连续运行，另压住旧 AM 的 drain，延迟下一组输入                          | 同一实例同拍收到 L/M/D；旧槽不提前重用。两个相邻两两重叠的 trace 不能过                    |
| 范围与取消     | 不相交的 next-load 提前提交；改为与旧未可见 store 同范围；cancel 后同槽新代 | 第一例真实搬运重叠；后两例不读旧 Y、不写新代，闭包无残留                                   |
| 收益           | 完整 A/B/C/D 及四格消融，记录短尾回退                                       | 有预登记、可比输入/资源、有效元素/有效 MAC、共同拍号和端到端输出时刻；无数值一致性则不排名 |

验收状态见[任务表](tasks.md)。每张卡的成功和失败原件放在 `out/coral_nexus/Tnnn/<fresh-attempt>/`，归档摘要、库和包身份及复跑路径写入收据；不得覆盖之前的 attempt，也不能把计划当作验证记录。

## 路线 A 断网离线复算与独立复评（A/B/C 无 D，`facts_only`）

路线 A 保持 W7 v1/v2 正式合同与 `E3 = NOT_EVALUATED` 不变，使用独立预登记 [cu_prereg_abc_facts_v1.yaml](../../hardware/coral_nexus/verification/matrix/cu_prereg_abc_facts_v1.yaml) 与只读复评器 [cu_abc_facts_grade.py](../../hardware/coral_nexus/verification/checkers/cu_abc_facts_grade.py)。从任意空目录解包归档并逐字节复算顶层收据：

```bash
set -euo pipefail
ARCHIVE="$HOME/.local/share/coral-nexus/archives/T013/abc-facts-a9d5ye.tar.gz"
sha256sum -c "$ARCHIVE.sha256"
T=$(mktemp -d /tmp/cn-route-a-replay.XXXXXX)
tar xzf "$ARCHIVE" -C "$T"
(cd "$T" && bash out/coral_nexus/T013/abc-facts-a9d5ye/archive.sh replay)
rm -rf -- "$T"
```

在当前工作区调用 v2.0.0 独立只读复评器（不打开仿真器；强制提供位于归档目录之外的 `--witness` 与 `--witness-sha256`，退出码 `0` PASS / `1` FAIL / `2` INCOMPLETE / `3` input_error；对历史归档 `abc-facts-a9d5ye` 输出 `provenance.mode = archived_recomputable_only`、`independent_sampling_proven = false`）：

```bash
conda run -n elenor-validator python -B \
  -m hardware.coral_nexus.verification.checkers.cu_abc_facts_grade \
  --index out/coral_nexus/T013/abc-facts-a9d5ye/index.json \
  --witness out/coral_nexus/T013/abc-recheck-v2/external/witness.json \
  --witness-sha256 437e168db5d7a0ca0bea86096a44f852f0750c0c938fae69199ee1c9207d1f31 \
  --out /tmp/route_a_v2_receipt_check.json \
  --root .
cmp out/coral_nexus/T013/abc-recheck-v2/receipt.json /tmp/route_a_v2_receipt_check.json
```

完整实测数据、瓶颈优先级排序与认识论边界见 [Architecture_Performance_Analysis_ABC_v1.md](Architecture_Performance_Analysis_ABC_v1.md)，历史归档与 v2.0.0 R1–R9 反例审计见 [T013 指南](guides/T013.md#路线-aabc-无-d完整功能与-facts_only-测量收口)。
