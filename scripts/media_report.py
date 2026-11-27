#!/usr/bin/env python3
"""Media library report: every movie and TV season against the library standard.

Read-only. Asks Jellyfin (which indexes every file, unlike Radarr/Sonarr, which only
know what they imported) for each file's size, runtime, resolution and codec, then
sorts things into buckets:

  OK       1080p or 720p, at most MAX_MB_MIN (movies) / MAX_SEASON_GB (seasons)
  BIG      over the cap: replace with a smaller release, or re-encode if none exists
  DISC     full-disc folders/ISOs (BDMV, VIDEO_TS, .iso): replace
  REMUX    remuxes (untouched disc video): replace
  UHD      2160p: keep only if you want 4K, otherwise replace with 1080p
  SD       below 720p: upgrade candidate (usually small already)

Writes media-movies.csv and media-seasons.csv in the current folder and prints a
summary. Run on pve:  python3 /root/homelab/scripts/media_report.py
(Jellyfin API key: Dashboard -> API Keys; it is asked for, never stored.)
"""
import collections, csv, getpass, json, os, re, sys, urllib.request

BASE = os.environ.get("JELLYFIN_URL", "http://192.168.0.21:8096")
MAX_MB_MIN = 85        # movies: matches Recyclarr's 1080p cap (~10 GB for 2 hours)
TARGET_MB_MIN = 60     # what a replacement typically weighs (Recyclarr "preferred")
MAX_SEASON_GB = 10     # seasons: flag anything bigger
EP_TARGET_MB_MIN = 25  # typical 1080p WEB episode (Recyclarr "preferred")

DISC = re.compile(r'(BDMV|VIDEO_TS|\.iso$|COMPLETE[ ._-]*(UHD[ ._-]*)?BLU-?RAY|BD(25|50|66|100)\b)', re.I)
REMUX = re.compile(r'remux', re.I)
THREE_D = re.compile(r'(?:^|[ ._\-\[(])(3D|HSBS|H-SBS|HOU|H-OU)(?:[ ._\-\])]|$)')


def get(path, key):
    req = urllib.request.Request(BASE + path, headers={"Authorization": f'MediaBrowser Token="{key}"'})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def res_of(width, height):
    w, h = width or 0, height or 0
    if w >= 3200 or h >= 1800: return "2160p"
    if w >= 1800 or h >= 1000: return "1080p"
    if w >= 1200 or h >= 700:  return "720p"
    return "SD" if (w or h) else "?"


def describe(item):
    """One row per media source (a movie can have several files)."""
    for ms in item.get("MediaSources") or []:
        video = next((s for s in ms.get("MediaStreams", []) if s.get("Type") == "Video"), {})
        ticks = ms.get("RunTimeTicks") or item.get("RunTimeTicks") or 0
        minutes = ticks / 600_000_000
        size = ms.get("Size") or 0
        path = ms.get("Path") or item.get("Path") or ""
        yield {
            "path": path, "size_gb": size / 1e9, "minutes": minutes,
            "mb_min": (size / 1e6 / minutes) if minutes else 0,
            "res": res_of(video.get("Width"), video.get("Height")),
            "codec": (video.get("Codec") or "?").lower(), "container": ms.get("Container") or "?",
            "disc": bool(DISC.search(path)), "remux": bool(REMUX.search(path)),
            "three_d": bool(THREE_D.search(path)),
        }


def movie_bucket(f):
    if f["disc"]: return "DISC"
    if f["remux"]: return "REMUX"
    if f["res"] == "2160p": return "UHD"
    if f["mb_min"] > MAX_MB_MIN: return "BIG"
    if f["res"] in ("SD", "?"): return "SD"
    return "OK"


