"""Hush: mutes Discord while the Claude app is capturing the mic, unmutes only if it muted.

Signal: Windows, the WASAPI capture session of claude.exe (or LOUPE.exe) goes ACTIVE while dictating.
        macOS, the CoreAudio process object of Claude's helper reports running input.
Action: Discord local RPC (GET/SET_VOICE_SETTINGS), so the real mute state is read first.
"""
import base64, ctypes, ctypes.util, hashlib, io, json, os, shutil, socket, struct, subprocess, sys, threading, time, uuid
import urllib.error, urllib.parse, urllib.request, zipfile
from pathlib import Path

WIN = sys.platform == "win32"
if WIN:
    import winreg
    import comtypes, psutil
    from comtypes import CLSCTX_ALL
    from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
    from pycaw.constants import CLSID_MMDeviceEnumerator
    from pycaw.pycaw import IAudioSessionControl2, IAudioSessionManager2

VERSION = "1.8.1"
REPO = "loupedesk/hush"
FROZEN = getattr(sys, "frozen", False)  # the PyInstaller Hush.exe
APP_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent
UPDATE_EVERY = 24 * 3600
POLL = 0.25
WATCH_POLLS = 12  # idle polls between volume checks (3 s)
RELEASE_POLLS = 2 if WIN else 6  # inactive polls before unmuting; the Mac helper drops input for under a second mid-dictation
STATE_DIR = Path(os.environ["LOCALAPPDATA"]) / "Hush" if WIN else Path.home() / "Library" / "Application Support" / "Hush"
KEYS_FILE = STATE_DIR / "keys.json"  # macOS: Discord keys, mode 600, written by install.sh
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if WIN else {}
TOKEN_FILE = STATE_DIR / "token.json"
LOG_FILE = STATE_DIR / "hush.log"
SETTINGS_FILE = STATE_DIR / "settings.json"
QUIET_FILE = STATE_DIR / "quiet.json"
NORMAL_FILE = STATE_DIR / "normal.json"  # last non-zero mic volume seen while idle; never deleted, so a stuck 0 can always be undone
LOUPE_FILE = STATE_DIR / "loupe.json"  # {"pid": n}, written by LOUPE while it runs Hush for you (its Hush row is on)
LOCK_FILE = STATE_DIR / "hush.lock"  # macOS: the per-login lock (Windows uses a named mutex)
HEADLESS = "--headless" in sys.argv  # run by LOUPE: no tray icon, no self-update, no Start with Windows
# headless needs no pystray or Pillow, so LOUPE runs it on the Mac's own python3 with nothing to install


def env(name):
    """Env var, then the user registry (Windows, so vars set after login work without a restart) or keys.json (macOS)."""
    if os.environ.get(name): return os.environ[name]
    try:
        if not WIN: return json.loads(KEYS_FILE.read_text(encoding="utf-8")).get(name)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k: return winreg.QueryValueEx(k, name)[0]
    except (OSError, ValueError): return None


def log(msg):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


# ---------- signal ----------
# the Claude app, and LOUPE's own dictation (its audio service runs as LOUPE.exe)
MIC_APPS = {"claude.exe", "loupe.exe"}


class ClaudeMic:
    def __init__(self):
        comtypes.CoInitialize()
        self.enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
        self.mgrs, self.mgrs_at, self.names = [], 0, {}

    def _managers(self):
        if time.time() - self.mgrs_at > 10:  # pick up new/unplugged mics
            coll = self.enum.EnumAudioEndpoints(1, 1)  # eCapture, ACTIVE
            self.mgrs = [coll.Item(i).Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
                         for i in range(coll.GetCount())]
            self.mgrs_at = time.time()
        return self.mgrs

    def _name(self, pid):
        if pid not in self.names:
            try: self.names[pid] = psutil.Process(pid).name().lower()
            except Exception: return ""
        return self.names[pid]

    def active(self):
        try:
            for mgr in self._managers():
                se = mgr.GetSessionEnumerator()
                for j in range(se.GetCount()):
                    c = se.GetSession(j).QueryInterface(IAudioSessionControl2)
                    if c.GetState() == 1 and self._name(c.GetProcessId()) in MIC_APPS:
                        return True
        except Exception as e:
            log(f"wasapi error {e!r}")
            self.mgrs_at = 0
        return False


