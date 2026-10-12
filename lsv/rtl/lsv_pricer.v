// Prices from the marginal (lsv/model/lsv_fixed.py node_prices, quote_price), bit for bit.
//
//   nodes   acc_i = S0_0 + .. + S0_i (below row i+1),  above_i = total - acc_i
//           tP_i = de_i (x) acc_i,  tC_i = de_i (x) above_i            i = 0 .. 254, lf_prod to PRF fraction bits
//           P_i = tP_0 + .. + tP_(i-1),  C_i = TC - (tC_0 + .. + tC_(i-1)),  TC = tC_0 + .. + tC_254
//   quotes  v = rnd(w0 s_i0 + w1 s_(i0+1) + w2 s_(i0+2) + w3 s_(i0+3), QWF + PRF - RESF), s = C (a call) or
//           P (a put), clamped to [0, 2^32 - 1]; a mass quote: v = rnd(total, DF - RESF), clamped
//
// The nodes take a row a clock (about 265 clocks), then 10 clocks a quote.  The sums are exact (no word here
// can overflow: |P|, |C| < 2^46).
`include "lsv_defs.vh"
`default_nettype none
module lsv_pricer (
    input  wire                 clk,
    input  wire                 rst,
    input  wire                 start,
    input  wire [9:0]           qs,             // the quotes qs .. qs + qn - 1
    input  wire [9:0]           qn,
    input  wire signed [55:0]   tot_s0,
    // the row sums (1-clock read): S0 = rs[100:54]
    output reg  [7:0]           rs_addr,
    input  wire [100:0]         rs,
    // the grid ROM's row (1-clock read): de = rom[36:0]
    output wire [7:0]           rom_addr,
    input  wire [221:0]         rom,
    // the quotes (1-clock read): {mass, call, i0[7:0], w0, w1, w2, w3}
    output reg  [9:0]           q_addr,
    input  wire [117:0]         q_data,
    // the results
    output reg                  res_we,
    output reg  [9:0]           res_addr,
    output reg  [31:0]          res_data,
    output wire                 busy,
    output reg                  sat             // a product saturated (sticky until start)
);
    localparam DF = `LSV_DF, PRF = `LSV_PRF, QWF = `LSV_QWF, RESF = `LSV_RESF;
    localparam SHQ = QWF + PRF - RESF;
    localparam NW = 52;                         // P, C words
    localparam signed [9:0] SB = DF - PRF;
    initial begin rs_addr = 8'd0; q_addr = 10'd0; res_we = 1'b0; res_addr = 10'd0; res_data = 32'd0; sat = 1'b0; end

    localparam [1:0] PH_IDLE = 2'd0, PH_NODE = 2'd1, PH_QUOTE = 2'd2;
    reg [1:0] ph = PH_IDLE;
    reg [8:0] cnt = 9'd0;
    reg [3:0] stp = 4'd0;
    reg [9:0] q = 10'd0, qend = 10'd0;
    assign busy = (ph != PH_IDLE);
    assign rom_addr = rs_addr;

    // ---- nodes: products of row i at the clock after its read ------------------------------------------
    reg              rv1 = 1'b0;                 // a row's S0 and de are on the read ports
    reg [7:0]        ri1 = 8'd0;
    reg signed [55:0] acc = 56'sd0;
    wire signed [46:0] s0 = rs[100:54];
    wire signed [55:0] acc_n = acc + s0;
    wire signed [55:0] abv_n = tot_s0 - acc_n;
    wire signed [62:0] tp, tc;
    wire sp, scn;
    lf_prod #(.DW(56)) u_tp (.clk(clk), .cm(rom[36:10]), .ce(rom[9:0]), .d(acc_n), .sb(SB), .y(tp), .sat(sp));
    lf_prod #(.DW(56)) u_tc (.clk(clk), .cm(rom[36:10]), .ce(rom[9:0]), .d(abv_n), .sb(SB), .y(tc), .sat(scn));
    wire rv6;
    wire [7:0] ri6;
    delay_line #(.W(9), .N(5)) d_r6 (.clk(clk), .d({rv1, ri1}), .q({rv6, ri6}));
    reg signed [NW-1:0] pacc = 0, cacc = 0;
    wire signed [NW-1:0] pacc_n = pacc + tp[NW-1:0];
    wire signed [NW-1:0] cacc_n = cacc + tc[NW-1:0];
    // P and the prefix sums of tC, address = row
    reg              pw_we = 1'b0;
    reg  [7:0]       pw_addr = 8'd0;
    reg  [2*NW-1:0]  pw_data = 0;
    reg  [7:0]       pr_addr;
    wire [2*NW-1:0]  pr_q;
    ram_sdp #(.DW(2 * NW), .AW(8)) u_pc (.clk(clk), .we(pw_we), .waddr(pw_addr), .wdata(pw_data), .raddr(pr_addr),
                                         .rdata(pr_q));
    reg signed [NW-1:0] tcs = 0;                 // TC

    // ---- quotes ---------------------------------------------------------------------------------------
    reg              qc = 1'b0, qm = 1'b0;
    reg  [7:0]       qi0 = 8'd0;
    reg  signed [26:0] qw0 = 0, qw1 = 0, qw2 = 0, qw3 = 0;
    wire signed [NW-1:0] p_src = pr_q[2*NW-1:NW];
    wire signed [NW-1:0] c_src = tcs - pr_q[NW-1:0];
    reg  signed [26:0]  mw;
    reg  signed [NW-1:0] ms;
    wire signed [NW+26:0] mp;
    mul_pipe #(.AW(27), .BW(NW)) u_m (.clk(clk), .a(mw), .b(ms), .p(mp));
    reg signed [NW+28:0] qacc = 0;
    wire signed [NW+28:0] qacc_n = ((stp == 4'd5) ? $signed({(NW+29){1'b0}}) : qacc) + mp;
    wire signed [NW+28:0] qv = (qacc + ($signed({{(NW+28){1'b0}}, 1'b1}) <<< (SHQ - 1))) >>> SHQ;
    wire [31:0] qres = (qv < 0) ? 32'd0 : (qv > $signed({{(NW-3){1'b0}}, 32'hFFFFFFFF})) ? 32'hFFFFFFFF : qv[31:0];
    // a mass quote: the total
    localparam SHM = DF - RESF;
    wire signed [55:0] mv = (tot_s0 + $signed({{55{1'b0}}, 1'b1} <<< (SHM - 1))) >>> SHM;
    wire [31:0] mres = (mv < 0) ? 32'd0 : (mv > $signed({24'd0, 32'hFFFFFFFF})) ? 32'hFFFFFFFF : mv[31:0];
    always @(*) begin
        mw = 27'sd0;
        ms = {NW{1'b0}};
        case (stp)
            4'd2: begin mw = qw0; ms = qc ? c_src : p_src; end
            4'd3: begin mw = qw1; ms = qc ? c_src : p_src; end
            4'd4: begin mw = qw2; ms = qc ? c_src : p_src; end
            4'd5: begin mw = qw3; ms = qc ? c_src : p_src; end
            default: ;
        endcase
        pr_addr = qi0;
        case (stp)
            4'd2: pr_addr = qi0 + 8'd1;
            4'd3: pr_addr = qi0 + 8'd2;
            4'd4: pr_addr = qi0 + 8'd3;
            default: pr_addr = (stp == 4'd1) ? q_data[115:108] : qi0;
        endcase
    end

    always @(posedge clk) begin
        res_we <= 1'b0;
        pw_we  <= 1'b0;
        rv1    <= 1'b0;
        if (rst) begin
            ph <= PH_IDLE;
        end else case (ph)
            PH_IDLE: if (start) begin
                ph <= PH_NODE; cnt <= 9'd0; rs_addr <= 8'd0; acc <= 56'sd0; pacc <= 0; cacc <= 0; sat <= 1'b0;
                q <= qs; qend <= qs + qn;
                pw_we <= 1'b1; pw_addr <= 8'd0; pw_data <= 0;          // P_0 = 0, prefix 0 = 0
            end
            PH_NODE: begin
                // reads of rows 0 .. 254, one a clock; then wait for the last products
                if (cnt < 9'd255) begin
                    rv1 <= 1'b1; ri1 <= cnt[7:0];
                    rs_addr <= cnt[7:0] + 8'd1;
                end
                if (rv1) acc <= acc_n;
                cnt <= cnt + 9'd1;
                if (cnt == 9'd263) begin
                    ph <= PH_QUOTE; stp <= 4'd0; tcs <= cacc;
                    q_addr <= q;
                    if (q == qend) ph <= PH_IDLE;
                end
            end
            PH_QUOTE: begin
                stp <= stp + 4'd1;
                case (stp)
                    4'd1: begin
                        qm <= q_data[117]; qc <= q_data[116]; qi0 <= q_data[115:108];
                        qw0 <= q_data[107:81]; qw1 <= q_data[80:54]; qw2 <= q_data[53:27]; qw3 <= q_data[26:0];
                    end
                    4'd5, 4'd6, 4'd7, 4'd8: qacc <= qacc_n;
                    4'd9: begin
                        res_we <= 1'b1; res_addr <= q; res_data <= qm ? mres : qres;
                        stp <= 4'd0;
                        q <= q + 10'd1;
                        q_addr <= q + 10'd1;
                        if (q + 10'd1 == qend) ph <= PH_IDLE;
                    end
                    default: ;
                endcase
            end
            default: ph <= PH_IDLE;
        endcase
        // the products of a row: P and the prefix of tC at the next row's address
        if (rv6) begin
            pacc <= pacc_n;
            cacc <= cacc_n;
            pw_we <= 1'b1; pw_addr <= ri6 + 8'd1; pw_data <= {pacc_n, cacc_n};
            if (sp | scn) sat <= 1'b1;
        end
    end
endmodule
`default_nettype wire
