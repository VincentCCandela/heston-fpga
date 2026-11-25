# The C5G on Wi-Fi: the ESP-01S

**Status, 22 November 2026.** Every bitstream of this repository has the
link: Heston and Bates (`quartus/`), rough Bergomi (`rbergomi/quartus/`) and
LSV (`lsv/quartus/`). Every host tool of every build takes
`--port tcp:HOST`. The module's firmware here is the `hft_fpga` repository's
`esp01s/`, byte for byte, and was checked there on the board on 21 November.
So a module flashed from either repository serves the bitstreams of both
(the names `hft-c5g` and `HFTCFG` come from there). What has been checked,
and how, is at the end.

An ESP-01S (an ESP8266 on a board the size of a stamp) sits on the C5G's
40-pin header JP9 and puts the board on your Wi-Fi network. It passes the
bytes of one TCP connection to the FPGA's UART and the FPGA's bytes back,
unchanged: the same byte stream the board's UART-to-USB socket carries. So
every tool runs over it as it does over USB, from any computer on the
network:

    python3 host/board_check.py              --port tcp:hft-c5g.local    # Heston and Bates
    python3 host/price.py                    --port tcp:hft-c5g.local
    python3 host/live.py                     --port tcp:hft-c5g.local --venue deribit
    python3 rbergomi/host/board_check_rb.py  --port tcp:hft-c5g.local    # rough Bergomi
    python3 -s lsv/host/price_lsv.py --live BTC --port tcp:hft-c5g.local # LSV, and its service

<!-- -->

    internet --> a computer on your network --Wi-Fi, TCP--> ESP-01S --UART, 1 Mbaud--> C5G
                 (host/, as now: feeds,                     (esp01s/)                 (the engines,
                  calibration, pricing)                                                unchanged)

The computer still terminates the internet and does everything it does now;
the board just no longer needs a USB cable to it. The module does no more
than that because it can't: about 80 KB of RAM and one 160 MHz core without
floating point. The trade feed and filter could move onto it later (see
*Next*); calibration cannot.

With SW0 down the C5G works over USB exactly as before, with or without the
module on the header.

**The LSV build** talks 2 Mbaud over USB, and the module 1 Mbaud to every
build. In the LSV bitstream a rate converter (`lsv/rtl/esp_rate.v`) sits
between the link switch and the engine: bytes from the module are passed on
at 2 Mbaud, and the engine's replies queue in 16 bytes drained at 1 Mbaud,
the engine held while the queue is half full. Its uploads take twice as long
on the wire as over USB: a chain spends 0.71 s on the link over Wi-Fi, against
0.42 s over USB the same day. Nothing else changes. The other builds run at the module's
1 Mbaud anyway.

---

## What you need

- An **ESP-01S** (1 MB of flash or more). The older ESP-01 works too, with
  one extra wire (below).
- Not needed, though it often comes in the same box: a **USB adapter** for
  the module, a stick with a USB plug, a CH340G chip and a black 8-hole
  socket. Micro Center sells the module with one as the Inland "ESP-01 USB
  to ESP8266 Wireless Adapter Module". It is not part of the set-up, but it
  is the easiest way to flash and try the module before it is wired
  (*Flashing the module*, below).
- **5 resistors of 1 kΩ**, **15 female-to-male jumper wires** (the female
  end pushes onto a pin of the module or of JP9, the male end goes into the
  breadboard), and the breadboard.
- If you have one: a **100 to 470 µF electrolytic capacitor** (a small can
  with a stripe of minus signs down one side) rated 6.3 V or more, across
  the module's 3V3 and GND on the breadboard: the leg by the stripe, the
  shorter one, to GND. The module draws its current in bursts when it
  transmits; a capacitor right beside it keeps those off the wires.
- A **2.4 GHz** Wi-Fi network, WPA/WPA2 or open. The ESP8266 has no 5 GHz.

No USB adapter: the C5G flashes the module through its own UART-to-USB
socket (SW1, below).

## Wiring

Five signals, each through its own 1 kΩ resistor, and power, all to
**JP9**, the C5G's 40-pin header: the long black box with two rows of 20
pins on the board's left edge, just below the red power button. Its pins are
numbered 1 to 40. Pin 1 is at the end nearer the slide switches, in the
column toward the middle of the board, with a small triangle printed beside
it; the odd numbers run up that column and the even ones up the column
beside it, at the board's edge (pins 1 and 2 side by side, then 3 and 4, and
so on). `docs/pin_layouts.html`, section *ESP-01S on JP9*, has the drawings:
JP9 with the module's pins marked, the module's own header as Ai-Thinker
draws it, every wire with its resistor, and the breadboard steps.

