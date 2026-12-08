#!/usr/bin/env python3
"""ATVLoader v1.1 — sideload apps to Apple TV from Windows"""

import asyncio
import builtins
import logging
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import customtkinter as ctk
from tkinter import filedialog, messagebox

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("ATVLoader")

# -- admin check --
def is_admin():
    """Check if running with admin privileges (Windows)."""
    if platform.system() != "Windows":
        return os.geteuid() == 0 if hasattr(os, 'geteuid') else True
    try:
        import ctypes
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False

# -- async helpers --
_bg_loop = None
_bg_thread = None

def _ensure_bg_loop():
    global _bg_loop, _bg_thread
    if _bg_loop is not None and _bg_loop.is_running():
        return
    _bg_loop = asyncio.new_event_loop()
    _bg_thread = threading.Thread(target=_bg_loop.run_forever, daemon=True)
    _bg_thread.start()

def run_async(coro, timeout=300):
    _ensure_bg_loop()
    return asyncio.run_coroutine_threadsafe(coro, _bg_loop).result(timeout=timeout)

# -- data models --
@dataclass
class AppleTVDevice:
    name: str
    address: str
    port: int
    identifier: str = ""
    paired: bool = False

    def display(self):
        s = "✓ Paired" if self.paired else "○ Not Paired"
        return f"{self.name}  ({self.address})  [{s}]"

@dataclass
class AppState:
    ipa_path: Optional[str] = None
    signed_ipa_path: Optional[str] = None
    zsign_path: Optional[str] = None
    output_dir: str = ""
    selected_device: Optional[AppleTVDevice] = None
    discovered_devices: list = field(default_factory=list)
    service_provider: Optional[object] = None
    tunnel_proc: Optional[subprocess.Popen] = None
    rsd_address: Optional[str] = None
    rsd_port: Optional[int] = None

    def __post_init__(self):
        self.output_dir = str(Path.home() / "ATVLoader")
        os.makedirs(self.output_dir, exist_ok=True)

# -- paths --
def get_app_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

def find_zsign():
    app_dir = get_app_dir()
    for c in [os.path.join(app_dir, "zsign.exe"), os.path.join(app_dir, "zsign"),
              os.path.join(app_dir, "bin", "zsign.exe"), os.path.join(os.getcwd(), "zsign.exe"),
              shutil.which("zsign")]:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    return None

def get_python():
    """Find python. When running as .exe, use system python."""
    if not getattr(sys, 'frozen', False):
        return sys.executable
    for c in [shutil.which("python"), shutil.which("python3")]:
        if c and os.path.isfile(c):
            return c
    return "python"

# -- signing (zsign) --
def sign_ipa(ipa_path, p12_path, p12_password, provision_path, output_path, zsign_path,
             bundle_id=None, progress_callback=None):
    for label, path in [("zsign", zsign_path), ("IPA", ipa_path), ("Certificate", p12_path), ("Profile", provision_path)]:
        if not os.path.isfile(path):
            return False, f"{label} not found: {path}"
    cmd = [zsign_path, "-k", p12_path, "-p", p12_password, "-m", provision_path, "-z", "9", "-o", output_path]
    if bundle_id: cmd.extend(["-b", bundle_id])
    cmd.append(ipa_path)
    if progress_callback: progress_callback("Signing IPA with zsign...")
    try:
        kwargs = {"capture_output": True, "text": True, "timeout": 300}
        if platform.system() == "Windows": kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        result = subprocess.run(cmd, **kwargs)
        if result.returncode == 0 and os.path.isfile(output_path):
            return True, f"Signed ({os.path.getsize(output_path)/1048576:.1f} MB)"
        return False, f"zsign failed: {result.stderr.strip() or result.stdout.strip()}"
    except Exception as e:
        return False, f"zsign error: {e}"

# -- discovery (bonjour/zeroconf) --
def discover_apple_tvs(timeout=8.0, progress_callback=None):
    devices = []
    if progress_callback: progress_callback("Scanning network for Apple TVs...")
    try:
        from zeroconf import Zeroconf, ServiceBrowser
        import socket
        found = []
        class L:
            def add_service(self, zc, stype, name):
                try:
                    info = zc.get_service_info(stype, name)
                    if info: found.append(info)
                except Exception: pass
            def remove_service(self, *a): pass
            def update_service(self, *a): pass

        for stype in ["_remotepairing-manual-pairing._tcp.local.", "_remotepairing._tcp.local."]:
            zc = Zeroconf()
            ServiceBrowser(zc, stype, L())
            time.sleep(timeout)
            zc.close()
            if found: break

        seen = set()
        for info in found:
            addr = info.parsed_addresses()[0] if info.parsed_addresses() else "unknown"
            name = info.name.split("._")[0]
            ident = info.properties.get(b'identifier', b'').decode() if info.properties else ""
            key = f"{addr}:{info.port}"
            if key in seen: continue
            seen.add(key)
            devices.append(AppleTVDevice(name=name, address=addr, port=info.port, identifier=ident))
            log.info(f"Found: {name} at {addr}:{info.port}")
    except Exception as e:
        log.error(f"Discovery failed: {e}")
        if progress_callback: progress_callback(f"Discovery error: {e}")
    if progress_callback: progress_callback(f"Found {len(devices)} device(s)")
    return devices

