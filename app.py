from flask import Flask, render_template, request, jsonify, send_from_directory, make_response
import yt_dlp
import os
import time
import re
import ssl
import uuid
import urllib.request
import urllib.parse
import json
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS_DIR = os.path.join(BASE_DIR, 'downloads')
STATE_DIR = os.path.join(DOWNLOADS_DIR, '.state')
os.makedirs(DOWNLOADS_DIR, exist_ok=True)
os.makedirs(STATE_DIR, exist_ok=True)

DEFAULT_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/124.0.0.0 Safari/537.36'
)

SSL_CTX = ssl._create_unverified_context()

# Primary fast Invidious instances (no PoW gates, companion-backed VISIONOS+pot streams)
PRIMARY_INVIDIOUS_INSTANCES = [
    "https://yt.chocolatemoo53.com",
]

SEED_PROXIES = [
    "http://88.222.65.45:3128",
]

_MEM_META_CACHE = {}
_MEM_CACHE_LOCK = threading.Lock()
_DYNAMIC_INVIDIOUS_CACHE = {"instances": [], "fetched_at": 0}
_VR_VISITOR_CACHE = {"visitor_data": None, "fetched_at": 0}
_PROXY_CACHE = {"proxies": list(SEED_PROXIES), "fetched_at": 0}
_EXTRACTOR_POOL = ThreadPoolExecutor(max_workers=12)


def get_ffmpeg():
    import shutil
    sys_ffmpeg = shutil.which('ffmpeg')
    if sys_ffmpeg:
        return sys_ffmpeg
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return 'ffmpeg'


def extract_video_id(url):
    if not url:
        return None
    url = url.strip()
    patterns = [
        r'(?:v=|\/videos\/|embed\/|youtu\.be\/|\/v\/|\/e\/|watch\?v=|&v=|shorts\/|live\/)([0-9A-Za-z_-]{11})',
        r'^([0-9A-Za-z_-]{11})$'
    ]
    for pattern in patterns:
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return None


def format_duration(seconds):
    if not seconds or not isinstance(seconds, (int, float)) or seconds <= 0:
        return ""
    seconds = int(seconds)
    h = seconds // 3600
    m = (seconds % 3600) // 60
    s = seconds % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def sanitize_filename(title, fallback="video"):
    if not title:
        return fallback
    cleaned = re.sub(r'[\\/*?:"<>|\r\n\t]+', '', str(title)).strip()
    cleaned = re.sub(r'\s+', ' ', cleaned)
    return cleaned[:90].strip() or fallback


def _atomic_write_json(path, data):
    tmp_path = f"{path}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def _read_json(path):
    try:
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)
    except Exception:
        pass
    return None


def save_meta_cache(video_id, meta):
    if not video_id or not meta:
        return
    meta['cached_at'] = time.time()
    with _MEM_CACHE_LOCK:
        _MEM_META_CACHE[video_id] = meta
    cache_path = os.path.join(STATE_DIR, f"meta_{video_id}.json")
    _atomic_write_json(cache_path, meta)


def get_meta_cache(video_id, max_age=1200):
    if not video_id:
        return None
    now = time.time()
    with _MEM_CACHE_LOCK:
        mem = _MEM_META_CACHE.get(video_id)
        if mem and (now - mem.get('cached_at', 0) < max_age):
            return mem
    cache_path = os.path.join(STATE_DIR, f"meta_{video_id}.json")
    disk = _read_json(cache_path)
    if disk and (now - disk.get('cached_at', 0) < max_age):
        with _MEM_CACHE_LOCK:
            _MEM_META_CACHE[video_id] = disk
        return disk
    return None


def update_job_state(job_id, **kwargs):
    job_path = os.path.join(STATE_DIR, f"job_{job_id}.json")
    state = _read_json(job_path) or {
        "job_id": job_id,
        "status": "starting",
        "progress": 0,
        "stage": "Initializing download...",
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "speed_bps": 0,
        "filename": None,
        "download_url": None,
        "error": None,
        "updated_at": time.time()
    }
    state.update(kwargs)
    state["updated_at"] = time.time()
    _atomic_write_json(job_path, state)
    return state


def get_job_state(job_id):
    if not job_id or not re.match(r'^[a-zA-Z0-9_-]+$', job_id):
        return None
    job_path = os.path.join(STATE_DIR, f"job_{job_id}.json")
    return _read_json(job_path)


def cleanup_downloads():
    now = time.time()
    try:
        if os.path.exists(DOWNLOADS_DIR):
            files = []
            for filename in os.listdir(DOWNLOADS_DIR):
                if filename == '.state':
                    continue
                file_path = os.path.join(DOWNLOADS_DIR, filename)
                if os.path.isfile(file_path):
                    mtime = os.stat(file_path).st_mtime
                    if mtime < now - 1800:
                        try:
                            os.remove(file_path)
                        except Exception:
                            pass
                    else:
                        files.append((mtime, file_path))
            # Keep at most 15 recent files to protect Render ephemeral disk
            if len(files) > 15:
                files.sort(key=lambda x: x[0])
                for _, old_fp in files[:-15]:
                    try:
                        os.remove(old_fp)
                    except Exception:
                        pass

        if os.path.exists(STATE_DIR):
            for filename in os.listdir(STATE_DIR):
                file_path = os.path.join(STATE_DIR, filename)
                if os.path.isfile(file_path):
                    if os.stat(file_path).st_mtime < now - 1800:
                        try:
                            os.remove(file_path)
                        except Exception:
                            pass
    except Exception as e:
        print(f"Cleanup error: {e}")


def get_invidious_instances():
    now = time.time()
    instances = list(PRIMARY_INVIDIOUS_INSTANCES)
    if now - _DYNAMIC_INVIDIOUS_CACHE["fetched_at"] < 1800 and _DYNAMIC_INVIDIOUS_CACHE["instances"]:
        for u in _DYNAMIC_INVIDIOUS_CACHE["instances"]:
            if u not in instances:
                instances.append(u)
        return instances

    try:
        req = urllib.request.Request(
            "https://api.invidious.io/instances.json",
            headers={'User-Agent': DEFAULT_UA}
        )
        with urllib.request.urlopen(req, context=SSL_CTX, timeout=3.5) as resp:
            data = json.loads(resp.read().decode('utf-8', errors='ignore'))
            dyn = []
            for _, info in data:
                if isinstance(info, dict) and info.get('type') == 'https' and info.get('api'):
                    uri = info.get('uri', '').rstrip('/')
                    if uri and uri not in dyn:
                        dyn.append(uri)
            _DYNAMIC_INVIDIOUS_CACHE["instances"] = dyn
            _DYNAMIC_INVIDIOUS_CACHE["fetched_at"] = now
            for u in dyn:
                if u not in instances:
                    instances.append(u)
    except Exception:
        pass
    return instances


def get_candidate_proxies():
    """Return cached working proxies + fresh proxies from proxifly when on a blocked datacenter IP."""
    proxy_file = os.path.join(STATE_DIR, "working_proxies.json")
    saved = _read_json(proxy_file)
    now = time.time()
    if saved and saved.get("proxies") and (now - saved.get("updated_at", 0) < 900):
        return saved["proxies"]

    proxies = list(SEED_PROXIES)
    try:
        from curl_cffi import requests as cffi_requests
        r = cffi_requests.get(
            "https://cdn.jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/http/data.txt",
            timeout=4,
            verify=False
        )
        if r.status_code == 200:
            for line in r.text.splitlines():
                p = line.strip()
                if p and p not in proxies:
                    proxies.append(p)
                if len(proxies) >= 35:
                    break
    except Exception:
        pass
    return proxies


