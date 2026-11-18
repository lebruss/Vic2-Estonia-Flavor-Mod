#!/usr/bin/env python3
"""Live observation harness for Victoria II -> Mistral Large 4.

Two ways to feed the model game state it cannot get from a save file:

  screenshot : capture the screen (mss) and ask a Mistral vision model to
               read the Victoria II UI into structured JSON.
  memory     : attach to v2game.exe on Windows with ctypes (ReadProcessMemory)
               and scan/narrow/track live values, Cheat-Engine style. No pip
               dependencies; addresses drift per patch, so rescan each session.

Both can merge with the save-file brief from vic2_advisor.py and emit a
ready-to-paste Mistral Large 4 prompt.

Single-player assistance only - do not use memory reading in multiplayer.

Examples:
  python tools/vic2_observer.py screenshot --ask "What should I do?"
  python tools/vic2_observer.py screenshot --shot check.png        # capture only, no API
  python tools/vic2_observer.py screenshot --image myshot.png      # analyze existing png
  python tools/vic2_observer.py loop --every 10 --out obs.md --save autosave.v2
  python tools/vic2_observer.py memory scan 812.3 --type float --state mem.json
  python tools/vic2_observer.py memory narrow 790.1 --state mem.json
  python tools/vic2_observer.py memory track treasury 0x1A2B3C4 --type float --state mem.json
  python tools/vic2_observer.py memory read --state mem.json
  python tools/vic2_observer.py --selftest

Optional deps (pip): mss (screenshots), pynput (--hotkey). Memory mode needs
nothing beyond Windows + stdlib. Vision calls need MISTRAL_API_KEY in the env.
"""

import argparse
import base64
import json
import os
import re
import struct
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vic2_advisor  # noqa: E402  (save-file brief + prompt rendering)

API_URL = "https://api.mistral.ai/v1/chat/completions"
DEFAULT_MODEL = "mistral-large-latest"
DEFAULT_PROCESS = "v2game.exe"

EXTRACT_SYSTEM = (
    "You are a screen reader for Victoria II (Heart of Darkness). Read the "
    "screenshot and return ONLY a JSON object, no prose, no markdown fences: "
    '{"date": "YYYY.M.D", "treasury": number|null, "research_points": number|null, '
    '"suppression_points": number|null, "leadership_points": number|null, '
    '"diplomatic_points": number|null, "prestige": number|null, "infamy": number|null, '
    '"literacy": number|null, "great_power": true|false|null, "wars": ["..."], '
    '"open_panel": "name of open window or null", "notable": ["anything unusual: '
    'war banners, event popups, decision icons, rebellions"]} '
    "Use null for anything not visible or unreadable."
)


# ------------------------------------------------------------ model plumbing
def extract_json(text):
    """Pull the first balanced JSON object out of raw model output."""
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    if start == -1:
        raise ValueError("no JSON object in model output: " + text[:200])
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return json.loads(text[start:i + 1])
    raise ValueError("unbalanced JSON in model output: " + text[:200])


def encode_image(path):
    raw = Path(path).read_bytes()
    mime = "image/png" if str(path).lower().endswith(".png") else "image/jpeg"
    return base64.b64encode(raw).decode("ascii"), mime


def call_mistral(system, user_text, model, api_key, image_b64=None, mime="image/png"):
    content = [{"type": "text", "text": user_text}]
    if image_b64:
        content.append({"type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{image_b64}"}})
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ],
        "temperature": 0.0,
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return body["choices"][0]["message"]["content"]


def vision_extract(image_path, model, api_key):
    b64, mime = encode_image(image_path)
    user_text = ("Read this Victoria II screenshot and fill the JSON. "
                 "Include the top bar (date, money, points) and any open panel.")
    raw = call_mistral(EXTRACT_SYSTEM, user_text, model, api_key,
                       image_b64=b64, mime=mime)
    return extract_json(raw)


