#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════╗
║         SNAPCHAT STORY DOWNLOADER — TELEGRAM BOT             ║
║         Version 3.1  •  Format & Missing-File Fixes          ║
╚══════════════════════════════════════════════════════════════╝

FIXED IN v3.1:
  • Video format bug: extension now detected from real file bytes
    (magic bytes + Content-Type header) — never mislabels mp4 as jpg
  • Missing items: timestamp fallback chain checks 6 different fields
  • Missing items: URL fallback chain checks mediaUrl, mediaUrl2,
    overlayUrl, snapUrls string, and direct URL keys
  • Deduplication: same URL appearing in stories + spotlights is merged
  • Download: streams response to detect Content-Type before saving
  • All previous v3.0 features retained
"""

import os, sys, json, re, logging, asyncio, requests, time
import zipfile, io, math, pickle, base64
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass, field
from dotenv import load_dotenv

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters,
)
from telegram.error import TelegramError, RetryAfter, TimedOut, Conflict, NetworkError

try:
    import fcntl            # single-instance lock (macOS / Linux)
except ImportError:         # Windows: no lock, bot still runs
    fcntl = None

# ─────────────────────────────────────────────────────────────
# BOOT
# ─────────────────────────────────────────────────────────────
load_dotenv()
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    sys.exit("❌  Set TELEGRAM_BOT_TOKEN in your .env file.")

TELEGRAM_PROXY_URL = (os.getenv("TELEGRAM_PROXY_URL") or "").strip()
TELEGRAM_CONNECT_TIMEOUT = float(os.getenv("TELEGRAM_CONNECT_TIMEOUT", "20"))
TELEGRAM_READ_TIMEOUT = float(os.getenv("TELEGRAM_READ_TIMEOUT", "30"))
TELEGRAM_WRITE_TIMEOUT = float(os.getenv("TELEGRAM_WRITE_TIMEOUT", "30"))
TELEGRAM_POOL_TIMEOUT = float(os.getenv("TELEGRAM_POOL_TIMEOUT", "30"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s │ %(levelname)-8s │ %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)
# httpx logs every Telegram request at INFO — with the bot TOKEN in the URL.
# Keep those out of the console/log files (and cut the 10-second spam).
logging.getLogger("httpx").setLevel(logging.WARNING)
Path("snapchat_downloads").mkdir(exist_ok=True)


def _apply_ptb_updater_slots_compat() -> None:
    """
    Compatibility shim for python-telegram-bot versions where Updater.__slots__
    is missing _Updater__polling_cleanup_cb but __init__ still assigns it.
    """
    try:
        import telegram.ext._applicationbuilder as _ptb_appbuilder
        import telegram.ext._updater as _ptb_updater
    except Exception:
        return

    missing_slot = "_Updater__polling_cleanup_cb"
    slots = getattr(_ptb_updater.Updater, "__slots__", ())
    if missing_slot in slots:
        return

    class _PatchedUpdater(_ptb_updater.Updater):
        __slots__ = tuple(slots) + (missing_slot,)

    _ptb_updater.Updater = _PatchedUpdater
    _ptb_appbuilder.Updater = _PatchedUpdater
    logger.warning(
        "Applied Updater compatibility shim for python-telegram-bot __slots__ bug."
    )

# ─────────────────────────────────────────────────────────────
# CONSTANTS
# ─────────────────────────────────────────────────────────────
ITEMS_PER_PAGE   = 8
MAX_ZIP_PER_FILE = 45       # files per ZIP before splitting
SEND_DELAY       = 0.7      # seconds between Telegram sends
DOWNLOAD_RETRY   = 3
TRACK_INTERVAL   = 300      # seconds between notification checks
AUTO_SEND_MAX    = int(os.getenv("AUTO_SEND_MAX", "25"))  # max snaps auto-sent per alert
FIRST_TRACK_CHECK = 20      # seconds after startup for first check
MAX_HISTORY      = 10       # searches remembered per user

DATA_FILE = Path("bot_data.pkl")
SEP       = "§"             # callback-data separator

# ─────────────────────────────────────────────────────────────
# DATA MODELS
# ─────────────────────────────────────────────────────────────
@dataclass
class SnapContent:
    username:     str
    media_url:    str
    media_type:   int       # 0=image  1=video
    timestamp:    int
    views:        int  = 0
    is_spotlight: bool = False
    alt_urls:     tuple = ()   # extra rendition URLs (higher quality candidates)
    title:        str  = ""    # spotlight title / highlight name (shown in captions)
    snap_id:      str  = ""    # Spotlight id (lets an expired link be refreshed)

@dataclass
class ProfileInfo:
    display_name: str = ""
    bio:          str = ""
    website:      str = ""
    subscribers:  int = 0
    avatar_url:   str = ""
    has_spotlights: bool = False   # Snapchat says the account has Spotlights (even if the web hides them)

@dataclass
class Highlight:
    title:     str
    timestamp: int                 # last update of the highlight
    items:     List[SnapContent]

@dataclass
class UserTrack:
    chat_id:         int
    username:        str
    last_check:      float
    last_story_time: int = 0
    auto_send:       bool = False  # send new snaps straight to the chat
    hl_seen:         Optional[List[str]] = None   # highlight media already known (None = no baseline yet)

@dataclass
class BotStats:
    total_downloads: int = 0
    total_zips:      int = 0
    per_user:        Dict[int, int] = field(default_factory=dict)

# ─────────────────────────────────────────────────────────────
# PERSISTENT STORAGE
# ─────────────────────────────────────────────────────────────
class _RemapMainUnpickler(pickle.Unpickler):
    """Unpickles classes saved as '__main__.X' when the module was imported
    under a different name (Docker, wrappers, tests)."""
    def find_class(self, module, name):
        if module == "__main__":
            module = __name__
        return super().find_class(module, name)

def _load_data() -> Dict:
    if DATA_FILE.exists():
        try:
            with open(DATA_FILE, "rb") as f:
                return _RemapMainUnpickler(f).load()
        except Exception as e:
            logger.warning(f"Could not load data: {e}")
    return {"tracks": {}, "stats": BotStats(), "history": {}}

def _save_data():
    # Write to a temp file and swap it in, so a failed write (e.g. disk full)
    # can never leave bot_data.pkl empty and lose every tracked user.
    tmp = DATA_FILE.with_name(DATA_FILE.name + ".tmp")
    try:
        with open(tmp, "wb") as f:
            pickle.dump(_db, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, DATA_FILE)
    except Exception as e:
        logger.error(f"Save error: {e}")
        try:
            tmp.unlink()
        except OSError:
            pass

_db:          Dict                  = _load_data()
user_tracks:  Dict[str, UserTrack]  = _db.setdefault("tracks",  {})
bot_stats:    BotStats              = _db.setdefault("stats",   BotStats())
user_history: Dict[int, List[str]]  = _db.setdefault("history", {})
# "<chat_id>:<username>" → media keys this chat already received (for "🆕 Only new")
downloaded:   Dict[str, List[str]]  = _db.setdefault("downloaded", {})
MAX_REMEMBERED = 5000   # per chat+user / per tracked highlight baseline
# username → {spotlight id: {url, ts, title, views}} — every Spotlight the bot has seen.
# Snapchat's web profile only lists the most recent ones; this keeps the older ones.
spot_archive: Dict[str, Dict[str, Dict]] = _db.setdefault("spot_archive", {})
MAX_ARCHIVED_SPOTS = 3000   # per account

user_sessions: Dict[int, Dict] = {}
cancel_flags:  Dict[int, bool] = {}

# ─────────────────────────────────────────────────────────────
# CALLBACK HELPERS
# ─────────────────────────────────────────────────────────────
def cb(*parts) -> str:
    raw = SEP.join(str(p) for p in parts)
    return raw[:64] if len(raw.encode()) > 64 else raw

def cb_parts(data: str) -> List[str]:
    return data.split(SEP)

# ─────────────────────────────────────────────────────────────
# FORMAT DETECTION  (from real bytes — never trust JSON media_type alone)
# ─────────────────────────────────────────────────────────────

# Magic byte signatures → extension
_MAGIC: List[Tuple[bytes, str]] = [
    # Video formats
    (b"\x00\x00\x00\x18ftypmp4",  "mp4"),
    (b"\x00\x00\x00\x1cftypmp4",  "mp4"),
    (b"\x00\x00\x00\x20ftypmp4",  "mp4"),
    (b"\x00\x00\x00\x14ftypisom", "mp4"),
    (b"\x00\x00\x00\x18ftypisom", "mp4"),
    (b"\x00\x00\x00\x1cftypisom", "mp4"),
    (b"\x00\x00\x00\x14ftypM4V",  "mp4"),
    (b"\x00\x00\x00\x18ftypM4V",  "mp4"),
    (b"\x66\x74\x79\x70\x69\x73\x6f\x6d", "mp4"),  # ftypisom at offset 4
    (b"\x00\x00\x00",             ""),   # placeholder — mp4 checked below
    (b"\x1a\x45\xdf\xa3",         "webm"),
    (b"\x52\x49\x46\x46",         "avi"),  # RIFF....AVI
    (b"\x30\x26\xb2\x75",         "wmv"),
    (b"\x00\x00\x01\xb3",         "mpeg"),
    (b"\x00\x00\x01\xba",         "mpeg"),
    # Image formats
    (b"\xff\xd8\xff",             "jpg"),
    (b"\x89PNG\r\n\x1a\n",        "png"),
    (b"GIF87a",                   "gif"),
    (b"GIF89a",                   "gif"),
    (b"RIFF",                     "webp"),  # refined below
    (b"\x49\x49\x2a\x00",         "tiff"),
    (b"\x4d\x4d\x00\x2a",         "tiff"),
    (b"\x42\x4d",                 "bmp"),
    (b"WEBP",                     "webp"),
]

_CONTENT_TYPE_MAP = {
    "video/mp4":        "mp4",
    "video/quicktime":  "mp4",
    "video/webm":       "webm",
    "video/x-msvideo":  "avi",
    "video/mpeg":       "mpeg",
    "video/3gpp":       "mp4",
    "video/3gpp2":      "mp4",
    "image/jpeg":       "jpg",
    "image/jpg":        "jpg",
    "image/png":        "png",
    "image/gif":        "gif",
    "image/webp":       "webp",
    "image/bmp":        "bmp",
    "image/tiff":       "tiff",
    "application/octet-stream": "",   # must check bytes
}


def _detect_extension(data: bytes, content_type: str, url: str) -> str:
    """
    Detect the true file extension from:
      1. Magic bytes in the first 32 bytes of the file
      2. Content-Type header
      3. URL path extension (last resort)
    Returns one of: jpg, png, gif, webp, mp4, webm, avi, mpeg, bmp, tiff
    """
    head = data[:32] if len(data) >= 32 else data

    # ── Magic bytes check (most reliable) ──────────────────────────
    # MP4/MOV: ftyp atom can appear at byte 4 or 0
    if len(data) >= 12:
        atom = data[4:8]
        if atom == b"ftyp":
            return "mp4"

    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if head[:4] == b"RIFF" and len(data) >= 12:
        # RIFF....WEBP  or  RIFF....AVI
        chunk = data[8:12]
        if chunk == b"WEBP":
            return "webp"
        if chunk == b"AVI ":
            return "avi"
    if head[:3] in (b"\x00\x00\x01",) and head[3:4] in (b"\xb3", b"\xba"):
        return "mpeg"
    if head[:2] == b"BM":
        return "bmp"

    # ── Content-Type header ─────────────────────────────────────────
    ct = content_type.lower().split(";")[0].strip()
    if ct in _CONTENT_TYPE_MAP and _CONTENT_TYPE_MAP[ct]:
        return _CONTENT_TYPE_MAP[ct]
    if "video" in ct:
        return "mp4"
    if "image" in ct:
        return "jpg"

    # ── URL extension ───────────────────────────────────────────────
    url_path = url.split("?")[0].lower()
    for ext in ("mp4", "mov", "webm", "avi", "jpg", "jpeg", "png", "gif", "webp"):
        if url_path.endswith(f".{ext}"):
            return "jpg" if ext == "jpeg" else ext

    # ── Default fallback ────────────────────────────────────────────
    # If file starts with 0x00 bytes it's almost certainly a video container
    if data[:4] == b"\x00\x00\x00\x00" or (len(data) > 4 and data[4:8] in
                                             (b"ftyp", b"moov", b"mdat", b"free")):
        return "mp4"

    return "jpg"   # safest default for unknown binary


# ─────────────────────────────────────────────────────────────
# SNAPCHAT DOWNLOADER
# ─────────────────────────────────────────────────────────────
class SnapchatDownloader:
    HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/122.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Referer": "https://www.snapchat.com/",
    }

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(self.HEADERS)

    # ── Page fetch ──────────────────────────────────────────────────────────
    def _fetch_json(self, username: str) -> Optional[Dict]:
        for url in [
            f"https://www.snapchat.com/add/{username}/",
            f"https://www.snapchat.com/@{username}/",
        ]:
            try:
                r = self.session.get(url, timeout=25)
                r.raise_for_status()
                html = r.text
                m = re.search(
                    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                    html, re.DOTALL,
                )
                if m:
                    return json.loads(m.group(1))
                m = re.search(
                    r'window\.__INITIAL_STATE__\s*=\s*({.*?});\s*</script>',
                    html, re.DOTALL,
                )
                if m:
                    return json.loads(m.group(1))
                # Current site (Next.js App Router): no __NEXT_DATA__ any more,
                # the data is streamed in self.__next_f.push([...]) scripts.
                rows = self._parse_rsc_payload(html)
                if rows:
                    return {"__rsc__": rows, "__ld__": self._parse_ld_json(html)}
            except Exception as e:
                logger.debug(f"fetch error ({url}): {e}")
        logger.warning(f"No JSON found for @{username}")
        return None

    # ── New page format (React Server Components stream) ────────────────────
    _RSC_PUSH_RE = re.compile(r'self\.__next_f\.push\((\[.*?\])\)</script>', re.DOTALL)
    _RSC_ROW_RE  = re.compile(rb'([0-9a-f]+):')
    # Row tags (React Flight). Length-prefixed rows look like  <id>:<tag><hex len>,<bytes>
    # and are NOT newline-terminated (text "T" + typed-array/binary rows).
    _RSC_LEN_TAGS  = frozenset(b"TAOoUSsLlGgMmV")
    # Other tagged rows (imports "I", hints "H", errors "E", debug "D", …) run to "\n"
    _RSC_LINE_TAGS = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ#rx")

    @classmethod
    def _parse_rsc_payload(cls, html: str) -> List:
        """Decode the RSC stream into the list of its JSON data rows."""
        parts = []
        for chunk in cls._RSC_PUSH_RE.findall(html):
            try:
                arr = json.loads(chunk)
            except ValueError:
                continue
            if len(arr) > 1 and arr[0] == 1 and isinstance(arr[1], str):
                parts.append(arr[1])
        buf = "".join(parts).encode("utf-8")
        rows, i = [], 0
        while i < len(buf):
            m = cls._RSC_ROW_RE.match(buf, i)
            if not m:                                  # not a row start → next line
                j = buf.find(b"\n", i)
                i = len(buf) if j < 0 else j + 1
                continue
            i   = m.end()
            tag = buf[i] if i < len(buf) else -1
            if tag in cls._RSC_LEN_TAGS:               # <tag><hex byte length>,<bytes>
                comma = buf.find(b",", i + 1)
                if comma < 0:
                    break
                try:
                    i = comma + 1 + int(buf[i + 1:comma], 16)
                except ValueError:
                    i = comma + 1
                continue
            j = buf.find(b"\n", i)
            j = len(buf) if j < 0 else j
            raw, i = buf[i:j], j + 1
            if tag in cls._RSC_LINE_TAGS:              # module / hint rows: no data
                continue
            try:
                rows.append(json.loads(raw))
            except ValueError:
                pass
        return rows

    @staticmethod
    def _parse_ld_json(html: str) -> List[Dict]:
        out: List[Dict] = []
        for blk in re.findall(r'<script type="application/ld\+json">(.*?)</script>',
                              html, re.DOTALL):
            try:
                j = json.loads(blk)
            except ValueError:
                continue
            if isinstance(j, dict):
                out.append(j)
            elif isinstance(j, list):
                out.extend(x for x in j if isinstance(x, dict))
        return out

    @staticmethod
    def _ms_to_s(v) -> int:
        try:
            ms = int(v or 0)
        except (TypeError, ValueError):
            return 0
        return ms // 1000 if ms > 1_000_000_000_000 else 0

    @staticmethod
    def _ts_from_snap_id(snap_id) -> int:
        """Snap IDs end in two 8-char base64url blocks holding ms timestamps
        (+ 6 padding chars); the second one is the capture/post time."""
        if not isinstance(snap_id, str) or len(snap_id) < 40:
            return 0
        try:
            ms = int.from_bytes(base64.urlsafe_b64decode(snap_id[-14:-6]), "big")
        except ValueError:
            return 0
        sec = ms // 1000
        return sec if 1_300_000_000 < sec < time.time() + 86400 else 0

    @staticmethod
    def _iter_dicts(rows: List):
        """Every dict nested anywhere in `rows`, in document order."""
        stack = list(reversed(rows))
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                yield o
                stack.extend(reversed(list(o.values())))
            elif isinstance(o, list):
                stack.extend(reversed(o))

    @classmethod
    def _rsc_entries(cls, rows: List) -> List[Dict]:
        """Every object carrying a `playback` dict (live story / highlight / spotlight)."""
        return [o for o in cls._iter_dicts(rows) if isinstance(o.get("playback"), dict)]

    @classmethod
    def _parse_profile_info(cls, data: Dict, username: str) -> ProfileInfo:
        """Display name, bio, website, subscriber count and photo of the profile."""
        rows = data.get("__rsc__") if "__rsc__" in data else [data]
        for o in cls._iter_dicts(rows):
            if (str(o.get("username", "")).lower() == username
                    and ("subscriberCount" in o or "bio" in o)):
                try:
                    subs = int(o.get("subscriberCount") or 0)
                except (TypeError, ValueError):
                    subs = 0
                return ProfileInfo(
                    display_name=str(o.get("title") or o.get("displayName") or ""),
                    bio=str(o.get("bio") or ""),
                    website=str(o.get("websiteUrl") or ""),
                    subscribers=subs,
                    avatar_url=str(o.get("profilePictureUrl") or ""),
                    has_spotlights=bool(o.get("hasSpotlightHighlights")),
                )
        for j in data.get("__ld__") or []:          # SEO fallback
            me = j.get("mainEntity") if j.get("@type") == "ProfilePage" else None
            if isinstance(me, dict):
                return ProfileInfo(display_name=str(me.get("name") or ""),
                                   bio=str(me.get("description") or ""),
                                   avatar_url=str(me.get("image") or ""))
        return ProfileInfo()

    def _parse_rsc(self, data: Dict, username: str
                   ) -> Tuple[List[SnapContent], List[SnapContent], List[Highlight]]:
        stories: List[SnapContent] = []
        spots:   List[SnapContent] = []
        highlights: List[Highlight] = []
        seen = set()

        def _add(bucket, c):
            if c and c.media_url not in seen:
                seen.add(c.media_url)
                bucket.append(c)

        for e in self._rsc_entries(data.get("__rsc__") or []):
            pb   = e["playback"]
            tile = e.get("tile") if isinstance(e.get("tile"), dict) else {}
            kind = pb.get("kind")

            if kind == "spotlight":
                v   = pb.get("video") if isinstance(pb.get("video"), dict) else {}
                url = v.get("videoUrl") or ""
                if not (isinstance(url, str) and url.startswith("http")):
                    continue
                ts = (self._ms_to_s(v.get("uploadTimestampMs"))
                      or self._ms_to_s(e.get("postedAtMs"))
                      or self._ts_from_snap_id(v.get("id")) or int(time.time()))
                views = max(int(tile.get("viewCount") or 0), int(v.get("viewCount") or 0))
                _add(spots, SnapContent(username=username, media_url=url, media_type=1,
                                        timestamp=ts, views=views, is_spotlight=True,
                                        title=str(tile.get("title") or "").strip(),
                                        snap_id=str(v.get("id") or tile.get("id") or "")))

            elif kind == "story":
                href = str(e.get("href") or tile.get("href") or "")
                is_hl = "/highlight/" in href or tile.get("contentType") == "story"
                fallback = (self._ms_to_s(pb.get("dateMs"))
                            or self._ms_to_s(e.get("postedAtMs")) or int(time.time()))
                seq = pb.get("sequence") if isinstance(pb.get("sequence"), dict) else {}
                hl_items: List[SnapContent] = []
                hl_seen = set()
                for item in seq.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    url = item.get("src") or ""
                    if not (isinstance(url, str) and url.startswith("http")):
                        continue
                    c = SnapContent(username=username, media_url=url,
                                    media_type=1 if item.get("kind") == "video" else 0,
                                    timestamp=self._ts_from_snap_id(item.get("id")) or fallback)
                    if not is_hl:
                        _add(stories, c)
                    elif url not in hl_seen:   # a highlight keeps every snap it holds
                        hl_seen.add(url)
                        hl_items.append(c)
                if hl_items:
                    title = str(pb.get("title") or tile.get("title") or "").strip()
                    if not title or title.lower() == username:
                        title = f"Untitled {len(highlights) + 1}"
                    for c in hl_items:
                        c.title = f"⭐ {title}"
                    highlights.append(Highlight(title=title, timestamp=fallback,
                                                items=hl_items))

        # SEO JSON-LD carries spotlight videos too — use it if the stream had none
        if not spots:
            for j in data.get("__ld__") or []:
                url = j.get("contentUrl") or ""
                if j.get("@type") != "VideoObject" or not str(url).startswith("http"):
                    continue
                try:
                    ts = int(datetime.fromisoformat(
                        str(j.get("uploadDate", "")).replace("Z", "+00:00")).timestamp())
                except ValueError:
                    ts = int(time.time())
                _add(spots, SnapContent(username=username, media_url=url, media_type=1,
                                        timestamp=ts, is_spotlight=True,
                                        title=str(j.get("name") or "").strip()))

        stories.sort(key=lambda x: x.timestamp, reverse=True)
        spots.sort(key=lambda x: x.views, reverse=True)
        return stories, spots, highlights

    # ── URL extraction — tries every possible field ─────────────────────────
    @staticmethod
    def _extract_url(snap: Dict, spotlight: bool = False) -> str:
        """
        Try every known URL field in priority order.
        For spotlights, prefer mediaUrl2 which is the watermark-free version.
        Returns the first valid http URL found, or empty string.
        """
        snap_urls = snap.get("snapUrls", {})

        if isinstance(snap_urls, dict):
            # For spotlights: mediaUrl2 is clean, mediaUrl has Snapchat watermark
            # For stories: mediaUrl is fine
            if spotlight:
                priority = ("mediaUrl2", "mediaUrl", "overlayUrl", "url")
            else:
                priority = ("mediaUrl", "mediaUrl2", "overlayUrl", "url")

            for key in priority:
                val = snap_urls.get(key, "")
                if val and isinstance(val, str) and val.startswith("http"):
                    return val
        elif isinstance(snap_urls, str) and snap_urls.startswith("http"):
            return snap_urls

        # Direct top-level URL fields
        for key in ("mediaUrl2", "mediaUrl", "url", "videoUrl", "imageUrl",
                    "overlayUrl", "cdnUrl", "downloadUrl"):
            val = snap.get(key, "")
            if val and isinstance(val, str) and val.startswith("http"):
                return val

        # Nested media objects
        for media_key in ("media", "snapMedia", "content"):
            m = snap.get(media_key, {})
            if isinstance(m, dict):
                for key in ("mediaUrl2", "mediaUrl", "url", "src"):
                    val = m.get(key, "")
                    if val and isinstance(val, str) and val.startswith("http"):
                        return val

        return ""

    # ── ALL rendition URLs in quality-priority order ────────────────────────
    @staticmethod
    def _extract_url_candidates(snap: Dict, spotlight: bool) -> List[str]:
        """
        Every valid http URL found on the snap, best-quality first
        (same priority rules as _extract_url, then the remaining fields).
        """
        keys = (("mediaUrl2", "mediaUrl", "overlayUrl", "url") if spotlight
                else ("mediaUrl", "mediaUrl2", "overlayUrl", "url"))
        snap_urls = snap.get("snapUrls", {})
        out: List[str] = []

        def _add(v):
            if (isinstance(v, str) and v.startswith("http")
                    and v not in out and not any(
                        m in v.lower() for m in ("thumb", "preview", "=low"))):
                out.append(v)

        if isinstance(snap_urls, dict):
            for k in keys:                       _add(snap_urls.get(k, ""))
            for k in snap_urls:                  # anything else that looks real
                if isinstance(k, str) and k not in keys:
                    _add(snap_urls.get(k, ""))
        elif isinstance(snap_urls, str):
            _add(snap_urls)

        for key in ("mediaUrl2", "mediaUrl", "url", "videoUrl", "imageUrl",
                    "overlayUrl", "cdnUrl", "downloadUrl"):
            _add(snap.get(key, ""))

        for media_key in ("media", "snapMedia", "content"):
            m = snap.get(media_key, {})
            if isinstance(m, dict):
                for key in ("mediaUrl2", "mediaUrl", "url", "src"):
                    _add(m.get(key, ""))
        return out

    # ── Best-quality CDN renditions ─────────────────────────────────────────
    # Snapchat CDN URLs look like  …/<mediaId>.<rendition>.IRZXSOY?mo=…
    # ".IRZXSOY" makes the CDN decrypt the file. Measured renditions:
    #   images : 1023 = full resolution (e.g. 1242×2208)  ·  400 = 720×1280 (highlights)
    #   videos : 27 = 540p spotlight  ·  1034/1322 = 480p  — stories only exist at 480p,
    #            so videos keep the page's own rendition (already the best one).
    # Profile photos go through an image proxy  …/aps/bolt/<base64 url>._RS0,90_FMjpeg
    # whose base64 part is the original full-size photo.
    _CDN_MEDIA_RE  = re.compile(r"^(https://[^?#]+/[A-Za-z0-9_-]{15,})\.(\d+)(\.[A-Z]{4,})(?:\?.*)?$")
    _BOLT_PROXY_RE = re.compile(r"/aps/bolt/([A-Za-z0-9_\-=]+)\._")

    @classmethod
    def hq_urls(cls, url: str, media_type: int) -> List[str]:
        """Download candidates, best quality first, ending with the original URL."""
        out: List[str] = []
        m = cls._BOLT_PROXY_RE.search(url)
        if m:
            b64 = m.group(1)
            try:
                inner = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)).decode()
            except (ValueError, UnicodeDecodeError):
                inner = ""
            if inner.startswith("https://"):
                out.append(inner)
            out.append(re.sub(r"_RS0,\d+_", "_RS0,1080_", url))
        elif media_type == 0:
            m = cls._CDN_MEDIA_RE.match(url)
            if m and m.group(2) != "1023":
                out.append(f"{m.group(1)}.1023{m.group(3)}")
        out.append(url)
        return list(dict.fromkeys(out))

    # ── Higher-quality URL variants for one URL ─────────────────────────────
    @staticmethod
    def _quality_variants(url: str) -> List[str]:
        """
        Derive possible higher-bitrate renditions from CDN quality markers.
        Only used when they actually return MORE bytes than the original.
        """
        swaps = (
            ("/low/",  "/high/"),  ("_low.",  "_high."),  ("-low.", "-high."),
            ("low_",   "high_"),   ("=low",   "=high"),
        )
        out: List[str] = []
        for a, b in swaps:
            if a in url:
                v = url.replace(a, b)
                if v not in out:
                    out.append(v)
        return out

    # ── Timestamp extraction — tries every known field ──────────────────────
    @staticmethod
    def _extract_timestamp(snap: Dict) -> int:
        """
        Try every known timestamp field.
        Returns epoch int, or 0 if none found.
        """
        def _unwrap(v) -> int:
            if isinstance(v, dict):
                return int(v.get("value", v.get("low", 0)) or 0)
            try:
                return int(v or 0)
            except (TypeError, ValueError):
                return 0

        for key in (
            "timestampInSec", "captureTimeSecs", "postedTimestampSecs",
            "createTimestamp", "timestamp", "startTimeSecs",
            "snapTimestamp", "publishedAt",
        ):
            ts = _unwrap(snap.get(key, 0))
            if ts > 0:
                return ts

        # millisecond timestamps → convert to seconds
        for key in ("timestampMs", "createTimestampMs", "captureTimeMs"):
            raw = _unwrap(snap.get(key, 0))
            if raw > 1_000_000_000_000:   # definitely ms
                return raw // 1000
            if raw > 1_000_000_000:       # already seconds
                return raw

        return 0

    # ── media_type detection from JSON ──────────────────────────────────────
    @staticmethod
    def _extract_media_type(snap: Dict) -> int:
        """
        Returns 0 (image) or 1 (video) based on JSON hints.
        NOTE: this is only a HINT — final type is confirmed from bytes after download.
        """
        mt = snap.get("snapMediaType", snap.get("mediaType", snap.get("contentType", -1)))
        if isinstance(mt, int) and mt in (0, 1):
            return mt
        if isinstance(mt, str):
            mt_lower = mt.lower()
            if "video" in mt_lower:
                return 1
            if "image" in mt_lower or "photo" in mt_lower:
                return 0
        # Infer from URL extension
        url = snap.get("mediaUrl", "") or ""
        if any(url.lower().endswith(ext) for ext in (".mp4", ".mov", ".webm", ".avi")):
            return 1
        return 0   # default to image

    # ── Snap extractor ──────────────────────────────────────────────────────
    @staticmethod
    def _extract_snap(snap: Dict, username: str, spotlight: bool) -> Optional["SnapContent"]:
        cands = SnapchatDownloader._extract_url_candidates(snap, spotlight)
        url = cands[0] if cands else ""
        if not url:
            # legacy fallback in case candidates found nothing
            url = SnapchatDownloader._extract_url(snap, spotlight=spotlight)
        if not url:
            return None

        ts = SnapchatDownloader._extract_timestamp(snap)
        if ts == 0:
            # Use current time as fallback so the item isn't silently dropped
            ts = int(time.time())
            logger.debug(f"No timestamp for snap, using now: {url[:60]}")

        return SnapContent(
            username=username,
            media_url=url,
            media_type=SnapchatDownloader._extract_media_type(snap),
            timestamp=ts,
            views=int(snap.get("viewCount", snap.get("views", 0)) or 0),
            is_spotlight=spotlight,
            alt_urls=tuple(cands[1:]) if len(cands) > 1 else (),
        )

    # ── Story parser ────────────────────────────────────────────────────────
    def _parse_stories(self, data: Dict, username: str) -> List[SnapContent]:
        out  = []
        seen = set()
        try:
            pp    = data.get("props", {}).get("pageProps", {})
            story = pp.get("story") or {}
            snaps = story.get("snapList") or story.get("snaps") or []

            # Also check userProfile.publicStories for some account types
            user_profile = pp.get("userProfile") or {}
            pub = user_profile.get("publicStories") or {}
            extra_snaps = pub.get("snapList") or []

            for s in list(snaps) + list(extra_snaps):
                c = self._extract_snap(s, username, False)
                if c and c.media_url not in seen:
                    seen.add(c.media_url)
                    out.append(c)

            out.sort(key=lambda x: x.timestamp, reverse=True)
        except Exception as e:
            logger.error(f"parse_stories: {e}")
        return out

    # ── Spotlight parser ────────────────────────────────────────────────────
    def _parse_spotlights(self, data: Dict, username: str) -> List[SnapContent]:
        out  = []
        seen = set()
        try:
            pp       = data.get("props", {}).get("pageProps", {})
            sections: List[Dict] = []

            sh = pp.get("spotlightHighlights")
            if isinstance(sh, list):   sections.extend(sh)
            elif isinstance(sh, dict): sections.append(sh)

            for item in pp.get("curatedHighlights", []):
                if not isinstance(item, dict): continue
                if item.get("$case") == "spotlightHighlights":
                    inner = item.get("spotlightHighlights", [])
                    sections.extend(inner if isinstance(inner, list) else [inner])
                elif "snapList" in item:
                    sections.append(item)

            # Some profiles store spotlights directly under userProfile
            user_profile = pp.get("userProfile") or {}
            for key in ("spotlightHighlights", "highlights"):
                extra = user_profile.get(key)
                if isinstance(extra, list):
                    sections.extend(extra)
                elif isinstance(extra, dict):
                    sections.append(extra)

            for sec in sections:
                if not isinstance(sec, dict): continue
                for snap in sec.get("snapList", []):
                    c = self._extract_snap(snap, username, True)
                    if c and c.media_url not in seen:
                        seen.add(c.media_url)
                        out.append(c)

            out.sort(key=lambda x: x.views, reverse=True)
        except Exception as e:
            logger.error(f"parse_spotlights: {e}")
        return out

    # ── Public API ──────────────────────────────────────────────────────────
    def get_profile(self, username: str) -> Dict:
        """Everything public on a profile:
        {'stories', 'spotlights', 'highlights', 'info': ProfileInfo}"""
        data = self._fetch_json(username)
        if not data:
            return {"stories": [], "spotlights": [], "highlights": [], "info": ProfileInfo()}
        highlights: List[Highlight] = []
        if "__rsc__" in data:
            stories, spotlights, highlights = self._parse_rsc(data, username)
        else:   # old page format: highlights are mixed into spotlights
            stories    = self._parse_stories(data, username)
            spotlights = self._parse_spotlights(data, username)

        # Cross-dedup: remove any spotlight URL already in stories
        story_urls = {s.media_url for s in stories}
        spotlights = [sp for sp in spotlights if sp.media_url not in story_urls]

        logger.info(f"@{username}: {len(stories)} stories, {len(spotlights)} spotlights, "
                    f"{len(highlights)} highlights")
        return {"stories": stories, "spotlights": spotlights, "highlights": highlights,
                "info": self._parse_profile_info(data, username)}

    # ── Single Spotlight from a shared link ─────────────────────────────────
    # The website lists only the Spotlights Snapchat chooses to publish on a
    # profile page, but each Spotlight's own page (the app's Share → Copy link)
    # carries its video.
    _SPOT_LINK_RE  = re.compile(
        r"snapchat\.com/(?:@([A-Za-z0-9._-]+)/|p/[A-Za-z0-9-]+/)?spotlight/([A-Za-z0-9_-]{20,})", re.I)
    _SHORT_LINK_RE = re.compile(
        r"(?:https?://)?(?:t\.snapchat\.com|(?:www\.)?snapchat\.com/t)/[A-Za-z0-9_-]+", re.I)

    def resolve_link(self, text: str) -> str:
        """Expand a snapchat.com/t/… (or t.snapchat.com/…) short link to its target URL."""
        m = self._SHORT_LINK_RE.search(text or "")
        if not m:
            return text
        url = m.group(0) if m.group(0).lower().startswith("http") else "https://" + m.group(0)
        try:
            return self.session.get(url, timeout=20, allow_redirects=True).url
        except requests.RequestException as e:
            logger.debug(f"short link {url}: {e}")
            return text

    def get_spotlight(self, link: str) -> Optional[SnapContent]:
        """The video of one Spotlight, from its share link (None if Snapchat withholds it)."""
        m = self._SPOT_LINK_RE.search(link or "")
        if not m:
            return None
        sid = m.group(2)
        try:
            html = self.session.get(f"https://www.snapchat.com/spotlight/{sid}", timeout=25).text
        except requests.RequestException as e:
            logger.warning(f"spotlight {sid[:20]}…: {e}")
            return None
        title, ld_url, ld_user, ld_ts = "", "", "", 0
        for j in self._parse_ld_json(html):
            if j.get("@type") == "VideoObject" and sid in f"{j.get('url', '')} {j.get('embedUrl', '')}":
                title  = str(j.get("name") or "").strip()
                ld_url = str(j.get("contentUrl") or "")
                ld_user = str((j.get("creator") or {}).get("alternateName") or "")
                try:
                    ld_ts = int(datetime.fromisoformat(
                        str(j.get("uploadDate", "")).replace("Z", "+00:00")).timestamp())
                except ValueError:
                    ld_ts = 0
                break
        for o in self._iter_dicts(self._parse_rsc_payload(html)):
            if sid in (o.get("id"), o.get("rawSnapId")) and str(o.get("videoUrl", "")).startswith("http"):
                try:
                    views = int(o.get("viewCount") or 0)
                except (TypeError, ValueError):
                    views = 0
                return SnapContent(
                    username=str(o.get("postingUsername") or m.group(1) or ld_user or "spotlight").lower(),
                    media_url=o["videoUrl"], media_type=1, views=views, is_spotlight=True,
                    timestamp=(self._ms_to_s(o.get("uploadTimestampMs")) or ld_ts
                               or self._ts_from_snap_id(sid) or int(time.time())),
                    title=title, snap_id=sid)
        if ld_url.startswith("http"):
            return SnapContent(username=(m.group(1) or ld_user or "spotlight").lower(),
                               media_url=ld_url, media_type=1, is_spotlight=True,
                               timestamp=ld_ts or self._ts_from_snap_id(sid) or int(time.time()),
                               title=title, snap_id=sid)
        return None

    def get_full(self, username: str
                 ) -> Tuple[List[SnapContent], List[SnapContent], List[Highlight]]:
        """Stories, spotlights and saved highlights of a public profile."""
        p = self.get_profile(username)
        return p["stories"], p["spotlights"], p["highlights"]

    def get_all(self, username: str) -> Tuple[List[SnapContent], List[SnapContent]]:
        stories, spotlights, _ = self.get_full(username)
        return stories, spotlights

    @staticmethod
    def filter_recent(stories: List[SnapContent], hours: int = 24) -> List[SnapContent]:
        cutoff = time.time() - hours * 3600
        return sorted([s for s in stories if s.timestamp >= cutoff],
                      key=lambda x: x.timestamp, reverse=True)

    # ── Download — identical mechanism for BOTH images and videos ─────────────
    def download_file(self, content: SnapContent) -> Optional[Tuple[bytes, str]]:
        """
        Downloads any media (image or video) using the EXACT same code path.
        No special-casing by media type — bytes are bytes.

        Returns (file_bytes, correct_extension) where extension is detected
        from the actual file bytes (magic bytes) + Content-Type header.
        Returns None on all retry failures.
        """
        # Use a fresh session per download to avoid any connection-level state
        # that might differ between images and videos
        dl_headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "identity",   # no compression — get raw bytes
            "Referer": "https://www.snapchat.com/",
            "Origin": "https://www.snapchat.com",
        }

        # ── HIGH-QUALITY candidate ladder ────────────────────────────────
        # 1) primary URL (already the clean/highest-priority rendition)
        # 2) alternate rendition URLs stored on the item (in priority order)
        #    → first success wins, so watermark-free preference is preserved
        # 3) derived quality-marker variants ("/low/"→"/high/" etc.)
        #    → accepted ONLY if they return MORE bytes than current best
        alts = list(getattr(content, "alt_urls", ()) or ())
        # best known CDN rendition first (full-res image / original photo), then the page URL
        urls: List[str] = self.hq_urls(content.media_url, content.media_type)
        for u in alts:
            if u and u not in urls:
                urls.append(u)
        upgrades: List[str] = []
        for u in list(urls):
            for v in self._quality_variants(u):
                if v not in urls and v not in upgrades:
                    upgrades.append(v)

        def _fetch_one(u: str) -> Optional[Tuple[bytes, str]]:
            for attempt in range(1, DOWNLOAD_RETRY + 1):
                try:
                    # stream=False: load the entire file into memory at once.
                    r = requests.get(
                        u,
                        headers=dl_headers,
                        timeout=60,       # generous timeout for large videos
                        stream=False,
                        allow_redirects=True,
                    )
                    if 400 <= r.status_code < 500 and r.status_code not in (408, 429):
                        # not there (e.g. a rendition this snap doesn't have) — retrying won't help
                        logger.debug(f"HTTP {r.status_code} for {u[:80]}")
                        return None
                    r.raise_for_status()
                    data = r.content
                    if not data or len(data) < 16:
                        raise ValueError(
                            f"Response too small: {len(data) if data else 0} bytes")
                    ct = r.headers.get("Content-Type", "")
                    return data, ct
                except Exception as e:
                    logger.warning(
                        f"Download attempt {attempt}/{DOWNLOAD_RETRY} failed: {e}")
                    if attempt < DOWNLOAD_RETRY:
                        time.sleep(2 * attempt)
            return None

        best_data: Optional[bytes] = None
        best_ct: str = ""
        best_url: str = ""

        # Phase 1 — priority URLs, first success wins
        for u in urls:
            got = _fetch_one(u)
            if got is not None:
                best_data, best_ct, best_url = got[0], got[1], u
                break

        # A remembered Spotlight's link may have expired — get a fresh one from its page
        if best_data is None and content.is_spotlight and getattr(content, "snap_id", ""):
            fresh = self.get_spotlight(f"https://www.snapchat.com/spotlight/{content.snap_id}")
            if fresh is not None and fresh.media_url not in urls:
                got = _fetch_one(fresh.media_url)
                if got is not None:
                    best_data, best_ct, best_url = got[0], got[1], fresh.media_url
                    content.media_url = fresh.media_url

        if best_data is None:
            logger.error(f"All {DOWNLOAD_RETRY} attempts failed: "
                         f"{content.media_url[:80]}")
            return None

        # Phase 2 — optional higher-bitrate upgrades (strictly larger only)
        for v in upgrades:
            try:
                r = requests.get(v, headers=dl_headers, timeout=60,
                                 stream=False, allow_redirects=True)
                if r.status_code == 200 and r.content and len(r.content) > len(best_data):
                    logger.info(f"Quality upgrade: {len(best_data):,} → "
                                f"{len(r.content):,} bytes")
                    best_data = r.content
                    best_ct = r.headers.get("Content-Type", "")
                    best_url = v
            except Exception:
                continue   # upgrade is optional — keep what we have

        ext = _detect_extension(best_data, best_ct, best_url)
        logger.debug(
            f"Downloaded {len(best_data):,} bytes  ext={ext}  url={best_url[:80]}"
        )
        return best_data, ext

# ─────────────────────────────────────────────────────────────
# UTILITIES
# ─────────────────────────────────────────────────────────────
def make_filename(c: SnapContent, ext: str = "") -> str:
    """ext should come from _detect_extension() on real bytes, not JSON media_type.

    Format: username_date  →  e.g. john_2026-08-23.mp4
    Kept short so 'Save to Gallery' / 3-dot download shows a clean
    username_date name on web + Android + iOS (Files).
    """
    dt = datetime.fromtimestamp(c.timestamp)
    if not ext:
        ext = "jpg" if c.media_type == 0 else "mp4"
    return f"{c.username}_{dt.strftime('%Y-%m-%d')}.{ext}"

def human_age(ts: int) -> str:
    d = int(time.time() - ts)
    if d < 3600:  return f"{d//60}m ago"
    if d < 86400: return f"{d//3600}h ago"
    return f"{d//86400}d ago"

def progress_bar(done: int, total: int, width: int = 14) -> str:
    if total == 0: return "░" * width
    filled = round(width * done / total)
    return "█" * filled + "░" * (width - filled)

def record_dl(chat_id: int, count: int = 1):
    bot_stats.total_downloads += count
    bot_stats.per_user[chat_id] = bot_stats.per_user.get(chat_id, 0) + count

_MEDIA_ID_RE = re.compile(r"/([A-Za-z0-9_-]{15,})(?:\.\d+)?(?:\.[A-Z]{4,})?(?:\?|$)")

def media_key(url: str) -> str:
    """Stable id of a snap's media (same for every rendition / signed query)."""
    m = _MEDIA_ID_RE.search(url or "")
    return m.group(1) if m else (url or "").split("?")[0]

