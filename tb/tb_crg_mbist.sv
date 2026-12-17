// Exercise the example CPU CRG with its generated PeakRDL block.
`timescale 1ns/1ps
module tb_crg_mbist;
    logic clk = 0, por_n = 0, mbist = 0, test_rst_n = 1;
    logic sel = 0, enable = 0;
    wire pclk, ready, error, dbg_clk, dbg_rst_n;
    int dbg_edges = 0;
    always #5 clk = ~clk;
    always @(posedge dbg_clk) dbg_edges++;

    cpu_subsys_crg dut (
        .osc_24m_buf(clk), .clk_sys_root(clk), .clk_sys_div4(clk),
        .pll_cpu(clk), .pll_cpu_lock(1'b1), .dft_scan_clk(1'b0),
        .por_rst_n(por_n), .rst_sys_warm_n(por_n),
        .dft_scan_mode(mbist), .dft_atpg_mode(1'b0), .dft_atspeed_mode(mbist),
        .dft_scan_en(1'b0), .dft_occ_bypass(mbist), .dft_pll_bypass(1'b0),
        // Exercise the MBIST override independently of normal scan overrides.
        .dft_cg_en(1'b0), .dft_rst_bypass(1'b0), .dft_rst_n(test_rst_n),
        .hw_clk_req_clk_cpu_ace(1'b0),
        .s_apb_psel(sel), .s_apb_penable(enable), .s_apb_pwrite(1'b1),
        .s_apb_paddr(12'h010), .s_apb_pwdata(32'd1), // CLK_EN_CPU_CLR.clk_cpu_dbg
        .s_apb_pready(ready), .s_apb_pslverr(error), .s_apb_prdata(),
        .clk_cpu_apb(pclk), .clk_cpu_dbg(dbg_clk), .rst_cpu_dbg_n(dbg_rst_n),
        .clk_cpu_core0(), .clk_cpu_core1(), .clk_cpu_core2(), .clk_cpu_core3(),
        .clk_cpu_l2(), .clk_cpu_ace(), .aclken_cpu_dbg(), .rst_cpu_apb_n(),
        .rst_cpu_por_n(), .rst_cpu_cluster_n(), .rst_cpu_core0_n(),
        .rst_cpu_core1_n(), .rst_cpu_core2_n(), .rst_cpu_core3_n(), .rst_cpu_l2_n()
    );

    initial #10000 $fatal(1, "MBIST test timeout");
    initial begin
        int snapshot;
        repeat (5) @(negedge clk);
        por_n = 1;
        repeat (20) @(negedge pclk);
        if (dbg_edges == 0) $fatal(1, "Missing functional clock");
        sel = 1;
        @(negedge pclk);
        enable = 1;
        do @(posedge pclk); while (ready !== 1'b1);
        if (error !== 0) $fatal(1, "APB clear failed");
        @(negedge pclk);
        sel = 0;
        enable = 0;
        repeat (10) @(negedge clk);
        snapshot = dbg_edges;
        repeat (8) @(negedge clk);
        if (dbg_edges != snapshot || dbg_clk !== 0) $fatal(1, "Clock not gated");
        mbist = 1;
        repeat (8) @(negedge clk);
        if (dbg_edges != snapshot + 8) $fatal(1, "MBIST failed to open ICG");
        test_rst_n = 0;
        #1 if (dbg_rst_n !== 0) $fatal(1, "MBIST reset assertion failed");
        test_rst_n = 1;
        #1 if (dbg_rst_n !== 1) $fatal(1, "MBIST reset bypass failed");
        $display("PASS: MBIST clock and reset overrides");
        $finish;
    end
endmodule
