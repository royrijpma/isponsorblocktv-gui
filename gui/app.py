"""Sidecar web-GUI voor iSponsorBlockTV. Past de originele container niet aan."""
import json
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone

import docker
from docker.errors import APIError, NotFound
from flask import Flask, Response, jsonify, render_template, request

DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
STATS_PATH = os.path.join(DATA_DIR, "stats.json")
TARGET = os.environ.get("TARGET_CONTAINER", "isponsorblocktv")
IMAGE_REPO = os.environ.get("IMAGE_REPO", "ghcr.io/dmunozv04/isponsorblocktv")
GUI_PASSWORD = os.environ.get("GUI_PASSWORD", "")

CATEGORIES = ["sponsor", "selfpromo", "exclusive_access", "interaction",
              "intro", "outro", "preview", "filler", "music_offtopic", "hook"]
PRESET_TAGS = ["latest", "close-ads-5s"]

VERSION = "2026-11-29.24"
app = Flask(__name__)
client = docker.from_env()
file_lock = threading.Lock()
log_buffer = deque(maxlen=500)
ANSI = re.compile(r"\x1b\[[0-9;]*m")
LONG_TOKEN = re.compile(r"(iSponsorBlockTV-[A-Za-z0-9_-]+)|[A-Za-z0-9_-]{45,}")  # o.a. lounge tokens: nooit tonen


# ---------- helpers ----------
def atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp, path)


def today():
    return datetime.now().strftime("%Y-%m-%d")


def load_stats():
    try:
        with open(STATS_PATH, encoding="utf-8") as f:
            s = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    s.setdefault("total", {"muted": 0, "skipped_ads": 0, "segments": 0})
    s.setdefault("days", {})
    if "since" not in s:
        s["since"] = min(s["days"]) if s["days"] else today()
        try:
            atomic_write(STATS_PATH, s)
        except OSError:
            pass
    return s


stats = load_stats()


def bump(kind):
    with file_lock:
        stats["total"][kind] += 1
        day = stats["days"].setdefault(today(), {"muted": 0, "skipped_ads": 0, "segments": 0})
        day[kind] += 1
        # bewaar max 60 dagen
        for old in sorted(stats["days"])[:-60]:
            del stats["days"][old]
        atomic_write(STATS_PATH, stats)


AD_SKIP = re.compile(r"skipping ad|ad cannot be skipped|scheduling ad dance", re.I)
MUTE = re.compile(r"(?<![a-z])muting", re.I)
SEGMENT = re.compile(r"skipping segment", re.I)


def classify(line):
    msg = line.split(" - ", 3)[-1]
    if SEGMENT.search(msg):
        return "segments"
    if AD_SKIP.search(msg):
        return "skipped_ads"
    if MUTE.search(msg):
        return "muted"
    return None


# ---------- log collector ----------
def handle_line(line, count=True):
    line = ANSI.sub("", line).rstrip()
    if not line:
        return
    line = LONG_TOKEN.sub(lambda m: m.group(1) or (m.group(0)[:6] + "…"), line)
    log_buffer.append(line)
    if count:
        kind = classify(line)
        if kind:
            bump(kind)


collector_state = {"error": None, "streaming": False, "prefilled": 0, "container": None}


def collector():
    since = int(time.time())
    prefilled = None
    while True:
        try:
            collector_state["streaming"] = False
            c = client.containers.get(TARGET)
            collector_state["container"] = c.status
            if c.status != "running":
                collector_state["error"] = f"Container '{TARGET}' draait niet (status: {c.status})."
                time.sleep(3)
                continue
            if prefilled != c.id:
                prefilled = c.id
                old = c.logs(tail=300).decode("utf-8", "replace").splitlines()
                for l in old:
                    handle_line(l, count=False)
                collector_state["prefilled"] = len(old)
                since = int(time.time())
            collector_state["error"] = None
            collector_state["streaming"] = True
            buf = b""
            for chunk in c.logs(stream=True, follow=True, since=since, tail=0):
                since = int(time.time())
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    handle_line(raw.decode("utf-8", "replace"))
            time.sleep(2)
        except NotFound:
            collector_state["error"] = f"Container '{TARGET}' niet gevonden (TARGET_CONTAINER klopt niet?)."
            time.sleep(5)
        except Exception as e:
            collector_state["error"] = f"{type(e).__name__}: {e}"
            print("collector error:", collector_state["error"], flush=True)
            time.sleep(5)


