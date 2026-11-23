// The board's processor in the Heston build (heston_top with WITH_SOC), its program in the SRAM model: the
// testbench starts it the way the host does (the USB interpreter's 'W' to 0x8000), waits for it to finish
// (bit 31 of the progress word, or a trap) and prints the orders ring and what it sent to the ESP-01S.
`timescale 1ns/1ps
`default_nettype none
module tb_soc;
    reg clk = 1'b0;
    always #10 clk = ~clk;                      // 50 MHz
    reg rst = 1'b1;
    reg host_rxd = 1'b1;
    wire host_txd, esp_txd;
    wire [17:0] sa;
    wire [15:0] dqo, dqi;
    wire dqoe, ce_n, oe_n, we_n, lb_n, ub_n;
    heston_top #(.CLK_HZ(50000000), .BAUD(1000000)) u_top (
        .clk(clk), .rst(rst), .uart_rxd(host_rxd), .uart_txd(host_txd), .tx_hold(1'b0),
        .pde_busy(), .pf_busy(), .rx_overflow(), .rx_activity(),
        .sram_addr(sa), .sram_dq_out(dqo), .sram_dq_oe(dqoe), .sram_dq_in(dqi), .sram_ce_n(ce_n),
        .sram_oe_n(oe_n), .sram_we_n(we_n), .sram_lb_n(lb_n), .sram_ub_n(ub_n),
        .esp_rxd(1'b1), .esp_txd(esp_txd));
    sram_model u_ram (.addr(sa), .dq_out(dqo), .dq_oe(dqoe), .dq_in(dqi), .ce_n(ce_n), .oe_n(oe_n),
                      .we_n(we_n), .lb_n(lb_n), .ub_n(ub_n));

    task send_byte(input [7:0] b);
        integer i;
        begin
            host_rxd = 1'b0; #1000;
            for (i = 0; i < 8; i = i + 1) begin host_rxd = b[i]; #1000; end
            host_rxd = 1'b1; #1000;
        end
    endtask

    // what the processor sends the ESP-01S, decoded at 1 Mbaud
    integer k;
    reg [7:0] c;
    always @(negedge esp_txd) begin
        #1500;
        for (k = 0; k < 8; k = k + 1) begin c[k] = esp_txd; #1000; end
        $display("ESP %02x", c);
    end

    integer n, limit;
    initial begin
        if (!$value$plusargs("cycles=%d", limit)) limit = 2000000;
        #205 rst = 1'b0;
        #2000;
        send_byte("W"); send_byte(8'h00); send_byte(8'h80); send_byte(8'h01); send_byte(8'h00);
        send_byte(8'h01); send_byte(8'h00); send_byte(8'h00); send_byte(8'h00);
        n = 0;
        while (!u_top.u_soc.progress[31] && !u_top.u_soc.u_cpu.trap && n < limit) begin
            @(posedge clk); n = n + 1;
        end
        #20000;
        $display("TRAP %0d", u_top.u_soc.u_cpu.trap);
        $display("PROGRESS %08x", u_top.u_soc.progress);
        $display("RING %0d", u_top.u_soc.ring_w);
        for (n = 0; n < u_top.u_soc.ring_w; n = n + 1) $display("W %08x", u_top.u_soc.ring[n]);
        $finish;
    end
endmodule
`default_nettype wire