# -- pairing records --
# Returned by start_tunnel when the stored pairing record is too old to work
# over Bonjour (created before pymobiledevice3 started recording altIRK).
STALE_PAIRING = "stale-pairing-record"

def _pairing_records_dir():
    """Folder where pymobiledevice3 keeps its remote pairing records."""
    return Path.home() / ".pymobiledevice3"

def clear_stale_pair_records(identifier=None):
    """Delete remote pairing records that predate altIRK support.

    Those records cannot be matched over Bonjour, so `start-tunnel` fails with
    "Device is not connected". Only records missing the ``peer_alt_irk`` key are
    removed, so valid pairings (ours or other devices') are preserved.
    """
    base = _pairing_records_dir()
    if not base.is_dir():
        return 0
    pattern = f"remote_{identifier}.plist" if identifier else "remote_*.plist"
    removed = 0
    for record in base.glob(pattern):
        try:
            data = plistlib.loads(record.read_bytes())
        except Exception as e:
            log.warning(f"Could not read pairing record {record.name}: {e}")
            continue
        if data.get("peer_alt_irk"):
            continue
        try:
            record.unlink()
            removed += 1
            log.info(f"Removed outdated pairing record: {record.name}")
        except Exception as e:
            log.warning(f"Could not remove pairing record {record.name}: {e}")
    return removed

# -- pairing --
async def _pair_device(ip, port, identifier, pin_callback=None, progress_callback=None):
    from pymobiledevice3.remote.tunnel_service import create_core_device_service_using_remotepairing_manual_pairing
    from pymobiledevice3.exceptions import RemotePairingCompletedError

    # rescan to get current port (apple tv changes it)
    if progress_callback: progress_callback("Getting fresh connection...")
    try:
        fresh = discover_apple_tvs(timeout=5.0)
        for d in fresh:
            if d.address == ip:
                port = d.port
                identifier = d.identifier or identifier
                if progress_callback: progress_callback(f"Fresh port: {ip}:{port}")
                break
    except: pass

    # intercept pymobiledevice3's input() call so we can show a GUI dialog
    original_input = builtins.input
    def gui_input(prompt=""):
        log.info(f"pymobiledevice3 asks: {prompt}")
        if pin_callback:
            pin = pin_callback()
            if pin: return pin
            raise Exception("Pairing cancelled")
        return original_input(prompt)
    builtins.input = gui_input

    try:
        if progress_callback:
            progress_callback(f"Connecting to {ip}:{port}...")
            progress_callback("Apple TV will show a PIN — enter it when prompted")

        try:
            await create_core_device_service_using_remotepairing_manual_pairing(
                identifier, ip, port, autopair=True
            )
            if progress_callback: progress_callback("Paired successfully!")
            return True, "Paired!"
        except RemotePairingCompletedError:
            if progress_callback: progress_callback("Already paired!")
            return True, "Already paired!"
    except Exception as e:
        log.error(f"Pairing failed: {e}", exc_info=True)
        return False, f"Pairing failed: {e}"
    finally:
        builtins.input = original_input

def pair_device(device, pin_callback=None, progress_callback=None):
    try:
        # drop records created before altIRK support so pairing works over Bonjour
        removed = clear_stale_pair_records()
        if removed and progress_callback:
            progress_callback(f"Removed {removed} outdated pairing record(s)")
        return run_async(_pair_device(device.address, device.port, device.identifier,
                                      pin_callback=pin_callback, progress_callback=progress_callback), timeout=120)
    except Exception as e:
        return False, f"Pairing error: {e}"

