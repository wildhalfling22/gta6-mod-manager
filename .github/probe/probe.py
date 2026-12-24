import base64, ctypes, io, json, os, runpy, subprocess, sys, time, zipfile
from ctypes import wintypes
from pathlib import Path
from PIL import ImageGrab
u = ctypes.windll.user32
exe = str(Path("dist/GTA6ModManager.exe").resolve())
sys.argv = ["x", "gta6_mod_manager.pyw"]
src = open(".github/probe/test_spot.py").read().split('R="me/Drift"')[0]; exec(src)
game = Path("C:/Larp"); (game / "bin").mkdir(parents=True); (game / "bin/larp.exe").touch()
csc = r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
subprocess.run([csc, "/nologo", "/target:exe", "/out:C:\\drag.exe", ".github\\probe\\src.cs"], check=True); (game / "larp-launcher.exe").write_bytes(Path("C:/drag.exe").read_bytes())
data = Path(os.environ["LOCALAPPDATA"]) / "GTA6ModUpdater"
e = Engine(data); e.settings.update(A["detect_style"](game), game=str(game), check_on_start=False, style_checked=True)
NAMES = ["octocat/Hello-World", "psf/requests", "pallets/flask", "wildhalfling22/not-a-real-repo", "git/git"]
for r_ in NAMES: rel(r_, "v1", {r_.split("/")[1] + ".asi": v(r_)}); e.add(r_); install(e, r_)
e.save(); P = game / "bin/plugins"
on = lambda: sorted(p.stem for p in P.glob("*.asi"))
subprocess.Popen([exe], cwd="C:\\")
def windows():
    hit = []
    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(h, _):
        b = ctypes.create_unicode_buffer(200); u.GetWindowTextW(h, b, 200)
        c = ctypes.create_unicode_buffer(200); u.GetClassNameW(h, c, 200)
        if u.IsWindowVisible(h) and (b.value or c.value == "#32768"): hit.append((h, b.value, c.value))
        return True
    u.EnumWindows(each, 0); return hit
def win(title, cls=None, wait=15):
    for _ in range(wait * 4):
        for h, t, c in windows():
            if t == title and (cls is None or cls in c): return h
        time.sleep(.25)
    print("!! no window", title, [x[1:] for x in windows()]); return None
def area(h):
    r = wintypes.RECT(); u.GetClientRect(h, ctypes.byref(r)); q = wintypes.POINT(0, 0); u.ClientToScreen(h, ctypes.byref(q)); return q.x, q.y, q.x + r.right, q.y + r.bottom
