# arr_check

Check Lidarr albums for 24-bit audio, mixed codecs or bit depths and vinyl sources. Check Sonarr episodes for HDR and Dolby Atmos.

Requires Python 3. No extra Python packages are needed.

## Quick start

Run either command from the project folder. Both are read-only.

```sh
python3 arr_check.py lidarr --verify-24bit
python3 arr_check.py sonarr --verify-hdr-atmos
```

Enter your API key when prompted, or set `LIDARR_API_KEY` or `SONARR_API_KEY` in your environment.

## Lidarr

| Option | What it does |
| --- | --- |
| `--verify-24bit` | Find complete albums with only 24-bit tracks. Default check. |
| `--verify-incomplete` | Find albums with some audio files and missing tracks. |
| `--verify-mixed` | Find albums with mixed codecs, mixed bit depths, or lossy files alongside files of known bit depth. MP3 and FLAC count as mixed even when the FLAC bit depth is unknown. |
| `--verify-vinyl` | Check all albums for vinyl sources, including unmonitored albums. Shows each result as the scan runs, including audio details and progress. |
| `--ffprobe` | Read audio files directly. Requires FFmpeg's `ffprobe` and access to the file paths used by Lidarr. Alias: `--verify-files`. |
| `--unmonitor` | Stop monitoring complete 24-bit albums. Requires `--verify-24bit`; that check on its own changes nothing. |
| `--remove` | Remove all files from eligible albums found by `--verify-incomplete`, `--verify-mixed` or `--verify-vinyl`. Keep or turn album monitoring on. |

Scan incomplete albums first. The second command asks for confirmation before removing all remaining files from eligible albums.

```sh
python3 arr_check.py lidarr --verify-incomplete
python3 arr_check.py lidarr --verify-incomplete --remove
```

Incomplete removal requires a monitored album and artist, at least one linked file and a track explicitly marked missing. The script skips empty albums and inconsistent file lists. A track count difference alone does not trigger removal.

To check mixed albums:

```sh
python3 arr_check.py lidarr --verify-mixed
python3 arr_check.py lidarr --verify-mixed --remove
```

**Removal includes every track on each eligible album, even 24-bit tracks.** Different codecs (such as MP3 and FLAC) or different bit depths qualify. A lossy file paired with a file of known bit depth also qualifies, even if the second codec is unknown. A known codec difference is enough even if bit depth is unavailable. Removal takes priority over `--unmonitor` and keeps the album monitored. The script skips removal if file paths are missing or the file list changes. Removal applies to all selected removal checks. Each album is cleared at most once.

Before removing files, set a **Recycle Bin** folder in Lidarr under **Settings > Media Management** and turn off **Unmonitor Deleted Tracks**. Lidarr must be able to list the parent folder and write to the recycle bin. The script checks the folder through the Lidarr API, so the path does not need to exist on the computer running the script.

### Scan results

Files are grouped by format, bit depth and sample rate. Lossy formats such as MP3 and AAC also show the bitrate when available. The scan uses Lidarr metadata by default and falls back to the file extension for the format. Use `--ffprobe` to read the files directly.

```text
24-BIT      Artist - Album A | FLAC / 24-bit / 96 kHz | 10 tracks, complete
MIXED       Artist - Album B | 2 × FLAC / 16-bit / 44.1 kHz, 8 × FLAC / 24-bit / 96 kHz
LOSSY       Artist - Album C | MP3 / 44.1 kHz / 320 kbps | 32 files
```

`UNKNOWN` refers to bit depth. Recognized lossy codecs do not count toward the unknown bit depth total. For containers such as OGG and M4A, the codec determines whether the audio is lossy.

| Result | Meaning |
| --- | --- |
| `24-BIT` | The album is complete and all files are 24-bit. |
| `MIXED` | Files differ in codec or bit depth, or the album combines lossy files with files of known bit depth. |
| `NOT 24-BIT` | None of the files are 24-bit. |
| `INCOMPLETE` | Tracks or files are missing. |
| `LOSSY` | All files use lossy codecs such as MP3, AAC, Vorbis or Opus. |
| `UNKNOWN` | The scan could not classify the album, usually because bit depth information is missing or conflicting. |
| `NO AUDIO` | Lidarr reports no audio files for the album. |
| `VINYL` | At least one file shows signs of a vinyl source. The result includes the evidence. |
| `NO VINYL` | No vinyl source was identified in the available metadata. |
| `UNMONITOR planned` | The script plans to stop monitoring this album. |
| `REMOVE ALL FILES` | The script plans to remove every file in this album. |

