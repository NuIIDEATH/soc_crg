// Four example CRGs. MBIST parks scan_clk. SHIFT and CAPTURE park all functional roots.
`timescale 1ns/1ps
module tb_soc_dft;
    // The shipped OCC placeholders pass fast clocks through in both at-speed phases.
    bit scan, mbist, shift, reset_n, counting, atspeed;
    wire fast_roots = mbist | atspeed;
    wire rst_sys_warm_n;
    wire rst_aon_cold_n;
    wire rst_rtc_n;
    wire rst_pmu_n;
    wire rst_wdt_n;
    wire rst_apb_sys_n;
    wire rst_axi_fab_n;
    wire rst_dmac_n;
    wire rst_sram_sys_n;
    wire rst_ddr_phy_n;
    wire rst_ddr_ctrl_n;
    wire rst_ddr_apb_n;
    wire rst_cpu_apb_n;
    wire rst_cpu_cluster_n;
    wire rst_cpu_por_n;
    wire rst_cpu_core0_n;
    wire rst_cpu_core1_n;
    wire rst_cpu_core2_n;
    wire rst_cpu_core3_n;
    wire rst_cpu_l2_n;
    wire rst_cpu_dbg_n;
    wire rst_npu_apb_n;
    wire rst_npu_cores_n;
    wire rst_npu_sram_n;
    wire rst_npu_dma_n;
    wire rst_peri_apb_n;
    wire rst_gpio_peri_n;
    wire rst_pwm_n;
    wire rst_ahb_peri_n;
    wire rst_uart0_n;
    wire rst_uart1_n;
    wire rst_spi0_n;
    wire rst_i2c0_n;
    wire rst_usb_n;
    wire rst_gmac_tx_n;
    wire rst_gmac_rx_n;
    wire rst_i2s0_n;
    wire aclken_cpu_dbg;
    wire pclken_peri_apb;
    always #7 if (!mbist) scan = ~scan;
    bit osc_32k;
    always #2 if (fast_roots) osc_32k = ~osc_32k;
    bit osc_24m;
    always #3 if (fast_roots) osc_24m = ~osc_24m;
    bit pll_sys;
    always #4 if (fast_roots) pll_sys = ~pll_sys;
    bit pll_ddr;
    always #5 if (fast_roots) pll_ddr = ~pll_ddr;
    bit pll_cpu;
    always #7 if (fast_roots) pll_cpu = ~pll_cpu;
    bit pll_npu;
    always #9 if (fast_roots) pll_npu = ~pll_npu;
    bit pll_audio;
    always #11 if (fast_roots) pll_audio = ~pll_audio;
    bit ext_gmac_rx_clk;
    always #12 if (fast_roots) ext_gmac_rx_clk = ~ext_gmac_rx_clk;

    wire osc_24m_buf, clk_aon_ref, clk_rtc, clk_pmu, clk_wdt, clk_sys_root, clk_sys_div2,
         clk_sys_div4, clk_apb_sys, clk_axi_fab, clk_ahb_fab, clk_apb_fab, clk_dmac, clk_sram_sys,
         clk_ddr_phy, clk_ddr_ctrl, clk_ddr_apb, clk_cpu_apb, clk_cpu_core0, clk_cpu_core1,
         clk_cpu_core2, clk_cpu_core3, clk_cpu_l2, clk_cpu_ace, clk_cpu_dbg, clk_npu_apb,
         clk_npu_core0, clk_npu_core1, clk_npu_sram, clk_npu_dma, clk_npu_cfg, clk_peri_apb,
         clk_ahb_peri, clk_uart0, clk_uart1, clk_spi0, clk_i2c0, clk_usb_ref, clk_gmac_tx,
         clk_gmac_rx, clk_i2s0;

    top_crg u_top_crg (
        .osc_32k(osc_32k), .osc_24m(osc_24m), .pll_sys(pll_sys), .pll_sys_lock(1'b1),
        .pll_ddr(pll_ddr), .pll_ddr_lock(1'b1), .dft_scan_clk(scan), .por_rst_n(reset_n),
        .ext_pad_rst_n(1'b1), .wdt_rst_req('0), .dbg_sys_rst_req('0), .sw_glb_rst_n(1'b1),
        .dft_scan_mode(1'b1), .dft_atpg_mode(!mbist), .dft_atspeed_mode(fast_roots), .dft_scan_en(shift),
        .dft_cg_en(1'b1), .dft_occ_bypass(!atspeed), .dft_pll_bypass(!fast_roots), .dft_rst_bypass(1'b1),
        .dft_rst_n(reset_n), .hw_clk_req_clk_axi_fab('0), .hw_clk_req_clk_dmac('0),
        .hw_clk_req_clk_sram_sys('0), .s_apb_psel('0), .s_apb_penable('0), .s_apb_pwrite('0),
        .s_apb_paddr('0), .s_apb_pwdata('0), .s_apb_pready(), .s_apb_prdata(), .s_apb_pslverr(),
        .osc_24m_buf(osc_24m_buf), .clk_aon_ref(clk_aon_ref), .clk_rtc(clk_rtc), .clk_pmu(clk_pmu),
        .clk_wdt(clk_wdt), .clk_sys_root(clk_sys_root), .clk_sys_div2(clk_sys_div2),
        .clk_sys_div4(clk_sys_div4), .clk_apb_sys(clk_apb_sys), .clk_axi_fab(clk_axi_fab),
        .clk_ahb_fab(clk_ahb_fab), .clk_apb_fab(clk_apb_fab), .clk_dmac(clk_dmac),
        .clk_sram_sys(clk_sram_sys), .clk_ddr_phy(clk_ddr_phy), .clk_ddr_ctrl(clk_ddr_ctrl),
        .clk_ddr_apb(clk_ddr_apb), .clk_obs_out(), .rst_aon_cold_n(rst_aon_cold_n), .rst_rtc_n(rst_rtc_n), .rst_pmu_n(rst_pmu_n),
        .rst_wdt_n(rst_wdt_n), .rst_sys_warm_n(rst_sys_warm_n), .rst_apb_sys_n(rst_apb_sys_n), .rst_axi_fab_n(rst_axi_fab_n),
        .rst_dmac_n(rst_dmac_n), .rst_sram_sys_n(rst_sram_sys_n), .rst_ddr_phy_n(rst_ddr_phy_n), .rst_ddr_ctrl_n(rst_ddr_ctrl_n), .rst_ddr_apb_n(rst_ddr_apb_n)
    );

    cpu_subsys_crg u_cpu_subsys_crg (
        .osc_24m_buf(osc_24m_buf), .clk_sys_root(clk_sys_root), .clk_sys_div4(clk_sys_div4),
        .pll_cpu(pll_cpu), .pll_cpu_lock(1'b1), .dft_scan_clk(scan), .por_rst_n(reset_n),
        .rst_sys_warm_n(rst_sys_warm_n), .dft_scan_mode(1'b1), .dft_atpg_mode(!mbist),
        .dft_atspeed_mode(fast_roots), .dft_scan_en(shift), .dft_cg_en(1'b1), .dft_occ_bypass(!atspeed),
        .dft_pll_bypass(!fast_roots), .dft_rst_bypass(1'b1), .dft_rst_n(reset_n),
        .hw_clk_req_clk_cpu_ace('0), .s_apb_psel('0), .s_apb_penable('0), .s_apb_pwrite('0),
        .s_apb_paddr('0), .s_apb_pwdata('0), .s_apb_pready(), .s_apb_prdata(), .s_apb_pslverr(),
        .clk_cpu_apb(clk_cpu_apb), .clk_cpu_core0(clk_cpu_core0), .clk_cpu_core1(clk_cpu_core1),
        .clk_cpu_core2(clk_cpu_core2), .clk_cpu_core3(clk_cpu_core3), .clk_cpu_l2(clk_cpu_l2),
        .clk_cpu_ace(clk_cpu_ace), .clk_cpu_dbg(clk_cpu_dbg), .aclken_cpu_dbg(aclken_cpu_dbg), .rst_cpu_apb_n(rst_cpu_apb_n),
        .rst_cpu_cluster_n(rst_cpu_cluster_n), .rst_cpu_por_n(rst_cpu_por_n), .rst_cpu_core0_n(rst_cpu_core0_n), .rst_cpu_core1_n(rst_cpu_core1_n),
        .rst_cpu_core2_n(rst_cpu_core2_n), .rst_cpu_core3_n(rst_cpu_core3_n), .rst_cpu_l2_n(rst_cpu_l2_n), .rst_cpu_dbg_n(rst_cpu_dbg_n)
    );

    npu_subsys_crg u_npu_subsys_crg (
        .osc_24m_buf(osc_24m_buf), .clk_sys_div2(clk_sys_div2), .pll_npu(pll_npu),
        .pll_npu_lock(1'b1), .dft_scan_clk(scan), .por_rst_n(reset_n),
        .rst_sys_warm_n(rst_sys_warm_n), .dft_scan_mode(1'b1), .dft_atpg_mode(!mbist),
        .dft_atspeed_mode(fast_roots), .dft_scan_en(shift), .dft_cg_en(1'b1), .dft_occ_bypass(!atspeed),
        .dft_pll_bypass(!fast_roots), .dft_rst_bypass(1'b1), .dft_rst_n(reset_n),
        .hw_clk_req_clk_npu_dma('0), .s_apb_psel('0), .s_apb_penable('0), .s_apb_pwrite('0),
        .s_apb_paddr('0), .s_apb_pwdata('0), .s_apb_pready(), .s_apb_prdata(), .s_apb_pslverr(),
        .clk_npu_apb(clk_npu_apb), .clk_npu_core0(clk_npu_core0), .clk_npu_core1(clk_npu_core1),
        .clk_npu_sram(clk_npu_sram), .clk_npu_dma(clk_npu_dma), .clk_npu_cfg(clk_npu_cfg),
        .clk_obs_out(), .rst_npu_apb_n(rst_npu_apb_n), .rst_npu_cores_n(rst_npu_cores_n), .rst_npu_sram_n(rst_npu_sram_n), .rst_npu_dma_n(rst_npu_dma_n)
    );

    peri_subsys_crg u_peri_subsys_crg (
        .osc_24m_buf(osc_24m_buf), .clk_sys_div4(clk_sys_div4), .pll_audio(pll_audio),
        .pll_audio_lock(1'b1), .ext_gmac_rx_clk(ext_gmac_rx_clk), .dft_scan_clk(scan),
        .por_rst_n(reset_n), .rst_sys_warm_n(rst_sys_warm_n), .dft_scan_mode(1'b1),
        .dft_atpg_mode(!mbist), .dft_atspeed_mode(fast_roots), .dft_scan_en(shift), .dft_cg_en(1'b1),
        .dft_occ_bypass(!atspeed), .dft_pll_bypass(!fast_roots), .dft_rst_bypass(1'b1), .dft_rst_n(reset_n),
        .hw_clk_req_pclken_peri_apb('0), .s_apb_psel('0), .s_apb_penable('0), .s_apb_pwrite('0),
        .s_apb_paddr('0), .s_apb_pwdata('0), .s_apb_pready(), .s_apb_prdata(), .s_apb_pslverr(),
        .clk_peri_apb(clk_peri_apb), .clk_ahb_peri(clk_ahb_peri), .clk_uart0(clk_uart0),
        .clk_uart1(clk_uart1), .clk_spi0(clk_spi0), .clk_i2c0(clk_i2c0), .clk_usb_ref(clk_usb_ref),
        .clk_gmac_tx(clk_gmac_tx), .clk_gmac_rx(clk_gmac_rx), .clk_i2s0(clk_i2s0),
        .pclken_peri_apb(pclken_peri_apb), .rst_peri_apb_n(rst_peri_apb_n), .rst_gpio_peri_n(rst_gpio_peri_n), .rst_pwm_n(rst_pwm_n), .rst_ahb_peri_n(rst_ahb_peri_n),
        .rst_uart0_n(rst_uart0_n), .rst_uart1_n(rst_uart1_n), .rst_spi0_n(rst_spi0_n), .rst_i2c0_n(rst_i2c0_n), .rst_usb_n(rst_usb_n),
        .rst_gmac_tx_n(rst_gmac_tx_n), .rst_gmac_rx_n(rst_gmac_rx_n), .rst_i2s0_n(rst_i2s0_n)
    );

    // Require repeated transitions after the reset and synchronizer settling window.
    wire [40:0] monitored = {
        osc_24m_buf, clk_aon_ref, clk_rtc, clk_pmu, clk_wdt, clk_sys_root, clk_sys_div2,
        clk_sys_div4, clk_apb_sys, clk_axi_fab, clk_ahb_fab, clk_apb_fab, clk_dmac, clk_sram_sys,
        clk_ddr_phy, clk_ddr_ctrl, clk_ddr_apb, clk_cpu_apb, clk_cpu_core0, clk_cpu_core1,
        clk_cpu_core2, clk_cpu_core3, clk_cpu_l2, clk_cpu_ace, clk_cpu_dbg, clk_npu_apb,
        clk_npu_core0, clk_npu_core1, clk_npu_sram, clk_npu_dma, clk_npu_cfg, clk_peri_apb,
        clk_ahb_peri, clk_uart0, clk_uart1, clk_spi0, clk_i2c0, clk_usb_ref, clk_gmac_tx,
        clk_gmac_rx, clk_i2s0
    };
    wire [36:0] resets = {rst_sys_warm_n,
        rst_aon_cold_n,
        rst_rtc_n,
        rst_pmu_n,
        rst_wdt_n,
        rst_apb_sys_n,
        rst_axi_fab_n,
        rst_dmac_n,
        rst_sram_sys_n,
        rst_ddr_phy_n,
        rst_ddr_ctrl_n,
        rst_ddr_apb_n,
        rst_cpu_apb_n,
        rst_cpu_cluster_n,
        rst_cpu_por_n,
        rst_cpu_core0_n,
        rst_cpu_core1_n,
        rst_cpu_core2_n,
        rst_cpu_core3_n,
        rst_cpu_l2_n,
        rst_cpu_dbg_n,
        rst_npu_apb_n,
        rst_npu_cores_n,
        rst_npu_sram_n,
        rst_npu_dma_n,
        rst_peri_apb_n,
        rst_gpio_peri_n,
        rst_pwm_n,
        rst_ahb_peri_n,
        rst_uart0_n,
        rst_uart1_n,
        rst_spi0_n,
        rst_i2c0_n,
        rst_usb_n,
        rst_gmac_tx_n,
        rst_gmac_rx_n,
        rst_i2s0_n};
    bit cpu_enabled, peri_enabled;
    always @(posedge clk_cpu_dbg) if (counting && aclken_cpu_dbg) cpu_enabled <= 1;
    always @(posedge clk_peri_apb) if (counting && pclken_peri_apb) peri_enabled <= 1;
    int edges [0:40];
    for (genvar i = 0; i < 41; i++) begin : gen_monitor
        always @(posedge monitored[i]) if (counting) edges[i]++;
    end

    initial begin
        mbist = $test$plusargs("MBIST");
        atspeed = $test$plusargs("ATSPEED");
        shift = $test$plusargs("SHIFT") || atspeed;
        #50;
        if (resets !== '0) $fatal(1, "Reset assertion failure %h", resets);
        #100 reset_n = 1;
        #5000;
        if ($test$plusargs("ATSPEED_CAPTURE")) begin
            @(negedge scan);
            shift = 0;
        end
        #5000 counting = 1;
        #30000;
        for (int i = 0; i < 41; i++) begin
            $display("clock[%0d] %0d", i, edges[i]);
            if (edges[i] < 2) $fatal(1, "Clock %0d did not propagate", i);
        end
        if (resets !== '1) $fatal(1, "Reset release failure %h", resets);
        if (!cpu_enabled || !peri_enabled) $fatal(1, "Missing CLKEN");
        $finish;
    end
endmodule
