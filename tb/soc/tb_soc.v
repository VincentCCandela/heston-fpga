// The board's processor in the Heston build (heston_top with WITH_SOC) at 50 MHz and 1 Mbaud, with the SRAM model.
//
//   +sram=FILE   the SRAM's contents at power-up (16-bit words in hex, sw/build.py's OUT.sram.hex)
//   +loop        the ESP-01S's line looped back: what the processor sends the module comes back to it
//   +dir=DIR     a host on the USB pins plays DIR/stream.txt and records every reply byte in DIR/rx.txt:
//                    T <hex byte>   send a byte          E <n>   wait until n reply bytes have come in all
//                    D <n>          wait n clocks        P       wait until main returns or the processor traps
//                without +dir: the host starts the processor ('W' to 0x8000) and waits for it to finish.
//   +cycles=N    the longest wait for the processor (default 2,000,000 clocks)
//   +nostart     without +dir: the host does not start the processor (the flash boot does, WITH_FLASH_BOOT)
//   +dump=FILE   WITH_FLASH_BOOT, without +dir: once the flash boot is done, the SRAM to FILE, and stop
// At the end it prints TRAP, PROGRESS, the ring (RING, W lines) and every byte sent to the module (ESP lines).
`timescale 1ns/1ps
`default_nettype none
module tb_soc;
    reg clk = 1'b0;
    always #10 clk = ~clk;                      // 50 MHz
    reg rst = 1'b1;
    reg host_rxd = 1'b1;
    reg loop = 1'b0;
    wire host_txd, esp_txd;
    wire [17:0] sa;
    wire [15:0] dqo, dqi;
    wire dqoe, ce_n, oe_n, we_n, lb_n, ub_n;
    heston_top #(.CLK_HZ(50000000), .BAUD(1000000)) u_top (
        .clk(clk), .rst(rst), .uart_rxd(host_rxd), .uart_txd(host_txd), .tx_hold(1'b0),
        .pde_busy(), .pf_busy(), .rx_overflow(), .rx_activity(),
        .sram_addr(sa), .sram_dq_out(dqo), .sram_dq_oe(dqoe), .sram_dq_in(dqi), .sram_ce_n(ce_n),
        .sram_oe_n(oe_n), .sram_we_n(we_n), .sram_lb_n(lb_n), .sram_ub_n(ub_n),
        .esp_rxd(loop ? esp_txd : 1'b1), .esp_txd(esp_txd));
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

    // what the processor sends the module, and what the design sends the host, decoded at 1 Mbaud
    integer k, nrx = 0, fo = 0;
    reg [7:0] c, h;
    always @(negedge esp_txd) begin
        #1500;
        for (k = 0; k < 8; k = k + 1) begin c[k] = esp_txd; #1000; end
        $display("ESP %02x", c);
    end
    integer m;
    always @(negedge host_txd) begin
        #1500;
        for (m = 0; m < 8; m = m + 1) begin h[m] = host_txd; #1000; end
        if (fo) $fdisplay(fo, "%h", h);
        nrx = nrx + 1;
    end

    reg [1023:0] dir, fname;
    reg [7:0] cmd;
    integer n, limit, fd, r, v;

    task wait_cpu;
        integer w;
        begin
            w = 0;
            while (!u_top.u_soc.progress[31] && !u_top.u_soc.u_cpu.trap && w < limit) begin
                @(posedge clk); w = w + 1;
            end
            $display("WAITED %0d", w);
        end
    endtask

    initial begin
        if (!$value$plusargs("cycles=%d", limit)) limit = 2000000;
        loop = $test$plusargs("loop");
        #205 rst = 1'b0;
        #2000;
        if ($value$plusargs("dir=%s", dir)) begin
            $sformat(fname, "%0s/stream.txt", dir);
            fd = $fopen(fname, "r");
            if (fd == 0) begin $display("FATAL: cannot open %0s", fname); $finish; end
            $sformat(fname, "%0s/rx.txt", dir);
            fo = $fopen(fname, "w");
            while (!$feof(fd)) begin
                r = $fscanf(fd, "%c", cmd);
                if (r != 1) cmd = 8'd0;
                case (cmd)
                    "T": begin r = $fscanf(fd, "%h", v); send_byte(v[7:0]); end
                    "E": begin r = $fscanf(fd, "%d", v); n = 0; while (nrx < v && n < limit) begin @(posedge clk); n = n + 1; end end
                    "D": begin r = $fscanf(fd, "%d", v); repeat (v) @(posedge clk); end
                    "P": wait_cpu;
                    default: ;
                endcase
            end
            #20000;
            $fclose(fo);
            fo = 0;
        end else begin
            if (!$test$plusargs("nostart")) begin
                send_byte("W"); send_byte(8'h00); send_byte(8'h80); send_byte(8'h01); send_byte(8'h00);
                send_byte(8'h01); send_byte(8'h00); send_byte(8'h00); send_byte(8'h00);
            end
`ifdef WITH_FLASH_BOOT
            if ($value$plusargs("dump=%s", fname)) begin      // the SRAM as the flash boot left it, then stop
                n = 0;
                while (u_top.u_boot.busy && n < limit) begin @(posedge clk); n = n + 1; end
                $writememh(fname, u_ram.mem);
                $display("BOOTED %0d clocks", n);
            end else
`endif
            wait_cpu;
            #20000;
        end
`ifdef WITH_FLASH_BOOT
        $display("BOOT %0d RUN %0d", u_top.u_boot.result, u_top.u_soc.run);
        $display("EPCQ errors %0d addr4 %0d wel %0d cmds %0d reads %0d", u_top.u_boot.u_as.errors,
                 u_top.u_boot.u_as.addr4, u_top.u_boot.u_as.wel, u_top.u_boot.u_as.cmds, u_top.u_boot.u_as.reads);
`endif
        $display("TRAP %0d", u_top.u_soc.u_cpu.trap);
        $display("PROGRESS %08x", u_top.u_soc.progress);
        $display("RING %0d", u_top.u_soc.ring_w);
        for (n = 0; n < u_top.u_soc.ring_w; n = n + 1) $display("W %08x", u_top.u_soc.ring[n]);
        $display("RX %0d", nrx);
        $display("TB_DONE");
        $finish;
    end
endmodule
`default_nettype wire
