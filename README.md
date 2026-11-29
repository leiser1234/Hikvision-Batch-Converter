# Hikvision Legacy Video Batch Converter

A Windows desktop utility for recovering and converting legacy Hikvision DVR surveillance recordings into standard H.264 MP4 video files, with parallel CPU/GPU encoding, frame recovery verification and adaptive resource protection.

## Supported recordings

This project targets older Hikvision DVR systems, particularly equipment deployed in the late 2000s and early 2010s. Development used 252 recordings from 2010–2016 originating from the same offline DVR, which did not receive firmware updates. Compatibility depends on the actual recording format and firmware rather than recording date alone; other DVR models and firmware versions have not been comprehensively tested.

Typical characteristics:

- `.mp4` extension despite not being a conventional MP4 container.
- Binary signature `4HKH` (hex `34 48 4B 48`).
- Proprietary Hikvision container and suspected customized H.264 compression.
- Failure to open in ordinary media players or FFmpeg.
- Filenames often containing start and end timestamps.

## Quick start — convert recordings

Once the application and its dependencies are available, this is the quickest workflow for converting a batch:

1. **Select folders.** Choose the source recording directory, an output directory (or leave it blank for automatic naming), and the Hikvision SDK folder containing `PlayCtrl.dll`.
2. **Click Scan folder.** The application reads recording metadata and validates the SDK by decoding a sample frame. Confirm that the SDK status shows PASS before proceeding.
3. **Select GPU and CPU workers.** The best combination varies with hardware and recording characteristics. Start with a modest worker count (for example, four GPU workers and zero CPU workers on a supported NVIDIA system, or two CPU workers without NVIDIA hardware encoding). Increase only after establishing stable operation. The resource monitor can automatically reduce concurrency.
4. **Choose 16× decoder speed** to start for maximum supported decoding acceleration. If the system becomes unstable or frame recovery is poor, reduce the speed or worker count. The 85% CPU protection threshold is a scheduling threshold, not a hard CPU cap.
5. **Select the recordings in the list.** Use Ctrl+click for individual items or Shift+click for a range. Select all desired recordings to convert a full batch.
6. **Click Convert selected** and confirm the pre-conversion check. The application processes eligible recordings, verifies output frame counts and leaves the originals untouched. Existing outputs are protected from overwriting.

**Shortcut:** To convert every recording without an existing output, click **Convert missing** instead of manually selecting files.

16× is the maximum SDK acceleration demonstrated in testing, not a guarantee of 16× end-to-end conversion speed. Monitor the live protection status and aggregate FPS; more workers are not necessarily faster.

## Why conversion is necessary

FFmpeg may report `moov atom not found` or `Invalid data found when processing input`. These errors do not necessarily mean the footage is corrupt: intact video may be stored in a proprietary format that ordinary decoders cannot understand.

Static investigation during development identified references to Hikvision-specific demultiplexers, customized H.264 decoders and H.264 Joint Model (JM) reference software. H.264 was first standardized in 2003. One hypothesis is that the legacy codec incorporates work from early, potentially pre-standardization reference implementations; another is that Hikvision modified the syntax after standardization. The historical origin is not established. Extracted compressed payloads from the tested recordings did not decode directly using conventional H.264 tools. Renaming the files or simply stripping container headers is therefore insufficient for these samples.

## How it works

```text
Legacy Hikvision recording
          ↓
Hikvision Playback SDK (PlayCtrl.dll)
          ↓
Uncompressed video frames
          ↓
FFmpeg CPU or NVIDIA NVENC encoding
          ↓
Standard H.264 MP4
```

Original recordings are not modified or overwritten. The output is re-encoded, not a lossless remux; retain the originals for archival or evidentiary purposes.

## Features

### Batch conversion and management

- Recursive directory scanning and individual or group file selection.
- Custom output directory, with original directory hierarchy preserved.
- Recognition of existing outputs and conversion of missing recordings.
- Persistent SQLite conversion and verification history and application settings.
- Sortable recording information, live progress, aggregate throughput and estimated completion time.
- Queue pause/resume, controlled shutdown, unfinished queue recovery and optional speed testing.
- Detailed conversion and diagnostic logs.

### Performance and recovery

- NVIDIA NVENC hardware encoding and software CPU encoding, with independently configurable worker counts.
- Accelerated SDK decoding at 1×, 2×, 4×, 8× and 16×.
- Automatic GPU concurrency reduction on capacity errors; decoder speed fallback on applicable decoding failures.
- Automatic source frame-count and duration detection and FFprobe output frame-count verification.
- Configurable minimum frame recovery (97% by default; select 100% for strict frame-count recovery).
- Distinction between complete and partial recovery, with retries and independent verification of existing outputs.

