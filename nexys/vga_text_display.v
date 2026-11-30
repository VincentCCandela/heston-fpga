module vga_text_display (
    input wire clk,
    input wire rst,

    input wire [7:0] rx_data,
    input wire rx_valid,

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

    // Divide 50 MHz clock by 2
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
                    v_count <= v_count + 1;
            end else begin
                h_count <= h_count + 1;
            end
        end
    end

    // ------------------------------------------------
    // Sync signals
    // ------------------------------------------------

    always @(*) begin
        hsync = ~((h_count >= H_VISIBLE + H_FRONT) &&
                  (h_count <  H_VISIBLE + H_FRONT + H_SYNC));

        vsync = ~((v_count >= V_VISIBLE + V_FRONT) &&
                  (v_count <  V_VISIBLE + V_FRONT + V_SYNC));
    end

    // ------------------------------------------------
    // Character buffer
    // 80 columns x 60 rows
    // ------------------------------------------------

    reg [7:0] char_mem [0:4799];

    reg [6:0] cursor_x;
    reg [5:0] cursor_y;

    integer i;

    initial begin
    for (i = 0; i < 4800; i = i + 1)
        char_mem[i] = 8'h20;

    char_mem[0] = "H";
    char_mem[1] = "E";
    char_mem[2] = "L";
    char_mem[3] = "L";
    char_mem[4] = "O";
    end
    
    
    
    function [7:0] hex_to_ascii;
    input [3:0] hex;
    begin
        if (hex < 10)
            hex_to_ascii = hex + 8'h30;
        else
            hex_to_ascii = hex + 8'h37;
        end
    endfunction
        wire [7:0] hex_high;
        wire [7:0] hex_low;
        
        assign hex_high = hex_to_ascii(rx_data[7:4]);
        assign hex_low  = hex_to_ascii(rx_data[3:0]);

    // Character writing
    always @(posedge clk) begin
        if (rst) begin
            cursor_x <= 0;
            cursor_y <= 0;
        end else if (rx_valid) begin

            // Carriage return
            if (rx_data == 8'h0D) begin
                cursor_x <= 0;
            end

            // Line feed
            else if (rx_data == 8'h0A) begin
                cursor_x <= 0;

                if (cursor_y < 59)
                    cursor_y <= cursor_y + 1;
                else
                    cursor_y <= 0;
            end

            // Backspace
            else if (rx_data == 8'h08) begin
                if (cursor_x > 0) begin
                    cursor_x <= cursor_x - 1;
                    char_mem[cursor_y * 80 + cursor_x - 1]
                        <= 8'h20;
                end
            end

            // Printable ASCII
            else if (rx_data >= 8'h20 &&
                     rx_data <= 8'h7E) begin

    
            char_mem[cursor_y * 80 + cursor_x]
            <= hex_to_ascii(rx_data[7:4]);

        char_mem[cursor_y * 80 + cursor_x + 1]
            <= hex_to_ascii(rx_data[3:0]);

        if (cursor_x >= 78) begin
            cursor_x <= 0;

            if (cursor_y < 59)
                cursor_y <= cursor_y + 1;
            else
                cursor_y <= 0;
        end else begin
            cursor_x <= cursor_x + 2;
        end

            end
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
        (v_count < V_VISIBLE);

    wire [6:0] char_col;
    wire [5:0] char_row;

    wire [2:0] pixel_col;
    wire [2:0] pixel_row;

    assign char_col  = h_count[9:3];
    assign pixel_col = h_count[2:0];
    
    wire [9:0] y_offset;

    assign y_offset = (v_count >= 20) ? v_count - 20 : 0;
    
    assign char_row  = y_offset[9:3];
    assign pixel_row = y_offset[2:0];
    

    wire [12:0] char_addr;

    assign char_addr = char_row * 80 + char_col;

    wire [7:0] current_char;

    assign current_char = char_mem[char_addr];

    wire [9:0] font_addr;

    assign font_addr =
        {current_char[6:0], pixel_row};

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