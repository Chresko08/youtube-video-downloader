# YT-Turbo `v2.7.0-Turbo` — High-Speed YouTube Video & Audio Downloader

[![Live Demo](https://img.shields.io/badge/Live_Demo-Render-46E3B7?style=for-the-badge&logo=render)](https://youtube-video-downloader-jyvg.onrender.com/)
[![Version](https://img.shields.io/badge/Release-v2.7.0--Turbo-FB923C?style=for-the-badge)]()
[![Built With](https://img.shields.io/badge/Engineered_With-Google_Antigravity-38BDF8?style=for-the-badge)]()
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg?style=for-the-badge)](LICENSE)

> **Live Production App:** [https://youtube-video-downloader-jyvg.onrender.com/](https://youtube-video-downloader-jyvg.onrender.com/)

A high-throughput, cloud-resilient YouTube media extraction and muxing engine built with **Python (Flask)**, **WebAssembly FFmpeg (`@ffmpeg/ffmpeg`)**, and a **12-worker parallel extractor race**.

Originally started in **2024** as a simple hand-coded prototype, this project was completely re-architected in **2026 (`v2.7.0-Turbo`)** using **Google Antigravity** to overcome aggressive cloud datacenter IP blocking (`HTTP 403`), SABR/PO-token enforcement, and YouTube range-stream bandwidth throttling.

---

## Architecture & `v2.7.0-Turbo` Engineering Highlights

```mermaid
flowchart LR
    U["User Browser (WebAssembly FFmpeg + 3-Bar Telemetry)"] -->|"1. Paste URL"| API["Flask /api/formats (12-Worker Parallel Race)"]
    API --> E1["Direct InnerTube ANDROID_VR (Self-Bootstrapped visitorData)"]
    API --> E2["pytubefix (PO-Token + SABR Support)"]
    API --> E3["curl_cffi Chrome TLS Impersonation + Invidious / Anubis PoW"]
    API --> E4["yt-dlp (visionos / android_vr / web_embedded)"]
    E1 & E2 & E3 & E4 -->|"Fastest Winner (<1.0s)"| META["Instant Format & Adaptive Stream Matrix"]
    META -->|"2. Chunked &range= Fetch"| MUX["In-Browser WASM FFmpeg OR Single-Pass Server /api/mux"]
    MUX -->|"3. Zero-Copy MP4 / MP3 / M4A"| DL["Instant Local File Save"]
```

### 1. Sub-Second Parallel Extractor Race (`ThreadPoolExecutor`)
Cloud datacenter IPs (Render, Railway, AWS) frequently face `Sign in to confirm you're not a bot` blocks. Instead of relying on a single sequential extractor that hangs for 15+ seconds, `v2.7.0-Turbo` races multiple extraction engines concurrently and returns the first valid stream manifest in **under 1 second**:
- **Direct InnerTube `ANDROID_VR` Client**: Self-bootstraps fresh `visitorData` tokens directly from YouTube's InnerTube API with zero external process overhead.
- **`pytubefix` Engine**: Automatic Proof-of-Origin (`PO`) token generation and SABR stream handling.
- **`curl_cffi` TLS-Fingerprint Impersonation + Invidious Companion**: Impersonates real Chrome TLS/JA3 handshakes and includes a session-consistent **Anubis Proof-of-Work (PoW) solver** for companion instances.
- **`yt-dlp` Multi-Client Fallback**: Tuned `visionos`, `android`, and `web_embedded` player clients.

### 2. Anti-Throttling `&range=` Chunked Streaming & Proxy Race
- **Defeating Bandwidth Throttling**: YouTube throttles raw adaptive stream downloads unless byte-range requests are structured properly. Every chunk request appends explicit `&range=start-end` query parameters to saturate available bandwidth.
- **2-Second Proxy Pool Race (`shutdown(wait=False)`)**: When a cloud worker IP is rate-limited, a concurrent proxy race tests candidate proxies in parallel and locks onto the lowest-latency stream in `<2s` without waiting for stragglers.

### 3. In-Browser WebAssembly FFmpeg (`@ffmpeg/ffmpeg`) + Single-Pass Server Muxing
- **Zero-Server-CPU Client Muxing**: High-definition YouTube streams (`1080p60`, `1440p`, `4K`) separate video and audio tracks. `v2.7.0-Turbo` loads `@ffmpeg/ffmpeg` via WebAssembly directly in the browser (with automatic fallback to a single-pass `/api/mux` streaming endpoint), merging video + compact `m4a` audio with `-c copy -movflags +faststart`.
- **3-Phase Real-Time Linear Telemetry**:
  1. **Bar 1 — Stream Download**: Real-time `MB/s` throughput and byte progress across video/audio chunks.
  2. **Bar 2 — FFmpeg Track Muxing**: Live `-progress pipe:1` / WASM frame muxing percentage and elapsed timer.
  3. **Bar 3 — File Finalization**: Instant browser blob delivery (`MP4`, `MP3`, `M4A`).

---

## How I Used Google Antigravity to Build `v2.7.0-Turbo`

When I first built this downloader in **2024**, it was a basic `Flask + yt-dlp` wrapper. Over time, YouTube's bot detection evolved and broke standard cloud deployments.

Using the **Google Antigravity Desktop App** (paired with `/plan`, `/grill-me`, task-specific skills including `apple-design`, and live Chrome DevTools MCP inspection), I was able to:
- Rapidly prototype and benchmark 6 different extraction strategies against live cloud endpoints (`/api/diag`).
- Debug CORS headers, `Range` byte offsets, and `WebAssembly` memory buffers directly between the terminal and live browser tabs.
- Design a fluid, dark/light-mode responsive UI with 3-stage real-time progress telemetry.

---

## Local Setup & Development

1. **Clone the repository**:
   ```bash
   git clone https://github.com/Chresko08/youtube-video-downloader.git
   cd youtube-video-downloader
   ```

2. **Install Python dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

3. **Install `ffmpeg`** (optional locally; `imageio-ffmpeg` static binary is also auto-detected):
   ```bash
   # macOS
   brew install ffmpeg

   # Ubuntu / Debian
   sudo apt-get install ffmpeg
   ```

4. **Start the server**:
   ```bash
   python3 app.py
   ```
   Open `http://127.0.0.1:5000` in your browser.

---

## Legal Disclaimer
This project is an engineering case study in media streaming protocols, WebAssembly muxing, and resilient distributed extraction. Please respect copyright laws and YouTube's Terms of Service—only download content you own or have explicit permission to download.

## Author
**Shubham Srivastava** — Senior Technical Lead (Data Engineering) @ HCLTech · 5x Databricks Certified  
[LinkedIn](https://www.linkedin.com/in/chresko/) · [GitHub](https://github.com/Chresko08) · [Portfolio](https://chresko08.github.io/my-portfolio/)