def remember(store: List[str], keys) -> List[str]:
    """Append new keys (keeping order) and cap the list at MAX_REMEMBERED."""
    have = set(store)
    for k in keys:
        if k not in have:
            have.add(k)
            store.append(k)
    del store[:-MAX_REMEMBERED]
    return store

def mark_downloaded(chat_id: int, username: str, items: List[SnapContent]):
    remember(downloaded.setdefault(f"{chat_id}:{username}", []),
             (media_key(c.media_url) for c in items))

def not_downloaded(chat_id: int, username: str, items: List[SnapContent]) -> List[SnapContent]:
    have = set(downloaded.get(f"{chat_id}:{username}", ()))
    return [c for c in items if media_key(c.media_url) not in have]

def add_history(chat_id: int, username: str):
    h = user_history.setdefault(chat_id, [])
    if username in h: h.remove(username)
    h.insert(0, username)
    user_history[chat_id] = h[:MAX_HISTORY]

def filter_items(items: List[SnapContent], ftype: str) -> List[SnapContent]:
    if ftype == "img": return [i for i in items if i.media_type == 0]
    if ftype == "vid": return [i for i in items if i.media_type == 1]
    return items

def _highlight_for_kind(sess: Dict, kind: str) -> Optional[Highlight]:
    """kind 'hl<N>' → the N-th saved highlight of the session."""
    hls = sess.get("highlights") or []
    if kind.startswith("hl") and kind[2:].isdigit() and int(kind[2:]) < len(hls):
        return hls[int(kind[2:])]
    return None