# -- tunnel (pymobiledevice3 cli) --
def _kill_stale_tunnels():
    """Kill any leftover pymobiledevice3 tunnel processes."""
    try:
        if platform.system() == "Windows":
            # find and kill any pymobiledevice3 processes holding tunnels
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq python.exe", "/FO", "CSV"],
                capture_output=True, text=True, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            # also try killing via wmic for pymobiledevice3 specifically
            subprocess.run(
                ["taskkill", "/F", "/FI", "WINDOWTITLE eq pymobiledevice3*"],
                capture_output=True, text=True, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            subprocess.run(["pkill", "-f", "pymobiledevice3.*start-tunnel"],
                           capture_output=True, timeout=10)
    except Exception:
        pass

def _start_tunnel_once(udid=None, progress_callback=None):
    """Single tunnel attempt. Returns (ok, msg, process, address, port)."""
    python = get_python()
    cmd = [python, "-m", "pymobiledevice3", "remote", "start-tunnel", "-t", "wifi", "--script-mode"]

    # skip device prompt if we know the udid
    if udid:
        cmd.extend(["--udid", udid])

    if progress_callback:
        progress_callback("Starting tunnel...")

    try:
        # force utf-8 to avoid encoding crashes on windows
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
        )

        rsd_address = None
        rsd_port = None
        start_time = time.time()

        while time.time() - start_time < 60:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
                continue

            # strip ansi color codes
            clean = re.sub(r'\x1b\[[0-9;]*m', '', line).strip()
            if not clean:
                continue

            log.info(f"[tunnel] {clean}")
            if progress_callback:
                progress_callback(f"[tunnel] {clean}")

            # parse address/port from output
            if "RSD Address:" in clean:
                rsd_address = clean.split("RSD Address:")[1].strip()
            elif "RSD Port:" in clean:
                try:
                    rsd_port = int(clean.split("RSD Port:")[1].strip())
                except ValueError:
                    pass
            elif "predates altirk" in clean.lower():
                if progress_callback:
                    progress_callback("Outdated pairing record (no altIRK) detected")
                try: proc.terminate()
                except Exception: pass
                return False, STALE_PAIRING, None, None, None
            elif "QUIC protocol error" in clean or "quic" in clean.lower():
                if progress_callback:
                    progress_callback("QUIC protocol error — will retry...")
                try: proc.terminate()
                except: pass
                return False, "QUIC protocol error", None, None, None
            elif "ERROR" in clean or "error" in clean.lower() or "Traceback" in clean:
                continue
            elif "tunnel created" in clean.lower():
                # address comes on the next line
                continue
            else:
                # script mode: "ADDRESS PORT"
                parts = clean.split()
                if len(parts) == 2:
                    try:
                        rsd_port = int(parts[1])
                        rsd_address = parts[0]
                    except ValueError:
                        pass

            if rsd_address and rsd_port:
                if progress_callback:
                    progress_callback(f"Tunnel ready: [{rsd_address}]:{rsd_port}")
                return True, f"Tunnel active", proc, rsd_address, rsd_port

        if proc.poll() is not None:
            remaining = proc.stdout.read()
            return False, f"Tunnel exited: {remaining[:200]}", None, None, None
        else:
            proc.terminate()
            return False, "Tunnel timed out (60s) — make sure you run as admin and Apple TV is paired", None, None, None

    except Exception as e:
        return False, f"Tunnel error: {e}", None, None, None

def start_tunnel(udid=None, max_retries=3, progress_callback=None):
    """Start tunnel with auto-retry. Kills stale processes and retries on failure."""
    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            if progress_callback:
                progress_callback(f"Retry {attempt}/{max_retries} — killing stale processes and waiting...")
            _kill_stale_tunnels()
            time.sleep(3)

        if progress_callback:
            if attempt == 1:
                progress_callback("Starting tunnel...")
            else:
                progress_callback(f"Attempt {attempt}/{max_retries}...")

        ok, msg, proc, addr, port = _start_tunnel_once(udid=udid, progress_callback=progress_callback)
        if ok:
            return ok, msg, proc, addr, port

        if progress_callback:
            progress_callback(f"Attempt {attempt} failed: {msg}")

        # don't retry on errors that a retry cannot fix
        if msg == STALE_PAIRING or "not found" in msg.lower() or "not installed" in msg.lower():
            return ok, msg, proc, addr, port

    return False, f"Tunnel failed after {max_retries} attempts. Re-pair your Apple TV and try again.", None, None, None

# -- install --
def install_ipa(ipa_path, rsd_address, rsd_port, progress_callback=None):
    if not os.path.isfile(ipa_path):
        return False, f"IPA not found: {ipa_path}"

    python = get_python()
    cmd = [python, "-m", "pymobiledevice3", "apps", "install", ipa_path, "--rsd", rsd_address, str(rsd_port)]

    if progress_callback:
        progress_callback("Installing IPA to Apple TV...")

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

        # read output for progress
        while True:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
                continue

            line = line.strip()
            if not line:
                continue

            log.info(f"[install] {line}")

            # progress
            if "Complete" in line:
                if progress_callback:
                    progress_callback(line.split("INFO")[-1].strip() if "INFO" in line else line)
            elif "Installation succeed" in line:
                if progress_callback:
                    progress_callback("Installation complete!")
                return True, "App installed!"
            elif "ERROR" in line:
                if progress_callback:
                    progress_callback(f"Error: {line}")

        if proc.returncode == 0:
            return True, "App installed!"
        else:
            remaining = proc.stdout.read()
            return False, f"Install failed (exit {proc.returncode}): {remaining}"

    except Exception as e:
        log.error(f"Install failed: {e}", exc_info=True)
        return False, f"Install failed: {e}"

