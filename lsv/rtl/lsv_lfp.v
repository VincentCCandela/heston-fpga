// The LSV engine's LF processor (lsv/model/lfp.py): the Dupire unit's and the combiner's arithmetic as
// straight-line programs on one adder, multiplier, divider, square root and normaliser, one operation a clock.
//
// A program (the ROM, generated from lfp.py) is a prologue, LOOP, a body, END.  Each instruction is issued for
// the 32 slots of a group, one a clock: in the prologue once (slot 0's result goes to a scalar s0..s7), in the
// body for the rows in groups of 32 (row = 32 group + slot).  Every result is written back C = 16 clocks after
// its issue; the same slot's next instruction comes 32 clocks later.
//
//   stage 0   issue: the registers' addresses {operand, slot}, the load port's request (ld_sel, ld_row)
//   stage 1   the operands (registers, scalars, inputs, the load port's word, constants); into the units
//   stage 2   simple results (MOV, MAX, MIN, SC2)      stage 5   NORM(M)      stage 7  ADD, SUB
//   stage 8   MUL      stage 14  DIV      stage 16  SQRT; the write-back: a register, a scalar, the store port
//
// The load port's word comes the clock after the request (ld_lf, or ld_fix for NORM); the store port writes
// st_data at st_row.  flag: a MAXF / MINF selection in a row whose NORMM found mass (sticky until start).
`include "lsv_defs.vh"
`default_nettype none
module lsv_lfp (
    input  wire          clk,
    input  wire          rst,
    input  wire          start,
    input  wire [7:0]    entry,          // the program's first word
    output wire          busy,
    input  wire [36:0]   in0,
    input  wire [36:0]   in1,
    input  wire [36:0]   in2,
    input  wire [36:0]   in3,
    // load port (a request at issue; the engine's RAMs answer the clock after)
    output wire          ld_en,
    output wire [4:0]    ld_sel,
    output wire [7:0]    ld_row,
    input  wire [36:0]   ld_lf,
    input  wire [63:0]   ld_fix,
    // store port
    output reg           st_we,
    output reg  [3:0]    st_sel,
    output reg  [7:0]    st_row,
    output reg  [36:0]   st_data,
    output reg           flag
);
    localparam [4:0] O_END = 5'd0, O_LOOP = 5'd1, O_ADD = 5'd2, O_SUB = 5'd3, O_MUL = 5'd4, O_DIV = 5'd5,
                     O_SQRT = 5'd6, O_MAX = 5'd7, O_MIN = 5'd8, O_MAXF = 5'd9, O_MINF = 5'd10, O_SC2 = 5'd11,
                     O_MOV = 5'd12, O_NORM = 5'd13, O_NORMM = 5'd14;
    localparam DF = `LSV_DF;
    localparam [36:0] K_ONE = `LSV_ONE, K_ZERO = `LSV_ZERO, K_EPS = `LSV_EPS, K_GF = `LSV_G_FLOOR,
                      K_LV = `LSV_LV_CAP, K_LMIN = `LSV_LAM_MIN, K_LMAX = `LSV_LAM_MAX, K_XLO = `LSV_EX_LO,
                      K_XHI = `LSV_EX_HI;
    initial begin st_we = 1'b0; st_sel = 4'd0; st_row = 8'd0; st_data = 37'd0; flag = 1'b0; end

    // ---- the program -----------------------------------------------------------------------------------------
    reg [39:0] mem [0:255];
    integer z;
    initial begin
        for (z = 0; z < 256; z = z + 1) mem[z] = 40'd0;