def all_highlight_items(sess: Dict) -> List[SnapContent]:
    return [c for h in sess.get("highlights") or [] for c in h.items]

def everything(sess: Dict) -> List[SnapContent]:
    return sess["stories"] + sess["spotlights"] + all_highlight_items(sess)

def pool_for_kind(sess: Dict, kind: str) -> List[SnapContent]:
    if kind == "allstories":                       # Stories tab: current + every saved story
        return sess["stories"] + all_highlight_items(sess)
    if kind == "hlall":
        return all_highlight_items(sess)
    if kind.startswith("hl"):
        h = _highlight_for_kind(sess, kind)
        return h.items if h else []
    return sess[{"stories": "stories", "recent": "recent", "spots": "spotlights"}[kind]]

def md_safe(text: str) -> str:
    """Drop characters that break Telegram's legacy Markdown (for use inside *bold*)."""
    return re.sub(r"[*_`\[\]]", "", text or "")

def md_escape(text: str) -> str:
    """Backslash-escape legacy-Markdown characters (for use OUTSIDE *bold*/_italic_)."""
    return re.sub(r"([_*`\[])", r"\\\1", text or "")

def kind_label(sess: Dict, kind: str) -> str:
    if kind == "allstories":
        return "stories"
    if kind == "hlall":
        return "saved stories"
    if kind.startswith("hl"):
        h = _highlight_for_kind(sess, kind)
        return f"saved story '{md_safe(h.title)}'" if h else "saved story"
    return {"stories": "current story", "recent": "recent",
            "spots": "spotlights"}.get(kind, kind)

