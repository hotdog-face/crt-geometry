"""geo.py : a phone/desktop web remote for a CRT's service-menu geometry and convergence.

Run:  python3 geo.py [--tv sony-kv40xbr800] [--dry-run]     then open http://localhost:8097 (or http://<computer-ip>:8097 on a phone)

Needs: an M5Stack ATOM Lite IR blaster on USB, aimed at the TV's IR sensor, and a test pattern on the TV (the 240p Test Suite
from any source, or the optional MiSTer patterns). No camera is required: you watch the TV. The app counts presses to track
the menu position; you correct it with Set position when the TV shows something else. Only the geometry items listed in the
TV profile ("geometry" key in tvs/<tv>.json) can be changed. Saving sends MUTE then ENTER back to back (profile-defined).
"""
import os, sys, re, json, time, threading, subprocess, traceback, argparse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageOps

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import ir as c                                                        # IR blaster + TV profile + history helpers

CONFIG = {"serial_port": None, "port": 8097, "tv": None, "history_dir": "history", "mister_host": None, "photo_dir": "photos"}
try:
    CONFIG.update(json.load(open(os.path.join(HERE, "config.json"))))
except OSError:
    pass


def _path(p):
    return p if os.path.isabs(p) else os.path.join(HERE, p)


SESSION = os.path.join(HERE, "session.json")
PHOTOS = _path(CONFIG["photo_dir"])
VISUALS = os.path.join(HERE, "visuals.json")   # marks: which pictures you checked, which you found backwards
PORT = CONFIG["port"]
MISTER = CONFIG.get("mister_host") or None
SSH = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", f"root@{MISTER}"] if MISTER else None

TV = CONFIG["tv"] or (c.tv_ids()[0] if len(c.tv_ids()) == 1 else None)


def load_profile(tv):
    """Take every TV-specific table from the profile's "geometry" key."""
    if not tv: raise SystemExit("several TV profiles found: choose one with --tv <profile> or \"tv\" in config.json: " + ", ".join(c.tv_ids()))
    prof = c.load_tv(tv)
    g = prof.get("geometry")
    if not g: raise SystemExit(f"profile {tv} has no \"geometry\" section")
    for seq in (g["save"]["keys"], g["enter"]["keys"]):          # a digit right before ENTER can wipe service data
        if any(a in c.DIGITS and b == "ENTER" for a, b in zip(seq, seq[1:])):
            raise SystemExit("profile geometry sequences must never put a digit before ENTER")
    return prof, g


PROFILE = GEO = None
DEVICES = NAMES = ITEMS = ALLOWED = MAX = NEVER = NAV = None
SAVE_KEYS = ENTER_KEYS = LEAVE_KEYS = []


def init_profile(tv):
    global TV, PROFILE, GEO, DEVICES, NAMES, ITEMS, ALLOWED, MAX, NEVER, NAV, SAVE_KEYS, ENTER_KEYS, LEAVE_KEYS
    TV = tv; PROFILE, GEO = load_profile(tv)
    DEVICES, NAMES = GEO["devices"], GEO["names"]
    NEVER = set(GEO.get("never_change", []))
    ITEMS = [tuple(i) for i in GEO["items"] if i[1] not in NEVER]      # never-change items can't enter the allowed list
    ALLOWED = {(d, n) for d, n, *_ in ITEMS}
    MAX = GEO.get("max", {}); NAV = GEO["nav"]
    SAVE_KEYS, ENTER_KEYS, LEAVE_KEYS = GEO["save"]["keys"], GEO["enter"]["keys"], GEO.get("leave", ["POWER"])


# ------------------------------------------------------------------ saved values (crt history)
def saved_values():
    """Last values written to the TV for the profile's mode, from the history (a backup entry + later saved changes)."""
    v, factory = {}, {}
    mode, hdevs = GEO["mode"], GEO["history_devices"]
    path = os.path.join(c.history_dir(), f"{TV}.jsonl")
    if not os.path.exists(path): return v, factory
    pat = re.compile(r"(" + "|".join(re.escape(d) for d in hdevs) + r")/" + re.escape(mode) + r" (\w+)$")
    for line in open(path):
        e = json.loads(line)
        for key, val in (e.get("values") or {}).items():
            if e["kind"] == "backup" and key in [f"{d}/{mode}" for d in hdevs]:
                for k, x in val.items():
                    v.setdefault((key.split("/")[0], k.split()[1]), x)
            m = pat.match(key)
            if m and e["kind"] == "change" and isinstance(val, dict) and "now" in val:
                v[(m.group(1), m.group(2))] = val["now"]
                if "factory" in val: factory[(m.group(1), m.group(2))] = val["factory"]
    return v, factory