def record_working_proxy(proxy_url):
    if not proxy_url:
        return
    proxy_file = os.path.join(STATE_DIR, "working_proxies.json")
    saved = _read_json(proxy_file) or {"proxies": []}
    cur = [proxy_url] + [p for p in saved.get("proxies", []) if p != proxy_url]
    _atomic_write_json(proxy_file, {"proxies": cur[:10], "updated_at": time.time()})


def _build_proxy_candidates(stream_url, instance_base=None):
    """Return ordered list of candidate URLs: companion issuer proxy (CORS & proxy friendly), instance proxy, direct googlevideo."""
    if not stream_url:
        return []
    candidates = []
    try:
        parsed = urllib.parse.urlparse(stream_url)
        qs = urllib.parse.parse_qs(parsed.query)
        issuer = qs.get('issuer', [None])[0]
        if issuer and issuer != parsed.netloc:
            comp_url = urllib.parse.urlunparse((
                'https', issuer, parsed.path, parsed.params, parsed.query, parsed.fragment
            ))
            candidates.append(comp_url)
        if instance_base:
            inst_host = urllib.parse.urlparse(instance_base).netloc
            if inst_host and inst_host != parsed.netloc:
                inst_url = urllib.parse.urlunparse((
                    'https', inst_host, parsed.path, parsed.params, parsed.query, parsed.fragment
                ))
                if inst_url not in candidates:
                    candidates.append(inst_url)
    except Exception:
        pass
    if stream_url not in candidates:
        candidates.append(stream_url)
    return candidates


def _quality_badge(height, fps=30):
    fps_str = f" {int(fps)}fps" if fps and int(fps) > 30 else ""
    if height >= 2160:
        return f"4K UHD{fps_str}"
    if height >= 1440:
        return f"2K QHD{fps_str}"
    if height >= 1080:
        return f"Full HD{fps_str}"
    if height >= 720:
        return f"HD{fps_str}"
    return f"SD{fps_str}"


def parse_invidious_payload(inv_data, video_id, chosen_inst="https://yt.chocolatemoo53.com"):
    if not inv_data or ('adaptiveFormats' not in inv_data and 'formatStreams' not in inv_data):
        return None
    adaptive = inv_data.get('adaptiveFormats', [])
    duration = int(inv_data.get('lengthSeconds') or 0)

    # Find best audio streams (prefer M4A itag 140/139 for zero-reencode MP4 muxing)
    audio_streams = []
    for f in adaptive:
        mime = f.get('type', '')
        if 'audio' in mime and f.get('url'):
            itag = str(f.get('itag', ''))
            clen = int(f.get('clen') or 0)
            if not clen and f.get('bitrate') and duration:
                clen = int(duration * int(f['bitrate']) / 8)
            is_m4a = ('mp4' in mime or itag in ('140', '139'))
            audio_streams.append({
                'itag': itag,
                'url': f['url'],
                'candidates': _build_proxy_candidates(f['url'], chosen_inst),
                'filesize': clen,
                'ext': 'm4a' if is_m4a else 'webm',
                'is_m4a': is_m4a,
                'bitrate': int(f.get('bitrate') or 128000)
            })

    audio_streams.sort(key=lambda x: (1 if x['is_m4a'] else 0, x['bitrate']), reverse=True)
    best_audio = audio_streams[0] if audio_streams else None
    # Prefer fast compact M4A (itag 139) for video muxing so download + mux is 2.5x lighter and faster
    m4a_streams = [a for a in audio_streams if a['is_m4a']]
    fast_mux_audio = min(m4a_streams, key=lambda x: x['filesize'] or 999999999) if m4a_streams else best_audio
    audio_size = fast_mux_audio['filesize'] if fast_mux_audio else 0

    by_res = {}
    stream_map = {}

    for f in adaptive:
        mime = f.get('type', '')
        res = f.get('resolution') or f.get('qualityLabel')
        if 'video' in mime and res and f.get('url'):
            m_res = re.match(r'^(\d{3,4})p', str(res))
            if not m_res:
                continue
            height = int(m_res.group(1))
            itag = str(f.get('itag', f"{height}p"))
            clen = int(f.get('clen') or 0)
            if not clen and f.get('bitrate') and duration:
                clen = int(duration * int(f['bitrate']) / 8)
            fps = int(f.get('fps') or 30)
            container = f.get('container') or ('mp4' if 'mp4' in mime else 'webm')
            encoding = f.get('encoding') or mime
            is_avc1 = ('avc1' in mime or 'h264' in str(encoding).lower() or itag in ('160', '133', '134', '135', '136', '298', '137', '299'))
            is_mp4 = (container == 'mp4' or 'mp4' in mime)

            entry = {
                'format_id': itag,
                'resolution': f"{height}p",
                'height': height,
                'ext': 'mp4',
                'raw_ext': 'mp4' if is_mp4 else 'webm',
                'filesize': (clen + audio_size) if clen > 0 else 0,
                'video_filesize': clen,
                'fps': fps,
                'badge': _quality_badge(height, fps),
                'note': _quality_badge(height, fps),
                'type': 'video',
                'is_avc1': is_avc1,
                'is_mp4': is_mp4,
                'url': f['url'],
                'candidates': _build_proxy_candidates(f['url'], chosen_inst),
            }
            stream_map[itag] = entry
            stream_map[f"{height}p"] = entry

            existing = by_res.get(height)
            if not existing:
                by_res[height] = entry
            else:
                new_score = (2 if is_avc1 else (1 if is_mp4 else 0), fps, clen)
                old_score = (2 if existing['is_avc1'] else (1 if existing['is_mp4'] else 0), existing['fps'], existing['video_filesize'])
                if new_score > old_score:
                    by_res[height] = entry
                    stream_map[f"{height}p"] = entry

    formats = sorted(by_res.values(), key=lambda x: x['height'], reverse=True)
    if not formats:
        return None

    public_formats = []
    cors_audio_url = fast_mux_audio['candidates'][0] if (fast_mux_audio and fast_mux_audio.get('candidates')) else None
    cors_audio_size = fast_mux_audio['filesize'] if fast_mux_audio else 0
    hq_cors_audio_url = best_audio['candidates'][0] if (best_audio and best_audio.get('candidates')) else cors_audio_url
    hq_cors_audio_size = best_audio['filesize'] if best_audio else cors_audio_size
    for fmt in formats:
        cors_v_url = fmt['candidates'][0] if fmt.get('candidates') else fmt.get('url')
        public_formats.append({
            'format_id': fmt['format_id'],
            'resolution': fmt['resolution'],
            'height': fmt['height'],
            'ext': 'mp4',
            'raw_ext': fmt.get('raw_ext', 'mp4'),
            'filesize': fmt['filesize'],
            'video_filesize': fmt['video_filesize'],
            'audio_filesize': cors_audio_size,
            'fps': fmt['fps'],
            'badge': fmt['badge'],
            'note': fmt['note'],
            'type': 'video',
            'cors_video_url': cors_v_url,
            'cors_audio_url': cors_audio_url
        })

    audio_formats = []
    if best_audio:
        stream_map['audio_m4a'] = {
            'format_id': 'audio_m4a',
            'resolution': 'Audio M4A',
            'ext': 'm4a',
            'filesize': best_audio['filesize'],
            'video_filesize': best_audio['filesize'],
            'type': 'audio_m4a',
            'url': best_audio['url'],
            'candidates': best_audio['candidates'],
            'is_m4a': best_audio['is_m4a']
        }
        stream_map['audio_mp3'] = {
            'format_id': 'audio_mp3',
            'resolution': 'Audio MP3',
            'ext': 'mp3',
            'filesize': best_audio['filesize'],
            'video_filesize': best_audio['filesize'],
            'type': 'audio_mp3',
            'url': best_audio['url'],
            'candidates': best_audio['candidates'],
            'is_m4a': best_audio['is_m4a']
        }
        audio_formats = [
            {
                'format_id': 'audio_mp3',
                'resolution': 'MP3 Audio',
                'ext': 'mp3',
                'filesize': hq_cors_audio_size,
                'video_filesize': hq_cors_audio_size,
                'badge': '192 kbps',
                'note': 'Universal MP3 Audio',
                'type': 'audio',
                'cors_audio_url': hq_cors_audio_url
            },
            {
                'format_id': 'audio_m4a',
                'resolution': 'M4A Audio',
                'ext': 'm4a',
                'filesize': hq_cors_audio_size,
                'video_filesize': hq_cors_audio_size,
                'badge': 'Fast AAC',
                'note': 'Original Studio Audio (Instant)',
                'type': 'audio',
                'cors_audio_url': hq_cors_audio_url
            }
        ]

    return {
        'engine': 'invidious_companion',
        'instance': chosen_inst,
        'video_id': video_id,
        'title': inv_data.get('title') or f"YouTube Video ({video_id})",
        'author': inv_data.get('author') or 'YouTube Channel',
        'duration': duration,
        'duration_string': format_duration(duration),
        'thumbnail': f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
        'formats': public_formats,
        'audio_formats': audio_formats,
        'stream_map': stream_map,
        'best_audio': fast_mux_audio or best_audio
    }


