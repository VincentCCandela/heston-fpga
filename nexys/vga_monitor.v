
module vga_monitor (
    input wire clk,
    input wire rst,

    // PDE engine monitoring
    input wire pde_busy,
    input wire pde_done_pulse,

    // PF engine monitoring
    input wire pf_busy,
    input wire pf_done_pulse,

    output reg hsync,
    output reg vsync,
    output reg [3:0] red,
    output reg [3:0] green,
    output reg [3:0] blue
);

    // ------------------------------------------------
    // VGA timing: 640x480 @ 60 Hz
    // ------------------------------------------------

    localparam H_VISIBLE = 640;
    localparam H_FRONT  = 16;
    localparam H_SYNC   = 96;
    localparam H_BACK   = 48;
    localparam H_TOTAL  = 800;

    localparam V_VISIBLE = 480;
    localparam V_FRONT  = 10;
    localparam V_SYNC   = 2;
    localparam V_BACK   = 33;
    localparam V_TOTAL  = 525;

    reg pixel_clk;
    reg [9:0] h_count;
    reg [9:0] v_count;

    // Divide 50 MHz by 2
    always @(posedge clk) begin
        if (rst)
            pixel_clk <= 0;
        else
            pixel_clk <= ~pixel_clk;
    end

    // ------------------------------------------------
    // VGA counters
    // ------------------------------------------------

    always @(posedge pixel_clk) begin
        if (rst) begin
            h_count <= 0;
            v_count <= 0;
        end else begin
            if (h_count == H_TOTAL - 1) begin
                h_count <= 0;

                if (v_count == V_TOTAL - 1)
                    v_count <= 0;
                else
                    v_count <= v_count + 1'b1;
            end else begin
                h_count <= h_count + 1'b1;
            end
        end
    end

    // ------------------------------------------------
    // Sync signals
    // ------------------------------------------------

    always @(*) begin
        hsync = ~((h_count >= H_VISIBLE + H_FRONT) &&
                  (h_count < H_VISIBLE + H_FRONT + H_SYNC));

        vsync = ~((v_count >= V_VISIBLE + V_FRONT) &&
                  (v_count < V_VISIBLE + V_FRONT + V_SYNC));
    end

    // ------------------------------------------------
    // Character buffer: 80 x 60
    // ------------------------------------------------

    reg [7:0] char_mem [0:4799];

    integer i;

    initial begin
        for (i = 0; i < 4800; i = i + 1)
            char_mem[i] = 8'h20;

        // Header
        char_mem[0]  = "F";
        char_mem[1]  = "P";
        char_mem[2]  = "G";
        char_mem[3]  = "A";
        char_mem[4]  = " ";
        char_mem[5]  = "H";
        char_mem[6]  = "F";
        char_mem[7]  = "T";
        char_mem[8]  = " ";
        char_mem[9]  = "E";
        char_mem[10] = "N";
        char_mem[11] = "G";
        char_mem[12] = "I";
        char_mem[13] = "N";
        char_mem[14] = "E";
        char_mem[15] = " ";
        char_mem[16] = "M";
        char_mem[17] = "O";
        char_mem[18] = "N";
        char_mem[19] = "I";
        char_mem[20] = "T";
        char_mem[21] = "O";
        char_mem[22] = "R";

        // PDE section: row 2
        char_mem[160] = "P";
        char_mem[161] = "D";
        char_mem[162] = "E";

        // PDE status label
        char_mem[170] = "S";
        char_mem[171] = "T";
        char_mem[172] = "A";
        char_mem[173] = "T";
        char_mem[174] = "U";
        char_mem[175] = "S";

        // PDE cycles label: row 3
        char_mem[240] = "C";
        char_mem[241] = "Y";
        char_mem[242] = "C";
        char_mem[243] = "L";
        char_mem[244] = "E";
        char_mem[245] = "S";

        // PF section: row 5
        char_mem[400] = "P";
        char_mem[401] = "F";

        // PF status label
        char_mem[410] = "S";
        char_mem[411] = "T";
        char_mem[412] = "A";
        char_mem[413] = "T";
        char_mem[414] = "U";
        char_mem[415] = "S";

        // PF cycles label: row 6
        char_mem[480] = "C";
        char_mem[481] = "Y";
        char_mem[482] = "C";
        char_mem[483] = "L";
        char_mem[484] = "E";
        char_mem[485] = "S";
    end

    // ------------------------------------------------
    // Status tracking
    // ------------------------------------------------

    localparam IDLE = 2'b00;
    localparam RUN  = 2'b01;
    localparam DONE = 2'b10;

    reg [1:0] pde_status;
    reg [1:0] pf_status;

    reg [31:0] pde_cycle_count;
    reg [31:0] pf_cycle_count;

    reg [31:0] pde_cycles_display;
    reg [31:0] pf_cycles_display;

    always @(posedge clk) begin
        if (rst) begin
            pde_status <= IDLE;
            pf_status  <= IDLE;

            pde_cycle_count <= 0;
            pf_cycle_count  <= 0;

            pde_cycles_display <= 0;
            pf_cycles_display  <= 0;
        end else begin

            // PDE cycle counting
            if (pde_busy)
                pde_cycle_count <= pde_cycle_count + 1'b1;

            if (pde_done_pulse) begin
                pde_status <= DONE;
                pde_cycles_display <= pde_cycle_count;
                pde_cycle_count <= 0;
            end else if (pde_busy) begin
                pde_status <= RUN;
            end else if (pde_status != DONE) begin
                pde_status <= IDLE;
            end

            // PF cycle counting
            if (pf_busy)
                pf_cycle_count <= pf_cycle_count + 1'b1;

            if (pf_done_pulse) begin
                pf_status <= DONE;
                pf_cycles_display <= pf_cycle_count;
                pf_cycle_count <= 0;
            end else if (pf_busy) begin
                pf_status <= RUN;
            end else if (pf_status != DONE) begin
                pf_status <= IDLE;
            end
        end
    end

    // ------------------------------------------------
    // Hexadecimal conversion
    // ------------------------------------------------

    function [7:0] hex_ascii;
        input [3:0] nibble;
        begin
            if (nibble < 10)
                hex_ascii = 8'h30 + nibble;
            else
                hex_ascii = 8'h41 + nibble - 10;
        end
    endfunction

    // ------------------------------------------------
    // Status text and cycle-count display
    // ------------------------------------------------

    always @(posedge clk) begin
        if (rst) begin
            // PDE status
            char_mem[180] <= "I";
            char_mem[181] <= "D";
            char_mem[182] <= "L";
            char_mem[183] <= "E";

            // PF status
            char_mem[420] <= "I";
            char_mem[421] <= "D";
            char_mem[422] <= "L";
            char_mem[423] <= "E";

            // PDE cycles
            char_mem[250] <= "0";
            char_mem[251] <= "0";
            char_mem[252] <= "0";
            char_mem[253] <= "0";
            char_mem[254] <= "0";
            char_mem[255] <= "0";
            char_mem[256] <= "0";
            char_mem[257] <= "0";

            // PF cycles
            char_mem[490] <= "0";
            char_mem[491] <= "0";
            char_mem[492] <= "0";
            char_mem[493] <= "0";
            char_mem[494] <= "0";
            char_mem[495] <= "0";
            char_mem[496] <= "0";
            char_mem[497] <= "0";
        end else begin

            // PDE status
            case (pde_status)
                IDLE: begin
                    char_mem[180] <= "I";
                    char_mem[181] <= "D";
                    char_mem[182] <= "L";
                    char_mem[183] <= "E";
                end

                RUN: begin
                    char_mem[180] <= "R";
                    char_mem[181] <= "U";
                    char_mem[182] <= "N";
                    char_mem[183] <= " ";
                end

                DONE: begin
                    char_mem[180] <= "D";
                    char_mem[181] <= "O";
                    char_mem[182] <= "N";
                    char_mem[183] <= "E";
                end

                default: begin
                    char_mem[180] <= " ";
                    char_mem[181] <= " ";
                    char_mem[182] <= " ";
                    char_mem[183] <= " ";
                end
            endcase

            // PF status
            case (pf_status)
                IDLE: begin
                    char_mem[420] <= "I";
                    char_mem[421] <= "D";
                    char_mem[422] <= "L";
                    char_mem[423] <= "E";
                end

                RUN: begin
                    char_mem[420] <= "R";
                    char_mem[421] <= "U";
                    char_mem[422] <= "N";
                    char_mem[423] <= " ";
                end

                DONE: begin
                    char_mem[420] <= "D";
                    char_mem[421] <= "O";
                    char_mem[422] <= "N";
                    char_mem[423] <= "E";
                end

                default: begin
                    char_mem[420] <= " ";
                    char_mem[421] <= " ";
                    char_mem[422] <= " ";
                    char_mem[423] <= " ";
                end
            endcase

            // PDE cycle count: 8 hexadecimal digits
            char_mem[250] <= hex_ascii(pde_cycles_display[31:28]);
            char_mem[251] <= hex_ascii(pde_cycles_display[27:24]);
            char_mem[252] <= hex_ascii(pde_cycles_display[23:20]);
            char_mem[253] <= hex_ascii(pde_cycles_display[19:16]);
            char_mem[254] <= hex_ascii(pde_cycles_display[15:12]);
            char_mem[255] <= hex_ascii(pde_cycles_display[11:8]);
            char_mem[256] <= hex_ascii(pde_cycles_display[7:4]);
            char_mem[257] <= hex_ascii(pde_cycles_display[3:0]);

            // PF cycle count: 8 hexadecimal digits
            char_mem[490] <= hex_ascii(pf_cycles_display[31:28]);
            char_mem[491] <= hex_ascii(pf_cycles_display[27:24]);
            char_mem[492] <= hex_ascii(pf_cycles_display[23:20]);
            char_mem[493] <= hex_ascii(pf_cycles_display[19:16]);
            char_mem[494] <= hex_ascii(pf_cycles_display[15:12]);
            char_mem[495] <= hex_ascii(pf_cycles_display[11:8]);
            char_mem[496] <= hex_ascii(pf_cycles_display[7:4]);
            char_mem[497] <= hex_ascii(pf_cycles_display[3:0]);
        end
    end

    // ------------------------------------------------
    // Font ROM
    // 128 ASCII characters x 8 rows
    // ------------------------------------------------

    reg [7:0] font_mem [0:1023];

    initial begin
        $readmemh("font8x8.mem", font_mem);
    end

    // ------------------------------------------------
    // Pixel-to-character mapping
    // ------------------------------------------------

    wire active_video;

    assign active_video =
        (h_count < H_VISIBLE) &&
        (v_count < V_VISIBLE) && 
        (v_count >= 20);

    wire [6:0] char_col;
    wire [5:0] char_row;

    wire [2:0] pixel_col;
    wire [2:0] pixel_row;
    
    wire [9:0] y_offset;
    
    assign y_offset = (v_count >= 20) ? v_count - 20 : 0;

    assign char_row  = y_offset[9:3];
    assign pixel_row = y_offset[2:0];

    assign char_col  = h_count[9:3];
    assign pixel_col = h_count[2:0];


    wire [12:0] char_addr;

    assign char_addr = char_row * 80 + char_col;

    wire [7:0] current_char;

    assign current_char = (v_count < 8) ? 8'h20 : char_mem[char_addr];

    wire [9:0] font_addr;

    assign font_addr = {current_char[6:0], pixel_row};

    wire [7:0] font_line;

    assign font_line = font_mem[font_addr];

    wire pixel_on;

    assign pixel_on = font_line[pixel_col];

    // ------------------------------------------------
    // RGB output
    // ------------------------------------------------

    always @(posedge pixel_clk) begin
        if (rst) begin
            red   <= 0;
            green <= 0;
            blue  <= 0;
        end else begin
            if (active_video && pixel_on) begin
                red   <= 4'hF;
                green <= 4'hF;
                blue  <= 4'hF;
            end else begin
                red   <= 0;
                green <= 0;
                blue  <= 0;
            end
        end
    end

endmodule