# ------------------------------------------------------------ screenshots
def capture_png(region=None):
    """Grab the screen (or a region dict) and return PNG bytes. Needs mss."""
    try:
        import mss  # lazy: optional dependency
        from mss.tools import to_png
    except ImportError:
        raise RuntimeError("screenshot capture needs: pip install mss")
    with mss.mss() as sct:
        monitor = region or sct.monitors[1]
        shot = sct.grab(monitor)
        return to_png(shot.rgb, shot.size)


def parse_region(text):
    x, y, w, h = (int(v) for v in text.split(","))
    return {"left": x, "top": y, "width": w, "height": h}


# ------------------------------------------------------------ memory mode
VALUE_TYPES = ("int", "float", "double", "string")


def encode_value(value, vtype):
    if vtype == "int":
        return struct.pack("<i", int(value))
    if vtype == "float":
        return struct.pack("<f", float(value))
    if vtype == "double":
        return struct.pack("<d", float(value))
    if vtype == "string":
        return str(value).encode("utf-8", "replace") + b"\x00"
    raise ValueError(f"unknown type {vtype}")


def decode_value(data, vtype):
    if vtype == "int" and len(data) >= 4:
        return struct.unpack("<i", data[:4])[0]
    if vtype == "float" and len(data) >= 4:
        return struct.unpack("<f", data[:4])[0]
    if vtype == "double" and len(data) >= 8:
        return struct.unpack("<d", data[:8])[0]
    return data


def scan_backend(backend, needle, candidates=None, chunk=1 << 20):
    """Return addresses whose bytes match needle. If candidates given, only
    re-check those (the 'narrow' step)."""
    hits = []
    if candidates:
        for addr in candidates:
            try:
                if backend.read(addr, len(needle)) == needle:
                    hits.append(addr)
            except Exception:
                pass
        return hits
    for base, size in backend.regions():
        addr = base
        end = base + size
        while addr < end:
            n = min(chunk, end - addr)
            try:
                data = backend.read(addr, n)
            except Exception:
                data = b""
            if data:
                start = 0
                while True:
                    i = data.find(needle, start)
                    if i == -1:
                        break
                    hits.append(addr + i)
                    start = i + 1
            addr += n
    return hits


class FakeBackend:
    """In-memory backend used by --selftest (and as the scanner's test double)."""

    def __init__(self):
        self.regions_list = []

    def add_region(self, base, data):
        self.regions_list.append((base, bytearray(data)))

    def regions(self):
        return [(b, len(d)) for b, d in self.regions_list]

    def read(self, addr, size):
        for b, d in self.regions_list:
            if b <= addr < b + len(d):
                return bytes(d[addr - b:addr - b + size])
        raise ValueError(f"unmapped address {addr:#x}")


