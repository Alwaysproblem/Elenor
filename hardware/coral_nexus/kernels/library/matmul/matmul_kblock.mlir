builtin.module {
  // The validator models transfer, event and view lifetimes; the linked VME ELF owns the BF16
  // compute (FP32 accumulate, RNE narrow at drain). Globals carry the family's launch_binding
  // names verbatim (MAT_A/CNV_X/QK_Q/AV_P ...), and every view is the STORED physical shape the
  // kernel confirmed (k-major operands appear exactly as stored, never re-guessed).
  // Frame (a0-relative): in0 @ +0, in1 @ +1024, out @ +2048 (l1:0/l1:1/l1:2). Staging scratch is
  // declared with real tile.alloc views so the compiled Arena layout reserves its bytes; the leaf
  // addresses exactly those offsets, never a host-guessed map. This family stages no scratch,
  // so the reservation is exactly the three operand stripes.
  tile.program @matmul_kblock(%task : !nest.task, %srcA : !nest.l2_buffer<32x16xbf16>, %srcB : !nest.l2_buffer<32x16xbf16>, %dstC : !nest.l2_buffer<16x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0], tile_l1_spm_bytes_per_context = 3072> {
    %fromA = tile.subview %srcA offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %fromB = tile.subview %srcB offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.l2_view<32x16xbf16>
    %toC = tile.subview %dstC offsets = [0, 0] sizes = [16, 16] strides = [1, 1] : !nest.l2_view<16x16xbf16>
    %a = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %b = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %c = tile.alloc shape = [16, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<16x16xbf16>
    %ea = tile.load.async %fromA into %a : !tile.event<"load">
    tile.await %ea
    %eb = tile.load.async %fromB into %b : !tile.event<"load_b">
    tile.await %eb
    %ec = tile.store.async %c into %toC : !tile.event<"store">
    tile.await %ec
    tile.signal input_released(%task)
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @matmul_cs1(%MAT_A : !nest.global_memref<32x16xbf16>, %MAT_B : !nest.global_memref<32x16xbf16>, %MAT_C : !nest.global_memref<16x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 1,
        l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %qa = nest.subview %MAT_A offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %qb = nest.subview %MAT_B offsets = [0, 0] sizes = [32, 16] strides = [1, 1] : !nest.global_view<32x16xbf16>
    %qc = nest.subview %MAT_C offsets = [0, 0] sizes = [16, 16] strides = [1, 1] : !nest.global_view<16x16xbf16>
    %sa = nest.alloc slot = "a" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256 : !nest.l2_buffer<32x16xbf16>
    %sb = nest.alloc slot = "b" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256 : !nest.l2_buffer<32x16xbf16>
    %sc = nest.alloc slot = "c" role = "out" shape = [16, 16] dtype = "bf16" alignment = 256 : !nest.l2_buffer<16x16xbf16>
    %pa = nest.dma.prefetch.async %qa into %sa : !nest.event<"prefetch">
    %pb = nest.dma.prefetch.async %qb into %sb : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @matmul_kblock l1_mode = 0 tasks(%tasks) globals()
      bindings(%sa, %sb, %sc) ins(%sa, %sb) outs(%sc) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %sa depends_on(%pa, %released)
    nest.release %sb depends_on(%pb, %released)
    %stored = nest.dma.store.async %sc into %qc depends_on(%ready) : !nest.event<"stored">
    nest.release %sc depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
