// Exercise the example CPU CRG with its generated PeakRDL block.
`timescale 1ns/1ps
module tb_crg_mbist #(
    parameter logic [11:0] SEL_ADDR    = 12'h040,
    parameter logic [11:0] SW_CLR_ADDR = 12'h038,
    parameter logic [11:0] DIV_ADDR    = 12'h01C,
    parameter logic [11:0] EN_CLR_ADDR = 12'h010
);
    logic clk = 0, por_n = 0, mbist = 0, test_rst_n = 1;
    logic sel = 0, enable = 0;
    logic warm_n = 1;
    logic [11:0] addr;
    logic [31:0] data;
    bit saw_mux_pending, saw_cbc_pending;
    wire pclk, ready, error, dbg_clk, dbg_rst_n;
    int dbg_edges = 0, csr_edges = 0;
    always @(posedge dut.apb_clk_scan_safe) csr_edges++;
    bit ref_clk, pll_clk, root_clk;
    always #5 clk = ~clk;
    always #7.3 ref_clk = ~ref_clk;
    always #2.1 pll_clk = ~pll_clk;
    always #3.7 root_clk = ~root_clk;
    int bus_edges;
    always @(posedge dut.u_clk_tree.clk_cpu_bus) bus_edges++;
    always @(posedge dbg_clk) dbg_edges++;

    cpu_subsys_crg dut (
        .osc_24m_buf(ref_clk), .clk_sys_root(root_clk), .clk_sys_div4(clk),
        .pll_cpu(pll_clk), .pll_cpu_lock(1'b1), .dft_scan_clk(1'b0),
        .por_rst_n(por_n), .rst_sys_warm_n(por_n & warm_n),
        .dft_scan_mode(mbist), .dft_atpg_mode(1'b0), .dft_atspeed_mode(mbist),
        .dft_scan_en(1'b0), .dft_occ_bypass(mbist), .dft_pll_bypass(1'b0),
        // Exercise the MBIST override independently of normal scan overrides.
        .dft_cg_en(1'b0), .dft_rst_bypass(1'b0), .dft_rst_n(test_rst_n),
        .hw_clk_req_clk_cpu_ace(1'b0),
        .s_apb_psel(sel), .s_apb_penable(enable), .s_apb_pwrite(1'b1),
        .s_apb_paddr(addr), .s_apb_pwdata(data),
        .s_apb_pready(ready), .s_apb_pslverr(error), .s_apb_prdata(),
        .clk_cpu_apb(pclk), .clk_cpu_dbg(dbg_clk), .rst_cpu_dbg_n(dbg_rst_n),
        .clk_cpu_core0(), .clk_cpu_core1(), .clk_cpu_core2(), .clk_cpu_core3(),
        .clk_cpu_l2(), .clk_cpu_ace(), .aclken_cpu_dbg(), .rst_cpu_apb_n(),
        .rst_cpu_por_n(), .rst_cpu_cluster_n(), .rst_cpu_core0_n(),
        .rst_cpu_core1_n(), .rst_cpu_core2_n(), .rst_cpu_core3_n(), .rst_cpu_l2_n()
    );

    task automatic apb_write(input logic [11:0] offset, input logic [31:0] value);
        addr = offset;
        data = value;
        sel = 1;
        @(negedge pclk);
        enable = 1;
        do @(posedge pclk); while (ready !== 1'b1);
        if (error !== 0) $fatal(1, "APB write failed");
        @(negedge pclk);
        sel = 0;
        enable = 0;
    endtask

    always @(negedge pclk) begin
        if (dut.mux_sel_1hot_clk_cpu_bus_mux != dut.mux_sel_1hot_next_clk_cpu_bus_mux) begin
            saw_mux_pending = 1;
            if (!dut.hwif_in.MUX_STATUS_CLK_CPU_BUS.switch_busy.next)
                $fatal(1, "False idle during MUX decode");
        end
        if (dut.hwif_out.SW_RST_CPU_CLR.rst_cpu_core0_n.value) begin
            saw_cbc_pending = 1;
            if (!dut.hwif_in.CBC_STATUS.rst_cpu_core0_n.next)
                $fatal(1, "False idle while CBC clear pending");
        end
    end

    initial #10000 $fatal(1, "MBIST test timeout");
    initial begin
        int snapshot;
        repeat (5) @(negedge clk);
        por_n = 1;
        repeat (20) @(negedge pclk);
        if (dbg_edges == 0) $fatal(1, "Missing functional clock");
        apb_write(SEL_ADDR, 2); // CLK_SEL_CLK_CPU_BUS
        repeat (12) @(negedge pclk);
        apb_write(SW_CLR_ADDR, 4); // SW_RST_CPU_CLR.core0
        repeat (12) @(negedge pclk);
        if (!saw_mux_pending || !saw_cbc_pending) $fatal(1, "Missing pending cycle");
        apb_write(DIV_ADDR, 4); // CLK_DIV_CLK_CPU_BUS
        repeat (24) @(negedge pclk);
        if (dut.div_curr_clk_cpu_bus_apb_q != 4) $fatal(1, "Divider did not settle");
        @(negedge dut.u_clk_tree.clk_cpu_bus_mux);
        snapshot = bus_edges;
        repeat (16) @(negedge dut.u_clk_tree.clk_cpu_bus_mux);
        if (bus_edges != snapshot + 4) $fatal(1, "Physical /4 mismatch");
        warm_n = 0;
        #1 if (!dut.pll_lock_sync_pll_cpu_apb_sync) $fatal(1, "Warm reset cleared PLL lock");
        #1 warm_n = 1;
        repeat (25) begin
            @(negedge pclk);
            if (dut.div_curr_clk_cpu_bus_apb_q != 1) $fatal(1, "Stale warm-reset readback");
        end
        @(negedge dut.u_clk_tree.clk_cpu_bus_mux);
        snapshot = bus_edges;
        repeat (16) @(negedge dut.u_clk_tree.clk_cpu_bus_mux);
        if (bus_edges != snapshot + 16) $fatal(1, "Warm reset did not restore physical /1");
        apb_write(EN_CLR_ADDR, 1); // CLK_EN_CPU_CLR.clk_cpu_dbg
        repeat (10) @(negedge clk);
        snapshot = dbg_edges;
        repeat (8) @(negedge clk);
        if (dbg_edges != snapshot || dbg_clk !== 0) $fatal(1, "Clock not gated");
        mbist = 1;
        repeat (8) @(negedge clk);
        if (dbg_edges != snapshot + 8) $fatal(1, "MBIST failed to open ICG");
        snapshot = csr_edges;
        repeat (90) @(negedge clk);
        if (csr_edges != snapshot + 30) $fatal(1, "MBIST CSR clock stopped or incorrect");
        test_rst_n = 0;
        #1 if (dbg_rst_n !== 0) $fatal(1, "MBIST reset assertion failed");
        test_rst_n = 1;
        #1 if (dbg_rst_n !== 1) $fatal(1, "MBIST reset bypass failed");
        $display("PASS: MBIST clock and reset overrides");
        $finish;
    end
endmodule