class WinMemoryBackend:
    """Read another process's memory on Windows using only ctypes."""

    PROCESS_QUERY_INFORMATION = 0x0010
    PROCESS_VM_READ = 0x0400
    MEM_COMMIT = 0x1000
    READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}  # PAGE_* without guard/noaccess

    def __init__(self, process_name=DEFAULT_PROCESS):
        if not sys.platform.startswith("win"):
            raise RuntimeError("memory mode requires Windows (v2game.exe)")
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.wintypes = wintypes
        self.kernel32 = ctypes.windll.kernel32

        TH32CS_SNAPPROCESS = 0x2

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD),
                        ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", wintypes.LONG),
                        ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_char * 260)]

        snap = self.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == -1:
            raise RuntimeError("CreateToolhelp32Snapshot failed")
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        pid = None
        if self.kernel32.Process32First(snap, ctypes.byref(entry)):
            while True:
                if entry.szExeFile.decode("latin-1", "replace").lower() == process_name.lower():
                    pid = entry.th32ProcessID
                    break
                if not self.kernel32.Process32Next(snap, ctypes.byref(entry)):
                    break
        self.kernel32.CloseHandle(snap)
        if pid is None:
            raise RuntimeError(f"process {process_name} not found - is the game running?")
        self.pid = pid
        self.handle = self.kernel32.OpenProcess(
            self.PROCESS_QUERY_INFORMATION | self.PROCESS_VM_READ, False, pid)
        if not self.handle:
            raise RuntimeError(f"OpenProcess failed (need same-user/admin rights): pid {pid}")

        class MBI(ctypes.Structure):
            _fields_ = [("BaseAddress", ctypes.c_void_p),
                        ("AllocationBase", ctypes.c_void_p),
                        ("AllocationProtect", wintypes.DWORD),
                        ("RegionSize", ctypes.c_size_t),
                        ("State", wintypes.DWORD),
                        ("Protect", wintypes.DWORD),
                        ("Type", wintypes.DWORD)]
        self.MBI = MBI

    def regions(self):
        mbi = self.MBI()
        addr = 0
        max_addr = 0x00007FFFFFFFFFFF
        while addr < max_addr:
            size = self.kernel32.VirtualQueryEx(
                self.handle, self.ctypes.c_void_p(addr),
                self.ctypes.byref(mbi), self.ctypes.sizeof(mbi))
            if size == 0:
                break
            if mbi.State == self.MEM_COMMIT and mbi.Protect in self.READABLE:
                yield mbi.BaseAddress, mbi.RegionSize
            nxt = mbi.BaseAddress + mbi.RegionSize
            if nxt <= addr:
                break
            addr = nxt

    def read(self, addr, size):
        buf = (ctypes.c_char * size)()
        got = self.ctypes.c_size_t(0)
        ok = self.kernel32.ReadProcessMemory(
            self.handle, self.ctypes.c_void_p(addr), buf, size,
            self.ctypes.byref(got))
        if not ok:
            raise ValueError(f"ReadProcessMemory failed at {addr:#x}")
        return bytes(buf)[:got.value]

    def image_path(self):
        """Full path of the process executable (for profile identity)."""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, self.pid)
        if not h:
            raise RuntimeError("OpenProcess(limited) failed")
        try:
            buf = self.ctypes.create_unicode_buffer(1024)
            size = self.wintypes.DWORD(1024)
            if not self.kernel32.QueryFullProcessImageNameW(
                    h, 0, buf, self.ctypes.byref(size)):
                raise RuntimeError("QueryFullProcessImageNameW failed")
            return buf.value
        finally:
            self.kernel32.CloseHandle(h)

    def identity(self):
        """Identity of the game executable: path + size + mtime. Changes when
        the game is patched, which is exactly when saved addresses go stale."""
        exe = self.image_path()
        st = os.stat(exe)
        return {"exe": exe, "size": st.st_size, "mtime": st.st_mtime}


# ------------------------------------------------------- memory profiles
PROFILES_FILE = "vic2_profiles.json"


def load_profiles(path=PROFILES_FILE):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_profile(name, identity, tracked, path=PROFILES_FILE):
    profiles = load_profiles(path)
    profiles[name] = {"identity": identity, "tracked": tracked,
                      "saved": time.strftime("%Y-%m-%d %H:%M:%S")}
    Path(path).write_text(json.dumps(profiles, indent=2), encoding="utf-8")


def match_identity(saved, current):
    return saved == current


def load_state(path):
    p = Path(path)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"candidates": [], "tracked": {}, "type": "float"}


def save_state(path, state):
    Path(path).write_text(json.dumps(state, indent=2), encoding="utf-8")


