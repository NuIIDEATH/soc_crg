// SymbiYosys (sby) formal harness using $global_clock (one formal step per half reference cycle).
// For JasperGold FPV, compile with +define+JASPER and drive primary input `clock gclk` so the
// global clocking event advances independently of the internally toggled `clk`.
// Inputs are unconstrained unless noted.
`ifdef JASPER
`define CRG_F_STEP @(posedge gclk)
module properties (
    input logic gclk,
    input logic grst_n
`ifdef CHECK_clk_mux_n
    , input logic [1:0] other
    , input logic [2:0] request
`endif
`ifdef CHECK_cbc
    , input logic       parent
    , input logic       req
    , input logic [2:0] sw
    , input logic [2:0] hw
`endif
`ifdef CHECK_sync_div_grp
    , input logic [15:0] ratio
    , input logic [3:0]  sw
    , input logic [3:0]  hw
    , input logic        toggle
`endif
`ifdef CHECK_occ
    , input logic scan
    , input logic se
    , input logic si
`endif
);
    global clocking @(posedge gclk); endclocking
    reg clk;
    reg [5:0] age;
    always @(posedge gclk) begin
        if (!grst_n) begin
            clk <= 1'b0;
            age <= 6'd0;
        end else begin
            clk <= !clk;
            if (age != 6'd63) age <= age + 6'd1;
        end
    end
    wire rst_n = grst_n && (age >= 6'd4);
`else
`define CRG_F_STEP @($global_clock)
module properties;
    reg clk = 0;
    reg [5:0] age = 0;
    always @($global_clock) begin
        clk <= !clk;
        if (age != 63) age <= age+1;
    end
    wire rst_n = age >= 3;
`endif

`ifdef CHECK_clk_mux_n
`ifndef JASPER
    (* anyseq *) reg [1:0] other;
    (* anyseq *) reg [2:0] request;
`endif
    wire [2:0] active;
    crg_clk_mux_n #(.NUM_CLK(3)) dut (
        .clk_in({other,clk}), .rst_n(rst_n), .sel_1hot(request),
        .scan_mode(1'b0), .atspeed_mode(1'b0), .dft_rst_bypass(1'b0),
        .dft_rst_n(1'b1), .active_sel(active));
`ifdef JASPER
    reg seen_ch1_no_ch0;
`else
    reg seen_ch1_no_ch0 = 0;
`endif
    always `CRG_F_STEP begin
        assume ($onehot(request));
        if (rst_n) begin
            assert ($onehot0(active));
            assert ($onehot0(dut.gen_gf_n.grant_q));
        end
        if (!rst_n || active[0]) seen_ch1_no_ch0 <= 1'b0;
        else if (active == 3'b010) seen_ch1_no_ch0 <= 1'b1;
        cover (active == 3'b001 && rst_n);
        cover (active == 3'b010 && rst_n);
        cover (active == 3'b100 && rst_n);
        cover (seen_ch1_no_ch0 && active == 3'b100 && rst_n);
    end
`endif
`ifdef CHECK_cbc
`ifndef JASPER
    (* anyseq *) reg parent, req;
    (* anyseq *) reg [2:0] sw, hw;
`endif
    wire target = parent && req;
`ifdef JASPER
    reg [4:0] stable;
`else
    reg [4:0] stable = 0;
`endif
    always `CRG_F_STEP
        if (!rst_n || target != $past(target)) stable <= 0;
        else if (stable < 30) stable <= stable + 1;
    for (genvar i=0;i<2;i++) begin
        wire [2:0] en;
        wire released, busy, ack;
        crg_cbc #(.SYNC_RST_IP(i!=0),.NUM_CLKS(3)) dut (
            .clk_parent(clk), .por_rst_n(rst_n), .rst_req_n(req), .parent_rst_n(parent),
            .sw_clk_en(sw), .hw_clk_req(hw), .dft_scan_mode(1'b0), .dft_cg_en(1'b0),
            .dft_rst_bypass(1'b0), .dft_rst_n(1'b1), .clk_en_out(en),
            .rst_out_n(released), .cbc_busy(busy), .sw_req_ack(ack));
        always `CRG_F_STEP begin
            if (rst_n && i==0 && $changed(released)) assert (!en);
            if (stable>=30 && target==$past(target)) begin
                assert (!busy && released==target && ack==target);
                if (!target) assert (!en);
            end
            cover (stable==30 && released);
        end
    end
`endif
`ifdef CHECK_sync_div_grp
`ifndef JASPER
    (* anyseq *) reg [15:0] ratio;
    (* anyseq *) reg [3:0] sw, hw;
    (* anyseq *) reg toggle;
`endif
    for (genvar i=0;i<2;i++) begin
        wire [3:0] enabled, out_clk;
        crg_sync_div_grp #(.NUM_CH(4),.DIV_W(4),.MODE_ICG(i!=0)) dut (
            .clk_in(clk), .rst_n(rst_n), .div_ratios(ratio), .sync_upd_tgl(toggle),
            .sw_clk_en(sw), .hw_clk_req(hw), .scan_mode(1'b0), .atspeed_mode(1'b0),
            .scan_en(1'b0), .dft_cg_en(1'b0), .dft_rst_bypass(1'b0), .dft_rst_n(1'b1),
            .clk_en_stat(enabled), .clk_out(out_clk));
        always `CRG_F_STEP begin
            if (rst_n) assert ((out_clk & ~enabled)==0);
            cover (rst_n && !enabled);
        end
    end
`endif
`ifdef CHECK_occ
`ifndef JASPER
    (* anyseq *) reg scan, se, si;
`endif
`ifdef JASPER
    // Sample both gated clocks on the independent harness timebase.
    reg [5:0] low_age;
    always @(posedge gclk) begin
        if (!rst_n) assume (!scan && se);
        if (!rst_n || dut.shift_active) low_age <= 6'd0;
        else if (low_age < 6'd32) low_age <= low_age + 6'd1;
        if (rst_n && $past(rst_n) && $rose(dut.shift_active))
            assume (low_age >= 6'd24);
        if (rst_n) begin
            assert (!(dut.fast_gated && dut.scan_gated));
            cover (dut.fast_gated);
        end
    end
`else
    always @($global_clock) if (!rst_n) assume (!scan && se);
`endif
    crg_occ #(.CAPTURE_PULSES(4)) dut (
        .fast_clk(clk), .scan_clk(scan), .rst_n(rst_n), .scan_mode(1'b1), .atpg_mode(1'b1),
        .atspeed_mode(1'b1), .occ_bypass(1'b0), .scan_en(se), .occ_si(si),
        .dft_rst_bypass(1'b0), .dft_rst_n(1'b1));
`endif
`undef CRG_F_STEP
endmodule