class MacClaudeMic:
    """CoreAudio process objects (macOS 14+): is any Claude process running audio input? Needs no mic permission."""

    class _Addr(ctypes.Structure):
        _fields_ = [("sel", ctypes.c_uint32), ("scope", ctypes.c_uint32), ("elem", ctypes.c_uint32)]

    def __init__(self):
        self.ca = ctypes.CDLL(ctypes.util.find_library("CoreAudio"))
        self.cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
        P = ctypes.POINTER
        self.ca.AudioObjectGetPropertyDataSize.argtypes = [ctypes.c_uint32, P(self._Addr), ctypes.c_uint32, ctypes.c_void_p, P(ctypes.c_uint32)]
        self.ca.AudioObjectGetPropertyData.argtypes = [ctypes.c_uint32, P(self._Addr), ctypes.c_uint32, ctypes.c_void_p, P(ctypes.c_uint32), ctypes.c_void_p]
        self.cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        self.cf.CFRelease.argtypes = [ctypes.c_void_p]
        self.names = {}

    def _get(self, obj, sel, buf):
        a = self._Addr(struct.unpack(">I", sel.encode())[0], struct.unpack(">I", b"glob")[0], 0)
        n = ctypes.c_uint32(ctypes.sizeof(buf))
        return self.ca.AudioObjectGetPropertyData(obj, ctypes.byref(a), 0, None, ctypes.byref(n), ctypes.byref(buf))

    def _bundle(self, obj):
        if obj not in self.names:
            s, b = ctypes.c_void_p(), ctypes.create_string_buffer(512)
            if self._get(obj, "pbid", s) or not s.value: return ""
            self.cf.CFStringGetCString(s, b, 512, 0x08000100)  # UTF-8
            self.cf.CFRelease(s)
            self.names[obj] = b.value.decode()
        return self.names[obj]

    def active(self):
        a = self._Addr(struct.unpack(">I", b"prs#")[0], struct.unpack(">I", b"glob")[0], 0)
        n = ctypes.c_uint32()
        if self.ca.AudioObjectGetPropertyDataSize(1, ctypes.byref(a), 0, None, ctypes.byref(n)): return False
        objs = (ctypes.c_uint32 * (n.value // 4))()
        self.ca.AudioObjectGetPropertyData(1, ctypes.byref(a), 0, None, ctypes.byref(n), objs)
        for obj in objs:
            running = ctypes.c_uint32()
            if self._bundle(obj).startswith("com.anthropic.claudefordesktop") and not self._get(obj, "piri", running) and running.value:
                return True
        return False


def discord_socket_dir():
    """Where Discord puts discord-ipc-N on macOS; launchd agents may not have TMPDIR set."""
    if os.environ.get("TMPDIR"): return os.environ["TMPDIR"]
    try: return subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True).stdout.strip() or "/tmp"
    except OSError: return "/tmp"


# ---------- discord rpc ----------
class Discord:
    SCOPES = ["rpc", "rpc.voice.read", "rpc.voice.write"]

    def __init__(self):
        self.pipe = None

    def _send(self, op, payload):
        data = json.dumps(payload).encode()
        self.pipe.write(struct.pack("<ii", op, len(data)) + data)
        self.pipe.flush()

    def _recv(self):
        op, n = struct.unpack("<ii", self.pipe.read(8))
        return op, json.loads(self.pipe.read(n))

    def _cmd(self, cmd, args=None):
        nonce = str(uuid.uuid4())
        self._send(1, {"cmd": cmd, "args": args or {}, "nonce": nonce})
        while True:
            op, msg = self._recv()
            if op == 2: raise ConnectionError(msg)
            if msg.get("nonce") == nonce:
                if msg.get("evt") == "ERROR": raise RuntimeError(f"{cmd}: {msg['data']}")
                return msg["data"]

    def _token(self, form):
        form.update(client_id=env("DISCORD_CLIENT_ID"), client_secret=env("DISCORD_CLIENT_SECRET"))
        req = urllib.request.Request("https://discord.com/api/oauth2/token", urllib.parse.urlencode(form).encode(),
                                     {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "Hush (local, 1.0)"})
        tok = json.loads(urllib.request.urlopen(req, timeout=15).read())
        tok["expires_at"] = time.time() + tok["expires_in"] - 60
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        TOKEN_FILE.write_text(json.dumps(tok), encoding="utf-8")
        return tok

    def connect(self):
        try:
            self._connect()
        except Exception:
            self.close()  # never leave a half-open pipe behind
            raise

    def _connect(self):
        cid = env("DISCORD_CLIENT_ID")
        if not cid or not env("DISCORD_CLIENT_SECRET"):
            raise RuntimeError("DISCORD_CLIENT_ID / DISCORD_CLIENT_SECRET not set")
        for i in range(10):
            try:
                if WIN:
                    self.pipe = open(rf"\\.\pipe\discord-ipc-{i}", "r+b", buffering=0)
                else:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    try: s.connect(os.path.join(discord_socket_dir(), f"discord-ipc-{i}"))
                    except OSError: s.close(); raise
                    self.pipe = s.makefile("rwb")  # buffered, so read(n) waits for all n bytes
                    s.close()  # the file object keeps the connection open until it is closed
                break
            except OSError:
                continue
        else:
            raise ConnectionError("Discord not running")
        self._send(0, {"v": 1, "client_id": cid})
        op, msg = self._recv()  # READY, or op 2 CLOSE with a reason
        if op == 2: raise ConnectionError(msg.get("message"))
        tok = json.loads(TOKEN_FILE.read_text(encoding="utf-8")) if TOKEN_FILE.exists() else None
        if tok and tok["expires_at"] < time.time():
            try: tok = self._token({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
            except Exception: tok = None
        if not tok:  # one-time Authorize popup inside Discord
            code = self._cmd("AUTHORIZE", {"client_id": cid, "scopes": self.SCOPES})["code"]
            tok = self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": "http://localhost"})
        try:
            self._cmd("AUTHENTICATE", {"access_token": tok["access_token"]})
        except RuntimeError:
            TOKEN_FILE.unlink(missing_ok=True)  # revoked: re-authorize next connect
            raise
        log("discord connected")

    def close(self):
        if self.pipe:
            try: self.pipe.close()
            except Exception: pass
        self.pipe = None

    def call(self, cmd, args=None):
        if not self.pipe: self.connect()
        try:
            return self._cmd(cmd, args)
        except (OSError, ConnectionError, struct.error):
            self.close()
            raise

    def muted(self): return self.call("GET_VOICE_SETTINGS")["mute"]
    def set_mute(self, v): self.call("SET_VOICE_SETTINGS", {"mute": v})
    def in_call(self): return bool(self.call("GET_SELECTED_VOICE_CHANNEL"))  # null when not in voice
    def input_volume(self): return self.call("GET_VOICE_SETTINGS")["input"]["volume"]
    def set_input_volume(self, v): self.call("SET_VOICE_SETTINGS", {"input": {"volume": v}})


def remember_volume(v):
    """Quiet mute keeps the volume it took on disk, so a crash mid-dictation can be undone at next start."""
    if v is None: QUIET_FILE.unlink(missing_ok=True)
    else: STATE_DIR.mkdir(parents=True, exist_ok=True); QUIET_FILE.write_text(json.dumps(v), encoding="utf-8")


def restore_volume(d):
    """After a crash, give back a quiet mute that was never released."""
    try: v = json.loads(QUIET_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError): return
    if d.input_volume() == 0: d.set_input_volume(v); log(f"restored mic volume {v}")
    remember_volume(None)


def last_normal():
    try: v = json.loads(NORMAL_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError): return None
    return v if isinstance(v, (int, float)) and v > 0 else None


def keep_normal(v):
    if v != last_normal(): STATE_DIR.mkdir(parents=True, exist_ok=True); NORMAL_FILE.write_text(json.dumps(v), encoding="utf-8")


# ---------- logic ----------
class Muter:
    """Edge logic, kept free of I/O so it can be self-checked."""

    def __init__(self, discord, quiet=lambda: False):
        self.d, self.we_muted, self.talking, self.idle_polls = discord, False, False, 0
        self.quiet, self.saved_volume = quiet, None  # quiet: drop mic volume to 0 instead of muting (no Discord sound)
        self.watch = 0

    def tick(self, mic_active):
        if not mic_active and not self.talking and not self.we_muted and self.quiet():
            self.watch += 1
            if self.watch >= WATCH_POLLS: self.watch = 0; self.heal()
        if mic_active:
            self.idle_polls = 0
            if not self.talking:
                self.talking = True
                if self.d.in_call() and not self.d.muted():
                    if self.quiet():
                        v = self.d.input_volume()
                        if v == 0: return  # already silent
                        remember_volume(v)
                        self.d.set_input_volume(0)
                        self.saved_volume = v
                        log(f"quiet muted discord (mic volume {v} -> 0)")
                    else:
                        self.d.set_mute(True)
                        log("muted discord")
                    self.we_muted = True
        elif self.talking:
            self.idle_polls += 1
            if self.idle_polls >= RELEASE_POLLS:
                self.talking = False
                self.release()

    def heal(self):
        """Idle with Quiet mute on: remember the normal volume, and give it back if Discord sits at 0 and we hold no mute."""
        v = self.d.input_volume()
        if v > 0: keep_normal(v)
        elif (n := last_normal()) is not None:
            self.d.set_input_volume(n)
            log(f"mic volume was stuck at 0, restored {n}")

    def release(self):
        if self.we_muted and self.saved_volume is not None:
            v, self.we_muted, self.saved_volume = self.saved_volume, False, None
            if self.d.input_volume() == 0:  # if the user already moved the slider, leave it
                self.d.set_input_volume(v)
                log(f"quiet unmuted discord (mic volume {v})")
            remember_volume(None)
        elif self.we_muted:
            self.we_muted = False
            if self.d.muted():  # if the user already unmuted, leave it
                self.d.set_mute(False)
                log("unmuted discord")


# ---------- updates ----------
def load_settings():
    defaults = {"auto_update": True, "quiet_mute": False}
    try: return {**defaults, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))}
    except (OSError, ValueError): return defaults


def save_settings(s):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(s), encoding="utf-8")


