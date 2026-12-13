# Klipper Parallel

**Move any motor while the printer prints, without stopping the print
head.** The worked example is the Snapmaker U1 with an MMU: the next
filament is loaded into a parked toolhead while another one prints.

In short: toolhead 0 prints, and the MMU loads the next lane into the parked
toolhead 1. The change is a toolhead swap. When toolhead 1 is done, it cuts the
filament and parks. While the next toolhead prints, the MMU pulls the old lane
out and loads the next one.

> Early alpha. Not tested on a real U1 yet.

**Start here**

* [Move a motor mid-print](../docs/Parallel_Motion.md), any Klipper printer
* [Snapmaker U1 setup](../docs/Parallel_U1_Setup.md): firmware and config files
* [OrcaSlicer settings and machine G-code](../docs/Parallel_Slicer.md)
* [Materials, preheating and tuning a preload](../docs/Parallel_Materials.md)
* [AFC and Happy Hare: which files to change](../docs/Parallel_AFC_HappyHare.md)
* [Test plan](../docs/Parallel_Testing.md)
* [Test print: multicolour cube](../docs/Parallel_Test_Cube.md)

**Look up**

* [Commands](../docs/Parallel_Commands.md)
* [Config options](../docs/Parallel_Config_Reference.md)
* [How it works](../docs/Parallel_Operations.md)
* [Release notes](../docs/Parallel_Release_Notes.md)

These pages are copied from the folder `docs/` of the repository. Please
change them there.
