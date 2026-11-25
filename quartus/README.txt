Quartus project for the Terasic Cyclone V GX Starter Kit (C5G, 5CGXFC5C6F27C7)
===============================================================================

STATUS: bates_c5g compiled with Quartus Prime Lite 24.1std.0 on Ubuntu 24.04
and verified on the board (2026-10-08): host/board_check.py finds every result
word, status word and cycle count identical to the simulator, and one
observation through the filter and back takes 2.0 ms (median; 3.1 ms at
most).  It fits with 16,315 of 29,080 ALMs (56 %), 421 of 446 M10K blocks
(94 %) and 150 of 150 DSP blocks.  Its first compile, before the change to
rtl/pde/pde_pcr.v below, met timing at 50 MHz in all four corners (worst
setup slack 8.46 ns, so about 85 MHz at most; hold met).  heston_c5g has not
been compiled.

2026-10-10: bates_c5g rebuilt with a jump law per segment (MODE bit 2, CAPS
bit 8, the table at 0x0200; docs/design.md sections 4 and 7).  16,417 ALMs
(56 %), 425 M10K blocks (95 %), 150 DSP blocks; timing met in all four
corners (worst setup slack 7.96 ns, worst hold slack 0.044 ns); no DSP input
chain (the check below gives 0); 11 minutes.  board_check, which now also
runs a solve with an intensity per expiry interval, one with a law per
interval and one with one law after it, finds every word identical to the
simulator.  The bitstream before it is kept as
output_files/bates_c5g_one_law_2026-10-08.sof.

2026-11-22: both revisions with the link switch and the ESP-01S link
(rtl/top/esp_link.v, esp01s/README.md).  bates_c5g: with the default fitter
seed it missed hold by 0.003 ns in the slow 0 C corner, on one path inside
the particle filter (pf_engine's j0_r[0] into the jump-weight multiplier's
input register in a DSP block, 1.09 ns of clock skew), not in the link.  With
SEED 2, now in bates_c5g.qsf's build block: 17,987 ALMs (62 %), 425 M10K and
150 DSP blocks, timing met in all four corners (worst setup slack 6.74 ns,
worst hold slack 0.018 ns), no DSP input chain (the check below prints 0).
On the board, host/board_check.py passes word for word over USB with SW0
down (one observation there and back: 2.04 ms median, as before the link)
and over Wi-Fi through the ESP-01S with SW0 up (8.4 ms median), and so do
esp01s/test/link_check.py and, with the first fit, host/pde_field_probe.py.
heston_c5g, compiled
for the first time: 17,874 ALMs (61 %), 415 M10K, 141 DSP blocks, worst setup
slack 7.28 ns, hold met in all four corners, no DSP input chain; on the
board for the first time, host/board_check.py over USB passes word for word
(2.03 ms median).  The bitstream before the link is kept as
output_files/bates_c5g_before_esp.sof.

2026-11-23, branch all-on-board (docs/all_on_board.md): heston_soc_c5g, the
Heston build with the board's own processor (rtl/soc/: PicoRV32 running from
the board's SRAM, a second master on the register bus).  With the default
fitter seed it missed hold by 0.007 ns in the slow 0 C corner, on a path in
the PDE engine (pde_pcr level 4 into a multiplier's input register in a DSP
block), not in the processor.  With SEED 2, now in its build block: 17,920
ALMs (62 %), 420 M10K and 141 DSP blocks, timing met in all four corners
(worst setup slack 7.83 ns, worst hold slack 0.058 ns), no DSP input chain;
13 minutes.  On the board, host/board_check.py passes word for word over USB
(2.00 ms median), and host/cpu.py runs the processor's programs with exactly
the cycle counts of the simulation (python3 tb/run_soc.py).  bates_soc_c5g
has not been compiled.

