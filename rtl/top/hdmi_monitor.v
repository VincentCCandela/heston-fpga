// The board-alone builds' status screen on the C5G's HDMI port: eight pages of white text on black at 640 x 480,
// 60 Hz, all on the screen at once, through the board's HDMI transmitter (an Analog Devices ADV7513).
//
//   page     shows                   drawn by
//   000      the engines             the hardware: Yixuan Huang's VGA monitor (nexys/vga_monitor.v on the
//                                    partial-board branch), each engine's state and its CYCLES register in hexadecimal
//   001      the engines' load       the hardware: runs, runs in the last second, busy % of the last second, the
//                                    CYCLES register (clock cycles of the last run; it counts up while one runs) and
//                                    that time in milliseconds
//   010      processor and links     the hardware: instructions fetched in the last second, bytes in the last second
//                                    on the ESP-01S's and the USB link's two directions, the time since the start
//   011..111 the strategy's pages    the board's program (sw/lib/screen.c) writes their values; their labels are
//                                    here
//
// A page is 8 rows of 32 characters; all eight are in a 2 KB text memory (two M10K blocks) that the processor writes
// a byte at a time (rtl/soc/soc.v: 0x5000_0000 + 256 page + 32 row + column), and the hardware's numbers are drawn
// over it.  The screen is 80 x 60 characters: pages 000..011 down its left half, 100..111 down its right, a pair
// every 16 rows, so a text row holds at most one of the hardware's pages.  Each page's first row, its title, shows
// inverted.  No switch picks a page any more.  The labels are in the memory from the start, so the hardware's
// pages need no program.  The font is font8x8's (public domain) for ASCII 0x20..0x5F; lower case shows as upper
// case, a byte below 0x20 as a space, and a byte with bit 7 set inverted (dark on light).
//
// The four-section screen (FOUR = 1, the build's macro HDMI_FOUR): the engines (page 000), the processor and links
// (010), the strategy now (011) and the books (111), one under another, in characters twice the size (16 x 16
// pixels, 40 x 30 of them), the titles without the pages' numbers.  The same memory and the same program: pages 001,
// 100, 101 and 110 are written but not shown, and the engines' load is not counted.
//
// Timing: 800 x 525 pixel clocks a frame, the 25 MHz pixel clock the 50 MHz clock halved (59.5 frames a second; a
// screen takes it as 640 x 480 at 60 Hz).  Everything runs on the 50 MHz clock.  The pixel clock leaves a register
// and the data, DE and syncs (both low during the pulse) change as it falls, so the transmitter, which takes them
// as it rises, has 20 ns before and after.  The text starts 24 lines down and one character in; a character is
// fetched during the one before it.  A text row's numbers are turned into decimal in the blanking before it, so a
// row never shows parts of two values.
//
// The ADV7513 is set up over I2C with Terasic's register list for this chip (its boards' I2C_HDMI_Config.v), at
// about 7.9 kHz: a quarter of a bit per video line.  The list starts about 0.27 s after the FPGA starts (the chip
// wants 200 ms after power-up), is sent again whole if the chip leaves a byte unacknowledged, and runs again
// whenever the chip's interrupt line is low after it, which is when a screen has been plugged in or out.
`default_nettype none
module hdmi_monitor #(
    parameter        N      = 2,                // engines, 1 or 2
    parameter [23:0] NAME0  = "PDE",            // their names: three characters, padded with spaces
    parameter [23:0] NAME1  = "PF ",
    parameter        LEAN   = 0,               // 1: the hardware draws only page 0 and the time since the start: no
                                                // load, instruction or link counters (the LSV build, short of logic)
`ifdef HDMI_FOUR
    parameter        FOUR   = 1,               // 1: the four-section screen