def cmd_memory(args):
    state = load_state(args.state)
    if args.memcmd == "scan":
        backend = WinMemoryBackend(args.process)
        needle = encode_value(args.value, args.type)
        hits = scan_backend(backend, needle)
        state["candidates"] = hits
        state["type"] = args.type
        save_state(args.state, state)
        print(f"scanned {args.process}: {len(hits)} hit(s) for {args.value} ({args.type})")
        for a in hits[:20]:
            print(f"  {a:#x}")
        print(f"narrow with: memory narrow <new value> --state {args.state}")
    elif args.memcmd == "narrow":
        if not state["candidates"]:
            sys.exit("no candidates - run 'scan' first")
        backend = WinMemoryBackend(args.process)
        needle = encode_value(args.value, state.get("type", "float"))
        hits = scan_backend(backend, needle, candidates=state["candidates"])
        state["candidates"] = hits
        save_state(args.state, state)
        print(f"narrowed to {len(hits)} hit(s)")
        for a in hits[:20]:
            print(f"  {a:#x}")
    elif args.memcmd == "track":
        state["tracked"][args.label] = {"addr": int(args.addr, 0), "type": args.type}
        save_state(args.state, state)
        print(f"tracking {args.label} at {int(args.addr, 0):#x} ({args.type})")
    elif args.memcmd == "read":
        backend = WinMemoryBackend(args.process)
        if not state["tracked"]:
            sys.exit("nothing tracked - run 'track <label> <addr> --type ...' first")
        size = 8 if state.get("type") == "double" else 4
        for label, t in state["tracked"].items():
            n = 8 if t["type"] == "double" else 4
            try:
                raw = backend.read(t["addr"], n)
                print(f"{label}: {decode_value(raw, t['type'])}  (raw {raw.hex()} @ {t['addr']:#x})")
            except Exception as e:
                print(f"{label}: read failed at {t['addr']:#x}: {e}")
        _ = size
    elif args.memcmd == "regions":
        backend = WinMemoryBackend(args.process)
        total = 0
        count = 0
        for base, size in backend.regions():
            total += size
            count += 1
        print(f"{count} readable committed regions, {total / (1 << 20):.0f} MiB total")
    elif args.memcmd == "profile-save":
        backend = WinMemoryBackend(args.process)
        save_profile(args.name, backend.identity(), state.get("tracked", {}),
                     args.profiles)
        print(f"profile '{args.name}' saved ({len(state.get('tracked', {}))} tracked) "
              f"for {backend.image_path()}")
    elif args.memcmd == "profile-load":
        profiles = load_profiles(args.profiles)
        if args.name not in profiles:
            sys.exit(f"no profile '{args.name}' in {args.profiles} - "
                     f"known: {sorted(profiles) or 'none'}")
        backend = WinMemoryBackend(args.process)
        current = backend.identity()
        saved = profiles[args.name]["identity"]
        if not match_identity(saved, current):
            print("WARNING: game executable changed since this profile was saved "
                  "(patch?) - addresses may be stale; verifying by reading:",
                  file=sys.stderr)
        state["tracked"] = profiles[args.name]["tracked"]
        save_state(args.state, state)
        for label, t in state["tracked"].items():
            n = 8 if t["type"] == "double" else 4
            try:
                raw = backend.read(t["addr"], n)
                print(f"{label}: {decode_value(raw, t['type'])} @ {t['addr']:#x}")
            except Exception as e:
                print(f"{label}: read failed @ {t['addr']:#x}: {e}")
    elif args.memcmd == "profiles":
        for name, p in load_profiles(args.profiles).items():
            print(f"{name}: saved {p.get('saved')}, {len(p.get('tracked', {}))} tracked, "
                  f"exe={p.get('identity', {}).get('exe')}")


# ------------------------------------------------------------ rendering
def render_obs(obs, source):
    when = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [f"## Live observation ({source}, {when})"]
    for k, v in obs.items():
        if v is None:
            continue
        lines.append(f"- {k}: {v if not isinstance(v, list) else ', '.join(map(str, v))}")
    return "\n".join(lines) + "\n"


def combine_with_save(save_path, obs_md, ask, examples=None, model_note=None):
    top = vic2_advisor.parse_save(vic2_advisor.read_save(Path(save_path)))
    data = vic2_advisor.extract(top)
    brief = vic2_advisor.render_brief(data, vic2_advisor.DEFAULT_MOD) + "\n" + obs_md
    if model_note:
        brief += f"\n(observed live via {model_note})\n"
    return vic2_advisor.render_prompt(brief, ask or vic2_advisor.DEFAULT_ASK, examples)


