#!/usr/bin/env python3
"""Cloud scan for traffclip: the same anomaly scan as scan.js, run on a server.

The page posts the ids of the cameras on screen; this downloads each camera's
newest segment (about 300 KB), takes the median of its keyframes at 64x48
grayscale, and compares it with the camera's usual view from refs.js and with
this server's previous sample. Every judged camera's 64x48 view comes back
(the page judges them again against its own memory: learned and marked-usual
views), and flagged cameras also a small JPEG, so the page receives a few MB
instead of 150 MB.

The math follows scan.js (describe, similarity, structure, regimes); docs.md
"Anomaly scan" has the measurements behind the constants.

Run: python3 server/scan_server.py  (needs Python 3.10+, numpy, av, pillow:
pip install -r server/requirements.txt)
Env: PORT (default 8080).

API:
  POST /scan {"ids": [...]}   -> {"job": id, "total": n}
  GET  /scan/<job>            -> {"done", "total", "finished", and when finished
                                  "at", "scanned", "offline", "unclear", "results",
                                  "views": {id: base64 64x48 gray} for every judged camera}
  GET  /health                -> {"ok": true, "cameras": n}
"""

import base64
import datetime
import http.client
import io
import json
import math
import os
import secrets
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
import av  # noqa: E402  (PyAV: ffmpeg's libraries in-process; launching ffmpeg cost 0.7 s a camera on Deployxa)
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402

