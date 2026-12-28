/* Linker script for Track-A RAM-only Service Mode bridge (BULB.TXT).
 * Stage-1 cave loader loads \BULB.TXT to 0x1C4400000 and branches directly
 * to offset 0x0 (bulb_bridge_entry).  Zero .data/.bss allowed.
 */
ENTRY(bulb_bridge_entry)

SECTIONS
{
    . = 0x1C4400000;

    .text : {
        KEEP(*(.text.entry))
        *(.text .text.*)
    }

    .rodata : ALIGN(8) {
        *(.rodata .rodata.*)
    }

    __image_end = .;
    ASSERT((__image_end - 0x1C4400000) <= 0x10000, "bulb_bridge exceeds 64 KiB budget")

    /DISCARD/ : {
        *(.comment)
        *(.eh_frame*)
        *(.note*)
        *(.ARM.attributes)
    }
}
