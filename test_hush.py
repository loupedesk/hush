import os
"""Self-check for the mute/unmute edge logic. Run: .venv\\Scripts\\python test_hush.py"""
import hush

hush.log = lambda msg: None
hush.RELEASE_POLLS = 2  # the sequences below assume the Windows hold; macOS uses a longer one


class FakeDiscord:
    def __init__(self, muted, call=True): self.m, self.calls, self.call = muted, [], call
    def muted(self): return self.m
    def in_call(self): return self.call
    vol = 80
    def input_volume(self): return self.vol
    def set_input_volume(self, v): self.vol = v; self.calls.append(("vol", v))
    def set_mute(self, v): self.m = v; self.calls.append(v)


def run(start_muted, seq, user=None, call=True):
    d = FakeDiscord(start_muted, call)
    m = hush.Muter(d)
    for i, a in enumerate(seq):
        if user and i in user: d.m = user[i]
        m.tick(a)
    return d


# dictate while unmuted: mute, then unmute after 2 idle polls
d = run(False, [1, 1, 0, 0]); assert d.calls == [True, False] and not d.m
# one idle blip does not unmute
d = run(False, [1, 0, 1, 1]); assert d.calls == [True]
# already muted by user: never touched
d = run(True, [1, 1, 0, 0, 0]); assert d.calls == [] and d.m
# user unmutes mid-dictation: helper does not re-touch
d = run(False, [1, 1, 0, 0], user={1: False}); assert d.calls == [True]
# not in a voice call: never touched
d = run(False, [1, 1, 0, 0], call=False); assert d.calls == [] and not d.m

# quiet mute: volume to 0 and back, mute flag never touched
hush.remember_volume = lambda v: None
def run_quiet(seq, user_vol=None):
    d = FakeDiscord(False); m = hush.Muter(d, quiet=lambda: True)
    for i, a in enumerate(seq):
        if user_vol and i in user_vol: d.vol = user_vol[i]
        m.tick(a)
    return d
d = run_quiet([1, 1, 0, 0]); assert d.calls == [("vol", 0), ("vol", 80)] and not d.m
# user moves the slider mid-dictation: helper leaves it
d = run_quiet([1, 1, 0, 0], user_vol={1: 50}); assert d.calls == [("vol", 0)] and d.vol == 50

# stuck at 0 with Quiet mute on and no mute held: restored to the last normal volume, within a few idle polls
hush.WATCH_POLLS = 2
mem = {}
hush.last_normal = lambda: mem.get("v")
hush.keep_normal = lambda v: mem.__setitem__("v", v)
d = FakeDiscord(False); m = hush.Muter(d, quiet=lambda: True)
for _ in range(4): m.tick(0)
assert mem["v"] == 80 and d.calls == []  # normal volume is remembered, nothing touched
d.vol = 0
for _ in range(4): m.tick(0)
assert d.vol == 80 and d.calls == [("vol", 80)]
# a quiet mute we hold is never "healed"
d = FakeDiscord(False); m = hush.Muter(d, quiet=lambda: True); mem.clear()
for a in [1, 1, 1, 1]: m.tick(a)
assert d.vol == 0 and m.we_muted and d.calls == [("vol", 0)]
# Quiet mute off: volume never read or changed
d = FakeDiscord(False); d.vol = 0; m = hush.Muter(d)
for _ in range(6): m.tick(0)
assert d.calls == []

# version compare
assert hush.vtuple("v1.10.0") > hush.vtuple("1.9.3") and hush.vtuple("v1.1.0") == hush.vtuple("1.1.0")

# zip update: files land in the app folder, path escapes are refused
import io, tempfile, zipfile
from pathlib import Path
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as z:
    z.writestr("gigolajulian-hush-abc123/hush.py", "new")
    z.writestr("gigolajulian-hush-abc123/assets/icon.svg", "svg")
    z.writestr("gigolajulian-hush-abc123/../../evil.txt", "x")
