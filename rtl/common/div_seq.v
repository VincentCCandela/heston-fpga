// Sequential unsigned restoring divider: quo = floor(num / den), one
// dividend bit per clock.  start is a pulse; done pulses NW+1 clocks later
// and quo/rem hold until the next start.  den = 0 gives quo = all ones.
`default_nettype none
module div_seq #(
    parameter NW = 72,
    parameter DW = 40
) (
    input  wire          clk,
    input  wire          rst,
    input  wire          start,
    input  wire [NW-1:0] num,
    input  wire [DW-1:0] den,
    output reg           busy,
    output reg           done,
    output reg  [NW-1:0] quo
);
    reg [NW-1:0]         sh;       // remaining dividend bits
    reg [DW:0]           rem;      // partial remainder (< 2*den)
    reg [DW-1:0]         den_r;
    reg [$clog2(NW+1)-1:0] cnt;

    wire [DW:0]  r_shift = {rem[DW-1:0], sh[NW-1]};
    wire [DW+1:0] r_sub  = {1'b0, r_shift} - {2'b00, den_r};
    wire         ge      = ~r_sub[DW+1];

    initial begin busy = 1'b0; done = 1'b0; quo = {NW{1'b0}}; sh = {NW{1'b0}}; rem = 0; den_r = 0; cnt = 0; end

    always @(posedge clk) begin
        done <= 1'b0;
        if (rst) begin
            busy <= 1'b0;
        end else if (start) begin
            busy  <= 1'b1;
            sh    <= num;
            den_r <= den;
            rem   <= {(DW+1){1'b0}};
            quo   <= {NW{1'b0}};
            cnt   <= NW[$clog2(NW+1)-1:0];
        end else if (busy) begin
            rem <= ge ? r_sub[DW:0] : r_shift;
            quo <= {quo[NW-2:0], ge};
            sh  <= {sh[NW-2:0], 1'b0};
            cnt <= cnt - 1'b1;
            if (cnt == 1) begin
                busy <= 1'b0;
                done <= 1'b1;
            end
        end
    end
endmodule
`default_nettype wire
