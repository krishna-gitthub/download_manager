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

### FTP connections and saved credentials

Use `ftp://` for plain FTP, `ftp+tls://` for explicit FTPS (default port 21), or `ftps://` for implicit FTPS (default port 990). Both FTPS modes verify the server certificate and encrypt the control and data connections. The application shares two simultaneous FTP sessions per host and port across previews and transfers. Set `ftp_connections_per_host` to `1` in the settings file for stricter servers. FTP ranges still use separate logins.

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
