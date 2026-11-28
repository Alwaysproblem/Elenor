// C041 nativescalar_c2 shared read-only input group (W2-05; T-30 / per-owner binding isolation).
//
// Two Tasks of the sealed K-SCALAR-ADD7 control plane run on ONE Tile (placement = 1,
// `--rtl-tile-mask 0x1`) in two explicitly pinned tile-local UCE Contexts and read ONE L2 view: both
// dispatches bind the same read-only `%src` (from the C038 release binding X, 0x100000). Only the
// outputs are private (`%dst` -> Y at 0x200000, `%dst1` -> Y1 at 0x500000). The scenario launches the
// same fixed-linked image (A) for both owners, so text and input are shared and every writable region
// is disjoint; a binding that is re-resolved per owner, or an input pin dropped when the first Task
// signals input_released, shows up as a wrong or unmaterialized private output.
//
// `%src` is released only after BOTH Tasks signalled input_released and both prefetches completed:
// the all_tasks aggregate of one dispatch never frees the other owner's read.
//
// The tile.program body is the sealed kernel's control plane verbatim
// (kernels/library/scalar_ctl_v1.mlir). This file is a scenario CONTRACT, not evidence.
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
  nest.context @nativescalar_c2_shared_input(%X : !nest.global_memref<8xi32>, %Y : !nest.global_memref<8xi32>,
      %Y1 : !nest.global_memref<8xi32>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 2,
        l2_spm_bytes = 12288, requested_contexts_per_tile = 2> {
    %x = nest.subview %X offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %y = nest.subview %Y offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %y1 = nest.subview %Y1 offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    // ONE read-only input, TWO private outputs
    %src = nest.alloc slot = "input" role = "in" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %dst = nest.alloc slot = "output" role = "out" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %dst1 = nest.alloc slot = "output1" role = "out" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %prefetch = nest.dma.prefetch.async %x into %src : !nest.event<"prefetch">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @scalar_ctl_v1 l1_mode = 0 context = 0
      tasks(%tasks) globals() bindings(%src, %dst) ins(%src) outs(%dst) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%prefetch) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    %done1, %released1, %ready1 = nest.dispatch.tasks.async @scalar_ctl_v1 l1_mode = 0 context = 1
      tasks(%tasks) globals() bindings(%src, %dst1) ins(%src) outs(%dst1) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%prefetch) : (!nest.event<"done1">, !nest.event<"released1">, !nest.event<"ready1">)
    // the shared read view outlives both owners' input_released
    nest.release %src depends_on(%prefetch, %released, %released1)
    %stored = nest.dma.store.async %dst into %y depends_on(%ready) : !nest.event<"stored">
    nest.release %dst depends_on(%stored)
    %stored1 = nest.dma.store.async %dst1 into %y1 depends_on(%ready1) : !nest.event<"stored1">
    nest.release %dst1 depends_on(%stored1)
    nest.await %stored, %stored1, %done, %done1
    nest.return
  }
}
