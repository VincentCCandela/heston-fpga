// The C5G's SRAM (IS61WV25616BLL-10: 256 K x 16, asynchronous, 10 ns) as 128 K words of 32 bits: two
// accesses of 16 bits per word, the low half at the even address.  At 50 MHz a read half takes two clocks
// (address out; data in, 20 ns later against a 10 ns access time), a write half three (address and data out;
// WE low for a whole clock against the 8 ns the part needs; WE high again, data held).  ready is one clock wide.
// The data pins are split (dq_out, dq_oe, dq_in): the board's top level makes them bidirectional.
`default_nettype none
module sram_ctrl (
    input  wire        clk,
    input  wire        rst,
    input  wire        req,
    input  wire        we,
    input  wire [16:0] addr,
    input  wire [31:0] wdata,
    input  wire [3:0]  wstrb,
    output reg  [31:0] rdata,
    output reg         ready,
    output reg  [17:0] sram_addr,
    output reg  [15:0] dq_out,
    output reg         dq_oe,
    input  wire [15:0] dq_in,
    output reg         sram_ce_n,
    output reg         sram_oe_n,
    output reg         sram_we_n,
    output reg         sram_lb_n,
    output reg         sram_ub_n
);
    localparam [2:0] S_IDLE = 3'd0, S_RD = 3'd1, S_WA = 3'd2, S_WP = 3'd3, S_WH = 3'd4, S_DONE = 3'd5;
    reg [2:0] state;
    reg       half;
    reg       r_we;
    reg [31:0] r_wdata;
    reg [3:0]  r_wstrb;

    always @(posedge clk) begin
        ready <= 1'b0;
        if (rst) begin
            state <= S_IDLE; sram_ce_n <= 1'b1; sram_oe_n <= 1'b1; sram_we_n <= 1'b1; sram_lb_n <= 1'b1;
            sram_ub_n <= 1'b1; dq_oe <= 1'b0;
        end else case (state)
        S_IDLE: if (req) begin
            r_we <= we; r_wdata <= wdata; r_wstrb <= wstrb; half <= 1'b0;
            sram_addr <= {addr, 1'b0};
            sram_ce_n <= 1'b0;
            if (we) begin
                dq_out <= wdata[15:0]; dq_oe <= 1'b1; sram_oe_n <= 1'b1;
                sram_lb_n <= ~wstrb[0]; sram_ub_n <= ~wstrb[1];
                state <= S_WA;
            end else begin
                dq_oe <= 1'b0; sram_oe_n <= 1'b0; sram_lb_n <= 1'b0; sram_ub_n <= 1'b0;
                state <= S_RD;
            end
        end
        S_RD: begin                                     // the address has been out a whole clock
            if (!half) begin
                rdata[15:0] <= dq_in; half <= 1'b1; sram_addr[0] <= 1'b1;
            end else begin
                rdata[31:16] <= dq_in; sram_oe_n <= 1'b1; sram_ce_n <= 1'b1; ready <= 1'b1; state <= S_DONE;
            end
        end
        S_WA: begin sram_we_n <= ~(half ? |r_wstrb[3:2] : |r_wstrb[1:0]); state <= S_WP; end
        S_WP: begin sram_we_n <= 1'b1; state <= S_WH; end
        S_WH: if (!half) begin                          // the second half
                half <= 1'b1; sram_addr[0] <= 1'b1; dq_out <= r_wdata[31:16];
                sram_lb_n <= ~r_wstrb[2]; sram_ub_n <= ~r_wstrb[3];
                state <= S_WA;
            end else begin
                dq_oe <= 1'b0; sram_ce_n <= 1'b1; sram_lb_n <= 1'b1; sram_ub_n <= 1'b1; ready <= 1'b1;
                state <= S_DONE;
            end
        S_DONE: state <= S_IDLE;                        // req is still up this clock: no second access
        default: state <= S_IDLE;
        endcase
    end
endmodule
`default_nettype wire
