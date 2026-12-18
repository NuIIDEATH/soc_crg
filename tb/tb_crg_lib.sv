//==============================================================================
// Testbench   : tb_crg_lib
// Description : Self-Checking SystemVerilog Simulation Suite for `crg_lib/`.
//               Target simulator: Verilator 5+ (--binary --timing), VCS, Xcelium
//==============================================================================
`timescale 1ns/1ps

module tb_crg_lib;

    int err_cnt = 0;

    // Clocks (asynchronous ratios)
    logic clk_100m = 1'b0;  // 10ns period
    logic clk_143m = 1'b0;  // 7ns period
    logic clk_200m = 1'b0;  // 5ns period
    logic clk_scan = 1'b0;  // 20ns period

    always #5.0  clk_100m = ~clk_100m;
    always #3.5  clk_143m = ~clk_143m;
    always #2.5  clk_200m = ~clk_200m;
    always #10.0 clk_scan = ~clk_scan;

    logic por_rst_n = 1'b0;

    //--------------------------------------------------------------------------
    // 1. DUT: crg_clk_mux_n (NUM_CLK=2 Glitch-Free Async Switch + Glitch Detector)
    //--------------------------------------------------------------------------
    logic [1:0] mux2_sel_1hot = 2'b01;
    logic [1:0] mux2_act;
    logic       mux2_out;

    crg_clk_mux_n #(
        .NUM_CLK         (2),
        .GLITCH_FREE     (1'b1),
        .DFT_ATSPEED_SEL (1)
    ) u_dut_mux2 (
        .clk_in       ({clk_143m, clk_100m}),
        .rst_n        (por_rst_n),
        .sel_1hot     (mux2_sel_1hot),
        .scan_mode    (1'b0),
        .atspeed_mode (1'b0),
        .active_sel     (mux2_act),
        .clk_out        (mux2_out),
        .clk_dead_clr   (2'b00),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );

    realtime mux2_last_edge = 0.0;
    int      mux2_glitch_cnt = 0;
    always @(mux2_out) begin
        if (por_rst_n && $realtime > 60.0) begin
            realtime pw;
            pw = $realtime - mux2_last_edge;
            if (mux2_last_edge > 0.0 && pw < 3.0) begin
                $display("[FAIL] crg_clk_mux_n(2) glitch at t=%0t (pulse=%0.2fns)", $realtime, pw);
                mux2_glitch_cnt++;
            end
        end
        mux2_last_edge = $realtime;
    end

    //--------------------------------------------------------------------------
    // 2. DUT: crg_clk_div_int (Toggle-Handshake CDC + MIN/MAX Clamp)
    //--------------------------------------------------------------------------
    logic [3:0] div_ratio_in = 4'd2;
    logic       div_load_tgl = 1'b0;
    logic       div_ack_tgl;
    logic [3:0] div_curr_out;
    logic       div_busy_out;
    logic       div_clk_out;

    crg_clk_div_int #(
        .DIV_W             (4),
        .MIN_DIV           (2),
        .MAX_DIV           (4),
        .DEFAULT_DIV       (2),
        .BYPASS_IN_ATSPEED (1'b1)
    ) u_dut_div_clamp (
        .clk_in       (clk_200m),
        .rst_n        (por_rst_n),
        .div_ratio    (div_ratio_in),
        .div_load_tgl (div_load_tgl),
        .scan_mode    (1'b0),
        .atspeed_mode (1'b0),
        .div_ack_tgl  (div_ack_tgl),
        .div_curr     (div_curr_out),
        .div_busy       (div_busy_out),
        .clk_out        (div_clk_out),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1),
        .scan_en        (1'b0)
    );

    //--------------------------------------------------------------------------
    // 3. DUT: crg_clk_div_fixed (Odd /3 Rising-Edge Master-Aligned + At-Speed)
    //--------------------------------------------------------------------------
    logic fix_scan_mode    = 1'b0;
    logic fix_atspeed_mode = 1'b0;
    logic fix_scan_en = 1'b0;
    logic fix_div3_out;

    crg_clk_div_fixed #(
        .DIV_RATIO         (3),
        .BYPASS_IN_ATSPEED (1'b0)
    ) u_dut_div_fixed (
        .clk_in       (clk_200m),
        .rst_n        (por_rst_n),
        .scan_mode    (fix_scan_mode),
        .atspeed_mode   (fix_atspeed_mode),
        .clk_out        (fix_div3_out),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1),
        .scan_en        (fix_scan_en)
    );

    // Verify odd /3 rises strictly on master posedge (clk_200m === 1'b1), NOT negedge!
    int fix_div3_phase_errs = 0;
    always @(posedge fix_div3_out) begin
        if (por_rst_n && !fix_scan_mode && $realtime > 120.0) begin
            if (clk_200m !== 1'b1) begin
                $display("[FAIL] crg_clk_div_fixed /3 rose on negedge at t=%0t!", $realtime);
                fix_div3_phase_errs++;
            end
        end
    end

    //--------------------------------------------------------------------------
    // 4. DUTs: crg_sync_div_grp (MODE_ICG=1 SYNC_ICG & MODE_ICG=0 SYNC_50DUTY)
    //--------------------------------------------------------------------------
    logic [11:0] sg_ratios = {4'd8, 4'd4, 4'd2};
    logic        sg_upd_tgl = 1'b0;
    logic        sg_scan_mode = 1'b0;
    logic        sg_atspeed_mode = 1'b0;
    logic        sg_dft_cg_en = 1'b0;
    logic        sg_icg_ack, sg_icg_busy;
    logic [2:0]  sg_icg_pulse, sg_icg_clk, sg_icg_en_stat;

    crg_sync_div_grp #(
        .NUM_CH            (3),
        .DIV_W             (4),
        .MODE_ICG          (1'b1),
        .BYPASS_IN_ATSPEED (1'b0),
        .MIN_DIVS          ({4'd8, 4'd4, 4'd2}),
        .MAX_DIVS          ({4'd12, 4'd8, 4'd4}),
        .DEFAULT_DIVS      ({4'd8, 4'd4, 4'd2}),
        .DEFAULT_ENS       (3'b111)
    ) u_dut_sync_icg (
        .clk_in       (clk_200m),
        .rst_n        (por_rst_n),
        .div_ratios   (sg_ratios),
        .sync_upd_tgl (sg_upd_tgl),
        .sw_clk_en    (3'b111),
        .hw_clk_req   (3'b000),
        .scan_mode    (sg_scan_mode),
        .atspeed_mode (sg_atspeed_mode),
        .scan_en      (1'b0),
        .dft_cg_en    (sg_dft_cg_en),
        .upd_ack_tgl  (sg_icg_ack),
        .grp_busy     (sg_icg_busy),
        .clk_en_pulse   (sg_icg_pulse),
        .clk_out        (sg_icg_clk),
        .clk_en_stat    (sg_icg_en_stat),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );

    int sg_icg_align_errs = 0;
    int sg_icg_ch2_edges  = 0;
    always @(posedge sg_icg_clk[2]) begin
        if (por_rst_n && $realtime > 120.0) begin
            sg_icg_ch2_edges++;
            if (sg_icg_clk[0] !== 1'b1 || sg_icg_clk[1] !== 1'b1) begin
                $display("[FAIL] SYNC_ICG misalignment at t=%0t: ch0=%b ch1=%b ch2=%b",
                         $realtime, sg_icg_clk[0], sg_icg_clk[1], sg_icg_clk[2]);
                sg_icg_align_errs++;
            end
        end
    end

    logic [7:0]  sg50_ratios = {4'd4, 4'd2};
    logic        sg50_upd_tgl = 1'b0;
    logic [1:0]  sg50_sw_en = 2'b11;
    logic        sg50_ack, sg50_busy;
    logic [1:0]  sg50_pulse, sg50_clk, sg50_en_stat;

    crg_sync_div_grp #(
        .NUM_CH            (2),
        .DIV_W             (4),
        .MODE_ICG          (1'b0),
        .BYPASS_IN_ATSPEED (1'b0),
        .MIN_DIVS          ({4'd4, 4'd1}),
        .MAX_DIVS          ({4'd8, 4'd4}),
        .DEFAULT_DIVS      ({4'd4, 4'd2}),
        .DEFAULT_ENS       (2'b11)
    ) u_dut_sync_50duty (
        .clk_in       (clk_200m),
        .rst_n        (por_rst_n),
        .div_ratios   (sg50_ratios),
        .sync_upd_tgl (sg50_upd_tgl),
        .sw_clk_en    (sg50_sw_en),
        .hw_clk_req   (2'b00),
        .scan_mode    (1'b0),
        .atspeed_mode (1'b0),
        .scan_en      (1'b0),
        .dft_cg_en    (1'b0),
        .upd_ack_tgl  (sg50_ack),
        .grp_busy     (sg50_busy),
        .clk_en_pulse   (sg50_pulse),
        .clk_out        (sg50_clk),
        .clk_en_stat    (sg50_en_stat),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );

    // Same sampling edge and implication as generated p_clk_en_stat_stop_*.
    for (genvar ch = 0; ch < 2; ch++) begin : gen_stop_check
        assert property (@(negedge clk_200m) disable iff (!por_rst_n)
                         !sg50_en_stat[ch] |-> !sg50_clk[ch])
            else $fatal(1, "SYNC_50DUTY ch%0d high while stopped", ch);
    end

    // STRICT rising-edge alignment check on SYNC_50DUTY (/4 must rise on same edge as /2!)
    int sg50_align_errs = 0;
    int sg50_align_checks = 0;
    always @(posedge sg50_clk[1]) begin
        if (por_rst_n && $realtime > 120.0) begin
            sg50_align_checks++;
            if (sg50_clk[0] !== 1'b1) begin
                $display("[FAIL] SYNC_50DUTY misalignment at t=%0t: ch0=%b ch1=%b",
                         $realtime, sg50_clk[0], sg50_clk[1]);
                sg50_align_errs++;
            end
        end
    end

    //--------------------------------------------------------------------------
    // 5. DUTs: crg_cbc (CBC_ASYNC & CBC_SYNC_CLKON, 1-to-2 Multi-ICG)
    //--------------------------------------------------------------------------
    logic       cbc_rst_req_n = 1'b1;
    logic cbc_parent_n = 1'b1;
    logic [1:0] cbc_a_en, cbc_s_en, cbc_a_en_stat, cbc_s_en_stat;
    logic       cbc_a_rst_n, cbc_a_busy, cbc_a_sw_ack;
    logic       cbc_s_rst_n, cbc_s_busy, cbc_s_sw_ack;

    crg_cbc #(
        .PRE_CYC     (2),
        .HOLD_CYC    (4),
        .POST_CYC    (2),
        .SYNC_RST_IP (1'b0),
        .HAS_HW_REQ  (1'b0),
        .NUM_CLKS    (2)
    ) u_dut_cbc_async (
        .clk_parent     (clk_100m),
        .por_rst_n      (por_rst_n),
        .rst_req_n      (cbc_rst_req_n),
        .sw_clk_en      (2'b11),
        .hw_clk_req     (2'b00),
        .dft_scan_mode  (1'b0),
        .dft_cg_en      (1'b0),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1),
        .clk_en_out     (cbc_a_en),
        .clk_en_stat    (cbc_a_en_stat),
        .rst_out_n      (cbc_a_rst_n),
        .cbc_busy       (cbc_a_busy),
        .sw_req_ack     (cbc_a_sw_ack),
        .parent_rst_n   (cbc_parent_n)
    );

    crg_cbc #(
        .PRE_CYC     (2),
        .HOLD_CYC    (4),
        .POST_CYC    (2),
        .SYNC_RST_IP (1'b1),
        .NUM_CLKS    (2)
    ) u_dut_cbc_sync (
        .clk_parent     (clk_100m),
        .por_rst_n      (por_rst_n),
        .rst_req_n      (cbc_rst_req_n),
        .sw_clk_en      (2'b00),
        .hw_clk_req     (2'b00),
        .dft_scan_mode  (1'b0),
        .dft_cg_en      (1'b0),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1),
        .clk_en_out     (cbc_s_en),
        .clk_en_stat    (cbc_s_en_stat),
        .rst_out_n      (cbc_s_rst_n),
        .cbc_busy       (cbc_s_busy),
        .sw_req_ack     (cbc_s_sw_ack),
        .parent_rst_n   (1'b1)
    );

    // Track whether CBC_SYNC_CLKON forced clock ON during ST_RST_HOLD
    bit cbc_s_saw_force_on = 1'b0;
    always @(posedge clk_100m) begin
        if (por_rst_n && !cbc_s_rst_n && cbc_s_en == 2'b11) begin
            cbc_s_saw_force_on = 1'b1;
        end
    end

    //--------------------------------------------------------------------------
    // 6. DUT: FW-Orchestrated GF_MUX + Dynamic DIV Scaling Sequence
    //--------------------------------------------------------------------------
    logic        occ_so_out;
    logic [1:0]  fw_mux_sel_1hot = 2'b01;
    logic [3:0]  fw_div_ratio    = 4'd1;
    logic        fw_div_tgl      = 1'b0;
    logic [1:0]  fw_mux_act;
    logic        fw_mux_clk;
    logic        fw_div_ack, fw_div_busy;
    logic [3:0]  fw_div_curr;
    logic        fw_div_clk;

    crg_clk_mux_n #(.NUM_CLK(2), .GLITCH_FREE(1'b1), .DFT_ATSPEED_SEL(1)) u_fw_scale_mux (
        .clk_in({clk_200m, clk_100m}), .rst_n(por_rst_n),
        .sel_1hot(fw_mux_sel_1hot), .scan_mode(1'b0), .atspeed_mode(1'b0),
        .active_sel(fw_mux_act), .clk_out(fw_mux_clk),
        .clk_dead_clr(2'b00), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1)
    );

    crg_clk_div_int #(.DIV_W(4), .MIN_DIV(1), .DEFAULT_DIV(1), .BYPASS_IN_ATSPEED(1'b1)) u_fw_scale_div (
        .clk_in(fw_mux_clk), .rst_n(por_rst_n),
        .div_ratio(fw_div_ratio), .div_load_tgl(fw_div_tgl),
        .scan_mode(1'b0), .atspeed_mode(1'b0),
        .div_ack_tgl(fw_div_ack), .div_curr(fw_div_curr), .div_busy(fw_div_busy),
        .clk_out(fw_div_clk), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1), .scan_en(1'b0)
    );

    //--------------------------------------------------------------------------
    // 7. DUT: crg_occ (At-Speed Capture + Shiftable Mask 0/1 + Handover + Bypass)
    //--------------------------------------------------------------------------
    logic occ_sclk_gate_n  = 1'b1; // 0: park scan_clk statically LOW (ATE capture mode!)
    logic occ_scan_clk;
    assign occ_scan_clk = occ_sclk_gate_n ? clk_scan : 1'b0;
    logic occ_scan_mode    = 1'b0;
    logic occ_atpg_mode    = 1'b0;
    logic occ_atspeed_mode = 1'b0;
    logic occ_scan_en      = 1'b0;
    logic occ_bypass       = 1'b0;
    logic occ_si_in        = 1'b1;
    logic occ_clk_out;

    crg_occ #(.CAPTURE_PULSES(2)) u_dut_occ (
        .fast_clk     (clk_200m),
        .scan_clk     (occ_scan_clk),
        .rst_n        (por_rst_n),
        .scan_mode    (occ_scan_mode),
        .atpg_mode    (occ_atpg_mode),
        .atspeed_mode (occ_atspeed_mode),
        .scan_en      (occ_scan_en),
        .occ_bypass   (occ_bypass),
        .clk_out      (occ_clk_out),
        .occ_si         (occ_si_in),
        .occ_so         (occ_so_out),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );

    realtime occ_rise;
    always @(negedge occ_clk_out) begin
        if (occ_atspeed_mode && !occ_bypass && (realtime'($realtime) - occ_rise < 2.49))
            $fatal(1, "Runt OCC pulse");
    end
    int occ_cap_pulses = 0;
    bit occ_count_en   = 1'b0;
    always @(posedge occ_clk_out) begin
        occ_rise = $realtime;
        if (occ_count_en) occ_cap_pulses++;
    end

    //--------------------------------------------------------------------------
    // 8. DUT: crg_rst_cause (Pure-DFF Cold-POR Sticky Latch + W1C + Narrow/Paused Pulse)
    //--------------------------------------------------------------------------
    logic       rc_por_n = 1'b1;
    logic       rc_clk_run  = 1'b1;
    logic       rc_clk_apb;
    assign rc_clk_apb = rc_clk_run ? clk_100m : 1'b0;
    logic       rc_dft_byp  = 1'b0;
    logic       rc_dft_rstn = 1'b1;
    logic [2:0] rc_req_hi   = 3'b000;
    logic       rc_clr_por  = 1'b0;
    logic [2:0] rc_clr_vec  = 3'b000;
    logic       rc_por_flag;
    logic [2:0] rc_flags;

    crg_rst_cause #(.NUM_CAUSES(3)) u_dut_rst_cause (
        .clk_apb        (rc_clk_apb),
        .por_rst_n      (por_rst_n & rc_por_n),
        .dft_rst_bypass (rc_dft_byp),
        .dft_rst_n      (rc_dft_rstn),
        .cause_req_hi   (rc_req_hi),
        .sw_clr_por     (rc_clr_por),
        .sw_clr_causes  (rc_clr_vec),
        .por_flag       (rc_por_flag),
        .cause_flags    (rc_flags)
    );

    //--------------------------------------------------------------------------
    assert property (@(posedge rc_clk_apb) disable iff (!u_dut_rst_cause.eff_por_rst_n)
                     ($past(u_dut_rst_cause.eff_por_rst_n) && $past(rc_flags[0])
                      && !$past(rc_clr_vec[0])) |-> rc_flags[0])
        else $fatal(1, "Sticky cause lost without clear or POR");

    // 9. DUT: crg_clk_obs (Debug Monitor)
    //--------------------------------------------------------------------------
    logic       obs_en = 1'b0;
    logic [1:0] obs_sel = 2'd0;
    logic [2:0] obs_div = 3'd2; // /4
    logic       obs_clk_out;

    crg_clk_obs #(.NUM_CLK(3), .SEL_W(2), .DIV_W(3), .ALLOW_DIV1(1'b0)) u_dut_clk_obs (
        .clk_in       ({clk_200m, clk_143m, clk_100m}),
        .scan_clk     (clk_scan),
        .rst_n        (por_rst_n),
        .obs_en       (obs_en),
        .obs_sel      (obs_sel),
        .obs_div_pow2 (obs_div),
        .scan_mode      (1'b0),
        .scan_en        (1'b0),
        .dft_cg_en      (1'b0),
        .clk_obs_out    (obs_clk_out),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );

    int obs_edges = 0;
    always @(posedge obs_clk_out) obs_edges++;

    /* verilator lint_off UNUSEDSIGNAL */
    logic clken_en_stat;
    logic unused_tb = &{1'b0, div_busy_out, div_clk_out,
                        sg_icg_busy, sg_icg_pulse, sg_icg_en_stat, sg50_ack, sg50_busy, sg50_pulse, sg50_en_stat,
                        cbc_s_busy, cbc_a_en_stat, cbc_s_en_stat, clken_en_stat, occ_so_out, fw_div_busy};
    /* verilator lint_on UNUSEDSIGNAL */

    // Real-time glitch monitor on dynamic divider (/1 <-> /2 <-> /3)
    realtime fw_div_last_edge = 0.0;
    int      fw_div_glitches  = 0;
    always @(fw_div_clk) begin
        if (por_rst_n && $realtime > 120.0) begin
            realtime pw;
            pw = $realtime - fw_div_last_edge;
            if (fw_div_last_edge > 0.0 && pw < 2.0) begin
                $display("[FAIL] crg_clk_div_int glitch on fw_div_clk at t=%0t (pulse=%0.2fns)", $realtime, pw);
                fw_div_glitches++;
            end
        end
        fw_div_last_edge = $realtime;
    end

    int sg_atsp_ch0_edges = 0;
    int sg50_ch0_edges = 0, sg50_ch1_edges = 0;
    bit sg_meas_en = 1'b0;
    always @(posedge sg_icg_clk[0]) if (sg_meas_en) sg_atsp_ch0_edges++;
    always @(posedge sg50_clk[0])   if (sg_meas_en) sg50_ch0_edges++;
    always @(posedge sg50_clk[1])   if (sg_meas_en) sg50_ch1_edges++;

    task automatic exercise_stop(input logic [7:0] ratios);
        @(negedge clk_200m);
        sg50_ratios = ratios;
        sg50_upd_tgl = ~sg50_upd_tgl;
        repeat (64) @(negedge clk_200m);
        if (sg50_ack !== sg50_upd_tgl) $fatal(1, "Divider update timed out");
        if ({u_dut_sync_50duty.div_act_q[1], u_dut_sync_50duty.div_act_q[0]} !== ratios)
            $fatal(1, "Wrong active ratios after update");
        for (int phase = 0; phase < 8; phase++) begin
            repeat (phase + 1) @(posedge clk_200m);
            #1 sg50_sw_en = 2'b00;
            repeat (16) @(negedge clk_200m);
            if (sg50_en_stat !== 0 || sg50_clk !== 0) $fatal(1, "Stop did not settle");
            sg50_ch0_edges = 0;
            sg50_ch1_edges = 0;
            sg_meas_en = 1;
            repeat (8) @(negedge clk_200m);
            if (sg50_ch0_edges != 0 || sg50_ch1_edges != 0) $fatal(1, "Unexpected stopped clock edge");
            #1 sg50_sw_en = 2'b11;
            repeat (16) @(negedge clk_200m);
            sg_meas_en = 0;
            if (sg50_ch0_edges == 0 || sg50_ch1_edges == 0) $fatal(1, "Missing restart edge");
            if (sg50_en_stat !== 2'b11) $fatal(1, "Restart did not settle");
        end
    endtask


    //--------------------------------------------------------------------------
    // 11. DUT: crg_pll_gate (Async-Clear Unlock + Static DFT Bypass)
    //--------------------------------------------------------------------------
    logic pg_pll_run = 1'b1;
    logic pg_pll_clk;
    assign pg_pll_clk = pg_pll_run ? clk_200m : 1'b0;
    logic pg_lock = 1'b0;
    logic pg_scan_mode = 1'b0;
    logic pg_atspeed = 1'b0;
    logic pg_pll_bypass = 1'b0;
    logic pg_lock_sync, pg_clk_out;

    crg_pll_gate u_dut_pll_gate (
        .pll_clk_in     (pg_pll_clk),
        .pll_lock       (pg_lock),
        .scan_clk       (clk_scan),
        .por_rst_n      (por_rst_n),
        .scan_mode      (pg_scan_mode),
        .atspeed_mode   (pg_atspeed),
        .dft_pll_bypass (pg_pll_bypass),
        .pll_lock_sync  (pg_lock_sync),
        .clk_out        (pg_clk_out),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );

    int pg_edges = 0;
    always @(posedge pg_clk_out) pg_edges++;

    //--------------------------------------------------------------------------
    // 12. DUT: crg_clk_mux_n (NUM_CLK=3 Auto Safe-Fallback on Dead Clock LOW & HIGH)
    //--------------------------------------------------------------------------
    logic       m3_clk1_run      = 1'b1;
    logic       m3_clk1_stuck_hi = 1'b0;
    logic       m3_clk1;
    assign m3_clk1 = m3_clk1_run ? clk_200m : m3_clk1_stuck_hi;
    logic [2:0] m3_sel_1hot = 3'b001;
    logic [2:0] m3_dead_clr = 3'b000;
    logic [2:0] m3_act;
    logic       m3_out;

    crg_clk_mux_n #(
        .NUM_CLK         (3),
        .GLITCH_FREE     (1'b1),
        .DFT_ATSPEED_SEL (1)
    ) u_dut_mux3 (
        .clk_in       ({clk_143m, m3_clk1, clk_100m}),
        .rst_n        (por_rst_n),
        .sel_1hot     (m3_sel_1hot),
        .scan_mode    (1'b0),
        .atspeed_mode (1'b0),
        .active_sel   (m3_act),
        .clk_out        (m3_out),
        .clk_dead_clr   (m3_dead_clr),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );
    logic [2:0] low_act;
    logic low_clk;
    crg_clk_mux_n #(
        .NUM_CLK         (3),
        .DEAD_ACTIVE_LOW (1'b1),
        .GLITCH_FREE     (1'b1),
        .DFT_ATSPEED_SEL (1)
    ) u_dut_mux3_low (
        .clk_in       ({clk_143m, m3_clk1, clk_100m}),
        .rst_n        (por_rst_n),
        .sel_1hot     (m3_sel_1hot),
        .scan_mode    (1'b0),
        .atspeed_mode (1'b0),
        .active_sel   (low_act),
        .clk_out        (low_clk),
        .clk_dead_clr   (~m3_dead_clr),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );
    always @(negedge clk_100m) if (por_rst_n && (low_act !== m3_act || low_clk !== m3_out))
        $fatal(1, "Dead clock polarity mismatch");

    int m3_edges = 0;
    always @(posedge m3_out) m3_edges++;

    //--------------------------------------------------------------------------
    // 10. DUT: crg_clken_gen (ARM Synchronous Clock-Enable Pulse Divider)
    //--------------------------------------------------------------------------
    logic [3:0] clken_ratio    = 4'd3;
    logic       clken_load_tgl = 1'b0;
    logic       clken_sw_en    = 1'b1;
    logic       clken_scan     = 1'b0;
    logic       clken_ack, clken_busy, clken_out;
    logic [3:0] clken_curr;

    crg_clken_gen #(
        .DIV_W        (4),
        .MIN_DIV      (2),
        .DEFAULT_DIV  (3),
        .DEFAULT_EN   (1'b1),
        .LEADING_EDGE (1'b1)
    ) u_dut_clken (
        .clk_in       (clk_100m),
        .rst_n        (por_rst_n),
        .div_ratio    (clken_ratio),
        .div_load_tgl (clken_load_tgl),
        .sw_en        (clken_sw_en),
        .hw_req       (1'b0),
        .scan_mode    (clken_scan),
        .dft_cg_en    (1'b0),
        .div_ack_tgl  (clken_ack),
        .div_curr     (clken_curr),
        .div_busy       (clken_busy),
        .clken_out      (clken_out),
        .clk_en_stat    (clken_en_stat),
        .atspeed_mode   (1'b0),
        .scan_en        (1'b0),
        .dft_rst_bypass (1'b0),
        .dft_rst_n      (1'b1)
    );

    int clken_hi_cnt = 0;
    int clken_cyc_cnt = 0;
    bit clken_meas_en = 1'b0;
    always @(posedge clk_100m) begin
        if (clken_meas_en) begin
            clken_cyc_cnt++;
            if (clken_out) clken_hi_cnt++;
        end
    end

    //--------------------------------------------------------------------------
    // Main Self-Checking Test Sequence
    //--------------------------------------------------------------------------
    initial begin
        $display("=== [START] soc_crg crg_lib Self-Checking Simulation Suite ===");
        por_rst_n = 1'b0;
        #50;
        por_rst_n = 1'b1;
        #100;

        // --- TEST 1: Glitch-Free 2-to-1 MUX Switching ---
        mux2_sel_1hot = 2'b10;
        #120;
        if (mux2_act !== 2'b10) begin
            $display("[FAIL] Test 1a: mux2_act expected 2'b10, got %b", mux2_act);
            err_cnt++;
        end
        mux2_sel_1hot = 2'b01;
        #120;
        if (mux2_act !== 2'b01 || mux2_glitch_cnt != 0) begin
            $display("[FAIL] Test 1b: mux2_act=%b glitches=%0d", mux2_act, mux2_glitch_cnt);
            err_cnt++;
        end else begin
            $display("[PASS] Test 1: crg_clk_mux_n(2) glitch-free async switch (0 glitches)");
        end

        // --- TEST 2: crg_clk_div_int Toggle-Handshake + MIN/MAX Clamp ---
        div_ratio_in = 4'd1; // < MIN_DIV=2 -> clamp to 2
        div_load_tgl = ~div_load_tgl;
        #80;
        if (div_ack_tgl !== div_load_tgl || div_curr_out !== 4'd2) begin
            $display("[FAIL] Test 2a: MIN_DIV clamp failed (ack=%b, curr=%0d)", div_ack_tgl, div_curr_out);
            err_cnt++;
        end
        div_ratio_in = 4'd9; // > MAX_DIV=4 -> clamp to 4
        div_load_tgl = ~div_load_tgl;
        #80;
        if (div_ack_tgl !== div_load_tgl || div_curr_out !== 4'd4) begin
            $display("[FAIL] Test 2b: MAX_DIV clamp failed (ack=%b, curr=%0d)", div_ack_tgl, div_curr_out);
            err_cnt++;
        end
        div_ratio_in = 4'd3; // Legal odd /3
        div_load_tgl = ~div_load_tgl;
        #80;
        if (div_ack_tgl !== div_load_tgl || div_curr_out !== 4'd3) begin
            $display("[FAIL] Test 2c: dynamic div=3 failed (ack=%b, curr=%0d)", div_ack_tgl, div_curr_out);
            err_cnt++;
        end else begin
            $display("[PASS] Test 2: crg_clk_div_int toggle-handshake CDC & [MIN_DIV, MAX_DIV] clamp");
        end

        // --- TEST 3: crg_clk_div_fixed Odd /3 Master-Edge-1 Phase + At-Speed ---
        begin
            static int cnt_stuck = 0, cnt_atspeed = 0;
            fix_scan_mode = 1'b1; fix_atspeed_mode = 1'b0;
            #5;
            fork
                begin repeat (12) @(posedge clk_200m); end
                begin forever @(posedge fix_div3_out) cnt_stuck++; end
            join_any
            disable fork;

            fix_atspeed_mode = 1'b1;
            fix_scan_en      = 1'b1;
            #5;
            fork
                begin repeat (12) @(posedge clk_200m); end
                begin forever @(posedge fix_div3_out) cnt_atspeed++; end
            join_any
            disable fork;
            // RTL-P0-3: dropping scan_en while clk_in==0 must NEVER create a spurious edge!
            begin
                static int spurious_edges = 0;
                wait (clk_200m === 1'b0 && fix_div3_out === 1'b1);
                #1;
                fix_scan_en = 1'b0;
                #0.5;
                if (fix_div3_out !== 1'b1) spurious_edges++;
                fix_scan_en = 1'b1;
                #0.5;
                if (fix_div3_out !== 1'b1) spurious_edges++;
                fix_scan_en = 1'b0;
                if (spurious_edges != 0) begin
                    $display("[FAIL] Test 3b: crg_clk_div_fixed glitched on scan_en toggle (errs=%0d)", spurious_edges);
                    err_cnt++;
                end
            end
            fix_scan_mode = 1'b0; fix_atspeed_mode = 1'b0;

            if (cnt_stuck < 10 || cnt_atspeed > 5 || cnt_atspeed < 3 || fix_div3_phase_errs != 0) begin
                $display("[FAIL] Test 3: crg_clk_div_fixed stuck=%0d atspeed=%0d phase_errs=%0d",
                         cnt_stuck, cnt_atspeed, fix_div3_phase_errs);
                err_cnt++;
            end else begin
                $display("[PASS] Test 3: crg_clk_div_fixed (Stuck-At=%0d, At-Speed /3=%0d, 0° posedge aligned)",
                         cnt_stuck, cnt_atspeed);
            end
        end

        // --- TEST 4: crg_sync_div_grp Phase Alignment + LCM Atomic Update ---
        #200;
        sg_ratios  = {4'd12, 4'd6, 4'd3}; // Atomic switch 2:4:8 -> 3:6:12 at LCM boundary!
        sg_upd_tgl = ~sg_upd_tgl;
        #250;
        if (sg_icg_ack !== sg_upd_tgl || sg_icg_align_errs != 0 || sg_icg_ch2_edges < 4) begin
            $display("[FAIL] Test 4: crg_sync_div_grp ack=%b align_errs=%0d ch2_edges=%0d",
                     sg_icg_ack, sg_icg_align_errs, sg_icg_ch2_edges);
            err_cnt++;
        end else begin
            $display("[PASS] Test 4: crg_sync_div_grp SYNC_ICG 100%% rising-edge aligned (%0d ch2 edges, 0 errs)", sg_icg_ch2_edges);
        end

        // --- TEST 5: crg_cbc Dual-Mode (CBC_ASYNC & CBC_SYNC_CLKON + ST_RST_PARK Power Save) ---
        #150;
        if (cbc_a_rst_n !== 1'b1 || cbc_a_en !== 2'b11 || cbc_s_rst_n !== 1'b1 || cbc_s_en !== 2'b00) begin
            $display("[FAIL] Test 5a: CBC RUN init state wrong (a_rst=%b a_en=%b s_rst=%b s_en=%b)",
                     cbc_a_rst_n, cbc_a_en, cbc_s_rst_n, cbc_s_en);
            err_cnt++;
        end
        cbc_s_saw_force_on = 1'b0;
        cbc_rst_req_n = 1'b0;
        #150;
        // During ST_RST_HOLD, CBC_SYNC_CLKON must force clk ON (cbc_s_saw_force_on=1).
        // Once parked in ST_RST_PARK, BOTH CBC_ASYNC and CBC_SYNC_CLKON gate clk OFF (00) & busy=0!
        if (cbc_a_rst_n !== 1'b0 || cbc_a_en !== 2'b00 || cbc_a_busy !== 1'b0
            || cbc_s_rst_n !== 1'b0 || !cbc_s_saw_force_on || cbc_s_en !== 2'b00) begin
            $display("[FAIL] Test 5b: CBC HOLD/PARK wrong (a_rst=%b a_en=%b a_busy=%b s_rst=%b saw_on=%b s_en=%b)",
                     cbc_a_rst_n, cbc_a_en, cbc_a_busy, cbc_s_rst_n, cbc_s_saw_force_on, cbc_s_en);
            err_cnt++;
        end
        cbc_rst_req_n = 1'b1;
        #160;
        if (cbc_a_rst_n !== 1'b1 || cbc_a_en !== 2'b11 || cbc_s_rst_n !== 1'b1 || cbc_s_en !== 2'b00) begin
            $display("[FAIL] Test 5c: CBC release recovery wrong (a_rst=%b a_en=%b s_rst=%b s_en=%b)",
                     cbc_a_rst_n, cbc_a_en, cbc_s_rst_n, cbc_s_en);
            err_cnt++;
        end else begin
            $display("[PASS] Test 5: crg_cbc CBC_ASYNC & CBC_SYNC_CLKON (force-on in HOLD, clock-off in PARK) verified");
        end

        // --- TEST 6: FW-Orchestrated GF_MUX + Dynamic DIV Scaling (/1 -> /2 -> /3 -> /1) ---
        fw_mux_sel_1hot = 2'b10;
        #120;
        if (fw_mux_act !== 2'b10) begin
            $display("[FAIL] Test 6a: GF_MUX failed to switch to clk1 (act=%b)", fw_mux_act);
            err_cnt++;
        end
        @(posedge clk_100m); fw_div_ratio = 4'd2; fw_div_tgl = ~fw_div_tgl;
        #150;
        if (fw_div_ack !== fw_div_tgl || fw_div_curr !== 4'd2) begin
            $display("[FAIL] Test 6b: Dynamic DIV /1->/2 failed (ack=%b tgl=%b curr=%0d)",
                     fw_div_ack, fw_div_tgl, fw_div_curr);
            err_cnt++;
        end
        @(posedge clk_100m); fw_div_ratio = 4'd3; fw_div_tgl = ~fw_div_tgl;
        #180;
        if (fw_div_ack !== fw_div_tgl || fw_div_curr !== 4'd3) begin
            $display("[FAIL] Test 6c: Dynamic DIV /2->/3 failed (ack=%b tgl=%b curr=%0d)",
                     fw_div_ack, fw_div_tgl, fw_div_curr);
            err_cnt++;
        end
        fw_mux_sel_1hot = 2'b01;
        #120;
        @(posedge clk_100m); fw_div_ratio = 4'd1; fw_div_tgl = ~fw_div_tgl;
        #150;
        if (fw_mux_act !== 2'b01 || fw_div_ack !== fw_div_tgl || fw_div_curr !== 4'd1) begin
            $display("[FAIL] Test 6d: Return to clk0 /1 failed (act=%b ack=%b curr=%0d)",
                     fw_mux_act, fw_div_ack, fw_div_curr);
            err_cnt++;
        end else begin
            $display("[PASS] Test 6: FW-orchestrated GF_MUX + dynamic DIV scaling (/1->/2->/3->/1) verified");
        end

        cbc_rst_req_n = 1;
        repeat (24) @(negedge clk_100m);
        cbc_parent_n = 0;
        repeat (16) @(negedge clk_100m);
        if (cbc_a_rst_n !== 0 || cbc_a_en !== 0) $fatal(1, "CBC parent reset failed");
        cbc_parent_n = 1;
        repeat (24) @(negedge clk_100m);
        if (!cbc_a_rst_n || cbc_a_busy || cbc_a_en !== 3) $fatal(1, "CBC parent release failed");

        // --- TEST 7: crg_occ Handover Guard + Shiftable 0/1 Mask + occ_bypass ---
        occ_scan_mode    = 1'b1;
        occ_atpg_mode    = 1'b1;
        occ_atspeed_mode = 1'b1;
        occ_bypass       = 1'b0;
        occ_si_in        = 1'b1;
        occ_scan_en      = 1'b1;
        repeat (3) @(posedge clk_scan);
        // Drop scan_en while clk_scan == 1 (worst-case slow->fast handover!)
        #2;
        occ_scan_en    = 1'b0;
        occ_cap_pulses = 0;
        occ_count_en   = 1'b1;
        #100;
        occ_count_en   = 1'b0;
        if (occ_cap_pulses != 2) begin
            $display("[FAIL] Test 7a: crg_occ slow->fast handover expected 2 pulses, got %0d", occ_cap_pulses);
            err_cnt++;
        end
        // Re-arm shift on the rising edge of the last fast pulse.
        occ_scan_en = 1;
        repeat (3) @(negedge clk_scan);
        occ_scan_en = 0;
        repeat (2) @(posedge occ_clk_out);
        #0.1;
        if (u_dut_occ.capture_done_q) $fatal(1, "OCC acknowledged before last fall");
        occ_scan_en = 1;
        @(negedge occ_clk_out);
        if (u_dut_occ.scan_gated) $fatal(1, "Overlapping capture and shift");
        repeat (2) @(negedge clk_scan);
        // Shift a 0 then 1 into cap_mask_q -> mask becomes 2'b01 (only 1 capture pulse!)
        occ_scan_en = 1'b1;
        @(posedge clk_scan);
        #1;
        if (occ_clk_out !== 1'b1) begin
            $display("[FAIL] Test 7a: lost first shift edge after free-running capture");
            err_cnt++;
        end
        @(negedge clk_scan); occ_si_in = 1'b0;
        @(posedge clk_scan);
        @(negedge clk_scan); occ_si_in = 1'b1;
        @(posedge clk_scan);
        @(negedge clk_scan);
        occ_scan_en    = 1'b0;
        occ_cap_pulses = 0;
        occ_count_en   = 1'b1;
        #100;
        occ_count_en   = 1'b0;
        if (occ_cap_pulses != 1) begin
            $display("[FAIL] Test 7b: crg_occ shifted mask 2'b01 expected 1 pulse, got %0d", occ_cap_pulses);
            err_cnt++;
        end
        // RTL-P0-2: Standard ATE capture mode where scan_clk parks statically LOW after last shift!
        occ_bypass = 1'b0;
        occ_si_in  = 1'b1;
        occ_scan_en = 1'b1;
        repeat (3) @(posedge clk_scan);
        @(negedge clk_scan);
        occ_sclk_gate_n = 1'b0; // Freeze scan_clk at 0 during capture!
        #5;
        occ_scan_en    = 1'b0;
        occ_cap_pulses = 0;
        occ_count_en   = 1'b1;
        #100;
        occ_count_en    = 1'b0;
        occ_sclk_gate_n = 1'b1;
        if (occ_cap_pulses != 2) begin
            $display("[FAIL] Test 7d: crg_occ ATE stopped-LOW scan_clk deadlocked (expected 2 pulses, got %0d)", occ_cap_pulses);
            err_cnt++;
        end
        // occ_bypass=1 in At-Speed must pass free-running fast_clk (200MHz -> ~10 edges in 50ns)
        occ_bypass     = 1'b1;
        #10;
        occ_cap_pulses = 0;
        occ_count_en   = 1'b1;
        #50;
        occ_count_en   = 1'b0;
        if (occ_cap_pulses < 8 || occ_cap_pulses > 12) begin
            $display("[FAIL] Test 7c: crg_occ occ_bypass=1 failed to pass fast_clk (edges=%0d)", occ_cap_pulses);
            err_cnt++;
        end else begin
            $display("[PASS] Test 7: crg_occ handover guard, ATE stopped-LOW scan_clk (2 pulses), 0/1 mask & occ_bypass (%0d fast edges)", occ_cap_pulses);
        end
        occ_scan_mode = 1'b0; occ_atpg_mode = 1'b0; occ_atspeed_mode = 1'b0; occ_bypass = 1'b0;

        // --- TEST 8: crg_rst_cause Pure-DFF Cold-POR Sticky Latch + W1C ---
        if (rc_por_flag !== 1'b1 || rc_flags !== 3'b000) begin
            $display("[FAIL] Test 8a: RST_CAUSE init wrong (por=%b flags=%b)", rc_por_flag, rc_flags);
            err_cnt++;
        end
        @(posedge clk_100m); rc_clr_por = 1'b1;
        @(posedge clk_100m); rc_clr_por = 1'b0;
        #20;
        rc_req_hi = 3'b010;
        #25; // Realistic multi-cycle WDT reset pulse
        rc_req_hi = 3'b000;
        #40;
        if (rc_por_flag !== 1'b0 || rc_flags !== 3'b010) begin
            $display("[FAIL] Test 8b: RST_CAUSE missed WDT pulse (por=%b flags=%b)", rc_por_flag, rc_flags);
            err_cnt++;
        end
        @(posedge clk_100m); rc_clr_vec = 3'b010;
        @(posedge clk_100m); rc_clr_vec = 3'b000;
        #40;
        if (rc_flags !== 3'b000) begin
            $display("[FAIL] Test 8c: RST_CAUSE W1C clear failed (flags=%b)", rc_flags);
            err_cnt++;
        end
        // RTL-P0-8: 1ns narrow pulse while clk_apb is STOPPED (e.g. GF_MUX warm-reset pause)
        @(negedge clk_100m);
        rc_clk_run = 1'b0;
        #20;
        rc_req_hi = 3'b001;
        #1; // Sub-cycle 1ns pulse while clk_apb is stopped!
        rc_req_hi = 3'b000;
        #40;
        rc_clk_run = 1'b1;
        #60;
        if (rc_flags !== 3'b001) begin
            $display("[FAIL] Test 8d: RST_CAUSE lost 1ns pulse during clk_apb pause (flags=%b)", rc_flags);
            err_cnt++;
        end else begin
            $display("[PASS] Test 8: crg_rst_cause pure-DFF cold-POR boot, WDT, W1C & 1ns paused-clk capture verified");
        end
        // Assert and release entirely between two APB rising edges.
        @(posedge rc_clk_apb);
        #2 rc_por_n = 0;
        rc_req_hi[1] = 1;
        #1 rc_por_n = 1;
        #1 rc_req_hi[1] = 0;
        @(negedge rc_clk_apb);
        if (u_dut_rst_cause.eff_por_rst_n !== 0 || rc_flags !== 0 || rc_por_flag !== 1)
            $fatal(1, "Short POR was not held through synchronization");
        repeat (4) @(posedge rc_clk_apb);
        if (!u_dut_rst_cause.eff_por_rst_n) $fatal(1, "POR release timed out");
        repeat (6) @(posedge rc_clk_apb);
        if (rc_flags !== 0) $fatal(1, "POR release skew set a false warm cause");
        @(posedge clk_100m); rc_clr_vec = 3'b001;
        @(posedge clk_100m); rc_clr_vec = 3'b000;

        // --- TEST 9: crg_clk_obs Debug Monitor ---
        obs_edges = 0;
        #60;
        if (obs_edges != 0) begin
            $display("[FAIL] Test 9a: clk_obs toggled while obs_en=0 (edges=%0d)", obs_edges);
            err_cnt++;
        end
        obs_sel = 2'd2;
        obs_div = 3'd2;
        obs_en  = 1'b1;
        #120;
        if (obs_edges < 4 || obs_edges > 7) begin
            $display("[FAIL] Test 9b: clk_obs expected ~5 edges, got %0d", obs_edges);
            err_cnt++;
        end else begin
            $display("[PASS] Test 9: crg_clk_obs gated silent when OFF, %0d prescaled edges when ON", obs_edges);
        end

        obs_div = 3'd4;
        #200;
        @(posedge obs_clk_out);
        #1 obs_en = 1'b0;
        #150;
        if (obs_clk_out !== 1'b0) $fatal(1, "Disabled observation clock parked high");

        // --- TEST 10: crg_clken_gen (ARM Synchronous Enable-Pulse Divider) ---
        clken_hi_cnt  = 0;
        clken_cyc_cnt = 0;
        @(posedge clk_100m);
        clken_meas_en = 1'b1;
        repeat (12) @(posedge clk_100m);
        clken_meas_en = 1'b0;
        if (clken_hi_cnt != 4) begin
            $display("[FAIL] Test 10a: crg_clken_gen /3 expected 4 pulses in 12 cycles, got %0d", clken_hi_cnt);
            err_cnt++;
        end
        clken_ratio    = 4'd4;
        clken_load_tgl = ~clken_load_tgl;
        #120;
        if (clken_ack !== clken_load_tgl || clken_curr !== 4'd4 || clken_busy !== 1'b0) begin
            $display("[FAIL] Test 10b: crg_clken_gen /4 update failed (ack=%b curr=%0d busy=%b)",
                     clken_ack, clken_curr, clken_busy);
            err_cnt++;
        end
        clken_hi_cnt = 0;
        @(posedge clk_100m);
        clken_meas_en = 1'b1;
        repeat (16) @(posedge clk_100m);
        clken_meas_en = 1'b0;
        if (clken_hi_cnt != 4) begin
            $display("[FAIL] Test 10c: crg_clken_gen /4 expected 4 pulses in 16 cycles, got %0d", clken_hi_cnt);
            err_cnt++;
        end
        clken_sw_en = 1'b0;
        #60;
        if (clken_out !== 1'b0) begin
            $display("[FAIL] Test 10d: crg_clken_gen did not gate OFF when sw_en=0");
            err_cnt++;
        end
        clken_scan = 1'b1;
        #5;
        if (clken_out !== 1'b1) begin
            $display("[FAIL] Test 10e: crg_clken_gen did not force 1 in scan_mode=1");
            err_cnt++;
        end else begin
            $display("[PASS] Test 10: crg_clken_gen ARM /3->/4 pulse spacing, SW gate & DFT scan force verified");
        end
        clken_scan = 1'b0;

        // --- TEST 11: crg_pll_gate Async Unlock + Static Stuck-At & At-Speed Behavior ---
        pg_pll_run = 1'b1;
        pg_lock    = 1'b1;
        #40;
        if (pg_lock_sync !== 1'b1) begin
            $display("[FAIL] Test 11a: crg_pll_gate did not lock when PLL running");
            err_cnt++;
        end
        pg_pll_run = 1'b0;
        pg_lock    = 1'b0;
        #5;
        if (pg_lock_sync !== 1'b0) begin
            $display("[FAIL] Test 11b: crg_pll_gate froze pll_lock_sync=1 after PLL stopped!");
            err_cnt++;
        end
        // RTL-P0-6a: PLL restart with pll_lock=0 MUST leak ZERO unlocked VCO pulses!
        pg_edges   = 0;
        pg_pll_run = 1'b1;
        pg_lock    = 1'b0;
        #40;
        if (pg_edges != 0) begin
            $display("[FAIL] Test 11e: crg_pll_gate leaked %0d unlocked VCO pulses on restart!", pg_edges);
            err_cnt++;
        end
        // RTL-P0-6b: At-Speed with pll_lock=0 MUST NEVER force unlocked VCO onto clock tree!
        pg_scan_mode = 1'b1;
        pg_atspeed   = 1'b1;
        pg_lock      = 1'b0;
        pg_edges     = 0;
        #40;
        if (pg_edges != 0) begin
            $display("[FAIL] Test 11f: crg_pll_gate forced %0d unlocked VCO pulses in At-Speed!", pg_edges);
            err_cnt++;
        end
        // Stuck-At (scan_mode=1, atspeed=0): static bypass to clk_scan (50MHz -> 5 edges in 100ns)
        pg_pll_run   = 1'b1;
        pg_lock      = 1'b1;
        pg_scan_mode = 1'b1;
        pg_atspeed   = 1'b0;
        #20;
        pg_edges = 0;
        #100;
        if (pg_edges < 4 || pg_edges > 6) begin
            $display("[FAIL] Test 11c: crg_pll_gate Stuck-At bypass failed (edges=%0d)", pg_edges);
            err_cnt++;
        end
        // At-Speed (scan_mode=1, atspeed=1, bypass=0, pll_lock=1): delivers locked 200MHz PLL (20 edges in 100ns)
        pg_atspeed = 1'b1;
        #40;
        pg_edges = 0;
        #100;
        if (pg_edges < 18 || pg_edges > 22) begin
            $display("[FAIL] Test 11d: crg_pll_gate At-Speed locked PLL delivery failed (edges=%0d)", pg_edges);
            err_cnt++;
        end else begin
            $display("[PASS] Test 11: crg_pll_gate 0-leak restart, unlocked At-Speed block, Stuck-At & locked At-Speed (%0d edges)", pg_edges);
        end
        pg_scan_mode = 1'b0;
        pg_atspeed   = 1'b0;

        // --- TEST 12: crg_sync_div_grp At-Speed + SYNC_50DUTY Strict Rising-Edge Alignment ---
        sg_scan_mode    = 1'b1;
        sg_atspeed_mode = 1'b1;
        sg_dft_cg_en    = 1'b1;
        #20;
        sg_atsp_ch0_edges = 0;
        sg50_ch0_edges    = 0;
        sg50_ch1_edges    = 0;
        sg_meas_en = 1'b1;
        #100;
        sg_meas_en = 1'b0;
        if (sg_atsp_ch0_edges < 6 || sg_atsp_ch0_edges > 8
            || sg50_ch0_edges < 9 || sg50_ch0_edges > 11
            || sg50_ch1_edges < 4 || sg50_ch1_edges > 6
            || sg50_align_errs != 0 || sg50_align_checks < 5) begin
            $display("[FAIL] Test 12: SYNC_ICG/50DUTY failed (icg=%0d, s50=%0d/%0d, align_errs=%0d checks=%0d)",
                     sg_atsp_ch0_edges, sg50_ch0_edges, sg50_ch1_edges, sg50_align_errs, sg50_align_checks);
            err_cnt++;
        end else begin
            $display("[PASS] Test 12: SYNC_ICG At-Speed (/3=%0d) & SYNC_50DUTY 100%% rising-edge aligned (%0d checks, 0 errs)",
                     sg_atsp_ch0_edges, sg50_align_checks);
        end
        sg_scan_mode    = 1'b0;
        sg_atspeed_mode = 1'b0;
        sg_dft_cg_en    = 1'b0;
        // RTL-P0-7: SYNC_50DUTY live sw_clk_en gate-off & re-enable cleanly via negedge-retimed enable
        sg50_sw_en = 2'b01;
        #30;
        sg50_ch0_edges = 0; sg50_ch1_edges = 0; sg_meas_en = 1'b1;
        #60;
        sg_meas_en = 1'b0;
        if (sg50_ch0_edges < 5 || sg50_ch1_edges != 0) begin
            $display("[FAIL] Test 12b: SYNC_50DUTY gate-off failed (ch0=%0d ch1=%0d)", sg50_ch0_edges, sg50_ch1_edges);
            err_cnt++;
        end
        sg50_sw_en = 2'b11;
        #30;
        sg50_ch1_edges = 0; sg_meas_en = 1'b1;
        #60;
        sg_meas_en = 1'b0;
        if (sg50_ch1_edges < 2) begin
            $display("[FAIL] Test 12c: SYNC_50DUTY re-enable failed (ch1=%0d)", sg50_ch1_edges);
            err_cnt++;
        end

        // --- TEST 13: crg_clk_mux_n(3) Automatic Safe-Fallback on Dead Clock (NO SW Intervention!) ---
        m3_sel_1hot = 3'b010; // Select ch1 (m3_clk1)
        #120;
        if (m3_act !== 3'b010) begin
            $display("[FAIL] Test 13a: crg_clk_mux_n(3) failed to switch to ch1 (act=%b)", m3_act);
            err_cnt++;
        end
        // Kill m3_clk1 (stopped LOW) and assert clk_dead_clr[1] WITHOUT changing m3_sel_1hot!
        m3_clk1_stuck_hi = 1'b0;
        m3_clk1_run = 1'b0;
        m3_dead_clr = 3'b010;
        #120;
        if (m3_act !== 3'b001) begin
            $display("[FAIL] Test 13b: crg_clk_mux_n(3) deadlocked on dead-LOW ch1 (act=%b)", m3_act);
            err_cnt++;
        end
        // RTL-P0-5: Kill m3_clk1 STOPPED HIGH (1'b1) -> must NEVER jam OR tree HIGH!
        m3_dead_clr = 3'b000;
        m3_clk1_run = 1'b1;
        m3_sel_1hot = 3'b010;
        #120;
        wait (m3_clk1 === 1'b1);
        m3_clk1_stuck_hi = 1'b1;
        m3_clk1_run = 1'b0;
        m3_dead_clr = 3'b010;
        #120;
        m3_edges = 0;
        #100;
        if (m3_act !== 3'b001 || m3_edges < 8) begin
            $display("[FAIL] Test 13d: crg_clk_mux_n(3) jammed HIGH on dead-HIGH ch1 (act=%b edges=%0d)", m3_act, m3_edges);
            err_cnt++;
        end
        m3_clk1_stuck_hi = 1'b0;
        // V3 P0-2: ch1 -> ch2 switch must NEVER hijack ch0 (m3_act[0] stays 0!)
        m3_dead_clr = 3'b000;
        m3_clk1_run = 1'b1;
        m3_sel_1hot = 3'b010;
        #120;
        begin
            automatic bit ch0_hijacked = 1'b0;
            m3_sel_1hot = 3'b100;
            for (int cyc = 0; cyc < 20; cyc++) begin
                #5;
                if (m3_act[0]) ch0_hijacked = 1'b1;
            end
            #60;
            m3_edges = 0;
            #100;
            if (ch0_hijacked || m3_act !== 3'b100 || m3_edges < 8 || !cbc_a_sw_ack || !cbc_s_sw_ack) begin
                $display("[FAIL] Test 13c: ch1->ch2 hijacked ch0=%b act=%b edges=%0d sw_ack=%b",
                         ch0_hijacked, m3_act, m3_edges, cbc_a_sw_ack);
                err_cnt++;
            end else begin
                $display("[PASS] Test 13: crg_clk_mux_n(3) dead-clk fallback + zero ch0 hijack on ch1->ch2 (%0d edges)", m3_edges);
            end
        end

        // --- TEST 14: crg_clk_div_int Zero-Glitch Verification Across /1 <-> /2 <-> /3 ---
        if (fw_div_glitches != 0) begin
            $display("[FAIL] Test 14: %0d glitch(es) detected on fw_div_clk across /1<->/2<->/3 switches!", fw_div_glitches);
            err_cnt++;
        end else begin
            $display("[PASS] Test 14: crg_clk_div_int ZERO runt glitches across all /1 <-> /2 <-> /3 transitions");
        end

        exercise_stop({4'd4, 4'd2});
        exercise_stop({4'd6, 4'd3});
        exercise_stop({4'd5, 4'd1});
        if (sg50_align_errs != 0) $fatal(1, "SYNC_50DUTY alignment error");
        if (err_cnt == 0) begin
            $display("=== [ALL 14 TESTS PASSED] soc_crg Verilator Simulation 100%% Clean! ===");
        end else begin
            $display("=== [FAILED] %0d error(s) detected! ===", err_cnt);
            $fatal(1, "tb_crg_lib failed");
        end
        $finish;
    end

endmodule
