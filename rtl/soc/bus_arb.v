// Two masters on the engines' register bus: the USB link's interpreter (bus_bridge.v) and the board's processor
// (soc.v).  The interpreter's accesses are one clock each and always go through; the processor's take any clock
// the interpreter leaves free (gnt), and it holds its request until then.  Read data goes to both: each takes
// it the clock after its own read.
`default_nettype none
module bus_arb (
    input  wire        b_we,
    input  wire        b_re,
    input  wire [15:0] b_addr,
    input  wire [31:0] b_wdata,
    input  wire        s_we,
    input  wire        s_re,
    input  wire [15:0] s_addr,
    input  wire [31:0] s_wdata,
    output wire        s_gnt,
    output wire        we,
    output wire        re,
    output wire [15:0] addr,
    output wire [31:0] wdata
);
    wire b = b_we | b_re;
    assign s_gnt = (s_we | s_re) & ~b;
    assign we    = b ? b_we : s_we;
    assign re    = b ? b_re : s_re;
    assign addr  = b ? b_addr : (s_we | s_re) ? s_addr : b_addr;
    assign wdata = b ? b_wdata : s_wdata;
endmodule
`default_nettype wire