threading.Thread(target=collector, daemon=True, name="log-collector").start()


# ---------- config ----------
def read_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_config(mute_ads, skip_ads, categories):
    with file_lock:
        cfg = read_config()  # alleen deze velden aanpassen; rest blijft intact
        with open(CONFIG_PATH + ".bak", "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=4, ensure_ascii=False)
        cfg["mute_ads"] = bool(mute_ads)
        cfg["skip_ads"] = bool(skip_ads)
        cfg["skip_categories"] = [c for c in categories if c in CATEGORIES]
        atomic_write(CONFIG_PATH, cfg)


def modify_devices(fn):
    """Pas config['devices'] aan, bewaar een back-up en herstart de container."""
    with file_lock:
        cfg = read_config()
        with open(CONFIG_PATH + ".bak", "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=4, ensure_ascii=False)
        cfg["devices"] = fn(list(cfg.get("devices", [])))
        atomic_write(CONFIG_PATH, cfg)
    client.containers.get(TARGET).restart(timeout=15)


async def _pair(code):
    from pyytlounge import YtLoungeApi
    async with YtLoungeApi("iSponsorBlockTV") as api:
        if not await api.pair(code):
            raise ValueError("Koppelen mislukt: controleer de code op de tv.")
        name = getattr(api, "screen_name", None) or "YouTube on TV"
        return api.auth.screen_id, name


# ---------- tijdelijk pauzeren van iSponsorBlockTV voor een tv ----------
PAUSE_PATH = os.path.join(DATA_DIR, "paused_devices.json")


def load_pause():
    try:
        with open(PAUSE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def pause_device(sid, minutes):
    with file_lock:
        cfg = read_config()
        dev = next((x for x in cfg.get("devices", []) if x.get("screen_id") == sid), None)
        if not dev:
            raise ValueError("Tv niet gevonden in config.")
        pause = load_pause()
        pause[sid] = {"device": dev, "until": int(time.time() + minutes * 60)}
        atomic_write(PAUSE_PATH, pause)  # eerst opslaan, zodat de tv nooit kwijtraakt
        with open(CONFIG_PATH + ".bak", "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=4, ensure_ascii=False)
        cfg["devices"] = [x for x in cfg.get("devices", []) if x.get("screen_id") != sid]
        atomic_write(CONFIG_PATH, cfg)
    client.containers.get(TARGET).restart(timeout=15)


def resume_device(sid):
    with file_lock:
        pause = load_pause()
        entry = pause.get(sid)
        if not entry:
            return False
        cfg = read_config()
        devs = cfg.get("devices", [])
        if not any(x.get("screen_id") == sid for x in devs):
            devs.append(entry["device"])
            cfg["devices"] = devs
            atomic_write(CONFIG_PATH, cfg)
        del pause[sid]
        atomic_write(PAUSE_PATH, pause)
    client.containers.get(TARGET).restart(timeout=15)
    return True


def resume_loop():
    while True:
        try:
            now = time.time()
            for sid, e in list(load_pause().items()):
                if e.get("until", 0) <= now:
                    resume_device(sid)
        except Exception as ex:
            print("resume error:", ex, flush=True)
        time.sleep(15)


threading.Thread(target=resume_loop, daemon=True, name="resume").start()


# ---------- model per tv (eenmalig, korte verbinding) ----------
INFO_PATH = os.path.join(DATA_DIR, "device_info.json")


def load_info():
    try:
        with open(INFO_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


async def _fetch_model(sid, name):
    from pyytlounge import YtLoungeApi
    async with YtLoungeApi("iSponsorBlockTV-GUI") as api:
        await api.pair_with_screen_id(sid, name)
        if not await api.is_available():
            raise ValueError("De tv staat niet aan of is niet bereikbaar.")
        if not await api.connect():
            raise ValueError("Verbinden met de tv is mislukt.")
        try:
            model = api.screen_device_name
        finally:
            try:
                await api.disconnect()
            except Exception:
                pass
    if not model:
        raise ValueError("De tv geeft geen modelinformatie door.")
    return model


# ---------- afstandsbediening (korte verbinding per commando) ----------
CONTROL_ACTIONS = {"play", "pause", "next", "previous", "skip_ad", "volume", "play_video"}


def parse_video_id(text):
    text = (text or "").strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[\w-]{11}", text):
        return text
    raise ValueError("Geen geldige YouTube-link of video-ID.")


async def _control(sid, name, action, value):
    import asyncio
    from pyytlounge import YtLoungeApi
    async with YtLoungeApi("iSponsorBlockTV-GUI") as api:
        await api.pair_with_screen_id(sid, name)
        if not await api.is_available():
            raise ValueError("De tv staat niet aan of is niet bereikbaar.")
        if not await api.connect():
            raise ValueError("Verbinden met de tv is mislukt.")
        try:
            if action == "volume":
                ok = await api.set_volume(max(0, min(100, int(value))))
            elif action == "play_video":
                ok = await api.play_video(parse_video_id(value))
            else:
                ok = await getattr(api, action)()
            await asyncio.sleep(0.4)
            if not ok:
                raise ValueError("De tv heeft het commando niet aangenomen.")
        finally:
            try:
                await api.disconnect()
            except Exception:
                pass
    return ok


# ---------- eigen instellingen van de GUI ----------
SETTINGS_PATH = os.path.join(DATA_DIR, "gui_settings.json")


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return {"poll": True, **json.load(f)}
    except (FileNotFoundError, json.JSONDecodeError):
        return {"poll": True}


def gui_log(msg):
    """Zet een regel over wat de GUI zelf bij een tv doet in het logvenster."""
    handle_line(datetime.now().strftime("%Y-%m-%d %H:%M:%S,000") + " - GUI - INFO - " + msg, count=False)


# ---------- online-status per tv (alleen lezen) ----------
avail = {}


async def _check_all(devices):
    from pyytlounge import YtLoungeApi
    for d in devices:
        sid = d.get("screen_id")
        if not sid:
            continue
        try:
            async with YtLoungeApi("iSponsorBlockTV-GUI") as api:
                await api.pair_with_screen_id(sid, d.get("name"))
                now = await api.is_available()
            if avail.get(sid) != now:
                gui_log(f"Online-status {d.get('name')}: {'online' if now else 'offline'}")
            avail[sid] = now
        except Exception:
            avail[sid] = None


def availability_loop():
    import asyncio
    was_on = None
    while True:
        on = load_settings()["poll"]
        if on != was_on:
            gui_log("Online-controle " + ("aan (elke 30 s)" if on else "uit: de GUI vraagt niets meer aan YouTube"))
            was_on = on
        if on:
            try:
                asyncio.run(_check_all(read_config().get("devices", [])))
            except Exception:
                pass
            time.sleep(30)
        else:
            avail.clear()
            time.sleep(5)


threading.Thread(target=availability_loop, daemon=True, name="availability").start()


# ---------- container ----------
def container_info():
    try:
        c = client.containers.get(TARGET)
    except NotFound:
        return {"exists": False}
    image_ref = c.attrs["Config"]["Image"]
    started = c.attrs["State"].get("StartedAt")
    uptime = None
    if c.status == "running" and started:
        dt = datetime.fromisoformat(started[:26].rstrip("Z") + "+00:00")
        uptime = int((datetime.now(timezone.utc) - dt).total_seconds())
    return {"exists": True, "status": c.status, "image": image_ref,
            "tag": image_ref.rsplit(":", 1)[1] if ":" in image_ref.split("/")[-1] else "latest",
            "image_id": c.attrs["Image"][7:19], "uptime": uptime}


video_cache = {}


def video_info(vid):
    """Titel en kanaal via YouTube oEmbed (geen API-sleutel). Haalt op de achtergrond op."""
    if vid in video_cache:
        return video_cache[vid]
    video_cache[vid] = None

    def fetch():
        import urllib.request
        try:
            url = f"https://www.youtube.com/oembed?format=json&url=https://www.youtube.com/watch?v={vid}"
            with urllib.request.urlopen(url, timeout=6) as r:
                j = json.load(r)
            video_cache[vid] = {"title": j.get("title"), "channel": j.get("author_name")}
        except Exception:
            video_cache[vid] = {"title": None, "channel": None}
        if len(video_cache) > 200:
            video_cache.pop(next(iter(video_cache)))
    threading.Thread(target=fetch, daemon=True).start()
    return None


def device_status(cfg):
    """Koppel logregels aan tv's. De logger heet iSponsorBlockTV-<id>."""
    import hashlib
    lines = list(log_buffer)
    devices = cfg.get("devices", [])
    logger_re = re.compile(r"iSponsorBlockTV-([0-9A-Za-z_-]+)")
    seen = []
    for l in lines:
        m = logger_re.search(l)
        if m and m.group(1) not in seen:
            seen.append(m.group(1))

    assigned = {}
    for i, d in enumerate(devices):
        sid = d.get("screen_id") or ""
        cands = {sid, hashlib.sha256(sid.encode()).hexdigest()} if sid else set()
        for lid in seen:
            if lid in cands:
                assigned[i] = lid
    free_ids = [x for x in seen if x not in assigned.values()]
    free_devs = [i for i in range(len(devices)) if i not in assigned]
    if len(free_ids) == 1 and len(free_devs) == 1:
        assigned[free_devs[0]] = free_ids[0]

    out = []
    for i, d in enumerate(devices):
        name = d.get("name") or d.get("screen_id", "?")
        lid = assigned.get(i)
        mine = [l for l in lines if lid and ("iSponsorBlockTV-" + lid) in l]
        useful = [l for l in mine if re.search(r"Playing video|Skipping|[Aa]d |muting|Getting segments|Replaying", l)]
        last = useful[-1] if useful else (mine[-1] if mine else "")
        low = last.lower()
        connected = bool(last) and not any(w in low for w in ("disconnect", "lost", "error", "failed"))
        video = None
        for l in reversed(mine):
            m = re.search(r"(?:Playing video|Getting segments for next video:)\s+([\w-]{11})\b", l)
            if m:
                video = m.group(1)
                break
        shown = last.split(" - ", 3)[-1] if last else ""
        ago = None
        m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)", last)
        if m:
            try:
                ago = int((datetime.now() - datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")).total_seconds())
            except ValueError:
                pass
        out.append({"screen_id": d.get("screen_id"), "name": name, "connected": connected,
                    "online": avail.get(d.get("screen_id")), "ago": ago,
                    "model": load_info().get(d.get("screen_id") or "", {}).get("model"),
                    "volume": load_info().get(d.get("screen_id") or "", {}).get("volume"),
                    "video": video, "info": video_info(video) if video else None,
                    "last": shown[-160:]})
    return out


def recreate(target_tag, force=False):
    old = client.containers.get(TARGET)
    a = old.attrs
    new_ref = f"{IMAGE_REPO}:{target_tag}"
    old_ref = a["Config"]["Image"]
    client.images.pull(IMAGE_REPO, tag=target_tag)
    new_img = client.images.get(new_ref)
    if not force and new_img.id == a["Image"] and new_ref == old_ref:
        return {"updated": False, "message": f"Geen nieuwe versie voor '{target_tag}'. Je draait al de nieuwste."}

    hc = a["HostConfig"]
    kwargs = dict(
        name=TARGET, detach=True,
        environment=a["Config"].get("Env") or [],
        volumes=hc.get("Binds") or [],
        network_mode=hc.get("NetworkMode", "host"),
        restart_policy=hc.get("RestartPolicy") or {"Name": "unless-stopped"},
        labels=a["Config"].get("Labels") or {},
    )
    old_image_id = a["Image"]
    old.stop(timeout=15)
    old.remove()
    try:
        client.containers.run(new_ref, **kwargs)
    except Exception:
        client.containers.run(old_image_id, **kwargs)  # rollback
        raise
    return {"updated": True, "message": f"Container opnieuw aangemaakt met {new_ref}."}


# ---------- auth ----------
@app.before_request
def auth():
    if not GUI_PASSWORD:
        return None
    a = request.authorization
    if a and a.username == "admin" and a.password == GUI_PASSWORD:
        return None
    return Response("Login vereist", 401, {"WWW-Authenticate": 'Basic realm="iSponsorBlockTV"'})


@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, max-age=0"
    return resp


# ---------- routes ----------
@app.route("/")
def index():
    return render_template("index.html", categories=CATEGORIES, presets=PRESET_TAGS)


@app.route("/api/status")
def api_status():
    try:
        cfg = read_config()
    except Exception as e:
        cfg = {}
        cfg_error = str(e)
    else:
        cfg_error = None
    with file_lock:
        s = json.loads(json.dumps(stats))
    day = s["days"].get(today(), {"muted": 0, "skipped_ads": 0, "segments": 0})
    return jsonify({
        "container": container_info(),
        "stats": {"total": s["total"], "today": day, "since": s.get("since")},
        "config": {"mute_ads": cfg.get("mute_ads", False), "skip_ads": cfg.get("skip_ads", False),
                   "skip_categories": cfg.get("skip_categories", [])},
        "config_error": cfg_error,
        "devices": device_status(cfg),
        "logs": list(log_buffer)[-30:],
        "version": VERSION,
        "settings": load_settings(),
        "collector": dict(collector_state, lines=len(log_buffer)),
        "paused": [{"screen_id": k, "name": v["device"].get("name"), "left": max(0, int(v["until"] - time.time()))}
                   for k, v in load_pause().items()],
    })


@app.route("/api/config", methods=["POST"])
def api_config():
    d = request.get_json(force=True)
    try:
        save_config(d.get("mute_ads"), d.get("skip_ads"), d.get("skip_categories", []))
        client.containers.get(TARGET).restart(timeout=15)
        return jsonify({"ok": True, "message": "Opgeslagen en herstart."})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/devices/remove", methods=["POST"])
def api_dev_remove():
    sid = (request.get_json(force=True).get("screen_id") or "")
    try:
        modify_devices(lambda ds: [d for d in ds if d.get("screen_id") != sid])
        return jsonify({"ok": True, "message": "Tv ontkoppeld en herstart."})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/devices/rename", methods=["POST"])
def api_dev_rename():
    d = request.get_json(force=True)
    sid, name = d.get("screen_id"), (d.get("name") or "").strip()
    if not name:
        return jsonify({"ok": False, "message": "Naam is leeg."}), 400

    def fn(ds):
        for x in ds:
            if x.get("screen_id") == sid:
                x["name"] = name
        return ds
    try:
        modify_devices(fn)
        return jsonify({"ok": True, "message": "Naam aangepast en herstart."})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/devices/add", methods=["POST"])
def api_dev_add():
    import asyncio
    d = request.get_json(force=True)
    code = re.sub(r"\D", "", d.get("code") or "")
    if len(code) < 6:
        return jsonify({"ok": False, "message": "Vul de tv-code in (cijfers)."}), 400
    try:
        sid, auto_name = asyncio.run(_pair(code))
        name = (d.get("name") or "").strip() or auto_name

        def fn(ds):
            if any(x.get("screen_id") == sid for x in ds):
                raise ValueError("Deze tv is al gekoppeld.")
            ds.append({"screen_id": sid, "name": name, "offset": 0})
            return ds
        modify_devices(fn)
        return jsonify({"ok": True, "message": f"'{name}' gekoppeld en herstart."})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/devices/info", methods=["POST"])
def api_dev_info():
    import asyncio
    sid = request.get_json(force=True).get("screen_id") or ""
    try:
        dev = next((x for x in read_config().get("devices", []) if x.get("screen_id") == sid), None)
        if not dev:
            return jsonify({"ok": False, "message": "Tv niet gevonden in config."}), 404
        gui_log(f"Model ophalen bij {dev.get('name')} (maakt een korte verbinding)")
        model = asyncio.run(_fetch_model(sid, dev.get("name")))
        with file_lock:
            info = load_info()
            info.setdefault(sid, {}).update({"model": model, "fetched": int(time.time())})
            atomic_write(INFO_PATH, info)
        return jsonify({"ok": True, "message": f"Model: {model}"})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e) or type(e).__name__}), 500


@app.route("/api/settings", methods=["POST"])
def api_settings():
    d = request.get_json(force=True)
    try:
        with file_lock:
            st = load_settings()
            if "poll" in d:
                st["poll"] = bool(d["poll"])
            atomic_write(SETTINGS_PATH, st)
        return jsonify({"ok": True, "message": "Online-controle " + ("aan." if st["poll"] else "uit.")})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


@app.route("/api/devices/control", methods=["POST"])
def api_dev_control():
    import asyncio
    d = request.get_json(force=True)
    action = d.get("action")
    if action not in CONTROL_ACTIONS:
        return jsonify({"ok": False, "message": "Onbekende actie."}), 400
    try:
        dev = next((x for x in read_config().get("devices", []) if x.get("screen_id") == d.get("screen_id")), None)
        if not dev:
            return jsonify({"ok": False, "message": "Tv niet gevonden in config."}), 404
        gui_log(f"Opdracht '{action}' naar {dev.get('name')}" + (f" ({d.get('value')})" if d.get("value") is not None and action == "volume" else ""))
        asyncio.run(_control(dev["screen_id"], dev.get("name"), action, d.get("value")))
        if action == "volume":
            with file_lock:
                info = load_info()
                info.setdefault(dev["screen_id"], {})["volume"] = max(0, min(100, int(d.get("value"))))
                atomic_write(INFO_PATH, info)
        return jsonify({"ok": True, "message": "Verstuurd."})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e) or type(e).__name__}), 500