def extract_via_invidious(video_id):
    if not video_id:
        return None
    from curl_cffi import requests as cffi_requests

    def try_instance(inst, proxy_url=None):
        api_url = f"{inst}/api/v1/videos/{video_id}"
        proxies = {"https": proxy_url, "http": proxy_url} if proxy_url else None
        r = cffi_requests.get(api_url, proxies=proxies, impersonate="chrome", timeout=6.5, verify=False)
        if r.status_code == 200 and r.text.strip().startswith('{'):
            data = r.json()
            if 'adaptiveFormats' in data or 'formatStreams' in data:
                if proxy_url:
                    record_working_proxy(proxy_url)
                return inst, data, proxy_url
        return None

    chosen_inst = None
    inv_data = None
    used_proxy = None

    # 1. Race direct + top cached/seed proxies immediately without waiting on slow threads!
    inst = PRIMARY_INVIDIOUS_INSTANCES[0]
    cand_proxies = [None] + get_candidate_proxies()[:16]
    pool = ThreadPoolExecutor(max_workers=min(12, len(cand_proxies)))
    try:
        futs = {pool.submit(try_instance, inst, p): p for p in cand_proxies}
        for fut in as_completed(futs, timeout=9):
            try:
                res = fut.result()
                if res:
                    chosen_inst, inv_data, used_proxy = res
                    break
            except Exception:
                pass
    except Exception:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if not inv_data:
        return None

    parsed = parse_invidious_payload(inv_data, video_id, chosen_inst)
    if parsed and used_proxy:
        parsed['proxy_url'] = used_proxy
    return parsed


def extract_via_ytdlp(url, video_id=None):
    ffmpeg_exe = get_ffmpeg()
    ydl_opts = {
        'quiet': True,
        'no_warnings': True,
        'noplaylist': True,
        'socket_timeout': 8,
        'nocheckcertificate': True,
        'ffmpeg_location': ffmpeg_exe,
        'extractor_args': {
            'youtube': {
                'player_client': ['visionos'],
                'fetch_pot': ['never']
            }
        },
    }
    cookies_env = os.environ.get('YOUTUBE_COOKIES') or os.environ.get('YTDLP_COOKIES_PATH')
    if cookies_env and os.path.exists(cookies_env):
        ydl_opts['cookiefile'] = cookies_env

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            return None

        vid = video_id or info.get('id') or extract_video_id(url)
        duration = int(info.get('duration') or 0)
        raw_formats = info.get('formats', [])

        audio_streams = []
        for f in raw_formats:
            if f.get('vcodec') == 'none' and f.get('acodec') not in (None, 'none') and f.get('url'):
                proto = f.get('protocol', '')
                if 'm3u8' in proto:
                    continue
                ext = f.get('ext', 'm4a')
                fsize = int(f.get('filesize') or f.get('filesize_approx') or 0)
                if not fsize and f.get('tbr') and duration:
                    fsize = int(duration * f['tbr'] * 128)
                is_m4a = (ext == 'm4a' or 'mp4a' in str(f.get('acodec', '')))
                audio_streams.append({
                    'itag': str(f.get('format_id')),
                    'url': f['url'],
                    'candidates': [f['url']],
                    'filesize': fsize,
                    'ext': 'm4a' if is_m4a else ext,
                    'is_m4a': is_m4a,
                    'bitrate': int((f.get('abr') or f.get('tbr') or 128) * 1000)
                })

        audio_streams.sort(key=lambda x: (1 if x['is_m4a'] else 0, x['bitrate']), reverse=True)
        best_audio = audio_streams[0] if audio_streams else None
        audio_size = best_audio['filesize'] if best_audio else 0

        by_res = {}
        stream_map = {}

        for f in raw_formats:
            if f.get('vcodec') != 'none' and f.get('height') and f.get('url'):
                proto = f.get('protocol', '')
                if 'm3u8' in proto:
                    continue
                height = int(f['height'])
                fid = str(f.get('format_id'))
                ext = f.get('ext', 'mp4')
                vcodec = str(f.get('vcodec', ''))
                fps = int(f.get('fps') or 30)
                fsize = int(f.get('filesize') or f.get('filesize_approx') or 0)
                if not fsize and f.get('tbr') and duration:
                    fsize = int(duration * f['tbr'] * 128)

                is_avc1 = ('avc1' in vcodec or 'h264' in vcodec.lower())
                is_mp4 = (ext == 'mp4')

                entry = {
                    'format_id': fid,
                    'resolution': f"{height}p",
                    'height': height,
                    'ext': 'mp4',
                    'raw_ext': ext,
                    'filesize': (fsize + audio_size) if fsize > 0 else 0,
                    'video_filesize': fsize,
                    'fps': fps,
                    'badge': _quality_badge(height, fps),
                    'note': _quality_badge(height, fps),
                    'type': 'video',
                    'is_avc1': is_avc1,
                    'is_mp4': is_mp4,
                    'url': f['url'],
                    'candidates': [f['url']],
                }
                stream_map[fid] = entry
                stream_map[f"{height}p"] = entry

                existing = by_res.get(height)
                if not existing:
                    by_res[height] = entry
                else:
                    new_score = (2 if is_avc1 else (1 if is_mp4 else 0), fps, fsize)
                    old_score = (2 if existing['is_avc1'] else (1 if existing['is_mp4'] else 0), existing['fps'], existing['video_filesize'])
                    if new_score > old_score:
                        by_res[height] = entry
                        stream_map[f"{height}p"] = entry

        formats = sorted(by_res.values(), key=lambda x: x['height'], reverse=True)
        if not formats:
            return None

        public_formats = [
            {
                'format_id': fmt['format_id'],
                'resolution': fmt['resolution'],
                'height': fmt['height'],
                'ext': 'mp4',
                'filesize': fmt['filesize'],
                'fps': fmt['fps'],
                'badge': fmt['badge'],
                'note': fmt['note'],
                'type': 'video'
            }
            for fmt in formats
        ]

        audio_formats = []
        if best_audio:
            stream_map['audio_m4a'] = {
                'format_id': 'audio_m4a',
                'resolution': 'Audio M4A',
                'ext': 'm4a',
                'filesize': best_audio['filesize'],
                'video_filesize': best_audio['filesize'],
                'type': 'audio_m4a',
                'url': best_audio['url'],
                'candidates': best_audio['candidates'],
                'is_m4a': best_audio['is_m4a']
            }
            stream_map['audio_mp3'] = {
                'format_id': 'audio_mp3',
                'resolution': 'Audio MP3',
                'ext': 'mp3',
                'filesize': best_audio['filesize'],
                'video_filesize': best_audio['filesize'],
                'type': 'audio_mp3',
                'url': best_audio['url'],
                'candidates': best_audio['candidates'],
                'is_m4a': best_audio['is_m4a']
            }
            audio_formats = [
                {
                    'format_id': 'audio_mp3',
                    'resolution': 'MP3 Audio',
                    'ext': 'mp3',
                    'filesize': best_audio['filesize'],
                    'badge': '192 kbps',
                    'note': 'Universal MP3 Audio',
                    'type': 'audio'
                },
                {
                    'format_id': 'audio_m4a',
                    'resolution': 'M4A Audio',
                    'ext': 'm4a',
                    'filesize': best_audio['filesize'],
                    'badge': 'Fast AAC',
                    'note': 'Original Studio Audio (Instant)',
                    'type': 'audio'
                }
            ]

        return {
            'engine': 'ytdlp_visionos',
            'video_id': vid,
            'title': info.get('title') or f"YouTube Video ({vid})",
            'author': info.get('uploader') or info.get('channel') or 'YouTube Channel',
            'duration': duration,
            'duration_string': format_duration(duration),
            'thumbnail': f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else info.get('thumbnail'),
            'formats': public_formats,
            'audio_formats': audio_formats,
            'stream_map': stream_map,
            'best_audio': best_audio
        }