def emit(text, args):
    if args.out:
        p = Path(args.out)
        if args.append and p.exists():
            p.write_text(p.read_text(encoding="utf-8") + text, encoding="utf-8")
        else:
            p.write_text(text, encoding="utf-8")
        print(f"wrote {args.out}", file=sys.stderr)
    else:
        sys.stdout.write(text)


def one_shot(args):
    """Capture (or load) a screenshot, extract JSON, render output."""
    if args.image:
        shot_path = Path(args.image)
    else:
        png = capture_png(parse_region(args.region) if args.region else None)
        shot_path = Path(args.shot) if args.shot else Path("vic2_shot.png")
        shot_path.write_bytes(png)
        print(f"captured {shot_path} ({len(png)} bytes)", file=sys.stderr)
    if args.shot and not args.ask and args.format == "brief" and not args.image:
        return  # capture-only mode
    api_key = os.environ.get("MISTRAL_API_KEY")
    if not api_key:
        sys.exit("set MISTRAL_API_KEY to call the vision model "
                 "(or use --shot for capture-only)")
    obs = vision_extract(shot_path, args.model, api_key)
    obs_md = render_obs(obs, f"screenshot via {args.model}")
    examples = []
    if args.log and args.examples:
        examples = vic2_advisor.retrieve_examples(args.log, obs_md, "", args.examples)
    if args.format == "json":
        emit(json.dumps(obs, indent=2) + "\n", args)
    elif args.format == "prompt" and args.save:
        prompt = combine_with_save(args.save, obs_md, args.ask, examples)
        if args.log:
            vic2_advisor.append_session(args.log, {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "source": "screenshot",
                "obs": obs, "question": args.ask or vic2_advisor.DEFAULT_ASK,
                "answer": None})
        emit(prompt, args)
    elif args.format == "prompt":
        prompt = vic2_advisor.render_prompt(obs_md, args.ask or vic2_advisor.DEFAULT_ASK,
                                            examples)
        if args.log:
            vic2_advisor.append_session(args.log, {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "source": "screenshot",
                "obs": obs, "question": args.ask or vic2_advisor.DEFAULT_ASK,
                "answer": None})
        emit(prompt, args)
    else:
        emit(obs_md, args)


# ------------------------------------------------------------ selftest
def make_png(width, height, rgb=(200, 30, 30)):
    """Minimal valid PNG writer (stdlib only) for tests."""
    import zlib

    def chunk(typ, data):
        return (struct.pack(">I", len(data)) + typ + data
                + struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))

    ihdr = chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    row = b"\x00" + bytes(rgb) * width
    idat = chunk(b"IDAT", zlib.compress(row * height))
    return b"\x89PNG\r\n\x1a\n" + ihdr + idat + chunk(b"IEND", b"")