2026-11-23, later: heston_soc_c5g with the processor's floating-point unit
(rtl/soc/fpu.v: Berkeley HardFloat), an 8 KB cache in front of the SRAM and an
8 KB fast RAM: 22,942 ALMs (79 %), 439 M10K, 145 DSP blocks; timing met in all
four corners (worst setup slack 3.03 ns, worst hold slack 0.034 ns), no DSP
input chain; 17 minutes.  The unit's results are taken on a multicycle path
(heston_c5g.sdc); with register retiming on (HIGH PERFORMANCE EFFORT) the
fitter moved its registers, the retimed ones escaped the constraint, and setup
missed by 11 ns.  ADV_NETLIST_OPT_ALLOWED "NEVER ALLOW" on the unit (its
revisions' processor block) keeps them where they are.  On the board:
board_check word for word, and the processor's programs bit for bit as the
simulation and as the same C built for the computer (docs/all_on_board.md).

Two things Quartus 24.1 got wrong on this design
------------------------------------------------
1. The fitter crashed twice with all processors ("Segment Violation" in
   CDB_ATOM_NODE::get_output_term_by_type, once after placement, once after
   routing), in both High Performance Effort and Balanced mode.  With
   NUM_PARALLEL_PROCESSORS 1, now in both .qsf files, the same compile
   succeeds (11 minutes for bates_c5g).  The fit is deterministic for a given
   processor setting.  If the crash comes back after a change to the design,
   try another fitter SEED, or Quartus 25.1std (the first Lite release that
   lists Ubuntu 24.04).

2. Every bitstream before the fix (four, with different settings) failed
   board_check in the PDE engine only, identically: prices off by about 1e-6
   with moderate parameters, by up to 0.4 (and the overflow flag set) with a
   vol-of-vol of 1.6 on the wide grid.  host/pde_field_probe.py (the whole
   grid after one and two time steps, board against simulator) put it in the
   implicit v-direction solve, and a model with one fault in it reproduced
   everything the probe reported and every result word of pde_probe.py: in
   the second stage of the parallel cyclic reduction (stride 2), K1 was
   multiplied by de[j-1] instead of de[j-2].  The RTL is right (the
   simulation of it matches the simulator); the fit report showed what
   Quartus had made of it.  In the first two stages the three multipliers' data inputs
   are taps of one delay line, and Quartus built that shift register out of
   the DSP blocks' dedicated input chain.  At stride 1 the chain needs no
   delay registers and was right; at stride 2 it needs them, and the board
   behaved as if one were missing.
   rtl/pde/pde_pcr.v now zeroes each multiplier operand while its sample is
   not valid.  That changes no result (such samples only ever meet zero
   coefficients), but it puts logic between the taps, so the chain can no
   longer be used; the next build passed board_check.  To check a fit for the
   chain (the number must be 0):
       sed -n '/; DSP Block Details/,/^$/p' output_files/bates_c5g.fit.rpt | awk -F';' 'NF>12 && $13 ~ /yes/' | wc -l

Two revisions, one bitstream each
---------------------------------
  heston_c5g   PDE engine for Heston, particle filter 4 x 1024 particles
  bates_c5g    PDE engine with the jump unit (prices Bates and Heston), jump-aware
               particle filter 2 x 1024
  heston_soc_c5g, bates_soc_c5g   (branch all-on-board) the same two with the
               board's own processor and its SRAM (WITH_SOC, rtl/soc/)

The two settings files differ only in three parameters of the top-level
entity (JUMP_LNL, PF_P, PF_JUMPS); python3 tb/check_project.py verifies that
and that every source file is listed.  If you have one board and want to
compare the two models, build bates_c5g: with the jump intensity at zero it
gives the Heston build's results bit for bit.

Build
-----
1. Quartus Prime Lite or Standard, any release with Cyclone V support (used
   so far: Lite 24.1std.0 on Ubuntu 24.04).
2. Open heston_c5g.qpf.  Pick the revision (Project > Revisions, or the box in
   the toolbar), then Processing > Start Compilation.  From a terminal, in
   this directory (bates_c5g takes about 11 minutes):
       quartus_sh --flow compile heston_c5g -c heston_c5g
       quartus_sh --flow compile heston_c5g -c bates_c5g 2>&1 | tee compile_bates.log
   It must end with "Full Compilation was successful".
3. Program output_files/<revision>.sof through the board's USB-Blaster socket
   (Tools > Programmer), or (-c 1 is the first cable jtagconfig lists):
       quartus_pgm -c 1 -m jtag -o "p;output_files/bates_c5g.sof"
   A .sof is lost at power-off; the board then comes up with whatever is in
   its configuration flash.
4. The board's other USB socket, "UART to USB", is the data link.  Connect it
   to the computer too.  The host programs find it by themselves:
       python3 host/board_check.py

Default build: 50 MHz straight from the oscillator, no PLL, 1 Mbaud.

The link switch (rtl/top/esp_link.v), in every bitstream of the repository
(these two, rbergomi_c5g and lsv_c5g).  SW0 down: the UART-to-USB socket is
the link, as above.  SW0 up: an ESP-01S Wi-Fi module on header JP9 is, and the
board is reached over the network (esp01s/README.md: wiring, flashing,
--port tcp:hft-c5g.local).  SW1 up joins the UART-to-USB socket straight to
the module, for flashing it.  Any change of either switch resets the engines.
With SW0 down and SW1 down a bitstream behaves exactly as before, module or
no module.

Ubuntu
------
  ./host/setup_ubuntu.sh             packages and access to the data port
  ./host/setup_ubuntu.sh --blaster   also the udev rule that lets Quartus' programmer use the
                                     USB-Blaster without root (the rule from Intel's
                                     installation notes; restart jtagd or replug afterwards)
Both sockets must go to a computer: they are device-side USB ports.  The
board cannot be connected to a modem or router; the computer is its network
card (README.md, "How it is wired").

What the LEDs show
  LEDG0  heartbeat (about 0.75 Hz at 50 MHz)   LEDG1  PDE engine busy
  LEDG2  particle filter busy                  LEDG3  bytes waiting in the receive FIFO
  LEDG4  SW0 up: the ESP-01S is the link       LEDG5  the ESP-01S has a client (its RUN_n)
  LEDG6  SW1 up: passthrough to the ESP-01S    LEDG7  the ESP-01S asked for a pause
  LEDR0  receive FIFO overflowed (bytes arrived faster than they could be taken; stays on
         until reset.  The host programs report it; it can also come on, harmlessly, while a
         host gets the board back in step after an interrupted transfer)
  LEDR1  the ESP-01S is being restarted (RST, or RST and GPIO0, held low)
CPU_RESET_n (the CPU reset push-button) resets the engines.  KEY1 restarts the ESP-01S;
KEY0, with SW1 up, restarts it into its bootloader.  (LEDG4 to LEDG7, LEDR1 and the keys
are the same in the rough Bergomi and LSV bitstreams.)
The bitstreams with the board's processor (*_soc_c5g) light none of the LEDs.

First compilation: what to check
--------------------------------
0. Pins.  The assignments in the .qsf files (clock, reset button, UART, LEDs)
   were typed in from the Terasic user manual.  Compare them once with a
   project generated by Terasic's System Builder for this board before
   programming; there are 31 of them (the switches, keys and JP9 pins of the
   ESP-01S link were taken from Terasic's manual, Tables 3-2, 3-3 and 3-19).

1. Analysis & Synthesis messages.
   - The build parameters: the hierarchy should show u_top with JUMP_LNL = 0,
     PF_P = 4, PF_JUMPS = 0 (heston_c5g) or 5, 2, 1 (bates_c5g).  If Quartus
     ignores the set_parameter lines of the .qsf, set the defaults in
     rtl/top/c5g_top.v instead.
   - The ROMs are initialised by assignments included into an initial block
     (rtl/pde/gen/*.vh, rtl/pf/gen/*.vh).  If Quartus rejects that or reports
     ROMs without contents, switch to the $readmemh form: enable the
     ROM_FROM_HEX macro in the .qsf and copy the .hex files from rtl/pde/gen
     and rtl/pf/gen into this directory.  (Both forms were checked against
     each other in simulation.)

2. Fitter > Resource Section.  Expected, from a Yosys estimate
   (python3 tb/yosys_estimate.py [--build bates]; not a fit).  The real fit
   of bates_c5g needs more DSP and memory blocks than this (150 DSP, 425
   M10K: Quartus gives many 18 x 18 products a DSP block of their own) and
   fewer ALMs (17,987 on 22 November, the ESP-01S link included; the fits of
   all four bitstreams are in the top README's Size table):

                       heston_c5g      bates_c5g       device
     LUT cells           36 800          39 900        29 080 ALMs (two each)
     flip-flops          48 300          56 000        116 320
     M10K blocks            374             374        446
     DSP blocks              92             114        150

   The big memories:
     three field arrays         8192 x 36      36 blocks each
     Thomas factor table        8192 x 81      81 blocks
     particle buffers           2 x 1024 x 36 per filter element
     jump coefficients          32 x (512 x 20)                  (bates_c5g)
   Delay lines (rtl/common/delay_line.v) should appear as altshift_taps.
   If a build does not fit, the cheap knobs are, in this order:
     PF_LNB (burst length of the filter, default 10; in rtl/top/heston_top.v)
     PF_P   (filter elements; 2 is verified)
     JUMP_LNL (4 = 16 lanes: half the jump unit's multipliers and memories,
              a Bates solve then takes 1.6 times as long; verified)

3. DSP blocks.  Every multiplier is rtl/common/mul_pipe.v with three
   register stages; check that the 27x36 ones did not end up in logic, and
   that no DSP block uses the dedicated shift register chain (the command
   under "Two things Quartus 24.1 got wrong" must print 0).

4. Timing Analyzer: setup slack at 50 MHz in all corners.  The datapath was
   pipelined with 100 MHz in mind; the first fit of bates_c5g had 8.46 ns of
   slack at 50 MHz, a longest path of about 11.5 ns.  Likely worst paths: the
   barrel shifts by the block exponent and the row shift in pde_stencil.v,
   the divider stages in div3_pipe.v, the group-weight normalisation in
   pf_engine.v, and in the Bates build the 54-bit accumulators and the
   shared result bus of the lanes in pde_jump.v.

5. On the board, before anything else:
     python3 host/selftest.py --quick     # on the simulator: checks the host side
     python3 host/board_check.py          # the board against the simulator, word for word
   board_check runs Heston solves on both grids, Bates solves if the build
   has the jump unit, 300 filter observations, and solves and observations
   at the same time, on the board and on the simulator, and compares every
   result word, the status words and the cycle counters.  They must be
   identical, because the simulator and the RTL agree bit for bit.  Any
   difference is a build problem (timing, RAM inference, a pin, the tools),
   not arithmetic.  It ends by timing the link: one observation to the
   filter and back took 2.0 ms (median; 3.0 ms at the 99th percentile, 3.1
   ms at most) on the first board.

6. If board_check finds a difference in the PDE engine:
     python3 host/pde_probe.py            # the model's terms on one at a time: which one differs
     python3 host/pde_field_probe.py      # the whole grid after one and two steps: where it starts
   Both run the same solves on the board and on the simulator and keep every
   word in a .json file.  After the first step the explicit v terms are still
   zero (the payoff does not depend on v), so a difference there is in the x
   direction or the implicit v solve; one that appears only after the second
   step is in the explicit v terms.

100 MHz
-------
Not as the design stands: the fit of bates_c5g has a longest path of about
12 ns (11.5 in its first fit), and 100 MHz allows 10.  The Timing Analyzer's
worst paths show what would have to be pipelined first.  After that:
  - in the .qsf of the revision enable the USE_PLL macro and the sys_pll.v
    source line (tb/check_project.py will then report that the two revisions
    differ, which is true),
  - recompile and check timing again (the PLL clock is derived automatically).
rtl/top/sys_pll.v instantiates the altera_pll primitive directly and has
never been compiled; if Quartus does not accept it, generate "Altera PLL"
from the IP catalogue (50 MHz in, 100 MHz out, module name sys_pll, ports
refclk, rst, outclk_0, locked) and use that file instead.
The device reports its clock frequency to the host, so nothing changes on
the host side.

The USB bridge's latency timer
------------------------------
The FT232R holds the tail of every reply for up to 16 ms by default, nearly
half of what a Heston solve takes.  The host programs switch the port to
low-latency mode (1 ms) when they open it, and host/setup_ubuntu.sh installs
a udev rule that makes 1 ms the default.  To look, or to set it by hand:
     cat /sys/bus/usb-serial/devices/ttyUSB0/latency_timer
     echo 1 | sudo tee /sys/bus/usb-serial/devices/ttyUSB0/latency_timer
If a tool prints that it "could not switch the USB bridge to low-latency
mode", that is the thing to fix.  (On Windows the same setting is in the
port's advanced driver properties.)

If the port does not appear
---------------------------
  ./host/setup_ubuntu.sh --check          what the computer sees
  sudo dmesg | grep -i -e ftdi -e ttyUSB  what the kernel did with the bridge
The bridge is USB 0403:6001 and needs no driver beyond the kernel's ftdi_sio.
