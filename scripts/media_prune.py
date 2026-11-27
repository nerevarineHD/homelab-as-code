#!/usr/bin/env python3
"""Delete oversized media in bulk (first pass of the library standardization).

Runs on pve. Dry run by default: prints what it would delete and the total.
Nothing is touched without --apply, and --apply asks you to type DELETE.

What goes (same buckets as media_report.py, no keep list):
  Movies   DISC, REMUX, UHD, or over MAX_MB_MIN (85 MB/min, ~10 GB per 2 h).
           Size only: normal-sized movies stay, whoever watches them.
  TV       whole seasons that are remuxes, 2160p, or average over EP_MAX_MB_MIN
           (50 MB/min, the Sonarr cap), unless any user played an episode of
           that season in the last --recent-days (default 90).

After deleting:
  Movies from the --redownload-studios (default Disney, Pixar) are searched again
  in Radarr straight away (added to Radarr first if it never had them), so they
  come back at the new, smaller standard. Everything else comes back only when
  someone requests it (Seerr) or a new release turns up for a monitored title.

Undo: the files stay in media/library's ZFS snapshots for up to 6 months
(ls /media/library/.zfs/snapshot/). That's also why the space returns slowly.

Run:  python3 /root/homelab/scripts/media_prune.py            # dry run
      python3 /root/homelab/scripts/media_prune.py --apply    # delete
The Jellyfin API key is asked for; the Radarr API key is read from CT 102.
"""
import argparse, collections, datetime as dt, getpass, json, os, re, shutil, subprocess, sys, time
import urllib.error, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import media_report as mr  # noqa: E402  (same folder; reuse its parsing)

JELLYFIN = os.environ.get("JELLYFIN_URL", "http://192.168.0.21:8096")
RADARR = os.environ.get("RADARR_URL", "http://192.168.0.13:7878")
JF_PREFIX = "/mnt/media"                                  # library path inside CT 106
HOST_PREFIX = os.environ.get("LIBRARY_ROOT", "/media/library")  # same dataset on pve
RADARR_ROOT = "/movies"                                   # Radarr's root folder (= Movies/)
RADARR_PROFILE = "HD Bluray + WEB"                        # Recyclarr-managed profile
EP_MAX_MB_MIN = 50
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".m2ts", ".wmv", ".mov", ".mpg", ".mpeg", ".iso", ".vob"}


def http(base, path, key, header, method="GET", body=None):
    req = urllib.request.Request(base + path, method=method, headers={header: key, "Content-Type": "application/json"},
                                 data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=300) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def jf(path, key):
    return http(JELLYFIN, path, f'MediaBrowser Token="{key}"', "Authorization")


def radarr(path, key, method="GET", body=None):
    return http(RADARR, "/api/v3" + path, key, "X-Api-Key", method, body)


def host_path(p):
    if not p.startswith(JF_PREFIX + "/"):
        raise ValueError(f"not under {JF_PREFIX}: {p}")
    return HOST_PREFIX + p[len(JF_PREFIX):]


def movie_target(path):
    """What to delete for one movie file: the disc folder for BDMV/VIDEO_TS, else the file."""
    parts = path.split("/")
    for marker in ("BDMV", "VIDEO_TS"):
        if marker in parts:
            return "/".join(parts[:parts.index(marker)]), True
    return path, False


def has_video(folder, ignore):
    for root, _, files in os.walk(folder):
        for f in files:
            full = os.path.join(root, f)
            if full not in ignore and os.path.splitext(f)[1].lower() in VIDEO_EXT:
                return True
    return False


def last_played(key):
    """Item id -> latest LastPlayedDate across all users."""
    seen = {}
    for u in jf("/Users", key):
        items = jf(f"/Users/{u['Id']}/Items?IncludeItemTypes=Episode&Recursive=true&Limit=100000"
                   "&EnableImages=false&Fields=ParentId", key)["Items"]
        for it in items:
            d = (it.get("UserData") or {}).get("LastPlayedDate")
            if d and d > seen.get(it["Id"], ""):
                seen[it["Id"]] = d
    return seen


