#!/usr/bin/env python3
"""Check Lidarr for 24-bit audio and Sonarr for HDR and Dolby Atmos. Read-only by default."""
from collections import defaultdict
import argparse
from getpass import getpass
import json
import os
import re
import shutil
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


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


def probe_bits(file):
    """Read bit depth directly from the file with ffprobe."""
    path = file.get("path")
    if not path or not os.path.isfile(path):
        return None
    try:
        process = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=bits_per_raw_sample,bits_per_sample",
             "-of", "json", "-i", path],
            capture_output=True, text=True, timeout=30, check=True,
        )
        streams = json.loads(process.stdout).get("streams", [])
        values = [parse_bits(s.get("bits_per_raw_sample"))
                  or parse_bits(s.get("bits_per_sample")) for s in streams]
        return values[0] if values and all(b == values[0] for b in values) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def assess_album(api, album, get_bits=metadata_bits):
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
    bits_by_id = {fid: get_bits(f) for fid, f in by_id.items()}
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
    # Mixed albums must contain 24-bit audio and another known bit depth.
    # Never remove mixed albums with unknown bit depths.
    mixed = 24 in bits_by_id.values() and non24 > 0 and unknown == 0
    manifest = tuple(sorted((fid, f.get("path"), f.get("size"), f.get("dateAdded"),
                             bits_by_id[fid]) for fid, f in by_id.items()))
    if any(not entry[1] for entry in manifest):
        mixed = False
    return ok, len(tracks), missing, non24, unknown, mixed, manifest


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
                            evidence.append(f"bestandstag {key}={value}")
            except (OSError, ValueError, subprocess.SubprocessError):
                # Unreadable tags provide no evidence of vinyl.
                pass
    return tuple(sorted(set(evidence)))


def assess_vinyl(api, album, verify_files):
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
    if any(row[4] for row in manifest):
        expected = (album.get("statistics") or {}).get("trackFileCount")
        if isinstance(expected, int) and expected != len(manifest):
            raise ValueError("Vinyl detected, but file counts differ.")
        if any(not row[1] for row in manifest):
            raise ValueError("Vinyl detected, but some file paths are missing.")
        return manifest
    return ()


def deletion_config(api):
    config = api("config/mediamanagement")
    recycle = config.get("recycleBin")
    if not recycle or not os.path.isdir(recycle):
        raise ValueError("Set up an accessible Lidarr recycle bin before removing files "
                         "(Settings > Media Management > Recycle Bin).")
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


def assess_series(api, series):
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
            elif not eligible_file(file):
                bad_ids.add(file["id"])
        # Check additional files registered for this season.
        for file in files:
            if file.get("seasonNumber") == number and not eligible_file(file):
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



