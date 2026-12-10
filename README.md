# 🚀 High-Performance IDM Clone (Python)

A multi-threaded download manager aimed at providing IDM-like speeds and reliability. It features file segmentation for general downloads and integrated video extraction for social media sites (YouTube, Instagram, etc.).

## ✨ Features

* **⚡ Segmented Downloading:** Uses byte ranges for HTTP(S) and FTP files of known size. HTTP uses a strong ETag, a qualifying Last-Modified date, or an expected SHA-256. FTP uses binary SIZE/MDTM and REST, or an expected hash with SIZE and REST.
* **🎥 Universal Video Support:** Automatically detects video URLs (YouTube, Instagram, TikTok, etc.) and downloads them using `yt-dlp` integration.
* **⏯️ Resume Capability:** Resumes validated ranged parts, including a one-segment range. A server that ignores ranges, or a file without a usable validator or expected hash, uses a fresh full transfer. The main queue and the details window explain when the server changes the validator or declines a range. For a transient HTTP error, a server-requested wait over 60 seconds releases the queue slot and shows when to resume.
* **🛡️ Network Resilience:** Includes auto-retry logic with exponential backoff and smart buffering to handle unstable connections.
* **📋 Clipboard Monitor:** Enable **File → Prompt for copied links** to show an **Add copied link** button when you copy a URL. Your clipboard keeps its contents.

## 🛠️ Installation & Setup

### 1. Clone the Repository
```bash
git clone https://github.com/krishna-gitthub/download_manager.git
cd download_manager
```

### 2. Install dependencies with Python 3.12

```bash
python -m pip install -r requirements.txt
```

### 3\. ⚠️ Important: Install FFmpeg (Required for Videos)

This tool requires **FFmpeg** to merge video and audio streams.

