# Why smaller LTX jobs still froze the video box

On 15 December 2026, image-guided LTX 2.5 jobs froze ComfyUI or triggered
an out-of-memory kill. The container had 26 GB of system RAM and a GPU
with 32 GB of VRAM. Text-to-video still worked.

## The first hypothesis

We suspected frame size. We replaced a full-resolution single pass with
two passes and capped the guide image at 0.5 megapixels. The job still
hung before the first sampling step, even with a smaller latent than
the successful text-to-video job. Reducing sampling work had missed
the point at which memory ran out.

## What held the memory

The server started with `--disable-dynamic-vram`. In the affected build,
a cast buffer kept memory-mapped pages of the Gemma text encoder resident
after the encoder appeared to unload. About 13 GB remained resident as
the transformer loaded. That left too little system RAM to proceed.
This matched [ComfyUI issue #17122](https://github.com/Comfy-Org/ComfyUI/issues/17122).

## Fix and verification

We removed the flag to re-enable dynamic VRAM. Text-to-video went from
46 seconds to 34 seconds, with about 23 GB of RAM free. The two-pass
first/last-frame job completed in 24 seconds with about 23 GB free and
no service restart. These are observations from this machine.

## Lessons

- Check which model was loading when the job stalled. A failure before sampling calls for a look at encoder memory and startup flags.
- Compare process resident memory and available RAM. Container memory totals can include reclaimable file cache.
- Repeat a known working job alongside the failing case. The change in free RAM on the control job helped verify the diagnosis.
