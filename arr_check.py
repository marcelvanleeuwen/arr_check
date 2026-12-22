#!/usr/bin/env python3
"""Controleer Lidarr op 24-bit en Sonarr op HDR + Dolby Atmos. Standaard alleen testen."""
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
    """Lidarr kan de bitdiepte als getal of als string teruggeven."""
    match = re.fullmatch(r"\s*(\d+)\s*(?:-?\s*bits?)?\s*", str(value), re.I)
    return int(match.group(1)) if match and int(match.group(1)) > 0 else None


def metadata_bits(file):
    media = file.get("mediaInfo") or {}
    tags_media = (file.get("audioTags") or {}).get("mediaInfo") or {}
    values = {b for data in (media, tags_media)
              for field in ("audioBits", "audioBitsPerSample", "bitsPerSample", "bitDepth")
              if (b := parse_bits(data.get(field))) is not None}
    # Tegenstrijdige of ontbrekende metadata telt niet als bewijs.
    return values.pop() if len(values) == 1 else None


def probe_bits(file):
    """Optioneel: lees de werkelijke bitdiepte op schijf met ffprobe."""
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
        raise ValueError("Onverwachte track- of bestandslijst van Lidarr.")
    if any(t.get("albumId", aid) != aid for t in tracks) or any(
            f.get("albumId", aid) != aid for f in files):
        raise ValueError("Lidarr retourneerde tracks uit andere albums.")
    by_id = {f["id"]: f for f in files}
    bits_by_id = {fid: get_bits(f) for fid, f in by_id.items()}
    missing = sum(t.get("hasFile") is not True or t.get("trackFileId") not in by_id
                  for t in tracks)
    # Controleer ook een eventuele discrepantie met de geregistreerde tracktelling.
    stats = album.get("statistics") or {}
    expected = stats.get("totalTrackCount")
    if isinstance(expected, int) and expected > len(tracks):
        missing += expected - len(tracks)
    non24 = sum(bits is not None and bits != 24 for bits in bits_by_id.values())
    unknown = sum(bits is None for bits in bits_by_id.values())
    ok = bool(tracks and files) and not missing and not non24 and not unknown
    # Gemengd = ten minste één bevestigde 24-bit en één bevestigde andere
    # bitdiepte. Onbekende bestanden worden nooit met deze optie verwijderd.
    mixed = 24 in bits_by_id.values() and non24 > 0 and unknown == 0
    manifest = tuple(sorted((fid, f.get("path"), f.get("size"), f.get("dateAdded"),
                             bits_by_id[fid]) for fid, f in by_id.items()))
    if any(not entry[1] for entry in manifest):
        mixed = False
    return ok, len(tracks), missing, non24, unknown, mixed, manifest


def normalized(value):
    return re.sub(r"[\W_]+", " ", str(value or "").casefold()).strip()


def vinyl_medium(value):
    """Alleen expliciete bron-/mediumvelden, geen willekeurige titeltekst."""
    value = normalized(value)
    return bool(re.fullmatch(
        r'(?:(?:7|10|12) (?:inch )?)?(?:vinyl(?: rip| lp| ep| single)?|vinylrip|lp|long playing record|gramophone record)',
        value
    ))


def vinyl_evidence(file, album, verify_files=False):
    """Bronvermeldingen van het aanwezige bestand; geen MusicBrainz-releasegok."""
    evidence = []
    tags = file.get("audioTags") or {}
    for location, data in (("Lidarr", file), ("Lidarr audioTags", tags)):
        for key, value in data.items():
            if normalized(key).replace(" ", "") in {"source", "media", "medium", "mediatype", "sourcemedia", "originalmedia"} and vinyl_medium(value):
                evidence.append(f"{location}.{key}={value}")
    # Het oorspronkelijke scene-/releasenaamveld kan de bron behouden na renaming.
    # Zoek pas NA de albumtitel, zodat artiesten en albumtitels met 'Vinyl'
    # niet op zichzelf een verwijdering veroorzaken.
    # Lidarr kan een expliciet passende vinyl-custom-format teruggeven.
    # Alleen exacte, positieve namen; niet bijvoorbeeld "No Vinyl".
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
                # Onleesbare tags zijn geen bewijs van vinyl.
                pass
    return tuple(sorted(set(evidence)))


