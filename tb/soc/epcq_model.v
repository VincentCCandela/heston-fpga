// For simulation: the FPGA's active-serial block (Quartus's cyclonev_asmiblock atom, the same ports) with a
// behavioural EPCQ256 behind it, in standard SPI: WRITE ENABLE 06h, WRITE DISABLE 04h, ENTER and EXIT 4-BYTE
// ADDRESS MODE B7h and E9h (each only with the write-enable latch set, as Micron's parts want), READ 03h with a 3- or
// 4-byte address.  Data comes out 7 ns after DCLK falls.  Only a 1 MB window at WIN is stored:
//   +flash=FILE   its bytes from WIN on, hex, one per line ($readmemh); without it the flash is blank (FFh)
//   +addr4        the flash starts in 4-byte address mode (as a configuration may leave it)
// Anything else sent, or a clock faster than 50 MHz, counts in `errors`; the test prints them.
`timescale 1ns/1ps
`default_nettype none
module cyclonev_asmiblock (
    input  wire       dclk,
    input  wire       sce,
    input  wire       oe,
    input  wire       data0out, data1out, data2out, data3out,
    input  wire       data0oe, data1oe, data2oe, data3oe,
    output wire       data0in, data1in, data2in, data3in,
    output wire [3:0] spidataout,
    output wire       spidclk,
    output wire       spisce
);
    parameter enable_sim = "false";
    parameter lpm_type = "cyclonev_asmiblock";
    localparam [31:0] WIN = 32'h00C0_0000;

    reg [7:0] mem [0:1048575];
    reg [1023:0] file;
    integer k;
    reg addr4 = 1'b0, wel = 1'b0;
    integer errors = 0, reads = 0, cmds = 0;
    initial begin
        for (k = 0; k < 1048576; k = k + 1) mem[k] = 8'hFF;
        if ($value$plusargs("flash=%s", file)) $readmemh(file, mem);
        addr4 = $test$plusargs("addr4");
    end
    function [7:0] at(input [31:0] a);
        at = (a >= WIN && a < WIN + 32'd1048576) ? mem[a - WIN] : 8'hFF;
    endfunction

    reg [7:0]  cmd, sh;
    integer    nbits;                       // bits clocked in since the flash was selected
    reg [31:0] addr;
    reg        out_on;                      // READ's data phase
    reg [7:0]  ob;                          // the byte going out
    integer    obit;
    reg        miso = 1'b1;               // high while deselected (the board's pull-up)
    assign data1in = miso;
    assign data0in = 1'b1;
    assign data2in = 1'b1;
    assign data3in = 1'b1;
    assign spidataout = 4'd0;
    assign spidclk = 1'b0;
    assign spisce = 1'b1;

    always @(negedge sce) begin
        nbits = 0; out_on = 1'b0; addr = 32'd0;
        if (oe !== 1'b0 || data0oe !== 1'b1 || data1oe !== 1'b0 || data2oe !== 1'b1 || data2out !== 1'b1 ||
            data3oe !== 1'b1 || data3out !== 1'b1) begin
            $display("EPCQ: selected with the pins set wrong (oe %b, oe0..3 %b%b%b%b)", oe, data0oe, data1oe,
                     data2oe, data3oe);
            errors = errors + 1;
        end
    end
    always @(posedge sce) begin             // a command of one byte acts as the flash is deselected
        miso <= 1'b1;
        if (nbits == 8) begin
            cmds = cmds + 1;
            case (cmd)
                8'h06: wel = 1'b1;
                8'h04: wel = 1'b0;
                8'hB7: if (wel) addr4 = 1'b1; else begin $display("EPCQ: B7h without WREN"); errors = errors + 1; end
                8'hE9: if (wel) addr4 = 1'b0; else begin $display("EPCQ: E9h without WREN"); errors = errors + 1; end
                default: begin $display("EPCQ: command %02xh not expected", cmd); errors = errors + 1; end
            endcase
        end else if (nbits > 8 && cmd == 8'h03) begin
            reads = reads + 1;
        end else if (nbits != 0) begin
            $display("EPCQ: deselected after %0d bits (command %02xh)", nbits, cmd);
            errors = errors + 1;
        end
    end

    // the clock: no faster than 50 MHz either half
    realtime t_rise = 0, t_fall = 0;
    always @(posedge dclk) if (!sce) begin
        if ($realtime - t_fall < 9.0) begin $display("EPCQ: DCLK low only %0t", $realtime - t_fall); errors = errors + 1; end
        t_rise = $realtime;
        sh = {sh[6:0], data0out};
        nbits = nbits + 1;
        if (nbits == 8) begin
            cmd = sh;
            if (cmd == 8'h03) addr = 32'd0;
        end else if (nbits > 8 && cmd == 8'h03 && !out_on) begin
            if (nbits % 8 == 0) addr = {addr[23:0], sh};
            if (nbits == (addr4 ? 40 : 32)) begin
                if (!addr4) addr = addr & 32'h00FF_FFFF;
                out_on = 1'b1; obit = 0; ob = at(addr);
            end
        end else if (nbits > 8 && cmd != 8'h03) begin
            if (nbits == 9) begin $display("EPCQ: data after command %02xh", cmd); errors = errors + 1; end
        end
    end
    always @(negedge dclk) if (!sce) begin
        if ($realtime - t_rise < 9.0) begin $display("EPCQ: DCLK high only %0t", $realtime - t_rise); errors = errors + 1; end
        t_fall = $realtime;
        if (out_on) begin
            miso <= #7 ob[7 - obit];
            obit = obit + 1;
            if (obit == 8) begin obit = 0; addr = addr + 32'd1; ob = at(addr); end
        end
    end
endmodule
`default_nettype wire
