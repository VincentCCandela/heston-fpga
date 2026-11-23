// A double-precision floating-point unit on PicoRV32's coprocessor port (PCPI), for the board's processor
// (rtl/soc/soc.v): Berkeley HardFloat's adder, multiplier, divider and square root, comparison and conversions
// (rtl/third_party/hardfloat), IEEE 754 binary64, round to nearest even (conversions to integers toward zero).
// sw/fpu.c puts it behind the compiler's soft-float calls (__adddf3, __muldf3, ...), so C stays plain C.
//
// Custom-0 instructions (opcode 0001011), R-type:
//   funct3 0  FA    A = {rs2, rs1}                                  rd not written
//   funct3 1  FOP   the operation funct7 on A and B = {rs2, rs1}    rd = the result's low word, or a 32-bit result
//   funct3 2  FHI   rd = the last 64-bit result's high word
// Operations (funct7):
//   0 A + B     1 A - B     2 A * B     3 A / B     4 sqrt A
//   5 compare A, B: rd = {28'b0, unordered, gt, eq, lt}
//   6 int32 rs1 -> double     7 uint32 rs1 -> double     8 int64 {rs2, rs1} -> double     9 uint64 -> double
//   10 A -> int32 in rd       11 A -> uint32 in rd       12 A -> int64 (FHI: high word)   13 A -> uint64
//   14 float rs1 -> double    15 A -> float in rd
// Out of range, conversions to integers saturate (NaN to the largest), as RISC-V's fcvt does; NaNs come out as
// RISC-V's canonical one.  Timing: the inputs and the operation are registered, the result is taken LAT + 1
// clocks later (a multicycle path, quartus/heston_c5g.sdc); the divider and square root take one bit a clock.
// NARROW = 1 leaves out operations 8, 9, 12 .. 15 (64-bit integers, single precision): sw/fpu.c built with
// FPU_NARROW leaves those to libgcc's exact soft-float routines (the LSV build: room for the engine).
`include "HardFloat_consts.vi"
`default_nettype none
module fpu #(
    parameter LAT = 3,
    parameter NARROW = 0
) (
    input  wire        clk,
    input  wire        resetn,
    input  wire        pcpi_valid,
    input  wire [31:0] pcpi_insn,
    input  wire [31:0] pcpi_rs1,
    input  wire [31:0] pcpi_rs2,
    output reg         pcpi_wr,
    output reg  [31:0] pcpi_rd,
    output wire        pcpi_wait,
    output reg         pcpi_ready
);
    localparam [6:0] OP_ADD = 0, OP_SUB = 1, OP_MUL = 2, OP_DIV = 3, OP_SQRT = 4, OP_CMP = 5, OP_I2D = 6,
                     OP_U2D = 7, OP_L2D = 8, OP_UL2D = 9, OP_D2I = 10, OP_D2U = 11, OP_D2L = 12, OP_D2UL = 13,
                     OP_S2D = 14, OP_D2S = 15;
    wire mine = pcpi_valid && pcpi_insn[6:0] == 7'b0001011;
    wire [2:0] funct3 = pcpi_insn[14:12];
    wire [6:0] funct7 = pcpi_insn[31:25];

    reg [63:0] a_r, b_r, r_r;
    reg [6:0]  op_r;
    reg [64:0] ds_r;                            // the divider's result, recoded
    reg [3:0]  cnt;
    localparam [2:0] S_IDLE = 3'd0, S_RUN = 3'd1, S_DS = 3'd2, S_DSW = 3'd3, S_DONE = 3'd4;
    reg [2:0]  state;

    // ---- the datapath: combinational from a_r, b_r, op_r (and ds_r) -------------------------------------
    wire [64:0] ra, rb, add_o, mul_o, i2d_o, s2d_o, ds_o;
    wire [32:0] rs, d2s_o;
    wire [31:0] d2s_f;
    wire [63:0] out64, d2l_o;
    wire [31:0] d2i_o;
    wire        lt, eq, gt, un;
    wire        sub = (op_r == OP_SUB);
    wire        l_signed = (op_r == OP_I2D) || (op_r == OP_L2D);
    wire [63:0] i2d_in = (op_r == OP_I2D) ? {{32{b_r[31]}}, b_r[31:0]} :
                         (op_r == OP_U2D) ? {32'd0, b_r[31:0]} : b_r;
    fNToRecFN #(11, 53) u_ra (.in(a_r), .out(ra));
    fNToRecFN #(11, 53) u_rb (.in(b_r), .out(rb));
    addRecFN #(11, 53) u_add (.control(`flControl_tininessAfterRounding), .subOp(sub), .a(ra), .b(rb),
                              .roundingMode(`round_near_even), .out(add_o), .exceptionFlags());
    mulRecFN #(11, 53) u_mul (.control(`flControl_tininessAfterRounding), .a(ra), .b(rb),
                              .roundingMode(`round_near_even), .out(mul_o), .exceptionFlags());
    compareRecFN #(11, 53) u_cmp (.a(ra), .b(rb), .signaling(1'b0), .lt(lt), .eq(eq), .gt(gt), .unordered(un),
                                  .exceptionFlags());
    generate if (NARROW) begin : g_narrow
        iNToRecFN #(32, 11, 53) u_i2d (.control(`flControl_tininessAfterRounding), .signedIn(op_r == OP_I2D),
                                       .in(b_r[31:0]), .roundingMode(`round_near_even), .out(i2d_o),
                                       .exceptionFlags());
        assign d2l_o = 64'd0;
        assign s2d_o = 65'd0;
        assign d2s_f = 32'd0;
        assign rs = 33'd0;
        assign d2s_o = 33'd0;
    end else begin : g_wide
        iNToRecFN #(64, 11, 53) u_i2d (.control(`flControl_tininessAfterRounding), .signedIn(l_signed),
                                       .in(i2d_in), .roundingMode(`round_near_even), .out(i2d_o),
                                       .exceptionFlags());
        recFNToIN #(11, 53, 64) u_d2l (.control(`flControl_tininessAfterRounding), .in(ra),
                                       .roundingMode(`round_minMag), .signedOut(op_r == OP_D2L), .out(d2l_o),
                                       .intExceptionFlags());
        fNToRecFN #(8, 24) u_rs (.in(b_r[31:0]), .out(rs));
        recFNToRecFN #(8, 24, 11, 53) u_s2d (.control(`flControl_tininessAfterRounding), .in(rs),
                                             .roundingMode(`round_near_even), .out(s2d_o), .exceptionFlags());
        recFNToRecFN #(11, 53, 8, 24) u_d2s (.control(`flControl_tininessAfterRounding), .in(ra),
                                             .roundingMode(`round_near_even), .out(d2s_o), .exceptionFlags());
        recFNToFN #(8, 24) u_d2s_f (.in(d2s_o), .out(d2s_f));
    end endgenerate
    recFNToIN #(11, 53, 32) u_d2i (.control(`flControl_tininessAfterRounding), .in(ra),
                                   .roundingMode(`round_minMag), .signedOut(op_r == OP_D2I), .out(d2i_o),
                                   .intExceptionFlags());
    reg [64:0] sel;
    always @(*) begin
        case (op_r)
            OP_ADD, OP_SUB:                  sel = add_o;
            OP_MUL:                          sel = mul_o;
            OP_DIV, OP_SQRT:                 sel = ds_r;
            OP_I2D, OP_U2D, OP_L2D, OP_UL2D: sel = i2d_o;
            default:                         sel = s2d_o;
        endcase
    end
    recFNToFN #(11, 53) u_out (.in(sel), .out(out64));
    wire [63:0] res64 = (op_r == OP_D2L || op_r == OP_D2UL) ? d2l_o : out64;
    wire [31:0] res32 = (op_r == OP_CMP) ? {28'd0, un, gt, eq, lt} :
                        (op_r == OP_D2I || op_r == OP_D2U) ? d2i_o :
                        (op_r == OP_D2S) ? d2s_f : res64[31:0];

    // ---- the divider and square root (one bit a clock) ------------------------------------------------------
    wire ds_in_ready, ds_out_valid;
    reg  ds_go;
    divSqrtRecFN_small #(11, 53, 0) u_ds (
        .nReset(resetn), .clock(clk), .control(`flControl_tininessAfterRounding), .inReady(ds_in_ready),
        .inValid(ds_go), .sqrtOp(op_r == OP_SQRT), .a(ra), .b(rb), .roundingMode(`round_near_even),
        .outValid(ds_out_valid), .sqrtOpOut(), .out(ds_o), .exceptionFlags());

    // ---- the instruction ----------------------------------------------------------------------------------
    assign pcpi_wait = mine;                    // no timeout while it is ours
    always @(posedge clk) begin
        pcpi_ready <= 1'b0;
        pcpi_wr    <= 1'b0;
        ds_go      <= 1'b0;
        if (!resetn) begin
            state <= S_IDLE;
        end else case (state)
        S_IDLE: if (mine && !pcpi_ready) begin
            case (funct3)
                3'd0: begin a_r <= {pcpi_rs2, pcpi_rs1}; pcpi_ready <= 1'b1; state <= S_DONE; end
                3'd2: begin pcpi_rd <= r_r[63:32]; pcpi_wr <= 1'b1; pcpi_ready <= 1'b1; state <= S_DONE; end
                3'd1: begin
                    b_r <= {pcpi_rs2, pcpi_rs1};
                    op_r <= funct7;
                    cnt <= LAT[3:0];
                    state <= (funct7 == OP_DIV || funct7 == OP_SQRT) ? S_DS : S_RUN;
                end
                default: begin pcpi_ready <= 1'b1; state <= S_DONE; end       // an unknown one does nothing
            endcase
        end
        S_RUN: if (cnt == 4'd0) begin                                          // the result has settled
            r_r <= res64;
            pcpi_rd <= res32;
            pcpi_wr <= 1'b1;
            pcpi_ready <= 1'b1;
            state <= S_DONE;
        end else cnt <= cnt - 4'd1;
        S_DS: if (ds_in_ready) begin ds_go <= 1'b1; state <= S_DSW; end       // ra, rb settle in a clock
        S_DSW: if (ds_out_valid) begin ds_r <= ds_o; cnt <= LAT[3:0]; state <= S_RUN; end
        S_DONE: state <= S_IDLE;                                               // pcpi_valid falls meanwhile
        default: state <= S_IDLE;
        endcase
    end
endmodule
`default_nettype wire