def plan(key, recent_days, studios_re):
    fields = "Fields=Path,MediaSources,ProviderIds,Studios&Recursive=true&Limit=100000"
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=recent_days)).isoformat()
    targets = []  # dicts: kind, title, reason, paths (host), size_gb, redownload, tmdb

    for it in jf(f"/Items?IncludeItemTypes=Movie&{fields}", key)["Items"]:
        for f in mr.describe(it):
            b = mr.movie_bucket(f)
            if b not in ("BIG", "DISC", "REMUX", "UHD"):
                continue
            tgt, is_dir = movie_target(f["path"])
            studios = " ".join(s.get("Name", "") for s in it.get("Studios") or [])
            targets.append({"kind": "movie", "title": f'{it.get("Name")} ({it.get("ProductionYear")})',
                            "reason": f'{b} {f["res"]} {f["mb_min"]:.0f} MB/min', "paths": [host_path(tgt)],
                            "dir": is_dir, "size_gb": f["size_gb"],
                            "redownload": bool(studios_re and studios_re.search(studios)),
                            "tmdb": (it.get("ProviderIds") or {}).get("Tmdb")})

    played = last_played(key)
    seasons = collections.defaultdict(lambda: {"files": [], "size": 0.0, "min": 0.0, "res": collections.Counter(),
                                               "remux": 0, "last": ""})
    for it in jf(f"/Items?IncludeItemTypes=Episode&{fields}", key)["Items"]:
        k = (it.get("SeriesName") or "?", it.get("ParentIndexNumber"))
        s = seasons[k]
        s["last"] = max(s["last"], played.get(it["Id"], ""))
        for f in mr.describe(it):
            s["files"].append(f["path"]); s["size"] += f["size_gb"]; s["min"] += f["minutes"]
            s["res"][f["res"]] += 1; s["remux"] += f["remux"]
    kept_recent = []
    for (series, season), s in seasons.items():
        if not s["files"]:
            continue
        mbmin = s["size"] * 1000 / s["min"] if s["min"] else 0
        res = s["res"].most_common(1)[0][0]
        reason = "REMUX" if s["remux"] else "UHD" if res == "2160p" else "BIG" if mbmin > EP_MAX_MB_MIN else None
        if not reason:
            continue
        label = f"{series} S{season:02}" if isinstance(season, int) else f"{series} (no season number)"
        if s["last"] and s["last"] >= cutoff:
            kept_recent.append((label, s["size"], s["last"][:10]))
            continue
        targets.append({"kind": "season", "title": label, "reason": f"{reason} {res} {mbmin:.0f} MB/min",
                        "paths": [host_path(p) for p in s["files"]], "dir": False, "size_gb": s["size"],
                        "redownload": False, "tmdb": None})
    targets.sort(key=lambda t: -t["size_gb"])
    return targets, kept_recent


def delete(t, log):
    gone, root = [], os.path.realpath(HOST_PREFIX)
    for p in t["paths"]:
        real = os.path.realpath(p)
        if not real.startswith(root + "/") or real.count("/") < root.count("/") + 2:
            raise SystemExit(f"refusing to delete outside the library or a top folder: {p}")
        if not os.path.lexists(p):
            continue
        folder = os.path.dirname(p)
        if t["dir"] or os.path.isdir(p):   # disc folders (BDMV/VIDEO_TS) go whole
            shutil.rmtree(p)
        else:
            os.remove(p)
        gone.append(p)
        log.write(f"{dt.datetime.now().isoformat(timespec='seconds')}\t{t['kind']}\t{t['title']}\t{p}\n")
        # a movie or season folder left with no video at all goes too (subtitles, nfo, art)
        stop = {root, os.path.join(root, "Movies"), os.path.join(root, "TV shows")}
        if os.path.realpath(folder) not in stop and os.path.isdir(folder) and not has_video(folder, set()):
            shutil.rmtree(folder)
            log.write(f"{dt.datetime.now().isoformat(timespec='seconds')}\t{t['kind']}\t{t['title']}\t{folder}/ (emptied folder)\n")
    return gone


def radarr_key():
    k = os.environ.get("RADARR_API_KEY")
    if k:
        return k
    try:
        xml = subprocess.run(["pct", "exec", "102", "--", "cat", "/opt/downloader/radarr-config/config.xml"],
                             capture_output=True, text=True, check=True).stdout
        return re.search(r"<ApiKey>([^<]+)</ApiKey>", xml).group(1)
    except Exception:
        return getpass.getpass("Radarr API key: ").strip()


def wait(cmd, key):
    for _ in range(120):
        st = radarr(f"/command/{cmd['id']}", key)["status"]
        if st in ("completed", "failed", "aborted"):
            return st
        time.sleep(2)
    return "timeout"


