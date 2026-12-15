/* Integer expansion witness for the independent Spike reference. The word
 * stores and CSR reads only extract a signature; they are not kernel forms. */
.section .text._start,"ax",@progbits
.option norvc
.globl _start
_start:
  li s0,0x10100
  li t0,0x10200
  li t1,0x2200
  csrs mstatus,t1
  csrwi fflags,1
  li t1,(0x8000 << 16) | 0
  sw t1,0(t0)
  li t1,(0x3f80 << 16) | 1
  sw t1,4(t0)
  li t1,(0xffd2 << 16) | 0x7f81
  sw t1,8(t0)
  li t1,(0xff80 << 16) | 0x7f80
  sw t1,12(t0)
  vsetivli zero,8,e16,m1,ta,ma
  vle16.v v2,(t0)
  vsetivli zero,8,e32,m2,ta,ma
  vzext.vf2 v4,v2
  vsll.vi v6,v4,16
  vse32.v v4,(s0)
  addi t2,s0,32
  vse32.v v6,(t2)
  csrr t1,fflags
  sw t1,96(s0)

  /* The three inactive destination words must remain untouched. */
  addi t2,s0,64
  li t1,-1
  sw t1,20(t2)
  sw t1,24(t2)
  sw t1,28(t2)
  vsetivli zero,5,e16,m1,ta,ma
  vle16.v v2,(t0)
  vsetivli t3,5,e32,m2,ta,ma
  vzext.vf2 v4,v2
  vsll.vi v6,v4,16
  vse32.v v6,(t2)
  sw t3,100(s0)
  csrr t1,vtype
  sw t1,104(s0)
  csrr t1,fflags
  sw t1,108(s0)
  ebreak