## Sonarr

| Option | What it does |
| --- | --- |
| `--verify-before YEAR` | Preview both sides of the start year cutoff. Skip unknown years and season 0. |
| `--monitor` | With `--verify-before YEAR`, enable monitoring from YEAR onward. Skip complete HDR + Atmos seasons and series. |
| `--verify-hdr-atmos` | Check monitored and unmonitored series and seasons. Skip specials (season 0). Default check. |
| `--unmonitor` | Stop monitoring selected seasons. Turn off the series itself only if it has ended and passes the selected check. |

### Start year

```sh
python3 arr_check.py sonarr --verify-before 2020
python3 arr_check.py sonarr --verify-before 2020 --unmonitor
```

The first command previews both directions. The second applies only the older-series rule.

With `--unmonitor`, a fully downloaded, ended series that started in 2019 qualifies, including seasons released after 2019. A series that started in 2020 does not. This check leaves ongoing series and all their seasons unchanged, even if the series started before 2020.

To disable monitoring, Sonarr must report a file for every regular episode, including those in unmonitored seasons. If a single episode is missing, the entire series stays unchanged. The script checks again before saving. Video and audio quality do not matter. Use it separately from `--verify-hdr-atmos`.

To apply both rules with one confirmation:

```sh
python3 arr_check.py sonarr --verify-before 2020 --unmonitor --monitor
```

For series starting in 2020 or later, `--monitor` leaves complete HDR + Atmos seasons unchanged. If every regular season qualifies, the series stays unchanged too. Otherwise the script enables the series and only the seasons that need files or upgrades, even if they were disabled manually. It checks again before saving. Season 0 stays unchanged.

### HDR and Atmos

Every episode must have a file, and Sonarr must report both HDR and Dolby Atmos for every file. Ongoing series stay monitored. The script leaves unmonitored series and seasons unchanged.

```sh
python3 arr_check.py sonarr --verify-hdr-atmos --unmonitor
```

### Scan results

| Result | Meaning |
| --- | --- |
| `MATCH` | The season or ended series passes the HDR and Atmos check. |
| `NO MATCH` | The season is empty, episodes are missing, or a file lacks confirmed HDR or Atmos. |
| `KEEP SERIES` | The ended series failed the full check. Individual seasons may still qualify. |
| `UNMONITOR` | The script plans to stop monitoring this season or series. |

## Scan summary

Each scan shows the library size, monitoring status, results, errors and elapsed time. The timer stops before confirmation and changes.

Lidarr counts each scanned album once. Audio checks include monitored and unmonitored albums. The 24-bit total is split by monitoring status. A complete 24-bit album with different codecs can also count as mixed. Vinyl is a separate check. Already unmonitored albums are skipped for incomplete and mixed removal and unmonitoring. Explicit vinyl removal still applies to unmonitored albums.

Sonarr counts regular seasons from successfully scanned series. Specials are excluded.

When you request changes, the script shows the plan before applying it. The final report counts only changes verified by Lidarr or Sonarr. After file removal, Lidarr lists each affected artist and album, the reason (incomplete, mixed or vinyl) and the number of files removed. The album stays in Lidarr.

## Shared options

| Option | What it does |
| --- | --- |
| `--url URL` | Set the server address. Defaults to `http://localhost:8686` for Lidarr and `http://localhost:8989` for Sonarr. Aliases: `--lidarr-url` and `--sonarr-url` respectively. |
| `--yes`, `-y` | Skip all confirmations, including file removal. |
| `--help`, `-h` | Show help for the selected service. |

Always include the matching `--verify-*` option when using an action. Type `YES` to confirm monitoring changes or `REMOVE` to remove files. Any other answer cancels the operation.