def _merge_invidious_into_cache(video_id, inv_res):
    if not video_id or not inv_res or not inv_res.get('stream_map'):
        return
    cached = get_meta_cache(video_id)
    if not cached:
        save_meta_cache(video_id, inv_res)
        return
    if cached.get('engine') == 'invidious_companion':
        return
    for k, v in inv_res['stream_map'].items():
        if k in cached.get('stream_map', {}):
            for cand in v.get('candidates', []):
                if cand not in cached['stream_map'][k]['candidates']:
                    cached['stream_map'][k]['candidates'].append(cand)
        else:
            cached['stream_map'][k] = v
    if inv_res.get('best_audio') and cached.get('best_audio'):
        for cand in inv_res['best_audio'].get('candidates', []):
            if cand not in cached['best_audio']['candidates']:
                cached['best_audio']['candidates'].append(cand)
    save_meta_cache(video_id, cached)


def extract_via_pytubefix_vr(url, video_id=None):
    from pytubefix.innertube import InnerTube
    vid = video_id or extract_video_id(url)
    if not vid:
        return None

    for client_name in ('ANDROID_VR', 'IOS', 'ANDROID'):
        try:
            it = InnerTube(client_name)
            now = time.time()
            vd = _VR_VISITOR_CACHE.get("visitor_data") if (now - _VR_VISITOR_CACHE.get("fetched_at", 0) < 1800) else None
            if not vd:
                resp1 = it.player(vid)
                vd = resp1.get("responseContext", {}).get("visitorData")
                if not vd:
                    for stp in resp1.get("responseContext", {}).get("serviceTrackingParams", []):
                        for p in stp.get("params", []):
                            if p.get("key") == "visitor_data":
                                vd = p.get("value")
                                break
                if vd:
                    _VR_VISITOR_CACHE["visitor_data"] = vd
                    _VR_VISITOR_CACHE["fetched_at"] = now
                if resp1.get("playabilityStatus", {}).get("status") == "OK" and resp1.get("streamingData", {}).get("adaptiveFormats"):
                    resp = resp1
                elif vd:
                    it.insert_visitor_data(vd)
                    resp = it.player(vid)
                else:
                    continue
            else:
                it.insert_visitor_data(vd)
                resp = it.player(vid)
                if resp.get("playabilityStatus", {}).get("status") != "OK":
                    # Refresh visitorData once if expired
                    it2 = InnerTube(client_name)
                    resp1 = it2.player(vid)
                    vd = resp1.get("responseContext", {}).get("visitorData")
                    if vd:
                        _VR_VISITOR_CACHE["visitor_data"] = vd
                        _VR_VISITOR_CACHE["fetched_at"] = time.time()
                        it2.insert_visitor_data(vd)
                        resp = it2.player(vid)

            if resp.get("playabilityStatus", {}).get("status") != "OK":
                continue

            vdetails = resp.get("videoDetails", {})
            sdata = resp.get("streamingData", {})
            adaptive = sdata.get("adaptiveFormats", [])
            if not adaptive:
                continue

            duration = int(vdetails.get("lengthSeconds") or 0)
            audio_streams = []
            for f in adaptive:
                mime = str(f.get("mimeType") or "")
                f_url = f.get("url")
                if not f_url:
                    continue
                if "audio" in mime:
                    itag = str(f.get("itag", ""))
                    fsize = int(f.get("contentLength") or 0)
                    bitrate = int(f.get("bitrate") or 128000)
                    if not fsize and duration:
                        fsize = int(duration * bitrate / 8)
                    is_m4a = ("mp4" in mime or itag in ("140", "139"))
                    audio_streams.append({
                        'itag': itag,
                        'url': f_url,
                        'candidates': [f_url],
                        'filesize': fsize,
                        'ext': 'm4a' if is_m4a else 'webm',
                        'is_m4a': is_m4a,
                        'bitrate': bitrate
                    })

            audio_streams.sort(key=lambda x: (1 if x['is_m4a'] else 0, x['bitrate']), reverse=True)
            best_audio = audio_streams[0] if audio_streams else None
            audio_size = best_audio['filesize'] if best_audio else 0

            by_res = {}
            stream_map = {}

            for f in adaptive:
                mime = str(f.get("mimeType") or "")
                f_url = f.get("url")
                height = int(f.get("height") or 0)
                if "video" in mime and f_url and height > 0:
                    fid = str(f.get("itag", f"{height}p"))
                    if fid == "18":
                        continue
                    fps = int(f.get("fps") or 30)
                    fsize = int(f.get("contentLength") or 0)
                    bitrate = int(f.get("bitrate") or 0)
                    if not fsize and bitrate and duration:
                        fsize = int(duration * bitrate / 8)
                    is_avc1 = ("avc1" in mime or fid in ("160", "133", "134", "135", "136", "298", "137", "299"))
                    is_mp4 = ("mp4" in mime)

                    entry = {
                        'format_id': fid,
                        'resolution': f"{height}p",
                        'height': height,
                        'ext': 'mp4',
                        'raw_ext': 'mp4' if is_mp4 else 'webm',
                        'filesize': (fsize + audio_size) if fsize > 0 else 0,
                        'video_filesize': fsize,
                        'fps': fps,
                        'badge': _quality_badge(height, fps),
                        'note': _quality_badge(height, fps),
                        'type': 'video',
                        'is_avc1': is_avc1,
                        'is_mp4': is_mp4,
                        'url': f_url,
                        'candidates': [f_url],
                    }
                    stream_map[fid] = entry
                    stream_map[f"{height}p"] = entry

                    existing = by_res.get(height)
                    if not existing:
                        by_res[height] = entry
                    else:
                        new_score = (2 if is_avc1 else (1 if is_mp4 else 0), fps, fsize)
                        old_score = (2 if existing['is_avc1'] else (1 if existing['is_mp4'] else 0), existing['fps'], existing['video_filesize'])
                        if new_score > old_score:
                            by_res[height] = entry
                            stream_map[f"{height}p"] = entry

            formats = sorted(by_res.values(), key=lambda x: x['height'], reverse=True)
            if not formats:
                continue

            public_formats = [
                {
                    'format_id': fmt['format_id'],
                    'resolution': fmt['resolution'],
                    'height': fmt['height'],
                    'ext': 'mp4',
                    'filesize': fmt['filesize'],
                    'fps': fmt['fps'],
                    'badge': fmt['badge'],
                    'note': fmt['note'],
                    'type': 'video'
                }
                for fmt in formats
            ]

            audio_formats = []
            if best_audio:
                stream_map['audio_m4a'] = {
                    'format_id': 'audio_m4a',
                    'resolution': 'Audio M4A',
                    'ext': 'm4a',
                    'filesize': best_audio['filesize'],
                    'video_filesize': best_audio['filesize'],
                    'type': 'audio_m4a',
                    'url': best_audio['url'],
                    'candidates': best_audio['candidates'],
                    'is_m4a': best_audio['is_m4a']
                }
                stream_map['audio_mp3'] = {
                    'format_id': 'audio_mp3',
                    'resolution': 'Audio MP3',
                    'ext': 'mp3',
                    'filesize': best_audio['filesize'],
                    'video_filesize': best_audio['filesize'],
                    'type': 'audio_mp3',
                    'url': best_audio['url'],
                    'candidates': best_audio['candidates'],
                    'is_m4a': best_audio['is_m4a']
                }
                audio_formats = [
                    {
                        'format_id': 'audio_mp3',
                        'resolution': 'MP3 Audio',
                        'ext': 'mp3',
                        'filesize': best_audio['filesize'],
                        'badge': '192 kbps',
                        'note': 'Universal MP3 Audio',
                        'type': 'audio'
                    },
                    {
                        'format_id': 'audio_m4a',
                        'resolution': 'M4A Audio',
                        'ext': 'm4a',
                        'filesize': best_audio['filesize'],
                        'badge': 'Fast AAC',
                        'note': 'Original Studio Audio (Instant)',
                        'type': 'audio'
                    }
                ]

            return {
                'engine': f'innertube_{client_name.lower()}',
                'video_id': vid,
                'title': vdetails.get("title") or f"YouTube Video ({vid})",
                'author': vdetails.get("author") or 'YouTube Channel',
                'duration': duration,
                'duration_string': format_duration(duration),
                'thumbnail': f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                'formats': public_formats,
                'audio_formats': audio_formats,
                'stream_map': stream_map,
                'best_audio': best_audio
            }
        except Exception as e:
            print(f"InnerTube ({client_name}) notice: {e}")
            continue
    return None