def archive_spotlights(username: str, spots: List[SnapContent]) -> None:
    """Remember every Spotlight seen on a profile (call from the event loop only)."""
    arch = spot_archive.setdefault(username, {})
    for c in spots:
        if c.snap_id:
            arch[c.snap_id] = {"url": c.media_url, "ts": c.timestamp,
                               "title": c.title, "views": c.views}
    if len(arch) > MAX_ARCHIVED_SPOTS:
        for sid in sorted(arch, key=lambda k: arch[k]["ts"])[:len(arch) - MAX_ARCHIVED_SPOTS]:
            del arch[sid]

def remembered_spotlights(username: str, current: List[SnapContent]) -> List[SnapContent]:
    """Spotlights the bot saw before that the profile page no longer lists."""
    live = {c.snap_id for c in current} | {media_key(c.media_url) for c in current}
    out = []
    for sid, a in spot_archive.get(username, {}).items():
        if sid in live or media_key(a["url"]) in live:
            continue
        out.append(SnapContent(username=username, media_url=a["url"], media_type=1,
                               timestamp=a["ts"], views=a.get("views", 0), is_spotlight=True,
                               title=a.get("title", ""), snap_id=sid))
    return out

def make_session(chat_id: int, username: str, profile: Dict) -> Dict:
    """profile = SnapchatDownloader.get_profile(username)"""
    archive_spotlights(username, profile["spotlights"])
    older = remembered_spotlights(username, profile["spotlights"])
    sess = {
        "username":   username,
        "stories":    profile["stories"],
        "recent":     SnapchatDownloader.filter_recent(profile["stories"]),
        "spotlights": profile["spotlights"] + older,
        "spot_live":  len(profile["spotlights"]),   # listed on the profile right now
        "spot_older": len(older),                   # remembered from earlier visits
        "highlights": profile["highlights"],
        "info":       profile.get("info") or ProfileInfo(),
        "spot_sort":  "views",
        "chat_id":    chat_id,
    }
    sort_spotlights(sess, "views")
    return sess

def has_content(profile: Dict) -> bool:
    return bool(profile["stories"] or profile["spotlights"] or profile["highlights"])

def sort_spotlights(sess: Dict, mode: str):
    """mode 'views' (most viewed first) or 'new' (newest first) — sorts in place."""
    sess["spot_sort"] = mode
    key = (lambda x: x.timestamp) if mode == "new" else (lambda x: x.views)
    sess["spotlights"].sort(key=key, reverse=True)

def fmt_count(n: int) -> str:
    for div, suf in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= div:
            return f"{n / div:.1f}".rstrip("0").rstrip(".") + suf
    return str(n)

def media_caption(item: SnapContent, head: str) -> str:
    """Plain-text caption: '<head>' plus the spotlight title / highlight name."""
    if item.title:
        t = item.title if len(item.title) <= 200 else item.title[:199] + "…"
        return f"{head}\n{t}"
    return head

async def _edit(target, text: str, markup=None):
    kw = dict(text=text, parse_mode="Markdown", reply_markup=markup)
    if hasattr(target, "edit_message_text"):
        await target.edit_message_text(**kw)
    else:
        await target.edit_text(**kw)

async def _toast(query, text: str, show_alert: bool = False):
    """Pop-up for a button press. The router already answered the press and
    Telegram accepts one answer only, so alerts fall back to a chat message."""
    try:
        await query.answer(text, show_alert=show_alert)
    except TelegramError:
        if show_alert and query.message is not None:
            await safe_send(query.message.reply_text, text)

async def safe_send(func, *args, **kwargs):
    for attempt in range(4):
        try:
            return await func(*args, **kwargs)
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
        except (TimedOut, TelegramError) as e:
            logger.warning(f"Send error attempt {attempt}: {e}")
            await asyncio.sleep(3)
    return None


_VIDEO_EXTS = {"mp4", "webm", "avi", "mov", "mpeg", "wmv"}


async def send_media_file(
    message,
    data: bytes,
    filename: str,
    ext: str,
    caption: str = "",
) -> bool:
    """
    Send media using the correct Telegram method:
      • Videos (mp4/webm/…) → reply_document — keeps filename everywhere
      • Images              → reply_document — raw file, preserves filename
      • Unknown / other     → reply_document — raw file, always preserves filename

    IMPORTANT: the Telegram Bot API strips the filename from video messages
    (reply_video). Result: "Save to Gallery" / 3-dot download renames the file
    to video_<date>.mp4 and on mobile long-press there is no reliable Download
    option. Documents ALWAYS carry their filename — web download, Android and
    iOS all save exactly as username_…_date.ext, and long-press always offers
    Save/Download.

    reply_video is kept ONLY as an automatic fallback if the document send fails.
    """
    buf = io.BytesIO(data)
    buf.name = filename   # Telegram reads .name for the filename

    if ext in _VIDEO_EXTS:
        # Primary: document with content-type detection DISABLED.
        # Without this flag Telegram auto-embeds mp4 docs as playable media and
        # mobile "Save to Gallery" renames them. As a strict file card the
        # 3-dot / Save flow ALWAYS stores the exact username_date filename.
        result = await safe_send(
            message.reply_document,
            document=buf,
            filename=filename,
            caption=f"{caption}\n📎 {filename}",
            disable_content_type_detection=True,
            write_timeout=120,
            read_timeout=120,
        )
        if result:
            return True
        # Fallback 1: normal embedded document (playable, name usually kept)
        buf.seek(0)
        result = await safe_send(
            message.reply_document,
            document=buf,
            filename=filename,
            caption=f"{caption}\n📎 {filename}",
            write_timeout=120,
            read_timeout=120,
        )
        if result:
            return True
        # Fallback 2: native video message (inline playback, but no filename)
        buf.seek(0)
        result = await safe_send(
            message.reply_video,
            video=buf,
            filename=filename,
            caption=caption + "\n_(sent as video — filename not guaranteed)_",
            supports_streaming=True,
            write_timeout=120,
            read_timeout=120,
        )
        return result is not None

    # Images — send as photo for inline preview
    if ext in ("jpg", "jpeg", "png", "webp"):
        buf_doc = io.BytesIO(data)
        buf_doc.name = filename
        result = await safe_send(
            message.reply_document,
            document=buf_doc,
            filename=filename,
            caption=caption,
        )
        return result is not None

    # Everything else as document
    result = await safe_send(
        message.reply_document,
        document=buf,
        filename=filename,
        caption=caption,
    )
    return result is not None

# ─────────────────────────────────────────────────────────────
# MENU BUILDERS
# ─────────────────────────────────────────────────────────────
async def show_main_menu(target, username: str, sess: Dict):
    s  = len(sess["stories"])
    r  = len(sess["recent"])
    sp = len(sess["spotlights"])
    hls = sess.get("highlights") or []
    hn  = sum(len(h.items) for h in hls)
    chat_id = sess["chat_id"]
    track   = user_tracks.get(f"{chat_id}:{username}")
    auto    = bool(track and getattr(track, "auto_send", False))

    if not track:
        status = "🔕 _Alerts off_"
    elif auto:
        status = "🔔 *Alerts ON* (new + saved stories)\n📨 *Auto-send ON*"
    else:
        status = "🔔 *Alerts ON* (new + saved stories)\n_auto-send off_"
    story_tiles = (1 if s else 0) + len(hls)     # what Snapchat's Stories tab shows

    # "Only new" — what this chat hasn't received from this account yet
    got_before = f"{chat_id}:{username}" in downloaded
    fresh      = len(not_downloaded(chat_id, username, everything(sess))) if got_before else 0

    info: ProfileInfo = sess.get("info") or ProfileInfo()
    card = []
    who = []
    if info.display_name:
        who.append(f"👤 {md_escape(info.display_name)}")
    if info.subscribers:
        who.append(f"👥 {fmt_count(info.subscribers)} subscribers")
    if who:
        card.append("  •  ".join(who))
    if info.bio:
        bio = " ".join(info.bio.split())
        card.append(f"📝 {md_escape(bio if len(bio) <= 160 else bio[:159] + '…')}")
    if info.website:
        card.append(f"🔗 {md_escape(info.website)}")

    text = (
        f"👻 *@{username}*\n"
        + ("\n".join(card) + "\n" if card else "")
        + f"{'─' * 28}\n"
        f"🔴 Current story →  `{s}` snap{'s' if s != 1 else ''}\n"
        f"⭐ Saved stories →  `{len(hls)}`  ({hn} snap{'s' if hn != 1 else ''})\n"
        f"🕐 Recent 24h    →  `{r}`\n"
        f"🔥 Spotlights     →  `{sp}`"
        + ("  _(in app only — tap for help)_" if sp == 0 and info.has_spotlights else "")
        + (f"  _(incl. {sess['spot_older']} older remembered)_" if sess.get("spot_older") else "")
        + f"\n{'─' * 28}\n"
        f"{status}"
    )
    story_snaps = s + hn
    kbd = [
        [
            InlineKeyboardButton(
                f"📖 Stories — {story_tiles} stor{'y' if story_tiles == 1 else 'ies'}  •  "
                f"{story_snaps} snap{'s' if story_snaps != 1 else ''}",
                callback_data=cb("stab", username, 1)),
        ],
        [
            InlineKeyboardButton(f"🕐 Recent ({r})",     callback_data=cb("menu", username, "recent",  1, "all")),
            InlineKeyboardButton(f"🔥 Spotlights ({sp})", callback_data=cb("menu", username, "spots", 1, "all")),
        ],
        [
            InlineKeyboardButton("📥 Download ALL",   callback_data=cb("dlall", username, "all", "all")),
            InlineKeyboardButton("🗜️ ZIP Everything", callback_data=cb("zipall", username)),
        ],
        [
            InlineKeyboardButton("🖼️ Images Only",  callback_data=cb("dlall", username, "all", "img")),
            InlineKeyboardButton("🎥 Videos Only",  callback_data=cb("dlall", username, "all", "vid")),
        ],
    ]
    if got_before:
        kbd.append([InlineKeyboardButton(
            f"🆕 Only new since last download ({fresh})" if fresh
            else "✅ You already have everything",
            callback_data=cb("dlall", username, "new", "all") if fresh else cb("noop"))])
    kbd += [
        [
            InlineKeyboardButton("🔔 Track" if not track else "🔕 Untrack",
                                 callback_data=cb("toggletrack", username)),
            InlineKeyboardButton("🔄 Refresh",      callback_data=cb("refresh", username)),
        ],
    ]
    if track:
        kbd.append([InlineKeyboardButton(
            "📨 Auto-send: ON  (tap to turn off)" if auto else "📨 Auto-send new stories: OFF",
            callback_data=cb("toggleauto", username))])
    last = []
    if info.avatar_url:
        last.append(InlineKeyboardButton("🖼️ Profile photo", callback_data=cb("pfp", username)))
    last.append(InlineKeyboardButton("🔍 New Search", callback_data=cb("newsearch")))
    kbd.append(last)
    await _edit(target, text, InlineKeyboardMarkup(kbd))