def assess_vinyl(api, album, verify_files):
    """Verwijder uitsluitend bij een positieve aanwijzing en een volledige bestandslijst."""
    aid = album["id"]
    files = api("trackfile?" + urlencode({"albumId": aid}))
    if not isinstance(files, list) or any(f.get("albumId", aid) != aid for f in files):
        raise ValueError("Onverwachte bestandslijst voor vinylcontrole.")
    if len({f["id"] for f in files}) != len(files):
        raise ValueError("Dubbele bestands-ID's bij vinylcontrole.")
    manifest = tuple(sorted(
        (f["id"], f.get("path"), f.get("size"), f.get("dateAdded"),
         vinyl_evidence(f, album, verify_files)) for f in files
    ))
    if any(row[4] for row in manifest):
        expected = (album.get("statistics") or {}).get("trackFileCount")
        if isinstance(expected, int) and expected != len(manifest):
            raise ValueError("Vinyl gevonden, maar de geregistreerde bestandsaantallen verschillen.")
        if any(not row[1] for row in manifest):
            raise ValueError("Vinyl gevonden, maar niet alle bestandspaden zijn bekend.")
        return manifest
    return ()


def deletion_config(api):
    config = api("config/mediamanagement")
    recycle = config.get("recycleBin")
    if not recycle or not os.path.isdir(recycle):
        raise ValueError("Verwijderen vereist een ingestelde, bestaande Lidarr-prullenbak "
                         "(Settings > Media Management > Recycle Bin).")
    if config.get("autoUnmonitorPreviouslyDownloadedTracks") is not False:
        raise ValueError("Schakel 'Unmonitor Deleted Tracks' uit voordat je albumbestanden verwijdert.")
    return recycle


def label(album):
    artist = (album.get("artist") or {}).get("artistName") or "Artiest #" + str(album.get("artistId", "?"))
    return f"{artist} - {album.get('title') or 'Album #' + str(album['id'])}"


def eligible_file(file):
    media = file.get("mediaInfo") or {}
    hdr_type = str(media.get("videoDynamicRangeType") or "").upper()
    dynamic_range = str(media.get("videoDynamicRange") or "").upper()
    # Alleen expliciete HDR-aanduidingen, HLG en PQ. DV zonder HDR telt niet.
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
        raise ValueError("Onverwachte reactie van Sonarr.")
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
        # Ook eventuele extra geregistreerde bestanden van dit seizoen controleren.
        for file in files:
            if file.get("seasonNumber") == number and not eligible_file(file):
                bad_ids.add(file["id"])
        ok = bool(eps) and not missing and not bad_ids
        result.append((number, ok, len(eps), missing, len(bad_ids)))
    return result


def is_ended(series):
    return str(series.get("status", "")).lower() == "ended"


