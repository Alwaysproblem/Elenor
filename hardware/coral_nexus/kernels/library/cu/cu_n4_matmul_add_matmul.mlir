builtin.module {
  tile.program @cu_n4_matmul_add_matmul(%task : !nest.task, %aa : !nest.l2_buffer<32x16xbf16>,
      %bb : !nest.l2_buffer<64x16xbf16>, %dd : !nest.l2_buffer<32x16xbf16>,
      %ww : !nest.l2_buffer<64x16xbf16>, %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 11264> {
    %av = tile.subview %aa offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %dv = tile.subview %dd offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %wv = tile.subview %ww offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.l2_view<64x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %b = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %d = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %w = tile.alloc shape = [64, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<64x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %c = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %t = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %tk = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %wide = tile.alloc shape = [16] dtype = "i32" alignment = 32 : !tile.l1_buffer<16xi32>
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    %ed = tile.load.async %dv into %d : !tile.event<"load_d">
    tile.await %ed
    %ew = tile.load.async %wv into %w : !tile.event<"load_w">
    tile.await %ew
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @cu_n4_matmul_add_matmul_ctx(%A : !nest.global_memref<32x16xbf16>,
      %B : !nest.global_memref<64x16xbf16>, %D : !nest.global_memref<32x16xbf16>,
      %W : !nest.global_memref<64x16xbf16>, %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 16384, requested_contexts_per_tile = 1> {
    %ga = nest.subview %A offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gd = nest.subview %D offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %gw = nest.subview %W offsets = [0, 0] sizes = [64, 16] strides = [1, 1]
      : !nest.global_view<64x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %d = nest.alloc slot = "d" role = "in" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %w = nest.alloc slot = "w" role = "in" shape = [64, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<64x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %pd = nest.dma.prefetch.async %gd into %d : !nest.event<"prefetch_d">
    %pw = nest.dma.prefetch.async %gw into %w : !nest.event<"prefetch_w">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @cu_n4_matmul_add_matmul l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %d, %w, %y) ins(%a, %b, %d, %w) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pa, %pb, %pd, %pw)
      : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    nest.release %d depends_on(%pd, %released)
    nest.release %w depends_on(%pw, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
