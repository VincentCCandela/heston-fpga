`timescale 1ns/1ps
// options_chain.v - put-call parity, strike monotonicity and butterfly checks
// for N strikes at once. Matches chain_check() in hft_signals.py.
//
// The lanes are made with a generate loop: one copy of the stage registers per
// strike, all fed the same S. A check takes 4 clocks no matter how many strikes.
//   s1: lhs = C-P, rhs = S-Kdisc, mono, fly   (per lane)
//   s2: err = lhs - rhs                       (per lane)
//   s3: flags                                 (per lane)
//   s4: OR-reduce + priority encoder          (whole chain)
module options_chain #(
    parameter               N   = 8,
    parameter               KW  = 3
)(
    input  wire               clk,
    input  wire               rst,          // also clears the stored chain
    input  wire signed [31:0] tol,          // parity tolerance, cents
    input  wire               opt_we,       // new option mids for strike opt_k
    input  wire      [KW-1:0] opt_k,
    input  wire signed [31:0] opt_c, opt_p,
    input  wire               kd_we,        // new K*exp(-r tau) for strike kd_k
    input  wire      [KW-1:0] kd_k,
    input  wire signed [31:0] kd_data,
    input  wire               chk,          // run the checks with this S
    input  wire signed [31:0] s,
    output reg                out_valid,
    output reg       [N-1:0]  par_mask, mono_mask, fly_mask,
    output reg                any,
    output reg       [KW-1:0] first
);
    reg signed [31:0] c  [0:N-1];
    reg signed [31:0] p  [0:N-1];
    reg signed [31:0] kd [0:N-1];
    integer i;
    initial for (i = 0; i < N; i = i + 1) begin c[i] = 0; p[i] = 0; kd[i] = 0; end

    always @(posedge clk) begin
        if (rst) begin
            for (i = 0; i < N; i = i + 1) begin c[i] <= 0; p[i] <= 0; kd[i] <= 0; end
        end else begin
            if (opt_we) begin c[opt_k] <= opt_c; p[opt_k] <= opt_p; end
            if (kd_we)  kd[kd_k] <= kd_data;
        end
    end

    reg v1, v2, v3;
    always @(posedge clk) begin
        v1 <= chk & ~rst;
        v2 <= v1  & ~rst;
        v3 <= v2  & ~rst;
    end

    wire [N-1:0] pf, mf, ff;

    genvar k;
    generate
        for (k = 0; k < N; k = k + 1) begin : lane
            reg signed [32:0] lhs, rhs;
            reg signed [33:0] fly, fly2, err;
            reg               mono, mono2;
            reg               f_par, f_mono, f_fly;

            // s1 (edge lanes have no neighbour, so they get constants)
            always @(posedge clk) begin
                lhs <= c[k] - p[k];
                rhs <= s - kd[k];
            end
            if (k < N - 1) begin : g_mono
                always @(posedge clk) mono <= (c[k] >= c[k+1]);
            end else begin : g_mono_edge
                always @(posedge clk) mono <= 1'b1;
            end
            if (k > 0 && k < N - 1) begin : g_fly
                always @(posedge clk) fly <= c[k-1] + c[k+1] - (c[k] <<< 1);
            end else begin : g_fly_edge
                always @(posedge clk) fly <= 34'sd0;
            end

            // s2
            always @(posedge clk) begin
                err   <= lhs - rhs;
                fly2  <= fly;
                mono2 <= mono;
            end

            // s3
            always @(posedge clk) begin
                f_par  <= (err > tol) || (err < -tol);
                f_mono <= ~mono2;
                f_fly  <= (fly2 < 0);
            end

            assign pf[k] = f_par;
            assign mf[k] = f_mono;
            assign ff[k] = f_fly;
        end
    endgenerate

    // s4: reduce
    wire [N-1:0] all_c = pf | mf | ff;
    function [KW-1:0] lowest(input [N-1:0] x);
        integer j;
        begin
            lowest = 0;
            for (j = N - 1; j >= 0; j = j - 1)
                if (x[j]) lowest = j[KW-1:0];
        end
    endfunction

    always @(posedge clk) begin
        out_valid <= v3 & ~rst;
        par_mask  <= pf;
        mono_mask <= mf;
        fly_mask  <= ff;
        any       <= |all_c;
        first     <= lowest(all_c);
    end
endmodule
