/* The board's processor: program and data in the SRAM (512 KB at 0, through the cache), the stack in the fast
   RAM (rtl/soc/scratch.v: 8 KB at 0x40000000, SCRATCH_AW = 11 in rtl/soc/soc.v). */
ENTRY(_start)
MEMORY {
    RAM (rwx)  : ORIGIN = 0x00000000, LENGTH = 512K
    FAST (rw)  : ORIGIN = 0x40000000, LENGTH = 8K
}
SECTIONS {
    .text : { KEEP(*(.text.start)) *(.text .text.*) } > RAM
    .rodata : { *(.rodata .rodata.* .srodata .srodata.*) } > RAM
    .data : { *(.data .data.*) __global_pointer$ = . + 0x800; *(.sdata .sdata.*) } > RAM
    .bss : { __bss_start = .; *(.sbss .sbss.* .bss .bss.* COMMON) . = ALIGN(4); __bss_end = .; } > RAM
    __heap_start = ALIGN(16);
    __stack_bottom = ORIGIN(FAST);
    __stack_top = ORIGIN(FAST) + LENGTH(FAST);
}