def click(x, y): u.SetCursorPos(x, y); time.sleep(.25); u.mouse_event(2, 0, 0, 0, 0); time.sleep(.05); u.mouse_event(4, 0, 0, 0, 0); time.sleep(1.2)
def away(): u.SetCursorPos(5, 700); time.sleep(.4)
def buttons(h):
    away(); box = area(h); im = ImageGrab.grab(box).convert("RGB"); px = im.load(); out = []
    for y in range(0, im.height):
        x = 0
        while x < im.width:
            c = px[x, y]
            if c in ((32, 36, 47), (255, 106, 166)):
                a = x
                while x < im.width and px[x, y] == c: x += 1
                if x - a > 30 and not any(o[0] < x and a < o[1] and y - o[3] < 34 for o in out): out.append([a, x, c[0] == 255, y])
            x += 1
    return [((a + b) // 2 + box[0], y + 12 + box[1], pink) for a, b, pink, y in out]
def shot(tag):
    im = ImageGrab.grab().convert("RGB"); im.thumbnail((1000, 1000)); b = io.BytesIO(); im.save(b, "JPEG", quality=45); print("SHOT", tag, base64.b64encode(b.getvalue()).decode(), flush=True)
def keys(text):
    for ch in text:
        w = u.VkKeyScanW(ord(ch)); s = w >> 8 & 1
        if s: u.keybd_event(16, 0, 0, 0)
        u.keybd_event(w & 255, 0, 0, 0); u.keybd_event(w & 255, 0, 2, 0)
        if s: u.keybd_event(16, 0, 2, 0)
        time.sleep(.02)
def key(v_): u.keybd_event(v_, 0, 0, 0); u.keybd_event(v_, 0, 2, 0); time.sleep(.8)
BAD = 0
def check(c, m):
    global BAD; BAD += not c; print("RESULT", "ok  " if c else "FAIL", m, flush=True)
main = win("GTA 6 Mod Manager", "Tk", 60); time.sleep(3); u.SetForegroundWindow(main); time.sleep(1)
def tool(i):
    b = buttons(main); low = max(x[1] for x in b); row = sorted(x for x in b if abs(x[1] - low) < 6); click(*row[i][:2])
try:
    shot("main"); print("buttons", len(buttons(main)))
    tool(0); check(on() == [], ("all off", on())); tool(0); check(len(on()) == 5, ("back on", on()))
    # profile
    tool(1); d = win("Profiles"); b = [x for x in buttons(d)]; x0, y0, x1, y1 = area(d)
    ent = min((x for x in b if x[1] > y0 + (y1 - y0) * .75), key=lambda x: (x[1], x[0])); click(*ent[:2]); keys("Two\r"); shot("profile"); key(27)
    st = json.loads((data / "state.json").read_text())["settings"]; check(list(st.get("profiles", {})) == ["Two"], st.get("profiles"))
    tool(0); check(on() == [], "off before profile"); tool(1); key(13); d = win("Profiles"); click(*[x for x in buttons(d) if x[2]][0][:2]); time.sleep(1); check(len(on()) == 5, ("profile used", on()))
    # hunt, git is the broken one
    tool(2); d = win("Find the broken mod"); click(*[x for x in buttons(d) if x[2]][0][:2]); time.sleep(1)
    for i in range(9):
        d = win("Find the broken mod"); pink = [x for x in buttons(d) if x[2]]; print("  test", i + 1, on(), len(pink))
        if i == 1: shot("hunt")
        if len(pink) == 1: break
        click(*pink[0 if "git" in on() else 1][:2]); time.sleep(.6)
    shot("found"); click(*pink[0][:2]); time.sleep(1); check(len(on()) == 4 and "git" not in on(), ("hunt keeps git off", on()))
    # share
    time.sleep(1); b = buttons(main); low = max(x[1] for x in b); row = sorted(x for x in b if abs(x[1] - low) < 6); click(*row[3][:2]); shot("menu"); key(0x28); key(13); d = win("Share your mod list", wait=30); time.sleep(1); shot("share")
    click(*[x for x in buttons(d) if x[2]][0][:2]); time.sleep(2); keys("C:\\mine\r"); time.sleep(3)
    f = Path("C:/mine.json"); check(f.is_file() and "not-a-real" not in f.read_text() and "git/git" not in f.read_text() and "psf/requests" in f.read_text(), f.read_text() if f.is_file() else "no file")
    for h, t, c in windows():
        if c == "CabinetWClass": u.PostMessageW(h, 16, 0, 0)
    time.sleep(1); u.SetForegroundWindow(main); time.sleep(1)
    # play
    b = [x for x in buttons(main) if x[2] and x[1] < area(main)[1] + 60]; click(*b[0][:2]); q = win("GTA 6 Mod Manager", "#32770"); shot("play"); key(13); time.sleep(4)
    pl = Path("C:/played.txt"); check(pl.is_file() and pl.read_text() == "C:\\Larp tcl=", pl.read_text() if pl.is_file() else "not started")
    # drop two zips, then a list
    def drag(*files):
        p = subprocess.Popen(["C:\\drag.exe", *files], stdout=subprocess.PIPE, text=True); time.sleep(3); u.SetCursorPos(30, 20); time.sleep(.3); u.mouse_event(2, 0, 0, 0, 0); time.sleep(.4)
        x0, y0, x1, y1 = area(main)
        for i in range(1, 11): u.mouse_event(1, 1, 0, 0, 0); u.SetCursorPos(30 + (x0 + 250 - 30) * i // 10, 20 + (y0 + 350 - 20) * i // 10); time.sleep(.12)
        time.sleep(.6); shot("drag"); u.mouse_event(4, 0, 0, 0, 0)
        try: print("  ", p.communicate(timeout=8)[0])
        except subprocess.TimeoutExpired: p.kill(); print("   drag stuck")
    for z in ("One", "Two"):
        with zipfile.ZipFile(f"C:/{z}.zip", "w") as q: q.writestr(z + ".asi", z * 50)
    drag("C:\\One.zip", "C:\\Two.zip")
    for z in ("One", "Two"):
        d = win("Where the files go"); time.sleep(1); shot("drop " + z); click(*[x for x in buttons(d) if x[2]][-1][:2]); time.sleep(2)
    check({"One", "Two"} <= set(on()), ("dropped", on()))
    Path("C:/friend.json").write_text(json.dumps({"app": "GTA 6 Mod Manager", "format": 1, "mods": [{"repo": "letilav0/VISE"}, {"repo": "psf/requests"}]}))
    drag("C:\\friend.json"); d = win("Mods in this list"); time.sleep(1); shot("list"); check(bool(d), "list opened by dropping"); key(27)
    # closed in the middle of a search
    before = on(); tool(2); d = win("Find the broken mod"); click(*[x for x in buttons(d) if x[2]][0][:2]); time.sleep(1); check(on() == [], "search started")
    subprocess.run(["taskkill", "/f", "/im", "GTA6ModManager.exe"]); time.sleep(2); subprocess.Popen([exe], cwd="C:\\"); main = win("GTA 6 Mod Manager", "Tk", 60); d = win("Find the broken mod"); time.sleep(2); shot("resumed")
    b = buttons(d); low = max(x[1] for x in b); click(*sorted(x for x in b if abs(x[1] - low) < 6)[0][:2]); time.sleep(1.5); check(on() == before, ("put back after a crash", on()))
except Exception:
    import traceback; traceback.print_exc(); BAD += 1; shot("crash")
print((data / "log.txt").read_text()); subprocess.run(["taskkill", "/f", "/im", "GTA6ModManager.exe"]); sys.exit(BAD)