ROOT = os.environ.get("TRAFFCLIP_ROOT", os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
W, H = 64, 48
TOP = 11            # rows holding the burned-in caption and clock
T = {"day": 0.35, "night": 0.25}  # similarity below this means a different view (scan.js SCAN_T)
MOVED = 0.2         # below this against the previous sample, a fresh change
STRUCTURE = 0.1     # less edge structure than this can't be judged
PER_HOST = 4        # requests at a time per stream server, as in the page
DECODERS = 2        # decodes at a time; the free plan has 512 MB and half a CPU
FRESH = 120         # a camera sampled this recently (s) is not downloaded again
LAST_KEEP = 3 * 3600
JOB_KEEP = 15 * 60
ABANDON = 30        # a scan nobody has polled for this long (s) stops downloading
UA = "Mozilla/5.0 traffclip-scan"


def load_js(name):
    with open(os.path.join(ROOT, name)) as f:
        src = f.read()
    start = src.index("=") + 1
    return json.loads(src[start:src.rindex(";")].strip())


CAMS = {c["id"]: c for c in load_js("cameras.js")}
try:
    _refs = load_js("refs.js")
except FileNotFoundError:
    _refs = {}

REGION_CENTER = {}
for _c in CAMS.values():
    if _c.get("lat") is None:
        continue
    r = REGION_CENTER.setdefault(_c["region"], [0.0, 0.0, 0])
    r[0] += _c["lat"]
    r[1] += _c["lon"]
    r[2] += 1


# ---- image comparison (ports of scan.js) ----------------------------------------

def describe(g):
    g = g.reshape(H, W).astype(np.float32)
    gx = np.zeros_like(g)
    gy = np.zeros_like(g)
    gx[:, 1:-1] = g[:, 2:] - g[:, :-2]
    gy[1:-1, :] = g[2:, :] - g[:-2, :]
    mag = np.hypot(gx, gy)
    lit = g >= 215
    halo = lit.copy()
    halo[1:, :] |= lit[:-1, :]
    halo[:-1, :] |= lit[1:, :]
    halo[:, 1:] |= lit[:, :-1]
    halo[:, :-1] |= lit[:, 1:]
    ok = ~halo
    ok[:TOP, :] = False
    strong = np.sort(mag[ok & (mag > 0)])
    scale = strong[int(0.9 * (len(strong) - 1))] if len(strong) else 1.0
    w = np.minimum(mag / (scale + 1e-6), 1.0)
    d = mag * mag + 1e-6
    c = np.where(ok, (gx * gx - gy * gy) / d * w, 0).astype(np.float32)
    s = np.where(ok, 2 * gx * gy / d * w, 0).astype(np.float32)
    return c, s


def similarity(a, b, r=4):
    ac, as_ = a
    bc, bs = b
    best = -1.0
    for dy in range(-r, r + 1):
        y0, y1 = max(TOP, TOP + dy), min(H, H + dy)
        for dx in range(-r, r + 1):
            x0, x1 = max(0, dx), min(W, W + dx)
            pa = ac[y0:y1, x0:x1], as_[y0:y1, x0:x1]
            pb = bc[y0 - dy:y1 - dy, x0 - dx:x1 - dx], bs[y0 - dy:y1 - dy, x0 - dx:x1 - dx]
            num = float((pa[0] * pb[0]).sum() + (pa[1] * pb[1]).sum())
            na = float((pa[0] ** 2).sum() + (pa[1] ** 2).sum())
            nb = float((pb[0] ** 2).sum() + (pb[1] ** 2).sum())
            best = max(best, num / (math.sqrt(na * nb) + 1e-6))
    return best


def structure(g):
    g = g.reshape(H, W).astype(np.float32)
    lit = g >= 215
    near = lit.copy()
    near[:, 1:] |= lit[:, :-1]
    near[:, :-1] |= lit[:, 1:]
    near[1:, :] |= lit[:-1, :]
    near[:-1, :] |= lit[1:, :]
    gx = np.zeros_like(g)
    gy = np.zeros_like(g)
    gx[:, 1:-1] = g[:, 2:] - g[:, :-2]
    gy[1:-1, :] = g[2:, :] - g[:-2, :]
    edge = np.hypot(gx, gy) > 16
    edge[:, 0] = edge[:, -1] = False
    edge[:TOP, :] = False
    return int((edge & ~near).sum()) / ((H - TOP) * W)


_ref_cache = {}


def refs_for(regime, cam_id):
    """The camera's usual views for one light; refs.js stores up to three back to back."""
    key = (regime, cam_id)
    if key not in _ref_cache:
        px = base64.b64decode(_refs.get(regime, {}).get(cam_id) or "")
        _ref_cache[key] = [describe(np.frombuffer(px[i:i + W * H], np.uint8)) for i in range(0, len(px) - W * H + 1, W * H)]
    return _ref_cache[key]


# ---- light: which usual view applies --------------------------------------------

def sun_elevation(lat, lon, d):
    rad = math.pi / 180
    start = datetime.datetime(d.year, 1, 1, tzinfo=datetime.timezone.utc)
    g = 2 * math.pi / 365 * ((d - start).total_seconds() / 86400 - 0.5)
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    minutes = d.hour * 60 + d.minute + d.second / 60
    hour = ((minutes + eqt + 4 * lon) / 4 - 180) * rad
    cos = math.sin(lat * rad) * math.sin(decl) + math.cos(lat * rad) * math.cos(decl) * math.cos(hour)
    return 90 - math.acos(min(1, max(-1, cos))) / rad


def regimes(c, when):
    r = REGION_CENTER.get(c["region"])
    if c.get("lat") is not None:
        lat, lon = c["lat"], c["lon"]
    elif r:
        lat, lon = r[0] / r[2], r[1] / r[2]
    else:
        lat, lon = 31, -91.5
    e = sun_elevation(lat, lon, when)
    return ["day"] if e > 3 else ["night"] if e < -3 else ["day", "night"]


# ---- one camera ---------------------------------------------------------------------

_conns = threading.local()  # per thread, one kept-alive connection per stream server


def get(url, timeout=15):
    # a fresh TLS handshake per request was most of a 4 s camera on Deployxa
    u = urllib.parse.urlsplit(url)
    pool = _conns.__dict__.setdefault("pool", {})
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    for attempt in (0, 1):
        conn = pool.get(u.netloc)
        if conn is None:
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = pool[u.netloc] = cls(u.netloc, timeout=timeout)
        try:
            conn.timeout = timeout
            conn.request("GET", path, headers={"User-Agent": UA})
            r = conn.getresponse()
            body = r.read()
        except (OSError, http.client.HTTPException):
            conn.close()
            pool.pop(u.netloc, None)
            if attempt:
                raise
            continue
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}")
        return body