Frame-count agreement alone does not guarantee identical pixels, ordering or original timestamps. A separate controlled decoder test compared these properties before encoding.

## Resource management and system protection

GPU encoding does not eliminate CPU decoding, memory use or storage bandwidth. Additional parallel workers do not necessarily improve throughput. The requested worker count is a target, not a guaranteed sustained concurrency level.

The application monitors CPU utilization, available RAM, Windows memory commit, GPU memory, NVENC utilization, GPU temperature and worker progress. Live resource readings and protection status appear in the GUI. Under resource pressure it can hold launches and reduce effective concurrency; an independent watchdog can terminate conversion workers under critical conditions. Persistent logs aid diagnosis. Bounded frame buffering and staggered worker launches help manage demand.

GPU session availability depends on the hardware, driver and other workloads. Encoder capacity failures can reduce the effective GPU worker count (for example, 16 to 8) and return unsuccessful jobs to the GPU queue. Zero CPU workers prohibits CPU encoding, including fallback; the decoder still uses CPU resources. Noncritical reductions allow active jobs to finish. The scheduler balances CPU and GPU allocations, permits up to three staggered launches per fresh telemetry sample, and can restore one temporarily restricted worker after 15 healthy seconds. GPU-only pressure restricts GPU launches; shared CPU or memory pressure restricts both. Encoder session failures reduce the GPU capacity limit independently. The CPU threshold of 85% is a scheduling trigger, not a hard utilization cap: active jobs can temporarily push utilization higher.

**Safety limitation:** During development, 12 GPU workers at 16× caused a system freeze requiring a manual power cycle. The precise cause was not established. Historical Windows graphics timeout reports predated the incident and do not prove its cause. This incident motivated the resource safeguards. No user-mode watchdog can guarantee recovery from a kernel-level driver or hardware stall. Start with modest settings and increase cautiously on untested hardware.

## Development and performance testing

| Component | Test system |
|---|---|
| CPU | AMD Ryzen 7 9800X3D (8 cores, 16 logical processors) |
| GPU | NVIDIA GeForce RTX 5080, 16 GB VRAM |
| System RAM | 64 GB installed (61.65 GB visible to Windows) |
| OS | 64-bit Windows |
| Python | 3.13 |
| Encoding | FFmpeg / NVENC |

The development archive contained 252 recordings and 417,121 SDK-reported frames. All recordings were converted during development, including some partial recoveries. The user reported completing the initial conversion and iteration process in less than 40 minutes, including retries and software revisions; this is not a controlled end-to-end benchmark.

### Metadata scanning

| Measurement | Result |
|---|---:|
| Files scanned successfully | 252/252 |
| Total frames reported | 417,121 |
| Scan time | 0.259 s |
| Average per file | Approximately 1 ms |

Extrapolating from the four smallest files overestimated the remaining frame count by 319.34%. The converter therefore queries actual SDK metadata. Storage, cache state and recording characteristics can affect scan times.

### Accelerated decoding and integrity

A 624-frame recording was decoded at multiple speeds. Raw decoded pixel hashes, frame numbers, timestamps and order were compared before FFmpeg encoding.

| Speed | Frames | Time | Measured FPS | Comparison |
|---|---:|---:|---:|---|
| 1× | 624/624 | 41.53 s | 15.0 | Baseline |
| 2× | 624/624 | 20.77 s | 30.0 | Identical to 1× |
| 4× | 624/624 | 10.36 s | 60.2 | Identical to 1× |
| 8× | 624/624 | 5.19 s | 120.2 | Identical to 1× |
| 16× | 624/624 | 2.59 s | 241.2 | Identical to 8× |

The fifth acceleration command was rejected by the tested SDK (error 2), so requested 32× and 64× speeds remained at 16×. No missing or extra pixel hash occurrences were observed at accepted speeds. These findings apply to the tested recording, not every possible file or SDK version. Actual end-to-end throughput includes encoding and I/O overhead.

### Stable scheduler and hybrid encoding