def complete_series(series, rows):
    # Controleer ook reeds unmonitored seizoenen. Minstens één regulier
    # seizoen is vereist; lege en ontbrekende reguliere seizoenen blokkeren.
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
    print("Alleen controleren." if not has_action else
          "Automatisch uitvoeren na controle." if args.yes else "Uitvoeren na bevestiging.")
    albums = api("album")
    if not isinstance(albums, list):
        raise ValueError("Onverwachte albumlijst van Lidarr.")
    monitored = [a for a in albums if a.get("monitored") is True]
    print(f"{len(albums)} albums gevonden, {len(monitored)} gemonitord.")
    print("Controle: " + ("bestanden met ffprobe" if args.ffprobe else "Lidarr MediaInfo") + "\n")
    plan = {}
    mixed_plan = {}
    vinyl_plan = {}
    errors = 0
    for album in sorted(albums if vinyl_check else monitored, key=lambda a: label(a).casefold()):
        name = label(album)
        # Albums zonder geregistreerde bestanden kunnen nooit compleet zijn.
        if not vinyl_check and (album.get("statistics") or {}).get("trackFileCount") == 0:
            print(f"OVERSLAAN   {name} | geen geregistreerde bestanden")
            continue
        try:
            if vinyl_check:
                vinyl_manifest = assess_vinyl(api, album, args.ffprobe)
                if vinyl_manifest:
                    found_vinyl += 1
                    if args.remove:
                        vinyl_plan[album["id"]] = (name, vinyl_manifest)
                    action = " | ALLE BESTANDEN VERWIJDEREN" if args.remove else ""
                    print(f"VINYL       {name} | {len(vinyl_manifest)} bestanden{action}")
                    for _, path, _, _, evidence in vinyl_manifest:
                        print(f"  {path}" + (f" | {'; '.join(evidence)}" if evidence else " | hoort bij vinylalbum"))
                    if args.remove:
                        continue
            if not (bit_check or mixed_check):
                continue
            if album.get("monitored") is not True:
                continue
            if (album.get("statistics") or {}).get("trackFileCount") == 0:
                print(f"OVERSLAAN   {name} | geen geregistreerde bestanden")
                continue
            ok, count, missing, non24, unknown, mixed, manifest = assess_album(api, album, get_bits)
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"FOUT: {name}: {exc}")
            errors += 1
            continue
        if ok and bit_check:
            found_24 += 1
            if not args.unmonitor:
                print(f"24-BIT      {name} | {count} tracks, monitoring blijft actief")
                continue
            plan[album["id"]] = name
            print(f"UNMONITOR   {name} | {count} tracks, allemaal 24-bit")
        elif mixed_check and mixed:
            found_mixed += 1
            if args.remove:
                mixed_plan[album["id"]] = (name, manifest)
            action = " | ALLE BESTANDEN VERWIJDEREN" if args.remove else ""
            print(f"GEMENGD     {name} | {len(manifest)} bestanden{action}")
            for _, path, _, _, bits in manifest:
                print(f"  {bits}-bit | {path}")
        else:
            print(f"OVERSLAAN   {name} | {count} tracks, {missing} ontbrekend, "
                  f"{non24} bestand(en) niet 24-bit, {unknown} onbekende bitdiepte")

    print(f"\nGevonden binnen selectie: {found_24} complete 24-bit albums, {found_mixed} gemengde albums, {found_vinyl} vinylalbums.")
    print(f"Plan: {len(plan)} albums op Unmonitored, "
          f"{sum(len(m) for _, m in mixed_plan.values()) + sum(len(m) for _, m in vinyl_plan.values())} bestanden gepland voor verwijdering, "
          f"{errors} controlefouten. "
          f"{len(albums) - len(monitored)} albums waren al unmonitored.")
    if not has_action:
        print("Geen wijzigingen uitgevoerd.")
        return int(bool(errors))
    if errors:
        print("Afgebroken vanwege controlefouten. Geen wijzigingen uitgevoerd.")
        return 1
    if not plan and not mixed_plan and not vinyl_plan:
        print("Geen wijzigingen nodig.")
        return 0
    if mixed_plan or vinyl_plan:
        recycle = deletion_config(api)
        print(f"Lidarr-prullenbak: {recycle}")
        print("WAARSCHUWING: alle bestanden in de geplande gemengde en vinylalbums worden "
              "verwijderd, inclusief 24-bit. Het album wordt of blijft gemonitord.")
    if plan and not args.yes and input("Typ JA om bovenstaande complete 24-bit albums op Unmonitored te zetten: ").strip() != "JA":
        print("Geannuleerd. Geen wijzigingen uitgevoerd.")
        return 0
    if (mixed_plan or vinyl_plan) and not args.yes and input("Typ VERWIJDER om alle genoemde gemengde en vinylalbumbestanden te verwijderen: ").strip() != "VERWIJDER":
        print("Geannuleerd. Geen wijzigingen uitgevoerd.")
        return 0

    if args.yes:
        print("Automatische bevestiging actief (--yes).")

    changed = 0
    for aid, name in plan.items():
        try:
            current = api(f"album/{aid}")
            if current.get("monitored") is not True or not assess_album(api, current, get_bits)[0]:
                print(f"NIET GEWIJZIGD: {name} (status of bestanden gewijzigd)")
                continue
            if args.remove and vinyl_check and assess_vinyl(api, current, args.ffprobe):
                print(f"NIET GEWIJZIGD: {name} (vinyl gevonden sinds scan)")
                continue
            # Specifiek monitoring-endpoint; andere album- en artiestinstellingen blijven ongemoeid.
            api("album/monitor", "PUT", {"albumIds": [aid], "monitored": False})
            verified = api(f"album/{aid}")
            if verified.get("monitored") is not False:
                raise ValueError("Monitoringstatus niet bevestigd na opslaan.")
            changed += 1
            print(f"GEWIJZIGD: {name}")
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"FOUT bij {name}: {exc}\nGestopt. Controleer dit album in Lidarr.", file=sys.stderr)
            print(f"Eerder bevestigd gewijzigd: {changed} albums.")
            return 1
    deleted_albums = 0
    deleted_files = 0
    deleted_vinyl = 0
    deletion_plan = [(aid, name, manifest, True) for aid, (name, manifest) in vinyl_plan.items()]
    deletion_plan += [(aid, name, manifest, False) for aid, (name, manifest) in mixed_plan.items()]
    for aid, name, planned_manifest, is_vinyl in deletion_plan:
        try:
            # Controleer opnieuw dat de instellingen, het album en de volledige
            # bestandslijst ongewijzigd zijn voordat we iets verwijderen.
            current = api(f"album/{aid}")
            if not is_vinyl and current.get("monitored") is not True:
                print(f"NIET VERWIJDERD: {name} (album is niet langer gemonitord)")
                continue
            current_artist = api(f"artist/{current['artistId']}")
            if current_artist.get("monitored") is not True:
                print(f"NIET VERWIJDERD: {name} (artiest is niet gemonitord)")
                continue
            if is_vinyl:
                manifest = assess_vinyl(api, current, args.ffprobe)
                eligible = bool(manifest)
            else:
                _, _, _, _, _, eligible, manifest = assess_album(api, current, get_bits)
            if not eligible or manifest != planned_manifest:
                print(f"NIET VERWIJDERD: {name} (bestanden gewijzigd)")
                continue
            if deletion_config(api) != recycle:
                raise ValueError("Prullenbak is gewijzigd sinds de bevestiging.")
            ids = [row[0] for row in manifest]
            api("trackfile/bulk", "DELETE", {"trackFileIds": ids})
            remaining = api("trackfile?" + urlencode({"albumId": aid}))
            if not isinstance(remaining, list) or remaining:
                raise ValueError("Verwijdering niet volledig bevestigd; controleer de prullenbak en dit album.")
            # De hoofdstatus moet gemonitord blijven. Herstel indien nodig.
            verified = api(f"album/{aid}")
            if verified.get("monitored") is not True:
                api("album/monitor", "PUT", {"albumIds": [aid], "monitored": True})
                if api(f"album/{aid}").get("monitored") is not True:
                    raise ValueError("Monitoringstatus niet bevestigd na verwijdering.")
            deleted_albums += 1
            deleted_vinyl += int(is_vinyl)
            deleted_files += len(ids)
            print(f"VERWIJDERD: {name} | {len(ids)} bestanden; album is gemonitord")
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"FOUT bij {name}: {exc}\nGestopt. Controleer dit album in Lidarr en de prullenbak.", file=sys.stderr)
            print(f"Eerder bevestigd: {changed} unmonitored albums en {deleted_files} verwijderde bestanden.")
            return 1
    print(f"\nKlaar: {changed} albums op Unmonitored, {deleted_files} bestanden verwijderd "
          f"uit {deleted_albums - deleted_vinyl} gemengde en {deleted_vinyl} vinylalbums (monitoring actief).")
    return 0