# -- gui --
C = {
    "bg": "#0a0a0f", "card": "#12121a", "card_h": "#1a1a25", "input": "#1e1e2a",
    "border": "#2a2a3a", "text": "#e0e0e8", "dim": "#7a7a8a", "muted": "#4a4a5a",
    "accent": "#6c5ce7", "accent_h": "#7c6cf7", "ok": "#00d68f", "warn": "#f0a500", "err": "#ff4757",
}

class PinDialog(ctk.CTkToplevel):
    def __init__(self, parent):
        super().__init__(parent)
        self.title("Enter Apple TV PIN")
        self.geometry("400x220")
        self.configure(fg_color=C["bg"])
        self.resizable(False, False)
        self.grab_set()
        self.pin_value = None
        ctk.CTkLabel(self, text="Enter the PIN shown on your Apple TV",
                     font=("Segoe UI", 14, "bold"), text_color=C["text"]).pack(pady=(24, 4))
        ctk.CTkLabel(self, text="Check your TV screen for a 6-digit code",
                     font=("Segoe UI", 11), text_color=C["dim"]).pack(pady=(0, 16))
        self.entry = ctk.CTkEntry(self, font=("JetBrains Mono", 28), fg_color=C["input"],
                                  border_color=C["accent"], text_color=C["text"],
                                  height=50, width=200, justify="center", placeholder_text="000000")
        self.entry.pack(pady=(0, 16))
        self.entry.focus()
        self.entry.bind("<Return>", lambda e: self._ok())
        ctk.CTkButton(self, text="Pair", height=40, width=200, font=("Segoe UI", 14, "bold"),
                      fg_color=C["accent"], hover_color=C["accent_h"], text_color="white",
                      command=self._ok).pack()
        self.update_idletasks()
        x = parent.winfo_x() + (parent.winfo_width() - 400) // 2
        y = parent.winfo_y() + (parent.winfo_height() - 220) // 2
        self.geometry(f"+{x}+{y}")

    def _ok(self):
        self.pin_value = self.entry.get().strip()
        self.destroy()

    def get_pin(self):
        self.wait_window()
        return self.pin_value

class LogPanel(ctk.CTkFrame):
    def __init__(self, parent, **kw):
        super().__init__(parent, fg_color=C["card"], corner_radius=12, **kw)
        ctk.CTkLabel(self, text="LOG", font=("JetBrains Mono", 11, "bold"),
                     text_color=C["dim"], anchor="w").pack(padx=16, pady=(12, 4), fill="x")
        self.tb = ctk.CTkTextbox(self, font=("JetBrains Mono", 11), fg_color=C["bg"],
                                 text_color=C["dim"], corner_radius=8, height=140, wrap="word", state="disabled")
        self.tb.pack(padx=12, pady=(0, 12), fill="both", expand=True)

    def append(self, text, level="info"):
        self.tb.configure(state="normal")
        p = {"info": "›", "success": "✓", "warning": "⚠", "error": "✗"}.get(level, "›")
        self.tb.insert("end", f"  {time.strftime('%H:%M:%S')}  {p}  {text}\n")
        self.tb.see("end")
        self.tb.configure(state="disabled")

class FilePicker(ctk.CTkFrame):
    def __init__(self, parent, label, ftypes, on_select=None, **kw):
        super().__init__(parent, fg_color="transparent", **kw)
        self.ftypes, self.on_select, self.filepath = ftypes, on_select, None
        ctk.CTkLabel(self, text=label, font=("Segoe UI", 12, "bold"),
                     text_color=C["text"], anchor="w", width=140).pack(side="left", padx=(0, 8))
        self.pv = ctk.StringVar(value="No file selected")
        self.pl = ctk.CTkLabel(self, textvariable=self.pv, font=("JetBrains Mono", 11),
                               text_color=C["dim"], anchor="w")
        self.pl.pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(self, text="Browse", width=80, height=32, font=("Segoe UI", 12),
                      fg_color=C["input"], hover_color=C["card_h"], border_width=1,
                      border_color=C["border"], text_color=C["text"], command=self._browse).pack(side="right")

    def _browse(self):
        p = filedialog.askopenfilename(filetypes=self.ftypes)
        if p:
            self.filepath = p; self.pv.set(Path(p).name)
            self.pl.configure(text_color=C["text"])
            if self.on_select: self.on_select(p)

    def get_path(self): return self.filepath