def vtuple(v):
    return tuple(int(x) for x in v.lstrip("v").split(".")[:3] if x.isdigit())


def _get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": f"Hush/{VERSION}", "Accept": "application/vnd.github+json"})
    for attempt in range(3):  # GitHub answers 5xx while it builds a fresh release zip
        try: return urllib.request.urlopen(req, timeout=timeout).read()
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2: raise
            time.sleep(5)


def latest_release():
    """(tag, zip_url, sig_url) of the newest GitHub release, or None if there is none. The urls are None when the
    release has no signed zip; apply_update then refuses it."""
    try:
        r = json.loads(_get(f"https://api.github.com/repos/{REPO}/releases/latest"))
    except urllib.error.HTTPError as e:
        if e.code == 404: return None
        raise
    tag, assets = r["tag_name"], {a["name"]: a["browser_download_url"] for a in r.get("assets", [])}
    name = f"hush-{tag}.exe" if FROZEN else f"hush-{tag}.zip"  # the exe updates by swapping itself for a signed exe
    return tag, assets.get(name), assets.get(f"{name}.sig")


def newer_release():
    rel = latest_release()
    return rel if rel and vtuple(rel[0]) > vtuple(VERSION) else None


def apply_update(tag, zip_url, sig_url, app_dir=APP_DIR, frozen=FROZEN):
    """Replace the app files (or Hush.exe) with the release, only if it is signed. Never called on a git clone (see check)."""
    if not zip_url or not sig_url: raise RuntimeError(f"{tag} is not signed, not installing")
    data = _get(zip_url, timeout=60)
    if not signed(tag, data, _get(sig_url).decode("ascii", "replace")):
        raise RuntimeError(f"{tag} signature does not match, not installing")
    if frozen:  # Windows lets a running exe be renamed but not overwritten
        exe, new, old = app_dir / "Hush.exe", app_dir / "Hush.exe.new", app_dir / "Hush.exe.old"
        new.write_bytes(data)
        old.unlink(missing_ok=True)
        exe.rename(old)
        try: new.rename(exe)
        except OSError: old.rename(exe); raise
        log(f"updated to {tag}")
        return
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            rel = Path(*Path(info.filename).parts[1:])  # drop the "hush/" root folder
            if info.is_dir() or not rel.parts: continue
            dest = (app_dir / rel).resolve()
            if app_dir.resolve() not in dest.parents: continue  # refuse paths that escape the app folder
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out: shutil.copyfileobj(src, out)
    py = app_dir / ".venv" / ("Scripts/python.exe" if WIN else "bin/python")
    if py.exists():
        subprocess.run([str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r",
                        str(app_dir / "requirements.txt")], check=True, **NO_WINDOW)
    log(f"updated to {tag}")