def extract_metadata_fast(url):
    video_id = extract_video_id(url)
    if video_id:
        cached = get_meta_cache(video_id)
        if cached and cached.get('formats'):
            return cached

    # Race all 3 engines concurrently: pytubefix ANDROID_VR (~0.75s), yt-dlp visionos (~1.8s), Invidious Companion (~2s)
    futures = {}
    inv_fut = None
    if video_id:
        inv_fut = _EXTRACTOR_POOL.submit(extract_via_invidious, video_id)
        futures[inv_fut] = 'invidious'
    pt_fut = _EXTRACTOR_POOL.submit(extract_via_pytubefix_vr, url, video_id)
    futures[pt_fut] = 'pytubefix_vr'
    ytdlp_fut = _EXTRACTOR_POOL.submit(extract_via_ytdlp, url, video_id)
    futures[ytdlp_fut] = 'ytdlp'

    winner = None
    try:
        for fut in as_completed(futures, timeout=14):
            name = futures[fut]
            try:
                res = fut.result()
                if res and res.get('formats'):
                    winner = res
                    break
            except Exception as e:
                print(f"Parallel extractor {name} notice: {e}")
    except Exception as e:
        print(f"Extractor race timeout/error: {e}")

    if winner and video_id:
        save_meta_cache(video_id, winner)
        if inv_fut and winner.get('engine') != 'invidious_companion':
            inv_fut.add_done_callback(
                lambda f: _merge_invidious_into_cache(video_id, f.result()) if not f.cancelled() and not f.exception() else None
            )
        return winner
    return None


