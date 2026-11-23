// The C5G's SRAM (IS61WV25616BLL-10: 256 K x 16, asynchronous, 10 ns; Terasic's C5G manual, table 3-10) as
// 128 K words of 32 bits: two accesses of 16 bits per word, the low half at the even address.  Every pin is
// driven from a register, and at 50 MHz every edge has at least a whole clock of margin:
//   a read half puts the address out and samples the data two clocks later: 40 ns against the part's 10 ns,
//     which leaves room for the FPGA's output and input delays and the board's traces (about 20 ns at worst
//     with core registers);
//   a write half puts the address and data out, pulls WE low for one clock (20 ns against the 8 ns the part
//     needs) a clock later, and holds the address and data for a clock after WE rises.
// From req to ready: 4 clocks for a word read, 6 for a write.  ready is one clock wide; req must fall the
// clock after it (it may still be high in S_DONE, which ignores it).  The data pins are split (dq_out, dq_oe,
// dq_in): the board's top level makes them bidirectional.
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
    reg [2:0]  state;
    reg        half;
    reg        settle;                                  // a read half's first clock: the data is on its way
    reg [31:0] r_wdata;
    reg [3:0]  r_wstrb;
    initial begin                                       // power-up: the SRAM deselected, the pins not driven
        state = S_IDLE; sram_ce_n = 1'b1; sram_oe_n = 1'b1; sram_we_n = 1'b1; sram_lb_n = 1'b1; sram_ub_n = 1'b1;
        dq_oe = 1'b0; ready = 1'b0; settle = 1'b0;
    end

    always @(posedge clk) begin
        ready <= 1'b0;
        if (rst) begin
            state <= S_IDLE; sram_ce_n <= 1'b1; sram_oe_n <= 1'b1; sram_we_n <= 1'b1; sram_lb_n <= 1'b1;
            sram_ub_n <= 1'b1; dq_oe <= 1'b0; settle <= 1'b0;
        end else case (state)
        S_IDLE: if (req) begin
            r_wdata <= wdata; r_wstrb <= wstrb; half <= 1'b0; settle <= 1'b0;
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
        S_RD: if (!settle) settle <= 1'b1;
            else begin                                  // the address has been out two clocks
                settle <= 1'b0;
                if (!half) begin
                    rdata[15:0] <= dq_in; half <= 1'b1; sram_addr[0] <= 1'b1;
                end else begin
                    rdata[31:16] <= dq_in; sram_oe_n <= 1'b1; sram_ce_n <= 1'b1; sram_lb_n <= 1'b1;
                    sram_ub_n <= 1'b1; ready <= 1'b1; state <= S_DONE;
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
        S_DONE: state <= S_IDLE;
        default: state <= S_IDLE;
        endcase
    end
endmodule
`default_nettype wire