def restart():
    if FROZEN:  # a fresh onefile copy must not reuse this one's unpack folder, which goes away when we exit
        subprocess.Popen([str(APP_DIR / "Hush.exe")], cwd=str(APP_DIR), env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"},
                         creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)
        return
    if not WIN:  # the LaunchAgent sets AbandonProcessGroup, so this child outlives us
        subprocess.Popen([sys.executable, str(APP_DIR / "hush.py")], cwd=str(APP_DIR), start_new_session=True)
        return
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe") if exe.with_name("pythonw.exe").exists() else exe
    subprocess.Popen([str(pyw), str(APP_DIR / "hush.py")], cwd=str(APP_DIR),
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


# ---------- update signature ----------
# Release zips carry an ed25519 signature from a key that lives only on Julian's PC and never touches GitHub, so
# someone who takes over the GitHub account can't ship an update. Signed text: "Hush <version> <sha256>\n", so an
# old signed zip can't be re-posted as a newer version. The stdlib has no ed25519, so this is the RFC 8032 section 6
# reference verifier, unchanged apart from names. test_hush.py checks it against the RFC test vector.
PUBKEY = bytes.fromhex("f20732114f698cd3f6569e9fb8165edc8426c54e16767f15d95c45363ba1d024")
_P = 2**255 - 19
_Q = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(P, Q):
    A, B = (P[1] - P[0]) * (Q[1] - Q[0]) % _P, (P[1] + P[0]) * (Q[1] + Q[0]) % _P
    C, D = 2 * P[3] * Q[3] * _D % _P, 2 * P[2] * Q[2] % _P
    E, F, G, H = B - A, D - C, D + C, B + A
    return (E * F, G * H, F * G, E * H)


def _mul(s, P):
    Q = (0, 1, 1, 0)
    while s > 0:
        if s & 1: Q = _add(Q, P)
        P = _add(P, P)
        s >>= 1
    return Q


def _equal(P, Q):
    return (P[0] * Q[2] - Q[0] * P[2]) % _P == 0 and (P[1] * Q[2] - Q[1] * P[2]) % _P == 0


def _recover_x(y, sign):
    if y >= _P: return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    if x2 == 0: return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0: x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0: return None
    if (x & 1) != sign: x = _P - x
    return x


def _decompress(s):
    if len(s) != 32: return None
    y = int.from_bytes(s, "little")
    sign, y = y >> 255, y & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    return None if x is None else (x, y, 1, x * y % _P)


_GY = 4 * pow(5, _P - 2, _P) % _P
_G = (_recover_x(_GY, 0), _GY, 1, _recover_x(_GY, 0) * _GY % _P)


def ed25519_verify(public, msg, sig):
    if len(public) != 32 or len(sig) != 64: return False
    A, R = _decompress(public), _decompress(sig[:32])
    if not A or not R: return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _Q: return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + public + msg).digest(), "little") % _Q
    return _equal(_mul(s, _G), _add(R, _mul(h, A)))


