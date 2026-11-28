// C041 nativescalar_c2 dual-Context group (W2-05; T-02 / T-09 / T-30).
//
// Two Tasks of the sealed K-SCALAR-ADD7 control plane (program_id 1 / 2, version 1) run on ONE Tile
// (placement = 1, `--rtl-tile-mask 0x1`) in two explicitly pinned tile-local UCE Contexts. Each
// dispatch owns private L2 buffers: Context 0 reads X and writes Y (the C038 release bindings,
// 0x100000 / 0x200000), Context 1 reads X1 and writes Y1 (0x400000 / 0x500000, declared by the
// scenario owners, never by the release: the sealed packages' compiled control plane names exactly X
// and Y). Nothing is shared, so distinct payloads expose any register-file, Frame or L2 aliasing in
// the output bytes and in the per-record rd data of the native retire stream.
//
// The tile.program body is the sealed kernel's control plane verbatim
// (kernels/library/scalar_ctl_v1.mlir), so role 0 compiles to the sealed launch descriptors
// (input at Frame +0, output at Frame +1024, 32 bytes each) and role 1 differs only in its actuals.
// Which fixed-linked image each Context launches (A and B, or B for both) is scenario data.
//
// This file is a scenario CONTRACT, not evidence: PASS exists only as a sealed cosim run.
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
  nest.context @nativescalar_c2_dual(%X : !nest.global_memref<8xi32>, %Y : !nest.global_memref<8xi32>,
      %X1 : !nest.global_memref<8xi32>, %Y1 : !nest.global_memref<8xi32>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 2,
        l2_spm_bytes = 16384, requested_contexts_per_tile = 2> {
    %x = nest.subview %X offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %y = nest.subview %Y offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %x1 = nest.subview %X1 offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    %y1 = nest.subview %Y1 offsets = [0] sizes = [8] strides = [1] : !nest.global_view<8xi32>
    // role 0 keeps the sealed slot names, so its launch descriptors equal the sealed table verbatim
    %src = nest.alloc slot = "input" role = "in" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %dst = nest.alloc slot = "output" role = "out" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    // role 1: private buffers; never the same L2 view as role 0
    %src1 = nest.alloc slot = "input1" role = "in" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %dst1 = nest.alloc slot = "output1" role = "out" shape = [8] dtype = "i32" alignment = 256 : !nest.l2_buffer<8xi32>
    %prefetch = nest.dma.prefetch.async %x into %src : !nest.event<"prefetch">
    %prefetch1 = nest.dma.prefetch.async %x1 into %src1 : !nest.event<"prefetch1">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @scalar_ctl_v1 l1_mode = 0 context = 0
      tasks(%tasks) globals() bindings(%src, %dst) ins(%src) outs(%dst) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%prefetch) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    // no dependency on the first dispatch: both Tasks are eligible from the same launch
    %done1, %released1, %ready1 = nest.dispatch.tasks.async @scalar_ctl_v1 l1_mode = 0 context = 1
      tasks(%tasks) globals() bindings(%src1, %dst1) ins(%src1) outs(%dst1) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%prefetch1) : (!nest.event<"done1">, !nest.event<"released1">, !nest.event<"ready1">)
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