def newest_segment(url):
    lines = lambda text: [l for l in text.splitlines() if l and not l.startswith("#")]
    master = get(url).decode("utf-8", "replace")
    if not master.startswith("#EXTM3U"):
        raise RuntimeError("offline")
    list_url, playlist = url, master
    if "#EXT-X-STREAM-INF" in master:
        list_url = urllib.parse.urljoin(url, lines(master)[0])
        playlist = get(list_url).decode("utf-8", "replace")
    segs = lines(playlist)
    if not segs:
        raise RuntimeError("offline")
    return get(urllib.parse.urljoin(list_url, segs[-1]), 30)


_decoders = threading.Semaphore(DECODERS)


def keyframes(data):
    """Decode a segment's keyframes. Returns (64x48 grays, first frame, pixel aspect)."""
    grays, first = [], None
    with _decoders, av.open(io.BytesIO(data), format="mpegts") as box:
        st = box.streams.video[0]
        st.codec_context.skip_frame = "NONKEY"
        st.codec_context.thread_type = "NONE"  # one thread; the container has half a CPU
        for f in box.decode(st):
            if first is None:
                first = f
            g = f.reformat(width=W, height=H, format="gray", interpolation="AREA").to_ndarray()
            grays.append(np.ascontiguousarray(g[:H, :W]).reshape(-1))
        sar = st.codec_context.sample_aspect_ratio
    return grays, first, float(sar) if sar else 1.0


def keyframe_median(grays):
    if not grays:
        raise RuntimeError("decode failed")
    # the page takes the upper middle value; np.median would average two
    return np.sort(np.stack(grays), axis=0)[len(grays) >> 1].copy()


def thumbnail(frame, sar):
    # same shape as the page's thumbnails: 192 px wide, the stream's pixel aspect applied
    if frame is None:
        return None
    h = max(2, round(192 * frame.height / (frame.width * sar) / 2) * 2)
    rgb = frame.reformat(width=192, height=h, format="rgb24", interpolation="AREA").to_ndarray()
    buf = io.BytesIO()
    Image.fromarray(np.ascontiguousarray(rgb[:h, :192])).save(buf, "JPEG", quality=80)
    return base64.b64encode(buf.getvalue()).decode()


# ---- shared memory: recent samples and the previous sample per camera -------------------

_lock = threading.Lock()
_recent = {}      # id -> (t, outcome); outcome is a view dict ("off" when flagged), "unclear" or "offline"
_last = {}        # id -> (t, light, gray), the sample before the current one
_inflight = {}    # id -> threading.Event
_timing = {"cameras": 0, "download": 0.0, "decode": 0.0, "judge": 0.0}  # seconds, summed; shown on /health


def judge(c, gray, thumb, when):
    if structure(gray) < STRUCTURE:
        return "unclear"
    cur = describe(gray)
    light = regimes(c, when)
    t = min(T[r] for r in light)
    usual = [u for r in light for u in refs_for(r, c["id"])]
    with _lock:
        last = _last.get(c["id"])
        _last[c["id"]] = (when.timestamp(), light, gray)
    home = max(similarity(cur, u) for u in usual) if usual else None
    recent = last and when.timestamp() - last[0] < LAST_KEEP and any(r in light for r in last[1])
    prev = similarity(cur, describe(last[2])) if recent else None
    off = home < t if home is not None else prev is not None and prev < t
    view = base64.b64encode(gray.tobytes()).decode()
    if not off:
        return {"id": c["id"], "gray": view}
    moved = prev is not None and prev < MOVED
    return {"id": c["id"], "off": True, "home": home, "moved": moved, "light": light, "gray": view, "jpeg": thumb(),
            "reason": "moved since last scan" if moved else "off its usual view"}


def sample(cam_id):
    """The outcome for one camera, reusing one sampled within FRESH seconds."""
    while True:
        with _lock:
            hit = _recent.get(cam_id)
            if hit and time.time() - hit[0] < FRESH:
                return hit[1]
            ev = _inflight.get(cam_id)
            if not ev:
                ev = _inflight[cam_id] = threading.Event()
                break
        ev.wait(90)
    when = datetime.datetime.now(datetime.timezone.utc)
    t0 = time.time()
    t1 = t2 = None
    try:
        data = newest_segment(CAMS[cam_id]["url"])
        t1 = time.time()
        grays, first, sar = keyframes(data)
        gray = keyframe_median(grays)
        t2 = time.time()
        outcome = judge(CAMS[cam_id], gray, lambda: thumbnail(first, sar), when)
    except Exception:
        outcome = "offline"
    if t2:
        with _lock:
            _timing["cameras"] += 1
            _timing["download"] += t1 - t0
            _timing["decode"] += t2 - t1
            _timing["judge"] += time.time() - t2
    with _lock:
        _recent[cam_id] = (time.time(), outcome)
        _inflight.pop(cam_id, None)
    ev.set()
    return outcome