# ------------------------------------------------------------------ hands: IR via the ATOM blaster


def ir(keys, gap_ms=None, why="geo app"):
    try:
        return c.press_sequence(TV, keys, gap_ms=gap_ms, why=why)
    finally:
        c.ATOM.close()                                                   # leave the port free for other tools


def clamp_delta(dev, name, delta):
    """The TV stops at 0 and 63: keep the counted change inside that, so extra presses at an end don't count."""
    saved, _ = saved_values(); base = saved.get((dev, name))
    if base is None: return delta
    if name in NEVER: return 0
    top = MAX.get(name, GEO.get("default_max", 63))
    return max(0, min(top, base + delta)) - base


class Geo:
    """No camera: the user watches the TV. The app counts presses to know where the service menu is, and the user can
    correct it (Set position) whenever the TV shows something else, e.g. after a dropped press."""
    def __init__(self):
        self.lock = threading.Lock()
        self.busy = None
        self.msg = "Ready. Show a test pattern, then open the service menu."
        self.err = None
        self.in_menu = False
        self.pos = None              # (dev, item) the TV should be showing
        self.pos_ok = False          # the user confirmed the TV shows self.pos; value presses need it
        self.delta = {}              # (dev, name) -> steps changed since the last save
        self.last_key = None
        self.log = []

    def say(self, m):
        self.msg = m; self.log = (self.log + [time.strftime("%H:%M:%S ") + m])[-40:]
        try:                                                             # survive an app restart mid-session
            json.dump({"in_menu": self.in_menu, "pos": self.pos, "last_key": self.last_key, "log": self.log,
                       "delta": [[d, n, v] for (d, n), v in self.delta.items()]}, open(SESSION, "w"))
        except OSError: pass

    def restore(self):
        try:
            j = json.load(open(SESSION))
            self.in_menu, self.last_key, self.log = j["in_menu"], j["last_key"], j["log"]
            self.pos = tuple(j["pos"]) if j["pos"] else None
            self.delta = {(d, n): v for d, n, v in j["delta"]}
            if self.in_menu: self.msg = "Picked up where it left off (still in the service menu)."
        except (OSError, ValueError, KeyError): pass

    def key(self, k, n=1, why="geo"):
        for i in range(n):
            ir(k, why=why); self.last_key = k; self.expect = None if not why.startswith("geo: page") and not why.startswith("geo: item") else getattr(self, "expect", None)
            if i < n - 1: time.sleep(0.45)

    def state(self):
        saved, factory = saved_values()
        items = []
        for d, n, label, group, hint in ITEMS:
            k = (d, n); dl = self.delta.get(k, 0)
            items.append(dict(dev=d, name=n, label=label, group=group, hint=hint, saved=saved.get(k), factory=factory.get(k),
                              delta=dl, now=(saved.get(k) + dl) if saved.get(k) is not None else None))
        pos = None
        if self.pos:
            d, i = self.pos
            pos = dict(dev=d, item=i, name=NAMES[d][i] if d in NAMES and i < len(NAMES[d]) else "")
        return dict(busy=self.busy, msg=self.msg, err=self.err, in_menu=self.in_menu, pos=pos, pos_ok=self.pos_ok, queue=getattr(self, "queue", []), qn=getattr(self, "qn", 0), expect=getattr(self, "expect", None), visuals=json.load(open(VISUALS)) if os.path.exists(VISUALS) else {"flip": [], "ok": []}, devices=DEVICES, names=NAMES, tv=PROFILE["name"], mister=bool(MISTER), dry_run=c.Settings.dry_run,
                    items=items, changed=[f"{d} {n}" for (d, n), v in self.delta.items() if v], muted=self.last_key == SAVE_KEYS[0], saved_at=getattr(self, "saved_at", None) if self.last_key == SAVE_KEYS[-1] else None,
                    log=self.log[-12:])

    def run(self, name, fn, *a):
        if not self.lock.acquire(blocking=False):
            return False
        self.busy, self.err = name, None
        def work():
            try:
                fn(*a)
            except Exception as e:
                self.err = str(e); self.say("Stopped: " + str(e)); traceback.print_exc()
            finally:
                self.busy = None; self.lock.release()
        threading.Thread(target=work, daemon=True).start()
        return True

    def enter(self):
        self.say("Turning the TV off, then sending the service code...")
        if GEO["enter"].get("power_off_first"): ir("POWER_OFF"); time.sleep(4)
        ir(" ".join(ENTER_KEYS), gap_ms=GEO["enter"].get("gap_ms"), why="geo: enter service menu"); self.last_key = ENTER_KEYS[-1]
        time.sleep(5)
        home = tuple(GEO.get("home", [DEVICES[0], 0]))
        self.in_menu, self.pos, self.delta, self.pos_ok = True, home, {}, False
        self.say(f"Service menu should be up: {home[0]} {home[1]} at the top left. If not, set the position.")

    def set_pos(self, dev, item):
        if dev not in DEVICES: raise RuntimeError("unknown page")
        self.pos = (dev, int(item)); self.in_menu = True; self.pos_ok = True
        self.say(f"OK: the TV is on {dev} item {item}" + (f" ({NAMES[dev][int(item)]})" if dev in NAMES and int(item) < len(NAMES[dev]) else ""))

    def visual(self, name, what):
        v = json.load(open(VISUALS)) if os.path.exists(VISUALS) else {"flip": [], "ok": []}
        if what == "flip":
            v["flip"] = sorted(set(v["flip"]) ^ {name}); v["ok"] = [x for x in v["ok"] if x != name]
        elif what == "ok":
            v["ok"] = sorted(set(v["ok"]) | {name})
        json.dump(v, open(VISUALS, "w"), indent=1)
        self.say(f"{name}: pictures " + ("swapped" if what == "flip" else "marked correct") + ".")

    def verify(self):
        # restart the TV, reopen the menu, go to the biggest change of the last app save: the user reads the number
        last = None
        path = os.path.join(c.history_dir(), f"{TV}.jsonl")
        for line in (open(path) if os.path.exists(path) else []):
            e = json.loads(line)
            if e.get("kind") == "change" and e.get("values") and "geometry app" in e.get("text", ""): last = e
        if not last: raise RuntimeError("no save from this app to check")
        k, v = max(last["values"].items(), key=lambda kv: abs((kv[1].get("now") or 0) - (kv[1].get("was") or 0)))
        dev, name = k.split("/")[0], k.split()[1]
        if name in NEVER: raise RuntimeError("refusing to check a never-change item")
        if self.delta and any(self.delta.values()): raise RuntimeError("you have unsaved changes: save or close the menu first")
        self.leave(); time.sleep(3); self.enter(); time.sleep(1)
        self.goto(dev, name); self.pos_ok = False
        self.expect = dict(dev=dev, name=name, item=NAMES[dev].index(name), value=v["now"], when=last["time"][11:16])
        self.say(f"Check: the TV should show {dev} {NAMES[dev].index(name)} {name} = {v['now']}.")

    def reopen(self):
        self.leave(); time.sleep(3); self.enter()

    def confirm(self):
        if not self.pos: raise RuntimeError("position unknown: pick what the TV shows")
        self.pos_ok = True; self.say(f"Confirmed: TV on {self.pos[0]} item {self.pos[1]}.")
        if getattr(self, "queue", None): self.run_queue()

    def nav(self, what):
        k = NAV[what]
        if what in ("up", "down"):
            if not self.pos or self.pos[0] not in NAMES or self.pos[1] >= len(NAMES[self.pos[0]]): raise RuntimeError("only geometry items can be changed here: set the position first")
            d, i = self.pos; name = NAMES[d][i]
            if (d, name) not in ALLOWED: raise RuntimeError(f"{name} isn't one of the geometry items this app changes")
            if not self.pos_ok: raise RuntimeError("check the TV's top-left first (yellow box)")
            self.key(k, why=f"geo: {name} {what}"); self.delta[(d, name)] = clamp_delta(d, name, self.delta.get((d, name), 0) + (1 if what == "up" else -1))
            self.say(f"{name} {'+1' if what == 'up' else '-1'}"); return
        self.key(k, why=f"geo: {what}")
        if self.pos:
            d, i = self.pos
            if what in ("dev_next", "dev_prev"):
                j = DEVICES.index(d) + (1 if what == "dev_next" else -1)
                self.pos = (DEVICES[j], 0) if 0 <= j < len(DEVICES) else None   # a new page starts at item 0 (checked)
            else:
                self.pos = (d, max(0, i + (1 if what == "item_next" else -1)))
        self.pos_ok = False
        self.say(f"Sent {what.replace('_', ' ')}." + (" Check the TV's top-left matches the yellow box." if self.pos else " Position unknown: set it to match the TV."))

    def goto(self, dev, name):
        if not self.pos: raise RuntimeError("set the position first (what the TV shows at the top left)")
        d0, i0 = self.pos
        if d0 != dev:
            n = DEVICES.index(dev) - DEVICES.index(d0)
            self.key(NAV["dev_next" if n > 0 else "dev_prev"], abs(n), why="geo: page")
            self.pos = (dev, 0); time.sleep(0.6)
        moved = d0 != dev
        t = NAMES[dev].index(name); n = t - self.pos[1]
        if n: self.key(NAV["item_next" if n > 0 else "item_prev"], abs(n), why="geo: item"); time.sleep(0.6); moved = True
        self.pos = (dev, t)
        if moved: self.pos_ok = False
        return moved

    def adjust(self, dev, name, delta):
        if (dev, name) not in ALLOWED: raise RuntimeError("not a geometry item this app may change")
        self.queue, self.qn = [(dev, name, delta)], 1
        self.run_queue()

    def apply(self, steps):
        steps = [(d, n, int(v)) for d, n, v in (steps or [])]
        if not steps or len(steps) > 4 or any((d, n) not in ALLOWED or not 1 <= abs(v) <= 5 for d, n, v in steps):
            raise RuntimeError("bad suggestion list")
        self.queue, self.qn = steps, len(steps)
        self.run_queue()

    def run_queue(self):
        # each change: go to its item; if that meant moving (or the position isn't confirmed), wait for Yes
        while self.queue:
            dev, name, delta = self.queue[0]
            k = f"Step {self.qn - len(self.queue) + 1} of {self.qn}: " if self.qn > 1 else ""
            if self.goto(dev, name) or not self.pos_ok:
                self.say(f"{k}moved to {name}. Check the TV's top-left shows {dev} {NAMES[dev].index(name)} {name} and tap Yes: then {name} {delta:+d} goes through.")
                return
            self.queue.pop(0)
            self.key(NAV["up" if delta > 0 else "down"], abs(delta), why=f"geo: {name} {delta:+d}")
            self.delta[(dev, name)] = clamp_delta(dev, name, self.delta.get((dev, name), 0) + delta)
            self.say(f"{k}{name} {delta:+d} sent." + ("" if self.queue else (" All done." if self.qn > 1 else "")))

    def mute(self):
        if not self.in_menu: raise RuntimeError("open the service menu first")
        self.key(SAVE_KEYS[0], why="geo: save step 1")
        self.say("Sent MUTE. If SERVICE (top right) turned green, press Write. If not, press Save step 1 again.")

    def unmute(self):
        # cancel: MUTE again turns SERVICE back from green; ENTER is now refused
        self.key(SAVE_KEYS[0], why="geo: cancel save"); self.last_key = "MUTE_OFF"
        self.say("Save cancelled. SERVICE should be back to white. Nothing was written.")

    def write(self):
        # the profile's save keys (MUTE, ENTER) back to back (0.35 s): the way every save that stuck was sent.
        # ENTER sent long after MUTE did not write on this chassis. MUTE is always the key right before ENTER.
        if not self.in_menu: raise RuntimeError("open the service menu first")
        saved, _ = saved_values()
        vals = {f"{d}/{GEO['mode']} {n}": {"was": saved.get((d, n)), "now": saved.get((d, n), 0) + v, "estimated": True}
                for (d, n), v in self.delta.items() if v}
        ir(" ".join(SAVE_KEYS), gap_ms=GEO["save"].get("gap_ms"), why="geo: save (" + "+".join(SAVE_KEYS) + ")"); self.last_key = SAVE_KEYS[-1]
        c.history_add(TV, {"kind": "change", "text": "Saved from the geometry app (MUTE+ENTER back to back). "
                           "Values counted from presses, not read off the screen.", "values": vals})
        self.delta = {}; self.saved_at = time.strftime("%H:%M")
        self.say("Save sent. " + (", ".join(f"{k.split()[1]} {v['was']}->{v['now']}" for k, v in vals.items()) or "No counted changes."))

    def leave(self):
        ir(" ".join(LEAVE_KEYS), why="geo: leave service menu (no save)"); time.sleep(5)
        ir("POWER", why="geo: TV back on"); self.last_key = "POWER"
        self.in_menu, self.pos, self.delta, self.pos_ok, self.queue = False, None, {}, False, []
        self.say("Left the service menu. Anything not written is gone after the restart.")

    # ---- patterns on the MiSTer framebuffer (CELL paused while one is up)
    def pattern(self, kind):
        if not SSH: raise RuntimeError("no MiSTer configured: show a test pattern (e.g. the 240p Test Suite) from any source")
        core = subprocess.run(SSH + ["cat /tmp/CORENAME"], capture_output=True, text=True, timeout=10).stdout.strip()
        if core != "MENU": raise RuntimeError(f"the MiSTer is running {core}: go back to the launcher first")
        if kind == "cell":
            subprocess.run(SSH + ["kill -CONT $(pidof cell) 2>/dev/null; true"], timeout=10)
            self.say("Resumed."); return
        H = 480 if subprocess.run(SSH + ["[ -f /media/fat/channel3/cell/fb480 ] && echo y"], capture_output=True, text=True, timeout=10).stdout.strip() == "y" else 240
        im = make_pattern(kind, 640, H)
        raw = np.asarray(im.convert("RGB"))[..., ::-1]
        buf = np.concatenate([raw, np.zeros(raw.shape[:2] + (1,), np.uint8)], axis=2).tobytes()
        subprocess.run(SSH + ["kill -STOP $(pidof cell) 2>/dev/null; dd of=/dev/fb0 bs=2560 2>/dev/null"], input=buf, timeout=20)
        self.say(f"Pattern on screen: {kind}. CELL is paused until you press Resumed.")


