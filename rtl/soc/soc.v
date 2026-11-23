// The board's own processor (docs/all_on_board.md): PicoRV32 (RV32IM) running from the board's SRAM, a second
// master on the engines' register bus, a UART to the ESP-01S, and a window of registers for the USB link's
// interpreter (bus_bridge.v): load the program, start and stop the processor, read its orders.
//
// The processor's address map (bytes):
//   0x0000_0000 .. 0x0007_FFFF   SRAM, 512 KB: program, data, stack (sram_ctrl.v)
//   0x1000_0000                  UART to the ESP-01S: +0 send a byte (write); +4 the next byte received,
//                                bit 8 set if there was one (read, takes it); +8 status (bit 0 a byte waiting,
//                                bit 1 the sender busy, bit 2 a received byte was lost)
//   0x2000_0000 .. 0x2003_FFFF   the engines' register bus: word i is bus address i (16 bits)
//   0x3000_0000                  +0 the engines' busy flags; +4, +8 the cycle counter (low, high);
//                                +12 the orders ring's write pointer (the processor advances it);
//                                +16 the orders ring's read pointer (the host's); +20 progress (any word, the
//                                host sees it); +24 the build's ID; 0x3000_1000 + 4 i: the orders ring, word i
//
// The host's window (bus addresses, the USB interpreter's 'W' and 'R'):
//   0x8000  control: bit 0 runs the processor (0 holds it in reset; the loader works only then; a start
//           clears the ring's write pointer and the progress word)
//   0x8001  status (read): bit 0 running, bit 1 trapped; bits 31:16 the progress word's low half
//   0x8002  the loader's base, a word address in the SRAM
//   0x8003  the orders ring's write pointer (read); 0x8004 its read pointer (read and write)
//   0x8005  progress (read)
//   0x9000 .. 0x9FFF   the loader's window: word i is SRAM word base + i (write; read back while stopped,
//                      one read behind)
//   0xA000 .. 0xA1FF   the orders ring (read)
`default_nettype none
module soc #(
    parameter CLK_HZ  = 50000000,
    parameter BAUD    = 1000000,
    parameter [31:0] ID = 32'h0,
    parameter RING_AW = 9
) (
    input  wire        clk,
    input  wire        rst,
    // the engines' register bus, as a second master (bus_arb.v)
    output reg         eng_we,
    output reg         eng_re,
    output reg  [15:0] eng_addr,
    output reg  [31:0] eng_wdata,
    input  wire [31:0] eng_rdata,       // valid the cycle after an accepted read
    input  wire        eng_gnt,         // this cycle's request was taken
    input  wire [7:0]  eng_busy,
    // the host's window (decoded by the top level: 0x8000 .. 0xBFFF)
    input  wire        h_we,
    input  wire        h_re,
    input  wire [15:0] h_addr,
    input  wire [31:0] h_wdata,
    output wire [31:0] h_rdata,         // valid the cycle after h_re
    // the SRAM controller
    output reg         ram_req,
    output reg         ram_we,
    output reg  [16:0] ram_addr,        // word address
    output reg  [31:0] ram_wdata,
    output reg  [3:0]  ram_wstrb,
    input  wire [31:0] ram_rdata,
    input  wire        ram_ready,
    // the ESP-01S's UART
    input  wire        esp_rxd,
    output wire        esp_txd
);
    localparam DIV = CLK_HZ / BAUD;

    // ---- control -----------------------------------------------------------------------------------------
    reg run, run_q;
    wire cpu_resetn = run & ~rst;
    wire starting = run & ~run_q;               // a run's first clock: the ring and progress start afresh
    always @(posedge clk) run_q <= rst ? 1'b0 : run;

    // ---- the processor --------------------------------------------------------------------------------------
    wire        mem_valid, mem_instr, trap;
    reg         mem_ready;
    wire [31:0] mem_addr, mem_wdata;
    wire [3:0]  mem_wstrb;
    reg  [31:0] mem_rdata;
    picorv32 #(
        .ENABLE_COUNTERS(1), .ENABLE_REGS_16_31(1), .ENABLE_REGS_DUALPORT(1), .BARREL_SHIFTER(1),
        .TWO_CYCLE_COMPARE(0), .TWO_CYCLE_ALU(0), .COMPRESSED_ISA(0), .CATCH_MISALIGN(1), .CATCH_ILLINSN(1),
        .ENABLE_PCPI(0), .ENABLE_MUL(1), .ENABLE_FAST_MUL(0), .ENABLE_DIV(1), .ENABLE_IRQ(0), .ENABLE_TRACE(0),
        .PROGADDR_RESET(32'h0000_0000), .STACKADDR(32'h0008_0000)
    ) u_cpu (
        .clk(clk), .resetn(cpu_resetn), .trap(trap),
        .mem_valid(mem_valid), .mem_instr(mem_instr), .mem_ready(mem_ready), .mem_addr(mem_addr),
        .mem_wdata(mem_wdata), .mem_wstrb(mem_wstrb), .mem_rdata(mem_rdata),
        .mem_la_read(), .mem_la_write(), .mem_la_addr(), .mem_la_wdata(), .mem_la_wstrb(),
        .pcpi_valid(), .pcpi_insn(), .pcpi_rs1(), .pcpi_rs2(), .pcpi_wr(1'b0), .pcpi_rd(32'd0),
        .pcpi_wait(1'b0), .pcpi_ready(1'b0), .irq(32'd0), .eoi(), .trace_valid(), .trace_data());

    // ---- UART to the ESP-01S ---------------------------------------------------------------------------
    wire [7:0] u_rx_byte, u_fifo_q;
    wire       u_rx_valid, u_fifo_empty, u_fifo_ovf, u_tx_ready;
    reg        u_fifo_rd, u_tx_valid;
    reg  [7:0] u_tx_byte;
    reg        u_lost;
    uart_rx #(.DIV(DIV)) u_rx (.clk(clk), .rst(rst), .rxd(esp_rxd), .data(u_rx_byte), .valid(u_rx_valid));
    sync_fifo #(.DW(8), .AW(10)) u_rxq (
        .clk(clk), .rst(rst), .wr(u_rx_valid), .din(u_rx_byte), .rd(u_fifo_rd), .dout(u_fifo_q),
        .empty(u_fifo_empty), .full(), .overflow(u_fifo_ovf));
    uart_tx #(.DIV(DIV)) u_tx (.clk(clk), .rst(rst), .data(u_tx_byte), .valid(u_tx_valid), .ready(u_tx_ready),
                              .txd(esp_txd));

    // ---- system registers ----------------------------------------------------------------------------------
    reg [63:0] cycles;
    reg [RING_AW-1:0] ring_w, ring_r;
    reg [31:0] progress;
    reg [31:0] ring [0:(1 << RING_AW) - 1];     // a block RAM: the processor writes it, the host reads it
    reg [31:0] ring_q;
    reg               ring_we;
    reg [RING_AW-1:0] ring_wa;
    reg [31:0]        ring_wd;
    reg [16:0] load_base;
    always @(posedge clk) begin
        if (ring_we) ring[ring_wa] <= ring_wd;
        ring_q <= ring[h_addr[RING_AW-1:0]];
    end

    always @(posedge clk) begin
        if (rst) cycles <= 64'd0;
        else cycles <= cycles + 64'd1;
    end

    // ---- the processor's accesses ----------------------------------------------------------------------
    localparam [2:0] M_IDLE = 3'd0, M_RAM = 3'd1, M_ENG = 3'd2, M_ENGR = 3'd3, M_DONE = 3'd4;
    reg [2:0] mstate;
    wire [3:0] region = mem_addr[31:28];
    wire host_ram = ~run;                       // the loader owns the SRAM while the processor is stopped
    reg        load_req, load_we;
    reg [16:0] load_addr;
    reg [31:0] load_wdata;

    always @(posedge clk) begin
        u_fifo_rd  <= 1'b0;
        u_tx_valid <= 1'b0;
        mem_ready  <= 1'b0;
        eng_we     <= 1'b0;
        eng_re     <= 1'b0;
        ring_we    <= 1'b0;
        if (rst || !cpu_resetn) begin
            mstate  <= M_IDLE;
            if (rst) begin
                ring_w   <= {RING_AW{1'b0}};
                progress <= 32'd0;
                u_lost   <= 1'b0;
            end
        end else if (starting) begin            // the processor's first fetch comes later
            mstate   <= M_IDLE;
            ring_w   <= {RING_AW{1'b0}};
            progress <= 32'd0;
            u_lost   <= 1'b0;
        end else begin
            if (u_fifo_ovf) u_lost <= 1'b1;
            case (mstate)
            M_IDLE: if (mem_valid && !mem_ready) begin
                case (region)
                4'h0: mstate <= M_RAM;
                4'h1: begin
                    case (mem_addr[3:2])
                        2'd0: if (|mem_wstrb) begin
                                  if (u_tx_ready) begin
                                      u_tx_byte <= mem_wdata[7:0]; u_tx_valid <= 1'b1; mem_ready <= 1'b1;
                                  end
                              end else begin mem_rdata <= 32'd0; mem_ready <= 1'b1; end
                        2'd1: begin
                                  mem_rdata <= {23'd0, ~u_fifo_empty, u_fifo_empty ? 8'd0 : u_fifo_q};
                                  if (!u_fifo_empty) u_fifo_rd <= 1'b1;
                                  mem_ready <= 1'b1;
                              end
                        default: begin mem_rdata <= {29'd0, u_lost, ~u_tx_ready, ~u_fifo_empty}; mem_ready <= 1'b1; end
                    endcase
                    if (mem_ready) mstate <= M_IDLE;
                end
                4'h2: begin
                    eng_addr  <= mem_addr[17:2];
                    eng_wdata <= mem_wdata;
                    eng_we    <= |mem_wstrb;
                    eng_re    <= ~|mem_wstrb;
                    mstate    <= M_ENG;
                end
                4'h3: begin
                    if (mem_addr[12]) begin
                        ring_we <= |mem_wstrb; ring_wa <= mem_addr[RING_AW+1:2]; ring_wd <= mem_wdata;
                        mem_rdata <= 32'd0;
                    end else case (mem_addr[4:2])
                        3'd0: mem_rdata <= {24'd0, eng_busy};
                        3'd1: mem_rdata <= cycles[31:0];
                        3'd2: mem_rdata <= cycles[63:32];
                        3'd3: begin
                                  if (|mem_wstrb) ring_w <= mem_wdata[RING_AW-1:0];
                                  mem_rdata <= {{(32-RING_AW){1'b0}}, ring_w};
                              end
                        3'd4: mem_rdata <= {{(32-RING_AW){1'b0}}, ring_r};
                        3'd5: begin
                                  if (|mem_wstrb) progress <= mem_wdata;
                                  mem_rdata <= progress;
                              end
                        3'd6: mem_rdata <= ID;
                        default: mem_rdata <= 32'd0;
                    endcase
                    mem_ready <= 1'b1;
                    mstate    <= M_DONE;
                end
                default: begin mem_rdata <= 32'd0; mem_ready <= 1'b1; mstate <= M_DONE; end
                endcase
            end
            M_RAM: if (ram_ready) begin mem_rdata <= ram_rdata; mem_ready <= 1'b1; mstate <= M_DONE; end
            M_ENG: if (eng_gnt) begin
                       if (eng_we) begin mem_ready <= 1'b1; mstate <= M_DONE; end
                       else mstate <= M_ENGR;
                   end else begin
                       eng_we <= eng_we; eng_re <= eng_re;       // ask again: the host's interpreter went first
                   end
            M_ENGR: begin mem_rdata <= eng_rdata; mem_ready <= 1'b1; mstate <= M_DONE; end
            M_DONE: mstate <= M_IDLE;
            default: mstate <= M_IDLE;
            endcase
        end
    end

    // the SRAM: the processor's accesses, or the loader's while it is stopped
    always @(*) begin
        if (host_ram) begin
            ram_req = load_req; ram_we = load_we; ram_addr = load_addr; ram_wdata = load_wdata; ram_wstrb = 4'hF;
        end else begin
            ram_req = (mstate == M_RAM); ram_we = |mem_wstrb; ram_addr = mem_addr[18:2]; ram_wdata = mem_wdata;
            ram_wstrb = mem_wstrb;
        end
    end

    // ---- the host's window --------------------------------------------------------------------------------
    reg [31:0] load_q;
    reg        load_pending;
    always @(posedge clk) begin
        if (rst) begin
            run <= 1'b0; ring_r <= {RING_AW{1'b0}}; load_base <= 17'd0; load_req <= 1'b0; load_pending <= 1'b0;
        end else begin
            if (load_req && ram_ready) begin
                load_req <= 1'b0;
                if (!load_we) load_q <= ram_rdata;
            end
            if (h_we) begin
                case (h_addr[15:12])
                4'h8: case (h_addr[3:0])
                    4'h0: run <= h_wdata[0];
                    4'h2: load_base <= h_wdata[16:0];
                    4'h4: ring_r <= h_wdata[RING_AW-1:0];
                    default: ;
                endcase
                4'h9: if (!run) begin
                    load_req <= 1'b1; load_we <= 1'b1; load_addr <= load_base + {5'd0, h_addr[11:0]};
                    load_wdata <= h_wdata;
                end
                default: ;
                endcase
            end
            if (h_re && h_addr[15:12] == 4'h9 && !run) begin
                load_req <= 1'b1; load_we <= 1'b0; load_addr <= load_base + {5'd0, h_addr[11:0]};
            end
        end
    end
    // reads: valid the cycle after h_re (the ring's word straight from its block RAM's output register); the
    // loader's read-back gives the word of the previous read of the window (read one word more and drop the
    // first), which is enough to check a load
    reg [31:0] h_q;
    reg        h_ring;
    assign h_rdata = h_ring ? ring_q : h_q;
    always @(posedge clk) begin
        h_ring <= (h_addr[15:12] == 4'hA);
        case (h_addr[15:12])
            4'h8: case (h_addr[3:0])
                4'h0: h_q <= {31'd0, run};
                4'h1: h_q <= {progress[15:0], 14'd0, trap, run};
                4'h2: h_q <= {15'd0, load_base};
                4'h3: h_q <= {{(32-RING_AW){1'b0}}, ring_w};
                4'h4: h_q <= {{(32-RING_AW){1'b0}}, ring_r};
                4'h5: h_q <= progress;
                default: h_q <= 32'd0;
            endcase
            4'h9: h_q <= load_q;
            default: h_q <= 32'd0;
        endcase
    end
endmodule
`default_nettype wire
