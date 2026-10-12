// The smile pieces of the rows (lsv/model/lfp.py gather): for each row, the last piece of an expiry's smile
// whose knot is at or below the row's x = 2 (x/2), found by walking the rows and the pieces upward together;
// the piece's knot and cubic {t, p0, p1, p2, p3} (LF, widened from the host's words) go to the per-row RAM that
// the LF processor's SMILE program reads.
//
// The expiry's words (smile RAM, address {e, w}): w = 5 the number of pieces n, 8 + 5 j + 0 .. 4 piece j.
//
//   G_N        read n
//   G_P        load piece j: its five words, then the next piece's knot (7 clocks)
//   G_RA, G_RC a row: read its x, then either write the row (x below the next knot, or no next piece) or move
//              to the next piece and load it (the same row again)
//
// Clocks (busy): 2 + 7 (1 + a) + 2 (256 + a), a = the moves to a next piece.
`include "lsv_defs.vh"
`default_nettype none
module lsv_gather (
    input  wire          clk,
    input  wire          rst,
    input  wire          start,
    input  wire [3:0]    e,
    output wire          busy,
    // the smile RAM (1-clock read)
    output reg  [11:0]   sm_addr,
    input  wire [31:0]   sm_q,
    // the grid ROM (1-clock read): x/2 of a row
    output reg  [7:0]    rom_row,
    input  wire [36:0]   xh,
    // the rows' pieces
    output reg           nd_we,
    output reg  [7:0]    nd_row,
    output reg  [184:0]  nd_data
);
    localparam [36:0] LF_ZERO = `LSV_ZERO;
    initial begin nd_we = 1'b0; nd_row = 8'd0; nd_data = 185'd0; end
    // host float word -> LF (lfloat.from_host_word)
    function [36:0] widen;
        input [31:0] w;
        reg signed [23:0] m;
        reg signed [7:0]  ee;
        begin
            m  = w[31:8];
            ee = w[7:0];
            widen = (m == 24'sd0) ? LF_ZERO : {m, 3'b000, $signed({{2{ee[7]}}, ee}) - 10'sd3};
        end
    endfunction

    localparam [2:0] G_IDLE = 3'd0, G_N = 3'd1, G_P = 3'd2, G_RA = 3'd3, G_RC = 3'd4, G_DONE = 3'd5;
    reg [2:0]   st = G_IDLE;
    reg [3:0]   ee_r = 4'd0;
    reg [5:0]   n = 6'd0, j = 6'd0;
    reg [2:0]   k = 3'd0;                        // G_P: the word being read
    reg [8:0]   i = 9'd0;
    reg [36:0]  cur [0:4];
    reg [36:0]  tn = 37'd0;
    integer z;
    initial for (z = 0; z < 5; z = z + 1) cur[z] = 37'd0;
    assign busy = (st != G_IDLE);

    // the RAM and ROM addresses this clock (their words come the clock after)
    wire [7:0] wj = 8'd8 + 8'd5 * {2'b00, j} + {5'd0, k};      // piece j's word k (k = 5: the next knot)
    always @(*) begin
        sm_addr = {ee_r, 8'd5};
        if (st == G_P) sm_addr = {ee_r, wj};
        rom_row = i[7:0];
    end
    // x = 2 (x/2) of the row read the clock before; is it below the next knot?
    wire [36:0] x = (xh[36:10] == 27'd0) ? LF_ZERO : {xh[36:10], xh[9:0] + 10'd1};
    wire below;
    lf_lt u_lt (.am(x[36:10]), .ae(x[9:0]), .bm(tn[36:10]), .be(tn[9:0]), .lt(below));
    wire adv = ({1'b0, j} + 7'd1 < {1'b0, n}) && !below;

    always @(posedge clk) begin
        nd_we <= 1'b0;
        if (rst) begin
            st <= G_IDLE;
        end else case (st)
            G_IDLE: if (start) begin ee_r <= e; j <= 6'd0; i <= 9'd0; st <= G_N; end
            G_N: begin st <= G_P; k <= 3'd0; end            // n is read at this clock's address
            G_P: begin
                if (k == 3'd0) n <= sm_q[5:0];               // the word read in G_N (first G_P clock)
                else if (k <= 3'd5) cur[k - 3'd1] <= widen(sm_q);
                if (k == 3'd6) tn <= widen(sm_q);
                k <= k + 3'd1;
                if (k == 3'd6) st <= G_RA;
            end
            G_RA: st <= G_RC;                                // the row's x is read
            G_RC: begin
                if (adv) begin                               // the next piece (G_P's first clock re-reads
                    j <= j + 6'd1;                           // n, which this clock's address gives)
                    k <= 3'd0;
                    st <= G_P;
                end else begin
                    nd_we   <= 1'b1;
                    nd_row  <= i[7:0];
                    nd_data <= {cur[0], cur[1], cur[2], cur[3], cur[4]};
                    i <= i + 9'd1;
                    st <= (i == 9'd255) ? G_DONE : G_RA;
                end
            end
            G_DONE: st <= G_IDLE;
            default: st <= G_IDLE;
        endcase
    end
endmodule
`default_nettype wire