def download_stream_parallel(candidates, expected_size, target_path, progress_cb=None, num_chunks=6, proxy_url=None):
    """
    High-speed multi-connection HTTP Range downloader with automatic candidate and proxy failover.
    """
    if not candidates:
        raise Exception("No stream URL candidates available.")
    from curl_cffi import requests as cffi_requests

    working_url = None
    working_proxy = None
    total_size = int(expected_size or 0)
    first_chunk_data = None

    proxy_options = [None]
    if proxy_url:
        proxy_options.append(proxy_url)
    for p in get_candidate_proxies()[:6]:
        if p not in proxy_options:
            proxy_options.append(p)

    # Probe first 64KB across (direct, then cached working proxies if on a blocked datacenter IP)
    for p_opt in proxy_options:
        proxies_dict = {"https": p_opt, "http": p_opt} if p_opt else None
        for cand in candidates:
            try:
                r = cffi_requests.get(
                    cand,
                    headers={'User-Agent': DEFAULT_UA, 'Range': 'bytes=0-65535'},
                    proxies=proxies_dict,
                    impersonate="chrome",
                    timeout=8,
                    verify=False
                )
                if r.status_code not in (200, 206):
                    continue
                ctype = r.headers.get('Content-Type', '') or r.headers.get('content-type', '')
                if 'text/html' in ctype:
                    continue
                first_chunk_data = r.content
                if not first_chunk_data:
                    continue
                working_url = cand
                working_proxy = p_opt
                if p_opt:
                    record_working_proxy(p_opt)
                cr = r.headers.get('Content-Range', '') or r.headers.get('content-range', '')
                if '/' in cr:
                    total_part = cr.split('/')[-1].strip()
                    if total_part.isdigit():
                        total_size = int(total_part)
                elif total_size <= 0:
                    cl_hdr = r.headers.get('Content-Length', '') or r.headers.get('content-length', '')
                    if str(cl_hdr).isdigit():
                        total_size = int(cl_hdr)
                break
            except Exception as e:
                continue
        if working_url:
            break

    if not working_url:
        raise Exception("All stream URL candidates returned 403 or timed out.")

    proxies_dict = {"https": working_proxy, "http": working_proxy} if working_proxy else None

    # When downloading through an HTTP proxy, avoid opening 10 parallel connections (which causes proxy resets);
    # use 2 larger chunks (or 1 single continuous stream after the 64KB probe for files <= 8MB).
    effective_chunks = 2 if working_proxy else num_chunks

    if total_size <= 262144:
        r = cffi_requests.get(working_url, headers={'User-Agent': DEFAULT_UA}, proxies=proxies_dict, impersonate="chrome", timeout=35, verify=False)
        with open(target_path, 'wb') as f:
            f.write(r.content)
        if progress_cb:
            progress_cb(len(r.content))
        return True

    with open(target_path, 'wb') as f:
        f.truncate(total_size)
        if first_chunk_data:
            f.seek(0)
            f.write(first_chunk_data)

    start_offset = len(first_chunk_data) if first_chunk_data else 0
    if progress_cb and start_offset > 0:
        progress_cb(start_offset)

    remaining = total_size - start_offset
    if remaining <= 0:
        return True

    if working_proxy and remaining <= 8 * 1024 * 1024:
        ranges = [(start_offset, total_size - 1)]
    else:
        chunk_size = max(524288, min(3145728, (remaining + effective_chunks - 1) // effective_chunks))
        ranges = []
        cur = start_offset
        while cur < total_size:
            end = min(total_size - 1, cur + chunk_size - 1)
            ranges.append((cur, end))
            cur = end + 1

    file_lock = threading.Lock()

    def fetch_part(rng):
        s, e = rng
        last_err = None
        for attempt in range(3):
            try:
                sep = '&' if '?' in working_url else '?'
                ranged_url = f"{working_url}{sep}range={s}-{e}"
                r = cffi_requests.get(
                    ranged_url,
                    headers={'User-Agent': DEFAULT_UA},
                    proxies=proxies_dict,
                    impersonate="chrome",
                    timeout=30,
                    verify=False
                )
                if r.status_code in (200, 206) and r.content:
                    with file_lock:
                        with open(target_path, 'r+b') as wf:
                            wf.seek(s)
                            wf.write(r.content)
                    if progress_cb:
                        progress_cb(len(r.content))
                    return True
                last_err = f"HTTP {r.status_code}"
            except Exception as err:
                last_err = err
            time.sleep(0.25)
        raise Exception(f"Chunk {s}-{e} failed: {last_err}")

    with ThreadPoolExecutor(max_workers=min(num_chunks, len(ranges))) as pool:
        futures = [pool.submit(fetch_part, r) for r in ranges]
        for fut in as_completed(futures):
            fut.result()

    return os.path.exists(target_path) and os.path.getsize(target_path) > 0


def execute_download_job(job_id, url, format_id):
    t_start = time.time()
    ffmpeg_exe = get_ffmpeg()
    video_id = extract_video_id(url)

    try:
        update_job_state(
            job_id,
            status="fetching",
            progress=4,
            stage="Locating high-speed media streams..."
        )
        meta = extract_metadata_fast(url)
        if not meta or not meta.get('stream_map'):
            raise Exception("Could not extract media streams for this video.")

        # Ensure we also have Invidious companion backup candidates in case ytdlp URLs are IP-bound on cloud
        stream_map = meta['stream_map']
        fid_key = str(format_id or '').strip()
        target_fmt = stream_map.get(fid_key)
        if not target_fmt and fid_key.endswith('p'):
            target_fmt = stream_map.get(fid_key)
        if not target_fmt:
            # Pick highest resolution video format by default
            first_pub = meta['formats'][0]
            target_fmt = stream_map.get(first_pub['format_id']) or stream_map.get(first_pub['resolution'])

        # Lazy fallback builder in case initial candidates hit datacenter 403 before background invidious finishes
        def ensure_invidious_candidates():
            if not video_id:
                return False
            inv_meta = extract_via_invidious(video_id)
            if inv_meta and inv_meta.get('stream_map'):
                _merge_invidious_into_cache(video_id, inv_meta)
                inv_fmt = inv_meta['stream_map'].get(fid_key) or inv_meta['stream_map'].get(target_fmt.get('resolution'))
                if inv_fmt:
                    for c in inv_fmt.get('candidates', []):
                        if c not in target_fmt['candidates']:
                            target_fmt['candidates'].append(c)
                if inv_meta.get('best_audio') and meta.get('best_audio'):
                    for c in inv_meta['best_audio'].get('candidates', []):
                        if c not in meta['best_audio']['candidates']:
                            meta['best_audio']['candidates'].append(c)
                return True
            return False

        safe_title = sanitize_filename(meta.get('title'), f"video_{video_id or int(time.time())}")
        fmt_type = target_fmt.get('type', 'video')
        res_label = target_fmt.get('resolution', 'video').replace(' ', '_')

        # Case 1: Audio-only download (MP3 or M4A)
        if fmt_type in ('audio_m4a', 'audio_mp3'):
            ext = 'mp3' if fmt_type == 'audio_mp3' else 'm4a'
            out_filename = f"{safe_title}_{video_id}.{ext}"
            out_file = os.path.join(DOWNLOADS_DIR, out_filename)
            temp_audio = os.path.join(DOWNLOADS_DIR, f"temp_a_{job_id}.m4a")

            total_bytes = int(target_fmt.get('filesize') or 0)
            downloaded = [0]
            dl_lock = threading.Lock()

            def on_audio_bytes(n):
                with dl_lock:
                    downloaded[0] += n
                    cur = downloaded[0]
                elapsed = max(0.1, time.time() - t_start)
                spd = int(cur / elapsed)
                pct = min(88, 10 + int((cur / total_bytes) * 78)) if total_bytes > 0 else 50
                update_job_state(
                    job_id,
                    status="downloading",
                    progress=pct,
                    stage=f"Downloading audio stream ({cur / (1024*1024):.1f} MB)...",
                    downloaded_bytes=cur,
                    total_bytes=total_bytes,
                    speed_bps=spd
                )

            try:
                try:
                    download_stream_parallel(
                        target_fmt['candidates'],
                        total_bytes,
                        temp_audio,
                        progress_cb=on_audio_bytes,
                        num_chunks=4
                    )
                except Exception:
                    if ensure_invidious_candidates():
                        downloaded[0] = 0
                        download_stream_parallel(
                            target_fmt['candidates'],
                            total_bytes,
                            temp_audio,
                            progress_cb=on_audio_bytes,
                            num_chunks=4
                        )
                    else:
                        raise
                update_job_state(
                    job_id,
                    status="merging",
                    progress=92,
                    stage=f"Finalizing {ext.upper()} audio container..."
                )
                if ext == 'm4a' and target_fmt.get('is_m4a', True):
                    cmd = [ffmpeg_exe, '-y', '-i', temp_audio, '-c', 'copy', '-movflags', '+faststart', out_file]
                    res = subprocess.run(cmd, capture_output=True, timeout=60)
                    if res.returncode != 0:
                        os.replace(temp_audio, out_file)
                else:
                    cmd = [ffmpeg_exe, '-y', '-i', temp_audio, '-vn', '-c:a', 'libmp3lame', '-q:a', '2', '-threads', '0', out_file]
                    res = subprocess.run(cmd, capture_output=True, timeout=120)
                    if res.returncode != 0:
                        raise Exception(f"Audio conversion failed: {res.stderr.decode('utf-8', errors='ignore')[:200]}")
            finally:
                if os.path.exists(temp_audio):
                    try:
                        os.remove(temp_audio)
                    except Exception:
                        pass

            if os.path.exists(out_file) and os.path.getsize(out_file) > 0:
                update_job_state(
                    job_id,
                    status="completed",
                    progress=100,
                    stage="Download complete!",
                    filename=out_filename,
                    download_url=f"/files/{quote(out_filename)}"
                )
                return out_filename
            raise Exception("Output audio file was empty.")

        # Case 2: Video + Audio parallel download & zero-reencode FFmpeg mux
        out_filename = f"{safe_title}_{res_label}_{video_id}.mp4"
        out_file = os.path.join(DOWNLOADS_DIR, out_filename)
        if os.path.exists(out_file) and os.path.getsize(out_file) > 100000:
            update_job_state(
                job_id,
                status="completed",
                progress=100,
                stage="Ready from instant cache!",
                filename=out_filename,
                download_url=f"/files/{quote(out_filename)}"
            )
            return out_filename

        v_size = int(target_fmt.get('video_filesize') or 0)
        best_audio = meta.get('best_audio')
        a_size = int(best_audio.get('filesize') or 0) if (best_audio and not target_fmt.get('progressive')) else 0
        total_bytes = v_size + a_size

        v_temp = os.path.join(DOWNLOADS_DIR, f"temp_v_{job_id}.{target_fmt.get('raw_ext', 'mp4')}")
        a_temp = os.path.join(DOWNLOADS_DIR, f"temp_a_{job_id}.{best_audio.get('ext', 'm4a') if best_audio else 'm4a'}")

        downloaded = [0]
        dl_lock = threading.Lock()
        last_update_time = [0.0]

        def on_chunk_bytes(n):
            with dl_lock:
                downloaded[0] += n
                cur = downloaded[0]
                now = time.time()
                if now - last_update_time[0] < 0.2 and cur < total_bytes:
                    return
                last_update_time[0] = now

            elapsed = max(0.1, time.time() - t_start)
            spd = int(cur / elapsed)
            pct = min(90, 8 + int((cur / total_bytes) * 82)) if total_bytes > 0 else 55
            mb_cur = cur / (1024 * 1024)
            mb_tot = total_bytes / (1024 * 1024) if total_bytes > 0 else 0
            stage_txt = (
                f"Downloading {target_fmt.get('resolution')} video & audio ({mb_cur:.1f} / {mb_tot:.1f} MB)..."
                if mb_tot > 0 else f"Downloading {target_fmt.get('resolution')} stream ({mb_cur:.1f} MB)..."
            )
            update_job_state(
                job_id,
                status="downloading",
                progress=pct,
                stage=stage_txt,
                downloaded_bytes=cur,
                total_bytes=total_bytes,
                speed_bps=spd
            )

        try:
            update_job_state(
                job_id,
                status="downloading",
                progress=8,
                stage=f"Starting multi-threaded {target_fmt.get('resolution')} download...",
                total_bytes=total_bytes
            )
            if best_audio and not target_fmt.get('progressive'):
                def dl_both():
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fv = pool.submit(
                            download_stream_parallel,
                            target_fmt['candidates'],
                            v_size,
                            v_temp,
                            on_chunk_bytes,
                            6,
                            meta.get('proxy_url')
                        )
                        fa = pool.submit(
                            download_stream_parallel,
                            best_audio['candidates'],
                            a_size,
                            a_temp,
                            on_chunk_bytes,
                            4,
                            meta.get('proxy_url')
                        )
                        fv.result()
                        fa.result()

                try:
                    dl_both()
                except Exception:
                    if ensure_invidious_candidates():
                        downloaded[0] = 0
                        dl_both()
                    else:
                        raise

                update_job_state(
                    job_id,
                    status="merging",
                    progress=94,
                    stage="Instant-muxing video & audio streams..."
                )
                # Fast single-pass stream-copy mux (no -movflags +faststart second-pass rewrite overhead!)
                audio_codec = 'copy' if best_audio.get('is_m4a', True) else 'aac'
                cmd = [
                    ffmpeg_exe, '-y',
                    '-i', v_temp,
                    '-i', a_temp,
                    '-c:v', 'copy',
                    '-c:a', audio_codec,
                    out_file
                ]
                proc = subprocess.run(cmd, capture_output=True, timeout=180)
                if proc.returncode != 0:
                    cmd_fb = [
                        ffmpeg_exe, '-y',
                        '-i', v_temp,
                        '-i', a_temp,
                        '-c:v', 'copy',
                        '-c:a', 'aac',
                        out_file
                    ]
                    proc2 = subprocess.run(cmd_fb, capture_output=True, timeout=180)
                    if proc2.returncode != 0:
                        raise Exception(f"FFmpeg merge error: {proc2.stderr.decode('utf-8', errors='ignore')[:200]}")
            else:
                download_stream_parallel(
                    target_fmt['candidates'],
                    v_size,
                    out_file,
                    on_chunk_bytes,
                    6
                )
        finally:
            for tmp in (v_temp, a_temp):
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except Exception:
                        pass

        if os.path.exists(out_file) and os.path.getsize(out_file) > 0:
            final_sz = os.path.getsize(out_file)
            update_job_state(
                job_id,
                status="completed",
                progress=100,
                stage="Download ready!",
                downloaded_bytes=final_sz,
                total_bytes=final_sz,
                filename=out_filename,
                download_url=f"/files/{quote(out_filename)}"
            )
            return out_filename

        raise Exception("Merged video file was empty.")

    except Exception as err:
        err_msg = str(err)
        print(f"Job {job_id} error: {err_msg}")
        update_job_state(
            job_id,
            status="error",
            stage="Download failed",
            error=err_msg
        )
        raise


@app.route('/')
def index():
    response = make_response(render_template('index.html'))
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response


@app.route('/api/diag')
def diag():
    probe_url = request.args.get('url')
    probe_results = {}
    if probe_url:
        vid = extract_video_id(probe_url)
        try:
            t0 = time.time()
            r_vr = extract_via_pytubefix_vr(probe_url, vid)
            probe_results["innertube_vr"] = {
                "ok": bool(r_vr and r_vr.get("formats")),
                "elapsed": round(time.time() - t0, 2),
                "formats": len(r_vr.get("formats", [])) if r_vr else 0
            }
        except Exception as e:
            probe_results["innertube_vr"] = {"error": str(e)}
        try:
            from pytubefix.innertube import InnerTube
            it = InnerTube("ANDROID_VR")
            r1 = it.player(vid)
            vd = r1.get("responseContext", {}).get("visitorData")
            if vd:
                it.insert_visitor_data(vd)
                r2 = it.player(vid)
                probe_results["raw_vr_status"] = {
                    "r1_status": r1.get("playabilityStatus", {}).get("status"),
                    "vd_found": True,
                    "r2_status": r2.get("playabilityStatus", {}).get("status"),
                    "r2_reason": r2.get("playabilityStatus", {}).get("reason"),
                    "adaptive": len(r2.get("streamingData", {}).get("adaptiveFormats", []))
                }
            else:
                probe_results["raw_vr_status"] = {"r1_status": r1.get("playabilityStatus")}
        except Exception as e:
            probe_results["raw_vr_status"] = {"error": str(e)}
    return jsonify({
        "status": "ok",
        "version": "2.7.0-turbo",
        "ytdlp_version": yt_dlp.version.__version__,
        "engines": ["browser_cors_parallel_range", "proxy_pool_invidious_companion", "innertube_android_vr_direct"],
        "ffmpeg": get_ffmpeg(),
        "probe": probe_results
    })


@app.errorhandler(Exception)
def handle_exception(e):
    return jsonify({"success": False, "error": f"Server Error: {str(e)}"}), 500


@app.route('/get-formats', methods=['POST'])
def get_formats():
    t0 = time.time()
    url = (request.form.get('url') or (request.json or {}).get('url') if request.is_json else request.form.get('url'))
    if not url or not url.strip():
        return jsonify({"success": False, "error": "Please enter a valid YouTube video URL."})

    vid_id = extract_video_id(url)
    if not vid_id:
        return jsonify({"success": False, "error": "Invalid YouTube link. Please check the URL and try again."})

    # If the browser pre-fetched Invidious companion JSON via CORS, parse and cache immediately!
    client_inv_raw = request.form.get('client_inv') or ((request.json or {}).get('client_inv') if request.is_json else None)
    if client_inv_raw:
        try:
            inv_obj = json.loads(client_inv_raw) if isinstance(client_inv_raw, str) else client_inv_raw
            parsed_client_inv = parse_invidious_payload(inv_obj, vid_id, "https://yt.chocolatemoo53.com")
            if parsed_client_inv and parsed_client_inv.get('formats'):
                save_meta_cache(vid_id, parsed_client_inv)
                return jsonify({
                    "success": True,
                    "video_id": vid_id,
                    "title": parsed_client_inv.get('title'),
                    "author": parsed_client_inv.get('author'),
                    "duration": parsed_client_inv.get('duration'),
                    "duration_string": parsed_client_inv.get('duration_string'),
                    "thumbnail": parsed_client_inv.get('thumbnail'),
                    "formats": parsed_client_inv.get('formats', []),
                    "audio_formats": parsed_client_inv.get('audio_formats', []),
                    "engine": "client_cors_companion",
                    "elapsed_ms": int((time.time() - t0) * 1000)
                })
        except Exception as e:
            print(f"client_inv parse notice: {e}")

    try:
        meta = extract_metadata_fast(url)
        if meta and meta.get('formats'):
            return jsonify({
                "success": True,
                "video_id": meta.get('video_id', vid_id),
                "title": meta.get('title'),
                "author": meta.get('author'),
                "duration": meta.get('duration'),
                "duration_string": meta.get('duration_string'),
                "thumbnail": meta.get('thumbnail'),
                "formats": meta.get('formats', []),
                "audio_formats": meta.get('audio_formats', []),
                "engine": meta.get('engine'),
                "elapsed_ms": int((time.time() - t0) * 1000)
            })
    except Exception as e:
        print(f"/get-formats error: {e}")

    return jsonify({
        "success": False,
        "error": "Unable to extract video formats right now. Please verify the YouTube URL is public and try again."
    })


@app.route('/start-download', methods=['POST'])
def start_download():
    cleanup_downloads()
    url = request.form.get('url') or ((request.json or {}).get('url') if request.is_json else None)
    format_id = request.form.get('format_id') or ((request.json or {}).get('format_id') if request.is_json else None)
    if not url:
        return jsonify({"success": False, "error": "Missing YouTube URL parameter."})

    job_id = uuid.uuid4().hex[:12]
    update_job_state(
        job_id,
        status="starting",
        progress=2,
        stage="Preparing high-speed download..."
    )

    t = threading.Thread(target=execute_download_job, args=(job_id, url, format_id), daemon=True)
    t.start()

    return jsonify({
        "success": True,
        "job_id": job_id,
        "progress_url": f"/progress/{job_id}"
    })


@app.route('/progress/<job_id>', methods=['GET'])
def check_progress(job_id):
    state = get_job_state(job_id)
    if not state:
        return jsonify({"success": False, "error": "Download job not found."}), 404
    return jsonify({"success": True, **state})


@app.route('/download', methods=['POST'])
def download_video():
    cleanup_downloads()
    url = request.form.get('url') or ((request.json or {}).get('url') if request.is_json else None)
    if not url:
        return jsonify({"success": False, "error": "Missing URL parameter."})

    format_id = request.form.get('format_id') or ((request.json or {}).get('format_id') if request.is_json else None)
    job_id = uuid.uuid4().hex[:12]
    try:
        filename = execute_download_job(job_id, url, format_id)
        if filename:
            return jsonify({
                "success": True,
                "job_id": job_id,
                "filename": filename,
                "download_url": f"/files/{quote(filename)}"
            })
    except Exception as e:
        return jsonify({"success": False, "error": f"Download failed: {str(e)}"})

    return jsonify({"success": False, "error": "Download failed unexpectedly."})


def _run_ffmpeg_with_progress(cmd, mux_id=None, duration_sec=0.0, timeout_sec=180):
    """Run FFmpeg with -progress pipe:1 and update job state linearly (0..100%) based on out_time_us."""
    if not mux_id or duration_sec <= 0:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout_sec)
        return proc.returncode, proc.stderr.decode('utf-8', errors='ignore')

    prog_cmd = cmd[:-1] + ['-progress', 'pipe:1', '-nostats', cmd[-1]]
    proc = subprocess.Popen(prog_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)
    dur_us = float(duration_sec) * 1_000_000.0
    try:
        for line in proc.stdout:
            line = line.strip()
            if line.startswith('out_time_us='):
                val_str = line.split('=', 1)[1].strip()
                if val_str.lstrip('-').isdigit():
                    us = max(0, int(val_str))
                    pct = min(99, max(1, int((us / dur_us) * 100)))
                    cur_s = int(us / 1_000_000)
                    tot_s = int(duration_sec)
                    update_job_state(
                        mux_id,
                        status="merging",
                        progress=pct,
                        stage=f"FFmpeg muxing tracks ({cur_s}s / {tot_s}s)..."
                    )
        proc.wait(timeout=timeout_sec)
    except Exception as e:
        proc.kill()
        return 1, str(e)
    stderr_txt = proc.stderr.read() if proc.stderr else ""
    return proc.returncode, stderr_txt


@app.route('/api/mux', methods=['POST'])
def mux_uploaded_streams():
    """
    Fast single-pass stream-copy mux endpoint for browser-downloaded CORS video & audio blobs.
    Supports real-time FFmpeg -progress tracking via mux_id and single-pass MP4 muxing (no 2nd-pass rewrite delay).
    """
    cleanup_downloads()
    ffmpeg_exe = get_ffmpeg()
    title = request.form.get('title') or 'YouTube_Video'
    video_id = request.form.get('video_id') or str(int(time.time()))
    resolution = (request.form.get('resolution') or 'HD').replace(' ', '_')
    mode = request.form.get('mode') or 'video'
    raw_ext = (request.form.get('raw_ext') or 'mp4').strip().lstrip('.')
    if raw_ext not in ('mp4', 'webm', 'mkv'):
        raw_ext = 'mp4'
    mux_id = request.form.get('mux_id') or uuid.uuid4().hex[:10]
    try:
        duration_sec = float(request.form.get('duration') or 0)
    except Exception:
        duration_sec = 0.0

    safe_title = sanitize_filename(title, f"video_{video_id}")

    v_file = request.files.get('video')
    a_file = request.files.get('audio')

    v_temp = os.path.join(DOWNLOADS_DIR, f"mux_v_{mux_id}.{raw_ext}")
    a_temp = os.path.join(DOWNLOADS_DIR, f"mux_a_{mux_id}.m4a")

    try:
        update_job_state(mux_id, status="merging", progress=5, stage="Starting FFmpeg track merge...")
        if mode == 'audio_mp3':
            if not a_file:
                return jsonify({"success": False, "error": "Missing audio stream."}), 400
            a_file.save(a_temp)
            out_filename = f"{safe_title}_{video_id}.mp3"
            out_file = os.path.join(DOWNLOADS_DIR, out_filename)
            cmd = [ffmpeg_exe, '-y', '-i', a_temp, '-vn', '-c:a', 'libmp3lame', '-q:a', '2', '-threads', '0', out_file]
            rc, err_txt = _run_ffmpeg_with_progress(cmd, mux_id, duration_sec, 180)
            if rc != 0:
                raise Exception(f"MP3 mux failed: {err_txt[:180]}")
        else:
            if not v_file:
                return jsonify({"success": False, "error": "Missing video stream."}), 400
            v_file.save(v_temp)
            out_filename = f"{safe_title}_{resolution}_{video_id}.mp4"
            out_file = os.path.join(DOWNLOADS_DIR, out_filename)

            if a_file:
                a_file.save(a_temp)
                # Single-pass stream copy (-c:v copy -c:a copy without -movflags +faststart 2nd pass rewrite!)
                cmd = [ffmpeg_exe, '-y', '-i', v_temp, '-i', a_temp, '-c:v', 'copy', '-c:a', 'copy', out_file]
                rc, err_txt = _run_ffmpeg_with_progress(cmd, mux_id, duration_sec, 180)
                if rc != 0:
                    cmd_fb = [ffmpeg_exe, '-y', '-i', v_temp, '-i', a_temp, '-c:v', 'copy', '-c:a', 'aac', out_file]
                    rc2, err_txt2 = _run_ffmpeg_with_progress(cmd_fb, mux_id, duration_sec, 180)
                    if rc2 != 0:
                        raise Exception(f"FFmpeg mux error: {err_txt2[:180]}")
            else:
                os.replace(v_temp, out_file)

        update_job_state(mux_id, status="completed", progress=100, stage="Muxing complete!")

        if request.args.get('binary') == '1':
            final_size = os.path.getsize(out_file) if os.path.exists(out_file) else 0
            resp = make_response(send_from_directory(DOWNLOADS_DIR, out_filename, as_attachment=True, download_name=out_filename))
            resp.headers['X-Filename'] = quote(out_filename)
            resp.headers['X-Download-Url'] = f"/files/{quote(out_filename)}"
            resp.headers['X-File-Size'] = str(final_size)
            resp.headers['Content-Length'] = str(final_size)
            return resp

        return jsonify({
            "success": True,
            "filename": out_filename,
            "download_url": f"/files/{quote(out_filename)}"
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        for tmp in (v_temp, a_temp):
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass


@app.route('/files/<path:filename>')
def serve_file(filename):
    response = make_response(send_from_directory(DOWNLOADS_DIR, filename, as_attachment=True, download_name=filename))
    response.headers['Cache-Control'] = 'public, max-age=3600'
    return response


if __name__ == '__main__':
    app.run(debug=True, port=5000)
