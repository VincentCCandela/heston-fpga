`timescale 1ns/1ps
// as_quote.v - Avellaneda-Stoikov bid/ask. Matches as_quote() in hft_signals.py.
//
//   s1: gst  = gamma*sigma^2*tau                  (DSP; GS2 is a constant from the laptop)
//   s2: skew = q*gst, half = (gst + C_LOG)/2      (DSP)
//   s3: r    = mid - skew                         (reservation price)
//   s4: bid  = floor(r - half), ask = ceil(r + half), inventory limits
//   s5: changed? (recurrence on the last quote)   only changes go to risk_check
//
// mid_q8 can come straight from obi.v's micro_q8; tau from a down-counter.
module as_quote (
    input  wire               clk,
    input  wire               rst,
    input  wire signed [31:0] gs2_q24,     // gamma*sigma^2*2^24 (from as_params)
    input  wire signed [31:0] clog_q8,     // (2/gamma)ln(1+gamma/k)*2^8 (from as_params)
    input  wire signed [31:0] qmax,        // inventory limit
    input  wire               in_valid,
    input  wire signed [47:0] mid_q8,
    input  wire signed [31:0] q,
    input  wire        [31:0] tau,
    output reg                out_valid,
    output reg  signed [31:0] bid, ask,
    output reg                bid_v, ask_v,
    output reg                changed
);
    // s1
    reg               v1;
    reg signed [63:0] gst1, mid1;
    reg signed [31:0] q1;
    always @(posedge clk) begin
        v1   <= in_valid & ~rst;
        gst1 <= (gs2_q24 * $signed({1'b0, tau})) >>> 16;
        mid1 <= mid_q8;
        q1   <= q;
    end

    // s2
    reg               v2;
    reg signed [63:0] skew2, half2, mid2;
    reg signed [31:0] q2;
    always @(posedge clk) begin
        v2    <= v1 & ~rst;
        skew2 <= q1 * gst1;
        half2 <= (gst1 + clog_q8) >>> 1;
        mid2  <= mid1;
        q2    <= q1;
    end

    // s3
    reg               v3;
    reg signed [63:0] r3, half3;
    reg signed [31:0] q3;
    always @(posedge clk) begin
        v3    <= v2 & ~rst;
        r3    <= mid2 - skew2;
        half3 <= half2;
        q3    <= q2;
    end

    // s4
    reg               v4, bv4, av4;
    reg signed [63:0] bid4, ask4;
    always @(posedge clk) begin
        v4   <= v3 & ~rst;
        bid4 <= (r3 - half3) >>> 8;
        ask4 <= (r3 + half3 + 255) >>> 8;
        bv4  <= q3 <  qmax;
        av4  <= q3 > -qmax;
    end

    // s5
    reg               have;
    reg signed [31:0] last_b, last_a;
    reg               last_bv, last_av;
    wire ch = !have || (bid4[31:0] != last_b) || (ask4[31:0] != last_a)
                    || (bv4 != last_bv) || (av4 != last_av);
    always @(posedge clk) begin
        out_valid <= v4 & ~rst;
        if (rst)
            have <= 1'b0;
        else if (v4) begin
            bid     <= bid4[31:0];
            ask     <= ask4[31:0];
            bid_v   <= bv4;
            ask_v   <= av4;
            changed <= ch;
            if (ch) begin
                last_b <= bid4[31:0]; last_a <= ask4[31:0];
                last_bv <= bv4;       last_av <= av4;
                have    <= 1'b1;
            end
        end
    end
endmodule