async def show_stories_tab(query, username: str, sess: Dict, page: int):
    """Snapchat-style Stories tab: the current story first, then every saved story."""
    stories = sess["stories"]
    hls     = sess.get("highlights") or []
    back    = InlineKeyboardButton("🔙 Back", callback_data=cb("back", username))

    rows: List[Tuple[str, str]] = []                    # (button text, callback data)
    if stories:
        n = len(stories)
        rows.append((f"🔴 Current story  •  {n} snap{'s' if n != 1 else ''}  •  "
                     f"{human_age(stories[0].timestamp)}",
                     cb("menu", username, "stories", 1, "all")))
    for i, h in enumerate(hls):
        title = h.title if len(h.title) <= 22 else h.title[:21] + "…"
        n     = len(h.items)
        rows.append((f"⭐ {title}  •  {n} snap{'s' if n != 1 else ''}  •  "
                     f"{datetime.fromtimestamp(h.timestamp):%Y-%m-%d}",
                     cb("menu", username, f"hl{i}", 1, "all")))

    if not rows:
        await _edit(query,
                    f"📖 *Stories — @{username}*\n\nNo public stories right now.\n\n"
                    "_Snapchat deletes a story after 24h unless the user saves it "
                    "to their profile — saved ones appear here._",
                    InlineKeyboardMarkup([[back]]))
        return

    total_pages = max(1, math.ceil(len(rows) / ITEMS_PER_PAGE))
    page  = max(1, min(page, total_pages))
    start = (page - 1) * ITEMS_PER_PAGE
    total_snaps = len(stories) + sum(len(h.items) for h in hls)

    text = (f"📖 *Stories — @{username}*\n"
            f"{'🔴 Current story' if stories else 'No current story'}  •  "
            f"⭐ {len(hls)} saved  •  {total_snaps} snaps"
            + (f"  •  Page {page}/{total_pages}" if total_pages > 1 else "")
            + "\n\n_Tap a story to browse or download it_")
    kbd = [[InlineKeyboardButton(t, callback_data=c)]
           for t, c in rows[start: start + ITEMS_PER_PAGE]]
    if total_pages > 1:
        nav = []
        if page > 1:
            nav.append(InlineKeyboardButton("◀️", callback_data=cb("stab", username, page - 1)))
        nav.append(InlineKeyboardButton(f" {page}/{total_pages} ", callback_data=cb("noop")))
        if page < total_pages:
            nav.append(InlineKeyboardButton("▶️", callback_data=cb("stab", username, page + 1)))
        kbd.append(nav)
    kbd.append([
        InlineKeyboardButton(f"📥 Download all {total_snaps}",
                             callback_data=cb("dlall", username, "allstories", "all")),
        InlineKeyboardButton("🗜️ ZIP all", callback_data=cb("zip", username, "allstories", "all")),
    ])
    kbd.append([back])
    await _edit(query, text, InlineKeyboardMarkup(kbd))


async def show_list_menu(query, username: str, sess: Dict,
                         kind: str, page: int, ftype: str):
    is_hl    = kind.startswith("hl")
    in_stories_tab = is_hl or kind == "stories"     # opened from the Stories tab
    back_btn = InlineKeyboardButton(
        "🔙 Back", callback_data=cb("stab", username, 1) if in_stories_tab else cb("back", username))
    pool = filter_items(pool_for_kind(sess, kind), ftype)
    if not pool:
        if ftype != "all":
            msg = f"❌ No {kind_label(sess, kind)} for this filter."
        elif kind == "spots" and (sess.get("info") or ProfileInfo()).has_spotlights:
            msg = (f"🔥 @{md_escape(username)} *has Spotlights*, but Snapchat only shows them "
                   "inside the app — its website lists 0 for this profile, so no downloader "
                   "can see them in the list.\n\n"
                   "💡 *Get one anyway:* in the Snapchat app open the Spotlight → *Share* → "
                   "*Copy link*, then paste the link here.")
        elif kind == "spots":
            msg = (f"🔥 @{md_escape(username)} hasn't posted any Spotlights.\n\n"
                   "_Nothing is missing — Snapchat shows 0 Spotlights on this profile._")
        else:
            msg = f"❌ No {kind_label(sess, kind)} right now."
        await _edit(query, msg, InlineKeyboardMarkup([[back_btn]]))
        return

    total_pages = max(1, math.ceil(len(pool) / ITEMS_PER_PAGE))
    page        = max(1, min(page, total_pages))
    start       = (page - 1) * ITEMS_PER_PAGE
    page_items  = pool[start: start + ITEMS_PER_PAGE]

    if is_hl:
        h     = _highlight_for_kind(sess, kind)
        icon  = "⭐"
        label = f"Saved story: {md_safe(h.title)}" if h else "Saved stories"
    else:
        icon  = {"stories": "🔴", "recent": "🕐", "spots": "🔥"}[kind]
        label = {"stories": "Current story", "recent": "Recent", "spots": "Spotlights"}[kind]
    flabel = {"all": "All", "img": "🖼️ Images", "vid": "🎥 Videos"}[ftype]

    text = (
        f"{icon} *{label} — @{username}*\n"
        f"Filter: {flabel}  •  {len(pool)} items  •  Page {page}/{total_pages}"
        + (f"\n{sess.get('spot_live', 0)} on the profile now + {sess['spot_older']} older "
           "the bot remembered" if kind == "spots" and sess.get("spot_older") else "")
        + ("\n_Missing one you see in the app? Paste its Spotlight link here._"
           if kind == "spots" else "")
    )

    kbd = []
    for i, item in enumerate(page_items):
        idx   = start + i
        icon  = "🖼️" if item.media_type == 0 else "🎥"
        age   = human_age(item.timestamp)
        dt    = datetime.fromtimestamp(item.timestamp).strftime("%m/%d %H:%M")
        views = f"  👀{item.views:,}" if item.is_spotlight and item.views else ""
        kbd.append([InlineKeyboardButton(
            f"{idx+1}. {icon} {dt}  {age}{views}",
            callback_data=cb("dl1", username, kind, idx),
        )])

    # Pagination row
    nav = []
    if page > 1:
        nav.append(InlineKeyboardButton("◀️", callback_data=cb("menu", username, kind, page-1, ftype)))
    nav.append(InlineKeyboardButton(f" {page}/{total_pages} ", callback_data=cb("noop")))
    if page < total_pages:
        nav.append(InlineKeyboardButton("▶️", callback_data=cb("menu", username, kind, page+1, ftype)))
    if nav:
        kbd.append(nav)

    # Filter row
    kbd.append([
        InlineKeyboardButton("🌐 All",    callback_data=cb("menu", username, kind, 1, "all")),
        InlineKeyboardButton("🖼️ Images", callback_data=cb("menu", username, kind, 1, "img")),
        InlineKeyboardButton("🎥 Videos", callback_data=cb("menu", username, kind, 1, "vid")),
    ])
    if kind == "spots":
        newest = sess.get("spot_sort") == "new"
        kbd.append([InlineKeyboardButton(
            "🔀 Sorted: 🆕 Newest  (tap for 👀 Most viewed)" if newest
            else "🔀 Sorted: 👀 Most viewed  (tap for 🆕 Newest)",
            callback_data=cb("sortspots", username, ftype))])
    # Action row — downloads ALL items (entire pool, not just the page)
    kbd.append([
        InlineKeyboardButton(f"📥 Download ALL {len(pool)}",
                             callback_data=cb("dlall", username, kind, ftype)),
        InlineKeyboardButton("🗜️ ZIP All",
                             callback_data=cb("zip",   username, kind, ftype)),
    ])
    kbd.append([back_btn])

    await _edit(query, text, InlineKeyboardMarkup(kbd))

# ─────────────────────────────────────────────────────────────
# DOWNLOAD ENGINE  (downloads EVERY item — no page cap)
# ─────────────────────────────────────────────────────────────
async def download_all_and_send(query, items: List[SnapContent],
                                username: str, label: str, chat_id: int):
    if not items:
        await _edit(query, f"❌ No {label} to download.")
        return

    total = len(items)
    dl    = SnapchatDownloader()
    done  = failed = 0
    cancel_flags[chat_id] = False

    cancel_kbd = InlineKeyboardMarkup([[
        InlineKeyboardButton("🛑 Cancel", callback_data=cb("cancel", username))
    ]])

    prog_msg = await query.edit_message_text(
        f"📥 *Starting download of {total} {label}…*\n\n"
        f"`{'░' * 14}` 0%  (0/{total})\n\n"
        "_Each file is sent as it downloads_",
        parse_mode="Markdown",
        reply_markup=cancel_kbd,
    )
    last_edit = 0.0

    for idx, item in enumerate(items):
        # Cancel check
        if cancel_flags.get(chat_id):
            skipped = total - idx
            await prog_msg.edit_text(
                f"🛑 *Cancelled!*\n\n"
                f"✅ Sent:    {done}\n"
                f"❌ Failed:  {failed}\n"
                f"⏭️ Skipped: {skipped}",
                parse_mode="Markdown",
            )
            cancel_flags.pop(chat_id, None)
            record_dl(chat_id, done)
            _save_data()
            return

        result_tuple = await asyncio.to_thread(dl.download_file, item)

        if result_tuple:
            data, ext = result_tuple
            fname = make_filename(item, ext)
            icon  = "🎥" if ext in _VIDEO_EXTS else "🖼️"
            cap   = media_caption(item, f"{icon} {idx+1}/{total}  •  @{username}")
            ok    = await send_media_file(query.message, data, fname, ext, cap)
            done  += 1 if ok else 0
            if ok:
                mark_downloaded(chat_id, username, [item])
            if not ok:
                failed += 1
        else:
            failed += 1

        # Update progress every 2 s or on final item
        now = time.time()
        if now - last_edit >= 2 or idx == total - 1:
            last_edit = now
            completed = done + failed
            bar = progress_bar(completed, total)
            pct = round(100 * completed / total)
            try:
                await prog_msg.edit_text(
                    f"📥 *Downloading {label}…*\n\n"
                    f"`{bar}` {pct}%  ({completed}/{total})\n"
                    f"✅ {done} sent   ❌ {failed} failed",
                    parse_mode="Markdown",
                    reply_markup=cancel_kbd,
                )
            except Exception:
                pass

        await asyncio.sleep(SEND_DELAY)

    record_dl(chat_id, done)
    _save_data()
    cancel_flags.pop(chat_id, None)

    icon = "✅" if failed == 0 else "⚠️"
    await prog_msg.edit_text(
        f"{icon} *Download complete!*\n\n"
        f"📦 Total:    `{total}`\n"
        f"✅ Sent:     `{done}`\n"
        f"❌ Failed:   `{failed}`\n"
        f"👤 User:    @{md_escape(username)}",
        parse_mode="Markdown",
    )


async def zip_and_send(query, items: List[SnapContent],
                       username: str, label: str, chat_id: int):
    if not items:
        await _edit(query, f"❌ No {label} to ZIP.")
        return

    total    = len(items)
    num_zips = math.ceil(total / MAX_ZIP_PER_FILE)
    dl       = SnapchatDownloader()

    await query.edit_message_text(
        f"🗜️ *Building ZIP for {total} {label}…*\n"
        f"{'Will create ' + str(num_zips) + ' archives (split by 45).' if num_zips > 1 else 'One archive.'}\n\n"
        "_Please wait…_",
        parse_mode="Markdown",
    )

    for z in range(num_zips):
        chunk  = items[z * MAX_ZIP_PER_FILE: (z + 1) * MAX_ZIP_PER_FILE]
        buf    = io.BytesIO()
        added  = failed = 0
        zlabel = f"part{z+1}of{num_zips}" if num_zips > 1 else "all"

        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            used_names = set()
            for item in chunk:
                result_tuple = await asyncio.to_thread(dl.download_file, item)
                if result_tuple:
                    data, ext = result_tuple
                    fname = make_filename(item, ext)
                    # keep username_date format unique inside the archive
                    stem, dot, suffix = fname.rpartition(".")
                    n = 2
                    while fname in used_names:
                        fname = f"{stem}_{n}.{suffix}"
                        n += 1
                    used_names.add(fname)
                    zf.writestr(fname, data)
                    added += 1
                    mark_downloaded(chat_id, username, [item])
                else:
                    failed += 1

        if added == 0:
            continue

        buf.seek(0)
        safe_label = re.sub(r"[^\w.-]+", "_", label).strip("_")[:40] or "items"
        fname = (
            f"{username}_{safe_label}"
            f"_{zlabel}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
        )
        cap = (
            f"🗜️ @{username} — {label}\n"
            f"Part {z+1}/{num_zips}  •  {added} files"
            + (f"  ❌ {failed} failed" if failed else "")
        )
        await safe_send(query.message.reply_document,
                        document=buf, filename=fname, caption=cap)
        bot_stats.total_zips += 1

    record_dl(chat_id, total)
    _save_data()
    await query.edit_message_text(
        f"✅ *ZIP complete!*\n\n"
        f"📦 {total} files  •  {num_zips} archive(s) sent\n"
        f"👤 @{md_escape(username)}",
        parse_mode="Markdown",
    )

# ─────────────────────────────────────────────────────────────
# COMMAND HANDLERS
# ─────────────────────────────────────────────────────────────
HELP_TEXT = """
📱 *SNAPCHAT DOWNLOADER v3.0*

━━━━━━━━━━━━━━━━━━━━━━━
🔹 *BROWSE MODE*
Just send a username — full menu with pagination, filters
━━━━━━━━━━━━━━━━━━━━━━━
⚡ *QUICK COMMANDS*
`/dl user`      — download all content
`/recent user`  — last 24h stories only
`/spot user`    — spotlights only
`/zip user`     — ZIP everything
Add a number for only the newest ones:
`/recent user 5` • `/spot user 3` • `/dl user 10`
📖 *Stories* tab = current story + every saved
story on the profile (just like Snapchat)
🆕 *Only new*: button skips what you already got
🔗 You can also paste a snapchat.com profile link
🔥 *Spotlight link* (app: Share → Copy link) —
paste it to download that Spotlight
━━━━━━━━━━━━━━━━━━━━━━━
🔔 *TRACKING*
`/track user`   — alert on new stories AND
                  new snaps in saved stories
`/autosend user` — also send them straight
                  to this chat (toggle)
`/checknow`     — check tracked users now
`/untrack user` — stop tracking
`/mytracks`     — list tracked users
`/export`       — export tracked users as JSON file
`/import`       — import: attach the JSON/txt file,
                  or `/import user1 user2 …`
`/testnotify`   — send a test notification now
━━━━━━━━━━━━━━━━━━━━━━━
📊 *INFO*
`/stats`    — download statistics
`/history`  — recent searches
`/help`     — this message
━━━━━━━━━━━━━━━━━━━━━━━
🎞️ *Quality:* best Snapchat serves — full-res
photos, 480–540p videos, 1080px profile photo
📁 *File names:* `user_2024-01-15.jpg`
"""

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    kbd = InlineKeyboardMarkup([[
        InlineKeyboardButton("📖 How to use", callback_data=cb("showhelp")),
        InlineKeyboardButton("📊 My Stats",   callback_data=cb("mystats")),
    ]])
    await update.message.reply_text(
        "👻 *Welcome to Snapchat Downloader!*\n\n"
        "Send any public Snapchat username to browse & download.\n\n"
        "Example: `jackjohnson` or `snapchat`",
        parse_mode="Markdown",
        reply_markup=kbd,
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode="Markdown")