| ESP-01S pin | through | C5G JP9 pin | C5G signal (FPGA pin) | what it is |
|---|---|---|---|---|
| **IO0** (GPIO0) | 1 kΩ | **1** | GPIO[0] (PIN_T21) | the module asks the FPGA to pause (low); the C5G pulls it low only to start the module's bootloader |
| **TX** | 1 kΩ | **2** | GPIO[1] (PIN_D26) | data, module to FPGA |
| **IO2** (GPIO2) | 1 kΩ | **3** | GPIO[2] (PIN_K25) | RUN_n: low while a client is connected (also the module's blue LED) |
| **RX** | 1 kΩ | **22** | GPIO[19] (PIN_Y8) | data, FPGA to module |
| **RST** | 1 kΩ | **23** | GPIO[20] (PIN_AA7) | the C5G restarts the module (pulls it low only) |
| **3V3** and **EN** | wire | **29** | 3.3 V | power |
| **GND** | wire | **30** | GND | |

The module's IO0 and IO2 are on the C5G's GPIO[0] and GPIO[2] on purpose,
so that the two "GPIO0"s cannot be mixed up. None of these five C5G pins is
shared with the Arduino header or the 7-segment displays.

- **3.3 V only.** JP9 pin 29 is 3.3 V; pin 11 is 5 V and would destroy the
  module. Terasic rates the header's 3.3 V pin at 1.5 A (user manual,
  Table 3-18); Espressif gives 170 mA for the ESP8266 while it transmits,
  with higher spikes at start-up.
- **Read the labels.** The pin names are printed on the module beside its
  pins (on most ESP-01S on the back): 3V3, RST, EN, TX, RX, IO0, IO2, GND.
  Wire by those names, not by a picture of somebody else's module.
- **EN** goes to 3.3 V as well. The ESP-01S has a pull-up on it, so the wire
  is a belt and braces; the older ESP-01 has none and needs it. (The ESP-01
  also lacks the pull-ups on IO0, IO2 and RST, which the FPGA's weak ones
  replace, and its blue LED is on TX: its LED codes show only on LEDG5.)
- **Why 1 kΩ.** The ESP8266's pins have no protection, and both ends drive
  some of these lines at some time (IO0 is the module's output normally and
  the C5G's during a bootloader start). Whatever a wrong wire or a wrong
  bitstream does, 1 kΩ keeps the current in a line to about 3 mA. At
  1 Mbaud it costs nothing: with the wires' 20 pF or so, an edge takes
  about 20 ns, a bit 1000.
- **Before the first power-up**, with the meter and everything unplugged:
  the wire on the module's 3V3 must reach JP9 pin 29 and nothing else, GND
  must reach pin 30, and 3V3 must not beep to GND. Then check each of the
  five signals from the module's pin to its JP9 pin: about 1 kΩ.
- Plug and unplug only with the C5G off: the module is powered from it.

## The switches, buttons and LEDs on the C5G

| | |
|---|---|
| **SW0** | down: the engines talk over the UART-to-USB socket, as before. Up: over the ESP-01S. |
| **SW1** | up: the UART-to-USB socket is joined straight to the module, for flashing it; the module restarts into its bootloader. Down again: it restarts normally. |
| **KEY1** | restarts the module (in passthrough: to watch its log). |
| **KEY0** | with SW1 up: restarts the module into its bootloader again. |
| LEDG4 | SW0 is up: the ESP-01S is the link |
| LEDG5 | the module's RUN_n is low: it has a client (or is flashing its LED code, below) |
| LEDG6 | SW1 is up: passthrough |
| LEDG7 | the module asked the FPGA to pause (stretched to 80 ms so that a short one shows) |
| LEDR1 | the C5G is restarting the module |

The bitstreams with the board's own processor (`*_soc_c5g`, *The board's fetcher*) light none of them.

Any change of SW0 or SW1 resets the engines, so that no half-received
command carries over from one link to the other. While SW1 is up the
UART-to-USB socket belongs to the module, not to the board.

## Once: the bitstream and the tools

1. **The bitstream.** Every Quartus project here includes the ESP-01S
   link: `quartus/` (heston_c5g, bates_c5g), `rbergomi/quartus/` and
   `lsv/quartus/`. Compile and program one as in its README; with SW0 down
   it behaves exactly like the one before (its board check over USB must
   still pass). Programmed this way it is lost when the C5G is switched off
   (*Using it*); to have it at every power-up, write it into the EPCQ256
   (`lsv/README.md`, *Using it*, has the two commands for the LSV build).
