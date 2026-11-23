// 8N1 UART receiver and transmitter.  DIV = clock cycles per bit (>= 4).
`default_nettype none

module uart_rx #(
    parameter DIV = 50
) (
    input  wire       clk,
    input  wire       rst,
    input  wire       rxd,
    output reg  [7:0] data,
    output reg        valid       // one-cycle pulse per received byte
);
    localparam CW = $clog2(DIV);
    reg [2:0]    sync;            // two-flop synchroniser plus one for edge detection
    reg [CW-1:0] cnt;
    reg [3:0]    bitn;
    reg          busy;
    reg [7:0]    sh;
    wire         rx = sync[1];

    initial begin sync = 3'b111; cnt = 0; bitn = 0; busy = 1'b0; sh = 8'd0; data = 8'd0; valid = 1'b0; end

    always @(posedge clk) begin
        sync  <= {sync[1:0], rxd};
        valid <= 1'b0;
        if (rst) begin
            busy <= 1'b0;
        end else if (!busy) begin
            if (sync[2] & ~sync[1]) begin               // falling edge: start bit
                busy <= 1'b1;
                cnt  <= (DIV / 2) - 1;                  // sample in the middle of each bit
                bitn <= 4'd0;
            end
        end else if (cnt != 0) begin
            cnt <= cnt - 1'b1;
        end else begin
            cnt <= DIV - 1;
            if (bitn == 4'd0) begin
                if (rx) busy <= 1'b0;                   // glitch, not a start bit
                else    bitn <= 4'd1;
            end else if (bitn <= 4'd8) begin
                sh   <= {rx, sh[7:1]};                  // LSB first
                bitn <= bitn + 4'd1;
            end else begin
                busy <= 1'b0;
                if (rx) begin                           // stop bit present
                    data  <= sh;
                    valid <= 1'b1;
                end
            end
        end
    end
endmodule

module uart_tx #(
    parameter DIV = 50
) (
    input  wire       clk,
    input  wire       rst,
    input  wire [7:0] data,
    input  wire       valid,      // accepted when ready is high
    output wire       ready,
    output reg        txd
);
    localparam CW = $clog2(DIV);
    reg [CW-1:0] cnt;
    reg [3:0]    bitn;
    reg [9:0]    sh;
    reg          busy;
    assign ready = ~busy;

    initial begin cnt = 0; bitn = 0; sh = 10'h3FF; busy = 1'b0; txd = 1'b1; end

    always @(posedge clk) begin
        if (rst) begin
            busy <= 1'b0;
            txd  <= 1'b1;
        end else if (!busy) begin
            if (valid) begin
                sh   <= {1'b1, data, 1'b0};             // stop, data (LSB first), start
                busy <= 1'b1;
                cnt  <= DIV - 1;
                bitn <= 4'd0;
                txd  <= 1'b0;
            end
        end else if (cnt != 0) begin
            cnt <= cnt - 1'b1;
        end else begin
            cnt <= DIV - 1;
            if (bitn == 4'd9) begin
                busy <= 1'b0;
                txd  <= 1'b1;
            end else begin
                txd  <= sh[bitn + 4'd1];
                bitn <= bitn + 4'd1;
            end
        end
    end
endmodule

// Small synchronous FIFO (first-word fall-through), depth 2^AW.
module sync_fifo #(
    parameter DW = 8,
    parameter AW = 8
) (
    input  wire          clk,
    input  wire          rst,
    input  wire          wr,
    input  wire [DW-1:0] din,
    input  wire          rd,
    output wire [DW-1:0] dout,
    output wire          empty,
    output wire          full,
    output reg           overflow,   // sticky
    output wire [AW:0]   level       // bytes held
);
    reg [DW-1:0] mem [0:(1<<AW)-1];
    reg [AW:0]   wp, rp;
    assign empty = (wp == rp);
    assign full  = (wp[AW] != rp[AW]) && (wp[AW-1:0] == rp[AW-1:0]);
    assign dout  = mem[rp[AW-1:0]];
    assign level = wp - rp;
    initial begin wp = 0; rp = 0; overflow = 1'b0; end
    always @(posedge clk) begin
        if (rst) begin
            wp <= 0; rp <= 0; overflow <= 1'b0;
        end else begin
            if (wr) begin
                if (full) overflow <= 1'b1;
                else begin mem[wp[AW-1:0]] <= din; wp <= wp + 1'b1; end
            end
            if (rd & ~empty) rp <= rp + 1'b1;
        end
    end
endmodule
`default_nettype wire