async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    my = bot_stats.per_user.get(chat_id, 0)
    await update.message.reply_text(
        "📊 *Download Statistics*\n\n"
        f"👤 Your downloads:   `{my}`\n"
        f"🌍 Global downloads: `{bot_stats.total_downloads}`\n"
        f"🗜️ ZIPs created:     `{bot_stats.total_zips}`\n"
        f"👥 Users served:     `{len(bot_stats.per_user)}`",
        parse_mode="Markdown",
    )

async def history_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    h = user_history.get(chat_id, [])
    if not h:
        await update.message.reply_text("📭 No search history yet.")
        return
    lines = ["🕘 *Recent Searches:*\n"]
    kbd   = []
    for i, u in enumerate(h, 1):
        lines.append(f"{i}. `{u}`")
        kbd.append([InlineKeyboardButton(f"🔍 @{u}", callback_data=cb("reopen", u))])
    await update.message.reply_text(
        "\n".join(lines), parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(kbd),
    )

async def cleanup_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_sessions.pop(update.effective_chat.id, None)
    await update.message.reply_text("✅ Session cleared!")

# ── Resolve username from command ──────────────────────────
async def _parse_cmd_username(update: Update, cmd: str) -> Optional[str]:
    parts = update.message.text.split(None, 1)
    u = extract_username(parts[1]) if len(parts) > 1 else ""
    if len(u) < 3:
        await update.message.reply_text(f"❌ Usage: /{cmd} username")
        return None
    return u

def _cmd_limit(update: Update) -> Optional[int]:
    """Optional count after the username: '/recent user 5' → 5 (newest 5 only)."""
    parts = update.message.text.split()
    if len(parts) >= 3 and parts[2].isdigit() and int(parts[2]) > 0:
        return int(parts[2])
    return None

def newest(items: List[SnapContent], n: Optional[int]) -> List[SnapContent]:
    if not n:
        return items
    return sorted(items, key=lambda x: x.timestamp, reverse=True)[:n]

async def _fetch_for_cmd(update: Update, username: str):
    """→ (stories, spotlights, highlight snaps)"""
    msg = await update.message.reply_text(f"🔍 Fetching @{username}…")
    dl  = SnapchatDownloader()
    s, sp, hls = await asyncio.to_thread(dl.get_full, username)
    await msg.delete()
    return s, sp, [c for h in hls for c in h.items]

# ── Helper: send items using a progress message ─────────────
async def _quick_send(update: Update, items: List[SnapContent],
                      username: str, label: str):
    chat_id = update.effective_chat.id
    total   = len(items)
    dl      = SnapchatDownloader()
    done    = failed = 0
    cancel_flags[chat_id] = False

    prog = await update.message.reply_text(
        f"📥 *{label}* — {total} items\n`{'░'*14}` 0%",
        parse_mode="Markdown",
    )
    last_edit = 0.0

    for idx, item in enumerate(items):
        if cancel_flags.get(chat_id):
            break
        result_tuple = await asyncio.to_thread(dl.download_file, item)
        if result_tuple:
            data, ext = result_tuple
            fname = make_filename(item, ext)
            icon  = "🎥" if ext in _VIDEO_EXTS else "🖼️"
            ok    = await send_media_file(
                update.message, data, fname, ext,
                media_caption(item, f"{icon} {idx+1}/{total}  •  @{username}"),
            )
            done += 1 if ok else 0
            if ok:
                mark_downloaded(chat_id, username, [item])
            else:
                failed += 1
        else:
            failed += 1

        now = time.time()
        if now - last_edit >= 2 or idx == total - 1:
            last_edit = now
            completed = done + failed
            bar = progress_bar(completed, total)
            pct = round(100 * completed / total)
            try:
                await prog.edit_text(
                    f"📥 *{label}…*\n`{bar}` {pct}% ({completed}/{total})\n"
                    f"✅ {done}  ❌ {failed}",
                    parse_mode="Markdown",
                )
            except Exception:
                pass
        await asyncio.sleep(SEND_DELAY)

    record_dl(chat_id, done)
    _save_data()
    cancel_flags.pop(chat_id, None)
    await prog.edit_text(
        f"✅ *Done!*  {done}/{total} sent  •  @{md_escape(username)}",
        parse_mode="Markdown",
    )

async def quick_dl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await _parse_cmd_username(update, "dl")
    if not u: return
    n = _cmd_limit(update)
    stories, spots, hl_items = await _fetch_for_cmd(update, u)
    items = newest(stories + spots + hl_items, n)
    if not items:
        await update.message.reply_text(f"❌ No content for @{u}")
        return
    add_history(update.effective_chat.id, u)
    await _quick_send(update, items, u, f"Newest {len(items)} items" if n else "Downloading all")

async def quick_recent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await _parse_cmd_username(update, "recent")
    if not u: return
    n = _cmd_limit(update)
    stories, _, _ = await _fetch_for_cmd(update, u)
    recent = newest(SnapchatDownloader.filter_recent(stories or []), n)
    if not recent:
        await update.message.reply_text(f"❌ No recent stories for @{u}")
        return
    await _quick_send(update, recent, u,
                      f"Newest {len(recent)} recent stories" if n else "Recent 24h stories")

