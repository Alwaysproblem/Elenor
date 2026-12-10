# 验证手册：现在能跑什么，CU 实现后如何签收

以下命令从仓库根运行。第一部分是**已有**的 N=1 oneTile 基线；第二部分是**实施任务必须交出的运行接口**，当前运行不会得到 CU PASS。首次环境准备见[维护手册](../../hardware/coral_nexus/MAINTENANCE.md)。需要锁定 builder、对应离线 Bazel/toolchain/wheel seed、主机 conda `elenor-validator`、仓库内空间；无 seed 时先按手册恢复，不换未固定依赖。输入 scenario、config、库必须在仓库内；每次证据输出使用新目录。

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

## 实现交付后：同一条生产链验证候选

新增场景的路由由 T005 接入 `cn_cu_onetile/v1`；未来的各目标/包/库必须是同一个受控变体。T013 提供下列薄运行脚本，负责从仓库已签的矩阵产生合法相对路径、调用既有 dispatcher、保存完整日志。**不是现在已有的 cn 子命令**；不得借用历史 C043 的 verdict，或把仅有 A 的运行算作整组通过。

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

`prepare` 拒绝未登记阈值或过期能力；`run` 给每个用例各自的 `cn package --binding … --config …`、`cn build --config …` 和 `cn cosim --scenario … --backend rtl --rtl-tile-mask 0x1 --config … --library …` 完整 argv 和输入摘要；这些 argv 才是该 run 的单例复跑命令。`grade` 拒绝混 attempt、错身份、时间窗缺口、数据污染、未达登记门槛；应分别输出“无可判证据”和“确实未达标”，不能都折叠为 PASS。字段/版本以[证据合同](contracts/evidence.md)为准。

| 检查点         | 最短能推翻结论的试验                                                        | 正确结果                                                                                   |
| -------------- | --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| 新入口可编程   | 同一正式加载链跑 matmul+ReLU 与非内置仿射程序；旧目标载新包                 | 两种最终 Y 逐位一致，无中间 C 往返 L2；错目标在执行前拒绝                                  |
| 实例池         | N=2 同 Task 申请二，N=3 同 Task 申请二，N=2 双 Task 各申请一                | 第一例拒绝且无部分持有；后两例各有对应实际计算重叠，不混 owner                             |
| 单实例真实流水 | 三块连续运行，另压住旧 AM 的 drain，延迟下一组输入                          | 同一实例同拍收到 L/M/D；旧槽不提前重用。两个相邻两两重叠的 trace 不能过                    |
| 范围与取消     | 不相交的 next-load 提前提交；改为与旧未可见 store 同范围；cancel 后同槽新代 | 第一例真实搬运重叠；后两例不读旧 Y、不写新代，闭包无残留                                   |
| 收益           | 完整 A/B/C/D 及四格消融，记录短尾回退                                       | 有预登记、可比输入/资源、有效元素/有效 MAC、共同拍号和端到端输出时刻；无数值一致性则不排名 |

本轮仅交付设计，未运行上述构建或仿真。实施时将每张卡的成功和失败原件放在 `out/coral_nexus/Tnnn/<fresh-attempt>/`，把归档摘要、库和包身份及复跑路径写入可版本化收据；不得覆盖之前的 attempt，也不能把计划当作验证记录。