def run_sonarr(api, args):

    found_seasons = found_ended = 0
    has_action = args.unmonitor
    print("Alleen controleren." if not has_action else
          "Automatisch uitvoeren na controle." if args.yes else "Uitvoeren na bevestiging.")
    all_series = api("series")
    if not isinstance(all_series, list):
        raise ValueError("Onverwachte serielijst van Sonarr.")

    plan = {}
    errors = 0
    print(f"{len(all_series)} series te controleren.\n")
    for series in sorted(all_series, key=lambda s: (s.get("sortTitle") or s.get("title") or "").lower()):
        title = series.get("title", str(series["id"]))
        try:
            rows = assess_series(api, series)
            monitored = monitored_seasons(series)
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"FOUT: {title}: {exc}")
            errors += 1
            continue
        target = set()
        active = series.get("monitored") is True
        print(f"{title} | serie " + ("Monitored" if active else "Unmonitored"))
        for season, ok, total, missing, bad in rows:
            status = "Monitored" if season in monitored else "Unmonitored"
            if ok:
                found_seasons += 1
                if args.unmonitor and active and season in monitored:
                    target.add(season)
                label = "UNMONITOR" if season in target else "GESCHIKT"
                print(f"{label:11} {title} | S{season:02d} | {status} | {total} afleveringen")
            else:
                print(f"OVERSLAAN   {title} | S{season:02d} | {status} | {total} afleveringen, "
                      f"{missing} ontbrekend, {bad} bestand(en) zonder bevestigde HDR + Atmos")
        eligible = complete_series(series, rows)
        whole = eligible and args.unmonitor and active
        if eligible:
            found_ended += 1
            label = "UNMONITOR" if whole else "GESCHIKT"
            print(f"{label:11} {title} | volledige beëindigde serie met HDR + Atmos")
        elif is_ended(series):
            print(f"SERIE LATEN {title} | Niet alle geselecteerde seizoenen zijn bevestigd compleet")
        if target or whole:
            plan[series["id"]] = (title, target, whole)

    count = sum(len(seasons) for _, seasons, _ in plan.values())
    whole_count = sum(whole for _, _, whole in plan.values())
    print(f"\nGevonden binnen selectie: {found_seasons} geschikte seizoenen, {found_ended} complete beëindigde series.")
    print(f"Plan: {count} seizoenen en {whole_count} series op Unmonitored. Controlefouten: {errors}.")
    if not has_action:
        print("Geen wijzigingen uitgevoerd.")
        return 0 if not errors else 1
    if errors:
        print("Afgebroken vanwege controlefouten. Geen wijzigingen uitgevoerd.")
        return 1
    if not plan:
        print("Geen wijzigingen nodig.")
        return 0
    if args.yes:
        print("Automatische bevestiging actief (--yes).")
    elif input("Typ JA om bovenstaande seizoenen en/of volledige series op Unmonitored te zetten: ").strip() != "JA":
        print("Geannuleerd. Geen wijzigingen uitgevoerd.")
        return 0

    changed = 0
    changed_whole = 0
    for series_id, (title, planned, planned_whole) in plan.items():
        # Herlees alle informatie voordat een wijziging wordt uitgevoerd.
        try:
            current = api(f"series/{series_id}")
            if current.get("monitored") is not True:
                print(f"NIET GEWIJZIGD: {title} is niet meer gemonitord.")
                continue
            original_status = current.get("monitored")
            rows = assess_series(api, current)
            now_eligible = {n for n, ok, *_ in rows if ok} & monitored_seasons(current)
            target = planned & now_eligible
            whole = planned_whole and original_status is True and complete_series(current, rows)
            for number in sorted(planned - target):
                print(f"NIET GEWIJZIGD: {title} S{number:02d} (status of bestanden gewijzigd)")
            if planned_whole and not whole:
                print(f"SERIE LATEN: {title} (status of bestanden gewijzigd)")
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
                raise ValueError("Controle na opslaan wijkt af; controleer de serie in Sonarr.")
            changed += len(target)
            changed_whole += int(whole)
            if target:
                print(f"GEWIJZIGD: {title}: " + ", ".join(f"S{n:02d}" for n in sorted(target)))
            if whole:
                print(f"SERIE UIT: {title} (gehele serie Unmonitored)")
        except (URLError, ValueError, KeyError, TypeError) as exc:
            print(f"FOUT bij {title}: {exc}\nGestopt. Controleer ook deze serie in Sonarr.", file=sys.stderr)
            print(f"Eerder bevestigd gewijzigd: {changed} seizoenen en {changed_whole} volledige series.")
            return 1
    print(f"\nKlaar: {changed} seizoenen en {changed_whole} volledige Ended-series op Unmonitored gezet en gecontroleerd.")
    return 0


