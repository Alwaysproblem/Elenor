builtin.module {
  // The Tile ELF computes. This program owns HBM/L2 moves, operand lifetimes and phases.
  tile.program @recurrence_kv_tail(
    %task : !nest.task, %p_x : !nest.l2_buffer<8x5xbf16>, %p_b : !nest.l2_buffer<8x5xbf16>,
    %p_y : !nest.l2_buffer<8x5xbf16>)
            resource_contract = #tile.resources<allowed_profiles = [0],
        tile_l1_spm_bytes_per_context = 4096> {
    %v_x = tile.subview %p_x offsets = [0, 0] sizes = [8, 5] strides = [1, 1]
      : !nest.l2_view<8x5xbf16>
    %v_b = tile.subview %p_b offsets = [0, 0] sizes = [8, 5] strides = [1, 1]
      : !nest.l2_view<8x5xbf16>
    %v_y = tile.subview %p_y offsets = [0, 0] sizes = [8, 5] strides = [1, 1]
      : !nest.l2_view<8x5xbf16>
    %f_x = tile.alloc shape = [8, 5] dtype = "bf16" alignment = 32 : !tile.l1_buffer<8x5xbf16>
    %f_b = tile.alloc shape = [8, 5] dtype = "bf16" alignment = 32 : !tile.l1_buffer<8x5xbf16>
    %f_y = tile.alloc shape = [8, 5] dtype = "bf16" alignment = 32 : !tile.l1_buffer<8x5xbf16>
    %work = tile.alloc shape = [136] dtype = "i32" alignment = 32 : !tile.l1_buffer<136xi32>
    %e_x = tile.load.async %v_x into %f_x : !tile.event<"load_x">
    tile.await %e_x
    %e_b = tile.load.async %v_b into %f_b : !tile.event<"load_b">
    tile.await %e_b
    tile.signal input_released(%task)
    %e_y = tile.store.async %f_y into %v_y : !tile.event<"store_y">
    tile.await %e_y
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @recurrence_kv_tail_cs1(
    %X : !nest.global_memref<8x5xbf16>, %B : !nest.global_memref<8x5xbf16>,
    %Y : !nest.global_memref<8x5xbf16>)
    placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 1,
        l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %g_x = nest.subview %X offsets = [0, 0] sizes = [8, 5] strides = [1, 1]
      : !nest.global_view<8x5xbf16>
    %g_b = nest.subview %B offsets = [0, 0] sizes = [8, 5] strides = [1, 1]
      : !nest.global_view<8x5xbf16>
    %g_y = nest.subview %Y offsets = [0, 0] sizes = [8, 5] strides = [1, 1]
      : !nest.global_view<8x5xbf16>
    %s_x = nest.alloc slot = "x" role = "in" shape = [8, 5] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<8x5xbf16>
    %s_b = nest.alloc slot = "b" role = "in" shape = [8, 5] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<8x5xbf16>
    %s_y = nest.alloc slot = "y" role = "out" shape = [8, 5] dtype = "bf16" alignment = 256
      : !nest.l2_buffer<8x5xbf16>
    %pf_x = nest.dma.prefetch.async %g_x into %s_x : !nest.event<"prefetch_x">
    %pf_b = nest.dma.prefetch.async %g_b into %s_b : !nest.event<"prefetch_b">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @recurrence_kv_tail l1_mode = 0
      tasks(%tasks) globals()
      bindings(%s_x, %s_b, %s_y) ins(%s_x, %s_b) outs(%s_y) signal_policy {
        input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks>
      } depends_on(%pf_x, %pf_b)
        : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %s_x depends_on(%pf_x, %released)
    nest.release %s_b depends_on(%pf_b, %released)
    %stored = nest.dma.store.async %s_y into %g_y depends_on(%ready) : !nest.event<"stored">
    nest.release %s_y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