def selftest():
    # 1. memory scanner against a fake backend
    backend = FakeBackend()
    region = bytearray(4096)
    struct.pack_into("<f", region, 0x100, 812.3)
    struct.pack_into("<i", region, 0x200, 1890)
    region[0x300:0x304] = b"EST\x00"
    backend.add_region(0x10000000, region)
    hits = scan_backend(backend, encode_value(812.3, "float"))
    assert hits == [0x10000000 + 0x100], hits
    hits = scan_backend(backend, encode_value(1890, "int"))
    assert hits == [0x10000000 + 0x200], hits
    hits = scan_backend(backend, encode_value("EST", "string"))
    assert hits == [0x10000000 + 0x300], hits
    # narrow: value changed, only the candidate matching the new value survives
    struct.pack_into("<f", backend.regions_list[0][1], 0x100, 790.1)
    hits = scan_backend(backend, encode_value(812.3, "float"), candidates=[0x10000000 + 0x100])
    assert hits == []
    hits = scan_backend(backend, encode_value(790.1, "float"), candidates=[0x10000000 + 0x100])
    assert hits == [0x10000000 + 0x100]
    assert decode_value(backend.read(0x10000000 + 0x200, 4), "int") == 1890

    # 2. JSON extraction from messy model output
    obs = extract_json('```json\n{"date": "1890.5.12", "treasury": 15234.5, "wars": ["The Baltic War"]}\n```')
    assert obs["treasury"] == 15234.5 and obs["wars"] == ["The Baltic War"]
    obs = extract_json('Here you go: {"date": "1890.5.12", "note": "brace } inside string"} trailing')
    assert obs["note"] == "brace } inside string"

    # 3. image encoding round-trip on a generated PNG
    png = make_png(8, 8)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / "vic2_observer_test.png"
    tmp.write_bytes(png)
    b64, mime = encode_image(tmp)
    assert mime == "image/png"
    assert base64.b64decode(b64) == png
    tmp.unlink()

    # 4. observation rendering + combination with the save brief
    obs_md = render_obs({"date": "1890.5.12", "treasury": 15234.5, "wars": ["The Baltic War"],
                         "open_panel": None}, "screenshot via test")
    assert "treasury: 15234.5" in obs_md and "open_panel" not in obs_md
    top = vic2_advisor.parse_save(vic2_advisor.FIXTURE)
    data = vic2_advisor.extract(top)
    brief = vic2_advisor.render_brief(data, vic2_advisor.DEFAULT_MOD) + "\n" + obs_md
    prompt = vic2_advisor.render_prompt(brief, "What next?")
    assert "Playing as: **EST**" in prompt and "treasury: 15234.5" in prompt
    assert "What next?" in prompt

    # 5. Windows backend refuses to run off-Windows with a clear error
    if not sys.platform.startswith("win"):
        try:
            WinMemoryBackend()
            raise AssertionError("should have raised")
        except RuntimeError as e:
            assert "Windows" in str(e)

    # 6. memory profiles: save/load round-trip and exe-change detection
    prof = Path(os.environ.get("TMPDIR", "/tmp")) / "vic2_profiles_test.json"
    ident = {"exe": "C:/Games/Victoria 2/v2game.exe", "size": 12345, "mtime": 999.0}
    save_profile("hod-3.04", ident, {"treasury": {"addr": 0x1A2B3C4, "type": "float"}},
                 path=prof)
    loaded = load_profiles(prof)
    assert "hod-3.04" in loaded
    assert match_identity(loaded["hod-3.04"]["identity"], dict(ident))
    patched = dict(ident, size=12346)
    assert not match_identity(loaded["hod-3.04"]["identity"], patched)
    assert loaded["hod-3.04"]["tracked"]["treasury"]["addr"] == 0x1A2B3C4
    prof.unlink()

    print("selftest OK")