The first resource-aware scheduler sometimes left substantial capacity unused because it launched only one worker per telemetry sample and prioritized GPU jobs before CPU jobs. A revised scheduler balances the two allocations and permits bounded staggered launches. During a subsequent run requesting 16 GPU and 10 CPU workers at 16×, the application reported 1,094.8 aggregate FPS with six GPU and four CPU workers active. CPU pressure triggered the 85% scheduling threshold (watchdog reading 95%), while VRAM utilization was 19% and NVENC utilization was 17%. This is a snapshot, not a full-run benchmark. It suggests that CPU-side work can limit throughput even when the GPU encoder has spare capacity. Aggregate FPS is an application-reported progress metric, not independently measured sustained output FPS.

### Experimental optimizations not included in the stable release

**Hardware decoding:** A separate single-worker experiment requested hardware decoding through the Hikvision SDK, using the same 624-frame recording at 8×. Both runs returned identical decoded frame hashes, frame numbers and timestamps.

| Mode | Frames | Elapsed time | Process CPU time |
|---|---:|---:|---:|
| Software | 624/624 | 5.19 s | 3.92 s |
| Hardware requested | 624/624 | 5.17 s | 3.84 s |

The approximately 2% CPU-time reduction did not demonstrate meaningful GPU decoding acceleration. Actual hardware decoder activity was not independently confirmed; the SDK may have fallen back to software, and the proprietary codec may not be compatible with standard hardware decoding. The playback speed cap also limits the usefulness of elapsed-time comparisons. Hardware decoding remains experimental and is not enabled in the stable application.

**CPU encoder threading:** A separate experimental converter exposed FFmpeg software encoding thread counts (Auto, 1, 2, 4) to investigate contention with the Hikvision decoder. One observed run requesting 14 GPU and four CPU workers at 16× reported 1,002.8 aggregate FPS with five GPU and two CPU workers active. CPU utilization briefly approached 100% before the scheduler reduced concurrency. The exact thread setting was not captured in the screenshot. Different recordings and worker settings mean this cannot be treated as a controlled comparison with the stable run above. No repeatable performance improvement was demonstrated, so the experimental thread control was not merged.

**Conclusion:** The stable converter is retained without these experimental changes. Raising the CPU threshold or attempting to maximize worker count is not a project goal. Reliable conversion and system responsiveness take priority over marginal throughput gains. Potential future work includes profiling frame copies, color-plane rearrangement, auxiliary encoder threads and interprocess transfers; these optimizations were discussed but not benchmarked or implemented in the stable release.

## Research toward an independent decoder

A secondary objective is to eliminate the proprietary SDK dependency and, where possible, avoid re-encoding.

### Container and compressed video analysis

Two original 2010 recordings were examined. Preliminary independent container parsing identified the file header, frame record boundaries and compressed payload lengths, matching the SDK counts of 64 and 624 frames (688 total). Three distinct frame record types and a recurring 16-frame pattern were observed. The codec meaning of those types remains unresolved.

Direct decoding attempts using H.264, H.265, MPEG-4 and H.263 did not yield usable video. Searches for conventional Annex B start codes and tests of common length-prefixed NAL representations also failed. These experiments suggest that the obstacle extends beyond ordinary container packaging, although the exact codec syntax has not been established.

### SDK investigation

Static analysis examined `PlayCtrl.dll`, `AnalyzeData.dll`, `SystemTransform.dll`, `HWDecode.dll` and `HCPlayBack.dll`. References to proprietary demultiplexers, customized decoders, packet extraction interfaces, stream transformation functions and H.264 reference software provided leads for further research. No working compressed-stream transformation or independent decoded picture has been demonstrated.

| Research objective | Status |
|---|---|
| File identification and container parsing | Preliminary results on two recordings |
| Frame boundaries and compressed payload extraction | Preliminary results on two recordings |
| Exact codec identification | Unresolved |
| Standard H.264 bitstream translation | Unresolved |
| Independent decoding and lossless remuxing | Future work |

The working converter still uses the original Playback SDK. Contributions from developers familiar with video compression, early H.264 reference implementations and binary format analysis are welcome. No proprietary implementation code has been incorporated into an independent decoder.

## System requirements and dependencies

- 64-bit Windows.
- Compatible Hikvision Playback SDK libraries.
- FFmpeg and FFprobe available in the local `tools` folder or on PATH.
- Python 3.13 (tested), Tkinter and `psutil` when running from source.
- Sufficient output disk space.
- Optional NVIDIA GPU and compatible drivers for NVENC; CPU encoding is supported without an NVIDIA GPU.

### Playback SDK dependencies

