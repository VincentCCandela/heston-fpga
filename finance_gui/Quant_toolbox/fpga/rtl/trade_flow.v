`timescale 1ns/1ps
// trade_flow.v - signed trade volume over a sliding window of NB time buckets.
// Matches trade_flow() in hft_signals.py.
//
//   s1: signed volume sv (+qty if a resting SELL was hit, i.e. a buyer crossed)
//   s2: bucket update + running sum      (recurrence: one clock)
//   s3: threshold compare
//
// tick comes from a free-running timer: one pulse every W/NB.
module trade_flow #(
    parameter               NB = 16,          // must be a power of two
    parameter               BW = 4            // log2(NB)
)(
    input  wire               clk,
    input  wire               rst,             // also clears the buckets
    input  wire signed [63:0] th,
    input  wire               in_valid,
    input  wire               tick,
    input  wire               ex_valid,
    input  wire        [31:0] qty,
    input  wire               resting_sell,
    output reg                out_valid,
    output reg                up, down,
    output reg  signed [63:0] flow_o
);
    reg signed [63:0] bucket [0:NB-1];     // small: LUT RAM
    integer i;
    initial for (i = 0; i < NB; i = i + 1) bucket[i] = 0;

    // s1
    reg               v1, t1;
    reg signed [63:0] sv1;
    always @(posedge clk) begin
        v1  <= in_valid & ~rst;
        t1  <= tick;
        sv1 <= !ex_valid    ? 64'sd0 :
               resting_sell ?  $signed({32'd0, qty}) :
                              -$signed({32'd0, qty});
    end

    // s2
    reg        [BW-1:0] head;              // oldest bucket
    wire       [BW-1:0] cur = head - 1'b1; // bucket being filled (wraps)
    reg signed [63:0]   flow;
    reg                 v2;
    always @(posedge clk) begin
        v2 <= v1 & ~rst;
        if (rst) begin
            head <= 0;
            flow <= 0;
            for (i = 0; i < NB; i = i + 1) bucket[i] <= 0;
        end else if (v1) begin
            if (t1) begin                  // expire oldest, reuse it as the new bucket
                flow         <= flow - bucket[head] + sv1;
                bucket[head] <= sv1;
                head         <= head + 1'b1;
            end else begin
                flow         <= flow + sv1;
                bucket[cur]  <= bucket[cur] + sv1;
            end
        end
    end

    // s3
    always @(posedge clk) begin
        out_valid <= v2 & ~rst;
        flow_o    <= flow;
        up        <= flow >  th;
        down      <= flow < -th;
    end
endmodule