2. **The ESP8266 tools** (Espressif's ESP8266_RTOS_SDK v3.4 and its
   compiler; about 1 GB in `~/esp8266`):

       esp01s/scripts/setup_esp8266.sh

   It gets Python 3.8 for the SDK's 2021-era tools from `uv`, and fixes one
   SDK bug in passing (the script says which).
3. **The firmware:**

       esp01s/scripts/build.sh            # -> esp01s/build/hft_esp01s.bin and friends

## Flashing the module

Two ways. The first time, the module's USB adapter is the simpler one if it
came with one: no wiring, and the module shows that it joins your network
before it goes anywhere near the C5G. Afterwards the C5G can re-flash it
where it sits, through SW1.

### With its USB adapter

Micro Center sells the ESP-01S with one, as the Inland "ESP-01 USB to
ESP8266 Wireless Adapter Module" (Keyestudio KS0500): a stick with a USB
plug, a CH340G USB-serial chip, a 3.3 V regulator, a black 8-hole socket for
the module, and a switch with two positions. **Flash Boot**: the module runs
what is in its flash. **Download**: it starts its bootloader, to have its
flash written. The switch counts only when the module starts, so move it
with the adapter unplugged.

1. **The module into the socket, the right way round.** The socket takes it
   either way, and the wrong way puts 3.3 V on its GND. With nothing
   plugged in, set the meter on continuity and find the socket hole that
   beeps to the metal shell of the adapter's USB plug: that hole is GND. The
   hole diagonally opposite should beep to the metal tab of the regulator (a
   three-legged chip, usually marked AMS1117); if it does not, stop and ask.
   Plug the module in so that its GND pin (by the names printed beside its
   pins) goes into the GND hole. If the adapter has the module's outline or
   pin names printed by the socket, they must agree.
2. **A first check, if you like.** Switch on Flash Boot, plug the adapter
   into the computer, and talk to the factory firmware:

       ls -l /dev/serial/by-id/          # the adapter has 1a86 in its name
       python3 -m serial.tools.miniterm --eol CRLF /dev/ttyUSB0 115200

   Type `AT` and Enter: a new module usually answers `OK` (Ctrl-] quits). If
   it does not, don't worry: the factory firmware varies, and this one
   replaces it. Ubuntu has the CH340's driver built in; the one on
   Keyestudio's pages is for Windows.
3. **Flash.** Unplug, switch on **Download**, plug in again, then

       python3 esp01s/scripts/flash.py --ssid "YourNetwork"

   It finds the adapter by itself (if the C5G's USB is plugged in too, it
   asks which with `--port`).
4. **Run.** Unplug, switch on **Flash Boot**, plug in again. The module
   starts the firmware: its blue LED gives the codes under *Using it*, and
   once it flashes briefly every 2 s, `curl http://hft-c5g.local/` shows
   the status page. Everything works this way except the board, which the
   module reaches once it is wired to the C5G (*Wiring*); the adapter then
   goes back in its box.

### Through the C5G

With the module wired, the bitstream loaded and the C5G's UART-to-USB socket
connected to the computer:

1. Flip **SW1 up**. LEDG6 lights and LEDR1 flashes: the C5G has restarted
   the module into its bootloader and joined it to the socket.
2. Write the firmware and your network's settings:

       python3 esp01s/scripts/flash.py --ssid "YourNetwork"

   It asks for the password (or takes `--password`, or
   `$HFT_WIFI_PASSWORD`), finds the C5G's FT232R by itself, and writes the
   bootloader, the partition table, the firmware, a blank nvs area and the
   settings. `--dry-run` shows all that without a module. The password goes
   only to the module, through a temporary file that is deleted again.
3. Flip **SW1 down**. The module restarts with what was written.

### Either way

`--settings-only` changes the network without touching the firmware,
`--firmware-only` writes new firmware and keeps the settings, `--host` and
`--link-port` change the module's name (`hft-c5g`) and port (8266).

With any other USB-serial adapter (3.3 V only!): hold IO0 low while the
module powers up, then `flash.py --port /dev/ttyUSB…`; an adapter that
resets the module through DTR and RTS takes `--before default_reset`.

## Using it