class StepCard(ctk.CTkFrame):
    def __init__(self, parent, num, title, **kw):
        super().__init__(parent, fg_color=C["card"], corner_radius=12, border_width=1, border_color=C["border"], **kw)
        h = ctk.CTkFrame(self, fg_color="transparent"); h.pack(fill="x", padx=16, pady=(16, 8))
        self.badge = ctk.CTkLabel(h, text=str(num), width=28, height=28, font=("Segoe UI", 12, "bold"),
                                  fg_color=C["accent"], corner_radius=14, text_color="white")
        self.badge.pack(side="left", padx=(0, 12))
        ctk.CTkLabel(h, text=title, font=("Segoe UI", 15, "bold"), text_color=C["text"],
                     anchor="w").pack(side="left", fill="x", expand=True)
        self.status = ctk.CTkLabel(h, text="", font=("Segoe UI", 11), text_color=C["dim"])
        self.status.pack(side="right")
        self.content = ctk.CTkFrame(self, fg_color="transparent")
        self.content.pack(fill="x", padx=16, pady=(0, 16))

    def set_status(self, t, c=None): self.status.configure(text=t, text_color=c or C["dim"])
    def mark_ok(self): self.badge.configure(fg_color=C["ok"], text="✓"); self.configure(border_color=C["ok"])
    def mark_err(self): self.badge.configure(fg_color=C["err"]); self.configure(border_color=C["err"])
    def reset(self): self.badge.configure(fg_color=C["accent"]); self.configure(border_color=C["border"]); self.set_status("")

