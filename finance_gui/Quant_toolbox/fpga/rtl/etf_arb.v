`timescale 1ns/1ps
// etf_arb.v - ETF vs basket. Matches etf_arb() in hft_signals.py.
//
// One message per clock: either a holding's new mid (is_etf=0, idx) or the ETF's mid.
//   s1: read-first RAM: old mid out, new mid in, in the same clock
//   s2: delta = w * (new - old)                        (DSP)
//   s3: nav += delta, etf <= px                        (state update: both in ONE stage)
//   s4: basis = etf*DIV - nav - CASH, compare           (DSP)
//
// Two hazards and how they're avoided:
//  * Same holding twice in a row: the RAM is written in s1, the stage that
//    reads it, so the next message always reads the newest value.
//  * nav and etf are both updated in s3 and both read in s4. If etf were
//    updated earlier (s2), message n would see message n+1's ETF price.
module etf_arb #(
    parameter               NH   = 16,
    parameter               IW   = 4
)(
    input  wire               clk,
    input  wire               rst,          // also clears prices and weights
    input  wire signed [31:0] div,
    input  wire signed [63:0] cash,
    input  wire signed [63:0] th,
    // weight load port (use before trading)
    input  wire               w_we,
    input  wire      [IW-1:0] w_idx,
    input  wire        [31:0] w_data,
    // market data
    input  wire               in_valid,
    input  wire               is_etf,
    input  wire      [IW-1:0] idx,
    input  wire        [31:0] px,
    output reg                out_valid,
    output reg  signed [63:0] basis,
    output reg                buy,
    output reg                sell
);
    reg [31:0] mid_ram [0:NH-1];
    reg [31:0] w_ram   [0:NH-1];
    integer i;
    initial for (i = 0; i < NH; i = i + 1) begin mid_ram[i] = 0; w_ram[i] = 0; end

    // Cleared in one clock on rst, so these are flip-flops, not block RAM (16 x 32 bits each: small).
    always @(posedge clk)
        if (rst) for (i = 0; i < NH; i = i + 1) w_ram[i] <= 0;
        else if (w_we) w_ram[w_idx] <= w_data;

    // ---------------- s1: read-first RAM ----------------
    reg               v1, e1;
    reg signed [32:0] px1, old1, w1;
    always @(posedge clk) begin
        v1   <= in_valid & ~rst;
        e1   <= is_etf;
        px1  <= $signed({1'b0, px});
        old1 <= $signed({1'b0, mid_ram[idx]});   // value BEFORE this clock's write
        w1   <= $signed({1'b0, w_ram[idx]});
        if (rst)
            for (i = 0; i < NH; i = i + 1) mid_ram[i] <= 0;
        else if (in_valid && !is_etf)
            mid_ram[idx] <= px;
    end

    // ---------------- s2: delta ----------------
    reg               v2, e2;
    reg signed [32:0] px2;
    reg signed [63:0] delta2;
    always @(posedge clk) begin
        v2     <= v1 & ~rst;
        e2     <= e1;
        px2    <= px1;
        delta2 <= e1 ? 64'sd0 : w1 * (px1 - old1);
    end

    // ---------------- s3: state ----------------
    reg               v3;
    reg signed [63:0] nav, etf;
    always @(posedge clk) begin
        v3 <= v2 & ~rst;
        if (rst) begin
            nav <= 0;
            etf <= 0;
        end else if (v2) begin
            nav <= nav + delta2;
            if (e2) etf <= px2;
        end
    end

    // ---------------- s4: basis and decision ----------------
    wire signed [63:0] basis_c = etf * div - nav - cash;
    always @(posedge clk) begin
        out_valid <= v3 & ~rst;
        basis     <= basis_c;
        sell      <= basis_c >  th;
        buy       <= basis_c < -th;
    end
endmodule