def flag(group, option, description, *aliases):
    group.add_argument(option, *aliases, action="store_true", help=description)


def options(parser, name):
    checks = parser.add_argument_group("Controleren")
    actions = parser.add_argument_group("Acties")
    settings = parser.add_argument_group("Instellingen")
    if name == "lidarr":
        flag(checks, "--verify-24bit", "Zoek complete 24-bit albums (standaard).")
        flag(checks, "--verify-mixed", "Zoek albums met 24-bit en een andere bekende bitdiepte.")
        flag(checks, "--verify-vinyl", "Zoek vinylbronnen, ook bij niet-gemonitorde albums.")
        flag(actions, "--unmonitor", "Zet complete albums uit --verify-24bit op Unmonitored.")
        flag(actions, "--remove", "Verwijder alle bestanden (ook 24-bit) van albums uit --verify-mixed en/of --verify-vinyl. Monitoring blijft of gaat aan.")
        flag(settings, "--ffprobe", "Lees bestanden met ffprobe in plaats van alleen metadata.", "--verify-files")
        parser.epilog = "Voorbeeld: %(prog)s --verify-mixed --remove. Verwijderen vereist een Lidarr-prullenbak. Bij beide controles geldt --remove voor beide groepen."
    else:
        flag(checks, "--verify-hdr-atmos", "Controleer alle reguliere seizoenen op HDR én Atmos, ook bij uitgeschakelde monitoring. Seizoen 0 telt niet mee.")
        flag(actions, "--unmonitor", "Schakel monitoring uit voor geschikte seizoenen en voor beëindigde series waarvan alle reguliere seizoenen voldoen.")
    port = 8686 if name == "lidarr" else 8989
    settings.add_argument("--url", f"--{name}-url", default=f"http://localhost:{port}",
                          help="Serveradres (standaard %(default)s).")
    execution = parser.add_argument_group("Uitvoeren")

    flag(execution, "--yes", "Sla bevestigingen over, ook bij verwijderen." if name == "lidarr"
         else "Sla bevestigingen over.", "-y")


