builtin.module {
  tile.program @cu_affine_frame(%task : !nest.task, %xx : !nest.l2_buffer<16xbf16>, %yy : !nest.l2_buffer<16xbf16>)
      resource_contract = #tile.resources<allowed_profiles = [0], tile_l1_spm_bytes_per_context = 3072> {
    %xv = tile.subview %xx offsets = [0] sizes = [16] strides = [1] : !nest.l2_view<16xbf16>
    %yv = tile.subview %yy offsets = [0] sizes = [16] strides = [1] : !nest.l2_view<16xbf16>
    %x = tile.alloc shape = [16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<16xbf16>
    %y = tile.alloc shape = [16] dtype = "bf16" alignment = 32 : !tile.l1_buffer<16xbf16>
    %work = tile.alloc shape = [24] dtype = "i32" alignment = 32 : !tile.l1_buffer<24xi32>
    %ex = tile.load.async %xv into %x : !tile.event<"load_x">
    tile.await %ex
    tile.signal input_released(%task)
    %ey = tile.store.async %y into %yv : !tile.event<"store_y">
    tile.await %ey
    tile.signal output_ready(%task)
    tile.return
  }
  nest.context @cu_affine(%X : !nest.global_memref<16xbf16>, %Y : !nest.global_memref<16xbf16>) placement = 1
      resource_contract = #nest.context_resources<l2_mode = 0, allowed_profiles = [0], logical_tasks = 1, l2_spm_bytes = 8192, requested_contexts_per_tile = 1> {
    %gx = nest.subview %X offsets = [0] sizes = [16] strides = [1] : !nest.global_view<16xbf16>
    %gy = nest.subview %Y offsets = [0] sizes = [16] strides = [1] : !nest.global_view<16xbf16>
    %x = nest.alloc slot = "x" role = "in" shape = [16] dtype = "bf16" alignment = 256 : !nest.l2_buffer<16xbf16>
    %y = nest.alloc slot = "y" role = "out" shape = [16] dtype = "bf16" alignment = 256 : !nest.l2_buffer<16xbf16>
    %pf = nest.dma.prefetch.async %gx into %x : !nest.event<"prefetch_x">
    %tasks = nest.task.range from = 0 to = 1 : !nest.task_range
    %done, %released, %ready = nest.dispatch.tasks.async @cu_affine_frame l1_mode = 0 tasks(%tasks) globals()
      bindings(%x, %y) ins(%x) outs(%y) signal_policy { input_released = #nest.aggregate<all_tasks>, output_ready = #nest.aggregate<all_tasks> }
      depends_on(%pf) : (!nest.event<"done">, !nest.event<"released">, !nest.event<"ready">)
    nest.release %x depends_on(%pf, %released)
    %stored = nest.dma.store.async %y into %gy depends_on(%ready) : !nest.event<"stored">
    nest.release %y depends_on(%stored)
    nest.await %stored, %done
    nest.return
  }
}
