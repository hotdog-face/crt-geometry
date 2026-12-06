"""ir.py: IR sending (serial to an M5Stack ATOM Lite running firmware/atom_ir), TV profile loading, history append."""
import glob, json, os, re, select, sys, termios, time

HERE = os.path.dirname(os.path.abspath(__file__))
TVS = os.path.join(HERE, "tvs")
DIGITS = set("0123456789")


class IRError(Exception):
    pass


class Settings:
    port = None                                   # serial port; None = auto-detect
    history = os.path.join(HERE, "history")
    dry_run = False                               # log keys instead of sending them


def configure(port=None, history=None, dry_run=False):
    Settings.port, Settings.dry_run = port or None, bool(dry_run)
    if history:
        Settings.history = history if os.path.isabs(history) else os.path.join(HERE, history)


class Atom:
    def __init__(self):
        self.fd = None
        self.port = None
        self.buf = b""
        self.version = None

    @staticmethod
    def find_port():
        want = Settings.port
        if want and os.path.exists(want):
            return want
        ports = sorted(glob.glob("/dev/cu.usbserial-*") + glob.glob("/dev/cu.wchusbserial*") + glob.glob("/dev/cu.usbmodem*")
                       + glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
        return ports[0] if ports else None

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd, self.buf, self.version = None, b"", None

    def open(self):
        port = self.find_port()
        if not port:
            raise IRError("no IR blaster found: plug the ATOM Lite in by USB (or set serial_port in config.json)")
        fd = os.open(port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        attrs = termios.tcgetattr(fd)
        attrs[0] = 0
        attrs[1] = 0
        attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL            # no HUPCL: closing doesn't reset the board
        attrs[3] = 0
        attrs[4] = attrs[5] = termios.B115200
        attrs[6][termios.VMIN], attrs[6][termios.VTIME] = 0, 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        self.fd, self.port, self.buf = fd, port, b""
        deadline = time.time() + 4
        while time.time() < deadline:                                      # the board may reboot on open
            try:
                reply = self._cmd("PING", 0.6)
            except IRError:
                continue
            if reply.startswith("OK atom-ir"):
                self.version = reply.split()[2]
                return
        self.close()
        raise IRError(f"{port} is there but the firmware didn't answer PING (flash firmware/atom_ir)")

    def _readline(self, timeout):
        end = time.time() + timeout
        while b"\n" not in self.buf:
            left = end - time.time()
            if left <= 0:
                raise IRError("timed out waiting for the IR blaster")
            r, _, _ = select.select([self.fd], [], [], left)
            if r:
                chunk = os.read(self.fd, 4096)
                if not chunk:
                    raise IRError("IR blaster disconnected")
                self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line.decode(errors="replace").strip()

    def _cmd(self, line, timeout=3.0):
        os.write(self.fd, (line + "\n").encode())
        while True:
            reply = self._readline(timeout)
            if reply.startswith(("OK", "ERR")):
                return reply

    def cmd(self, line, timeout=3.0):
        if Settings.dry_run:
            print(f"[dry-run] {line}", file=sys.stderr, flush=True)
            return "OK dry-run"
        for attempt in (1, 2):
            try:
                if self.fd is None:
                    self.open()
                reply = self._cmd(line, timeout)
                if reply.startswith("ERR"):
                    raise IRError(reply)
                return reply
            except OSError as e:
                self.close()
                if attempt == 2:
                    raise IRError(f"IR blaster: {e}")
            except IRError as e:
                if "timed out" not in str(e) or attempt == 2:
                    raise
                self.close()


ATOM = Atom()


def tv_ids():
    return sorted(os.path.splitext(f)[0] for f in os.listdir(TVS) if f.endswith(".json"))


def load_tv(tv):
    path = os.path.join(TVS, f"{tv}.json")
    if not os.path.exists(path):
        raise IRError(f"no TV profile '{tv}'. Known: {', '.join(tv_ids()) or 'none'}")
    return json.load(open(path))


def history_dir():
    return Settings.history


def history_log(tv, line):
    os.makedirs(Settings.history, exist_ok=True)
    with open(os.path.join(Settings.history, f"{tv}.log"), "a") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S  ") + line + "\n")


def history_add(tv, entry):
    os.makedirs(Settings.history, exist_ok=True)
    entry = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), **entry}
    with open(os.path.join(Settings.history, f"{tv}.jsonl"), "a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def parse_keys(keys):
    if isinstance(keys, list):
        return [str(k).strip().upper() for k in keys if str(k).strip()]
    return [k.upper() for k in re.split(r"[\s,]+", str(keys)) if k]


def send_key(profile, key):
    """key is a name from the profile, or #<code> for a raw command code with the TV's protocol."""
    ir = profile["ir"]
    if key.startswith("#"):
        code = int(key[1:], 0)
    elif key in profile["keys"]:
        code = profile["keys"][key]
    else:
        raise IRError(f"{profile['id']} has no key '{key}'. Keys: {' '.join(profile['keys'])}")
    proto = ir["protocol"].upper()
    if "value_keys" in ir:
        return ATOM.cmd(f"SEND {proto} {hex(code)} {ir['bits']} {ir.get('repeat', 0)}")
    return ATOM.cmd(f"ENC {proto} {ir.get('address', 0)} {code} {ir.get('bits', 0)} {ir.get('repeat', -1)}")


def press_sequence(tv, keys, gap_ms=None, allow_unsafe=False, why="press"):
    profile = load_tv(tv)
    seq = parse_keys(keys)
    if not allow_unsafe:
        for a, b in zip(seq, seq[1:]):
            if a in DIGITS and b == "ENTER" or (a == "JUMP" and b == "ENTER"):
                raise IRError(f"refused '{a} ENTER': in service menus a digit (or JUMP) followed by ENTER can reset or "
                              f"reinitialise all service data.")
    gap = (gap_ms if gap_ms is not None else profile["ir"].get("gap_ms", 350)) / 1000
    for i, key in enumerate(seq):
        send_key(profile, key)
        if i < len(seq) - 1:
            time.sleep(gap)
    history_log(tv, f"{why}: {' '.join(seq)}")
    return f"sent {' '.join(seq)} to {profile['name']}"
