`timescale 1ns / 1ps
// Live option quote engine with an AXI4-Lite register interface.
//
// The laptop's model (Black-Scholes or Monte Carlo) sends a reference point
// every second or so:  S_ref, C_ref (call price at S_ref), delta, gamma.
// Then on every new stock price S the engine updates the call price with a
// second-order Taylor step:
//
//     dS    = S - S_ref
//     C_now = C_ref + delta * dS + 0.5 * gamma * dS^2        (clamped at 0)
//
// Writing S starts the update; C_now is ready 4 clocks later (40 ns at 100 MHz)
// and SEQ increments so the ARM knows a new result is there.
//
// Formats: S, S_ref, C_ref, C_now are Q16.16 dollars; delta, gamma are Q8.24.
//
// Register map (byte offsets):
//   0x00  ID      R   0x51554F54 ("QUOT"), to check the design is loaded
//   0x04  S       RW  stock price, write = start an update
//   0x08  S_REF   RW
//   0x0C  C_REF   RW
//   0x10  DELTA   RW
//   0x14  GAMMA   RW
//   0x18  C_NOW   R   last updated call price
//   0x1C  SEQ     R   number of updates done
module quote_axi (
    (* X_INTERFACE_INFO = "xilinx.com:signal:clock:1.0 s_axi_aclk CLK" *)
    (* X_INTERFACE_PARAMETER = "ASSOCIATED_BUSIF s_axi, ASSOCIATED_RESET s_axi_aresetn" *)
    input             s_axi_aclk,
    (* X_INTERFACE_INFO = "xilinx.com:signal:reset:1.0 s_axi_aresetn RST" *)
    (* X_INTERFACE_PARAMETER = "POLARITY ACTIVE_LOW" *)
    input             s_axi_aresetn,

    input      [5:0]  s_axi_awaddr,
    input      [2:0]  s_axi_awprot,
    input             s_axi_awvalid,
    output reg        s_axi_awready,
    input      [31:0] s_axi_wdata,
    input      [3:0]  s_axi_wstrb,
    input             s_axi_wvalid,
    output reg        s_axi_wready,
    output     [1:0]  s_axi_bresp,
    output reg        s_axi_bvalid,
    input             s_axi_bready,

    input      [5:0]  s_axi_araddr,
    input      [2:0]  s_axi_arprot,
    input             s_axi_arvalid,
    output reg        s_axi_arready,
    output reg [31:0] s_axi_rdata,
    output     [1:0]  s_axi_rresp,
    output reg        s_axi_rvalid,
    input             s_axi_rready
);
    wire clk = s_axi_aclk;
    wire rst = ~s_axi_aresetn;

    localparam [31:0] ID = 32'h5155_4F54;

    reg signed [31:0] S, S_ref, C_ref, delta, gamma, C_now;
    reg        [31:0] seq;
    reg               go;              // pulse: S was just written

    assign s_axi_bresp = 2'b00;
    assign s_axi_rresp = 2'b00;

    // ------------------------------------------------------------------ //
    // Writes: take address and data together, one write at a time
    // ------------------------------------------------------------------ //
    wire do_write = s_axi_awvalid && s_axi_wvalid && !s_axi_bvalid
                    && !s_axi_awready;

    always @(posedge clk) begin
        go            <= 1'b0;
        s_axi_awready <= 1'b0;
        s_axi_wready  <= 1'b0;
        if (rst) begin
            s_axi_bvalid <= 1'b0;
            S <= 0; S_ref <= 0; C_ref <= 0; delta <= 0; gamma <= 0;
        end else begin
            if (do_write) begin
                s_axi_awready <= 1'b1;
                s_axi_wready  <= 1'b1;
                s_axi_bvalid  <= 1'b1;
                case (s_axi_awaddr[5:2])
                    4'd1: begin S <= s_axi_wdata; go <= 1'b1; end
                    4'd2: S_ref <= s_axi_wdata;
                    4'd3: C_ref <= s_axi_wdata;
                    4'd4: delta <= s_axi_wdata;
                    4'd5: gamma <= s_axi_wdata;
                    default: ;
                endcase
            end else if (s_axi_bvalid && s_axi_bready) begin
                s_axi_bvalid <= 1'b0;
            end
        end
    end

    // ------------------------------------------------------------------ //
    // Reads
    // ------------------------------------------------------------------ //
    always @(posedge clk) begin
        s_axi_arready <= 1'b0;
        if (rst) begin
            s_axi_rvalid <= 1'b0;
        end else if (s_axi_arvalid && !s_axi_rvalid && !s_axi_arready) begin
            s_axi_arready <= 1'b1;
            s_axi_rvalid  <= 1'b1;
            case (s_axi_araddr[5:2])
                4'd0: s_axi_rdata <= ID;
                4'd1: s_axi_rdata <= S;
                4'd2: s_axi_rdata <= S_ref;
                4'd3: s_axi_rdata <= C_ref;
                4'd4: s_axi_rdata <= delta;
                4'd5: s_axi_rdata <= gamma;
                4'd6: s_axi_rdata <= C_now;
                4'd7: s_axi_rdata <= seq;
                default: s_axi_rdata <= 32'd0;
            endcase
        end else if (s_axi_rvalid && s_axi_rready) begin
            s_axi_rvalid <= 1'b0;
        end
    end

    // ------------------------------------------------------------------ //
    // Engine: 4-stage pipeline
    // ------------------------------------------------------------------ //
    reg signed [31:0] dS, lin, sq, lin2, quad;
    reg        [2:0]  v;
    wire signed [63:0] p_lin  = delta * dS;     // Q8.24 * Q16.16 = Q24.40
    wire signed [63:0] p_sq   = dS * dS;        // Q16.16 * Q16.16 = Q32.32
    wire signed [63:0] p_quad = gamma * sq;     // Q8.24 * Q16.16 = Q24.40
    wire signed [31:0] c_sum  = C_ref + lin2 + quad;

    always @(posedge clk) begin
        if (rst) begin
            v <= 0; seq <= 0; C_now <= 0;
        end else begin
            v <= {v[1:0], go};
            // 1: price change
            dS   <= S - S_ref;
            // 2: delta * dS  and  dS^2   (rounded back to Q16.16)
            lin  <= (p_lin + (64'sd1 <<< 23)) >>> 24;
            sq   <= (p_sq  + (64'sd1 <<< 15)) >>> 16;
            // 3: 0.5 * gamma * dS^2      (the extra shift is the 0.5)
            quad <= (p_quad + (64'sd1 <<< 24)) >>> 25;
            lin2 <= lin;
            // 4: sum, a call can't be worth less than 0
            if (v[2]) begin
                C_now <= c_sum[31] ? 32'sd0 : c_sum;
                seq   <= seq + 1;
            end
        end
    end
endmodule
