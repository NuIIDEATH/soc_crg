`timescale 1ps/1ps
module tb_stress_primitives;
    localparam int N = 5000;
    bit rst_n, fast, scan, se = 1, si, park;
    int half_scan = 2000;
    bit [5:0] done;
    // Let coincident randomized stimulus settle before clock-edge sampling.
    always #500 fast <= !fast;
    initial forever begin
        #(half_scan);
        if (!park) scan = !scan;
    end
    initial begin
        #12001 rst_n = 1;
        wait (&done);
        $display("PASS: %0d transactions per variant", N);
        $finish;
    end
    initial #(64'd10000000000) $fatal(1,"timeout %b",done);

    bit [2:0] sel = 1;
    bit c0,c1,c2;
    wire [2:0] active;
    wire mout;
    always #503 c0 = !c0;
    initial forever begin #(509+$urandom_range(0,12)); c1 = !c1; end
    initial forever begin #(521+$urandom_range(0,16)); c2 = !c2; end
    crg_clk_mux_n #(.NUM_CLK(3)) mux (
        .clk_in({c2,c1,c0}), .rst_n, .sel_1hot(sel),
        .scan_mode(1'b0), .atspeed_mode(1'b0), .dft_rst_bypass(1'b0),
        .dft_rst_n(1'b1), .active_sel(active), .clk_out(mout));
    time last_mux;
    always @(active) if (rst_n) assert ($onehot0(active)) else $fatal(1,"collision %b",active);
    always @(mout) begin
        if (rst_n) assert ($time-last_mux >= 503) else $fatal(1,"mux runt %t",$time-last_mux);
        last_mux = $time;
    end
    initial begin
        #30000;
        for (int i=0;i<N;i++) begin
            if (i%20==0) begin
                // Direct non-zero handover ch1 -> ch2 must never glitch or collide
                sel=2;
                #40000;
                assert (active==2) else $fatal(1,"mux active!=2 got %b",active);
                sel=4;
                #40000;
                assert (active==4) else $fatal(1,"mux active!=4 got %b",active);
            end
            sel=3'(1 << $urandom_range(0,2));
            #($urandom_range(50,3800));
            if (i%11==0) begin
                #40000;
                assert (active==sel) else $fatal(1,"mux active %b != sel %b",active,sel);
            end
        end
        done[0]=1;
    end

    wire oclk, so;
    crg_occ #(.CAPTURE_PULSES(4)) occ (
        .fast_clk(fast), .scan_clk(scan), .rst_n, .scan_mode(1'b1), .atpg_mode(1'b1),
        .atspeed_mode(1'b1), .occ_bypass(1'b0), .scan_en(se), .occ_si(si), .occ_so(so),
        .dft_rst_bypass(1'b0), .dft_rst_n(1'b1), .clk_out(oclk));
    int pulses;
    time last_occ;
    always @(posedge oclk) pulses++;
    always @(oclk) begin
        if (rst_n) assert ($time-last_occ>=500) else $fatal(1,"occ runt");
        last_occ=$time;
    end
    always @(occ.fast_gated or occ.scan_gated)
        assert (!(occ.fast_gated && occ.scan_gated)) else $fatal(1,"occ fast/scan overlap");
    initial begin
        logic [3:0] mask;
        int start;
        #30000;
        for (int i=0;i<N;i++) begin
            half_scan=500*$urandom_range(2,50);
            mask=4'($urandom);
            repeat (2) @(negedge scan);
            for (int b=3;b>=0;b--) begin
                si=mask[b];
                @(negedge scan);
            end
            #1;
            assert (occ.cap_mask_q==mask) else $fatal(1,"occ mask %b != %b",occ.cap_mask_q,mask);
            park=i[0];
            #($urandom_range(1,2*half_scan-2));
            se=0;
            if (scan) @(negedge scan);
            #1 start=pulses;
            mask=occ.cap_mask_q;
            #16000;
            assert (pulses-start==$countones(mask)) else $fatal(1,"capture %b got %d",mask,pulses-start);
            assert (occ.capture_done_q) else $fatal(1,"occ capture_done_q not set");
            #($urandom_range(1,half_scan));
            se=1;
            park=0;
        end
        done[1]=1;
    end

    for (genvar m=0;m<2;m++) begin : variants
        bit req, parent;
        bit [2:0] sw, hw;
        wire [2:0] en, stat;
        wire released, busy, ack;
        crg_cbc #(.SYNC_RST_IP(m!=0),.NUM_CLKS(3)) cbc (
            .clk_parent(fast), .por_rst_n(rst_n), .rst_req_n(req), .parent_rst_n(parent),
            .sw_clk_en(sw), .hw_clk_req(hw), .dft_scan_mode(1'b0), .dft_cg_en(1'b0),
            .dft_rst_bypass(1'b0), .dft_rst_n(1'b1), .clk_en_out(en), .clk_en_stat(stat),
            .rst_out_n(released), .cbc_busy(busy), .sw_req_ack(ack));
        bit [5:0] visited;
        bit was_parked;
        always @(negedge fast) if (rst_n) visited[cbc.state_q]=1;
        always @(released) if (rst_n && m==0) assert (en==0) else $fatal(1,"cbc async en!=0 on rst edge");
        always @(negedge fast) if (rst_n) begin
            if (m==1 && cbc.state_q==0) assert (&en) else $fatal(1,"cbc sync_clkon en!=all1 in reset");
            // Busy reflects the preceding FSM sample.
            if (was_parked) assert (!busy) else $fatal(1,"cbc busy stuck while parked");
            was_parked = cbc.state_q==5;
            if (was_parked) assert (en==0 && !released && !ack) else $fatal(1,"cbc parked state invariant");
            if (!done[m+2]) begin sw=3'($urandom); hw=3'($urandom); end
        end
        initial begin
            #30000;
            repeat (N) begin
                req=0;
                #($urandom_range(1,3700)) parent=0;
                #($urandom_range(1,8000)) req=1;
                #($urandom_range(1,2400)) parent=1;
                #($urandom_range(1,11500)) req=0;
                #18000;
                assert (!released && !ack && !busy && en==0) else $fatal(1,"cbc reset assert settle failed");
                req=1;
                #18000;
                assert (released && ack && !busy) else $fatal(1,"cbc reset release settle failed");
            end
            assert (visited == (m==0 ? 6'b111101 : 6'b101111)) else $fatal(1,"cbc visited=%b",visited);
            done[m+2]=1;
        end

        bit [15:0] ratios=16'h1111;
        bit [3:0] gates=15, requests;
        bit update;
        wire upd_ack, pending;
        wire [3:0] out_clk, enabled, tick;
        crg_sync_div_grp #(.MODE_ICG(m!=0), .NUM_CH(4), .DIV_W(4)) grp (
            .clk_in(fast), .rst_n, .div_ratios(ratios), .sync_upd_tgl(update),
            .sw_clk_en(gates), .hw_clk_req(requests), .scan_mode(1'b0), .atspeed_mode(1'b0),
            .scan_en(1'b0), .dft_cg_en(1'b0), .upd_ack_tgl(upd_ack), .grp_busy(pending),
            .clk_en_pulse(tick), .clk_out(out_clk), .clk_en_stat(enabled),
            .dft_rst_bypass(1'b0), .dft_rst_n(1'b1));
        time rise [4];
        always @(upd_ack) if (rst_n) begin
            // The ICG opens on the parent rising edge after pulse_q is loaded.
            if (m==1) #1000;
            #1;
            for (int k=0;k<4;k++) assert (rise[k]==$time-1)
                else $fatal(1,"unaligned mode %d lane %d last %t",m,k,rise[k]);
        end
        for (genvar j=0;j<4;j++) begin : check_width
            always @(posedge out_clk[j]) begin
                rise[j]=$time;
                #1;
                if (rst_n) assert (enabled[j]) else $fatal(1,"edge while stopped");
            end
            time prev_edge;
            always @(out_clk[j]) begin
                if (rst_n) assert ($time-prev_edge>=500) else $fatal(1,"divider runt");
                prev_edge=$time;
            end
            always @(negedge fast) if (rst_n && !enabled[j]) assert (!out_clk[j]) else $fatal(1,"sync_div clk high while disabled");
        end
        initial begin
            #30000;
            repeat (N) begin
                for (int k=0;k<4;k++) ratios[4*k+:4]=4'($urandom_range(1,8));
                #($urandom_range(1,999));
                update=!update;
                do @(posedge fast); while (grp.do_atomic_upd !== 1'b1);
                #1;  // Sample after the commit NBA, before the next parent edge.
                assert (upd_ack == update && (&tick)) else $fatal(1, "missing atomic update");
                // In ICG mode the alignment monitor checks the following rising edge.
                @(posedge fast);
                #2;
                #($urandom_range(1, 496));
                gates=4'($urandom);
                requests=4'($urandom);
                #12000;
                assert (enabled==(gates|requests)) else $fatal(1,"sync_div enabled %b != %b",enabled,(gates|requests));
                gates=15; requests=0;
                #12000;
            end
            done[m+4]=1;
        end
    end
endmodule