async def quick_spot(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await _parse_cmd_username(update, "spot")
    if not u: return
    n = _cmd_limit(update)
    _, spots, _ = await _fetch_for_cmd(update, u)
    spots = newest(spots, n)
    if not spots:
        await update.message.reply_text(f"❌ No spotlights for @{u}")
        return
    await _quick_send(update, spots, u, f"Newest {len(spots)} spotlights" if n else "Spotlights")

async def quick_zip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await _parse_cmd_username(update, "zip")
    if not u: return
    n = _cmd_limit(update)
    stories, spots, hl_items = await _fetch_for_cmd(update, u)
    items = newest(stories + spots + hl_items, n)
    if not items:
        await update.message.reply_text(f"❌ No content for @{u}")
        return

    prog = await update.message.reply_text(f"🗜️ Building ZIP for @{u}…")

    class _FakeQuery:
        message = update.message
        async def edit_message_text(self, *a, **kw):
            await prog.edit_text(*a, **kw)

    await zip_and_send(_FakeQuery(), items, u, "all", update.effective_chat.id)

# ── Tracking ───────────────────────────────────────────────
async def track_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await _parse_cmd_username(update, "track")
    if not u: return
    chat_id = update.effective_chat.id
    key = f"{chat_id}:{u}"
    if key in user_tracks:
        await update.message.reply_text(f"ℹ️ Already tracking @{u}")
        return
    msg = await update.message.reply_text(f"🔍 Checking @{u}…")
    if await _start_tracking(chat_id, u) is None:
        await msg.edit_text(f"❌ @{u} has no public content.")
        return
    await msg.edit_text(
        f"🔔 *Now tracking @{u}!*\n"
        f"You'll be notified about new stories and new snaps in saved stories.\n"
        f"Get them sent automatically: /autosend {md_escape(u)}\n\n"
        f"Stop with: /untrack {md_escape(u)}",
        parse_mode="Markdown",
    )

async def untrack_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await _parse_cmd_username(update, "untrack")
    if not u: return
    key = f"{update.effective_chat.id}:{u}"
    if key in user_tracks:
        del user_tracks[key]
        _save_data()
        await update.message.reply_text(f"🔕 Stopped tracking @{u}")
    else:
        await update.message.reply_text(f"❌ Not tracking @{u}")

def render_mytracks(chat_id: int) -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    mine = [t for t in user_tracks.values() if t.chat_id == chat_id]
    if not mine:
        return "📭 No tracked users.\nUse /track username", None
    lines = ["🔔 *Tracked Users:*", "_📨 = new stories are auto-sent here_\n"]
    kbd   = []
    for t in mine:
        auto = getattr(t, "auto_send", False)
        lines.append(f"• @{md_escape(t.username)}{'  📨' if auto else ''}  "
                     f"_(checked {human_age(int(t.last_check))})_")
        kbd.append([
            InlineKeyboardButton(f"📥 @{t.username}", callback_data=cb("reopen", t.username)),
            InlineKeyboardButton("📨 ON" if auto else "📨 OFF",
                                 callback_data=cb("autotrack", t.username)),
            InlineKeyboardButton("🗑️", callback_data=cb("removetrack", t.username)),
        ])
    return "\n".join(lines), InlineKeyboardMarkup(kbd)

async def mytracks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text, markup = render_mytracks(update.effective_chat.id)
    await update.message.reply_text(text, parse_mode="Markdown", reply_markup=markup)

async def _start_tracking(chat_id: int, username: str, auto_send: bool = False,
                          profile: Optional[Dict] = None) -> Optional[UserTrack]:
    """Track `username` for this chat, with baselines so existing stories and
    highlights don't alert. `profile` = get_profile() result or a session (fetched
    if None). Returns None when the profile has no public content."""
    if profile is None:
        profile = await asyncio.to_thread(SnapchatDownloader().get_profile, username)
        if not has_content(profile):
            return None
    stories = profile.get("stories") or []
    hl_keys = [media_key(c.media_url) for h in profile.get("highlights") or [] for c in h.items]
    track = UserTrack(chat_id=chat_id, username=username, last_check=time.time(),
                      last_story_time=stories[0].timestamp if stories else 0,
                      auto_send=auto_send, hl_seen=remember([], hl_keys))
    user_tracks[f"{chat_id}:{username}"] = track
    _save_data()
    return track

async def autosend_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = await _parse_cmd_username(update, "autosend")
    if not u: return
    chat_id = update.effective_chat.id
    track   = user_tracks.get(f"{chat_id}:{u}")
    if track is None:
        msg   = await update.message.reply_text(f"🔍 Checking @{u}…")
        track = await _start_tracking(chat_id, u, auto_send=True)
        if track is None:
            await msg.edit_text(f"❌ @{u} has no public content.")
            return
        await msg.edit_text(
            f"🔔📨 *Now tracking @{u} with auto-send ON*\n"
            f"New stories (and new snaps in saved stories) will be sent straight to this chat "
            f"(up to {AUTO_SEND_MAX} per alert).\n\n"
            f"Turn off: /autosend {md_escape(u)}  •  Stop tracking: /untrack {md_escape(u)}",
            parse_mode="Markdown")
        return
    track.auto_send = not getattr(track, "auto_send", False)
    _save_data()
    await update.message.reply_text(
        f"📨 Auto-send for @{md_escape(u)}: *{'ON' if track.auto_send else 'OFF'}*\n"
        + ("New stories (and new snaps in saved stories) will be sent straight to this chat."
           if track.auto_send else "You'll still get a notification with an Open button."),
        parse_mode="Markdown")

async def checknow_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Run the tracking check for this chat's accounts right now."""
    from types import SimpleNamespace
    chat_id = update.effective_chat.id
    mine = [t for t in user_tracks.values() if t.chat_id == chat_id]
    if not mine:
        await update.message.reply_text("📭 No tracked users.\nUse /track username")
        return
    if _get_track_lock().locked():
        await update.message.reply_text(
            "⏳ A check is already running — any alerts will arrive in a moment.")
        return
    msg = await update.message.reply_text(
        f"🔍 Checking {len(mine)} tracked account{'s' if len(mine) != 1 else ''} now…")
    checked, hits = await check_new_stories(SimpleNamespace(bot=context.bot), only_chat=chat_id)
    await msg.edit_text(
        f"✅ Checked {checked} account{'s' if checked != 1 else ''} — "
        + (f"{hits} with new stories (alerts sent)." if hits
           else "nothing new right now."))

# ── Export / Import tracked users ──────────────────────────
MAX_IMPORT = 100

def _parse_usernames_text(text: str) -> List[str]:
    """Extract clean usernames from free-form text (newlines, spaces, commas)."""
    out, seen = [], set()
    for tok in re.split(r"[\s,;]+", text or ""):
        u = tok.strip().lstrip("@").lower()
        if len(u) >= 3 and re.fullmatch(r"[a-z0-9._-]+", u) and u not in seen:
            seen.add(u)
            out.append(u)
    return out

async def _process_track_import(chat_id: int, usernames: List[str], progress_cb=None):
    """
    Add usernames to tracking with a proper story baseline.
    Returns (added, no_content, skipped):
      added      — [(username, newest_story_ts)] successfully tracked
      no_content — [username] profile has no public content (not added)
      skipped    — [username] already tracked or fetch error
    """
    added, no_content, skipped = [], [], []
    total = len(usernames)
    for i, u in enumerate(usernames, 1):
        key = f"{chat_id}:{u}"
        if key in user_tracks:
            skipped.append(u)
        else:
            try:
                track = await _start_tracking(chat_id, u)
                if track is not None:
                    added.append((u, track.last_story_time))
                else:
                    no_content.append(u)
            except Exception as e:
                logger.warning(f"Import @{u} failed: {e}")
                skipped.append(u)
        if progress_cb and (i % 5 == 0 or i == total):
            try:
                await progress_cb(
                    f"📥 Importing… {i}/{total}\n"
                    f"✅ {len(added)} added  •  🚫 {len(no_content)} none  •  "
                    f"⏭️ {len(skipped)} skipped")
            except Exception:
                pass
        await asyncio.sleep(0.3)
    _save_data()
    return added, no_content, skipped

async def export_tracks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    mine = [t for t in user_tracks.values() if t.chat_id == chat_id]
    if not mine:
        await update.message.reply_text("📭 No tracked users to export.\nUse /track username")
        return
    payload = {
        "type": "snapbot_tracks",
        "version": 1,
        "exported": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(mine),
        "tracks": [{"username": t.username} for t in mine],
    }
    buf = io.BytesIO(json.dumps(payload, indent=2).encode("utf-8"))
    fname = f"snapbot_tracks_{datetime.now():%Y%m%d_%H%M%S}.json"
    buf.name = fname
    await update.message.reply_document(
        document=buf,
        filename=fname,
        caption=(f"📤 *Exported {len(mine)} tracked user(s)*\n"
                 f"Attach this file to `/import` to restore."),
        parse_mode="Markdown",
    )

async def import_tracks_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    usernames: List[str] = []

    doc = update.message.document
    if doc is not None:
        if (doc.file_size or 0) > 200_000:
            await update.message.reply_text("❌ File too large (max 200 KB).")
            return
        tg_file = await doc.get_file()
        raw = bytes(await tg_file.download_as_bytearray())
        text = raw.decode("utf-8", "ignore")
        parsed = None
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                lst = data.get("tracks") or data.get("users") or []
            elif isinstance(data, list):
                lst = data
            else:
                lst = []
            names = [x.get("username") if isinstance(x, dict) else str(x) for x in lst]
            parsed = "\n".join(names)
        except json.JSONDecodeError:
            parsed = text   # plain-text list, one username per line
        usernames = _parse_usernames_text(parsed or "")
    else:
        usernames = _parse_usernames_text(" ".join(context.args or []))

    if not usernames:
        await update.message.reply_text(
            "❌ No usernames found.\n\n"
            "• Attach a `.json`/`.txt` file to `/import`, or\n"
            "• `/import user1 user2 user3`"
        )
        return

    if len(usernames) > MAX_IMPORT:
        await update.message.reply_text(
            f"⚠️ {len(usernames)} found — importing first {MAX_IMPORT}.")
        usernames = usernames[:MAX_IMPORT]

    prog = await update.message.reply_text(
        f"📥 Importing {len(usernames)} user(s)…")
    added, no_content, skipped = await _process_track_import(
        chat_id, usernames,
        progress_cb=lambda txt: prog.edit_text(txt),
    )

    lines = ["✅ *Import complete!*", ""]
    if added:
        lines.append(f"➕ Added & verified: `{len(added)}`")
        for u, ts in added:
            age = f"  _(last story {human_age(ts)})_" if ts else ""
            lines.append(f"   • @{md_escape(u)}{age}")
    if no_content:
        lines.append(f"\n🚫 No public content (not added): `{len(no_content)}`")
        lines.append("`" + " ".join("@" + u for u in no_content[:20]) + "`")
    if skipped:
        lines.append(f"\n⏭️ Skipped (already tracked / failed): `{len(skipped)}`")
        lines.append("`" + " ".join("@" + u for u in skipped[:20]) + "`")
    await prog.edit_text("\n".join(lines), parse_mode="Markdown")

async def testnotify_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    app     = context.application
    mine    = [t for t in user_tracks.values() if t.chat_id == chat_id]

    # Send a real notification-style message so they see exactly what it looks like
    uname = mine[0].username if mine else None
    kbd = (InlineKeyboardMarkup([[
        InlineKeyboardButton(f"📥 Open @{uname}", callback_data=cb("reopen", uname))
    ]]) if uname else None)
    await update.message.reply_text(
        f"🔔 *TEST NOTIFICATION*\n"
        f"@{uname or 'example_user'} posted 1 new story!\n\n"
        f"Real notifications look exactly like this 👆",
        parse_mode="Markdown",
        reply_markup=kbd,
    )

    jq = app.job_queue
    mode = ("✅ JobQueue" if jq is not None else "⚠️ fallback loop") + \
           f" every {TRACK_INTERVAL}s"
    await update.message.reply_text(
        "🧪 *Diagnostics*\n"
        f"• Scheduler: `{mode}`\n"
        f"• Bot process: `{app.running}`\n"
        f"• Your tracked users: `{len(mine)}`\n\n"
        "If you received the TEST message above, delivery works.\n"
        "You'll get a real one when a tracked user posts a NEW story "
        "(checked every 5 min).",
        parse_mode="Markdown",
    )

# ─────────────────────────────────────────────────────────────
# USERNAME MESSAGE HANDLER
# ─────────────────────────────────────────────────────────────
_PROFILE_LINK_RE = re.compile(r"snapchat\.com/(?:add/|@)([A-Za-z0-9._-]+)", re.I)

def extract_username(text: str) -> str:
    """Username from plain text, '@name', or a snapchat.com/add/… or /@… profile link."""
    text = (text or "").strip()
    m = _PROFILE_LINK_RE.search(text)
    name = m.group(1) if m else (text.split() or [""])[0]
    return name.strip().lstrip("@").rstrip("/").lower()

async def handle_spotlight_link(update: Update, link: str):
    """Download one Spotlight from its share link."""
    chat_id = update.effective_chat.id
    msg  = await update.message.reply_text("🔥 Fetching Spotlight…")
    dl   = SnapchatDownloader()
    item = await asyncio.to_thread(dl.get_spotlight, link)
    if item is None:
        await msg.edit_text(
            "❌ Snapchat doesn't serve this Spotlight on the web — it may be private, "
            "removed, or limited to the app. There's no public copy to download.")
        return
    result = await asyncio.to_thread(dl.download_file, item)
    if not result:
        await msg.edit_text("❌ Download failed — the video may have expired. Try again later.")
        return
    data, ext = result
    views = f"  •  👀 {fmt_count(item.views)}" if item.views else ""
    cap   = media_caption(item, f"🔥 Spotlight  •  @{item.username}  •  "
                                f"{datetime.fromtimestamp(item.timestamp):%Y-%m-%d}{views}")
    if await send_media_file(update.message, data, make_filename(item, ext), ext, cap):
        mark_downloaded(chat_id, item.username, [item])
        record_dl(chat_id)
        _save_data()
        await msg.edit_text(f"✅ Spotlight from @{item.username} sent!")
    else:
        await msg.edit_text("❌ Couldn't send the file to Telegram. Try again.")


async def handle_username(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    if "snapchat.com" in text.lower():
        if SnapchatDownloader._SHORT_LINK_RE.search(text):           # snapchat.com/t/… share link
            text = await asyncio.to_thread(SnapchatDownloader().resolve_link, text)
        if SnapchatDownloader._SPOT_LINK_RE.search(text):            # a single Spotlight
            await handle_spotlight_link(update, text)
            return
    username = extract_username(text)
    if len(username) < 3:
        await update.message.reply_text("❌ Username too short (min 3 chars).")
        return
    if not re.fullmatch(r"[a-z0-9._-]+", username):
        await update.message.reply_text(
            "❌ That doesn't look like a Snapchat username.\n"
            "Send a username like `jackjohnson` or a snapchat.com profile link.",
            parse_mode="Markdown")
        return

    chat_id = update.effective_chat.id
    msg     = await update.message.reply_text(f"🔍 Searching @{username}…")

    try:
        profile = await asyncio.to_thread(SnapchatDownloader().get_profile, username)
    except Exception as e:
        await msg.edit_text(f"❌ Error: {str(e)[:100]}")
        return

    if not has_content(profile):
        await msg.edit_text(
            f"❌ No public content for *@{username}*\n\n"
            "• Check the username is correct\n"
            "• Profile must be public\n"
            "• Stories must not have expired",
            parse_mode="Markdown",
        )
        return

    add_history(chat_id, username)
    sess = make_session(chat_id, username, profile)   # also remembers its Spotlights
    user_sessions[chat_id] = sess
    _save_data()
    await show_main_menu(msg, username, sess)

# ─────────────────────────────────────────────────────────────
# CALLBACK ROUTER
# ─────────────────────────────────────────────────────────────
async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query   = update.callback_query
    await query.answer()

    chat_id = update.effective_chat.id
    parts   = cb_parts(query.data)
    action  = parts[0]

    def get_sess(username: str) -> Optional[Dict]:
        s = user_sessions.get(chat_id)
        return s if s and s.get("username") == username else None

    # ── Noop ────────────────────────────────────────────
    if action == "noop":
        return

    # ── Inline help / stats ─────────────────────────────
    if action == "showhelp":
        await query.edit_message_text(
            HELP_TEXT, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Back", callback_data=cb("backhome"))
            ]]),
        )
        return

    if action == "mystats":
        my = bot_stats.per_user.get(chat_id, 0)
        await query.edit_message_text(
            "📊 *Your Download Stats*\n\n"
            f"👤 Your downloads:   `{my}`\n"
            f"🌍 Global downloads: `{bot_stats.total_downloads}`\n"
            f"🗜️ ZIPs created:     `{bot_stats.total_zips}`\n"
            f"👥 Users served:     `{len(bot_stats.per_user)}`",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔙 Back", callback_data=cb("backhome"))
            ]]),
        )
        return

    if action == "backhome":
        await query.edit_message_text(
            "👻 *Snapchat Downloader*\n\nSend a username to begin!",
            parse_mode="Markdown",
        )
        return

    # ── New search ───────────────────────────────────────
    if action == "newsearch":
        await query.edit_message_text("🔍 Send a Snapchat username:")
        return

    # ── Reopen from history ──────────────────────────────
    if action == "reopen" and len(parts) > 1:
        username = parts[1]
        await query.edit_message_text(f"🔍 Loading @{username}…")
        profile = await asyncio.to_thread(SnapchatDownloader().get_profile, username)
        if not has_content(profile):
            await query.edit_message_text(f"❌ No content for @{username}")
            return
        sess = make_session(chat_id, username, profile)
        user_sessions[chat_id] = sess
        add_history(chat_id, username)
        _save_data()
        await show_main_menu(query, username, sess)
        return

    # ── Refresh ──────────────────────────────────────────
    if action == "refresh" and len(parts) > 1:
        username = parts[1]
        await query.edit_message_text(f"🔄 Refreshing @{username}…")
        profile = await asyncio.to_thread(SnapchatDownloader().get_profile, username)
        if not has_content(profile):
            await query.edit_message_text(f"❌ No content for @{username}")
            return
        sess = make_session(chat_id, username, profile)
        user_sessions[chat_id] = sess
        _save_data()
        await show_main_menu(query, username, sess)
        return

    # ── Back to main menu ────────────────────────────────
    if action == "back" and len(parts) > 1:
        username = parts[1]
        s = get_sess(username)
        if s:
            await show_main_menu(query, username, s)
        else:
            await query.edit_message_text("⚠️ Session expired. Send username again.")
        return

    # ── Cancel download ──────────────────────────────────
    if action == "cancel":
        cancel_flags[chat_id] = True
        await _toast(query, "🛑 Cancelling…", show_alert=False)
        return

    # ── Toggle track ─────────────────────────────────────
    if action == "toggletrack" and len(parts) > 1:
        username  = parts[1]
        track_key = f"{chat_id}:{username}"
        if track_key in user_tracks:
            del user_tracks[track_key]
            _save_data()
            await _toast(query, "🔕 Untracked!", show_alert=False)
        else:
            if await _start_tracking(chat_id, username, profile=get_sess(username)) is None:
                await _toast(query, "❌ No public content to track.", show_alert=True)
                return
            await _toast(query, "🔔 Tracking!", show_alert=False)
        s = get_sess(username)
        if s:
            await show_main_menu(query, username, s)
        return

    # ── Toggle auto-send (profile menu) ──────────────────
    if action == "toggleauto" and len(parts) > 1:
        username = parts[1]
        track    = user_tracks.get(f"{chat_id}:{username}")
        if track is None:
            await _toast(query, "Track this user first.", show_alert=True)
            return
        track.auto_send = not getattr(track, "auto_send", False)
        _save_data()
        s = get_sess(username)
        if s:
            await show_main_menu(query, username, s)
        return

    # ── Toggle auto-send (/mytracks list) ────────────────
    if action == "autotrack" and len(parts) > 1:
        track = user_tracks.get(f"{chat_id}:{parts[1]}")
        if track is not None:
            track.auto_send = not getattr(track, "auto_send", False)
            _save_data()
        text, markup = render_mytracks(chat_id)
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=markup)
        return

    # ── Remove track from /mytracks inline ───────────────
    if action == "removetrack" and len(parts) > 1:
        username = parts[1]
        user_tracks.pop(f"{chat_id}:{username}", None)
        _save_data()
        await query.edit_message_text(f"🗑️ Removed tracking for @{username}")
        return

    # ── Stories tab (current + saved stories) ───────────
    #    "hls" = the old Highlights button, kept so older menus still work
    if action in ("stab", "hls") and len(parts) >= 3:
        username = parts[1]
        s = get_sess(username)
        if not s:
            await query.edit_message_text("⚠️ Session expired. Send username again.")
            return
        await show_stories_tab(query, username, s, int(parts[2]))
        return

    # ── Spotlight sort toggle ────────────────────────────
    if action == "sortspots" and len(parts) >= 3:
        username, ftype = parts[1], parts[2]
        s = get_sess(username)
        if not s:
            await query.edit_message_text("⚠️ Session expired. Send username again.")
            return
        sort_spotlights(s, "views" if s.get("spot_sort") == "new" else "new")
        await show_list_menu(query, username, s, "spots", 1, ftype)
        return

    # ── Profile photo ────────────────────────────────────
    if action == "pfp" and len(parts) > 1:
        username = parts[1]
        s = get_sess(username)
        info = (s or {}).get("info")
        if not info or not info.avatar_url:
            await _toast(query, "No profile photo available.", show_alert=True)
            return
        pic = SnapContent(username=username, media_url=info.avatar_url,
                          media_type=0, timestamp=int(time.time()))
        result = await asyncio.to_thread(SnapchatDownloader().download_file, pic)
        if not result:
            await _toast(query, "❌ Couldn't download the profile photo.", show_alert=True)
            return
        data, ext = result
        name = info.display_name or username
        await send_media_file(query.message, data, f"{username}_profile.{ext}", ext,
                              f"🖼️ {name}  •  @{username}")
        return

    # ── Paginated list menu ──────────────────────────────
    if action == "menu" and len(parts) >= 5:
        username = parts[1]
        kind     = parts[2]
        page     = int(parts[3])
        ftype    = parts[4]
        s = get_sess(username)
        if not s:
            await query.edit_message_text("⚠️ Session expired. Send username again.")
            return
        await show_list_menu(query, username, s, kind, page, ftype)
        return

    # ── Single item download ─────────────────────────────
    if action == "dl1" and len(parts) >= 4:
        username = parts[1]
        kind     = parts[2]
        idx      = int(parts[3])
        s = get_sess(username)
        if not s:
            await query.edit_message_text("⚠️ Session expired.")
            return
        pool = pool_for_kind(s, kind)
        if idx >= len(pool):
            await query.edit_message_text("❌ Item not found.")
            return
        item = pool[idx]
        await query.edit_message_text("⏳ Downloading…")
        dl          = SnapchatDownloader()
        result_tuple = await asyncio.to_thread(dl.download_file, item)
        if not result_tuple:
            await query.edit_message_text("❌ Download failed. File may have expired.")
            return
        data, ext = result_tuple
        fname = make_filename(item, ext)
        icon  = "🎥" if ext in _VIDEO_EXTS else "🖼️"
        cap   = media_caption(item, f"{icon} @{username}  •  "
                 f"{datetime.fromtimestamp(item.timestamp).strftime('%Y-%m-%d %H:%M')}")
        if await send_media_file(query.message, data, fname, ext, cap):
            mark_downloaded(chat_id, username, [item])
        record_dl(chat_id)
        _save_data()
        await query.edit_message_text("✅ Sent!")
        return

    # ── Download ALL items (no page cap!) ────────────────
    if action == "dlall" and len(parts) >= 4:
        username = parts[1]
        kind     = parts[2]   # "all" | "stories" | "recent" | "spots"
        ftype    = parts[3]   # "all" | "img" | "vid"
        s = get_sess(username)
        if not s:
            await query.edit_message_text("⚠️ Session expired.")
            return

        if kind == "all":
            items = everything(s)
            label = "items"
        elif kind == "new":
            items = not_downloaded(chat_id, username, everything(s))
            label = "new items"
        else:
            items = pool_for_kind(s, kind)
            label = kind_label(s, kind)

        items = filter_items(items, ftype)
        if ftype != "all":
            label += f" ({ftype})"

        await download_all_and_send(query, items, username, label, chat_id)
        return

    # ── ZIP all (main menu button) ───────────────────────
    if action == "zipall" and len(parts) >= 2:
        username = parts[1]
        s = get_sess(username)
        if not s:
            await query.edit_message_text("⚠️ Session expired.")
            return
        await zip_and_send(query, everything(s), username, "all", chat_id)
        return

    # ── ZIP specific kind/filter ─────────────────────────
    if action == "zip" and len(parts) >= 4:
        username = parts[1]
        kind     = parts[2]
        ftype    = parts[3]
        s = get_sess(username)
        if not s:
            await query.edit_message_text("⚠️ Session expired.")
            return
        items = filter_items(pool_for_kind(s, kind), ftype)
        await zip_and_send(query, items, username, kind_label(s, kind), chat_id)
        return

    logger.warning(f"Unhandled callback: {query.data!r}")


