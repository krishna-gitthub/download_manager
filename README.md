# 🚀 High-Performance IDM Clone (Python)

A multi-threaded download manager aimed at providing IDM-like speeds and reliability. It features file segmentation for general downloads and integrated video extraction for social media sites (YouTube, Instagram, etc.).

## ✨ Features

* **⚡ Segmented Downloading:** Splits files into multiple parts (default: 8) to maximize bandwidth utilization.
* **🎥 Universal Video Support:** Automatically detects video URLs (YouTube, Instagram, TikTok, etc.) and downloads them using `yt-dlp` integration.
* **⏯️ Resume Capability:** Smartly resumes interrupted downloads by verifying existing file segments.
* **🛡️ Network Resilience:** Includes auto-retry logic with exponential backoff and smart buffering to handle unstable connections.
* **📋 Clipboard Monitor:** Auto-detects URLs copied to the clipboard.

## 🛠️ Installation & Setup

### 1. Clone the Repository
```bash
git clone [https://github.com/yourusername/your-repo-name.git](https://github.com/yourusername/your-repo-name.git)
cd your-repo-name