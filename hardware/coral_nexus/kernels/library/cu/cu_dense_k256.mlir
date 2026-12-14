builtin.module {
  tile.program @cu_dense_k256(%task : !nest.task, %aa : !nest.l2_buffer<256x16xbf16>,
      %bb : !nest.l2_buffer<512x16xbf16>, %yy : !nest.l2_buffer<32x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 28672> {
    %av = tile.subview %aa offsets = [0, 0] sizes = [256, 16] strides = [1, 1]
      : !nest.l2_view<256x16xbf16>
    %bv = tile.subview %bb offsets = [0, 0] sizes = [512, 16] strides = [1, 1]
      : !nest.l2_view<512x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.l2_view<32x16xbf16>
    %a = tile.alloc shape = [256, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<256x16xbf16>
    %b = tile.alloc shape = [512, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<512x16xbf16>
    %y = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %c = tile.alloc shape = [32, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<32x16xbf16>
    %wide = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>
    %zero = tile.alloc shape = [8] dtype = "i32" alignment = 32 : !tile.l1_buffer<8xi32>
    %ea = tile.load.async %av into %a : !tile.event<"load_a">
    tile.await %ea
    %eb = tile.load.async %bv into %b : !tile.event<"load_b">
    tile.await %eb
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @cu_dense(%A : !nest.global_memref<256x16xbf16>,
      %B : !nest.global_memref<512x16xbf16>, %Y : !nest.global_memref<32x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 32768, requested_contexts_per_tile = 1> {
    %ga = nest.subview %A offsets = [0, 0] sizes = [256, 16] strides = [1, 1]
      : !nest.global_view<256x16xbf16>
    %gb = nest.subview %B offsets = [0, 0] sizes = [512, 16] strides = [1, 1]
      : !nest.global_view<512x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [32, 16] strides = [1, 1]
      : !nest.global_view<32x16xbf16>
    %a = nest.alloc slot = "a" role = "in" shape = [256, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<256x16xbf16>
    %b = nest.alloc slot = "b" role = "in" shape = [512, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<512x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [32, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<32x16xbf16>
    %pa = nest.dma.prefetch.async %ga into %a : !nest.event<"prefetch_a">
    %pb = nest.dma.prefetch.async %gb into %b : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @cu_dense_k256 l1_mode = 0
      tasks(%tasks) globals() bindings(%a, %b, %y) ins(%a, %b) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pa, %pb) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %a depends_on(%pa, %released)
    nest.release %b depends_on(%pb, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