# ─────────────────────────────────────────────────────────────
# AUTO-NOTIFICATION JOB
# ─────────────────────────────────────────────────────────────
class _ChatSender:
    """Gives a bare chat the Message.reply_* methods that send_media_file calls."""
    def __init__(self, bot, chat_id: int):
        self.bot, self.chat_id = bot, chat_id

    async def reply_document(self, **kw):
        return await self.bot.send_document(chat_id=self.chat_id, **kw)

    async def reply_video(self, **kw):
        return await self.bot.send_video(chat_id=self.chat_id, **kw)


async def auto_send_new(bot, key: str, track: UserTrack,
                        new_items: List[SnapContent]) -> int:
    """Send a tracked user's new snaps to the tracking chat, oldest first
    (at most AUTO_SEND_MAX). Stops early if auto-send is switched off."""
    dl     = SnapchatDownloader()
    target = _ChatSender(bot, track.chat_id)
    batch  = sorted(new_items, key=lambda x: x.timestamp)[:AUTO_SEND_MAX]
    sent   = 0
    for i, item in enumerate(batch, 1):
        current = user_tracks.get(key)
        if current is None or not getattr(current, "auto_send", False):
            break
        result = await asyncio.to_thread(dl.download_file, item)
        if result:
            data, ext = result
            icon = "🎥" if ext in _VIDEO_EXTS else "🖼️"
            cap  = media_caption(item, f"{icon} {i}/{len(batch)}  •  @{track.username}  •  "
                                       f"{datetime.fromtimestamp(item.timestamp):%Y-%m-%d %H:%M}")
            if await send_media_file(target, data, make_filename(item, ext), ext, cap):
                sent += 1
                mark_downloaded(track.chat_id, track.username, [item])
        await asyncio.sleep(SEND_DELAY)
    record_dl(track.chat_id, sent)
    return sent


def _alert_footer(auto: bool, n: int) -> str:
    if not auto:
        return "Tap below to browse & download 👇"
    if n <= AUTO_SEND_MAX:
        return "📨 Sending them here now…"
    return f"📨 Sending the first {AUTO_SEND_MAX} here now — tap below for the rest 👇"


async def _send_alert(bot, key: str, track: UserTrack, text: str,
                      new_items: List[SnapContent], what: str) -> None:
    kbd = InlineKeyboardMarkup([[InlineKeyboardButton(
        f"📥 Open @{track.username}", callback_data=cb("reopen", track.username))]])
    await bot.send_message(chat_id=track.chat_id, text=text,
                           parse_mode="Markdown", reply_markup=kbd)
    logger.info(f"NOTIFICATION sent: @{track.username} {len(new_items)} new {what} "
                f"→ chat {track.chat_id}")
    if getattr(track, "auto_send", False):
        sent = await auto_send_new(bot, key, track, new_items)
        logger.info(f"AUTO-SEND: @{track.username} {sent}/"
                    f"{min(len(new_items), AUTO_SEND_MAX)} {what} → chat {track.chat_id}")


async def _check_track_stories(bot, key: str, track: UserTrack,
                               stories: List[SnapContent]) -> bool:
    """Alert (and auto-send) story snaps newer than the last one seen."""
    if track.last_story_time == 0:
        # First check after tracking started — record a baseline
        # so existing stories don't trigger a false notification.
        if stories:
            track.last_story_time = stories[0].timestamp
        return False
    if not stories or stories[0].timestamp <= track.last_story_time:
        return False
    new_items = [s for s in stories if s.timestamp > track.last_story_time]
    # Move the baseline first, so a failed send is never repeated
    track.last_story_time = stories[0].timestamp
    n    = len(new_items)
    text = (f"🔔 *@{track.username}* posted {n} new stor{'ies' if n > 1 else 'y'}!\n\n"
            f"{_alert_footer(getattr(track, 'auto_send', False), n)}")
    await _send_alert(bot, key, track, text, new_items, "stories")
    return True


async def _check_track_highlights(bot, key: str, track: UserTrack,
                                  highlights: List[Highlight],
                                  stories: List[SnapContent]) -> bool:
    """Alert (and auto-send) snaps newly added to the user's saved highlights."""
    current = [(h, c) for h in highlights for c in h.items]
    keys    = [media_key(c.media_url) for _, c in current]
    if getattr(track, "hl_seen", None) is None:
        track.hl_seen = remember([], keys)          # baseline: nothing existing is "new"
        return False
    seen       = set(track.hl_seen)
    story_keys = {media_key(s.media_url) for s in stories}   # already alerted as stories
    new = [(h, c) for (h, c), k in zip(current, keys)
           if k not in seen and k not in story_keys]
    remember(track.hl_seen, keys)
    if not new:
        return False
    per_title: Dict[str, int] = {}
    for h, _ in new:
        per_title[h.title] = per_title.get(h.title, 0) + 1
    lines = "\n".join(f"• {md_escape(t)} — {k} snap{'s' if k != 1 else ''}"
                      for t, k in list(per_title.items())[:10])
    n    = len(new)
    text = (f"⭐ *@{track.username}* added {n} new snap{'s' if n != 1 else ''} to saved stories!\n"
            f"{lines}\n\n{_alert_footer(getattr(track, 'auto_send', False), n)}")
    await _send_alert(bot, key, track, text, [c for _, c in new], "saved-story snaps")
    return True


_track_lock: Optional[asyncio.Lock] = None

def _get_track_lock() -> asyncio.Lock:
    global _track_lock
    if _track_lock is None:
        _track_lock = asyncio.Lock()
    return _track_lock


async def check_new_stories(context: ContextTypes.DEFAULT_TYPE,
                            only_chat: Optional[int] = None) -> Tuple[int, int]:
    """Check tracked users for new stories + highlight snaps.
    Returns (accounts checked, accounts with something new)."""
    lock = _get_track_lock()
    if lock.locked():
        logger.info("Track check skipped: another check is still running")
        return 0, 0
    async with lock:
        tracks = [(k, t) for k, t in list(user_tracks.items())
                  if only_chat is None or t.chat_id == only_chat]
        if not tracks:
            logger.info("Track check: no users tracked")
            return 0, 0
        dl = SnapchatDownloader()
        checked = hits = 0
        for key, track in tracks:
            try:
                profile = await asyncio.to_thread(dl.get_profile, track.username)
                track.last_check = time.time()
                if not has_content(profile):
                    continue    # page failed or profile gone — never treat as "empty"
                checked += 1
                archive_spotlights(track.username, profile["spotlights"])
                a = await _check_track_stories(context.bot, key, track, profile["stories"])
                b = await _check_track_highlights(context.bot, key, track,
                                                  profile["highlights"], profile["stories"])
                hits += bool(a or b)
            except Exception as e:
                logger.error(f"Track check error ({track.username}): {e}")
        _save_data()
        return checked, hits


async def _run_tracking_check(app) -> None:
    from types import SimpleNamespace
    await check_new_stories(SimpleNamespace(bot=app.bot))


async def _fallback_tracking_loop(app) -> None:
    """Works even without APScheduler — pure asyncio loop."""
    await asyncio.sleep(FIRST_TRACK_CHECK)
    while True:
        try:
            await _run_tracking_check(app)
        except Exception as e:
            logger.error(f"Fallback tracking loop error: {e}")
        await asyncio.sleep(TRACK_INTERVAL)


_track_task = None

async def _post_init(app):
    global _track_task
    if app.job_queue is not None:
        app.job_queue.run_repeating(
            check_new_stories, interval=TRACK_INTERVAL, first=FIRST_TRACK_CHECK)
        logger.info(f"🔔 Tracking ACTIVE via JobQueue (every {TRACK_INTERVAL}s)")
    else:
        _track_task = app.create_task(_fallback_tracking_loop(app))
        logger.warning(
            f"🔔 Tracking ACTIVE via fallback loop (every {TRACK_INTERVAL}s) — "
            f"install 'APScheduler' for the native scheduler")
    logger.info(f"🔔 First notification check in {FIRST_TRACK_CHECK}s • "
                f"{len(user_tracks)} user(s) tracked")


async def _post_stop(app):
    if _track_task is not None:
        _track_task.cancel()


# ─────────────────────────────────────────────────────────────
# SINGLE INSTANCE + ERROR HANDLING
# ─────────────────────────────────────────────────────────────
_lock_fh = None

def _acquire_single_instance_lock() -> None:
    """Refuse to start if this bot is already running on this computer —
    two copies polling one token make Telegram answer 409 Conflict."""
    global _lock_fh
    if fcntl is None:
        return
    path = Path(__file__).resolve().with_name(".snapbot.lock")
    _lock_fh = open(path, "a+")
    try:
        fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _lock_fh.seek(0)
        other = _lock_fh.read().strip() or "?"
        sys.exit(f"❌  snapbot is already running on this computer (PID {other}).\n"
                 f"    Stop it first (Ctrl+C in its terminal, or: kill {other}).")
    _lock_fh.seek(0)
    _lock_fh.truncate()
    _lock_fh.write(str(os.getpid()))
    _lock_fh.flush()


_last_conflict_log = 0.0

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _last_conflict_log
    err = context.error
    if isinstance(err, Conflict):
        if time.time() - _last_conflict_log > 120:          # say it once per 2 min
            _last_conflict_log = time.time()
            logger.error(
                "⚠️  ANOTHER COPY of this bot is running with the same token "
                "(another terminal, computer, server or Docker container). Telegram "
                "splits messages between the copies, so replies look random/broken. "
                "Stop the other copy. Can't find it? Use /revoke in @BotFather and "
                "put the new token in .env.")
        return
    if isinstance(err, (TimedOut, NetworkError)):
        logger.warning(f"Network problem talking to Telegram (will retry): {err}")
        return
    logger.error("Unhandled error", exc_info=err)


# ─────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────
def main():
    print("╔" + "═" * 60 + "╗")
    print("║  📱  SNAPCHAT DOWNLOADER v3.0  —  TELEGRAM BOT           ║")
    print("╠" + "═" * 60 + "╣")
    print("║  ✅  Downloads EVERY file (no page limit at all)         ║")
    print("║  ✅  Smart ZIP auto-splits into multi-part archives      ║")
    print("║  ✅  🛑 Cancel button during any batch operation         ║")
    print("║  ✅  Live █████░░░░░ progress bar with %                 ║")
    print("║  ✅  🖼️ Images / 🎥 Videos / 🌐 All — filter buttons     ║")
    print("║  ✅  Persistent tracks, stats, history (survive restart) ║")
    print("║  ✅  /stats /history /zip /dl /recent /spot              ║")
    print("║  ✅  Notification → inline button → direct download      ║")
    print("╚" + "═" * 60 + "╝")

    _acquire_single_instance_lock()
    _apply_ptb_updater_slots_compat()
    builder = (
        Application.builder()
        .token(TOKEN)
        .connect_timeout(TELEGRAM_CONNECT_TIMEOUT)
        .read_timeout(TELEGRAM_READ_TIMEOUT)
        .write_timeout(TELEGRAM_WRITE_TIMEOUT)
        .pool_timeout(TELEGRAM_POOL_TIMEOUT)
        .get_updates_connect_timeout(TELEGRAM_CONNECT_TIMEOUT)
        .get_updates_read_timeout(TELEGRAM_READ_TIMEOUT)
        .get_updates_write_timeout(TELEGRAM_WRITE_TIMEOUT)
        .get_updates_pool_timeout(TELEGRAM_POOL_TIMEOUT)
    )
    builder = builder.post_init(_post_init).post_stop(_post_stop)
    if TELEGRAM_PROXY_URL:
        builder = builder.proxy(TELEGRAM_PROXY_URL).get_updates_proxy(TELEGRAM_PROXY_URL)
        logger.info("Telegram proxy enabled via TELEGRAM_PROXY_URL")
    else:
        logger.info("No TELEGRAM_PROXY_URL set; using direct Telegram connection")
    app = builder.build()

    app.add_handler(CommandHandler("start",    start))
    app.add_handler(CommandHandler("help",     help_command))
    app.add_handler(CommandHandler("cleanup",  cleanup_command))
    app.add_handler(CommandHandler("dl",       quick_dl))
    app.add_handler(CommandHandler("recent",   quick_recent))
    app.add_handler(CommandHandler("spot",     quick_spot))
    app.add_handler(CommandHandler("zip",      quick_zip))
    app.add_handler(CommandHandler("track",    track_command))
    app.add_handler(CommandHandler("autosend", autosend_command))
    app.add_handler(CommandHandler("checknow", checknow_command))
    app.add_handler(CommandHandler("untrack",  untrack_command))
    app.add_handler(CommandHandler("mytracks", mytracks_command))
    app.add_handler(CommandHandler("export",   export_tracks_command))
    app.add_handler(CommandHandler("import",   import_tracks_command))
    app.add_handler(CommandHandler("testnotify", testnotify_command))
    app.add_handler(CommandHandler("stats",    stats_command))
    app.add_handler(CommandHandler("history",  history_command))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_username))
    app.add_error_handler(on_error)

    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    print("\n🟢  Bot is running — press Ctrl+C to stop\n")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n🛑  Stopped.")
    except Exception as e:
        logger.exception(f"Fatal: {e}")
        sys.exit(1)
