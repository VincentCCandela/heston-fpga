// Three unsigned fixed-point dividers sharing one denominator, fully
// pipelined (one result set per clock).
//
//   q_k = floor( n_k * 2^SH / d ),   k = 1..3,   QW-bit unsigned
//
// Restoring division, one quotient bit per stage, most significant first.
// With Dp = d << (QW - 1 - SH) the first stage compares n against Dp and
// every later stage doubles the partial remainder first, so the result is
// floor(n * 2^(QW-1) / Dp) = floor(n * 2^SH / d).  If a quotient needs more
// than QW bits it saturates to all ones and ovf is raised for that result.
//
// Latency: QW + 2 clocks (input register, QW stages, output register).
// Operands must satisfy NW <= DW + (QW - 1 - SH) + 1 so the partial
// remainder fits (checked at elaboration in simulation).
`default_nettype none
module div3_pipe #(
    parameter NW  = 48,      // numerator width
    parameter DW  = 46,      // denominator width
    parameter QW  = 32,      // quotient width
    parameter SH  = 28,      // quotient = n * 2^SH / d
    parameter TGW = 8        // width of the tag carried with each request
) (
    input  wire            clk,
    input  wire            in_valid,
    input  wire [TGW-1:0]  in_tag,
    input  wire [NW-1:0]   n1,
    input  wire [NW-1:0]   n2,
    input  wire [NW-1:0]   n3,
    input  wire [DW-1:0]   d,
    output reg             out_valid,
    output reg  [TGW-1:0]  out_tag,
    output reg  [QW-1:0]   q1,
    output reg  [QW-1:0]   q2,
    output reg  [QW-1:0]   q3,
    output reg             ovf
);
    localparam PS = QW - 1 - SH;          // pre-shift of the denominator
    localparam PW = DW + PS;              // width of Dp
    localparam RW = PW + 1;               // partial remainder: < 2*Dp

`ifndef SYNTHESIS
    initial if (NW > RW) begin
        $display("div3_pipe: NW=%0d too wide for DW=%0d, QW=%0d, SH=%0d", NW, DW, QW, SH);
        $finish;
    end
`endif

    // stage registers; index 0 is the input register
    reg [RW-1:0]  r1 [0:QW];
    reg [RW-1:0]  r2 [0:QW];
    reg [RW-1:0]  r3 [0:QW];
    reg [PW-1:0]  dp [0:QW];
    reg [QW-1:0]  a1 [0:QW];
    reg [QW-1:0]  a2 [0:QW];
    reg [QW-1:0]  a3 [0:QW];
    reg [2:0]     of [0:QW];
    reg           vl [0:QW];
    reg [TGW-1:0] tg [0:QW];

    integer k;
    initial begin
        for (k = 0; k <= QW; k = k + 1) begin
            r1[k] = {RW{1'b0}}; r2[k] = {RW{1'b0}}; r3[k] = {RW{1'b0}};
            dp[k] = {PW{1'b0}};
            a1[k] = {QW{1'b0}}; a2[k] = {QW{1'b0}}; a3[k] = {QW{1'b0}};
            of[k] = 3'b000; vl[k] = 1'b0; tg[k] = {TGW{1'b0}};
        end
        out_valid = 1'b0; out_tag = {TGW{1'b0}};
        q1 = {QW{1'b0}}; q2 = {QW{1'b0}}; q3 = {QW{1'b0}}; ovf = 1'b0;
    end

    wire [PW:0] d_x2 = {d, {(PS+1){1'b0}}};          // 2*Dp : overflow threshold

    always @(posedge clk) begin
        // input register
        r1[0] <= {{(RW-NW){1'b0}}, n1};
        r2[0] <= {{(RW-NW){1'b0}}, n2};
        r3[0] <= {{(RW-NW){1'b0}}, n3};
        dp[0] <= {d, {PS{1'b0}}};
        a1[0] <= {QW{1'b0}};
        a2[0] <= {QW{1'b0}};
        a3[0] <= {QW{1'b0}};
        of[0] <= { ({1'b0, n3} >= d_x2), ({1'b0, n2} >= d_x2), ({1'b0, n1} >= d_x2) };
        vl[0] <= in_valid;
        tg[0] <= in_tag;
    end

    genvar s;
    generate
        for (s = 0; s < QW; s = s + 1) begin : st
            // stage 0 compares the remainder as is, later stages double it first
            wire [RW:0] x1 = (s == 0) ? {1'b0, r1[s]} : {r1[s], 1'b0};
            wire [RW:0] x2 = (s == 0) ? {1'b0, r2[s]} : {r2[s], 1'b0};
            wire [RW:0] x3 = (s == 0) ? {1'b0, r3[s]} : {r3[s], 1'b0};
            wire [RW+1:0] y1 = {1'b0, x1} - {{(RW+2-PW){1'b0}}, dp[s]};
            wire [RW+1:0] y2 = {1'b0, x2} - {{(RW+2-PW){1'b0}}, dp[s]};
            wire [RW+1:0] y3 = {1'b0, x3} - {{(RW+2-PW){1'b0}}, dp[s]};
            wire g1 = ~y1[RW+1];                      // x >= Dp
            wire g2 = ~y2[RW+1];
            wire g3 = ~y3[RW+1];
            always @(posedge clk) begin
                r1[s+1] <= g1 ? y1[RW-1:0] : x1[RW-1:0];
                r2[s+1] <= g2 ? y2[RW-1:0] : x2[RW-1:0];
                r3[s+1] <= g3 ? y3[RW-1:0] : x3[RW-1:0];
                a1[s+1] <= {a1[s][QW-2:0], g1};
                a2[s+1] <= {a2[s][QW-2:0], g2};
                a3[s+1] <= {a3[s][QW-2:0], g3};
                dp[s+1] <= dp[s];
                of[s+1] <= of[s];
                vl[s+1] <= vl[s];
                tg[s+1] <= tg[s];
            end
        end
    endgenerate

    always @(posedge clk) begin
        out_valid <= vl[QW];
        out_tag   <= tg[QW];
        q1  <= of[QW][0] ? {QW{1'b1}} : a1[QW];
        q2  <= of[QW][1] ? {QW{1'b1}} : a2[QW];
        q3  <= of[QW][2] ? {QW{1'b1}} : a3[QW];
        ovf <= vl[QW] & (|of[QW]);
    end
endmodule
`default_nettype wire