`ifdef ROM_FROM_HEX
        $readmemh("lsv_lfp_rom.hex", mem);
`else
`include "lsv_lfp_rom.vh"
`endif
    end
    reg  [7:0] pc = 8'd0, loop_pc = 8'd0;
    wire [39:0] ir = mem[pc];
    wire [4:0] i_op  = ir[39:35];
    wire [5:0] i_dst = ir[34:29], i_a = ir[28:23], i_b = ir[22:17];
    wire [4:0] i_ld  = ir[16:12];
    wire [3:0] i_st  = ir[11:8];
    wire [6:0] i_imm = ir[6:0];
    reg  [4:0] slot = 5'd0;
    reg  [2:0] grp = 3'd0;
    reg        run = 1'b0, pro = 1'b0;
    reg  [4:0] drain = 5'd0;
    assign busy = run | (drain != 5'd0);
    wire issue = run && (i_op != O_LOOP) && (i_op != O_END);
    always @(posedge clk) begin
        if (rst) begin
            run <= 1'b0;
            drain <= 5'd0;
        end else if (!run) begin
            if (drain != 5'd0) drain <= drain - 5'd1;
            if (start) begin
                pc <= entry; slot <= 5'd0; grp <= 3'd0; run <= 1'b1; pro <= 1'b1;
            end
        end else begin
            if (i_op == O_LOOP) begin                       // the body starts
                pro <= 1'b0;
                loop_pc <= pc + 8'd1;
                pc <= pc + 8'd1;
            end else if (i_op == O_END) begin               // the next group, or done
                if (pro || grp == 3'd7) begin
                    run <= 1'b0;
                    drain <= 5'd18;
                end else begin
                    grp <= grp + 3'd1;
                    pc <= loop_pc;
                end
            end else begin
                slot <= slot + 5'd1;
                if (slot == 5'd31) pc <= pc + 8'd1;
            end
        end
    end

    // ---- stage 0: the registers' read addresses, the load request ----------------------------------------------
    wire [9:0] ra = {i_a[4:0], slot}, rb = {i_b[4:0], slot};
    wire [36:0] rfa, rfb;
    reg         wb_we = 1'b0;
    reg  [9:0]  wb_addr = 10'd0;
    reg  [36:0] wb_data = 37'd0;
    ram_sdp #(.DW(37), .AW(10)) u_rfa (.clk(clk), .we(wb_we), .waddr(wb_addr), .wdata(wb_data), .raddr(ra), .rdata(rfa));
    ram_sdp #(.DW(37), .AW(10)) u_rfb (.clk(clk), .we(wb_we), .waddr(wb_addr), .wdata(wb_data), .raddr(rb), .rdata(rfb));
    assign ld_en  = issue && (i_ld != 5'd0);
    assign ld_sel = i_ld;
    assign ld_row = {grp, slot};
    // the instruction travels with its slot (stage 1 .. 16): {issue, op, dst, a, b, st[3:0], imm, slot, row}
    localparam MW = 1 + 5 + 6 + 6 + 6 + 4 + 7 + 5 + 8;
    reg [MW-1:0] md [1:16];
    integer q;
    initial for (q = 1; q <= 16; q = q + 1) md[q] = {MW{1'b0}};
    always @(posedge clk) begin
        md[1] <= {issue, i_op, i_dst, i_a, i_b, i_st, i_imm, slot, grp, slot};
        for (q = 2; q <= 16; q = q + 1) md[q] <= md[q-1];
    end
    // fields of a stage's word
    function [4:0] f_op;  input [MW-1:0] w; f_op  = w[MW-2 -: 5]; endfunction
    function       f_v;   input [MW-1:0] w; f_v   = w[MW-1];      endfunction

    // ---- stage 1: the operands -------------------------------------------------------------------------------
    wire [MW-1:0] m1 = md[1];
    wire [4:0] op1 = m1[MW-2 -: 5];
    wire [5:0] a1  = m1[MW-13 -: 6];
    wire [5:0] b1  = m1[MW-19 -: 6];
    wire [6:0] imm1 = m1[MW-29 -: 7];
    reg [36:0] SR [0:7];
    initial for (q = 0; q < 8; q = q + 1) SR[q] = 37'd0;
    function [36:0] konst;                    // constant c - 48 (a pure function of c)
        input [5:0] c;
        begin
            case (c)
                6'd48: konst = K_ONE;
                6'd49: konst = K_ZERO;
                6'd50: konst = K_EPS;
                6'd51: konst = K_GF;
                6'd52: konst = K_LV;
                6'd53: konst = K_LMIN;
                6'd54: konst = K_LMAX;
                6'd55: konst = K_XLO;
                default: konst = K_XHI;
            endcase
        end
    endfunction
    // the operands (an always block: a function reading module signals would not be re-evaluated when they change)
    reg [36:0] A, Bv;
    always @(*) begin
        A  = konst(a1);
        Bv = konst(b1);
        if (a1 < 6'd32)       A = rfa;
        else if (a1 < 6'd40)  A = SR[a1[2:0]];
        else if (a1 == 6'd40) A = in0;
        else if (a1 == 6'd41) A = in1;
        else if (a1 == 6'd42) A = in2;
        else if (a1 == 6'd43) A = in3;
        else if (a1 == 6'd44) A = ld_lf;
        if (b1 < 6'd32)       Bv = rfb;
        else if (b1 < 6'd40)  Bv = SR[b1[2:0]];
        else if (b1 == 6'd40) Bv = in0;
        else if (b1 == 6'd41) Bv = in1;
        else if (b1 == 6'd42) Bv = in2;
        else if (b1 == 6'd43) Bv = in3;
        else if (b1 == 6'd44) Bv = ld_lf;
    end
    wire [36:0] B = (op1 == O_SUB) ? {-Bv[36:10], Bv[9:0]} : Bv;       // sub = add(a, neg(b))
    // MAX: b where a < b; MIN: b where b < a (lfloat.maximum, minimum)
    wire lt_ab, lt_ba;
    lf_lt u_lt1 (.am(A[36:10]), .ae(A[9:0]), .bm(Bv[36:10]), .be(Bv[9:0]), .lt(lt_ab));
    lf_lt u_lt2 (.am(Bv[36:10]), .ae(Bv[9:0]), .bm(A[36:10]), .be(A[9:0]), .lt(lt_ba));
    wire is_max = (op1 == O_MAX) || (op1 == O_MAXF);
    wire is_min = (op1 == O_MIN) || (op1 == O_MINF);
    wire cnd1 = is_max ? lt_ab : lt_ba;
    wire signed [9:0] sce = A[9:0] + {{3{imm1[6]}}, imm1};
    wire [36:0] sc2 = (A[36:10] == 27'd0) ? K_ZERO : {A[36:10], sce};
    wire [36:0] simple = (is_max || is_min) ? (cnd1 ? Bv : A) : (op1 == O_SC2) ? sc2 : A;
    wire big1 = ($signed(ld_fix) > $signed(64'sd1 <<< (DF - 30)));
    // the units (inputs at stage 1)
    wire signed [26:0] add_m, mul_m, div_m, sq_m, nm_m;
    wire signed [9:0]  add_e, mul_e, div_e, sq_e, nm_e;
    wire ov1, ov2, ov3, ov4, ov5;
    lf_add  u_add (.clk(clk), .am(A[36:10]), .ae(A[9:0]), .bm(B[36:10]), .be(B[9:0]), .mo(add_m), .eo(add_e), .ovf(ov1));
    lf_mul  u_mul (.clk(clk), .am(A[36:10]), .ae(A[9:0]), .bm(Bv[36:10]), .be(Bv[9:0]), .mo(mul_m), .eo(mul_e), .ovf(ov2));
    lf_div  u_div (.clk(clk), .am(A[36:10]), .ae(A[9:0]), .bm(Bv[36:10]), .be(Bv[9:0]), .mo(div_m), .eo(div_e), .dz(ov3));
    lf_sqrt u_sq  (.clk(clk), .am(A[36:10]), .ae(A[9:0]), .mo(sq_m), .eo(sq_e), .neg(ov4));
    lf_norm #(.XW(64), .EW(12)) u_nm (.clk(clk), .x(ld_fix), .e(-$signed({5'd0, imm1})), .mo(nm_m), .eo(nm_e),
                                      .ovf(ov5));

    // ---- the result travels with its slot; each unit delivers at its stage ---------------------------------------
    reg [36:0] rp [2:16];
    reg        cnd [2:16];
    reg        big [2:16];
    initial for (q = 2; q <= 16; q = q + 1) begin rp[q] = 37'd0; cnd[q] = 1'b0; big[q] = 1'b0; end
    always @(posedge clk) begin
        rp[2]  <= simple;
        cnd[2] <= cnd1;
        big[2] <= big1;
        for (q = 3; q <= 16; q = q + 1) begin
            rp[q]  <= rp[q-1];
            cnd[q] <= cnd[q-1];
            big[q] <= big[q-1];
        end
        // a unit of latency L, fed at stage 1, delivers in stage 1 + L: into stage 2 + L
        if (f_op(md[4]) == O_NORM || f_op(md[4]) == O_NORMM) rp[5] <= {nm_m, nm_e};
        if (f_op(md[6]) == O_ADD || f_op(md[6]) == O_SUB)    rp[7] <= {add_m, add_e};
        if (f_op(md[7]) == O_MUL)                            rp[8] <= {mul_m, mul_e};
        if (f_op(md[13]) == O_DIV)                           rp[14] <= {div_m, div_e};
        if (f_op(md[15]) == O_SQRT)                          rp[16] <= {sq_m, sq_e};
    end

    // ---- stage 16: the write-back --------------------------------------------------------------------------
    wire [MW-1:0] m16 = md[16];
    wire        v16   = m16[MW-1];
    wire [4:0]  op16  = m16[MW-2 -: 5];
    wire [5:0]  dst16 = m16[MW-7 -: 6];
    wire [3:0]  st16  = m16[MW-25 -: 4];
    wire [4:0]  sl16  = m16[12:8];
    wire [7:0]  row16 = m16[7:0];
    wire [36:0] res16 = rp[16];
    reg  [31:0] mass = 32'd0;
    always @(posedge clk) begin
        wb_we <= 1'b0;
        st_we <= 1'b0;
        if (v16) begin
            if (dst16 < 6'd32) begin
                wb_we <= 1'b1;
                wb_addr <= {dst16[4:0], sl16};
                wb_data <= res16;
            end else if (dst16 < 6'd40 && sl16 == 5'd0) begin
                SR[dst16[2:0]] <= res16;
            end
            if (st16 != 4'd0) begin
                st_we <= 1'b1; st_sel <= st16; st_row <= row16; st_data <= res16;
            end
            if (op16 == O_NORMM) mass[sl16] <= big[16];
            if ((op16 == O_MAXF || op16 == O_MINF) && cnd[16] && mass[sl16]) flag <= 1'b1;
        end
        if (start && !run) flag <= 1'b0;
    end
endmodule
`default_nettype wire