def run_lidarr(api, args):
    mixed_check = args.verify_mixed
    vinyl_check = args.verify_vinyl
    bit_check = args.verify_24bit or not (mixed_check or vinyl_check)
    found_mixed = found_vinyl = found_24 = 0
    get_bits = probe_bits if args.ffprobe else metadata_bits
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
    mixed_plan = {}
    vinyl_plan = {}
    errors = 0
    for album in sorted(albums if vinyl_check else monitored, key=lambda a: label(a).casefold()):
        name = label(album)
        # Albums without files cannot be complete.
        if not vinyl_check and (album.get("statistics") or {}).get("trackFileCount") == 0:
            print(f"NO AUDIO    {name} | no files registered", flush=True)
            continue
        try:
            if vinyl_check:
                vinyl_manifest = assess_vinyl(api, album, args.ffprobe)
                if vinyl_manifest:
                    found_vinyl += 1
                    if args.remove:
                        vinyl_plan[album["id"]] = (name, vinyl_manifest)
                    action = " | REMOVE ALL FILES" if args.remove else ""
                    print(f"VINYL       {name} | {len(vinyl_manifest)} files{action}", flush=True)
                    for _, path, _, _, evidence in vinyl_manifest:
                        print(f"  {path}" + (f" | {'; '.join(evidence)}" if evidence else " | part of vinyl album"))
                    if args.remove:
                        continue
            if not (bit_check or mixed_check):
                continue
            if album.get("monitored") is not True:
                continue
            if (album.get("statistics") or {}).get("trackFileCount") == 0:
                print(f"NO AUDIO    {name} | no files registered", flush=True)
                continue
            ok, count, missing, non24, unknown, mixed, manifest = assess_album(api, album, get_bits)
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"ERROR: {name}: {exc}")
            errors += 1
            continue
        if ok:
            found_24 += 1
            action = ""
            if bit_check and args.unmonitor:
                plan[album["id"]] = name
                action = " | UNMONITOR planned"
            print(f"24-BIT      {name} | {count} tracks, complete{action}", flush=True)
            continue

        depths = [row[-1] for row in manifest]
        details = [f"{depths.count(bits)} × {bits}-bit"
                   for bits in sorted(set(depths) - {None}, reverse=True)]
        if unknown:
            details.append(f"{unknown} with unknown bit depth")
        if missing:
            details.append(f"{missing} missing tracks")
        if not count:
            details.append("no tracks registered")
        if mixed:
            found_mixed += 1
            if mixed_check and args.remove:
                mixed_plan[album["id"]] = (name, manifest)
                details.append("REMOVE ALL FILES")
        if mixed:
            status = "MIXED"
        elif not count or missing or not manifest:
            status = "INCOMPLETE"
        elif unknown:
            status = "UNKNOWN"
        else:
            status = "NOT 24-BIT" if 24 not in depths else "UNCERTAIN"
        print(f"{status:11} {name} | {', '.join(details)}", flush=True)
        if mixed_check and mixed:
            for _, path, _, _, bits in manifest:
                print(f"  {bits}-bit | {path}")

    print(f"\nFound: {found_24} complete 24-bit albums, {found_mixed} mixed albums, {found_vinyl} vinyl albums.")
    print(f"Plan: {len(plan)} albums to unmonitor, "
          f"{sum(len(m) for _, m in mixed_plan.values()) + sum(len(m) for _, m in vinyl_plan.values())} files to remove, "
          f"{errors} scan errors. "
          f"{len(albums) - len(monitored)} albums already unmonitored.")
    if not has_action:
        print("No changes made.")
        return int(bool(errors))
    if errors:
        print("Stopped due to scan errors. No changes made.")
        return 1
    if not plan and not mixed_plan and not vinyl_plan:
        print("No changes needed.")
        return 0
    if mixed_plan or vinyl_plan:
        recycle = deletion_config(api)
        print(f"Lidarr recycle bin: {recycle}")
        print("WARNING: All files in the listed mixed and vinyl albums will be removed, "
              "including 24-bit tracks. Album monitoring will be enabled.")
    if plan and not args.yes and input("Type YES to stop monitoring the listed 24-bit albums: ").strip() != "YES":
        print("Cancelled. No changes made.")
        return 0
    if (mixed_plan or vinyl_plan) and not args.yes and input("Type DELETE to remove all files from the listed mixed and vinyl albums: ").strip() != "DELETE":
        print("Cancelled. No changes made.")
        return 0

    if args.yes:
        print("Automatic confirmation enabled (--yes).")

    changed = 0
    for aid, name in plan.items():
        try:
            current = api(f"album/{aid}")
            if current.get("monitored") is not True or not assess_album(api, current, get_bits)[0]:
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
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"ERROR in {name}: {exc}\nStopped. Check the album in Lidarr.", file=sys.stderr)
            print(f"Changes confirmed: {changed} albums.")
            return 1
    deleted_albums = 0
    deleted_files = 0
    deleted_vinyl = 0
    deletion_plan = [(aid, name, manifest, True) for aid, (name, manifest) in vinyl_plan.items()]
    deletion_plan += [(aid, name, manifest, False) for aid, (name, manifest) in mixed_plan.items()]
    for aid, name, planned_manifest, is_vinyl in deletion_plan:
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
                _, _, _, _, _, eligible, manifest = assess_album(api, current, get_bits)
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
            # Restore album monitoring if needed.
            verified = api(f"album/{aid}")
            if verified.get("monitored") is not True:
                api("album/monitor", "PUT", {"albumIds": [aid], "monitored": True})
                if api(f"album/{aid}").get("monitored") is not True:
                    raise ValueError("Could not verify monitoring status after removal.")
            deleted_albums += 1
            deleted_vinyl += int(is_vinyl)
            deleted_files += len(ids)
            print(f"REMOVED: {name} | {len(ids)} files, album monitoring enabled")
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"ERROR in {name}: {exc}\nStopped. Check the album in Lidarr and the recycle bin.", file=sys.stderr)
            print(f"Confirmed: {changed} unmonitored albums and {deleted_files} files removed.")
            return 1
    print(f"\nDone: {changed} albums unmonitored, {deleted_files} files removed "
          f"from {deleted_albums - deleted_vinyl} mixed albums and {deleted_vinyl} vinyl albums (monitoring enabled).")
    return 0