# -- main app --
class ATVLoaderApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.app_state = AppState()
        self.app_state.zsign_path = find_zsign()
        self.title("ATVLoader")
        self.geometry("780x900")
        self.minsize(680, 700)
        self.configure(fg_color=C["bg"])
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")
        _ensure_bg_loop()
        self._build()
        self._check()

    def _build(self):
        hdr = ctk.CTkFrame(self, fg_color="transparent", height=64)
        hdr.pack(fill="x", padx=24, pady=(20, 4))
        ctk.CTkLabel(hdr, text="ATVLoader", font=("Segoe UI", 28, "bold"), text_color=C["text"]).pack(side="left")
        ctk.CTkLabel(hdr, text="  Windows → Apple TV  •  No Xcode  •  No BS",
                     font=("Segoe UI", 12), text_color=C["dim"]).pack(side="left", padx=(8,0), pady=(8,0))
        ctk.CTkLabel(hdr, text="v1.1", font=("JetBrains Mono", 11), text_color=C["muted"]).pack(side="right")

        self.scroll = ctk.CTkScrollableFrame(self, fg_color="transparent",
                                             scrollbar_button_color=C["border"], scrollbar_button_hover_color=C["dim"])
        self.scroll.pack(fill="both", expand=True, padx=24, pady=(8, 8))
        self._s1(); self._s2(); self._s3(); self._s4()
        self.logp = LogPanel(self, height=160)
        self.logp.pack(fill="x", padx=24, pady=(4, 16))

    # step 1 — ipa
    def _s1(self):
        self.step1 = StepCard(self.scroll, 1, "Select IPA"); self.step1.pack(fill="x", pady=(0,8))
        self.ipa_fp = FilePicker(self.step1.content, "IPA File", [("IPA", "*.ipa"), ("All", "*.*")], on_select=self._ipa_sel)
        self.ipa_fp.pack(fill="x", pady=(4,0))

    def _ipa_sel(self, p):
        self.app_state.ipa_path = p
        mb = os.path.getsize(p)/1048576
        self.step1.set_status(f"{mb:.1f} MB"); self.step1.mark_ok()
        self.logp.append(f"IPA: {Path(p).name} ({mb:.1f} MB)")
        try:
            import plistlib
            with zipfile.ZipFile(p) as zf:
                for n in zf.namelist():
                    if n.endswith("Info.plist") and n.count("/")==2:
                        info = plistlib.load(zf.open(n))
                        bid = info.get("CFBundleIdentifier","?")
                        bn = info.get("CFBundleDisplayName", info.get("CFBundleName","?"))
                        self.step1.set_status(f"{bn} ({bid})", C["text"])
                        self.logp.append(f"  Bundle: {bid}")
                        break
        except: pass

    # step 2 — signing
    def _s2(self):
        self.step2 = StepCard(self.scroll, 2, "Signing Certificate"); self.step2.pack(fill="x", pady=(0,8))
        self.p12_fp = FilePicker(self.step2.content, "Certificate (.p12)", [("P12","*.p12"),("PFX","*.pfx"),("All","*.*")])
        self.p12_fp.pack(fill="x", pady=(4,6))
        r = ctk.CTkFrame(self.step2.content, fg_color="transparent"); r.pack(fill="x", pady=(0,6))
        ctk.CTkLabel(r, text="Password", font=("Segoe UI",12,"bold"), text_color=C["text"], width=140).pack(side="left", padx=(0,8))
        self.pw = ctk.CTkEntry(r, show="•", font=("JetBrains Mono",12), fg_color=C["input"],
                               border_color=C["border"], text_color=C["text"], height=32, placeholder_text="leave blank if none")
        self.pw.pack(side="left", fill="x", expand=True, padx=(0,6))
        self._pw_visible = False
        self.pw_toggle = ctk.CTkButton(r, text="Show", width=60, height=32, font=("Segoe UI",11),
                                       fg_color=C["input"], hover_color=C["card_h"], border_width=1,
                                       border_color=C["border"], text_color=C["dim"], command=self._toggle_pw)
        self.pw_toggle.pack(side="right")
        self.prov_fp = FilePicker(self.step2.content, "Provisioning Profile", [("Prov","*.mobileprovision"),("All","*.*")])
        self.prov_fp.pack(fill="x", pady=(0,6))
        r2 = ctk.CTkFrame(self.step2.content, fg_color="transparent"); r2.pack(fill="x", pady=(0,6))
        ctk.CTkLabel(r2, text="Bundle ID (optional)", font=("Segoe UI",12,"bold"), text_color=C["text"], width=140).pack(side="left", padx=(0,8))
        self.bid = ctk.CTkEntry(r2, font=("JetBrains Mono",12), fg_color=C["input"], border_color=C["border"],
                                text_color=C["text"], height=32, placeholder_text="com.example.app (leave blank to keep)")
        self.bid.pack(side="left", fill="x", expand=True)
        self.sign_btn = ctk.CTkButton(self.step2.content, text="Sign IPA", height=40, font=("Segoe UI",14,"bold"),
                                      fg_color=C["accent"], hover_color=C["accent_h"], text_color="white",
                                      corner_radius=8, command=self._sign)
        self.sign_btn.pack(fill="x", pady=(8,0))

    # step 3 — connect
    def _s3(self):
        self.step3 = StepCard(self.scroll, 3, "Connect Apple TV"); self.step3.pack(fill="x", pady=(0,8))
        ctk.CTkLabel(self.step3.content,
                     text="Pair every session (Scan → Pair → Tunnel). Apple TV: Settings → Remotes and Devices → Remote App and Devices",
                     font=("Segoe UI",11), text_color=C["dim"], justify="left", anchor="w", wraplength=650).pack(fill="x", pady=(4,8))

        # device dropdown
        sel_row = ctk.CTkFrame(self.step3.content, fg_color="transparent"); sel_row.pack(fill="x", pady=(0,8))
        ctk.CTkLabel(sel_row, text="Device", font=("Segoe UI",12,"bold"), text_color=C["text"],
                     width=60).pack(side="left", padx=(0,8))
        self.dev_dropdown = ctk.CTkOptionMenu(
            sel_row, values=["No devices — click Scan"],
            font=("JetBrains Mono", 11), fg_color=C["input"], button_color=C["accent"],
            button_hover_color=C["accent_h"], dropdown_fg_color=C["card"],
            dropdown_hover_color=C["card_h"], text_color=C["text"],
            dropdown_text_color=C["text"], corner_radius=8, height=34,
            command=self._on_device_selected,
        )
        self.dev_dropdown.pack(side="left", fill="x", expand=True)

        # buttons
        br = ctk.CTkFrame(self.step3.content, fg_color="transparent"); br.pack(fill="x", pady=(0,4))
        bkw = dict(height=36, font=("Segoe UI",12,"bold"), fg_color=C["input"], hover_color=C["card_h"],
                   border_width=1, border_color=C["border"], text_color=C["text"])
        self.scan_b = ctk.CTkButton(br, text="1. Scan", width=130, command=self._scan, **bkw); self.scan_b.pack(side="left", padx=(0,6))
        self.pair_b = ctk.CTkButton(br, text="2. Pair", width=130, command=self._pair, **bkw); self.pair_b.pack(side="left", padx=(0,6))
        self.tun_b = ctk.CTkButton(br, text="3. Start Tunnel", width=160, command=self._tunnel, **bkw); self.tun_b.pack(side="left")

    # step 4 — install
    def _s4(self):
        self.step4 = StepCard(self.scroll, 4, "Install to Apple TV"); self.step4.pack(fill="x", pady=(0,8))
        self.inst_btn = ctk.CTkButton(self.step4.content, text="Install App", height=48, font=("Segoe UI",16,"bold"),
                                      fg_color=C["accent"], hover_color=C["accent_h"], text_color="white",
                                      corner_radius=8, command=self._install)
        self.inst_btn.pack(fill="x", pady=(8,4))
        self.prog = ctk.CTkProgressBar(self.step4.content, fg_color=C["bg"], progress_color=C["accent"], height=6, corner_radius=3)
        self.prog.pack(fill="x", pady=(4,0)); self.prog.set(0)

    def _check(self):
        s = self.app_state
        if not s.zsign_path: self.logp.append("zsign not found — place zsign.exe in app folder", "warning")
        else: self.logp.append(f"zsign: {s.zsign_path}")
        try: import pymobiledevice3; self.logp.append("pymobiledevice3 OK")
        except: self.logp.append("pymobiledevice3 missing — run SETUP_DEPS.bat", "error")
        try: from zeroconf import Zeroconf; self.logp.append("zeroconf OK")
        except: self.logp.append("zeroconf missing", "warning")
        self.logp.append(f"Platform: {platform.system()}")
        if is_admin():
            self.logp.append("Running as Administrator ✓", "success")
        else:
            self.logp.append("NOT running as admin — tunnel step will fail! Restart as admin.", "warning")
        self.logp.append("Pair every session: Scan → Pair → Tunnel → Install.")
        self.logp.append("Everything runs locally — no external servers.")

    def _t(self, fn, *a): threading.Thread(target=fn, args=a, daemon=True).start()
    def _l(self, m, lv="info"): self.after(0, lambda: self.logp.append(m, lv))

    def _toggle_pw(self):
        self._pw_visible = not self._pw_visible
        if self._pw_visible:
            self.pw.configure(show="")
            self.pw_toggle.configure(text="Hide")
        else:
            self.pw.configure(show="•")
            self.pw_toggle.configure(text="Show")

    # ── sign ──
    def _sign(self):
        s = self.app_state
        ipa, p12, pw, prov = s.ipa_path, self.p12_fp.get_path(), self.pw.get(), self.prov_fp.get_path()
        bid = self.bid.get().strip() or None
        if not ipa: return messagebox.showwarning("Missing", "Select an IPA first")
        if not p12: return messagebox.showwarning("Missing", "Select a .p12 certificate")
        if not prov: return messagebox.showwarning("Missing", "Select a provisioning profile")
        if not s.zsign_path: return messagebox.showerror("Missing", "zsign.exe not found")
        out = os.path.join(s.output_dir, f"signed_{Path(ipa).stem}.ipa")
        self.sign_btn.configure(state="disabled", text="Signing..."); self.step2.reset(); self.prog.set(0.2)
        def do():
            self._l("Signing..."); self.after(0, lambda: self.prog.set(0.4))
            ok, msg = sign_ipa(ipa, p12, pw, prov, out, s.zsign_path, bundle_id=bid, progress_callback=self._l)
            self.after(0, lambda: self.prog.set(1.0 if ok else 0))
            if ok:
                s.signed_ipa_path = out; self._l(f"Signed: {out}", "success")
                self.after(0, lambda: (self.step2.mark_ok(), self.step2.set_status("Signed ✓", C["ok"])))
            else:
                self._l(f"Failed: {msg}", "error"); self.after(0, self.step2.mark_err)
            self.after(0, lambda: self.sign_btn.configure(state="normal", text="Sign IPA"))
        self._t(do)

    # ── device selected ──
    def _on_device_selected(self, choice):
        for d in self.app_state.discovered_devices:
            label = f"{d.name}  ({d.address})"
            if label == choice:
                self.app_state.selected_device = d
                self._l(f"Selected: {d.name} at {d.address}:{d.port}")
                break

    # ── scan ──
    def _scan(self):
        self.scan_b.configure(state="disabled", text="Scanning..."); self.step3.reset()
        def do():
            self._l("Scanning...")
            devs = discover_apple_tvs(timeout=8.0, progress_callback=self._l)
            self.app_state.discovered_devices = devs
            def up():
                if devs:
                    labels = [f"{d.name}  ({d.address})" for d in devs]
                    self.dev_dropdown.configure(values=labels)
                    self.dev_dropdown.set(labels[0])
                    self.app_state.selected_device = devs[0]
                    self.step3.set_status(f"{len(devs)} found", C["ok"])
                else:
                    self.dev_dropdown.configure(values=["No devices found"])
                    self.dev_dropdown.set("No devices found")
                    self.app_state.selected_device = None
                    self.step3.set_status("No devices", C["warn"])
                self.scan_b.configure(state="normal", text="1. Scan")
            self.after(0, up)
        self._t(do)

    # ── pair ──
    def _ask_pin(self):
        """Show the PIN dialog on the UI thread and block the worker until answered."""
        pin_result = [None]
        pin_event = threading.Event()

        def show():
            dialog = PinDialog(self)
            pin_result[0] = dialog.get_pin()
            pin_event.set()

        self.after(0, show)
        pin_event.wait(120)
        return pin_result[0]

    def _pair(self):
        dev = self.app_state.selected_device
        if not dev: return messagebox.showwarning("No device", "Scan for devices first")
        self.pair_b.configure(state="disabled", text="Pairing...")

        def do():
            self._l(f"Pairing with {dev.name}...")
            ok, msg = pair_device(dev, pin_callback=self._ask_pin, progress_callback=self._l)
            if ok:
                self._l(msg, "success"); dev.paired = True
                self.after(0, lambda: self.pair_b.configure(state="normal", text="Paired ✓", fg_color=C["ok"]))
            else:
                self._l(msg, "error")
                self.after(0, lambda: self.pair_b.configure(state="normal", text="2. Pair"))
        self._t(do)

    # ── tunnel ──
    def _tunnel(self):
        if not is_admin():
            messagebox.showwarning("Admin Required",
                "Tunnel requires Administrator privileges.\n\n"
                "Close ATVLoader, right-click the .exe, and select 'Run as administrator'.")
            return
        self.tun_b.configure(state="disabled", text="Starting...")
        dev = self.app_state.selected_device
        def do():
            self._l("Starting tunnel...")
            # pass udid to skip device selection prompt
            udid = dev.identifier if dev else None
            ok, msg, proc, addr, port = start_tunnel(udid=udid, progress_callback=self._l)

            # Auto-heal pairing records created before altIRK support: they
            # cannot be matched over Bonjour and make the tunnel fail.
            if not ok and msg == STALE_PAIRING:
                self._l("Outdated pairing record found — repairing automatically...", "warning")
                if dev:
                    self._l("Your Apple TV will show a PIN. Enter it to re-pair.", "warning")
                    ok_pair, msg_pair = pair_device(dev, pin_callback=self._ask_pin,
                                                    progress_callback=self._l)
                    if ok_pair:
                        dev.paired = True
                        self._l(f"{msg_pair} Retrying tunnel...", "success")
                        ok, msg, proc, addr, port = start_tunnel(udid=udid, progress_callback=self._l)
                    else:
                        msg = f"Re-pairing failed: {msg_pair}"
                else:
                    removed = clear_stale_pair_records()
                    self._l(f"Removed {removed} outdated pairing record(s). "
                            "Scan and Pair again, then Start Tunnel.", "warning")
                    msg = "No device selected for automatic re-pairing"

            if ok:
                self.app_state.tunnel_proc = proc
                self.app_state.rsd_address = addr
                self.app_state.rsd_port = port
                self._l(msg, "success")
                self.after(0, lambda: (self.step3.mark_ok(),
                                       self.tun_b.configure(state="normal", text="Tunnel Active ✓", fg_color=C["ok"])))
            else:
                self._l(msg, "error")
                self.after(0, lambda: self.tun_b.configure(state="normal", text="3. Start Tunnel"))
        self._t(do)

    # ── install ──
    def _install(self):
        s = self.app_state
        if not s.signed_ipa_path or not os.path.isfile(s.signed_ipa_path):
            return messagebox.showwarning("Missing", "Sign an IPA first (Step 2)")
        if not s.rsd_address or not s.rsd_port:
            return messagebox.showwarning("No tunnel", "Start a tunnel first (Step 3)")

        self.inst_btn.configure(state="disabled", text="Installing..."); self.step4.reset(); self.prog.set(0.1)
        def do():
            self._l("Installing to Apple TV..."); self.after(0, lambda: self.prog.set(0.3))
            ok, msg = install_ipa(s.signed_ipa_path, s.rsd_address, s.rsd_port, progress_callback=self._l)
            self.after(0, lambda: self.prog.set(1.0 if ok else 0))
            if ok:
                self._l(msg, "success"); self._l("Check your Apple TV!", "success")
                self.after(0, lambda: (self.step4.mark_ok(), self.step4.set_status("Installed ✓", C["ok"])))
            else:
                self._l(msg, "error"); self.after(0, self.step4.mark_err)
            self.after(0, lambda: self.inst_btn.configure(state="normal", text="Install App"))
        self._t(do)

    def destroy(self):
        # clean up tunnel on exit
        if self.app_state.tunnel_proc:
            try: self.app_state.tunnel_proc.terminate()
            except: pass
        if _bg_loop and _bg_loop.is_running():
            _bg_loop.call_soon_threadsafe(_bg_loop.stop)
        super().destroy()

if __name__ == "__main__":
    ATVLoaderApp().mainloop()
