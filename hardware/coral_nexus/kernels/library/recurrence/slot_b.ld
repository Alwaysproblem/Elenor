/* C051 recurrence/scan kernels, slot B (program_id 2): fixed pre-linked address. */
OUTPUT_ARCH(riscv)
ENTRY(_start)

MEMORY {
  ITCM (rx)  : ORIGIN = 0x00001000, LENGTH = 0x00001000
  DTCM (rwx) : ORIGIN = 0x00014000, LENGTH = 0x00004000
}

SECTIONS {
  .text : ALIGN(16) {
    *(.text._start)
    *(.text .text.*)
  } > ITCM

  /DISCARD/ : { *(.comment) *(.note*) *(.eh_frame .eh_frame_hdr) }
}