1.  Download `ffmpeg-release-essentials.zip` from [gyan.dev](https://www.gyan.dev/ffmpeg/builds/).
2.  Extract the zip file.
3.  Copy **`ffmpeg.exe`** and **`ffprobe.exe`** from the `bin` folder.
4.  Paste them into the root folder of this project (same folder as `main.py`).

## 🚀 Usage

Run the main application:

```bash
python main.py
```

1.  Click **Add URL**, or use **Add copied link** if clipboard prompts are enabled.
2.  Paste a URL to preview its name or title and size. Choose the destination folder. Direct files, including downloadable MP4 and MP3 files, support segments and an optional SHA-256 checksum. A single downloaded part is verified and renamed in place.
3.  For videos with multiple resolutions, choose an available maximum resolution or leave **Best** selected. Click **Start Download**. ChatGPT Library links provide **Open in browser**.

4. Each new download opens a separate details window. **Download Status** shows transfer bytes, rate, ETA, overall progress, and individual segments or media streams. Close the window to keep the download running in the queue, or double-click its row to reopen it.
5. In **Speed Limiter**, enter a rate in KiB/s and check **Apply speed limit**. Uncheck it to return to unlimited speed and keep your chosen rate. All file segments and native media reads share the limit. External media downloaders manage their own transfer rate.
6. In **Upon Completion**, choose a file action or select **Sleep**, **Shut down**, or **Hibernate** where supported. Set the warning countdown in seconds (default 10). On successful completion a separate window counts down and offers **Cancel**, including while the app is in the tray. If another download requests a power action during the countdown, the warning identifies the skipped request.
7. Choose **Minimize to tray** from the transfer window or the main **File** menu. The tray icon restores the manager and the transfer windows that were visible. Enable **File → Send to tray when minimized** to use the tray for the main window’s minimize button.
8. Right-click a download row for file, clipboard, and transfer actions. Hover over the row to see its URL and download location.
9. Choose **Delete…** to remove the entry from the list or permanently delete the completed file shown in the dialog. Removing an entry clears its temporary segments and keeps its finished file.

Settings, logs, and download history are stored in the per-user IDMClone application data directory. On first launch the app imports preferences from a settings file beside the source, if present. Invalid history records are retained in the SQLite rejected_downloads table.

Video jobs stage their files in a per-download folder. Pause releases the queue slot, Resume reuses compatible yt-dlp parts, and Remove clears the task’s staging folder. Untracked files left by older releases are kept.

### Batch downloads and portable job lists

Open **File → Batch downloads**. Paste one URL per line or load a UTF-8 text file. **Expand ranges and remove duplicates** previews the exact URLs. For example, `https://example.org/model-0000[1-4]-of-00004.gguf` generates four shard jobs, from `00001` through `00004`. Use `[001-012]` for padded numbers, `[a-d]` or `[A-D]` for letters, and combine ranges to generate each combination. A batch accepts up to 10,000 unique URLs. Choose **Direct files** for a known shard set to skip individual type previews.

**File → Export job list** saves all queue definitions and job settings in JSON, including destinations, filenames, per-file limits, checksums, media resolutions, schedules and completion actions. **Import job list** restores jobs as stopped entries and skips previously imported job IDs. Start their queue or apply a queue schedule to run them. A conflicting queue schedule gets its own imported queue. The list contains job definitions. Downloaded files, partial bytes, and URL userinfo are excluded. Signed query strings are preserved.

### Queue schedules and completion actions

In **Queues → Manage queues**, create a queue such as **Overnight**, set its local start and stop date/times, and choose its completion action and countdown. A new custom queue starts on hold. Select a queue in **Add URL** or **Batch downloads**. The toolbar filters the task table, and a row’s **Move to queue** menu changes its assignment.

One-time schedules run while the app is open, including in the tray. A scheduled stop holds waiting jobs and interrupts active members so their compatible parts can resume. Other queues continue under the shared concurrency limit. **Queues → Start** retries unfinished members of the selected queue and honors individual future start times. When every member succeeds, the queue can request sleep, shutdown, or hibernation with a cancellable warning. Failed, paused, or credential-blocked members keep the queue unfinished.

### Site grabber

Open **File → Site grabber**, enter a starting page and extensions such as `pdf, jpg, png, zip`, and select a depth. Depth 0 checks the starting HTML. Depth 1 also checks pages linked directly from it. Navigation stays on the starting origin. Matching file links may point to a CDN or another host. Review or edit the discovered URLs, choose a folder and queue, then select **Add to queue**. Scans use static HTML and stop after 200 pages or 10,000 matches. Links created only by JavaScript require another source.

### Adaptive ranges and shared bandwidth

For validated, resumable files with multiple connections, a worker that finishes takes half of the largest unfinished range when at least 1 MiB remains there. Each worker reuses its HTTP session or FTP control connection when the server permits it. The transfer window shows the new ranges. The app saves the split boundaries before starting the helper so a restart can reuse the correct parts. A server that changes the file or declines ranges follows the existing full-transfer recovery path.

Open **Queues → Global transfer limits** to set a combined KiB/s cap or a decimal MB allowance per rolling hour. **Spread the hourly allowance evenly** also paces reads across the hour. Otherwise transfers can use the available quota immediately and wait as older usage expires. A zero value disables that limit. The global policy applies alongside each file’s speed limiter.

Direct HTTP(S), FTP(S), and native yt-dlp media reads share the allowance, including retries. The meter counts transfer payloads. Link previews, crawler HTML, protocol overhead and other applications are outside its scope. Streams that require an external network downloader need the global limits disabled. Local FFmpeg merging can proceed with limits enabled. Usage survives restart. An abrupt exit may conservatively retain a small allowance that was already reserved for outstanding reads.

### FTP connections and saved credentials

Use `ftp://` for plain FTP, `ftp+tls://` for explicit FTPS (default port 21), or `ftps://` for implicit FTPS (default port 990). Both FTPS modes verify the server certificate and encrypt the control and data connections. The application shares two simultaneous FTP sessions per host and port across previews and transfers. Set `ftp_connections_per_host` to `1` in the settings file for stricter servers. Workers reuse an FTP control login after a confirmed transfer. A rejected or interrupted range can require a new login.

Authenticated transfers use the URL credentials in memory. The queue, Copy URL, client log, saved history, and transfer manifest show the address with userinfo removed. After a restart, choose **Resume** and enter the authenticated URL for the same file and account. A scheduled authenticated transfer waits for credentials. On upgrade, the app cleans its current log and database and rewrites compatible tracked transfer manifests to preserve resumable parts. Older copies of these files, including backups, may retain previous URLs. Query strings are preserved.

The default queue limit is four. The settings file accepts integers from 1 through 128 for `max_concurrent_downloads`. Invalid types use the default, and integer values outside the range are clamped to its endpoints.

### Running tests

```bash
python -m pip install -r requirements-dev.txt
python -m unittest discover -v
```

The development dependencies include the local FTP and FTPS integration server. The GitHub Actions workflow runs the suite on Windows and Linux. On Windows, a native regression test verifies cancellation of a worker and its child process. Each video starts a separate process so that stopping one transfer also stops its helpers. Worker diagnostics go to the application log.

## 🏗️ Technical Architecture

  * **GUI:** Built with PyQt5 for a responsive desktop experience.
  * **Concurrency:** Uses Python `threading` to handle UI updates and download streams simultaneously.
  * **Backend:** \* `requests` for HTTP/Segmented downloads.
      * `yt-dlp` for media extraction.

<!-- end list -->