def make_pattern(kind, W, H):
    """Patterns drawn at the framebuffer size; the menu core shows 640x480 (or 640x240 doubled) as full 4:3."""
    sy = H / 480
    im = Image.new("RGB", (W, H)); d = ImageDraw.Draw(im)
    try: font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", int(18 * sy) or 9)
    except OSError: font = ImageFont.load_default()
    Y = lambda y: int(round(y * sy))
    if kind == "grid":
        for x in range(0, W + 1, 40): d.line([(min(x, W - 1), 0), (min(x, W - 1), H)], fill=(200, 200, 200), width=1)
        for y in range(0, 481, 40): d.line([(0, Y(min(y, 479))), (W, Y(min(y, 479)))], fill=(200, 200, 200), width=1)
        d.rectangle([0, 0, W - 1, H - 1], outline=(255, 255, 255), width=2)
        d.ellipse([W / 2 - 220, Y(240 - 220), W / 2 + 220, Y(240 + 220)], outline=(255, 255, 255), width=2)
        d.line([(W / 2, Y(220)), (W / 2, Y(260))], fill=(255, 255, 0), width=3); d.line([(W / 2 - 20, Y(240)), (W / 2 + 20, Y(240))], fill=(255, 255, 0), width=3)
        for cx, cy in ((80, 80), (W - 80, 80), (80, 400), (W - 80, 400)):
            d.ellipse([cx - 40, Y(cy - 40), cx + 40, Y(cy + 40)], outline=(255, 255, 255), width=1)
    elif kind == "overscan":
        cols = [(255, 60, 60), (255, 200, 0), (60, 220, 60), (60, 160, 255), (255, 255, 255)]
        for i, pct in enumerate((0, 2.5, 5, 7.5, 10)):
            mx, my = W * pct / 100, 480 * pct / 100
            d.rectangle([mx, Y(my), W - 1 - mx, Y(479 - my)], outline=cols[i], width=2)
            d.text((mx + 6, Y(my + 4)), f"{pct}%", fill=cols[i], font=font)
        d.text((W / 2 - 150, Y(225)), "edge just hidden = 0-2.5% overscan", fill=(220, 220, 220), font=font)
    elif kind == "game":       # where a 256x224 / 320x224 game lands (224 of 240 lines, centred); full width
        d.rectangle([0, Y(16), W - 1, Y(463)], outline=(255, 60, 60), width=3)
        for x in range(0, W, 32): d.line([(x, Y(16)), (x, Y(463))], fill=(70, 70, 70))
        for y in range(16, 464, 32): d.line([(0, Y(y)), (W, Y(y))], fill=(70, 70, 70))
        d.text((W / 2 - 170, Y(225)), "red box = SNES/Genesis 224-line picture", fill=(255, 255, 255), font=font)
    elif kind == "white":
        d.rectangle([0, 0, W - 1, H - 1], fill=(235, 235, 235))
    return im