hush._get = lambda url, timeout=0: buf.getvalue() if url == "zip" else b"sig"
real_signed = hush.signed
hush.signed = lambda tag, data, sig: tag == "v9.9.9" and data == buf.getvalue() and sig == "sig"
with tempfile.TemporaryDirectory() as t:
    app = Path(t) / "a" / "app"; app.mkdir(parents=True)
    (app / "hush.py").write_text("old")
    for tag, z, s in (("v9.9.8", "zip", "sig"), ("v9.9.9", "zip", None), ("v9.9.9", None, None)):  # bad or no signature
        try: hush.apply_update(tag, z, s, app_dir=app); raise AssertionError("unsigned update installed")
        except RuntimeError as e: assert "not installing" in str(e)
    assert (app / "hush.py").read_text() == "old"
    hush.apply_update("v9.9.9", "zip", "sig", app_dir=app)
    assert (app / "hush.py").read_text() == "new" and (app / "assets" / "icon.svg").exists()
    assert not any(p.name == "evil.txt" for p in Path(t).rglob("*"))
    # installed exe: the signed exe swaps in, the running one moves aside; unsigned never touches it
    (app / "Hush.exe").write_bytes(b"old exe")
    try: hush.apply_update("v9.9.9", "zip", None, app_dir=app, frozen=True); raise AssertionError("unsigned exe installed")
    except RuntimeError: assert (app / "Hush.exe").read_bytes() == b"old exe"
    hush.apply_update("v9.9.9", "zip", "sig", app_dir=app, frozen=True)
    assert (app / "Hush.exe").read_bytes() == buf.getvalue() and (app / "Hush.exe.old").read_bytes() == b"old exe"
    assert not (app / "Hush.exe.new").exists()
hush.signed = real_signed

# release assets: the exe picks hush-<tag>.exe, a source copy the zip; none means unsigned
import json
rel = {"tag_name": "v2.0.0", "assets": [{"name": n, "browser_download_url": "u/" + n} for n in
       ("hush-v2.0.0.zip", "hush-v2.0.0.zip.sig", "hush-v2.0.0.exe", "hush-v2.0.0.exe.sig")]}
hush._get = lambda url, timeout=0: json.dumps(rel).encode()
assert hush.latest_release() == ("v2.0.0", "u/hush-v2.0.0.zip", "u/hush-v2.0.0.zip.sig")
hush.FROZEN = True
assert hush.latest_release() == ("v2.0.0", "u/hush-v2.0.0.exe", "u/hush-v2.0.0.exe.sig")
rel["assets"] = rel["assets"][:2]
assert hush.latest_release() == ("v2.0.0", None, None)
hush.FROZEN = False

# Start with Windows: toggles a Run value under a scratch key, and clears the old Startup shortcut
if hush.WIN:
    hush.RUN_KEY = r"Software\HushSelfTest\Run"
    hush.OLD_STARTUP_LNK = Path(tempfile.mkdtemp()) / "Hush.lnk"
    hush.OLD_STARTUP_LNK.write_text("lnk")
    assert hush.starts_with_windows()
    hush.set_start_with_windows(True)
    assert hush.starts_with_windows() and not hush.OLD_STARTUP_LNK.exists()
    hush.set_start_with_windows(False)
    assert not hush.starts_with_windows()
    hush.set_start_with_windows(False)  # off twice is fine
    hush.winreg.DeleteKey(hush.winreg.HKEY_CURRENT_USER, hush.RUN_KEY)
    hush.winreg.DeleteKey(hush.winreg.HKEY_CURRENT_USER, r"Software\HushSelfTest")