`else
    parameter        FOUR   = 0,
`endif
    parameter        CLK_HZ = 50000000
) (
    input  wire        clk,                     // 50 MHz
    input  wire        rst,
    input  wire [1:0]  busy,                    // engine k is running
    input  wire [63:0] cycles,                  // engine k's CYCLES register in bits 32k+31 .. 32k
    input  wire [4:0]  ev,                      // one-clock pulses: {a byte out on the USB link, a byte in, a byte to
                                                // the ESP-01S, a byte from it, an instruction fetched}
    input  wire        scr_we,                  // the program's byte for the text, at 256 page + 32 row + column
    input  wire [10:0] scr_addr,
    input  wire [7:0]  scr_data,
    output reg         hdmi_clk = 1'b0,         // the transmitter's pixel clock, 25 MHz
    output reg         hdmi_de = 1'b0,
    output reg         hdmi_hs = 1'b1,
    output reg         hdmi_vs = 1'b1,
    output reg         hdmi_pix = 1'b0,         // all 24 data lines: 1 white, 0 black
    input  wire        hdmi_int,                // the transmitter's interrupt, low when it asks for attention
    inout  wire        i2c_scl,
    inout  wire        i2c_sda
);
    // ---- the frame: a pixel ends at every other clock (when the pixel clock falls) ----
    reg  [9:0] h = 10'd0, v = 10'd0;
    wire       step = hdmi_clk;
    wire       eol  = step && (h == 10'd799);
    wire       eof  = eol && (v == 10'd524);
    always @(posedge clk) begin
        hdmi_clk <= ~hdmi_clk;
        if (step) h <= eol ? 10'd0 : h + 10'd1;
        if (eol)  v <= eof ? 10'd0 : v + 10'd1;
    end

    // ---- what the board does, counted over seconds of CLK_HZ clocks ----
    reg  [25:0] tn = 26'd0;
    wire        tick = (tn == CLK_HZ - 1);
    always @(posedge clk) tn <= (rst || tick) ? 26'd0 : tn + 26'd1;

    wire [23:0] runs0, runs1;
    wire [15:0] rps0, rps1;
    wire [6:0]  pct0, pct1;
    generate if (LEAN == 0 && FOUR == 0) begin : g_e0     // the engines' load, page 1's
        hdmi_stats #(.CLK_HZ(CLK_HZ)) u_e0 (.clk(clk), .rst(rst), .tick(tick), .busy(busy[0]), .runs(runs0),
                                            .rps(rps0), .pct(pct0));
    end else begin : g_no_e0
        assign runs0 = 24'd0;
        assign rps0  = 16'd0;
        assign pct0  = 7'd0;
    end endgenerate
    generate if (N == 2 && LEAN == 0 && FOUR == 0) begin : g_e1
        hdmi_stats #(.CLK_HZ(CLK_HZ)) u_e1 (.clk(clk), .rst(rst), .tick(tick), .busy(busy[1]), .runs(runs1),
                                            .rps(rps1), .pct(pct1));
    end else begin : g_no_e1
        assign runs1 = 24'd0;
        assign rps1  = 16'd0;
        assign pct1  = 7'd0;
    end endgenerate
    wire [25:0] ips;
    wire [17:0] esp_in, esp_out, usb_in, usb_out;
    generate if (LEAN == 0) begin : g_rates
        hdmi_rate #(.W(26)) u_ips (.clk(clk), .rst(rst), .tick(tick), .ev(ev[0]), .rate(ips));
        hdmi_rate #(.W(18)) u_ei  (.clk(clk), .rst(rst), .tick(tick), .ev(ev[1]), .rate(esp_in));
        hdmi_rate #(.W(18)) u_eo  (.clk(clk), .rst(rst), .tick(tick), .ev(ev[2]), .rate(esp_out));
        hdmi_rate #(.W(18)) u_ui  (.clk(clk), .rst(rst), .tick(tick), .ev(ev[3]), .rate(usb_in));
        hdmi_rate #(.W(18)) u_uo  (.clk(clk), .rst(rst), .tick(tick), .ev(ev[4]), .rate(usb_out));
    end else begin : g_no_rates
        assign ips = 26'd0;
        assign {esp_in, esp_out, usb_in, usb_out} = 72'd0;
    end endgenerate

    // the time since the start, hh:mm:ss in decimal digits
    reg  [3:0] s0 = 4'd0, m0 = 4'd0, hr0 = 4'd0, hr1 = 4'd0;
    reg  [2:0] s1 = 3'd0, m1 = 3'd0;
    always @(posedge clk)
        if (rst) begin
            s0 <= 4'd0; s1 <= 3'd0; m0 <= 4'd0; m1 <= 3'd0; hr0 <= 4'd0; hr1 <= 4'd0;
        end else if (tick) begin
            s0 <= (s0 == 4'd9) ? 4'd0 : s0 + 4'd1;
            if (s0 == 4'd9) begin
                s1 <= (s1 == 3'd5) ? 3'd0 : s1 + 3'd1;
                if (s1 == 3'd5) begin
                    m0 <= (m0 == 4'd9) ? 4'd0 : m0 + 4'd1;
                    if (m0 == 4'd9) begin
                        m1 <= (m1 == 3'd5) ? 3'd0 : m1 + 3'd1;
                        if (m1 == 3'd5) begin
                            hr0 <= (hr0 == 4'd9) ? 4'd0 : hr0 + 4'd1;
                            if (hr0 == 4'd9) hr1 <= (hr1 == 4'd9) ? 4'd0 : hr1 + 4'd1;
                        end
                    end
                end
            end
        end

    // the engines' states for page 0: IDLE (0) until one first runs, then RUN (1) while it does, DONE (2) after
    reg  [1:0] ran = 2'b00;
    always @(posedge clk) ran <= rst ? 2'b00 : (ran | busy);
    wire [1:0] st0 = busy[0] ? 2'd1 : {ran[0], 1'b0};
    wire [1:0] st1 = busy[1] ? 2'd1 : {ran[1], 1'b0};
    // the states and counts as a frame starts: a frame shows one value of each (they change every clock in a run)
    reg  [3:0]  snap_st = 4'd0;
    reg  [63:0] snap_cy = 64'd0;
    always @(posedge clk) if (eof) begin snap_st <= {st1, st0}; snap_cy <= cycles; end

    // ---- the text: page p, row r, column c at 256 p + 32 r + c, the labels there from the start ----
    function [8*32-1:0] lj(input [8*32-1:0] s);           // a row: the string from its left, then spaces
        integer i, n;
        begin
            n = 0;
            for (i = 31; i >= 0; i = i - 1)
                if (n == 31 - i && s[8*i +: 8] == 8'd0) n = n + 1;
            lj = s << (8 * n);
            for (i = 0; i < 32; i = i + 1)
                if (i < n) lj[8*i +: 8] = " ";
        end
    endfunction
    localparam [8*32-1:0] SP = {32{" "}};
    localparam [8*32-1:0] T2 = FOUR ? lj("PROCESSOR AND LINKS") : lj("010 PROCESSOR AND LINKS");   // the titles
    localparam [8*32-1:0] T3 = FOUR ? lj("STRATEGY NOW") : lj("011 STRATEGY NOW");
    localparam [8*32-1:0] T7 = FOUR ? lj("BOOKS") : lj("111 BOOKS");
    localparam [8*256-1:0] PAGE0 = {lj("FPGA HFT ENGINE MONITOR"), SP, lj({{16{8'd0}}, NAME0, "       STATUS"}), lj("CYCLES"), SP,
                                    (N == 2) ? lj({{16{8'd0}}, NAME1, "       STATUS"}) : SP, (N == 2) ? lj("CYCLES") : SP,
                                    SP};
    localparam [8*256-1:0] PAGE1 = (LEAN != 0) ? {lj("001 ENGINE LOAD"), SP, lj("NOT IN THIS BUILD: NO ROOM"), {5{SP}}}
                                 : {(N == 2) ? {"001 ENGINE LOAD     ", NAME0, "      ", NAME1}
                                             : {"001 ENGINE LOAD              ", NAME0},
                                    SP, lj("RUNS"), lj("RUNS A SECOND"), lj("BUSY %"), lj("CYCLES"), lj("TIME MS"), SP};
    localparam [8*256-1:0] PAGE2 = (LEAN == 0)
        ? {T2, SP, lj("INSTRUCTIONS/S"), lj("WI-FI IN BYTES/S"), lj("WI-FI OUT BYTES/S"),
           lj("USB IN BYTES/S"), lj("USB OUT BYTES/S"), lj("TIME SINCE START")}
        : {T2, SP, lj("NOT IN THIS BUILD: NO ROOM"), {4{SP}}, lj("TIME SINCE START")};
    localparam [8*256-1:0] PAGE3 = {T3,
                                    lj("CYCLE"),
                                    lj("NEW YORK TIME"),
                                    lj("MARKET"),
                                    lj("STOCK"),
                                    lj("STEP"),
                                    lj("BOOKS DONE"),
                                    lj("ORDERS THIS CYCLE")};
    localparam [8*256-1:0] PAGE4 = {lj("100 LAST BOOK"),
                                    lj("STOCK            SPOT"),
                                    lj("LEGS             EXPIRIES"),
                                    lj("FIT VOL POINTS RMS"),
                                    lj("INSIDE           OF"),
                                    lj("ENGINE RUNS      BOOK S"),
                                    lj("CARRY S          EUROPEAN S"),
                                    lj("SURFACE S        MODEL S")};
    localparam [8*256-1:0] PAGE5 = {lj("101 TRADES THIS CYCLE"),
                                    lj("CANDIDATES       PASSING"),
                                    lj("ORDERS           FILLS"),
                                    lj("CANCELS          CLOSES"),
                                    lj("LAST ORDERS"),
                                    SP,
                                    SP,
                                    SP};
    localparam [8*256-1:0] PAGE6 = {lj("110 ACCOUNT"),
                                    lj("CAPITAL"),
                                    lj("REALIZED P&L"),
                                    lj("UNREALIZED P&L"),
                                    lj("FEES"),
                                    lj("OPEN RISK"),
                                    lj("POSITIONS        ORDERS"),
                                    lj("NEW TODAY")};
    localparam [8*256-1:0] PAGE7 = {T7,
                                    lj("STOCK      SPOT   FIT LEGS  SECS"),
                                    SP,
                                    SP,
                                    SP,
                                    SP,
                                    SP,
                                    SP};
    localparam [8*2048-1:0] TEXT = {PAGE0, PAGE1, PAGE2, PAGE3, PAGE4, PAGE5, PAGE6, PAGE7};

    (* ramstyle = "no_rw_check" *) reg [7:0] text [0:2047];   // a byte read as it is written may show either
    integer ti;
    initial for (ti = 0; ti < 2048; ti = ti + 1)                  // each page's title row inverted
        text[ti] = TEXT[8*(2047 - ti) +: 8] | (((ti % 256) < 32) ? 8'h80 : 8'h00);
    // the cell's page, row and column.  The eight pages: page b (000..011) at columns 4..35, page 4 + b (100..111) at
    // columns 44..75 (as fetched; each shows one column further right), the pair's rows at 2 + 16 b .. 9 + 16 b.  The
    // four sections: at columns 3..34 (shown at 4..35, the middle of the 40), their rows as fmap has them.
    // The four sections' text rows, top to bottom: a blank row, the engines (the title, then two rows an engine), the
    // processor and links (the title, rows 2..7), the strategy now (rows 0..7), the books (rows 0..7), with a blank row
    // between two sections when there is room (one engine)
    localparam [5:0] Y0 = 6'd1, Y1 = (N == 2) ? 6'd5 : 6'd3, Y2 = (N == 2) ? 6'd6 : 6'd5, Y3 = 6'd13,
                     Y7 = (N == 2) ? 6'd21 : 6'd22;     // Y1: the engines' last row
    function [6:0] fmap(input [5:0] y);          // {shown, page, row} of the text row y
        reg [5:0] j;
        begin
            j = y - Y0 - 6'd1;                   // the engines' rows: 0, 1 engine 0's 2, 3; 2, 3 engine 1's 5, 6
            fmap = 7'd0;
            if (y == Y0)                                fmap = {1'b1, 3'd0, 3'd0};
            else if (y > Y0 && y <= Y1)                 fmap = {1'b1, 3'd0, j[2:0] + 3'd2 + {2'b00, j[1]}};
            else if (y == Y2)                           fmap = {1'b1, 3'd2, 3'd0};
            else if (y > Y2 && y <= Y2 + 6'd6)          fmap = {1'b1, 3'd2, y[2:0] - Y2[2:0] + 3'd1};
            else if (y >= Y3 && y <= Y3 + 6'd7)         fmap = {1'b1, 3'd3, y[2:0] - Y3[2:0]};
            else if (y >= Y7 && y <= Y7 + 6'd7)         fmap = {1'b1, 3'd7, y[2:0] - Y7[2:0]};
        end
    endfunction
    reg  [10:0] ra = 11'd0;
    wire [6:0]  cx = FOUR ? {1'b0, h[9:4]} : h[9:3];   // the character cell under way; it fetches the next one's, column cx
    wire [6:0]  ry = v[9:3];
    wire [6:0]  rr = ry - 7'd2;
    wire [1:0]  band = rr[5:4];                  // the pair: pages band and 4 + band
    wire [6:0]  fm = fmap(v[9:4]);               // the four sections: this text row's {shown, page, row}
    wire [6:0]  fmn = fmap(v[9:4] + 6'd1);       // ... and the next one's
    wire [2:0]  r  = FOUR ? fm[2:0] : rr[2:0];   // the page's row
    wire        rgt = (cx >= 7'd44);
    wire [6:0]  cc = cx - (FOUR ? 7'd3 : rgt ? 7'd44 : 7'd4);
    wire [4:0]  c  = cc[4:0];                    // the page's column
    wire [2:0]  page = FOUR ? fm[5:3] : {rgt, band};
    wire        txt = (FOUR ? fm[6] : (ry >= 7'd2) && (ry <= 7'd57) && !rr[3]) && (cc[6:5] == 2'b00);
    // a character cell's last pixel, and the glyph's column and row under way (the four sections: each font pixel
    // two pixels wide and two lines high)
    wire        cell_end = step && (FOUR ? (h[3:0] == 4'd15) : (h[2:0] == 3'd7));
    wire [2:0]  gx = FOUR ? h[3:1] : h[2:0];
    wire [2:0]  gy = FOUR ? v[3:1] : v[2:0];
    always @(posedge clk) begin
        if (scr_we) text[scr_addr] <= scr_data;
        ra <= {page, r, c};
    end
    wire [7:0]  tq = text[ra];

    // page 0: the state words at columns 20..23, the CYCLES registers' hexadecimal digits at columns 10..17
    wire        eng1 = (N == 2) && (r >= 3'd5);
    wire [1:0]  st   = eng1 ? snap_st[3:2] : snap_st[1:0];
    reg  [7:0]  word;
    always @*
        case ({st, c[1:0]})
            4'b00_00: word = "I"; 4'b00_01: word = "D"; 4'b00_10: word = "L"; 4'b00_11: word = "E";
            4'b01_00: word = "R"; 4'b01_01: word = "U"; 4'b01_10: word = "N"; 4'b01_11: word = " ";
            4'b10_00: word = "D"; 4'b10_01: word = "O"; 4'b10_10: word = "N"; 4'b10_11: word = "E";
            default:  word = " ";
        endcase
    wire [2:0]  k    = 3'd1 - c[2:0];             // columns 10..17 show the count's nibbles 7..0
    wire [3:0]  nib  = snap_cy[{eng1, k, 2'b00} +: 4];
    wire [7:0]  hexc = (nib < 4'd10) ? {4'h3, nib} : 8'h37 + {4'h0, nib};
    wire        p0w  = (page == 3'd0) && (r == 3'd2 || (N == 2 && r == 3'd5)) && (c >= 5'd20) && (c <= 5'd23);
    wire        p0h  = (page == 3'd0) && (r == 3'd3 || (N == 2 && r == 3'd6)) && (c >= 5'd10) && (c <= 5'd17);

    // pages 1 and 2: a row's numbers in two fields of 9 columns, A at 14..22 and B at 23..31 (page 1: the engines,
    // engine 0 in B when it is the only one; page 2: B); page 1's row 6 in milliseconds: CYCLES x 2 is the time in
    // hundredths of a microsecond, so its digits from the third on, with a point after three, are milliseconds
    reg  [39:0] bcdA = 40'd0, bcd = 40'd0;      // field A's digits, and the converter's (field B's once it is done)
    wire        inB  = (c >= 5'd23);
    wire        inA  = (c >= 5'd14) && !inB;
    wire        fA   = (LEAN == 0) && (page == 3'd1) && (N == 2) && (r >= 3'd2) && (r <= 3'd6);
    wire        fB   = (LEAN == 0) && ((page == 3'd1) || (page == 3'd2)) && (r >= 3'd2) && (r <= 3'd6);
    wire        msr  = (page == 3'd1) && (r == 3'd6);
    wire [3:0]  o    = inB ? 4'd15 - c[3:0] : 4'd6 - c[3:0];   // 31 - c, 22 - c: 0 at the field's right end
    wire        dot  = msr && (o == 4'd3);
    wire [3:0]  di   = !msr ? o : (o < 4'd3) ? o + 4'd2 : o + 4'd1;
    wire [3:0]  dig  = inB ? bcd[{di, 2'b00} +: 4] : bcdA[{di, 2'b00} +: 4];
    // a leading 0 is a space: seen is set once a field's digit that is not 0 has gone by (the cells go left to right)
    reg         seen = 1'b0;
    wire        nz   = (dig != 4'd0);
    wire        show = ((o != 4'd8) && seen) || nz || (di == 4'd0) || (msr && di <= 4'd5);
    always @(posedge clk) if (cell_end) seen <= (o == 4'd8) ? nz : (seen | nz);
    wire [7:0]  numc = dot ? "." : show ? {4'h3, dig} : " ";
    wire        num  = (fA && inA) || (fB && inB);
    // page 2's row 7: the time since the start at columns 24..31
    wire        upt  = (page == 3'd2) && (r == 3'd7) && (c >= 5'd24);
    reg  [7:0]  uptc;
    always @*
        case (c[2:0])
            3'd0: uptc = {4'h3, hr1};        3'd1: uptc = {4'h3, hr0};        3'd2: uptc = ":";
            3'd3: uptc = {5'b00110, m1};     3'd4: uptc = {4'h3, m0};         3'd5: uptc = ":";
            3'd6: uptc = {5'b00110, s1};     default: uptc = {4'h3, s0};
        endcase

    // the character, then its row of pixels as the cell before it ends
    // a byte's glyph: 0x20..0x7F as ASCII (lower case as upper case), a space below 0x20; bit 7 inverts it
    function [6:0] gl(input [7:0] a);
        gl = {a[7], (a[6:5] == 2'b00) ? 6'd0 : {a[6], a[4:0]}};
    endfunction
    reg  [6:0]  gch = 7'd0;                     // {inverted, glyph}
    always @(posedge clk)
        gch <= !txt ? 7'd0 : p0w ? gl(word) : p0h ? gl(hexc) : num ? gl(numc) : upt ? gl(uptc) : gl(tq);
    function [63:0] font(input [5:0] gi);        // ASCII 0x20 + gi: row r in bits 8r+7 .. 8r, leftmost pixel lowest
        case (gi)
            6'd0 : font = 64'h0000000000000000;   6'd1 : font = 64'h00180018183C3C18;   // ' ' '!'
            6'd2 : font = 64'h0000000000003636;   6'd3 : font = 64'h0036367F367F3636;   // '"' '#'
            6'd4 : font = 64'h000C1F301E033E0C;   6'd5 : font = 64'h0063660C18336300;   // '$' '%'
            6'd6 : font = 64'h006E333B6E1C361C;   6'd7 : font = 64'h0000000000030606;   // '&' "'"
            6'd8 : font = 64'h00180C0606060C18;   6'd9 : font = 64'h00060C1818180C06;   // '(' ')'
            6'd10: font = 64'h0000663CFF3C6600;   6'd11: font = 64'h00000C0C3F0C0C00;   // '*' '+'
            6'd12: font = 64'h060C0C0000000000;   6'd13: font = 64'h000000003F000000;   // ',' '-'
            6'd14: font = 64'h000C0C0000000000;   6'd15: font = 64'h000103060C183060;   // '.' '/'
            6'd16: font = 64'h003E676F7B73633E;   6'd17: font = 64'h003F0C0C0C0C0E0C;   // '0' '1'
            6'd18: font = 64'h003F33061C30331E;   6'd19: font = 64'h001E33301C30331E;   // '2' '3'
            6'd20: font = 64'h0078307F33363C38;   6'd21: font = 64'h001E3330301F033F;   // '4' '5'
            6'd22: font = 64'h001E33331F03061C;   6'd23: font = 64'h000C0C0C1830333F;   // '6' '7'
            6'd24: font = 64'h001E33331E33331E;   6'd25: font = 64'h000E18303E33331E;   // '8' '9'
            6'd26: font = 64'h000C0C00000C0C00;   6'd27: font = 64'h060C0C00000C0C00;   // ':' ';'
            6'd28: font = 64'h00180C0603060C18;   6'd29: font = 64'h00003F00003F0000;   // '<' '='
            6'd30: font = 64'h00060C1830180C06;   6'd31: font = 64'h000C000C1830331E;   // '>' '?'
            6'd32: font = 64'h001E037B7B7B633E;   6'd33: font = 64'h0033333F33331E0C;   // '@' 'A'
            6'd34: font = 64'h003F66663E66663F;   6'd35: font = 64'h003C66030303663C;   // 'B' 'C'
            6'd36: font = 64'h001F36666666361F;   6'd37: font = 64'h007F46161E16467F;   // 'D' 'E'
            6'd38: font = 64'h000F06161E16467F;   6'd39: font = 64'h007C66730303663C;   // 'F' 'G'
            6'd40: font = 64'h003333333F333333;   6'd41: font = 64'h001E0C0C0C0C0C1E;   // 'H' 'I'
            6'd42: font = 64'h001E333330303078;   6'd43: font = 64'h006766361E366667;   // 'J' 'K'
            6'd44: font = 64'h007F66460606060F;   6'd45: font = 64'h0063636B7F7F7763;   // 'L' 'M'
            6'd46: font = 64'h006363737B6F6763;   6'd47: font = 64'h001C36636363361C;   // 'N' 'O'
            6'd48: font = 64'h000F06063E66663F;   6'd49: font = 64'h00381E3B3333331E;   // 'P' 'Q'
            6'd50: font = 64'h006766363E66663F;   6'd51: font = 64'h001E33380E07331E;   // 'R' 'S'
            6'd52: font = 64'h001E0C0C0C0C2D3F;   6'd53: font = 64'h003F333333333333;   // 'T' 'U'
            6'd54: font = 64'h000C1E3333333333;   6'd55: font = 64'h0063777F6B636363;   // 'V' 'W'
            6'd56: font = 64'h0063361C1C366363;   6'd57: font = 64'h001E0C0C1E333333;   // 'X' 'Y'
            6'd58: font = 64'h007F664C1831637F;   6'd59: font = 64'h001E06060606061E;   // 'Z' '['
            6'd60: font = 64'h00406030180C0603;   6'd61: font = 64'h001E18181818181E;   // backslash ']'
            6'd62: font = 64'h0000000063361C08;   6'd63: font = 64'hFF00000000000000;   // '^' '_'
            default: font = 64'd0;
        endcase
    endfunction
    function [7:0] frow(input [8:0] a);          // row a[2:0] of glyph a[8:3]
        reg [63:0] f;
        begin f = font(a[8:3]); frow = f[{a[2:0], 3'b000} +: 8]; end
    endfunction
    wire [7:0]  fq = frow({gch[5:0], gy});
    reg  [7:0]  prow = 8'd0;
    always @(posedge clk)
        if (step) begin
            hdmi_de  <= (h < 10'd640) && (v < 10'd480);
            hdmi_hs  <= !((h >= 10'd656) && (h < 10'd752));
            hdmi_vs  <= !((v >= 10'd490) && (v < 10'd492));
            hdmi_pix <= prow[gx];
            if (cell_end) prow <= fq ^ {8{gch[6]}};
        end

    // ---- the next text row's numbers in decimal, in the blanking of the row before's last line ----
    // a value's 33 bits are shifted in one a clock, digits of 5 and more getting 3 first: field A, then field B
    function [32:0] eng_val(input [2:0] row, input [23:0] n, input [15:0] ps, input [6:0] pc, input [31:0] cy);
        case (row)
            3'd2:    eng_val = {9'd0, n};
            3'd3:    eng_val = {17'd0, ps};
            3'd4:    eng_val = {26'd0, pc};
            3'd5:    eng_val = {1'b0, cy};
            default: eng_val = {cy, 1'b0};
        endcase
    endfunction
    function [39:0] add3(input [39:0] b);
        integer j;
        for (j = 0; j < 10; j = j + 1) add3[4*j +: 4] = (b[4*j +: 4] >= 4'd5) ? b[4*j +: 4] + 4'd3 : b[4*j +: 4];
    endfunction
    wire [2:0]  rn   = FOUR ? fmn[2:0] : r + 3'd1;                 // the next text row's row of its page
    reg  [32:0] lnk;
    always @*
        case (rn)
            3'd2: lnk = {7'd0, ips};
            3'd3: lnk = {15'd0, esp_in};
            3'd4: lnk = {15'd0, esp_out};
            3'd5: lnk = {15'd0, usb_in};
            default: lnk = {15'd0, usb_out};
        endcase
    wire [32:0] e0v  = eng_val(rn, runs0, rps0, pct0, snap_cy[31:0]);
    wire [32:0] valA = e0v;
    wire [32:0] valB = (FOUR || band == 2'd2) ? lnk : (N == 2) ? eng_val(rn, runs1, rps1, pct1, snap_cy[63:32]) : e0v;
    reg  [32:0] bin = 33'd0;
    reg  [5:0]  it = 6'd0;
    reg         ph = 1'b0;                      // field A under way
    wire [39:0] adj = add3(bcd);
    always @(posedge clk)
        if (step && h == 10'd640 && (FOUR ? v[3:0] == 4'd15 : v[2:0] == 3'd7)) begin
            bin <= (N == 2 && !FOUR) ? valA : valB; bcd <= 40'd0; it <= 6'd33; ph <= (N == 2 && !FOUR);
        end else if (it != 6'd0) begin
            {bcd, bin} <= {adj, bin} << 1;
            it <= it - 6'd1;
        end else if (ph) begin
            bcdA <= bcd; bin <= valB; bcd <= 40'd0; it <= 6'd33; ph <= 1'b0;
        end

    // ---- the transmitter's set-up: Terasic's list, written to I2C address 0x72 ----
    function [15:0] adv(input [4:0] i);                  // {register, value}
        case (i)
            5'd0 : adv = 16'h9803;  5'd1 : adv = 16'h0100;  5'd2 : adv = 16'h0218;  5'd3 : adv = 16'h0300;
            5'd4 : adv = 16'h1470;  5'd5 : adv = 16'h1520;  5'd6 : adv = 16'h1630;  5'd7 : adv = 16'h1846;
            5'd8 : adv = 16'h4080;  5'd9 : adv = 16'h4110;  5'd10: adv = 16'h49A8;  5'd11: adv = 16'h5510;
            5'd12: adv = 16'h5608;  5'd13: adv = 16'h96F6;  5'd14: adv = 16'h7307;  5'd15: adv = 16'h761F;
            5'd16: adv = 16'h9803;  5'd17: adv = 16'h9902;  5'd18: adv = 16'h9AE0;  5'd19: adv = 16'h9C30;
            5'd20: adv = 16'h9D61;  5'd21: adv = 16'hA2A4;  5'd22: adv = 16'hA3A4;  5'd23: adv = 16'hA504;
            5'd24: adv = 16'hAB40;  5'd25: adv = 16'hAF16;  5'd26: adv = 16'hBA60;  5'd27: adv = 16'hD1FF;
            5'd28: adv = 16'hDE10;  5'd29: adv = 16'hE460;  5'd30: adv = 16'hFA7D;  default: adv = 16'h9803;
        endcase
    endfunction

    // The video lines pace it: a write takes 128 lines, 32 slots of 4 quarters with a quarter ending at each line's
    // end, so a frame's first 512 lines hold 4 writes and the 31 take 8 frames.  Slot 0 is the start, 1..27 the 24
    // bits with an acknowledge after each byte, 28 the stop, 29..31 the bus left free; SCL is low in a slot's first
    // half, SDA changes in its second quarter and an acknowledge is read in its last.  A write not acknowledged
    // sends the whole list again.
    reg  [4:0] fc = 5'd0;                      // frames: 0..15 waiting, 16..23 the list, 24 done
    reg        nack = 1'b0, scl = 1'b1, sda = 1'b1;
    reg  [1:0] int_s = 2'b11;
    wire [4:0] idx  = {fc[2:0], v[8:7]};       // the write in these lines
    wire [4:0] slot = v[6:2];
    wire [1:0] q    = v[1:0];
    wire       on   = (fc[4:3] == 2'b10) && !v[9] && (idx != 5'd31);
    wire [15:0] rv  = adv(idx);
    wire [26:0] bits = {8'h72, 1'b1, rv[15:8], 1'b1, rv[7:0], 1'b1};
    wire       ack  = (slot == 5'd9) || (slot == 5'd18) || (slot == 5'd27);
    always @(posedge clk) begin
        int_s <= {int_s[0], hdmi_int};
        if (rst) begin
            fc <= 5'd0; nack <= 1'b0; scl <= 1'b1; sda <= 1'b1;
        end else if (eol) begin
            if (!on) begin
                scl <= 1'b1; sda <= 1'b1;
            end else case (slot)
                5'd0:  begin scl <= 1'b1; if (q == 2'd2) sda <= 1'b0; end
                5'd28: begin scl <= q[1]; if (q == 2'd1) sda <= 1'b0; if (q == 2'd3) sda <= 1'b1; end
                5'd29, 5'd30, 5'd31: begin scl <= 1'b1; sda <= 1'b1; end
                default: begin
                    scl <= q[1];
                    if (q == 2'd1) sda <= bits[5'd27 - slot];
                    if (q == 2'd3 && ack && i2c_sda) nack <= 1'b1;
                end
            endcase
            if (eof) begin
                if (fc == 5'd23) begin fc <= nack ? 5'd16 : 5'd24; nack <= 1'b0; end
                else if (fc == 5'd24) begin if (!int_s[1]) fc <= 5'd16; end
                else fc <= fc + 5'd1;
            end
        end
    end
    assign i2c_scl = scl ? 1'bz : 1'b0;
    assign i2c_sda = sda ? 1'bz : 1'b0;
endmodule

// an engine's runs, its runs in the last second and the busy share of the last second
module hdmi_stats #(
    parameter CLK_HZ = 50000000
) (
    input  wire        clk,
    input  wire        rst,
    input  wire        tick,                    // a second has passed
    input  wire        busy,
    output reg  [23:0] runs = 24'd0,            // runs ended since the start
    output reg  [15:0] rps = 16'd0,             // runs ended in the last second
    output reg  [6:0]  pct = 7'd0               // the last second's busy clocks, in hundredths of the second
);
    localparam integer PER = CLK_HZ / 100;      // busy clocks to a hundredth
    reg        busy_q = 1'b0;
    reg [15:0] n = 16'd0;
    reg [18:0] sub = 19'd0;
    reg [6:0]  pn = 7'd0;
    wire       done = busy_q & ~busy;
    always @(posedge clk) begin
        busy_q <= busy;
        if (rst) begin
            runs <= 24'd0; rps <= 16'd0; pct <= 7'd0; n <= 16'd0; sub <= 19'd0; pn <= 7'd0;
        end else begin
            if (done) runs <= runs + 24'd1;
            if (tick) begin
                rps <= n; n <= {15'd0, done};
                pct <= pn; pn <= 7'd0; sub <= 19'd0;
            end else begin
                if (done && n != 16'hFFFF) n <= n + 16'd1;
                if (busy) begin
                    if ({13'd0, sub} == PER - 1) begin sub <= 19'd0; pn <= pn + 7'd1; end
                    else sub <= sub + 19'd1;
                end
            end
        end
    end
endmodule

// pulses counted over a second: the count of the last one
module hdmi_rate #(
    parameter W = 18
) (
    input  wire         clk,
    input  wire         rst,
    input  wire         tick,
    input  wire         ev,
    output reg  [W-1:0] rate = {W{1'b0}}
);
    reg [W-1:0] n = {W{1'b0}};
    always @(posedge clk)
        if (rst) begin
            n <= {W{1'b0}}; rate <= {W{1'b0}};
        end else if (tick) begin
            rate <= n; n <= {{(W-1){1'b0}}, ev};
        end else if (ev && n != {W{1'b1}}) n <= n + 1'b1;
endmodule
`default_nettype wire