The application directly loads `PlayCtrl.dll`. A dependency test on the development system successfully decoded 64/64 frames (704×480, 15 FPS) using the full original SDK directory. The following SDK-local modules were newly observed during that test:

- `PlayCtrl.dll`
- `AudioRender.dll`
- `SuperRender.dll`
- `d3dx9_43.dll`

Windows also loaded system libraries and `MSVCR90.dll` from its WinSxS Visual C++ 2008 runtime. The test did not establish that these four SDK files alone are sufficient, nor that all are necessary. The subsequent release candidate successfully validated and converted recordings using the four-file local SDK folder on the development computer. This does not establish that all four are necessary or that a clean Windows installation will work without additional runtimes. The full network-camera SDK is not expected to be needed for local decoding.

Obtain compatible proprietary libraries from an authorized source. Redistribution permission for the SDK version used during development has not been established. Do not assume that availability in a third-party repository grants redistribution rights.

## Installation and distribution

The current development version runs from Python source. A portable Windows build script is provided to bundle Python, Tkinter and psutil; the packaged executable has not yet been validated. FFmpeg and the proprietary SDK will be handled separately unless redistribution requirements are satisfied. To run from source, install dependencies with `python -m pip install -r requirements.txt`, then run `python hikvision_converter.py`. Select source, output and SDK folders in any order, validate the SDK and scan before conversion. FFmpeg and FFprobe are discovered in the local `tools` folder, then alongside the application, then on PATH.

## Limitations and future work

- Audio preservation is not currently supported.
- Outputs are re-encoded; complete timestamp and proprietary metadata preservation is not established.
- Some recordings may not permit 100% recovery.
- Compatibility across DVR models and firmware versions is not established.
- Resource safeguards cannot prevent every hardware or OS failure.
- Independent legacy decoding, direct stream extraction, audio support, additional hardware encoders, automated dependency setup, portable packaging, and broader compatibility testing are future work.

## Contributing

Compatibility reports, bug reports, performance results and code contributions are welcome. Include DVR model, approximate recording date, SDK version, file signature, expected frame count, system specifications and relevant sanitized logs when possible. Do not publicly upload surveillance footage containing identifiable people or private information without authorization.

## Third-party components and disclaimer

This independent project uses Hikvision Playback SDK, FFmpeg/FFprobe, NVIDIA NVENC, Python, Tkinter and psutil. Third-party components remain subject to their applicable licensing terms. This project is not affiliated with or endorsed by Hikvision, NVIDIA or FFmpeg. Use only recordings you are authorized to access, retain backups and choose appropriate conversion settings. Compatibility, complete recovery, evidentiary integrity and system stability are not guaranteed.


## Public-release candidate: SDK selection

Choose the folder containing `PlayCtrl.dll` using the SDK folder Browse button. Source, output and SDK folders can be selected in any order without premature scanning; the folder browsers start from the current selection when it exists. The app checks DLL loading and required SDK exports in a separate process. Choose the recording source and scan to perform a first-frame decoding check on the smallest usable recording before conversion. A successful check is not a guarantee of full recording recovery. Changing the SDK folder or changing its DLL inventory requires rescanning.

Four SDK-local modules were observed during a successful 64-frame test using the original full SDK: `PlayCtrl.dll`, `AudioRender.dll`, `SuperRender.dll`, and `d3dx9_43.dll`. The Microsoft VC90 runtime was loaded from Windows. The subsequent release candidate successfully validated and performed conversions with the four-file local SDK directory on the development computer. Whether every file is necessary, and whether a clean Windows installation needs additional runtimes, remain unverified. Do not commit proprietary binaries or private recordings.

Run from source with `python -m pip install -r requirements.txt` followed by `python hikvision_converter.py`. The stable release candidate has been exercised under Windows on the development system, including SDK validation and mixed CPU/GPU conversion. Broader compatibility and portable executable testing remain outstanding.

## Building the portable Windows application

On 64-bit Windows with Python installed, double-click `build.bat`. It creates a local virtual environment and builds two executables: the windowed `HikvisionConverter.exe` launcher and the console-capable `ConverterEngine.exe` used by the GUI, workers and watchdog. Keep the `_internal` directory and both executables together. The output is `dist/ConverterEngine/`. The build intentionally does not copy proprietary or external binaries. For local testing, copy your authorized SDK libraries into `sdk/` and FFmpeg/FFprobe into `tools/` inside that output folder. Launch `HikvisionConverter.exe`. The portable build has not been tested on Windows yet. Verify dependency licenses and notices before redistribution.
