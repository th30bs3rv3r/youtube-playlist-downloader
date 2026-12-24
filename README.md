# YouTube Downloader (yt-dlp)

Automated Python script to download a single YouTube video or an entire playlist using `yt-dlp`.

## Setup

`yt-dlp` and `ffmpeg` are used under the hood (`ffmpeg` is needed to merge HD video + audio streams, convert audio, and embed metadata/subtitles/thumbnails).

```bash
pip install -U -r requirements.txt
```

## Usage

### Interactive mode
Run with no arguments and follow the prompts:

```bash
python youtube_downloader.py
```

### Single video
Each single video is saved in its own folder under `downloads/<Video Title>/<Video Title>.<ext>` alongside its `sources.txt`:

```bash
python youtube_downloader.py "https://www.youtube.com/watch?v=VIDEO_ID"
```

### Whole playlist
Playlists are automatically saved inside `downloads/<Playlist Title>/` with numbered filenames (`01 - Title.mp4`, etc.), a `sources.txt` file containing the source URL and a numbered `Content:` list of all video titles, and an `archive.txt` file so interrupted playlists **automatically resume where they left off** on the next run:

```bash
python youtube_downloader.py "https://www.youtube.com/playlist?list=PLAYLIST_ID"
```

### Only the single video from a playlist URL
```bash
python youtube_downloader.py --single "https://www.youtube.com/watch?v=VIDEO_ID&list=PLAYLIST_ID"
```

### Common options
```bash
# Limit video quality to 1080p and save to a custom folder (--path, -o, or --output)
python youtube_downloader.py -q 1080 --path "D:/Videos" "<URL>"

# Download a playlist as MP3 audio with metadata and thumbnails
python youtube_downloader.py -a --audio-format mp3 --embed-metadata --embed-thumbnail "<PLAYLIST_URL>"

# Download playlist items 5 through 15 and skip already-downloaded videos on re-runs
python youtube_downloader.py --start 5 --end 15 --archive archive.txt "<PLAYLIST_URL>"

# Preview items without downloading
python youtube_downloader.py --dry-run "<PLAYLIST_URL>"

# Download subtitles (English) and embed them
python youtube_downloader.py --subs --sub-langs "en.*" "<URL>"

# Batch download from a file (one URL per line, # for comments; auto-reloads new URLs added while running)
python youtube_downloader.py --batch-file urls.txt

# Disable or toggle the live ASCII rocket animation, sync mode, or light-terminal shading
python youtube_downloader.py --no-animation "<URL>"
python youtube_downloader.py --no-sync-rocket "<URL>"
python youtube_downloader.py --paper "<URL>"

# Control desktop toast notifications and completion audio chime
python youtube_downloader.py --no-notify "<URL>"
python youtube_downloader.py --no-sound "<URL>"
```

## Configuration File (`config.toml`)

The script automatically loads [config.toml](config.toml) next to [youtube_downloader.py](youtube_downloader.py). Any flag passed on the command line overrides the value in `config.toml` (boolean flags support `--flag` and `--no-flag`, e.g., `--audio` / `--no-audio`, `--notify` / `--no-notify`).

```powershell
# Generate a starter config file at a custom path
python youtube_downloader.py --init-config my_config.toml

# Run using a custom config file
python youtube_downloader.py --config my_config.toml "<URL>"
```

## Cookies (YouTube Premium, Members-Only & Age-Restricted Videos)

You can authenticate downloads in either of two ways (set them via CLI flags or in `config.toml`):

1. **From a `cookies.txt` file (most reliable on Windows)**
   - Install a Netscape-format cookie exporter browser extension (such as *Get cookies.txt LOCALLY*).
   - While logged into YouTube (ideally in a private/incognito tab so cookies don't rotate immediately), export cookies for `youtube.com` to `cookies.txt`.
   - Pass it to the script:
     ```powershell
     python youtube_downloader.py --cookies cookies.txt "<URL>"
     ```
2. **Directly from your browser**
   ```powershell
   # List browsers and profiles detected on your computer
   python youtube_downloader.py --list-browsers

   # Auto-pick an installed browser (prefers Firefox on Windows)
   python youtube_downloader.py --cookies-from-browser auto "<URL>"

   # Or choose a specific browser / profile
   python youtube_downloader.py --cookies-from-browser firefox "<URL>"
   python youtube_downloader.py --cookies-from-browser "chrome:Profile 1" "<URL>"
   ```
   > Tip: Chromium-based browsers (Chrome, Edge, Brave) sometimes lock their cookie database while running on Windows. Close the browser first, use Firefox (works while open), or export `cookies.txt`.

> Never commit or share your `cookies.txt` file—it contains your active YouTube session.

## PO Token Provider (`bgutil-ytdlp-pot-provider`)

The workspace includes `bgutil-ytdlp-pot-provider` (`bgutil-ytdlp-pot-provider/server/build/generate_once.js`) to generate YouTube Proof-of-Origin tokens automatically via Node.js. It is auto-detected by [youtube_downloader.py](youtube_downloader.py) with no background server required (or start `node bgutil-ytdlp-pot-provider/server/build/main.js` if you prefer faster HTTP server mode on `127.0.0.1:4416`).

## Rocket Animation & Notifications

- While downloading in an interactive terminal, the script displays the live animated ASCII rocket from [rocket_animation.py](rocket_animation.py) above the progress bar.
- By default (`sync_rocket = true`), the rocket **waits on the pad** venting LOX while fetching metadata, **retracts the arm and ignites** as download starts, **climbs proportionally** with the download percentage, and **performs a landing burn** during `ffmpeg` merging/completion. Streams with unknown total size automatically fall back to the smooth 18-second loop.
- Shorter terminal windows auto-crop top sky rows so the pad and flame remain visible, and piped/`--no-animation`/`--verbose`/`--dry-run` runs fall back to plain text output.
- When downloads finish, a native Windows desktop toast notification and subtle chime play (disable with `--no-notify`, `--no-sound`, or in `config.toml`).

Run `python youtube_downloader.py --help` to see all available flags.