# ed25519 verifier: RFC 8032 test 1 (empty message), then tampered inputs
pk = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
sig = bytes.fromhex("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")
assert hush.ed25519_verify(pk, b"", sig)
assert not hush.ed25519_verify(pk, b"x", sig)
assert not hush.ed25519_verify(pk, b"", sig[:-1] + bytes([sig[-1] ^ 1]))
assert not hush.ed25519_verify(hush.PUBKEY, b"", sig)
assert not hush.signed("v1.0.0", b"zip", "not base64!") and not hush.signed("v1.0.0", b"zip", "")
# headless (LOUPE): commands change state until quit; quiet mute is saved for the standalone app too
hush.SETTINGS_FILE = Path(tempfile.mkdtemp()) / "settings.json"
st, se = {"paused": False, "tick": False}, {"quiet_mute": False}
hush.headless_commands(st, se, iter(["pause", "quiet on ", "bogus", "quit", "resume"]))
assert st["paused"] and st["tick"] and se["quiet_mute"] and json.loads(hush.SETTINGS_FILE.read_text())["quiet_mute"]
hush.headless_commands(st, se, iter(["resume", "quiet off"]))  # EOF ends it too
assert not st["paused"] and not se["quiet_mute"]
# Windows Hello key: RSA PKCS#1 v1.5 SHA-256 (a 1024-bit test key made with node crypto.sign), and the real key's size
tn = int("d6228b01be66538387325d55e0bb4b134888ce985a39a0670c9a363bdebf9071fc3ade26930cd039047b606c74d48877e1b7ac0974150e35eae77e96fd174b8917632895eda86439b5ca1023942d6472eb46822674a0bd2b38da2fb3fbcb50123d2dbd96e4caf4a251353c014f20953548c066c6b7e7c72241315e4aff850a8f", 16)
tsig = "UkziZ8hFjJzDPvZDnN7T7EBPdSKghs1UuWq+qNBRIS9xpj8I37Gknoj6FutBlOcv1pkSA3yh73fyDmJQ41AfeYIb3OqHzcZ1livUS5b1zx3n/7w+rt1H8AhoKvdxWCgCDGUIoqBzlhHeDUV3ijRU+6ARS8kps2/eYIEkur23JYs="
assert hush.signed("v1.7.0", b"zip", tsig, hello=(tn, 65537))
assert not hush.signed("v1.6.0", b"zip", tsig, hello=(tn, 65537))  # an old signature re-posted as a newer version
assert not hush.signed("v1.7.0", b"zap", tsig, hello=(tn, 65537))
assert not hush.signed("v1.7.0", b"zip", tsig)  # not the release key
assert hush.HELLO_N.bit_length() == 2048
# LOUPE took Hush in: only a live LOUPE.exe counts, so a crashed LOUPE never keeps Hush off
if hush.WIN:
    hush.LOUPE_FILE = Path(tempfile.mkdtemp()) / "loupe.json"
    assert not hush.loupe_owns()  # no file
    hush.LOUPE_FILE.write_text("not json")
    assert not hush.loupe_owns()
    hush.LOUPE_FILE.write_text(json.dumps({"pid": os.getpid()}))
    assert not hush.loupe_owns()  # alive, but python, not LOUPE
    import psutil
    real = psutil.Process
    psutil.Process = lambda pid: type("P", (), {"name": lambda self: "LOUPE.exe"})()
    assert hush.loupe_owns()
    psutil.Process = real
else:  # macOS: the LOUPE app's process is named LOUPE; a dev Electron or this python does not count
    hush.LOUPE_FILE = Path(tempfile.mkdtemp()) / "loupe.json"
    assert not hush.loupe_owns()
    hush.LOUPE_FILE.write_text("not json")
    assert not hush.loupe_owns()
    hush.LOUPE_FILE.write_text(json.dumps({"pid": os.getpid()}))
    assert hush.process_name(os.getpid()).startswith("python") and not hush.loupe_owns()
    assert hush.process_name(2**22 + 12345) == ""  # no such process
    real = hush.process_name
    hush.process_name = lambda pid: "loupe"
    assert hush.loupe_owns()
    hush.HEADLESS = True
    assert not hush.loupe_owns()  # LOUPE's own copy never steps aside from itself
    hush.HEADLESS, hush.process_name = False, real
    # per-login lock: one holder at a time, free again once the holder lets go (or exits)
    import subprocess, sys
    lock = Path(tempfile.mkdtemp()) / "hush.lock"
    held_by_other = lambda: subprocess.run([sys.executable, "-c", "import sys, hush; from pathlib import Path; "
                                            "sys.exit(0 if hush.single_instance(Path(sys.argv[1])) else 3)", str(lock)],
                                           cwd=str(Path(__file__).resolve().parent)).returncode == 3
    assert hush.single_instance(lock) and held_by_other()
    hush.release_instance()
    assert not held_by_other()
# headless needs nothing but the standard library, so LOUPE can run it on any python3
import subprocess, sys
probe = "import sys; sys.argv.append('--headless'); import hush; assert not {'pystray', 'PIL'} & set(sys.modules), sys.modules.keys()"
assert subprocess.run([sys.executable, "-c", probe], cwd=str(Path(__file__).resolve().parent)).returncode == 0
print("ok")
