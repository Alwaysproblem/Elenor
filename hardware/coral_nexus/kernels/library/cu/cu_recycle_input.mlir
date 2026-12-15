builtin.module {
  tile.program @cu_recycle_input(%task : !nest.task, %xx : !nest.l2_buffer<2x16xbf16>,
      %yy : !nest.l2_buffer<2x16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 2048> {
    %xv = tile.subview %xx offsets = [0, 0] sizes = [2, 16] strides = [1, 1]
      : !nest.l2_view<2x16xbf16>
    %yv = tile.subview %yy offsets = [0, 0] sizes = [2, 16] strides = [1, 1]
      : !nest.l2_view<2x16xbf16>
    %x = tile.alloc shape = [2, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2x16xbf16>
    %y = tile.alloc shape = [2, 16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<2x16xbf16>
    %ex = tile.load.async %xv into %x : !tile.event<"load_x">
    tile.await %ex
    // The linked program reuses the first row of %x without a third allocation.
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal input_released(%task)
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @recycle_input(%X : !nest.global_memref<2x16xbf16>,
      %Y : !nest.global_memref<2x16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0],
        logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %gx = nest.subview %X offsets = [0, 0] sizes = [2, 16] strides = [1, 1]
      : !nest.global_view<2x16xbf16>
    %gy = nest.subview %Y offsets = [0, 0] sizes = [2, 16] strides = [1, 1]
      : !nest.global_view<2x16xbf16>
    %x = nest.alloc slot = "x" role = "in" shape = [2, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<2x16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [2, 16] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<2x16xbf16>
    %px = nest.dma.prefetch.async %gx into %x : !nest.event<"prefetch_x">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @cu_recycle_input l1_mode = 0
      tasks(%tasks) globals() bindings(%x, %y) ins(%x) outs(%y)
      signal_policy { input_released = #nest.aggregate<all_tasks>,
        output_ready = #nest.aggregate<all_tasks> }
      depends_on(%px) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %x depends_on(%px, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