# Everyday key: RSA-2048 held by Windows Hello in Julian's PC's TPM (scripts/hello-sign.ps1), the same one LOUPE trusts.
# PKCS#1 v1.5 with SHA-256, checked with pow(); PUBKEY above stays as the recovery key.
HELLO_N = int("d1d986696315417afdb6fdd6571a511d63bd7e93ac433ee3095ac9264ebf8f65663c068d8705abf2697e43f0ba27e39a6a761a7dba36c4dd8e7202c20ad8cb9791e38fd586b3070f0a5aae1f1324138d1743e76130a57e6463836bd7b436b737b1a831a27c5fa2db511133e8da83265bb68c64803766cff46ff888eeed5da48dbf6935e0c7b384f35e67d65676ad0dc95de53eb4671e23f4b92df11c10d9f229b1dee591badaeda21fa92ab6a7acd40333d5f846cf0b54bff9f493cb85a08dfb411bf4c43c5fdbca09549237a9d5e30c9337213fb593cdbbd82619a7036922c3e138b9d847a2e96e78a136d021db8236a259ed6594982714fb0d584739c47db7", 16)
HELLO_E = 65537
SHA256_INFO = bytes.fromhex("3031300d060960864801650304020105000420")  # DER DigestInfo prefix for SHA-256