def main():
    key = os.environ.get("JELLYFIN_API_KEY") or getpass.getpass("Jellyfin API key: ").strip()
    fields = "Fields=Path,MediaSources&Recursive=true&Limit=100000"

    # ---- Movies ----
    movies = get(f"/Items?IncludeItemTypes=Movie&{fields}", key)["Items"]
    mrows = []
    for it in movies:
        for f in describe(it):
            b = movie_bucket(f)
            save = max(0.0, f["size_gb"] - f["minutes"] * TARGET_MB_MIN / 1000) if b in ("BIG", "DISC", "REMUX", "UHD") else 0.0
            mrows.append([b, it.get("Name"), it.get("ProductionYear"), f["res"], f["codec"], f["container"],
                          f"{f['size_gb']:.2f}", f"{f['minutes']:.0f}", f"{f['mb_min']:.0f}",
                          "yes" if f["three_d"] else "", f"{save:.1f}", f["path"]])
    mrows.sort(key=lambda r: -float(r[6]))
    with open("media-movies.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["bucket", "title", "year", "res", "codec", "container", "size_gb", "minutes",
                    "mb_per_min", "3d", "est_saving_gb", "path"])
        w.writerows(mrows)

    # ---- TV, per season ----
    eps = get(f"/Items?IncludeItemTypes=Episode&{fields}", key)["Items"]
    seasons = collections.defaultdict(lambda: {"size": 0.0, "minutes": 0.0, "eps": 0, "res": collections.Counter(),
                                               "codec": collections.Counter(), "remux": 0, "path": ""})
    for it in eps:
        k = (it.get("SeriesName") or "?", it.get("ParentIndexNumber") if it.get("ParentIndexNumber") is not None else -1)
        for f in describe(it):
            s = seasons[k]
            s["size"] += f["size_gb"]; s["minutes"] += f["minutes"]; s["eps"] += 1
            s["res"][f["res"]] += 1; s["codec"][f["codec"]] += 1; s["remux"] += f["remux"]
            s["path"] = s["path"] or os.path.dirname(f["path"])
    srows = []
    for (series, season), s in seasons.items():
        res = s["res"].most_common(1)[0][0]
        if s["remux"]: b = "REMUX"
        elif res == "2160p": b = "UHD"
        elif s["size"] > MAX_SEASON_GB: b = "BIG"
        elif res in ("SD", "?"): b = "SD"
        else: b = "OK"
        save = max(0.0, s["size"] - s["minutes"] * EP_TARGET_MB_MIN / 1000) if b in ("BIG", "REMUX", "UHD") else 0.0
        srows.append([b, series, season, s["eps"], res, s["codec"].most_common(1)[0][0], f"{s['size']:.2f}",
                      f"{s['size'] / s['eps']:.2f}", f"{save:.1f}", s["path"]])
    srows.sort(key=lambda r: -float(r[6]))
    with open("media-seasons.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["bucket", "series", "season", "episodes", "res", "codec", "size_gb", "gb_per_episode",
                    "est_saving_gb", "path"])
        w.writerows(srows)

    # ---- Summary ----
    def summary(rows, bucket_i, size_i, save_i, label):
        tot = collections.defaultdict(lambda: [0, 0.0, 0.0])
        for r in rows:
            t = tot[r[bucket_i]]; t[0] += 1; t[1] += float(r[size_i]); t[2] += float(r[save_i])
        print(f"\n{label}: {len(rows)} total, {sum(v[1] for v in tot.values()):,.0f} GB")
        for b in ("OK", "BIG", "DISC", "REMUX", "UHD", "SD"):
            if b in tot:
                n, gb, sv = tot[b]
                print(f"  {b:6} {n:5}  {gb:9,.0f} GB" + (f"   ~{sv:,.0f} GB back if replaced" if sv else ""))

    summary(mrows, 0, 6, 10, "Movies (files)")
    summary(srows, 0, 6, 8, "TV seasons")
    print("\nBiggest 15 movies:")
    for r in mrows[:15]:
        print(f"  {r[6]:>7} GB  {r[0]:5} {r[3]:5} {r[4]:5}  {r[1]} ({r[2]})")
    print("\nBiggest 10 seasons:")
    for r in srows[:10]:
        print(f"  {r[6]:>7} GB  {r[0]:5} {r[4]:5} {r[5]:5}  {r[1]} S{r[2]:02}" if isinstance(r[2], int) else f"  {r[6]:>7} GB  {r[1]} {r[2]}")
    print("\nWrote media-movies.csv and media-seasons.csv (open in a spreadsheet, filter by bucket).")
    print("Savings assume a replacement at the target size; space only returns as ZFS snapshots age out.")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as e:
        sys.exit(f"Jellyfin said {e.code} {e.reason} (wrong API key?)")
