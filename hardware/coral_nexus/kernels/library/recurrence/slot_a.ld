/* C051 recurrence/scan kernels, slot A (program_id 1): fixed pre-linked address. */
OUTPUT_ARCH(riscv)
ENTRY(_start)

MEMORY {
  ITCM (rx)  : ORIGIN = 0x00000000, LENGTH = 0x00001000
  DTCM (rwx) : ORIGIN = 0x00010000, LENGTH = 0x00004000
}

SECTIONS {
  .text : ALIGN(16) {
    *(.text._start)
    *(.text .text.*)
  } > ITCM

  /DISCARD/ : { *(.comment) *(.note*) *(.eh_frame .eh_frame_hdr) }
}
