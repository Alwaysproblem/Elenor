/* C049/C047 coverage witness. The signature contains VL/VTYPE read from Spike,
 * a word-vector round trip, and both masked and unmasked halfword writes. */
.section .text._start,"ax",@progbits
.option norvc
.globl _start
_start:
  li s0, 0x10100
  li t0, 0x10200
  li a0, 0x2200
  csrs mstatus, a0
  vsetivli t1, 8, e16, m1, ta, ma
  csrr t2, vtype
  sw t1, 0(s0)
  sw t2, 4(s0)
  vsetivli t1, 8, e32, m1, ta, ma
  csrr t2, vtype
  sw t1, 8(s0)
  sw t2, 12(s0)
  vsetivli t1, 5, e32, m2, ta, ma
  csrr t2, vtype
  sw t1, 16(s0)
  sw t2, 20(s0)
  li t1, 0x56781234
  sw t1, 0(t0)
  li t1, 0xdef09abc
  sw t1, 4(t0)
  li t1, 0x8badf00d
  sw t1, 8(t0)
  li t1, 0x10203040
  sw t1, 12(t0)
  vsetivli zero, 4, e32, m2, ta, ma
  vle32.v v4, (t0)
  addi t3, s0, 24
  vse32.v v4, (t3)
  li t1, 5
  sh t1, 16(t0)
  addi t3, t0, 16
  vsetivli zero, 1, e16, m1, ta, ma
  vle16.v v0, (t3)
  vsetivli zero, 4, e16, m1, ta, ma
  vle16.v v4, (t0)
  li t1, 0xccccbbbb
  sw t1, 40(s0)
  li t1, 0xeeeeffff
  sw t1, 44(s0)
  addi t3, s0, 40
  vse16.v v4, (t3), v0.t
  addi t3, s0, 48
  vse16.v v4, (t3)
  ebreak