def connect(service, base, version, parser):
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        parser.error(f"Geef een geldig {service}-adres zonder inloggegevens op.")
    key = os.environ.get(service.upper() + "_API_KEY") or getpass(f"{service} API-key (onzichtbaar): ").strip()
    if not key:
        parser.error("Geen API-key opgegeven.")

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
    commands = parser.add_subparsers(dest="keuze", required=True)
    for name in ("lidarr", "sonarr"):
        sub = commands.add_parser(name, allow_abbrev=False, help=f"Controleer {name}",
            description="Zonder actie controleer je alleen. Acties vragen om bevestiging, tenzij je --yes gebruikt.")
        options(sub, name)
    args = parser.parse_args()
    if args.unmonitor:
        if args.keuze == "lidarr" and not args.verify_24bit:
            parser.error("--unmonitor vereist --verify-24bit.")
        if args.keuze == "sonarr" and not args.verify_hdr_atmos:
            parser.error("--unmonitor vereist --verify-hdr-atmos.")
    if args.keuze == "lidarr":
        if args.remove and not (args.verify_mixed or args.verify_vinyl):
            parser.error("--remove vereist --verify-mixed en/of --verify-vinyl.")
        if args.ffprobe and not shutil.which("ffprobe"):
            parser.error("--verify-files vereist ffprobe (onderdeel van FFmpeg).")
        service, url, version, run = "Lidarr", args.url, "v1", run_lidarr
    else:
        service, url, version, run = "Sonarr", args.url, "v3", run_sonarr
    print(f"\n=== {service} ===")
    try:
        return run(connect(service, url.rstrip("/"), version, parser), args)
    except HTTPError as exc:
        print(f"{service} API-fout HTTP {exc.code}. Controleer adres en API-key.", file=sys.stderr)
        return 1
    except (URLError, ValueError, OSError, KeyError, TypeError) as exc:
        print(f"{service} fout: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nAfgebroken.")