@app.route("/api/devices/pause", methods=["POST"])
def api_dev_pause():
    d = request.get_json(force=True)
    try:
        minutes = int(d.get("minutes"))
        if not 1 <= minutes <= 1440:
            raise ValueError("Kies 1 tot 1440 minuten.")
        pause_device(d.get("screen_id"), minutes)
        return jsonify({"ok": True, "message": f"Bypass actief voor {minutes} min."})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e) or type(e).__name__}), 500


@app.route("/api/devices/resume", methods=["POST"])
def api_dev_resume():
    try:
        ok = resume_device(request.get_json(force=True).get("screen_id"))
        return jsonify({"ok": ok, "message": "Bypass gestopt." if ok else "Deze tv was niet gepauzeerd."})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e) or type(e).__name__}), 500


@app.route("/api/self-restart", methods=["POST"])
def api_self_restart():
    ref = os.environ.get("HOSTNAME") or "isponsorblocktv-gui"
    try:
        me = client.containers.get(ref)
    except Exception:
        try:
            me = client.containers.get("isponsorblocktv-gui")
        except Exception as e:
            return jsonify({"ok": False, "message": f"Eigen container niet gevonden: {e}"}), 500
    # Met een kleine vertraging, zodat dit antwoord nog aankomt.
    threading.Timer(1.0, lambda: me.restart(timeout=10)).start()
    return jsonify({"ok": True, "message": "GUI herstart en haalt de nieuwste code op. Even geduld…"})


@app.route("/api/update", methods=["POST"])
def api_update():
    d = request.get_json(force=True)
    tag = (d.get("tag") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
        return jsonify({"ok": False, "message": "Ongeldige tag."}), 400
    try:
        return jsonify({"ok": True, **recreate(tag, bool(d.get("force")))})
    except Exception as e:
        return jsonify({"ok": False, "message": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8095)
