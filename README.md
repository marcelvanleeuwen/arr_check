# arr_check

Check Lidarr albums for 24-bit audio, mixed bit depths and vinyl sources. Check Sonarr episodes for HDR and Dolby Atmos.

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
| `--verify-24bit` | Find complete monitored albums with only 24-bit tracks. Default check. |
| `--verify-mixed` | Find monitored albums with both 24-bit tracks and tracks of another bit depth. All bit depths must be known. |
| `--verify-vinyl` | Look for signs of a vinyl source, including on unmonitored albums. |
| `--ffprobe` | Read audio files directly. Requires FFmpeg's `ffprobe` and access to the file paths used by Lidarr. Alias: `--verify-files`. |
| `--unmonitor` | Stop monitoring complete albums found by `--verify-24bit`. |
| `--remove` | Remove all files from albums found by `--verify-mixed` or `--verify-vinyl`. Keep or turn album monitoring on. |

Check mixed albums first, then review the removal list before confirming.

```sh
python3 arr_check.py lidarr --verify-mixed
python3 arr_check.py lidarr --verify-mixed --remove
```

**Removal includes every track on each matching album, even 24-bit tracks.** If you select both mixed and vinyl checks, removal applies to both groups.

Before removing files, set a **Recycle Bin** folder in Lidarr under **Settings > Media Management** and turn off **Unmonitor Deleted Tracks**. The script must be able to access the recycle bin at the same path.

### Scan results

| Result | Meaning |
| --- | --- |
| `24-BIT` | The album is complete and all files are 24-bit. |
| `MIXED` | The album contains 24-bit files and files of another known bit depth. Tracks may still be missing. |
| `NOT 24-BIT` | None of the files are 24-bit. |
| `INCOMPLETE` | Tracks or files are missing. |
| `UNKNOWN` | The scan could not determine the bit depth of one or more files. |
| `UNCERTAIN` | The bit depths differ, but a missing file path prevents a confirmed mixed result. |
| `NO AUDIO` | Lidarr reports no audio files for the album. |
| `VINYL` | At least one file shows signs of a vinyl source. |
| `UNMONITOR planned` | The script plans to stop monitoring this album. |
| `REMOVE ALL FILES` | The script plans to remove every file in this album. |

## Sonarr

| Option | What it does |
| --- | --- |
| `--verify-hdr-atmos` | Check monitored and unmonitored series and seasons. Skip specials (season 0). Default check. |
| `--unmonitor` | Stop monitoring complete seasons that pass the check. For ended series, also stop monitoring the series if every regular season passes. |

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

## Shared options

| Option | What it does |
| --- | --- |
| `--url URL` | Set the server address. Defaults to `http://localhost:8686` for Lidarr and `http://localhost:8989` for Sonarr. Aliases: `--lidarr-url` and `--sonarr-url` respectively. |
| `--yes`, `-y` | Skip all confirmations, including file removal. |
| `--help`, `-h` | Show help for the selected service. |

Always include the matching `--verify-*` option when using an action. Type `YES` to stop monitoring or `DELETE` to remove files. Any other answer cancels the operation.
