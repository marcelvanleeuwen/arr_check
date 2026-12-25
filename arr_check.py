#!/usr/bin/env python3
"""Check Lidarr for 24-bit audio and Sonarr for HDR and Dolby Atmos. Read-only by default."""
from collections import defaultdict
from http.client import HTTPException
from time import monotonic
import argparse
from getpass import getpass
import json
import os
import ntpath
import posixpath
import re
import shutil
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

# Network, HTTP and response errors that count as a failed API call.
API_ERRORS = (OSError, HTTPException, ValueError, KeyError, TypeError)


class NoRedirect(HTTPRedirectHandler):
    """Refuse redirects so the API key is never sent to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise URLError(f"HTTP {code} redirect to {newurl} refused. Set --url to the final server address.")


def parse_bits(value):
    """Lidarr may return bit depth as a number or string."""
    match = re.fullmatch(r"\s*(\d+)\s*(?:-?\s*bits?)?\s*", str(value), re.I)
    return int(match.group(1)) if match and int(match.group(1)) > 0 else None


def metadata_bits(file):
    media = file.get("mediaInfo") or {}
    tags_media = (file.get("audioTags") or {}).get("mediaInfo") or {}
    values = {b for data in (media, tags_media)
              for field in ("audioBits", "audioBitsPerSample", "bitsPerSample", "bitDepth")
              if (b := parse_bits(data.get(field))) is not None}
    # Treat missing or conflicting metadata as unknown.
    return values.pop() if len(values) == 1 else None


def probe_bits(file, report=None):
    """Read bit depth directly from the file with ffprobe."""
    path = file.get("path")
    if not path or not os.path.isfile(path):
        return None
    try:
        process = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=bits_per_raw_sample,bits_per_sample,codec_name,sample_rate,bit_rate",
             "-of", "json", "-i", path],
            capture_output=True, text=True, timeout=30, check=True,
        )
        streams = json.loads(process.stdout).get("streams", [])
        if report is not None:
            report.extend(streams)
        values = [parse_bits(s.get("bits_per_raw_sample"))
                  or parse_bits(s.get("bits_per_sample")) for s in streams]
        return values[0] if values and all(b == values[0] for b in values) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def audio_rate(value, unit):
    """Return kHz or kbps. Bare Lidarr rates may already be in kilo-units."""
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*([km]?)(?:hz|bps|bits?/s|b/s)?",
                         str(value).strip().lower())
    if not match:
        return None
    number = float(match[1].replace(",", "."))
    if not 0 < number < 1e10:
        return None
    if match[2] == "m":
        number *= 1000
    elif not match[2] and (number >= 1000 or re.search("[a-z]", str(value), re.I)):
        number /= 1000
    return round(number) if unit == "kbps" else number


def audio_details(file, bits, streams=None):
    if streams is None:
        sources = [file.get("mediaInfo") or {},
                   (file.get("audioTags") or {}).get("mediaInfo") or {}, file]
    else:
        sources = streams if len(streams) == 1 else []

    def field(*keys):
        return next((source[k] for source in sources for k in keys if source.get(k)), None)

    ext = os.path.splitext(file.get("path") or file.get("relativePath") or "")[1][1:].upper()
    codec = str(field("codec_name", "audioCodec", "codec") or "").strip().upper()
    if codec.startswith("PCM"):
        codec = "PCM"
    elif "ALAC" in codec or "APPLE LOSSLESS" in codec:
        codec = "ALAC"
    elif "AAC" in codec:
        codec = "AAC"
    elif codec in ("MPEG AUDIO LAYER 3", "MPEG-1 AUDIO LAYER 3"):
        codec = "MP3"
    if not codec or codec in ("UNKNOWN", "N/A", "MPEG AUDIO"):
        codec = ext or "Unknown format"
    if codec in ("OGG VORBIS", "OGG OPUS"):
        codec = codec.split()[-1]
    if codec.startswith("FLAC"):
        codec = "FLAC"
    fmt = f"{ext} ({codec})" if ext in ("WAV", "AIFF", "AIF", "M4A", "OGG") and ext != codec else codec
    rate = audio_rate(field("sample_rate", "audioSampleRate", "sampleRate", "audioSamplingRate"), "kHz")
    bitrate = None
    lossy = codec in ("MP3", "AAC", "OPUS", "VORBIS", "OGG VORBIS", "OGG OPUS",
                      "MP2", "AC3", "EAC3", "WMAV1", "WMAV2", "WMAPRO")
    if lossy:
        bitrate = audio_rate(field("bit_rate", "audioBitRate", "audioBitrate", "bitRate", "bitrate"), "kbps")
    parts = [fmt]
    if bits and not lossy:
        parts.append(f"{bits}-bit")
    if rate:
        parts.append(f"{rate:g} kHz")
    # A container alone (M4A, OGG, etc.) does not identify the codec.
    known = lossy or codec in ("FLAC", "ALAC", "PCM", "APE", "WAVPACK", "TAK", "TTA")
    return " / ".join(parts), bitrate, lossy, codec if known else None


def audio_summary(details):
    groups = defaultdict(list)
    for description, bitrate, _, _ in details.values():
        groups[description].append(bitrate)
    result = []
    for description, rates in sorted(groups.items()):
        if len(groups) > 1:
            description = f"{len(rates)} × {description}"
        if all(rates):
            low, high = min(rates), max(rates)
            description += f" / {low} kbps" if low == high else f" / {low}–{high} kbps"
        result.append(description)
    return ", ".join(result)


def scan_audio(file, direct, details):
    streams = [] if direct else None
    bits = probe_bits(file, streams) if direct else metadata_bits(file)
    details[file["id"]] = audio_details(file, bits, streams)
    # Decoder output depth does not describe the encoded lossy file.
    return None if details[file["id"]][2] else bits


def assess_album(api, album, direct=False, audio=None):
    aid = album["id"]
    query = "?" + urlencode({"albumId": aid})
    tracks = api("track" + query)
    files = api("trackfile" + query)
    if not isinstance(tracks, list) or not isinstance(files, list):
        raise ValueError("Unexpected track or file list from Lidarr.")
    if any(t.get("albumId", aid) != aid for t in tracks) or any(
            f.get("albumId", aid) != aid for f in files):
        raise ValueError("Lidarr returned tracks from other albums.")
    by_id = {f["id"]: f for f in files}
    if len(by_id) != len(files):
        raise ValueError("Duplicate track file IDs.")
    if audio is None:
        audio = {}
    bits_by_id = {fid: scan_audio(f, direct, audio) for fid, f in by_id.items()}
    missing = sum(t.get("hasFile") is not True or t.get("trackFileId") not in by_id
                  for t in tracks)
    # Account for tracks missing from the API response.
    stats = album.get("statistics") or {}
    expected = stats.get("totalTrackCount")
    if isinstance(expected, int) and expected > len(tracks):
        missing += expected - len(tracks)
    non24 = sum(bits is not None and bits != 24 for bits in bits_by_id.values())
    unknown = sum(bits is None for bits in bits_by_id.values())
    ok = bool(tracks and files) and not missing and not non24 and not unknown
    # Use the same evidence during the scan and immediately before removal.
    codecs = {codec for _, _, _, codec in audio.values() if codec}
    depths = set(bits_by_id.values()) - {None}
    has_lossy = any(lossy for _, _, lossy, _ in audio.values())
    mixed = len(codecs) > 1 or len(depths) > 1 or (has_lossy and bool(depths))
    manifest = tuple(sorted((fid, f.get("path"), f.get("size"), f.get("dateAdded"),
                             audio[fid][3], bits_by_id[fid]) for fid, f in by_id.items()))
    # A count discrepancy alone is insufficient evidence for removal.
    linked = {t.get("trackFileId") for t in tracks if t.get("hasFile") is True}
    incomplete = (bool(files) and linked == set(by_id)
                  and any(t.get("hasFile") is False and not t.get("trackFileId") for t in tracks)
                  and stats.get("trackFileCount", len(files)) == len(files))
    return ok, len(tracks), missing, non24, unknown, mixed, incomplete, manifest


def normalized(value):
    return re.sub(r"[\W_]+", " ", str(value or "").casefold()).strip()


def vinyl_medium(value):
    """Match explicit source or medium fields only."""
    value = normalized(value)
    return bool(re.fullmatch(
        r'(?:(?:7|10|12) (?:inch )?)?(?:vinyl(?: rip| lp| ep| single)?|vinylrip|lp|long playing record|gramophone record)',
        value
    ))


def vinyl_evidence(file, album, verify_files=False):
    """Use file evidence rather than guessing from a MusicBrainz release."""
    evidence = []
    tags = file.get("audioTags") or {}
    for location, data in (("Lidarr", file), ("Lidarr audioTags", tags)):
        for key, value in data.items():
            if normalized(key).replace(" ", "") in {"source", "media", "medium", "mediatype", "sourcemedia", "originalmedia"} and vinyl_medium(value):
                evidence.append(f"{location}.{key}={value}")
    # The original release name may retain the source after renaming.
    # Only search after the album title to avoid matching
    # artist or album names that contain 'Vinyl'.
    # Check Lidarr custom formats for explicit vinyl matches.
    # Exclude negative names such as "No Vinyl".
    for custom in file.get("customFormats") or []:
        if isinstance(custom, dict) and normalized(custom.get("name")) in {
                "vinyl", "vinyl rip", "vinylrip"}:
            evidence.append(f"Lidarr custom format={custom['name']}")
    scene = normalized(file.get("sceneName"))
    title = normalized(album.get("title"))
    if title:
        matches = list(re.finditer(r"(?<!\w)" + re.escape(title) + r"(?!\w)", scene))
        if matches:
            suffix = scene[matches[-1].end():].strip()
            source = re.search(r"\b(?:vinyl\s*rip|vinyl)\b", suffix)
            if source and not re.search(r"\b(?:non vinyl|no vinyl|not vinyl|vinyl style|vinyl sound|vinyl effect)\b", suffix):
                evidence.append(f"sceneName={file['sceneName']}")
    if verify_files and not evidence:
        path = file.get("path")
        if path and os.path.isfile(path):
            try:
                process = subprocess.run(
                    ["ffprobe", "-v", "error", "-select_streams", "a",
                     "-show_entries", "format_tags:stream_tags", "-of", "json", "-i", path],
                    capture_output=True, text=True, timeout=30, check=True,
                )
                info = json.loads(process.stdout)
                for obj in [info.get("format") or {}, *info.get("streams", [])]:
                    for key, value in (obj.get("tags") or {}).items():
                        if normalized(key).replace(" ", "") in {"source", "media", "medium", "mediatype", "sourcemedia", "originalmedia"} and vinyl_medium(value):
                            evidence.append(f"file tag {key}={value}")
            except (OSError, ValueError, subprocess.SubprocessError):
                # Unreadable tags provide no evidence of vinyl.
                pass
    return tuple(sorted(set(evidence)))


def assess_vinyl(api, album, verify_files, details=None):
    """Require positive vinyl evidence and a complete file list."""
    aid = album["id"]
    files = api("trackfile?" + urlencode({"albumId": aid}))
    if not isinstance(files, list) or any(f.get("albumId", aid) != aid for f in files):
        raise ValueError("Unexpected file list during vinyl scan.")
    if len({f["id"] for f in files}) != len(files):
        raise ValueError("Duplicate file IDs during vinyl scan.")
    manifest = tuple(sorted(
        (f["id"], f.get("path"), f.get("size"), f.get("dateAdded"),
         vinyl_evidence(f, album, verify_files)) for f in files
    ))
    matched = any(row[4] for row in manifest)
    if matched:
        expected = (album.get("statistics") or {}).get("trackFileCount")
        if isinstance(expected, int) and expected != len(manifest):
            raise ValueError("Vinyl detected, but file counts differ.")
        if any(not row[1] for row in manifest):
            raise ValueError("Vinyl detected, but some file paths are missing.")
    if details is not None:
        for file in files:
            scan_audio(file, verify_files, details)
    return manifest if matched else ()


def deletion_config(api):
    config = api("config/mediamanagement")
    recycle = config.get("recycleBin")
    if not isinstance(recycle, str) or not recycle.strip():
        raise ValueError("No recycle bin configured in Lidarr. Check Settings > Media Management > Recycle Bin.")

    # Use the server's path syntax. Lidarr's filesystem/type endpoint also
    # returns "folder" for nonexistent paths, so verify the parent listing.
    paths = posixpath if recycle.startswith("/") else ntpath
    folder = paths.normpath(recycle)
    parent = paths.dirname(folder)
    if not paths.isabs(folder) or parent == folder:
        raise ValueError(f"Expected an absolute recycle bin folder path in Lidarr, got {recycle!r}.")
    query = urlencode({"path": paths.join(parent, "")})
    try:
        listing = api("filesystem?" + query)
    except URLError as exc:
        raise ValueError(f"Could not check the recycle bin via Lidarr: {recycle!r} ({exc}).") from exc
    entries = listing.get("directories") if isinstance(listing, dict) else None
    if not isinstance(entries, list) or not any(
        isinstance(entry, dict) and isinstance(entry.get("path"), str)
        and paths.normcase(paths.normpath(entry["path"])) == paths.normcase(folder)
        for entry in entries
    ):
        raise ValueError(f"Lidarr did not list the configured recycle bin {recycle!r}. "
                         f"Check the server path, mount and permissions for {parent!r}. No files removed for this album.")
    if config.get("autoUnmonitorPreviouslyDownloadedTracks") is not False:
        raise ValueError("Disable 'Unmonitor Deleted Tracks' before removing album files.")
    return recycle


def label(album):
    artist = (album.get("artist") or {}).get("artistName") or "Artist #" + str(album.get("artistId", "?"))
    return f"{artist} - {album.get('title') or 'Album #' + str(album['id'])}"


def eligible_file(file):
    media = file.get("mediaInfo") or {}
    hdr_type = str(media.get("videoDynamicRangeType") or "").upper()
    dynamic_range = str(media.get("videoDynamicRange") or "").upper()
    # Require explicit HDR, HLG or PQ. Dolby Vision alone does not qualify.
    hdr = bool(re.search(r"HDR(?:10(?:PLUS|\+)?)?|\bHLG\b|\bPQ\b", hdr_type))
    if not hdr_type.strip():
        hdr = dynamic_range.strip() == "HDR"
    audio = str(media.get("audioCodec") or "")
    atmos = bool(re.search(r"\bATMOS\b", audio, re.I))
    return hdr and atmos


def assess_series(api, series, require_quality=True):
    episodes = api("episode?" + urlencode({"seriesId": series["id"]}))
    files = api("episodefile?" + urlencode({"seriesId": series["id"]}))
    if not isinstance(episodes, list) or not isinstance(files, list):
        raise ValueError("Unexpected response from Sonarr.")
    by_id = {f["id"]: f for f in files}
    by_season = defaultdict(list)
    for episode in episodes:
        by_season[episode["seasonNumber"]].append(episode)

    result = []
    known_seasons = {s["seasonNumber"] for s in series["seasons"]}
    for number in sorted(known_seasons | set(by_season)):
        if number == 0:
            continue
        eps = by_season[number]

        missing = 0
        bad_ids = set()
        for ep in eps:
            file = by_id.get(ep.get("episodeFileId"))
            if ep.get("hasFile") is not True or file is None:
                missing += 1
            elif require_quality and not eligible_file(file):
                bad_ids.add(file["id"])
        # Check additional files registered for this season.
        for file in files:
            if require_quality and file.get("seasonNumber") == number and not eligible_file(file):
                bad_ids.add(file["id"])
        ok = bool(eps) and not missing and not bad_ids
        result.append((number, ok, len(eps), missing, len(bad_ids)))
    return result


def is_ended(series):
    return str(series.get("status", "")).lower() == "ended"


def complete_series(series, rows):
    # Include unmonitored seasons. Require at least one regular season.
    # Empty or missing regular seasons prevent a match.
    known = {s["seasonNumber"] for s in series["seasons"]}
    return (
        is_ended(series)

        and any(n > 0 for n, *_ in rows)
        and all(ok and n in known for n, ok, *_ in rows)
    )


def monitored_seasons(series):
    return {s["seasonNumber"] for s in series["seasons"] if s.get("monitored") is True}



def print_report(title, values):
    print("\n" + "-" * 42)
    print(title)
    print("-" * 42)
    for name, value in values.items():
        print(f"{name:<30}{value:>12}")
    print("-" * 42)


def scan_report(started, values, errors):
    minutes, seconds = divmod(int(monotonic() - started), 60)
    hours, minutes = divmod(minutes, 60)
    values["Scan errors"] = errors
    values["Scan duration"] = f"{hours:02}:{minutes:02}:{seconds:02}"
    print_report("SCAN SUMMARY", values)



def run_lidarr(api, args):
    mixed_check = args.verify_mixed
    vinyl_check = args.verify_vinyl
    incomplete_check = args.verify_incomplete
    bit_check = args.verify_24bit or not (mixed_check or vinyl_check or incomplete_check)
    audio_check = bit_check or mixed_check or incomplete_check
    started = monotonic()
    results = dict.fromkeys(("24-BIT", "NOT 24-BIT", "MIXED", "LOSSY",
                             "INCOMPLETE", "UNKNOWN", "NO AUDIO"), 0)
    found_vinyl = 0
    has_action = args.remove or args.unmonitor
    print("Read-only scan." if not has_action else
          "Apply changes automatically after scanning." if args.yes else "Confirm changes after scanning.")
    albums = api("album")
    if not isinstance(albums, list):
        raise ValueError("Unexpected album list from Lidarr.")
    monitored = [a for a in albums if a.get("monitored") is True]
    print(f"{len(albums)} albums found, {len(monitored)} monitored.")
    print("Source: " + ("files via ffprobe" if args.ffprobe else "Lidarr MediaInfo") + "\n")
    plan = {}
    incomplete_plan = {}
    mixed_plan = {}
    vinyl_plan = {}
    vinyl_found = set()
    errors = 0
    selected = sorted(albums, key=lambda a: label(a).casefold())
    monitored_24 = 0
    for index, album in enumerate(selected, 1):
        active = album.get("monitored") is True
        # The apply step checks the artist again; skip known unmonitored artists here.
        artist_off = (album.get("artist") or {}).get("monitored") is False
        name = label(album)
        # Albums without files cannot be complete.
        if not vinyl_check and (album.get("statistics") or {}).get("trackFileCount") == 0:
            results["NO AUDIO"] += 1
            print(f"NO AUDIO    {name} | no files registered", flush=True)
            continue
        try:
            if vinyl_check:
                progress = f"[{index}/{len(selected)}]"
                interactive = sys.stdout.isatty()
                if interactive:
                    print(f"{progress} Checking vinyl...", end="", flush=True)
                vinyl_audio = {}
                try:
                    vinyl_manifest = assess_vinyl(api, album, args.ffprobe, vinyl_audio)
                finally:
                    if interactive:
                        print("\r" + " " * (len(progress) + 18) + "\r", end="", flush=True)
                if not vinyl_audio:
                    print(f"NO AUDIO    {name} | no files registered | {progress}", flush=True)
                    if audio_check:
                        results["NO AUDIO"] += 1
                    continue
                total = len(vinyl_audio)
                unit = "file" if total == 1 else "files"
                result = "VINYL" if vinyl_manifest else "NO VINYL"
                line = f"{result:11} {name} | {audio_summary(vinyl_audio)} | {total} {unit}"
                if vinyl_manifest:
                    found_vinyl += 1
                    evidence = sorted({reason for row in vinyl_manifest for reason in row[4]})
                    line += " | " + "; ".join(evidence)
                    if args.remove:
                        vinyl_found.add(album["id"])
                        if artist_off:
                            line += " | NOT REMOVED: artist unmonitored"
                        else:
                            vinyl_plan[album["id"]] = (name, vinyl_manifest)
                            line += " | REMOVE ALL FILES"
                print(f"{line} | {progress}", flush=True)
                if album["id"] in vinyl_plan:
                    for _, path, *_ in vinyl_manifest:
                        print(f"  {path}", flush=True)
            if not audio_check:
                continue
            if (album.get("statistics") or {}).get("trackFileCount") == 0:
                results["NO AUDIO"] += 1
                print(f"NO AUDIO    {name} | no files registered", flush=True)
                continue
            audio = {}
            ok, count, missing, non24, unknown, mixed, incomplete, manifest = assess_album(
                api, album, args.ffprobe, audio)
        except API_ERRORS as exc:
            print(f"ERROR: {name}: {exc}")
            errors += 1
            continue
        depths = [row[-1] for row in manifest]
        vinyl_removal = album["id"] in vinyl_found
        can_change = active and not vinyl_removal
        if ok:
            results["24-BIT"] += 1
            monitored_24 += int(active)
        if ok and (not mixed or not mixed_check):
            action = " | Monitored" if active else " | Unmonitored"
            if can_change and bit_check and args.unmonitor:
                plan[album["id"]] = (name, manifest)
                action = " | UNMONITOR planned"
            print(f"24-BIT      {name} | {audio_summary(audio)} | {count} tracks, complete{action}", flush=True)
            continue

        details = [audio_summary(audio)] if audio else ["no audio files"]
        lossy_count = sum(lossy for _, _, lossy, _ in audio.values())
        unknown_depth = unknown - lossy_count
        if unknown_depth:
            details.append(f"{unknown_depth} with unknown bit depth")
        if missing:
            details.append(f"{missing} missing tracks")
        if not count:
            details.append("no tracks registered")
        if not active:
            details.append("Unmonitored")
        clear_incomplete = incomplete_check and incomplete
        clear_mixed = mixed_check and mixed
        if can_change and (clear_incomplete or clear_mixed) and args.remove:
            if artist_off:
                details.append("NOT REMOVED: artist unmonitored")
            elif all(row[1] for row in manifest):
                selected_plan = incomplete_plan if clear_incomplete else mixed_plan
                selected_plan[album["id"]] = (name, manifest)
                details.append("REMOVE ALL FILES")
            else:
                details.append("NOT REMOVED: missing file path")
        elif can_change and ok and bit_check and args.unmonitor:
            plan[album["id"]] = (name, manifest)
            details.append("UNMONITOR planned")
        if clear_incomplete:
            status = "INCOMPLETE"
            if mixed:
                details.append("MIXED")
                results["MIXED"] += 1
        elif incomplete_check and not manifest:
            status = "NO AUDIO"
        elif mixed:
            status = "MIXED"
        elif not count or missing or not manifest:
            status = "INCOMPLETE"
        elif lossy_count == len(manifest):
            status = "LOSSY"
            unit = "file" if lossy_count == 1 else "files"
            details[0] += f" | {lossy_count} {unit}"
        elif unknown_depth or 24 in depths:
            status = "UNKNOWN"
        else:
            status = "NOT 24-BIT"
        results[status] += 1
        print(f"{status:11} {name} | {', '.join(details)}", flush=True)
        if clear_mixed or clear_incomplete:
            for fid, path, *_ in manifest:
                print(f"  {audio[fid][0]} | {path}")

    summary = {
        "Total albums": len(albums),
        "Monitored": len(monitored),
        "Unmonitored": len(albums) - len(monitored),
        "Albums scanned": len(selected),
    }
    if audio_check:
        summary["Audio results"] = len(selected) - errors
        summary.update(results)
        summary["24-BIT monitored"] = monitored_24
        summary["24-BIT unmonitored"] = results["24-BIT"] - monitored_24
    if vinyl_check:
        summary["VINYL (separate check)"] = found_vinyl
    scan_report(started, summary, errors)
    if not has_action:
        print("No changes made.")
        return int(bool(errors))
    if errors:
        print("Stopped due to scan errors. No changes made.")
        return 1
    removals = {"VINYL": vinyl_plan, "INCOMPLETE": incomplete_plan, "MIXED": mixed_plan}
    has_removals = any(removals.values())
    if not plan and not has_removals:
        print("No changes needed.")
        return 0
    print_report("PLANNED CHANGES", {
        "Albums to unmonitor": len(plan),
        "Incomplete albums to clear": len(incomplete_plan),
        "Mixed albums to clear": len(mixed_plan),
        "Vinyl albums to clear": len(vinyl_plan),
        "Files to remove": sum(len(files) for group in removals.values()
                               for _, files in group.values()),
    })
    if has_removals:
        recycle = deletion_config(api)
        print(f"Lidarr recycle bin: {recycle}")
        print("WARNING: All files in the albums marked REMOVE ALL FILES will be removed, "
              "including 24-bit tracks. Album monitoring will be enabled.")
    if plan and not args.yes and input("Type YES to stop monitoring the listed 24-bit albums: ").strip() != "YES":
        print("Cancelled. No changes made.")
        return 0
    if has_removals and not args.yes and input("Type REMOVE to confirm removal of all files from the albums marked REMOVE ALL FILES: ").strip() != "REMOVE":
        print("Cancelled. No changes made.")
        return 0

    if args.yes:
        print("Automatic confirmation enabled (--yes).")

    changed = 0
    cleared = []

    def confirmed_changes():
        print_report("CONFIRMED CHANGES", {
            "Albums unmonitored": changed,
            "Incomplete albums cleared": sum(kind == "INCOMPLETE" for kind, _, _ in cleared),
            "Mixed albums cleared": sum(kind == "MIXED" for kind, _, _ in cleared),
            "Vinyl albums cleared": sum(kind == "VINYL" for kind, _, _ in cleared),
            "Files removed": sum(total for _, _, total in cleared),
        })
        if cleared:
            print("FILES REMOVED BY ALBUM")
            for kind, album_name, total in cleared:
                unit = "file" if total == 1 else "files"
                print(f"{kind:11} {album_name} | {total} {unit}")

    in_progress = None
    try:
        for aid, (name, planned_manifest) in plan.items():
            in_progress = name
            try:
                current = api(f"album/{aid}")
                ok, *_, manifest = assess_album(api, current, args.ffprobe)
                if current.get("monitored") is not True or not ok or manifest != planned_manifest:
                    print(f"UNCHANGED: {name} (status or files changed)")
                    continue
                if args.remove and vinyl_check and assess_vinyl(api, current, args.ffprobe):
                    print(f"UNCHANGED: {name} (vinyl detected since scan)")
                    continue
                # Use the monitoring endpoint to preserve other album and artist settings.
                api("album/monitor", "PUT", {"albumIds": [aid], "monitored": False})
                verified = api(f"album/{aid}")
                if verified.get("monitored") is not False:
                    raise ValueError("Could not verify monitoring status after saving.")
                changed += 1
                print(f"UPDATED: {name}")
            except API_ERRORS as exc:
                print(f"ERROR in {name}: {exc}\nStopped. Check the album in Lidarr.", file=sys.stderr)
                confirmed_changes()
                return 1

        deletion_plan = [(aid, name, manifest, kind) for kind, group in removals.items()
                         for aid, (name, manifest) in group.items()]
        for aid, name, planned_manifest, kind in deletion_plan:
            in_progress = name
            is_vinyl = kind == "VINYL"
            try:
                # Check settings, album details and the full file list again
                # before removing any files.
                current = api(f"album/{aid}")
                if not is_vinyl and current.get("monitored") is not True:
                    print(f"NOT REMOVED: {name} (album no longer monitored)")
                    continue
                current_artist = api(f"artist/{current['artistId']}")
                if current_artist.get("monitored") is not True:
                    print(f"NOT REMOVED: {name} (artist is unmonitored)")
                    continue
                if is_vinyl:
                    manifest = assess_vinyl(api, current, args.ffprobe)
                    eligible = bool(manifest)
                else:
                    _, _, _, _, _, mixed, incomplete, manifest = assess_album(api, current, args.ffprobe)
                    eligible = incomplete if kind == "INCOMPLETE" else mixed
                if not eligible or manifest != planned_manifest:
                    print(f"NOT REMOVED: {name} (files changed)")
                    continue
                if deletion_config(api) != recycle:
                    raise ValueError("The recycle bin changed after confirmation.")
                ids = [row[0] for row in manifest]
                api("trackfile/bulk", "DELETE", {"trackFileIds": ids})
                remaining = api("trackfile?" + urlencode({"albumId": aid}))
                if not isinstance(remaining, list) or remaining:
                    raise ValueError("Could not confirm removal of all files. Check the album and recycle bin.")
                cleared.append((kind, name, len(ids)))
                # Restore album monitoring if needed.
                verified = api(f"album/{aid}")
                if verified.get("monitored") is not True:
                    api("album/monitor", "PUT", {"albumIds": [aid], "monitored": True})
                    if api(f"album/{aid}").get("monitored") is not True:
                        raise ValueError("Could not verify monitoring status after removal.")
                print(f"REMOVED: {name} | {len(ids)} files, album monitoring enabled")
            except API_ERRORS as exc:
                print(f"ERROR in {name}: {exc}\nStopped. Check the album in Lidarr and the recycle bin.", file=sys.stderr)
                confirmed_changes()
                return 1
    except KeyboardInterrupt:
        print(f"\nInterrupted at or after {in_progress}. Check this album in Lidarr"
              " (files, monitoring and recycle bin).", file=sys.stderr)
        confirmed_changes()
        return 130
    confirmed_changes()
    return 0


def series_year(series):
    year = str(series.get("year", ""))
    if re.fullmatch(r"[1-9][0-9]{3}", year):
        return int(year)
    first = str(series.get("firstAired") or "")
    if re.match(r"[1-9][0-9]{3}-", first):
        return int(first[:4])
    return None


def fully_downloaded(api, series):
    rows = assess_series(api, series, require_quality=False)
    if not complete_series(series, rows):
        return False
    totals = {number: count for number, _, count, _, _ in rows}
    for season in series["seasons"]:
        number = season["seasonNumber"]
        expected = (season.get("statistics") or {}).get("totalEpisodeCount")
        if number > 0 and expected and totals.get(number) != expected:
            return False
    return True


def earlier_series_targets(series, cutoff):
    year = series_year(series)
    if not is_ended(series) or year is None or year >= cutoff or series.get("monitored") is not True:
        return set(), False
    return {n for n in monitored_seasons(series) if n > 0}, is_ended(series)


def monitor_targets(api, series):
    regular = {s["seasonNumber"]: s for s in series["seasons"] if s["seasonNumber"] > 0}
    inactive = {n for n, season in regular.items() if season.get("monitored") is False}
    enable_series = series.get("monitored") is False
    if not inactive and not enable_series:
        return set(), False, set()
    rows = assess_series(api, series)
    matched = {n for n, ok, *_ in rows if ok}
    complete = bool(rows) and all(ok for _, ok, *_ in rows)
    return inactive - matched, enable_series and not complete, matched


def scan_before(api, args, series_list, started):
    cutoff = args.verify_before
    plan = {}
    matches = unknown = seasons = ended = incomplete = errors = 0
    newer = enable_series = enable_seasons = newer_errors = 0
    print(f"Ended series started before {cutoff}. All regular episodes must have files. "
          "Newer series: keep complete HDR + Atmos seasons unchanged. Specials excluded.")
    for series in series_list:
        title = series.get("title") or str(series["id"])
        year = series_year(series)
        if year is None:
            unknown += 1
            print(f"SKIP        {title} | unknown start year")
            continue
        if year >= cutoff:
            newer += 1
            try:
                target, whole, matched = monitor_targets(api, series)
            except API_ERRORS as exc:
                newer_errors += 1
                print(f"ERROR: {title}: {exc}")
                continue
            if matched:
                numbers = ", ".join(f"S{n:02d}" for n in sorted(matched))
                print(f"UNCHANGED   {title} ({year}) | HDR + Atmos: {numbers}", flush=True)
            enable_series += int(whole)
            enable_seasons += len(target)
            if target or whole:
                numbers = ", ".join(f"S{n:02d}" for n in sorted(target)) or "none"
                label = "MONITOR" if args.monitor else "PREVIEW"
                print(f"{label:11} {title} ({year}) | seasons to enable: {numbers} | "
                      + ("enable series" if whole else "series already monitored"))
                if args.monitor:
                    plan[series["id"]] = (title, target, whole, True)
            continue
        matches += 1
        if not is_ended(series):
            print(f"SKIP        {title} ({year}) | series not marked Ended, all seasons unchanged")
            continue
        ended += 1
        try:
            if not fully_downloaded(api, series):
                incomplete += 1
                print(f"SKIP        {title} ({year}) | incomplete or no files, all seasons unchanged", flush=True)
                continue
        except API_ERRORS as exc:
            errors += 1
            print(f"ERROR: {title}: {exc}")
            continue
        target, whole = earlier_series_targets(series, cutoff)
        seasons += len(target)
        numbers = ", ".join(f"S{n:02d}" for n in sorted(target)) or "none"
        status = "already unmonitored" if series.get("monitored") is not True else (
            "unmonitor series (ended)" if whole else "keep series monitored")
        print(f"MATCH       {title} ({year}) | seasons to unmonitor: {numbers} | {status}", flush=True)
        if args.unmonitor and (target or whole):
            plan[series["id"]] = (title, target, whole, False)
    scan_report(started, {
        "Total series": len(series_list),
        f"Started before {cutoff}": matches,
        "Complete ended series": ended - incomplete - errors,
        "Incomplete or empty": incomplete,
        "Not marked Ended (skipped)": matches - ended,
        "Unknown start year": unknown,
        "Eligible seasons to disable": seasons,
        f"Started in {cutoff} or later": newer,
        "Eligible series to enable": enable_series,
        "Eligible seasons to enable": enable_seasons,
    }, errors + newer_errors)
    return apply_sonarr_plan(api, args, plan, errors + newer_errors)


def run_sonarr(api, args):

    started = monotonic()
    season_count = found_seasons = found_ended = incomplete_ended = 0
    has_action = args.unmonitor or args.monitor
    print("Read-only scan." if not has_action else
          "Apply changes automatically after scanning." if args.yes else "Confirm changes after scanning.")
    all_series = api("series")
    if not isinstance(all_series, list):
        raise ValueError("Unexpected series list from Sonarr.")

    if args.verify_before is not None:
        return scan_before(api, args, all_series, started)
    plan = {}
    errors = 0
    print(f"{len(all_series)} series to check.\n")
    for series in sorted(all_series, key=lambda s: (s.get("sortTitle") or s.get("title") or "").lower()):
        title = series.get("title", str(series["id"]))
        try:
            rows = assess_series(api, series)
            monitored = monitored_seasons(series)
        except API_ERRORS as exc:
            print(f"ERROR: {title}: {exc}")
            errors += 1
            continue
        season_count += len(rows)
        target = set()
        active = series.get("monitored") is True
        print(f"{title} | series " + ("Monitored" if active else "Unmonitored"))
        for season, ok, total, missing, bad in rows:
            status = "Monitored" if season in monitored else "Unmonitored"
            if ok:
                found_seasons += 1
                if args.unmonitor and active and season in monitored:
                    target.add(season)
                label = "UNMONITOR" if season in target else "MATCH"
                print(f"{label:11} {title} | S{season:02d} | {status} | {total} episodes")
            else:
                print(f"NO MATCH    {title} | S{season:02d} | {status} | {total} episodes, "
                      f"{missing} missing, {bad} files without confirmed HDR + Atmos")
        eligible = complete_series(series, rows)
        whole = eligible and args.unmonitor and active
        if eligible:
            found_ended += 1
            label = "UNMONITOR" if whole else "MATCH"
            print(f"{label:11} {title} | complete ended series with HDR + Atmos")
        elif is_ended(series):
            incomplete_ended += 1
            print(f"KEEP SERIES {title} | One or more seasons failed the check")
        if target or whole:
            plan[series["id"]] = (title, target, whole, False)

    monitored_count = sum(s.get("monitored") is True for s in all_series)
    scan_report(started, {
        "Total series": len(all_series),
        "Monitored": monitored_count,
        "Unmonitored": len(all_series) - monitored_count,
        "Seasons scanned": season_count,
        "HDR + Atmos": found_seasons,
        "No match": season_count - found_seasons,
        "Complete ended series": found_ended,
        "Incomplete ended series": incomplete_ended,
    }, errors)
    return apply_sonarr_plan(api, args, plan, errors)


def apply_sonarr_plan(api, args, plan, errors):
    if not (args.unmonitor or args.monitor):
        print("No changes made.")
        return 0 if not errors else 1
    if errors:
        print("Stopped due to scan errors. No changes made.")
        return 1
    if not plan:
        print("No changes needed.")
        return 0
    totals = {}
    confirmed = {}
    for enable, action in ((False, "unmonitor"), (True, "monitor")):
        if not getattr(args, action):
            continue
        selected = [item for item in plan.values() if item[3] == enable]
        totals[f"Seasons to {action}"] = sum(len(item[1]) for item in selected)
        totals[f"Series to {action}"] = sum(item[2] for item in selected)
        confirmed[f"Seasons {action}ed"] = 0
        confirmed[f"Series {action}ed"] = 0
    print_report("PLANNED CHANGES", totals)
    if args.yes:
        print("Automatic confirmation enabled (--yes).")
    elif input("Type YES to apply the planned monitoring changes: ").strip() != "YES":
        print("Cancelled. No changes made.")
        return 0

    in_progress = None
    try:
        for series_id, (title, planned, planned_whole, enable) in plan.items():
            in_progress = title
            # Refresh the series before making changes.
            try:
                current = api(f"series/{series_id}")
                original_status = current.get("monitored")
                if enable:
                    year = series_year(current)
                    now_eligible, whole, _ = monitor_targets(api, current)
                    if (year is None or year < args.verify_before or whole != planned_whole
                            or now_eligible - planned):
                        print(f"UNCHANGED: {title} year, quality or monitoring settings changed.")
                        continue
                elif original_status is not True:
                    print(f"UNCHANGED: {title} is no longer monitored.")
                    continue
                elif args.verify_before is not None:
                    now_eligible, still_ended = earlier_series_targets(current, args.verify_before)
                    if not still_ended or now_eligible - planned or not fully_downloaded(api, current):
                        print(f"UNCHANGED: {title} no longer qualifies or the season list changed.")
                        continue
                    whole = planned_whole
                else:
                    rows = assess_series(api, current)
                    now_eligible = {n for n, ok, *_ in rows if ok} & monitored_seasons(current)
                    whole = planned_whole and complete_series(current, rows)
                target = planned & now_eligible
                for number in sorted(planned - target):
                    print(f"UNCHANGED: {title} S{number:02d} (status or files changed)")
                if planned_whole and not whole:
                    print(f"KEEP SERIES: {title} (status or files changed)")
                if not target and not whole:
                    continue
                original_flags = {s["seasonNumber"]: s["monitored"] for s in current["seasons"]}
                for season in current["seasons"]:
                    if season["seasonNumber"] in target:
                        season["monitored"] = enable
                if whole:
                    current["monitored"] = enable
                api(f"series/{series_id}", "PUT", current)
                verified = api(f"series/{series_id}")
                flags = {s["seasonNumber"]: s["monitored"] for s in verified["seasons"]}
                expected = {n: (enable if n in target else flag) for n, flag in original_flags.items()}
                expected_status = enable if whole else original_status
                if verified.get("monitored") != expected_status or any(flags.get(n) != v for n, v in expected.items()):
                    raise ValueError("Saved settings differ from the plan. Check the series in Sonarr.")
                action = "monitored" if enable else "unmonitored"
                confirmed[f"Seasons {action}"] += len(target)
                confirmed[f"Series {action}"] += int(whole)
                if target:
                    print(f"UPDATED: {title}: " + ", ".join(f"S{n:02d}" for n in sorted(target)))
                if whole:
                    print(f"UPDATED: {title} | series {action}")
            except API_ERRORS as exc:
                print(f"ERROR in {title}: {exc}\nStopped. Check this series in Sonarr.", file=sys.stderr)
                print_report("CONFIRMED CHANGES", confirmed)
                return 1
    except KeyboardInterrupt:
        print(f"\nInterrupted at or after {in_progress}. Check this series in Sonarr.", file=sys.stderr)
        print_report("CONFIRMED CHANGES", confirmed)
        return 130
    print_report("CONFIRMED CHANGES", confirmed)
    return 0


def flag(group, option, description, *aliases):
    group.add_argument(option, *aliases, action="store_true", help=description)


def options(parser, name):
    checks = parser.add_argument_group("Checks")
    actions = parser.add_argument_group("Actions")
    settings = parser.add_argument_group("Settings")
    if name == "lidarr":
        flag(checks, "--verify-24bit", "Check all albums for complete 24-bit audio, including unmonitored albums (default). Read-only: add --unmonitor to stop monitoring them.")
        flag(checks, "--verify-incomplete", "Find partially downloaded albums. With --remove, clear monitored albums with confirmed missing tracks.")
        flag(checks, "--verify-mixed", "Check all albums for different codecs, different bit depths, or both lossy files and files with a known bit depth.")
        flag(checks, "--verify-vinyl", "Find vinyl sources, including unmonitored albums.")
        flag(actions, "--unmonitor", "Stop monitoring complete 24-bit albums. Requires --verify-24bit.")
        flag(actions, "--remove", "Remove all files from selected incomplete, mixed or vinyl albums. Removal takes priority over --unmonitor.")
        flag(settings, "--ffprobe", "Read files directly with ffprobe.", "--verify-files")
        parser.epilog = "Example: %(prog)s --verify-mixed --remove. Removal requires a Lidarr recycle bin. Removal applies to all selected removal checks."
    else:
        flag(actions, "--monitor", "With --verify-before YEAR, enable series starting in YEAR or later unless all regular seasons have HDR and Atmos. Skip matching seasons.")
        mode = checks.add_mutually_exclusive_group()
        mode.add_argument("--verify-before", type=int, metavar="YEAR",
                          help="Preview monitoring changes by series start year. For older series, require Ended status. Require files for every regular episode. Ignore HDR and Atmos.")
        flag(mode, "--verify-hdr-atmos", "Check monitored and unmonitored seasons for HDR and Atmos (default). Skip season 0.")
        flag(actions, "--unmonitor", "Stop monitoring selected seasons and qualifying ended series.")
    port = 8686 if name == "lidarr" else 8989
    settings.add_argument("--url", f"--{name}-url", default=f"http://localhost:{port}",
                          help="Server address (default %(default)s).")
    execution = parser.add_argument_group("Execution")

    flag(execution, "--yes", "Skip all confirmations, including file removal." if name == "lidarr"
         else "Skip all confirmations.", "-y")


def connect(service, base, version, parser):
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        parser.error(f"Enter a valid {service} URL without credentials.")
    key = os.environ.get(service.upper() + "_API_KEY") or getpass(f"{service} API key (hidden): ").strip()
    if not key:
        parser.error("No API key provided.")

    opener = build_opener(NoRedirect)

    def api(endpoint, method="GET", body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(base + f"/api/{version}/" + endpoint, data=data, method=method,
                      headers={"X-Api-Key": key, "Content-Type": "application/json",
                               "Accept": "application/json"})
        with opener.open(req, timeout=60) as response:
            raw = response.read()
        return json.loads(raw) if raw else None

    return api


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="service", required=True)
    for name in ("lidarr", "sonarr"):
        sub = commands.add_parser(name, allow_abbrev=False, help=f"Check {name}",
            description="Checks are read-only by default. Actions require confirmation unless you use --yes.")
        options(sub, name)
    args = parser.parse_args()
    if args.service == "sonarr" and args.monitor and args.verify_before is None:
        parser.error("--monitor requires --verify-before YEAR.")
    if args.service == "sonarr" and args.verify_before is not None and not 1000 <= args.verify_before <= 9999:
        parser.error("--verify-before requires a four-digit year.")
    if args.unmonitor:
        if args.service == "lidarr" and not args.verify_24bit:
            parser.error("--unmonitor requires --verify-24bit.")
        if args.service == "sonarr" and not args.verify_hdr_atmos and args.verify_before is None:
            parser.error("--unmonitor requires --verify-hdr-atmos or --verify-before YEAR.")
    if args.service == "lidarr":
        if args.remove and not (args.verify_incomplete or args.verify_mixed or args.verify_vinyl):
            parser.error("--remove requires --verify-incomplete, --verify-mixed or --verify-vinyl.")
        if args.ffprobe and not shutil.which("ffprobe"):
            parser.error("--ffprobe requires ffprobe (part of FFmpeg).")
        service, url, version, run = "Lidarr", args.url, "v1", run_lidarr
    else:
        service, url, version, run = "Sonarr", args.url, "v3", run_sonarr
    print(f"\n=== {service} ===")
    try:
        return run(connect(service, url.rstrip("/"), version, parser), args)
    except HTTPError as exc:
        # Python before 3.11 reports a 308 redirect as an HTTP error.
        hint = ("Redirect refused. Set --url to the final server address." if 300 <= exc.code < 400
                else "Check the URL and API key.")
        print(f"{service} API error HTTP {exc.code}. {hint}", file=sys.stderr)
        return 1
    except API_ERRORS as exc:
        print(f"{service} error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        sys.exit(130)
    except EOFError:
        sys.exit("\nAborted.")
