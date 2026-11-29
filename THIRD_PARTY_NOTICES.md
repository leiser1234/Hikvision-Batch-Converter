# Third-party components

The project's own source is separate from third-party software. A portable build embeds Python, Tcl/Tk, psutil and PyInstaller bootloader/runtime components. Retain the applicable licenses and notices supplied with those components; inspect the actual build before distributing it.

- Python: https://docs.python.org/3/license.html
- Tcl/Tk: https://www.tcl-lang.org/software/tcltk/license.html
- psutil (BSD-3-Clause): https://github.com/giampaolo/psutil/blob/master/LICENSE
- PyInstaller (GPL with bootloader exception): https://pyinstaller.org/en/stable/license.html
- FFmpeg/FFprobe: https://ffmpeg.org/legal.html — externally supplied, not included in the public build. License depends on the build configuration.
- Hikvision Playback SDK: proprietary, externally supplied; redistribution rights not established.
- NVIDIA NVENC and drivers: externally installed, subject to applicable NVIDIA terms.
- Microsoft Visual C++ and DirectX runtimes: externally supplied, subject to Microsoft terms.

This list is informational, not a substitute for preserving the actual applicable license texts and satisfying distribution obligations.