# ------------------------------------------------------------ main
def add_common(p):
    p.add_argument("--model", default=DEFAULT_MODEL,
                   help="Mistral API model for vision extraction (default: %(default)s)")
    p.add_argument("--ask", help="question appended when --format prompt")
    p.add_argument("--format", choices=["brief", "json", "prompt"], default="brief")
    p.add_argument("--out", help="write output to file instead of stdout")
    p.add_argument("--append", action="store_true", help="append to --out if it exists")
    p.add_argument("--save", help="merge with this .v2 save brief (prompt format)")
    p.add_argument("--log", help="play log (JSONL) shared with vic2_advisor.py")
    p.add_argument("--examples", type=int, default=0,
                   help="few-shot N similar past sessions into the prompt")
    p.add_argument("--answer", help="attach this text as the answer to the latest "
                                    "unanswered entry in --log")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_shot = sub.add_parser("screenshot", help="capture screen -> vision model -> JSON")
    add_common(p_shot)
    p_shot.add_argument("--region", help="left,top,width,height to crop")
    p_shot.add_argument("--shot", help="save the captured PNG here")
    p_shot.add_argument("--image", help="analyze an existing image file instead of capturing")
    p_shot.set_defaults(func=lambda a: one_shot(a))

    p_loop = sub.add_parser("loop", help="capture+extract every N seconds (Ctrl-C to stop)")
    add_common(p_loop)
    p_loop.add_argument("--every", type=float, default=10.0)
    p_loop.add_argument("--shot-dir", help="also save each PNG here")
    p_loop.add_argument("--hotkey", help="e.g. <f8>: trigger one capture on keypress (needs pynput)")
    p_loop.set_defaults(func=None)

    p_mem = sub.add_parser("memory", help="read v2game.exe memory (Windows only)")
    msub = p_mem.add_subparsers(dest="memcmd", required=True)
    p_scan = msub.add_parser("scan", help="find all addresses holding VALUE")
    p_scan.add_argument("value")
    p_scan.add_argument("--type", choices=VALUE_TYPES, default="float")
    p_scan.add_argument("--process", default=DEFAULT_PROCESS)
    p_scan.add_argument("--state", default="vic2_mem.json")
    p_narrow = msub.add_parser("narrow", help="re-check saved candidates against a new VALUE")
    p_narrow.add_argument("value")
    p_narrow.add_argument("--process", default=DEFAULT_PROCESS)
    p_narrow.add_argument("--state", default="vic2_mem.json")
    p_track = msub.add_parser("track", help="remember an address under a label")
    p_track.add_argument("label")
    p_track.add_argument("addr")
    p_track.add_argument("--type", choices=VALUE_TYPES, default="float")
    p_track.add_argument("--state", default="vic2_mem.json")
    p_read = msub.add_parser("read", help="re-read all tracked addresses (live values)")
    p_read.add_argument("--process", default=DEFAULT_PROCESS)
    p_read.add_argument("--state", default="vic2_mem.json")
    p_regions = msub.add_parser("regions", help="list readable memory regions")
    p_regions.add_argument("--process", default=DEFAULT_PROCESS)
    p_psave = msub.add_parser("profile-save", help="save tracked addresses keyed to the game exe version")
    p_psave.add_argument("name")
    p_psave.add_argument("--process", default=DEFAULT_PROCESS)
    p_psave.add_argument("--state", default="vic2_mem.json")
    p_psave.add_argument("--profiles", default=PROFILES_FILE)
    p_pload = msub.add_parser("profile-load", help="load a profile (warns if the exe changed) and verify reads")
    p_pload.add_argument("name")
    p_pload.add_argument("--process", default=DEFAULT_PROCESS)
    p_pload.add_argument("--state", default="vic2_mem.json")
    p_pload.add_argument("--profiles", default=PROFILES_FILE)
    p_plist = msub.add_parser("profiles", help="list saved profiles")
    p_plist.add_argument("--profiles", default=PROFILES_FILE)
    p_mem.set_defaults(func=lambda a: cmd_memory(a))

    sub.add_parser("selftest", help="run built-in tests (no display/API needed)")

    args = ap.parse_args()
    if args.cmd == "selftest":
        selftest()
        return 0
    if getattr(args, "answer", None):
        ok = vic2_advisor.record_answer(args.log or "vic2_sessions.jsonl", args.answer)
        print("answer recorded" if ok else "no unanswered entry in log", file=sys.stderr)
        return 0 if ok else 1
    if args.cmd == "loop":
        if args.hotkey:
            try:
                from pynput import keyboard
            except ImportError:
                sys.exit("--hotkey needs: pip install pynput")
            def trigger():
                one_shot(args)
            print(f"hotkey {args.hotkey} armed; also looping every {args.every}s "
                  "(Ctrl-C to stop)", file=sys.stderr)
            with keyboard.GlobalHotKeys({args.hotkey: trigger}) as h:
                while True:
                    time.sleep(args.every)
                    try:
                        one_shot(args)
                    except Exception as e:
                        print(f"loop error: {e}", file=sys.stderr)
                    h  # keep listener alive
        else:
            print(f"looping every {args.every}s (Ctrl-C to stop)", file=sys.stderr)
            while True:
                try:
                    one_shot(args)
                except Exception as e:
                    print(f"loop error: {e}", file=sys.stderr)
                time.sleep(args.every)
        return 0
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
