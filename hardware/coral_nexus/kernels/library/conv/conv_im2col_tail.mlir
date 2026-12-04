builtin.module {
  // The validator models transfer, event and view lifetimes; the linked VME ELF owns the BF16
  // compute (FP32 accumulate, RNE narrow at drain). Globals carry the family's launch_binding
  // names verbatim (MAT_A/CNV_X/QK_Q/AV_P ...), and every view is the STORED physical shape the
  // kernel confirmed (k-major operands appear exactly as stored, never re-guessed).
  // Frame (a0-relative): in0 @ +0, in1 @ +1024, out @ +2048 (l1:0/l1:1/l1:2). Staging scratch is
  // declared with real tile.alloc views so the compiled Arena layout reserves its bytes; the leaf
  // addresses exactly those offsets, never a host-guessed map.
  tile.program @conv_im2col_tail(%task : !nest.task, %srcA : !nest.l2_buffer<3x5x5xbf16>, %srcB : !nest.l2_buffer<12x3x3x3xbf16>, %dstC : !nest.l2_buffer<12x3x3xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0], tile_l1_spm_bytes_per_context = 5120> {
    %fromA = tile.subview %srcA offsets = [0, 0, 0] sizes = [3, 5, 5] strides = [1, 1, 1] : !nest.l2_view<3x5x5xbf16>
    %fromB = tile.subview %srcB offsets = [0, 0, 0, 0] sizes = [12, 3, 3, 3] strides = [1, 1, 1, 1] : !nest.l2_view<12x3x3x3xbf16>
    %toC = tile.subview %dstC offsets = [0, 0, 0] sizes = [12, 3, 3] strides = [1, 1, 1] : !nest.l2_view<12x3x3xbf16>
    %a = tile.alloc shape = [3, 5, 5] dtype = "bf16" alignment = 32 : !tile.l1_buffer<3x5x5xbf16>
    %b = tile.alloc shape = [12, 3, 3, 3] dtype = "bf16" alignment = 32 : !tile.l1_buffer<12x3x3x3xbf16>
    %c = tile.alloc shape = [12, 3, 3] dtype = "bf16" alignment = 32 : !tile.l1_buffer<12x3x3xbf16>
    %wt = tile.alloc shape = [27, 12] dtype = "bf16" alignment = 32 : !tile.l1_buffer<27x12xbf16>
    %p = tile.alloc shape = [27, 9] dtype = "bf16" alignment = 32 : !tile.l1_buffer<27x9xbf16>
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
  nest.context @conv_tail_cs1(%CNV_X : !nest.global_memref<3x5x5xbf16>, %CNV_W : !nest.global_memref<12x3x3x3xbf16>, %CNV_Y : !nest.global_memref<12x3x3xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 1,
        l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %qa = nest.subview %CNV_X offsets = [0, 0, 0] sizes = [3, 5, 5] strides = [1, 1, 1] : !nest.global_view<3x5x5xbf16>
    %qb = nest.subview %CNV_W offsets = [0, 0, 0, 0] sizes = [12, 3, 3, 3] strides = [1, 1, 1, 1] : !nest.global_view<12x3x3x3xbf16>
    %qc = nest.subview %CNV_Y offsets = [0, 0, 0] sizes = [12, 3, 3] strides = [1, 1, 1] : !nest.global_view<12x3x3xbf16>
    %sa = nest.alloc slot = "a" role = "in" shape = [3, 5, 5] dtype = "bf16" alignment = 256 : !nest.l2_buffer<3x5x5xbf16>
    %sb = nest.alloc slot = "b" role = "in" shape = [12, 3, 3, 3] dtype = "bf16" alignment = 256 : !nest.l2_buffer<12x3x3x3xbf16>
    %sc = nest.alloc slot = "c" role = "out" shape = [12, 3, 3] dtype = "bf16" alignment = 256 : !nest.l2_buffer<12x3x3xbf16>
    %pa = nest.dma.prefetch.async %qa into %sa : !nest.event<"prefetch">
    %pb = nest.dma.prefetch.async %qb into %sb : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @conv_im2col_tail l1_mode = 0 tasks(%tasks) globals()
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
