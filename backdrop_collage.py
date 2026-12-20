"""Backdrop Collage Generator

Builds a collage from TMDB backdrops based on the Trakt watch history in data/:
  - Movies  -> the movie's backdrop
  - Episodes -> the episode's still image (fallback: the show's backdrop)

Every tile is cropped with a 16:9 "cover" fit, matching TMDB's standard
backdrop aspect ratio.

Examples:
  python backdrop_collage.py --size=10x10 --repeat=t
  python backdrop_collage.py -p 2026-10 -s 4x4 -r f
  python backdrop_collage.py -p 2026 --width=2560 -o output/collage-2026.png
"""

import argparse
import glob
import json
import os
import re
import shutil
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from PIL import Image, ImageOps

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
except ImportError:
    pass

# ==============================================================================
# PATH & CONSTANT CONFIGURATION
# ==============================================================================
BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
OUTPUT_DIR = os.path.join(BASE, "output")
BACKDROPS_DIR = os.path.join(BASE, "backdrops")
COLLAGE_CACHE = os.path.join(BACKDROPS_DIR, "collage_cache.json")

WIB = timezone(timedelta(hours=7))
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w780"
USER_AGENT = "Mozilla/5.0"
MAX_WORKERS = 8
BATCH_SIZE = 16


# ==============================================================================
# HELPERS
# ==============================================================================
def get_tmdb_api_key():
    """Reads TMDB_API_KEY from the environment, .env, or tmdb_api_key.txt."""
    key = os.environ.get("TMDB_API_KEY", "").strip()
    if key:
        return key

    env_file = os.path.join(BASE, ".env")
    if os.path.exists(env_file):
        try:
            with open(env_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        if k.strip() == "TMDB_API_KEY":
                            val = v.strip().strip("'\"")
                            if val:
                                return val
        except Exception:
            pass

    legacy_file = os.path.join(BASE, "tmdb_api_key.txt")
    if os.path.exists(legacy_file):
        try:
            return open(legacy_file, "r", encoding="utf-8").read().strip()
        except Exception:
            pass

    return ""


def to_wib(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(WIB)


def parse_period(period_str):
    """Parses 'YYYY' (yearly) or 'YYYY-MM' (monthly) into (year, month|None)."""
    clean = period_str.strip().replace("/", "-")
    if clean.isdigit() and len(clean) == 4:
        return int(clean), None
    parts = clean.split("-")
    if len(parts) == 2:
        return int(parts[0]), int(parts[1])
    raise ValueError(
        f"Invalid period format: '{period_str}'. "
        "Use YYYY (e.g. 2026) or YYYY-MM (e.g. 2026-10)"
    )


def parse_size(size_str):
    """Parses a grid size like '10x10' into (columns, rows)."""
    match = re.fullmatch(r"\s*(\d+)\s*[xX*]\s*(\d+)\s*", str(size_str))
    if not match:
        raise argparse.ArgumentTypeError(
            f"Invalid size '{size_str}'. Use COLSxROWS, e.g. 10x10"
        )
    cols, rows = int(match.group(1)), int(match.group(2))
    if cols < 1 or rows < 1:
        raise argparse.ArgumentTypeError("Grid size must be at least 1x1")
    return cols, rows


def parse_bool(value):
    """Accepts t/f (and common true/false variants)."""
    v = str(value).strip().lower()
    if v in ("t", "true", "1", "y", "yes", "ya"):
        return True
    if v in ("f", "false", "0", "n", "no", "tidak"):
        return False
    raise argparse.ArgumentTypeError(f"Invalid boolean '{value}'. Use t or f")


def file_ok(path):
    return bool(path) and os.path.exists(path) and os.path.getsize(path) > 1000


def api_get(path, api_key):
    url = f"https://api.themoviedb.org/3/{path}?api_key={api_key}"
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def download_image(image_path, dest_path):
    """Downloads a TMDB image to dest_path atomically."""
    url = f"{TMDB_IMAGE_BASE}{image_path}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    tmp_path = f"{dest_path}.{threading.get_ident()}.part"
    try:
        with urllib.request.urlopen(req, timeout=30) as resp, open(tmp_path, "wb") as f:
            shutil.copyfileobj(resp, f)
        if os.path.getsize(tmp_path) <= 1000:
            raise ValueError("Downloaded image is too small")
        os.replace(tmp_path, dest_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return dest_path


# ==============================================================================
# WATCH HISTORY -> COLLAGE ITEMS
# ==============================================================================
def collect_items(period=None):
    """Collects unique movies/episodes from the watch history, oldest first.

    Movies contribute their own backdrop; every episode contributes one image.
    """
    history_files = (
        glob.glob(os.path.join(DATA_DIR, "watched-history-*.json"))
        + glob.glob(os.path.join(BASE, "watched-history-*.json"))
    )
    seen_files = set()
    all_history = []
    for path in history_files:
        norm = os.path.normcase(os.path.abspath(path))
        if norm in seen_files:
            continue
        seen_files.add(norm)
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                all_history.extend(data)
        except Exception:
            pass

    period_filter = parse_period(period) if period else None
    filtered = []
    for h in all_history:
        watched_at = h.get("watched_at")
        if not watched_at:
            continue
        try:
            dt = to_wib(watched_at)
        except Exception:
            continue
        if period_filter:
            year, month = period_filter
            if dt.year != year or (month is not None and dt.month != month):
                continue
        filtered.append(h)

    filtered.sort(key=lambda h: h.get("watched_at", ""))

    items = []
    seen_keys = set()

    for h in filtered:
        if h.get("type") == "movie":
            movie = h.get("movie") or {}
            tmdb_id = (movie.get("ids") or {}).get("tmdb")
            if not tmdb_id:
                continue
            key = f"movie:{tmdb_id}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            title = movie.get("title") or "Untitled Movie"
            items.append({
                "key": key,
                "type": "movie",
                "tmdb_id": tmdb_id,
                "title": title,
                "label": title,
            })

        elif h.get("type") == "episode":
            show = h.get("show") or {}
            episode = h.get("episode") or {}
            show_tmdb = (show.get("ids") or {}).get("tmdb")
            season = episode.get("season")
            number = episode.get("number")
            if not show_tmdb or season is None or number is None:
                continue
            key = f"episode:{show_tmdb}:s{season}e{number}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            show_title = show.get("title") or "Untitled Show"
            items.append({
                "key": key,
                "type": "episode",
                "show_tmdb_id": show_tmdb,
                "season": season,
                "number": number,
                "show_title": show_title,
                "label": f"{show_title} S{season:02d}E{number:02d}",
            })

    return items


# ==============================================================================
# ASSET CACHE & TMDB FETCHING
# ==============================================================================
def load_cache():
    if not os.path.exists(COLLAGE_CACHE):
        return {}
    try:
        with open(COLLAGE_CACHE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("items", {})
    except Exception:
        return {}


def save_cache(cache):
    tmp_path = COLLAGE_CACHE + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({"items": cache}, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, COLLAGE_CACHE)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def get_show_backdrop(show_tmdb_id, api_key, show_cache, show_lock):
    """Returns a cached show backdrop file (used when an episode has no still)."""
    sid = str(show_tmdb_id)
    with show_lock:
        if sid in show_cache:
            return show_cache[sid]

    local_name = f"tv_{sid}.jpg"
    local_path = os.path.join(BACKDROPS_DIR, local_name)
    if file_ok(local_path):
        with show_lock:
            show_cache[sid] = local_name
        return local_name

    result = None
    if api_key:
        try:
            data = api_get(f"tv/{sid}", api_key)
            backdrop = data.get("backdrop_path")
            if backdrop:
                download_image(backdrop, local_path)
                result = local_name
        except Exception:
            result = None

    with show_lock:
        show_cache[sid] = result
    return result


def fetch_asset(item, api_key, cache, show_cache, show_lock, refresh=False):
    """Fetches one collage image. Returns (path|None, cache_entry|None)."""
    key = item["key"]
    entry = cache.get(key)

    # Reuse an already resolved file.
    if entry and entry.get("file"):
        path = os.path.join(BACKDROPS_DIR, entry["file"])
        if file_ok(path):
            return path, entry

    # Reuse locally cached images from recap.py or previous runs.
    if item["type"] == "movie":
        local_name = f"movie_{item['tmdb_id']}.jpg"
    else:
        local_name = (
            f"episode_{item['show_tmdb_id']}_"
            f"s{item['season']}e{item['number']}.jpg"
        )
    local_path = os.path.join(BACKDROPS_DIR, local_name)
    if file_ok(local_path):
        new_entry = {"file": local_name}
        return local_path, new_entry

    # A cached miss means TMDB had no usable image last time.
    if entry is not None and entry.get("file") is None and not refresh:
        return None, entry

    if not api_key:
        return None, entry

    try:
        if item["type"] == "movie":
            data = api_get(f"movie/{item['tmdb_id']}", api_key)
            backdrop = data.get("backdrop_path")
            if not backdrop:
                return None, {"file": None}
            download_image(backdrop, local_path)
            return local_path, {"file": local_name}

        # Episodes: prefer the episode still, fall back to the show backdrop.
        data = api_get(
            f"tv/{item['show_tmdb_id']}/season/{item['season']}"
            f"/episode/{item['number']}",
            api_key,
        )
        still = data.get("still_path")
        if still:
            download_image(still, local_path)
            return local_path, {"file": local_name, "source": "still"}

        show_file = get_show_backdrop(
            item["show_tmdb_id"], api_key, show_cache, show_lock
        )
        if show_file:
            return (
                os.path.join(BACKDROPS_DIR, show_file),
                {"file": show_file, "source": "show_backdrop"},
            )
        return None, {"file": None}

    except Exception:
        # Do not cache transient network/API failures as permanent misses.
        return None, entry


# ==============================================================================
# COLLAGE RENDERING
# ==============================================================================
def build_collage(paths, cols, rows, repeat, canvas_width):
    """Creates a grid of 16:9 (cover-cropped) tiles."""
    tile_w = max(1, round(canvas_width / cols))
    tile_h = max(1, round(tile_w * 9 / 16))
    canvas = Image.new(
        "RGB", (tile_w * cols, tile_h * rows), (18, 20, 24)
    )

    total_cells = cols * rows
    if paths:
        if repeat:
            sequence = [paths[i % len(paths)] for i in range(total_cells)]
        else:
            sequence = paths[:total_cells]
    else:
        sequence = []

    tile_cache = {}
    for idx, path in enumerate(sequence):
        r, c = divmod(idx, cols)
        tile = tile_cache.get(path)
        if tile is None:
            try:
                with Image.open(path) as im:
                    im = im.convert("RGB")
                    tile = ImageOps.fit(
                        im,
                        (tile_w, tile_h),
                        method=Image.Resampling.LANCZOS,
                        centering=(0.5, 0.5),
                    )
                tile_cache[path] = tile
            except Exception:
                continue
        canvas.paste(tile, (c * tile_w, r * tile_h))

    return canvas


# ==============================================================================
# CLI ENTRY POINT
# ==============================================================================
def main():
    parser = argparse.ArgumentParser(
        description="Create a TMDB backdrop collage from Trakt watch history"
    )
    parser.add_argument(
        "period_pos", nargs="?", default=None,
        help="Watch period in YYYY or YYYY-MM format (default: all history)",
    )
    parser.add_argument(
        "--period", "-p", "--periode", dest="period_flag", default=None,
        help="Watch period in YYYY or YYYY-MM format (default: all history)",
    )
    parser.add_argument(
        "--size", "-s", type=parse_size, default=(10, 10),
        help="Grid size COLSxROWS (default: 10x10)",
    )
    parser.add_argument(
        "--repeat", "-r", type=parse_bool, default=False,
        help="t = repeat images from #1 to fill the grid; f = leave empty cells (default: f)",
    )
    parser.add_argument(
        "--width", "-w", type=int, default=1920,
        help="Output canvas width in pixels (default: 1920; tiles stay 16:9)",
    )
    parser.add_argument(
        "--output", "-o", default=None,
        help="Output PNG path (default: output/collage-<period>-<COLSxROWS>.png)",
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="Retry items previously cached as having no backdrop",
    )

    args = parser.parse_args()

    cols, rows = args.size
    total_cells = cols * rows
    period = args.period_flag or args.period_pos

    if args.width < 16:
        parser.error("--width must be at least 16 pixels")

    try:
        items = collect_items(period)
    except ValueError as exc:
        parser.error(str(exc))

    period_label = period.strip().replace("/", "-") if period else "all"
    print("=" * 60)
    print(f" BACKDROP COLLAGE: {period_label}")
    print("=" * 60)
    print(f"Grid          : {cols}x{rows} ({total_cells} cells)")
    print(f"Repeat        : {'yes' if args.repeat else 'no'}")
    print(f"Candidates    : {len(items)} unique movies/episodes")

    if not items:
        print("[Warning] No watch history found for this period.")
        print("Place Trakt export JSON files in data/ and try again.")
        return 1

    api_key = get_tmdb_api_key()
    if not api_key:
        print("[Error] TMDB_API_KEY is not set in .env or the environment.")
        return 1

    os.makedirs(BACKDROPS_DIR, exist_ok=True)
    cache = load_cache()
    show_cache = {}
    show_lock = threading.Lock()

    paths = []
    processed = 0

    # Fetch in batches and stop once we have enough unique images.
    for start in range(0, len(items), BATCH_SIZE):
        batch = items[start:start + BATCH_SIZE]
        with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(batch))) as executor:
            results = list(executor.map(
                lambda it: fetch_asset(
                    it, api_key, cache, show_cache, show_lock, args.refresh
                ),
                batch,
            ))

        for item, (path, entry) in zip(batch, results):
            if entry is not None:
                cache[item["key"]] = entry
            if path:
                paths.append(path)

        processed += len(batch)
        print(f"  Fetched {len(paths)}/{total_cells} backdrops "
              f"({processed}/{len(items)} checked)")

        if len(paths) >= total_cells:
            break

    save_cache(cache)

    if not paths:
        print("[Error] No backdrops could be downloaded for these titles.")
        return 1

    if len(paths) < total_cells:
        if args.repeat:
            print(f"[Info] Only {len(paths)} unique backdrop(s); repeating from #1.")
        else:
            print(f"[Info] Only {len(paths)} backdrop(s); "
                  f"{total_cells - len(paths)} cell(s) left empty.")

    img = build_collage(paths, cols, rows, args.repeat, args.width)

    out_path = args.output
    if not out_path:
        suffix = "-repeat" if args.repeat else ""
        out_path = os.path.join(
            OUTPUT_DIR, f"collage-{period_label}-{cols}x{rows}{suffix}.png"
        )

    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    img.save(out_path, "PNG")

    print(f"[OK] Collage saved to: {out_path}")
    print(f"     {img.width}x{img.height} px, "
          f"{min(len(paths), total_cells)} unique backdrop(s)")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
