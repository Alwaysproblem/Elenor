// C041 nativescalar same-Context sequential relaunch group (W2-05; T-07 / T-08; C041 prerequisite
// "mfe_top binding table has no per-Task release", G2_scalar.md#c041).
//
// Two Tasks of the sealed K-SCALAR-ADD7 control plane run BACK TO BACK on ONE Tile (placement = 1,
// `--rtl-tile-mask 0x1`) in the SAME tile-local UCE Context (`context = 0`): role 0 launches the
// first fixed-linked image on X -> Y and must retire completely before role 1 becomes eligible
// (`depends_on(%done)`), then role 1 launches the second image on its own X1 -> Y1. The second
// launch is the C041 relaunch: the Context slot is reused, the Tile's ctx_generation for that slot
// advances (0 -> 1), op_seq restarts at 0, the fetch epoch advances, and the first Task's launch
// binding must have been released by its RETIRE or the second LS_BIND stalls forever.
//
// The two images have different text bases (A: 0x0, B: 0x1000), so any late response of the first
// Task's fetch epoch that the second Task accepted would retire at a pc below 0x1000 and differ
// from the oracle stream. That is an observation opportunity, not a proof of old-epoch rejection:
// nothing here injects a stale response.
//
// `context = 0` is the only pin legal on BOTH targets (cs1_c1 has context_count 1), so this one
// module serves nativescalar_c1 and nativescalar_c2. R stays 1: the Context slot is reused, never
// shared. The tile.program body is the sealed kernel's control plane verbatim. Scenario CONTRACT,
// not evidence.
builtin.module {
  tile.program @scalar_ctl_v1(%task : !nest.task, %src : !nest.l2_buffer<8xi32>, %dst : !nest.l2_buffer<8xi32>)
      resource_contract = #tile.resources<allowed_profiles = [0], tile_l1_spm_bytes_per_context = 2048> {
    %from = tile.subview %src offsets = [0] sizes = [8] strides = [1] : !nest.l2_view<8xi32>
    %to = tile.subview %dst offsets = [0] sizes = [8] strides = [1] : !nest.l2_view<8xi32>
    %input = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>
    %output = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>
    %in = tile.load.async %from into %input : !tile.event<"load">
    tile.await %in
    %out = tile.store.async %output into %to : !tile.event<"store">
    tile.await %out
    tile.signal input_released(%task)
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @nativescalar_relaunch(%X : !nest.global_memref<8xi32>, %Y : !nest.global_memref<8xi32>,
      %X1 : !nest.global_memref<8xi32>, %Y1 : !nest.global_memref<8xi32>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 2,
        l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {
    %x = nest.subview %X offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %y = nest.subview %Y offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %x1 = nest.subview %X1 offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %y1 = nest.subview %Y1 offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %src = nest.alloc slot = "input" role = "in" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %dst = nest.alloc slot = "output" role = "out" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %src1 = nest.alloc slot = "input1" role = "in" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %dst1 = nest.alloc slot = "output1" role = "out" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %prefetch = nest.dma.prefetch.async %x into %src : !nest.event<"prefetch">
    %prefetch1 = nest.dma.prefetch.async %x1 into %src1 : !nest.event<"prefetch1">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @scalar_ctl_v1 l1_mode = 0 context = 0
      tasks(%tasks) globals() bindings(%src, %dst) ins(%src) outs(%dst) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%prefetch) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    // role 1 (the relaunch) waits for role 0's grid completion, then takes the SAME Context slot
    %done1, %released1, %ready1 = nest.dispatch.tasks.async @scalar_ctl_v1 l1_mode = 0 context = 0
      tasks(%tasks) globals() bindings(%src1, %dst1) ins(%src1) outs(%dst1) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%prefetch1, %done) : (!nest.event<"done1">, !nest.event<"released1">, !nest.event<"ready1">)
    nest.release %src depends_on(%prefetch, %released)
    %stored = nest.dma.store.async %dst into %y depends_on(%ready) : !nest.event<"stored">
    nest.release %dst depends_on(%stored)
    nest.release %src1 depends_on(%prefetch1, %released1)
    %stored1 = nest.dma.store.async %dst1 into %y1 depends_on(%ready1) : !nest.event<"stored1">
    nest.release %dst1 depends_on(%stored1)
    nest.await %stored, %stored1, %done, %done1
    nest.return
  }
}
