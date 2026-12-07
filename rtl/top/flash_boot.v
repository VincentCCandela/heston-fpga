// The board's processor started from the configuration flash (the C5G's EPCQ256) at power-up, without the
// computer (WITH_FLASH_BOOT, rtl/top/heston_top.v).  The flash holds the bitstream from address 0 and, at
// BOOT_ADDR, a program image put there with it (tools/flash_board.py):
//   word 0      0x31544248 ("HBT1")
//   word 1      N, the program's words (1 to 131072: the SRAM's 512 KB)
//   word 2      the sum of the N words, modulo 2^32
//   word 3 on   the program, as sw/build.py's OUT.words: word 3 + i is SRAM word i
// each word with its low byte first.  Out of reset this reads the image through the FPGA's active-serial block
// (cyclonev_asmiblock, plain SPI at clk / (2 DIV)), writes the words through the processor's loader window as
// the computer's loader does over USB (host/hestonfpga/cpu.py: the base at 0x8002 every 4096 words, the words
// at 0x9000 on, then 0x8004 = 0 and 0x8000 = 1) and, if their sum is right, starts the processor.  No image
// (a blank flash, a wrong header): nothing is written, and the computer loads the board as before.  The USB
// interpreter waits (busy) meanwhile: under half a second for the largest program.
//
// Flash commands: WRITE ENABLE, ENTER 4-BYTE ADDRESS MODE (06h, B7h), READ (03h) with a 4-byte address, then
// WRITE ENABLE, EXIT 4-BYTE ADDRESS MODE, WRITE DISABLE (06h, E9h, 04h), so the address mode the configuration
// left does not matter and the flash is left in its power-up mode.  Nothing is written to the flash.
// The image's bytes may come bit-reversed (as the programming files store configuration data); the header's
// first word tells which, and every byte is then taken that way.
//
// result: 0 still reading, 1 started, 2 no image, 3 the words' sum was wrong (not started).
`default_nettype none
module flash_boot #(
    parameter [31:0] BOOT_ADDR = 32'h00C0_0000,
    parameter        DIV       = 2,             // clocks in each half of a DCLK period (12.5 MHz at 50 MHz)
    parameter        WAIT      = 50000          // clocks from reset to the first command (1 ms at 50 MHz)
) (
    input  wire        clk,
    input  wire        rst,
    output reg         busy,                    // the loader window is this module's
    output reg         h_we,
    output reg  [15:0] h_addr,
    output reg  [31:0] h_wdata,
    output reg  [1:0]  result
);
    localparam [31:0] MAGIC = 32'h3154_4248;
    localparam [31:0] MAX_WORDS = 32'd131072;

    // ---- the active-serial pins (standard SPI: DATA0 out, DATA1 in, DATA2 and DATA3 held high) -------------
    reg  dclk, ncs, mosi;
    wire miso;
    cyclonev_asmiblock u_as (
        .dclk(dclk), .sce(ncs), .oe(1'b0),
        .data0out(mosi), .data1out(1'b0), .data2out(1'b1), .data3out(1'b1),
        .data0oe(1'b1),  .data1oe(1'b0),  .data2oe(1'b1),  .data3oe(1'b1),
        .data0in(), .data1in(miso), .data2in(), .data3in(),
        .spidataout(), .spidclk(), .spisce());
    defparam u_as.enable_sim = "false";
    defparam u_as.lpm_type = "cyclonev_asmiblock";

    function [7:0] rev8(input [7:0] v);
        rev8 = {v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7]};
    endfunction
    function [31:0] rev_bytes(input [31:0] v);
        rev_bytes = {rev8(v[31:24]), rev8(v[23:16]), rev8(v[15:8]), rev8(v[7:0])};
    endfunction

    // ---- one byte each way, most significant bit first.  SPI mode 0: the flash takes DATA0 as DCLK rises
    // and changes DATA1 as it falls; DATA1 is taken here as DCLK rises, DIV clocks after it fell. ---------------
    reg        go;                              // a byte is being shifted
    reg  [7:0] tx, rx;
    reg  [2:0] bitn;
    reg  [3:0] pc;                              // clocks into the bit
    wire       byte_end = go && pc == 2 * DIV - 1 && bitn == 3'd7;     // rx holds the whole byte

    // ---- the sequence ---------------------------------------------------------------------------------------
    localparam [3:0] S_WAIT = 4'd0, S_WREN = 4'd1, S_EN4B = 4'd2, S_READ = 4'd3, S_ADDR = 4'd4, S_HDR = 4'd5,
                     S_DATA = 4'd6, S_WREN2 = 4'd7, S_EX4B = 4'd8, S_WRDI = 4'd9, S_START = 4'd10,
                     S_DONE = 4'd11, S_GAP = 4'd12;
    reg  [3:0]  st, next;                       // next: the command after the gap
    reg  [16:0] cnt;                            // the wait; the gap with the flash deselected; the start's writes
    reg  [1:0]  nb;                             // bytes into the address, or into the word
    reg  [31:0] w;                              // the word being read, low byte first
    reg  [1:0]  hdr;                            // header words read
    reg         rv;                             // the image's bytes are bit-reversed
    reg  [17:0] n, i;                           // words to read; index of the word being written
    reg  [31:0] sum, want;
    reg  [1:0]  wr;                             // loader writes still to make for the word just read

    wire [7:0]  b  = rv ? rev8(rx) : rx;        // the byte just read, as the image means it
    wire [31:0] wd = {b, w[31:8]};              // ...completing a word

    task send(input [7:0] v);
        begin tx <= v; mosi <= v[7]; bitn <= 3'd0; pc <= 4'd0; go <= 1'b1; end
    endtask
    task deselect(input [3:0] then_cmd);        // the flash deselected, then the gap, then then_cmd
        begin ncs <= 1'b1; next <= then_cmd; cnt <= 17'd0; st <= S_GAP; end
    endtask

    initial begin
        busy = 1'b1; h_we = 1'b0; h_addr = 16'd0; h_wdata = 32'd0; result = 2'd0;
        dclk = 1'b0; ncs = 1'b1; mosi = 1'b0; go = 1'b0; st = S_WAIT; next = S_WAIT; cnt = 17'd0; wr = 2'd0;
        rv = 1'b0; nb = 2'd0; hdr = 2'd0; w = 32'd0; n = 18'd0; i = 18'd0; sum = 32'd0; want = 32'd0;
        tx = 8'd0; rx = 8'd0; bitn = 3'd0; pc = 4'd0;
    end

    always @(posedge clk) begin
        h_we <= 1'b0;
        if (rst) begin
            busy <= 1'b1; result <= 2'd0; st <= S_WAIT; cnt <= 17'd0;
            dclk <= 1'b0; ncs <= 1'b1; mosi <= 1'b0; go <= 1'b0; wr <= 2'd0;
        end else begin
            if (go) begin                       // the byte being shifted
                if (pc == DIV - 1) begin
                    dclk <= 1'b1;
                    rx   <= {rx[6:0], miso};
                end
                if (pc == 2 * DIV - 1) begin
                    dclk <= 1'b0;
                    pc   <= 4'd0;
                    if (bitn == 3'd7) go <= 1'b0;
                    else begin bitn <= bitn + 3'd1; mosi <= tx[6]; tx <= {tx[6:0], 1'b0}; end
                end else begin
                    pc <= pc + 4'd1;
                end
            end

            if (wr == 2'd2) begin               // the word just read: its base every 4096 words, then the word
                h_we <= 1'b1; h_addr <= 16'h8002; h_wdata <= {14'd0, i}; wr <= 2'd1;
            end else if (wr == 2'd1) begin
                h_we <= 1'b1; h_addr <= {4'h9, i[11:0]}; h_wdata <= w; wr <= 2'd0; i <= i + 18'd1;
            end

            case (st)
            S_WAIT:  if (cnt == WAIT - 1) begin
                         cnt <= 17'd0; ncs <= 1'b0; send(8'h06); st <= S_WREN;
                     end else begin
                         cnt <= cnt + 17'd1;
                     end
            S_WREN:  if (byte_end) deselect(S_EN4B);
            S_EN4B:  if (byte_end) deselect(S_READ);
            S_READ:  if (byte_end) begin rv <= 1'b0; nb <= 2'd0; send(BOOT_ADDR[31:24]); st <= S_ADDR; end
            S_ADDR:  if (byte_end) begin
                         nb <= nb + 2'd1;
                         case (nb)
                             2'd0: send(BOOT_ADDR[23:16]);
                             2'd1: send(BOOT_ADDR[15:8]);
                             2'd2: send(BOOT_ADDR[7:0]);
                             default: begin send(8'h00); hdr <= 2'd0; st <= S_HDR; end   // nb wraps to 0
                         endcase
                     end
            S_HDR:   if (byte_end) begin
                         w  <= wd;
                         nb <= nb + 2'd1;
                         if (nb != 2'd3) begin
                             send(8'h00);
                         end else if (hdr == 2'd0) begin                     // the magic, in either byte order
                             if (wd == MAGIC) begin
                                 hdr <= 2'd1; send(8'h00);
                             end else if (rev_bytes(wd) == MAGIC) begin
                                 rv <= 1'b1; hdr <= 2'd1; send(8'h00);
                             end else begin
                                 result <= 2'd2; deselect(S_WREN2);
                             end
                         end else if (hdr == 2'd1) begin                     // the program's words
                             if (wd == 32'd0 || wd > MAX_WORDS) begin
                                 result <= 2'd2; deselect(S_WREN2);
                             end else begin
                                 n <= wd[17:0]; hdr <= 2'd2; send(8'h00);
                             end
                         end else begin                                      // their sum
                             want <= wd; sum <= 32'd0; i <= 18'd0; send(8'h00); st <= S_DATA;
                         end
                     end
            S_DATA:  if (byte_end) begin
                         w  <= wd;
                         nb <= nb + 2'd1;
                         if (nb != 2'd3) begin
                             send(8'h00);
                         end else begin                                      // a whole word: write it
                             sum <= sum + wd;
                             wr  <= (i[11:0] == 12'd0) ? 2'd2 : 2'd1;
                             if (i + 18'd1 == n) deselect(S_WREN2);
                             else send(8'h00);
                         end
                     end
            S_GAP:   if (wr == 2'd0) begin                                   // 160 ns deselected at least
                         if (cnt == 17'd7) begin
                             cnt <= 17'd0;
                             st  <= next;
                             if (next != S_START) ncs <= 1'b0;
                             case (next)
                                 S_EN4B:  send(8'hB7);
                                 S_READ:  send(8'h03);
                                 S_WREN2: send(8'h06);
                                 S_EX4B:  send(8'hE9);
                                 S_WRDI:  send(8'h04);
                                 default: ;
                             endcase
                         end else begin
                             cnt <= cnt + 17'd1;
                         end
                     end
            S_WREN2: if (byte_end) deselect(S_EX4B);
            S_EX4B:  if (byte_end) deselect(S_WRDI);
            S_WRDI:  if (byte_end) deselect(S_START);
            S_START: if (result == 2'd2) begin                               // no image: the computer's turn
                         busy <= 1'b0; st <= S_DONE;
                     end else if (sum != want) begin
                         result <= 2'd3; busy <= 1'b0; st <= S_DONE;
                     end else begin                                          // as host/hestonfpga/cpu.py starts it
                         cnt <= cnt + 17'd1;
                         if (cnt == 17'd0) begin h_we <= 1'b1; h_addr <= 16'h8004; h_wdata <= 32'd0; end
                         if (cnt == 17'd2) begin h_we <= 1'b1; h_addr <= 16'h8000; h_wdata <= 32'd1; end
                         if (cnt == 17'd4) begin result <= 2'd1; busy <= 1'b0; st <= S_DONE; end
                     end
            default: ;                                                       // S_DONE: until the next reset
            endcase
        end
    end
endmodule
`default_nettype wire