def rsa_verify(n, e, msg, sig):
    k = (n.bit_length() + 7) // 8
    if len(sig) != k or int.from_bytes(sig, "big") >= n: return False
    em = pow(int.from_bytes(sig, "big"), e, n).to_bytes(k, "big")
    t = SHA256_INFO + hashlib.sha256(msg).digest()
    return em == b"\x00\x01" + b"\xff" * (k - 3 - len(t)) + b"\x00" + t


def signed(tag, data, sig_b64, key=PUBKEY, hello=(HELLO_N, HELLO_E)):
    try: sig = base64.b64decode(sig_b64.strip(), validate=True)
    except ValueError: return False
    msg = f"Hush {tag.lstrip('v')} {hashlib.sha256(data).hexdigest()}\n".encode()
    return ed25519_verify(key, msg, sig) if len(sig) == 64 else rsa_verify(*hello, msg, sig)


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if WIN else None
_instance = None


def single_instance(lock_file=None):
    """Hold the per-login lock: a named mutex on Windows, an flock on macOS (the menu bar app and LOUPE's headless copy
    can both start). False if another Hush holds it. The OS lets go when the process ends, even after a crash."""
    global _instance
    if WIN:
        _instance = _kernel32.CreateMutexW(None, False, "Local\\Hush")
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    import fcntl
    lock_file = lock_file or LOCK_FILE
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_file, "a+")
    try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: f.close(); return False
    _instance = f
    return True


def release_instance():
    """Let a restarted copy take over before this one exits."""
    global _instance
    if not _instance: return
    if WIN: _kernel32.CloseHandle(_instance)
    else: _instance.close()
    _instance = None


def installed_housekeeping():
    """Installed exe: drop the copy an update swapped out, and show the running version in Installed apps."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Hush",
                            0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "DisplayVersion", 0, winreg.REG_SZ, VERSION)
    except OSError: pass  # a build run from dist\, not installed
    try: (APP_DIR / "Hush.exe.old").unlink(missing_ok=True)
    except OSError: pass  # the swapped-out copy is still exiting; the next start clears it


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
OLD_STARTUP_LNK = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs\Startup\Hush.lnk"


def startup_command():
    """What Windows runs at login: the exe itself (updates swap it in place, so the path never changes)."""
    if FROZEN: return f'"{sys.executable}"'
    return f'"{Path(sys.executable).with_name("pythonw.exe")}" "{Path(__file__).resolve()}"'


def starts_with_windows():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k: winreg.QueryValueEx(k, "Hush")
        return True
    except OSError:
        return OLD_STARTUP_LNK.exists()  # installs before 1.5.0 used a Startup shortcut


def set_start_with_windows(on):
    OLD_STARTUP_LNK.unlink(missing_ok=True)  # the Run value replaces it either way, so it never runs twice
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        if on: winreg.SetValueEx(k, "Hush", 0, winreg.REG_SZ, startup_command())
        else:
            try: winreg.DeleteValue(k, "Hush")
            except FileNotFoundError: pass


# ---------- headless (LOUPE add-on) ----------
def process_name(pid):
    """Lowercase name of a live process, or "" if there is none."""
    if WIN:
        try: return psutil.Process(pid).name().lower()
        except psutil.Error: return ""
    buf = ctypes.create_string_buffer(256)  # libproc: no ps to start every 5 s
    n = ctypes.CDLL(ctypes.util.find_library("proc")).proc_name(ctypes.c_int(pid), buf, ctypes.c_uint32(256))
    return buf.raw[:n].decode("utf-8", "replace").lower() if n > 0 else ""


def loupe_owns():
    """True while a running LOUPE has taken Hush in, so this tray or menu bar copy should step aside."""
    if HEADLESS: return False
    try: pid = int(json.loads(LOUPE_FILE.read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError): return False
    return process_name(pid) == ("loupe.exe" if WIN else "loupe")  # a crashed LOUPE leaves the file, not the process


def emit(**msg):
    """One JSON line to LOUPE. A closed pipe means LOUPE is gone; stdin EOF stops us right after."""
    try: print(json.dumps(msg), flush=True)
    except (OSError, ValueError, AttributeError): pass


def headless_commands(state, settings, lines):
    """LOUPE's commands, one per line, until quit or EOF (LOUPE quit or died)."""
    for line in lines:
        cmd = line.strip()
        if cmd == "quit": return
        if cmd in ("pause", "resume"): state["paused"] = cmd == "pause"
        elif cmd in ("quiet on", "quiet off"):
            settings["quiet_mute"] = cmd == "quiet on"
            save_settings(settings)
        state["tick"] = True  # report the change even if the status line stays the same