def run_sonarr(api, args):

    found_seasons = found_ended = 0
    has_action = args.unmonitor
    print("Read-only scan." if not has_action else
          "Apply changes automatically after scanning." if args.yes else "Confirm changes after scanning.")
    all_series = api("series")
    if not isinstance(all_series, list):
        raise ValueError("Unexpected series list from Sonarr.")

    plan = {}
    errors = 0
    print(f"{len(all_series)} series to check.\n")
    for series in sorted(all_series, key=lambda s: (s.get("sortTitle") or s.get("title") or "").lower()):
        title = series.get("title", str(series["id"]))
        try:
            rows = assess_series(api, series)
            monitored = monitored_seasons(series)
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"ERROR: {title}: {exc}")
            errors += 1
            continue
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
            print(f"KEEP SERIES {title} | One or more seasons failed the check")
        if target or whole:
            plan[series["id"]] = (title, target, whole)

    count = sum(len(seasons) for _, seasons, _ in plan.values())
    whole_count = sum(whole for _, _, whole in plan.values())
    print(f"\nFound: {found_seasons} matching seasons, {found_ended} complete ended series.")
    print(f"Plan: {count} seasons and {whole_count} series to unmonitor. Scan errors: {errors}.")
    if not has_action:
        print("No changes made.")
        return 0 if not errors else 1
    if errors:
        print("Stopped due to scan errors. No changes made.")
        return 1
    if not plan:
        print("No changes needed.")
        return 0
    if args.yes:
        print("Automatic confirmation enabled (--yes).")
    elif input("Type YES to stop monitoring the listed seasons or series: ").strip() != "YES":
        print("Cancelled. No changes made.")
        return 0

    changed = 0
    changed_whole = 0
    for series_id, (title, planned, planned_whole) in plan.items():
        # Refresh the series before making changes.
        try:
            current = api(f"series/{series_id}")
            if current.get("monitored") is not True:
                print(f"UNCHANGED: {title} is no longer monitored.")
                continue
            original_status = current.get("monitored")
            rows = assess_series(api, current)
            now_eligible = {n for n, ok, *_ in rows if ok} & monitored_seasons(current)
            target = planned & now_eligible
            whole = planned_whole and original_status is True and complete_series(current, rows)
            for number in sorted(planned - target):
                print(f"UNCHANGED: {title} S{number:02d} (status or files changed)")
            if planned_whole and not whole:
                print(f"KEEP SERIES: {title} (status or files changed)")
            if not target and not whole:
                continue
            original_flags = {s["seasonNumber"]: s["monitored"] for s in current["seasons"]}
            for season in current["seasons"]:
                if season["seasonNumber"] in target:
                    season["monitored"] = False
            if whole:
                current["monitored"] = False
            api(f"series/{series_id}", "PUT", current)
            verified = api(f"series/{series_id}")
            flags = {s["seasonNumber"]: s["monitored"] for s in verified["seasons"]}
            expected = {n: (False if n in target else flag) for n, flag in original_flags.items()}
            expected_status = False if whole else original_status
            if verified.get("monitored") != expected_status or any(flags.get(n) != v for n, v in expected.items()):
                raise ValueError("Saved settings differ from the plan. Check the series in Sonarr.")
            changed += len(target)
            changed_whole += int(whole)
            if target:
                print(f"UPDATED: {title}: " + ", ".join(f"S{n:02d}" for n in sorted(target)))
            if whole:
                print(f"SERIES OFF: {title} (entire series unmonitored)")
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"ERROR in {title}: {exc}\nStopped. Check this series in Sonarr.", file=sys.stderr)
            print(f"Changes confirmed: {changed} seasons and {changed_whole} series.")
            return 1
    print(f"\nDone: unmonitored and verified {changed} seasons and {changed_whole} ended series.")
    return 0


