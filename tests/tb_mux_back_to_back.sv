`timescale 1ns/1ps
module tb_mux_back_to_back;
    bit rst_n, osc, sys, div4, pll, park;
    bit sel, enable, wr;
    logic [11:0] addr = '0;
    logic [31:0] data = '0, rd;
    wire ready, apb, err;
    bit cold;
    initial begin
        cold = $test$plusargs("COLD");
        forever #(cold ? 1.000 : 0.250) pll = park ? 0 : !pll;
    end
    always #20.833 osc = !osc;
    always #0.417 sys = !sys;
    always #1.667 div4 = !div4;

    cpu_subsys_crg dut (
        .osc_24m_buf(osc), .clk_sys_root(sys), .clk_sys_div4(div4),
        .pll_cpu(pll), .pll_cpu_lock(!park), .por_rst_n(rst_n), .rst_sys_warm_n(rst_n),
        .dft_scan_clk(1'b0), .dft_rst_n(1'b1), .dft_scan_mode(1'b0), .dft_atpg_mode(1'b0),
        .dft_atspeed_mode(1'b0), .dft_scan_en(1'b0), .dft_cg_en(1'b0), .dft_occ_bypass(1'b0),
        .dft_pll_bypass(1'b0), .dft_rst_bypass(1'b0), .hw_clk_req_clk_cpu_ace(1'b0),
        .s_apb_psel(sel), .s_apb_penable(enable), .s_apb_pwrite(wr), .s_apb_paddr(addr),
        .s_apb_pwdata(data), .s_apb_pready(ready), .s_apb_prdata(rd), .s_apb_pslverr(err),
        .clk_cpu_apb(apb)
    );

    // Return on the falling edge so the next setup phase starts without an idle cycle.
    logic [31:0] status;
    task automatic transfer(input bit writing, input logic [31:0] value);
        sel = 1;
        wr = writing;
        addr = writing ? 12'h040 : 12'h018;
        data = value;
        @(negedge apb);
        enable = 1;
        do @(posedge apb); while (!ready);
        if (err !== 0) $fatal(1, "APB error");
        if (!writing) status = rd;
        @(negedge apb);
        sel = 0;
        enable = 0;
    endtask

    int edges_seen;
    always @(posedge dut.u_clk_tree.clk_cpu_bus_mux) edges_seen++;
    logic [2:0] target;
    bit polling, settled;
    // APB reads sample every other cycle. Check the intervening cycles too.
    always @(posedge apb) begin
        if (polling && !dut.mux_switch_busy_clk_cpu_bus_mux) begin
            if (dut.mux_active_sel_clk_cpu_bus_mux_apb_sync !== target ||
                dut.mux_active_sel_clk_cpu_bus_mux !== target)
                $fatal(1, "Idle before reaching requested channel");
            settled <= 1;
        end
    end
    always @(dut.mux_active_sel_clk_cpu_bus_mux or dut.mux_switch_busy_clk_cpu_bus_mux)
        if (settled && (dut.mux_active_sel_clk_cpu_bus_mux !== target ||
                        dut.mux_switch_busy_clk_cpu_bus_mux !== 0))
            $fatal(1, "MUX changed after reporting completion");

    initial begin
        int request, cycles, last_edges;
        if (!$value$plusargs("REQUEST=%d", request)) request = 0;
        target = request == 2 ? 3'b100 : 3'b001;
        #100 rst_n = 1;
        repeat (80) @(negedge apb);
        transfer(1, 1);
        transfer(1, request);
        polling = 1;
        transfer(0, 0);
        if (status[16] !== 1) $fatal(1, "Premature idle on first read: %h", status);
        while (status[16]) transfer(0, 0);
        if (status !== {29'd0, target}) $fatal(1, "Wrong completion status: %h", status);
        if (!settled) $fatal(1, "CSR completed before MUX feedback");
        @(negedge pll);
        park = 1;
        cycles = cold ? 500 : (request == 2 ? 200 : 700);
        last_edges = edges_seen;
        for (int i = 1; i <= cycles; i++) begin
            @(negedge apb);
            if (dut.mux_active_sel_clk_cpu_bus_mux !== target ||
                dut.mux_active_sel_clk_cpu_bus_mux_apb_sync !== target ||
                dut.mux_switch_busy_clk_cpu_bus_mux !== 0)
                $fatal(1, "Unstable MUX at cycle %0d", i);
            // Six APB cycles exceed one period of the slowest source (24 MHz).
            if (i % 6 == 0) begin
                if (edges_seen == last_edges) $fatal(1, "MUX output stopped");
                last_edges = edges_seen;
            end
        end
        $display("PASS request=%0d cycles=%0d", request, cycles);
        $finish;
    end
    initial #30000 $fatal(1, "MUX handover timeout");
endmodule