# ---------- tray ----------
def _draw_icon(on):
    """Dot with a vertical line through it. Only the colors change: grey while watching, cyan while Hush holds a mute."""
    from PIL import Image, ImageDraw
    s = 4  # draw at 4x, downsample for smooth edges
    im = Image.new("RGBA", (64 * s, 64 * s), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    dr.ellipse((8 * s, 8 * s, 56 * s, 56 * s), fill=(0, 200, 220, 255) if on else (120, 122, 126, 255))
    dr.rectangle((26 * s, 0, 38 * s, 64 * s), fill=(0, 0, 0, 0))  # transparent gap around the line
    dr.rounded_rectangle((29 * s, 1 * s, 35 * s, 63 * s), radius=3 * s, fill=(255, 255, 255, 255) if on else (200, 200, 198, 255))
    if WIN: return im.resize((64, 64), Image.LANCZOS)
    # pystray stretches the image to the full menu bar height on macOS, so pad it to sit like a system icon
    pad = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    pad.paste(im.resize((46, 46), Image.LANCZOS), (9, 9))
    return pad


ICONS = {}


def icon_img(on):
    if on not in ICONS: ICONS[on] = _draw_icon(on)
    return ICONS[on]


def main():
    if loupe_owns(): log("LOUPE runs Hush, standing aside"); return  # one tray icon: LOUPE's
    if not single_instance():
        if HEADLESS: emit(status="standalone"); sys.exit(3)  # another Hush holds the lock: LOUPE leaves it be
        return
    if FROZEN and not HEADLESS: installed_housekeeping()
    state = {"paused": False, "status": "starting", "stop": False, "busy": False, "update": "", "tick": True}
    settings = load_settings()
    if HEADLESS: icon = None
    else:
        import pystray
        icon = pystray.Icon("hush", icon_img(False), "Hush")

    def notify(msg):
        if not icon: return
        try: icon.notify(msg, "Hush")
        except Exception: pass  # not every pystray backend has notifications; never let that block an update

    def loop():
        mic, d = (ClaudeMic() if WIN else MacClaudeMic()), Discord()
        m, retry_at, last, n = Muter(d, lambda: settings["quiet_mute"]), 0, None, 0
        while not state["stop"]:
            state["busy"] = m.talking or m.we_muted  # never restart for an update mid-dictation
            n += 1
            if n % 20 == 0 and not state["busy"] and loupe_owns():  # every 5 s, never mid-dictation
                log("LOUPE took Hush in, handing over")
                state["handover"] = True
                break
            try:
                if state["paused"]:
                    state["status"] = "paused"
                elif time.time() >= retry_at:
                    if not d.pipe:
                        d.connect()  # connect up front so the tray shows the real Discord state
                        if not m.we_muted: restore_volume(d)
                    m.tick(mic.active())
                    state["status"] = "muting Discord" if m.we_muted else "connected to Discord"
            except Exception as e:
                msg = "Discord not running" if "not running" in str(e) else str(e)[:60]
                if state["status"] != msg: log(f"error {e!r}")  # don't spam the log every retry
                state["status"] = msg
                m.talking = m.we_muted and m.talking  # if the mute never landed, retry it on the next active poll
                retry_at = time.time() + 5
            if HEADLESS:  # tell LOUPE only on change
                now = (state["status"], m.we_muted)
                if state["tick"] or now != last:
                    last, state["tick"] = now, False
                    emit(status=state["status"], holding=m.we_muted, paused=state["paused"], quiet=settings["quiet_mute"],
                         keys=bool(env("DISCORD_CLIENT_ID") and env("DISCORD_CLIENT_SECRET")), version=VERSION)
            else:
                if icon.icon is not icon_img(m.we_muted): icon.icon = icon_img(m.we_muted)  # only touch the tray on change
                if icon.title != f"Hush | {state['status']}": icon.title = f"Hush | {state['status']}"
            time.sleep(POLL)
        try: m.release()
        except Exception: pass
        if state.get("handover"): icon.stop()  # main returns, the lock goes with the process, LOUPE's copy takes over

    loop_thread = threading.Thread(target=loop, daemon=True)
    check_lock = threading.Lock()
    if HEADLESS:  # LOUPE updates this copy and owns startup, so neither runs here
        loop_thread.start()
        headless_commands(state, settings, sys.stdin or [])  # no stdin (none passed): nothing to control us, so stop
        state["stop"] = True
        loop_thread.join(timeout=5)  # give back any mute we hold; LOUPE waits 8 s before it kills us
        return

    def shutdown():
        state["stop"] = True
        loop_thread.join(timeout=3)  # let the loop give back any mute it holds
        icon.stop()

    def check(manual):
        """Look for a newer release and install it. Waits until no dictation is in progress."""
        if not check_lock.acquire(blocking=False): return
        try:
            state["update"] = "checking for updates"
            rel = newer_release()
            if not rel:
                state["update"] = f"up to date ({VERSION})"
                if manual: notify(f"Hush {VERSION} is up to date.")
                return
            if (APP_DIR / ".git").exists():  # a git pull would run unsigned code, so a clone only says so
                state["update"] = f"{rel[0]} is out: git pull"
                if manual: notify(f"Hush {rel[0]} is out. This copy is a git clone: update it with git pull.")
                return
            state["update"] = f"updating to {rel[0]}"
            while state["busy"] and not state["stop"]: time.sleep(1)
            if state["stop"]: return
            apply_update(*rel)
            notify(f"Updated to {rel[0]}. Restarting.")
            release_instance()
            restart()
            shutdown()
        except Exception as e:
            log(f"update error {e!r}")
            state["update"] = "update check failed"
            if manual: notify("Update check failed. See the log.")
        finally:
            check_lock.release()

    def auto_updates():
        time.sleep(30)  # let startup settle
        while not state["stop"]:
            if settings["auto_update"]: check(manual=False)
            for _ in range(UPDATE_EVERY):
                if state["stop"]: return
                time.sleep(1)

    def toggle_pause(_, __): state["paused"] = not state["paused"]

    def toggle_auto(_, __):
        settings["auto_update"] = not settings["auto_update"]
        save_settings(settings)

    def toggle_quiet(_, __):
        settings["quiet_mute"] = not settings["quiet_mute"]
        save_settings(settings)

    def toggle_startup(_, __):
        try: set_start_with_windows(not starts_with_windows())
        except OSError as e: log(f"startup toggle error {e!r}"); notify("Could not change Start with Windows. See the log.")

    icon.menu = pystray.Menu(
        pystray.MenuItem(lambda _: state["status"], None, enabled=False),
        pystray.MenuItem(lambda _: state["update"] or f"Hush {VERSION}", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Pause", toggle_pause, checked=lambda _: state["paused"]),
        pystray.MenuItem("Quiet mute (no Discord sound)", toggle_quiet, checked=lambda _: settings["quiet_mute"]),
        pystray.MenuItem("Check for updates", lambda: threading.Thread(target=check, args=(True,), daemon=True).start()),
        pystray.MenuItem("Auto update", toggle_auto, checked=lambda _: settings["auto_update"]),
        pystray.MenuItem("Start with Windows", toggle_startup, checked=lambda _: starts_with_windows(), visible=WIN),
        pystray.MenuItem("Quit", lambda: shutdown()),
    )
    loop_thread.start()
    threading.Thread(target=auto_updates, daemon=True).start()
    if sys.platform == "darwin":
        import AppKit  # menu bar only: an accessory app gets no Dock icon
        AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    icon.run()


if __name__ == "__main__":
    main()