**At power-up the board runs the LSV build, with the link.** The board
configures itself from its configuration flash (the EPCQ256), which holds
that build since 22 November (`lsv/README.md`, *Using it*; the one from
before the link is kept as `lsv/quartus/output_files/lsv_c5g_before_esp.jic`).
So with SW0 up the board answers through the module as soon as the module
has joined the network. For another build, load its `.sof`; it lasts until
the board is switched off:

    cd quartus      && quartus_pgm -c 1 -m jtag -o "p;output_files/bates_c5g.sof"
    cd rbergomi/quartus && quartus_pgm -c 1 -m jtag -o "p;output_files/rbergomi_c5g.sof"
    cd lsv/quartus  && quartus_pgm -c 1 -m jtag -o "p;output_files/lsv_c5g.sof"

Flip **SW0 up**. The module's blue LED (and LEDG5) says how it is doing:

| LED | |
|---|---|
| on | a client is connected |
| a short flash every 2 s | on the network, waiting for a client |
| on and off twice a second | joining the network |
| two flashes, a pause | the network refuses the password |
| three flashes, a pause | no settings: `flash.py --ssid` |

(As the board's fetcher the module keeps its LED off: its status page says the same.)

Then, from any computer on the network:

    curl http://hft-c5g.local/                          # the module's status page and log
    python3 host/board_check.py --port tcp:hft-c5g.local # the board through it, word for word
    python3 host/price.py --port tcp:hft-c5g.local

Every tool takes `--port tcp:HOST[:PORT]`. `hft-c5g.local` is found by mDNS,
which Ubuntu has (avahi); the module's IP address works too, and is on its
status page, on your router's list and in its log. A second program that
connects while one is using the board is told so and turned away, as a
second program on the USB port is. The LSV programs wait for it instead, as
they wait for each other at the USB port (`lsv/host/lsvfpga/session.py`).
Through the module every build answers, whatever the tool, so a tool for
another build says which bitstream it found rather than "no answer".

Without a module, the same path runs against the simulator:

    python3 host/virtual_board.py --tcp 8266            # a stand-in for module and board, on this computer
    python3 host/board_check.py --port tcp:localhost

### Checking it

The whole set of checks over Wi-Fi, with SW0 up. Each must end without a
failure; *What has been checked* says what they found the first time.

With the Heston or Bates build:

    python3 host/board_check.py --port tcp:hft-c5g.local      # every result word against the simulator
    python3 host/pde_field_probe.py --port tcp:hft-c5g.local  # the PDE engine's whole grid, in large reads
    python3 esp01s/test/link_check.py                         # flow control, one client at a time, no lost bytes

With the rough Bergomi or the LSV build (`link_check.py` works with any
build: it reads only the top registers):

    python3 rbergomi/host/board_check_rb.py --port tcp:hft-c5g.local
    python3 tools/spread.py -- python3 -s lsv/host/board_check_lsv.py --port tcp:hft-c5g.local
    python3 esp01s/test/link_check.py

The USB path is checked with SW0 down and the same board checks without
`--port`.

## The board's fetcher (branch all-on-board)

In the board-only experiment (`docs/all_on_board.md`) the board's own processor runs the strategy and the module
fetches what it needs: written with

    python3 esp01s/scripts/flash.py --ssid "YourNetwork" --fetch SOFI,F,AMC,INTC,PFE,T [--every 15]

the module reads, every 15 minutes while Alpaca's clock says the market is open, the clock, the Treasury's par yield
curve and, per symbol, the stock's snapshot, its daily bars, its cash dividends, its option chain, the chain's open
interest (Alpaca's contracts list: its snapshots have none, and the strategy wants 200 contracts on every leg) and the
stock's price again - 39 requests, about 3 MB, 10 minutes with the processor's work in between - and sends them to the
board's processor as the records `sw/lib/records.h` describes. The chain streams as it arrives: the module never holds
more of it than a record. The sources are the computer's strategy's except the chain, which is Alpaca's: Cboe's free
feed refused requests from here on 23 November.

- **Its status page** is at the module's address, `http://<address>/` (its log says it; there is no mDNS name in this
  mode): what it is doing, the market, the requests, the memory. `/fetch` asks for a cycle at once.
- **No lights.** The module's blue LED stays off in this mode, and the bitstreams with the processor light none of the
  board's 18. What is left is wired to the supplies and the USB chips: the two power LEDs (D5, D6), the USB-Blaster's
  (D7) and the UART's two (D8, D9), which flicker while the computer reads.
- **Keeping the processor in step** (`main/credit.c`, `sw/plat_board.c`): the processor tells the module how many bytes
  it has read ('K', an absolute count, every half window and every second while it waits for a cycle; 'S' as its program
  starts), and the module never has more on the way than the processor has room for. Each side may restart: the module
  is in step again at two equal counts. While the computer feeds the processor the counts are not the module's, and it
  stays away. No cycle is begun without a word from the processor, so nothing is sent to a board with another build.
- **The next cycle** begins `--every` minutes after the last one began (15), or within seconds of the processor's 'S' while
  the market is open: the strategy's programs send one at each cycle's end (`sw/main.c`), so their cycles follow one another.
- **Before each chain** it sends a `REC_SYNC` and waits for the processor's 'Y': the processor works on the symbol before
  for a minute or more, and no download is left open meanwhile.
- **The keys** come from `~/.config/lsv/alpaca.env` (or `ALPACA_KEY_ID`, `ALPACA_SECRET_KEY`) and go only into the
  settings partition and the requests' headers; neither `flash.py` nor the module prints them. Every server's
  certificate is checked against ISRG's roots (`main/isrg_roots.h`).
- **Its memory**: about 45 KB free in this mode. A TLS connection takes most of it for a moment, as it checks the
  server's certificates (two 4096-bit RSA signatures); the response's 16 KB record buffer is kept only after that
  (`main/tls_mem.c`), and the GET is the module's own (`main/https.c`, `main/httpr.c`): the SDK's HTTP client reads past
  its buffer, takes half a minute of nothing for a response's end, and follows redirects with the keys. The module
  restarts itself if Alpaca's clock cannot be read for half an hour.
- **Off hours** it keeps only quotes of the last 12 hours (the Python's 12 hours before the newest quote; the two agree
  while the market is open), so a cycle asked for after 4 in the morning in New York finds no books.

A fetching module and a board without the processor's build: keep SW0 down, or the board takes the module's bytes for
commands.

**Flashing it without the switch** (`scripts/flash_remote.py`): a small FPGA image does what SW1 does
(`quartus/esp_flash_c5g`), `flash.py --firmware-only` writes the firmware, a second image restarts the module
(`quartus/esp_restart_c5g`), and the FPGA gets the build it is to have:

    cd esp01s/quartus && quartus_sh --flow compile esp_flash -c esp_flash_c5g && quartus_sh --flow compile esp_flash -c esp_restart_c5g
    python3 esp01s/scripts/flash_remote.py --module http://<address>

**What has been checked**, on this computer with the module's own code (`esp01s/test/`):

| | |
|---|---|
| `test_feeds.py` | the parsers and the records: a 752-option chain fed in chunks of 1, 7 and 4096 bytes gives the Python's quotes byte for byte, and the open interest the Python's; the stock, the clock, the bars, the dividends, the curve; 939 decimal roundings |
| `run_tests.py` | the settings; the counts against the processor's own code, simulated; the response reader under the sanitizers (every framing, 120,000 damaged responses); the task through six days of a simulated market, Thanksgiving and a 13:00 close among them, with Wi-Fi gone, the clock unreadable, the processor restarted or absent, the computer feeding it, responses cut off, 24 checks, its millisecond clock wrapping or not |
| `test_net.py` | `https.c` over the SDK's TLS and mbedTLS against a server that cuts responses into every kind of piece (25 random framings: the same records byte for byte) and fails every way (stalls, drops, resets, malformed, 429, 500, redirects, a server no ISRG root signed); `--asan` under the sanitizers; `--memory`: memory refused at 2,082 points, no crash, nothing left |
| `sim_sdk.py` | the same code against the live sources: 39 requests, no failure, nothing left on the heap (64-bit: 35 KB at the peak, the handshake) |
| `sim_fetch.c` | the fetcher with Python's requests; its records for the board's processor (`tools/run_cycle.py --records`) |

Run on the module on 24 November 2026: four whole cycles, three of them with the market open, 158 requests with the
clock's, none failed, INTC's chain of 567, 333 and 753 KB among them, 239,595 bytes a cycle to the processor, 6 syncs
answered, 594 to 692 s; no cycle begun after the close. No allocation refused; at least 7 KB of memory free, 4 KB at
the worst while its status page was asked for again and again (a visit takes a few KB: leave it alone during a
download), and 4.2 of the task's 8 KB of stack.

## How it works

- **The byte stream is untouched.** The module does not look at the
  protocol (`rtl/top/bus_bridge.v`); it moves bytes. Everything above the
  transport - batches, `Link.sync()`, the register maps - is as on USB. On
  the computer, `host/hestonfpga/link.py` has a `TcpTransport` beside
  `SerialTransport`.
- **RUN_n (the module's IO2).** While no client is connected it is high, and
  with SW0 up that holds the FPGA's engines in reset: the module's boot
  messages and its log never reach the command interpreter. When a client
  connects, the module raises RUN_n for a moment more, then pulls it low,
  waits 2 ms and starts passing bytes; when the client leaves, RUN_n goes
  high. So every client starts with a freshly reset device, and a program
  killed in the middle of a write leaves nothing behind for the next one.
  The FPGA takes RUN_n only once it has been steady for 20 µs.
- **Flow control (the module's IO0).** Bytes from the FPGA go into an 8 KB
  buffer on the module, which sends them to the client. If Wi-Fi stalls and
  the buffer gets within 1 KB of full, the module pulls IO0 low; the FPGA
  finishes the byte it is sending and waits (`tx_hold` in
  `rtl/top/heston_top.v`); half empty again, IO0 goes back up. Nothing from
  the FPGA is lost, however long the stall. Towards the FPGA there is no
  flow control, as on USB, and none is needed: the host library never
  queues more than the FPGA's 512-byte FIFO takes. IO0 is also the
  module's boot-mode pin, which must be high when it restarts; that is why
  it is high except during a pause, and open drain at both ends.
- **Errors end the session.** If a byte from the FPGA is lost anyway (the
  UART's 128-byte FIFO overflowing while interrupts were off too long) or
  arrives garbled (a framing error: wiring), the module closes the
  connection. The program gets an error instead of a stream with a hole in
  it; the status page says why.
- **Latency.** No modem sleep: asleep, the module would hear the network only
  at beacons, every 100 ms or so. Nagle is off at both ends, and the module
  hands the end of every reply to Wi-Fi as soon as the line has been quiet
  for two byte times (20 µs) and its sending task has woken. Measured
  (`board_check.py`, 300 filter observations there and back, Bates build):
  8.5 ms median, 99 % within 34 ms, 38 ms at most, against 2.0, 3.0 and
  3.1 ms over USB (in `hft_fpga` the day before: 8.4, 34 and 56 ms). Nearly all of it is the network: with the computer on Wi-Fi as well,
  every round trip makes two radio hops, and a plain `ping` to the module
  averaged 9.7 ms (3.3 to 29). The module, the UART and the filter add about
  1 ms. A computer wired to the router would take one hop away.
- **The log.** It is kept in RAM for the status page, and also goes out on
  the module's TX line at 1 Mbaud, but only while RUN_n is high. To read it
  live: SW1 up, press KEY1 (the module restarts normally, its TX joined to
  the UART-to-USB socket), then
  `python3 -m serial.tools.miniterm /dev/ttyUSB0 1000000`. The garbage at the
  start is the boot ROM's message at 74 880 baud.
- **Restarting the module.** The C5G's open-drain RST line, from SW1 and the
  two buttons (`rtl/top/esp_link.v`): RST low for 20 ms; for the bootloader,
  IO0 low as well, until 50 ms after RST rises.
- **The LSV build's rate converter** (`lsv/rtl/esp_rate.v`), between the
  link switch and the engine, with SW0 up only: a UART at the module's rate
  and one at the engine's in each direction. Towards the engine a byte from
  the module is passed on as soon as it has arrived (the engine's side is the
  faster, so nothing waits); towards the module the engine's bytes queue in
  16, and while 8 or more wait the engine starts no new one (the same
  `tx_hold` the module's pauses use). A pause from the module stops the
  queue's output too, after the byte on the line. LEDR2 lights if a queue
  ever drops a byte, which the rates and the hold rule out.

## What has been checked, and what has not

In this repository (22 November 2026), in simulation:

- `tb/run_esp_link.py`: `rtl/top/esp_link.v` alone - the data paths in each
  mode, debouncing, the RUN filter (a spike shorter than it resets nothing),
  the pause line, and every restart pulse timed to the clock.
- The ESP-01S side of every build, from a behavioural module
  (`tb/tb_esp_top.v`) that sends its boot junk (every command letter among
  it) while it has no client, asks for random pauses throughout, and leaves
  in the middle of a run; each build's recorded host session through it,
  every reply byte identical to the session without the module:
  - `tb/run_top.py --link esp`, Heston: 789 pauses, 35 of them holding back
    a reply; resets during solves; both engines at once;
  - `rbergomi/tb/run_rb_top.py --link esp`: five solves, one with 144
    quotes, one with path statistics; 484 pauses, 242 holding back a reply;
  - `lsv/tb/run_lsv_top.py --link esp`, through the rate converter, the
    module at half the engine's rate: three marches; 627 pauses, 234
    holding back a reply; the converter's queue held the engine 5119 times
    and never dropped a byte.
  - `lsv/tb/run_esp_rate.py`: the converter alone, with the real UARTs at
    both ends: wires with SW0 down; 300 random bytes each way, back to back,
    in order, the queue at most 9 of 16; with random pauses no byte started
    more than 1 clock into one; a reset empties the queues.
  No reply byte ever started more than 3 clocks into a pause (4 allowed).
- The host side of every build, over TCP through a stand-in module
  (`host/virtual_board.py`'s `TcpBoard`, which behaves as the firmware does):
  `host/selftest.py`, *Wi-Fi link* (a whole `board_check` session word for
  word; a second program turned away; a program killed in mid-write followed
  by a clean session; a module that drops its client, nothing listening, an
  unknown name, a module without a board, a garbled address - each with its
  own message); `rbergomi/host/selftest_rb.py` and `lsv/host/selftest_lsv.py`
  (a solve and a march over TCP identical to in-process; one program at a
  time; another build or a silent board behind the module told apart; for
  LSV the lock on the module's address and the wait for a module that serves
  another program).
- The three `check_project.py`: the 31 pins identical in all four
  revisions, with the pull-ups and drive settings of the module's lines.
- `esp01s/test/run_tests.py`: the firmware's settings parser, compiled on the
  PC, against what `flash.py` writes, and against 16 kinds of bad partition.
- The firmware builds from this copy as in `hft_fpga`, with the SDK's
  `-Wall -Wextra` and no warnings: 512 KB of the 960 KB app partition.

In `hft_fpga`, 21 November 2026, with the same firmware and the same
`esp_link.v` in that repository's Bates bitstream, on the board (an ESP-01S
from Micro Center's Inland kit, 1 MB of flash, wired on a breadboard as in
`docs/pin_layouts.html`):

- With SW0 and SW1 down, the new bitstream passes `board_check.py` over USB
  word for word, at the old speed (2.00 ms median): the USB path is as it was.
- Flashing through the C5G: with SW1 up, esptool reads the module's chip
  (ESP8266EX, 1 MB) through the FT232R and writes the firmware.
- The module joins the network in about 8 s, answers as `hft-c5g.local` and
  serves its page.
- `board_check.py --port tcp:hft-c5g.local`: word for word, Heston and Bates
  solves, the filter, both engines at once (the round trip is under
  *How it works*).
- `pde_field_probe.py` through it: all five configurations identical to the
  simulator, 328 KB back from the board.
- Flow control, forced: a client that stops reading for 3 s while the board
  sends 64 KB. The module paused the FPGA (its buffer reached 7202 of 8192
  bytes), and every byte arrived as it should.
- A second program is turned away while one has the board.
- After the breadboard's resistors were replaced with sturdier ones, all of
  it again: `board_check.py` over USB and over Wi-Fi, the field probe, and
  the last two with `esp01s/test/link_check.py` (4 of 4), plus the chip
  read through the C5G with SW1 up.

On the board in this repository, 22 November 2026 (the same module and
breadboard), all of it through the module with SW0 up:

- **Bates build** (`quartus/`): `board_check.py --port tcp:hft-c5g.local`
  word for word, the solves with an intensity and a jump law per expiry
  interval included; one filter observation there and back in 8.50 ms
  (median; 99 % within 33.7 ms). `pde_field_probe.py`: all five
  configurations identical. `link_check.py`: 4 of 4.
- **Rough Bergomi build**: `board_check_rb.py` word for word (7.0 s on the
  device, 420 KB back). `link_check.py`: 4 of 4. `price_rb.py --live BTC`
  fitted and priced the chain over Wi-Fi: 270 solves in 214 s, 41 s of them
  in the engine.
- **LSV build**, through the converter: `board_check_lsv.py --surfaces
  surface_btc_2026-10-11.json` word for word: 11 marches (both grids, the
  second density, the barrier options, the moved surfaces) and 8 backward
  marches, every one of their 8192 nodes. `link_check.py`: 4 of 4 (the
  forced stall paused the FPGA twice, through the converter's queue).
  `price_lsv.py --live BTC --fit`: 11.2 s.

With SW0 down, the same day, every bitstream passed its board check over
USB as well, as fast as before the link: Bates and Heston (the Heston build's
first time on the board) with one observation there and back in 2.04 and
2.03 ms median; rough Bergomi; LSV at its own 2 Mbaud, the converter out of
the way (the fine and coarse marches 0.16 and 0.26 s on the link).

Not tried yet: KEY0 and KEY1, the log through the pass-through, a long
`live.py` run, and Wi-Fi dropping out in the middle of a session.

## When it does not work

- **esptool cannot connect.** With the USB adapter: was its switch on
  Download when it was plugged in? The module reads it only as it starts.
  Through the C5G: is SW1 up (LEDG6) and the bitstream the one with the
  link? Flip SW1 down and up again, or press KEY0, to restart the module
  into its bootloader. TX and RX the right way round (module TX to JP9
  pin 2)? 3.3 V on the module's 3V3 and EN?
- **The adapter's port is not there**, or vanishes as soon as it appears
  (`ls -l /dev/serial/by-id/`): Ubuntu's braille-display service, brltty,
  takes some CH340 adapters. Ubuntu 24.04's only claims them behind a braille
  display's own hub, so it should not happen; if it does,
  `sudo apt remove brltty` (unless you use a braille display).
- **The LED stays dark** after SW1 goes down (not the fetcher's, which is always dark): no firmware running. Flash
  again; watch the log (above).
- **It keeps restarting** (the status page says "brownout", or the log
  restarts): the supply sags when it transmits. The capacitor, shorter power
  wires.
- **`cannot find hft-c5g.local`**: use its IP address. mDNS is sometimes
  blocked between Wi-Fi clients by the router.
- **"runs another bitstream"**: the board answers through the module, but
  with another build than the tool's. Through the module every build
  answers; load the one the tool is for (*Using it*).
- **The board does not answer through it**: SW0 up (LEDG4)? SW1 down? The
  status page counts the bytes each way: none from the board means a wire
  or the bitstream. Look at LEDG5 while a client is connected (the module's
  blue LED steadily on): it must be on too, or the FPGA keeps its engines in
  reset. Then push every resistor all the way into the breadboard: thin
  resistor legs touch the breadboard's contacts only when fully in, and a
  half-seated one opens its line without looking any different. On the
  first evening, both this and the board's silence came down to that.

## Files

| | |
|---|---|
| `main/main.c` | start-up, settings, Wi-Fi, mDNS, the LED codes |
| `main/uart_link.c` | UART0 to the FPGA: its interrupt handler, the 8 KB buffer, RUN_n and IO0 |
| `main/relay.c` | the TCP side: one client, its two directions, the session's start and end |
| `main/status.c` | the status page on port 80 |
| `main/fetch.c`, `credit.c` | the board's fetcher, and the processor's counts |
| `main/https.c`, `httpr.c`, `tls_mem.c` | one HTTPS GET, the response read as it comes, mbedTLS's memory |
| `main/feeds.c`, `jstream.c`, `recenc.c` | the sources' parsers, the JSON reader, the board's records (also compiled on the PC by `test/`) |
| `main/logring.c` | the log: in RAM, and out on TX only while RUN_n is high |
| `main/config.c` | the settings partition (also compiled on the PC by `test/`) |
| `partitions.csv`, `sdkconfig.defaults` | 1 MB of flash; no console on UART0 |
| `scripts/` | `setup_esp8266.sh`, `build.sh`, `flash.py`, `flash_remote.py` (no switch to flip) |
| `quartus/` | the two small FPGA images of `flash_remote.py` |
| `test/` | `run_tests.py`, `test_feeds.py`, `test_net.py`, `sim_sdk.py`: on the PC, with the module's own code (*The board's fetcher*); `link_check.py`: flow control and one client at a time, against the real module |
| `../rtl/top/esp_link.v` | the C5G's side, in every bitstream: link switch, RUN filter, pause, passthrough, restarts |
| `../lsv/rtl/esp_rate.v` | the LSV bitstream's converter between the module's 1 Mbaud and the engine's 2 Mbaud |
| `../tb/tb_esp_top.v`, `../tb/esp_session.py` | the behavioural module that every build's `--link esp` test plays its session through |

## Next

- **The fast path on the module**: a trade websocket (TLS), the tick builder
  and the filter's observation words, so that the board tracks volatility
  with no computer at all. The ESP8266 can do TLS, but it needs 20 to 30 KB
  of RAM for it, which is about what is left; it would have to be measured
  before it is promised. Calibration and pricing stay on a computer.
- **2 Mbaud** on the module's UART divides both clocks exactly (50 MHz and
  the module's 80 MHz). It would give the LSV build its USB rate over Wi-Fi
  (no converter) and halve the other builds' time on the wire, but the
  firmware and every bitstream's link would have to change together, in
  both repositories.