G = None   # created in main


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self.send(200, open(os.path.join(HERE, "index.html"), "rb").read(), "text/html; charset=utf-8")
        if self.path.startswith("/photos/"):
            f = os.path.join(PHOTOS, os.path.basename(self.path.split("?")[0]))
            if os.path.isfile(f): return self.send(200, open(f, "rb").read(), "image/jpeg")
            return self.send(404, "no photo", "text/plain")
        if self.path == "/api/photos":
            os.makedirs(PHOTOS, exist_ok=True)
            fs = sorted((f for f in os.listdir(PHOTOS) if f.endswith(".jpg")), reverse=True)[:12]
            return self.send(200, json.dumps(fs))
        if self.path == "/api/state":
            return self.send(200, json.dumps(G.state()))
        self.send(404, "not found", "text/plain")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if self.path == "/api/photo":                                    # raw image bytes from the page
            if n > 30_000_000: return self.send(413, json.dumps({"ok": False}))
            data = self.rfile.read(n)
            os.makedirs(PHOTOS, exist_ok=True)
            name = time.strftime("%Y%m%d-%H%M%S") + ".jpg"
            try:
                import io
                im = Image.open(io.BytesIO(data)); im = ImageOps.exif_transpose(im).convert("RGB")
                im.thumbnail((2000, 2000)); im.save(os.path.join(PHOTOS, name), quality=88)
            except Exception as e:
                return self.send(400, json.dumps({"ok": False, "err": f"not an image: {e}"}))
            st = G.state()
            json.dump({"photo": name, "in_menu": st["in_menu"], "values_now": {i["name"]: i["now"] for i in st["items"]},
                       "unsaved_changes": {i["name"]: i["delta"] for i in st["items"] if i["delta"]}},
                      open(os.path.join(PHOTOS, name[:-4] + ".json"), "w"), indent=1)
            G.say(f"Photo saved ({name}). Photos are kept next to its saved values.")
            return self.send(200, json.dumps({"ok": True, "name": name}))
        q = json.loads(self.rfile.read(n) or b"{}")
        p = self.path
        acts = {
            "/api/enter": (G.enter,), "/api/mute": (G.mute,), "/api/write": (G.write,), "/api/unmute": (G.unmute,), "/api/leave": (G.leave,),
            "/api/adjust": (G.adjust, q.get("dev"), q.get("name"), int(q.get("delta") or 0)),
            "/api/confirm": (G.confirm,), "/api/apply": (G.apply, q.get("steps")), "/api/reopen": (G.reopen,), "/api/verify": (G.verify,),
            "/api/visual": (G.visual, q.get("name"), q.get("what")),
            "/api/pos": (G.set_pos, q.get("dev"), int(q.get("item") or 0)),
            "/api/nav": (G.nav, q.get("what")),
            "/api/pattern": (G.pattern, q.get("kind")),
        }
        if p not in acts: return self.send(404, json.dumps({"ok": False}))
        if p == "/api/adjust" and ((q.get("dev"), q.get("name")) not in ALLOWED or not 1 <= abs(int(q.get("delta") or 0)) <= 5):
            return self.send(400, json.dumps({"ok": False, "err": "not an allowed item"}))
        if p == "/api/visual" and ((q.get("name") not in {n for _, n in ALLOWED}) or q.get("what") not in ("flip", "ok")):
            return self.send(400, json.dumps({"ok": False}))
        if p == "/api/nav" and q.get("what") not in NAV:
            return self.send(400, json.dumps({"ok": False}))
        if p == "/api/pattern" and q.get("kind") not in ("grid", "overscan", "game", "white", "cell"):
            return self.send(400, json.dumps({"ok": False}))
        ok = G.run(p.split("/")[-1], *acts[p])
        self.send(200 if ok else 409, json.dumps({"ok": ok, "busy": G.busy}))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Web remote for a CRT's service-menu geometry and convergence.")
    ap.add_argument("--tv", help="TV profile id in tvs/ (default: config.json 'tv', or the only profile)")
    ap.add_argument("--port", type=int, help="HTTP port (default 8097 or config.json)")
    ap.add_argument("--dry-run", action="store_true", help="log IR keys instead of sending them (no hardware needed)")
    args = ap.parse_args()
    if args.port: PORT = args.port
    c.configure(port=CONFIG["serial_port"], history=CONFIG["history_dir"], dry_run=args.dry_run)
    init_profile(args.tv or TV)
    G = Geo(); G.restore()
    print(f"Geometry remote for {PROFILE['name']} on http://localhost:{PORT}" + ("  [DRY RUN: no IR is sent]" if args.dry_run else ""))
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