def redownload(movies, key):
    profile = next(p["id"] for p in radarr("/qualityprofile", key) if p["name"] == RADARR_PROFILE)
    existing_ids = []
    for m in movies:
        if not m["tmdb"]:
            print(f"  ! {m['title']}: no TMDB id in Jellyfin, request it in Seerr instead")
            continue
        found = radarr(f"/movie?tmdbId={m['tmdb']}", key)
        if found:
            mv = found[0]
            if mv["qualityProfileId"] != profile or not mv["monitored"]:
                mv["qualityProfileId"], mv["monitored"] = profile, True
                radarr(f"/movie/{mv['id']}", key, "PUT", mv)
            existing_ids.append(mv["id"])
            print(f"  = {m['title']}: in Radarr, will search")
        else:
            lk = radarr(f"/movie/lookup/tmdb?tmdbId={m['tmdb']}", key)
            lk.update({"qualityProfileId": profile, "rootFolderPath": RADARR_ROOT, "monitored": True,
                       "minimumAvailability": "released", "addOptions": {"searchForMovie": True}})
            radarr("/movie", key, "POST", lk)
            print(f"  + {m['title']}: added to Radarr and searching")
    if existing_ids:
        # Radarr must see the files are gone before a search counts as missing, not a downgrade
        st = wait(radarr("/command", key, "POST", {"name": "RefreshMovie", "movieIds": existing_ids}), key)
        print(f"  Radarr rescan: {st}")
        radarr("/command", key, "POST", {"name": "MoviesSearch", "movieIds": existing_ids})
        print(f"  Radarr searching {len(existing_ids)} movie(s); watch Activity → Queue")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="actually delete (asks to type DELETE)")
    ap.add_argument("--recent-days", type=int, default=90, help="keep TV seasons played this recently (default 90)")
    ap.add_argument("--redownload-studios", default="Disney,Pixar",
                    help="comma list; deleted movies from these studios are searched again in Radarr ('' = none)")
    a = ap.parse_args()
    studios_re = re.compile("|".join(map(re.escape, filter(None, a.redownload_studios.split(",")))), re.I) \
        if a.redownload_studios.strip() else None

    if not os.path.isdir(os.path.join(HOST_PREFIX, "Movies")):
        sys.exit(f"{HOST_PREFIX}/Movies not found: run this on pve (or set LIBRARY_ROOT)")
    key = os.environ.get("JELLYFIN_API_KEY") or getpass.getpass("Jellyfin API key: ").strip()
    targets, kept = plan(key, a.recent_days, studios_re)

    total = sum(t["size_gb"] for t in targets)
    for kind in ("movie", "season"):
        rows = [t for t in targets if t["kind"] == kind]
        print(f"\n{'Movies' if kind == 'movie' else 'TV seasons'} to delete: {len(rows)}, "
              f"{sum(t['size_gb'] for t in rows):,.0f} GB")
        for t in rows:
            flag = "  [re-download]" if t["redownload"] else ""
            print(f"  {t['size_gb']:8.1f} GB  {t['title']}  ({t['reason']}){flag}")
    if kept:
        print(f"\nKept, played in the last {a.recent_days} days ({len(kept)} seasons):")
        for label, gb, last in sorted(kept, key=lambda k: -k[1]):
            print(f"  {gb:8.1f} GB  {label}  (last played {last})")
    print(f"\nTotal to delete: {len(targets)} items, {total:,.0f} GB. "
          f"Re-download afterwards: {sum(t['redownload'] for t in targets)} movie(s).")

    if not a.apply:
        print("\nDry run: nothing deleted. Re-run with --apply to delete.")
        return
    if input(f"\nType DELETE to remove {total:,.0f} GB: ").strip() != "DELETE":
        sys.exit("Not confirmed; nothing deleted.")
    log_path = f"/root/media-prune-{dt.date.today().isoformat()}.log"
    deleted = []
    with open(log_path, "a") as log:
        for t in targets:
            if delete(t, log):
                deleted.append(t)
    print(f"Deleted {len(deleted)} items; log: {log_path}")
    re_dl = [t for t in deleted if t["redownload"]]
    if re_dl:
        print(f"\nRe-downloading {len(re_dl)} movie(s) through Radarr:")
        redownload(re_dl, radarr_key())
    print("\nJellyfin drops the deleted items at its next library scan (Dashboard → Scan All Libraries to do it now).")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code} {e.reason} from {e.url} (wrong API key?)")