def flag(group, option, description, *aliases):
    group.add_argument(option, *aliases, action="store_true", help=description)


def options(parser, name):
    checks = parser.add_argument_group("Checks")
    actions = parser.add_argument_group("Actions")
    settings = parser.add_argument_group("Settings")
    if name == "lidarr":
        flag(checks, "--verify-24bit", "Find complete 24-bit albums (default).")
        flag(checks, "--verify-mixed", "Find albums with both 24-bit audio and another known bit depth.")
        flag(checks, "--verify-vinyl", "Find vinyl sources, including unmonitored albums.")
        flag(actions, "--unmonitor", "Stop monitoring complete albums found by --verify-24bit.")
        flag(actions, "--remove", "Remove all files, including 24-bit tracks, from albums matched by --verify-mixed or --verify-vinyl. Keep album monitoring on.")
        flag(settings, "--ffprobe", "Read files directly with ffprobe.", "--verify-files")
        parser.epilog = "Example: %(prog)s --verify-mixed --remove. Removal requires a Lidarr recycle bin. When both checks are selected, --remove applies to both groups."
    else:
        flag(checks, "--verify-hdr-atmos", "Check monitored and unmonitored seasons for HDR and Atmos. Skip season 0.")
        flag(actions, "--unmonitor", "Stop monitoring matching seasons and ended series where every regular season qualifies.")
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

    def api(endpoint, method="GET", body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = Request(base + f"/api/{version}/" + endpoint, data=data, method=method,
                      headers={"X-Api-Key": key, "Content-Type": "application/json",
                               "Accept": "application/json"})
        with urlopen(req, timeout=60) as response:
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
    if args.unmonitor:
        if args.service == "lidarr" and not args.verify_24bit:
            parser.error("--unmonitor requires --verify-24bit.")
        if args.service == "sonarr" and not args.verify_hdr_atmos:
            parser.error("--unmonitor requires --verify-hdr-atmos.")
    if args.service == "lidarr":
        if args.remove and not (args.verify_mixed or args.verify_vinyl):
            parser.error("--remove requires --verify-mixed and/or --verify-vinyl.")
        if args.ffprobe and not shutil.which("ffprobe"):
            parser.error("--ffprobe requires ffprobe (part of FFmpeg).")
        service, url, version, run = "Lidarr", args.url, "v1", run_lidarr
    else:
        service, url, version, run = "Sonarr", args.url, "v3", run_sonarr
    print(f"\n=== {service} ===")
    try:
        return run(connect(service, url.rstrip("/"), version, parser), args)
    except HTTPError as exc:
        print(f"{service} API error HTTP {exc.code}. Check the URL and API key.", file=sys.stderr)
        return 1
    except (URLError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f"{service} error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nAborted.")
