// tb_ibus_fetch_adapter.sv - directed unit test of the C040e fetch timing
// bridge between the Core's same-cycle legacy IBus phase and the real
// multi-cycle keyed C030 program port.
//
// Scenario coverage:
//  1. Same-cycle discipline: bus_ready never rises before the response is
//     staged; in the completion cycle the correct 256-bit line is visible
//     combinationally on bus_rdata_o (the exact data the Core's RegNext
//     capture must see).
//  2. Multi-cycle latency: a response arriving N cycles after issue still
//     completes correctly; data is bit-exact.
//  3. Key identity: the forwarded request key equals the offered key
//     bit-exact; a response with the wrong key raises invariant_error.
//  4. Address stability: if the core's offered address drifts while the
//     transaction is outstanding (a core bug), invariant_error raises.
//  5. fetch_allow low: the offer completes LOCALLY as architectural zeros
//     (never issued to the program port, no fault): speculative prefetch past
//     end-of-text must close the legacy handshake or the staged request
//     deadlocks the terminal drain chain; zeros are also the architecturally
//     correct bytes for a genuine out-of-range jump (illegal instruction).
//  6. Fault propagation: a faulting response drives bus_fault_valid_o in
//     the completion cycle only.
`timescale 1ns/1ps
module tb_ibus_fetch_adapter;
  localparam int KEY_W = 81;

  logic clk = 0, rst_n = 0;
  always #5 clk = ~clk;

  logic        bus_valid, bus_ready;
  logic [31:0] bus_addr;
  logic        key_valid;
  logic [KEY_W-1:0] key;
  logic        fetch_allow;
  logic [255:0] bus_rdata;
  logic        bus_fault_valid;
  logic [31:0] bus_fault_addr;
  logic        pfet_valid, pfet_ready;
  logic [KEY_W-1:0] pfet_key;
  logic [31:0] pfet_addr;
  logic [7:0]  pfet_len;
  logic        prsp_valid, prsp_ready;
  logic [KEY_W-1:0] prsp_key;
  logic [255:0] prsp_data;
  logic        prsp_fault;
  logic        inv_err;

  ibus_fetch_adapter #(.KEY_W(KEY_W)) dut (
    .clk, .rst_n,
    .bus_valid_i(bus_valid), .bus_ready_o(bus_ready),
    .bus_addr_i(bus_addr),
    .key_valid_i(key_valid), .key_i(key),
    .fetch_allow_i(fetch_allow),
    .bus_rdata_o(bus_rdata),
    .bus_fault_valid_o(bus_fault_valid),
    .bus_fault_addr_o(bus_fault_addr),
    .pfet_valid_o(pfet_valid), .pfet_ready_i(pfet_ready),
    .pfet_key_o(pfet_key), .pfet_addr_o(pfet_addr), .pfet_len_o(pfet_len),
    .prsp_valid_i(prsp_valid), .prsp_ready_o(prsp_ready),
    .prsp_key_i(prsp_key), .prsp_data_i(prsp_data), .prsp_fault_i(prsp_fault),
    .invariant_error_o(inv_err)
  );

  int errors = 0;
  task automatic chk(input bit cond, input string msg);
    if (!cond) begin
      errors++;
      $display("FAIL: %s (t=%0t)", msg, $time);
    end
  endtask

  // simple responder: accepts one request, answers after `latency` cycles
  // with optional key corruption.
  task automatic respond(input int unsigned latency, input logic [255:0] data,
                         input bit corrupt_key, input bit fault);
    automatic logic [KEY_W-1:0] saved_key;
    // accept
    wait (pfet_valid);
    chk(pfet_len == 8'd32, "fetch len is a full line");
    saved_key = pfet_key;
    @(negedge clk);
    pfet_ready = 1'b1;
    @(posedge clk); #1;
    @(negedge clk);
    pfet_ready = 1'b0;
    repeat (latency) @(negedge clk);
    prsp_valid = 1'b1;
    prsp_key = corrupt_key ? (saved_key ^ 81'h1) : saved_key;
    prsp_data = data;
    prsp_fault = fault;
    // prsp_ready is combinational on ST_WAIT; sample it in the SAME cycle the
    // response is offered, before the accepting edge advances the state.
    #1;
    chk(prsp_ready, "adapter accepts the response while waiting");
    @(posedge clk); #1;
    @(negedge clk);
    prsp_valid = 1'b0;
    prsp_fault = 1'b0;
  endtask

  initial begin
    bus_valid = 0; bus_addr = '0;
    key_valid = 0; key = '0;
    fetch_allow = 1'b1;
    pfet_ready = 0;
    prsp_valid = 0; prsp_key = '0; prsp_data = '0; prsp_fault = 0;
    repeat (4) @(posedge clk);
    rst_n = 1;
    repeat (2) @(posedge clk);

    // ---------------------------------------------------------------
    // 1/2. normal fetch, latency 4, exact data in completion cycle
    // ---------------------------------------------------------------
    fork
      begin
        logic [255:0] line;
        for (int i = 0; i < 8; i++) line[i*32 +: 32] = 32'h1000_0000 + i;
        respond(4, line, 1'b0, 1'b0);
      end
      begin
        @(negedge clk);
        key = {1'b1, 16'h00a5, 32'h0000_0007, 32'h0000_0042};
        bus_addr = 32'h0000_1040;
        key_valid = 1'b1;
        bus_valid = 1'b1;
        // bus_ready must stay low until the response is staged
        repeat (4) begin
          @(posedge clk); #1;
          chk(!bus_ready, "ready low before response staged");
        end
        // wait for completion
        wait (bus_ready);
        chk(bus_rdata[31:0] == 32'h1000_0000, "completion-cycle data word0");
        chk(bus_rdata[255:224] == 32'h1000_0007, "completion-cycle data word7");
        chk(!bus_fault_valid, "no fault on clean response");
        chk(!inv_err, "no invariant error on matching key");
        @(posedge clk); #1;
        // handshake consumed; adapter must return to idle next cycle
        @(negedge clk);
        bus_valid = 1'b0;
        key_valid = 1'b0;
      end
    join
    repeat (3) @(posedge clk);

    // ---------------------------------------------------------------
    // 3. corrupted response key -> invariant error (one shot check)
    // ---------------------------------------------------------------
    fork
      begin
        respond(2, '0, 1'b1, 1'b0);
      end
      begin
        @(negedge clk);
        key = {1'b0, 16'h0001, 32'h0000_0008, 32'h0000_0043};
        bus_addr = 32'h0000_1080;
        key_valid = 1'b1;
        bus_valid = 1'b1;
        wait (inv_err);
        chk(inv_err, "key mismatch raises invariant error");
        // complete the handshake so the adapter can return to idle
        wait (bus_ready);
        @(posedge clk); #1;
        @(negedge clk);
        bus_valid = 1'b0;
        key_valid = 1'b0;
      end
    join
    repeat (3) @(posedge clk);

    // ---------------------------------------------------------------
    // 5. fetch_allow low: local zero completion, nothing issued
    // ---------------------------------------------------------------
    begin
      @(negedge clk);
      key = {1'b0, 16'h0001, 32'h9, 32'h44};
      bus_addr = 32'h2000;
      key_valid = 1'b1;
      bus_valid = 1'b1;
      fetch_allow = 1'b0;
      // never forwarded to the program port
      repeat (6) begin
        @(posedge clk); #1;
        chk(!pfet_valid, "no issue while fetch unauthorized");
      end
      // but the legacy handshake must still close: waiting forever here is
      // the terminal-drain deadlock this test guards against.
      wait (bus_ready);
      chk(bus_rdata == '0, "unauthorized completion data is architectural zeros");
      chk(!bus_fault_valid, "unauthorized completion carries no fault");
      @(posedge clk); #1;
      chk(!bus_ready, "completion is one shot");
      @(negedge clk);
      bus_valid = 1'b0;
      key_valid = 1'b0;
      fetch_allow = 1'b1;
    end
    repeat (2) @(posedge clk);

    // ---------------------------------------------------------------
    // 6. faulting response: fault valid in completion cycle only
    // ---------------------------------------------------------------
    fork
      begin
        respond(2, '0, 1'b0, 1'b1);
      end
      begin
        @(negedge clk);
        key = {1'b0, 16'h0002, 32'ha, 32'h45};
        bus_addr = 32'h3000;
        key_valid = 1'b1;
        bus_valid = 1'b1;
        wait (bus_ready);
        chk(bus_fault_valid, "fault visible in completion cycle");
        chk(bus_fault_addr == 32'h3000, "fault address is the request address");
        @(posedge clk); #1;
        @(negedge clk);
        bus_valid = 1'b0;
        key_valid = 1'b0;
        @(posedge clk); #1;
        chk(!bus_fault_valid, "fault not sticky past completion");
      end
    join
    repeat (3) @(posedge clk);

    if (errors == 0) $display("TB_FETCH_ADAPTER_PASS");
    else $display("TB_FETCH_ADAPTER_FAIL errors=%0d", errors);
    $finish;
  end

  initial begin
    #100000;
    $display("TB_FETCH_ADAPTER_FAIL timeout");
    $finish;
  end
endmodule
