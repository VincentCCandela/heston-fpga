# Start-up of the board's processor: the stack at the top of the SRAM, .bss cleared, main(); its return value
# goes to the progress register with bit 31 set, and the processor waits there.
    .section .text.start
    .global _start
_start:
    .option push
    .option norelax
    la   gp, __global_pointer$
    .option pop
    la   sp, __stack_top
    la   t0, __bss_start
    la   t1, __bss_end
1:  bgeu t0, t1, 2f
    sw   zero, 0(t0)
    addi t0, t0, 4
    j    1b
2:  call main
    li   t0, 0x30000014
    li   t1, 0x80000000
    or   a0, a0, t1
    sw   a0, 0(t0)
3:  j    3b