# ---- jobs -----------------------------------------------------------------------------

_jobs = {}
_pools = {}


def pool_for(host):
    with _lock:
        if host not in _pools:
            _pools[host] = ThreadPoolExecutor(PER_HOST)
        return _pools[host]


def start_job(ids):
    ids = [i for i in dict.fromkeys(ids) if i in CAMS]
    job = {"done": 0, "total": len(ids), "finished": False, "at": time.time(), "t": time.time(), "seen": time.time(),
           "results": [], "views": {}, "offline": 0, "unclear": 0}
    jid = secrets.token_urlsafe(9)
    with _lock:
        for k in [k for k, j in _jobs.items() if time.time() - j["t"] > JOB_KEEP]:
            del _jobs[k]
        _jobs[jid] = job

    def one(cam_id):
        # the page stopped the scan or went away: skip the remaining cameras
        out = "offline" if time.time() - job["seen"] > ABANDON else sample(cam_id)
        with _lock:
            if out == "offline":
                job["offline"] += 1
            elif out == "unclear":
                job["unclear"] += 1
            elif out:
                job["views"][out["id"]] = out["gray"]
                if out.get("off"):
                    job["results"].append({k: v for k, v in out.items() if k != "off"})
            job["done"] += 1
            if job["done"] == job["total"]:
                job["results"].sort(key=lambda r: r["home"] or 0)
                job["scanned"] = job["total"] - job["offline"]
                job["finished"] = True

    if not ids:
        job.update(finished=True, scanned=0)
    for i in ids:
        pool_for(urllib.parse.urlsplit(CAMS[i]["url"]).netloc.lower()).submit(one, i)
    return jid, job


# ---- http ------------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def send(self, code, body):
        data = json.dumps(body, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # the page runs from file://, whose origin is "null"
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("", "/health"):
            with _lock:
                n = _timing["cameras"] or 1
                per = {k: round(v / n, 3) for k, v in _timing.items() if k != "cameras"}
                body = {"ok": True, "cameras": len(CAMS), "refs": bool(_refs),
                        "sampled": _timing["cameras"], "seconds_per_camera": per}
            return self.send(200, body)
        if path == "/bench":
            # how much CPU this container really gets: one camera's comparison, idle or not
            g = np.random.default_rng(0).integers(0, 200, W * H, dtype=np.uint8)
            t = time.time()
            similarity(describe(g), describe(g[::-1].copy()))
            out = {"compare_seconds": round(time.time() - t, 3),
                   "jobs_running": sum(not j["finished"] for j in list(_jobs.values()))}
            if "full" in self.path:
                t = time.time()
                data = newest_segment(CAMS["br-cam-001"]["url"])
                out["download_seconds"] = round(time.time() - t, 3)
                t = time.time()
                keyframe_median(keyframes(data)[0])
                out["decode_seconds"] = round(time.time() - t, 3)
                out["segment_kb"] = len(data) // 1024
            return self.send(200, out)
        if path.startswith("/scan/"):
            with _lock:
                job = _jobs.get(path[6:])
                if job:
                    job["seen"] = time.time()
                body = dict(job, results=list(job["results"])) if job else None
            if not body:
                return self.send(404, {"error": "no such scan"})
            if not body["finished"]:
                body.pop("results")
            return self.send(200, body)
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") != "/scan":
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 100_000:
                raise ValueError
            ids = json.loads(self.rfile.read(n) or b"{}").get("ids")
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise ValueError
        except ValueError:
            return self.send(400, {"error": "send {\"ids\": [camera ids]}"})
        jid, job = start_job(ids)
        self.send(200, {"job": jid, "total": job["total"]})

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"traffclip scan server on :{port}, {len(CAMS)} cameras, refs {'loaded' if _refs else 'missing'}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
