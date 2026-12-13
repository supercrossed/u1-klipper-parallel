# Klipper Parallel

**Move any motor while the printer prints, without stopping the print
head.** The worked example is the Snapmaker U1 with an MMU: the next
filament is loaded into a parked toolhead while another one prints.

In short: toolhead 0 prints, and the MMU loads the next lane into the parked
toolhead 1. The change is a head swap. When toolhead 1 is done, it cuts the
filament and parks. While the next toolhead prints, the MMU pulls the old lane
out and loads the next one.

> Early alpha. Not tested on a real U1 yet.

**Start here**

* [Move a motor mid-print](Parallel_Motion.md), any Klipper printer
* [Snapmaker U1 setup](Parallel_U1_Setup.md): firmware and config files
* [OrcaSlicer settings and machine G-code](Parallel_Slicer.md)
* [Materials, preheating and tuning a preload](Parallel_Materials.md)
* [AFC and Happy Hare: which files to change](Parallel_AFC_HappyHare.md)
* [Test plan](Parallel_Testing.md)
* [Test print: multicolour cube](Parallel_Test_Cube.md)

**Look up**

* [Commands](Parallel_Commands.md)
* [Config options](Parallel_Config_Reference.md)
* [How it works](Parallel_Operations.md)
* [Release notes](Parallel_Release_Notes.md)

These pages are copied from the folder `docs/` of the repository. Please
change them there.
