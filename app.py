import sys
import atexit
import signal
import subprocess
import ctypes
import json
import os
import uuid
import time
import base64
import threading
import urllib.request
import shutil
from typing import Optional, Dict, Any, List
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import socket

def is_internet_available() -> bool:
    try:
        socket.setdefaulttimeout(2)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.connect(("8.8.8.8", 53))
        s.close()
        return True
    except:
        return False

# Global variables for perchancy Client, active browser PIDs, and persistent page reference
client_instance = None
active_browser_pids = set()
_cleanup_lock = threading.Lock()
_cleaned_up = False
remote_desktop_processes = []
remote_desktop_active = False
remote_desktop_error = None

def stop_remote_desktop():
    global remote_desktop_active
    for process in reversed(remote_desktop_processes):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    remote_desktop_processes.clear()
    remote_desktop_active = False

def start_remote_desktop():
    global remote_desktop_active
    if os.name == 'nt' or os.environ.get("DISPLAY"):
        return False

    commands = {
        "Xvfb": shutil.which("Xvfb"),
        "x11vnc": shutil.which("x11vnc"),
        "websockify": shutil.which("websockify"),
    }
    novnc_dir = "/usr/share/novnc"
    missing = [name for name, path in commands.items() if not path]
    if not os.path.isfile(os.path.join(novnc_dir, "vnc.html")):
        missing.append("novnc")
    if missing:
        raise RuntimeError(f"Missing remote verification tools: {', '.join(missing)}")

    display = os.environ.get("PARROT_VIRTUAL_DISPLAY", ":99")
    if not display.startswith(":"):
        raise ValueError("PARROT_VIRTUAL_DISPLAY must use the :N display format.")
    display_number = display[1:].split(".", 1)[0]
    display_socket = f"/tmp/.X11-unix/X{display_number}"
    started = []

    try:
        xvfb = subprocess.Popen(
            [commands["Xvfb"], display, "-screen", "0", "1280x800x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
        )
        started.append(xvfb)
        for _ in range(50):
            if xvfb.poll() is not None:
                raise RuntimeError(f"Xvfb exited with code {xvfb.returncode}.")
            if os.path.exists(display_socket):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("Timed out waiting for the virtual display.")

        x11vnc = subprocess.Popen(
            [
                commands["x11vnc"], "-display", display, "-localhost", "-forever",
                "-shared", "-nopw", "-rfbport", "5900", "-quiet",
            ],
            stdout=subprocess.DEVNULL,
        )
        started.append(x11vnc)
        time.sleep(0.25)
        if x11vnc.poll() is not None:
            raise RuntimeError(f"x11vnc exited with code {x11vnc.returncode}.")

        websockify = subprocess.Popen(
            [
                commands["websockify"], "--web", novnc_dir,
                "127.0.0.1:6080", "127.0.0.1:5900",
            ],
            stdout=subprocess.DEVNULL,
        )
        started.append(websockify)
        time.sleep(0.25)
        if websockify.poll() is not None:
            raise RuntimeError(f"websockify exited with code {websockify.returncode}.")

        os.environ["DISPLAY"] = display
        remote_desktop_processes.extend(started)
        remote_desktop_active = True
        print("[REMOTE-DESKTOP] noVNC is listening on loopback port 6080; keep its forwarded port private.")
        return True
    except Exception:
        for process in reversed(started):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
        raise

def cleanup_all_browsers():
    global client_instance, _cleaned_up
    with _cleanup_lock:
        if _cleaned_up:
            return
        _cleaned_up = True
        print("[SHUTDOWN] Terminating all background Chrome instances...")
        if client_instance:
            try:
                client_instance.close()
            except Exception:
                pass
            client_instance = None

        # Forcefully terminate any remaining tracked Chrome processes
        for pid in list(active_browser_pids):
            try:
                if os.name == 'nt':
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    os.kill(pid, signal.SIGKILL)
            except Exception:
                pass
        active_browser_pids.clear()
        stop_remote_desktop()
        print("[SHUTDOWN] All background browser instances successfully terminated.")

# Register atexit and signal handlers
atexit.register(cleanup_all_browsers)

def _signal_handler(sig, frame):
    cleanup_all_browsers()
    sys.exit(0)

try:
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _signal_handler)
except Exception:
    pass

# Windows console close handler (catches clicking 'X' on terminal)
if os.name == 'nt':
    try:
        _PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_ulong)
        def _console_ctrl_handler(dwCtrlType):
            cleanup_all_browsers()
            return False
        _ctrl_handler_ref = _PHANDLER_ROUTINE(_console_ctrl_handler)
        ctypes.windll.kernel32.SetConsoleCtrlHandler(_ctrl_handler_ref, True)
    except Exception as e:
        print("[SHUTDOWN-HOOK] Could not register console handler:", e)

# 1. Apply Perchancy Monkeypatch BEFORE client initialization
import perchancy
from DrissionPage import ChromiumOptions

original_init_driver = perchancy.core.BrowserCore.init_driver

def custom_init_driver(self, proxy=None):
    if self.page is not None:
        try:
            self.page.quit()
        except:
            pass
        self.page = None
    
    print("[PROXY-PATCH] Initializing custom Chromium browser with auto_port...")
    options = ChromiumOptions()
    options.auto_port() # Allocate an available port automatically
    browser_path = None
    for name in (
        "chrome", "chromium", "google-chrome", "google-chrome-stable",
        "google-chrome-unstable", "google-chrome-beta"
    ):
        browser_path = shutil.which(name)
        if browser_path:
            break
    if browser_path:
        options.set_browser_path(browser_path)
    
    if self.headless:
        options.headless(True)
        options.set_argument("--headless=new")
        options.set_argument("--use-gl=angle")
        options.set_argument("--use-angle=swiftshader")
        options.set_argument("--enable-webgl")
        options.set_argument("--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
    else:
        options.headless(False)
        options.set_argument("--window-size=1024,768")
        if not remote_desktop_active:
            options.set_argument("--window-position=-2000,-2000")
        
    options.set_argument("--disable-blink-features=AutomationControlled")
    options.set_pref('profile.default_content_setting_values.popups', 2)
    options.set_argument("--no-sandbox")
    options.set_argument("--disable-dev-shm-usage")
    options.set_argument("--mute-audio")
    
    # Disable background / occlusion throttling to prevent off-screen tab suspends
    options.set_argument("--disable-backgrounding-occluded-windows")
    options.set_argument("--disable-background-timer-throttling")
    options.set_argument("--disable-renderer-backgrounding")
    
    if proxy:
        options.set_proxy(proxy)

    self.page = perchancy.core.ChromiumPage(options)
    if hasattr(self.page, 'process_id') and self.page.process_id:
        active_browser_pids.add(self.page.process_id)
        print(f"[PROXY-PATCH] Tracked background browser PID: {self.page.process_id}")
    self.page.get("about:blank")
    
    if not self.headless and not remote_desktop_active:
        try:
            print("[PROXY-PATCH] Ensuring browser window is placed off-screen...")
            self.page.set.window.size(1024, 768)
            self.page.set.window.location(-2000, -2000)
        except Exception as e:
            print("[PROXY-PATCH] Could not size/move window:", e)
            
    print("[PROXY-PATCH] Browser initialized successfully.")

# Patch the library!
perchancy.core.BrowserCore.init_driver = custom_init_driver

# Background browser pool initialization signaling
pool_initialized = threading.Event()
pool_error = None
tab_pool = []
tab_pool_lock = threading.Lock()

def initialize_browser_client():
    global client_instance, tab_pool, pool_error, _cleaned_up
    try:
        _cleaned_up = False
        headless = os.name != 'nt' and not os.environ.get("DISPLAY")
        print(f"[STARTUP-THREAD] Starting persistent Perchance {'headless' if headless else 'headful'} client...")
        pool_initialized.clear()
        pool_error = None
        tab_pool = []
        
        client_instance = perchancy.Client(headless=headless)
        print("[STARTUP-THREAD] Initializing core driver instance...")
        client_instance.core.init_driver()
        
        # Warm up exactly 1 tab on startup by navigating the primary page
        print("[STARTUP-THREAD] Warming up primary generator tab...")
        tab = client_instance.core.page
        tab.get("https://perchance.org/ufsykzlant")
        
        # Automatically bypass Content Warning / Preference wall immediately
        time.sleep(1)
        handle_tab_content_warning(tab)

        # Wait briefly and verify generator frame is ready
        generator_frame = None
        js_check = """
        try {
            let hasIn = document.querySelector('textarea.paragraph-input') !== null || document.querySelector('textarea[data-name="description"]') !== null;
            let hasBtn = document.getElementById('generateButtonEl') !== null || document.querySelector('[data-name="generateButton"]') !== null || document.querySelector('button[id*="generate" i]') !== null;
            return hasIn && hasBtn;
        } catch(e) { return false; }
        """
        for _ in range(30):
            handle_tab_content_warning(tab)
            for f in client_instance.core._get_all_frames(tab):
                try:
                    if f.run_js(js_check):
                        generator_frame = f
                        break
                except:
                    pass
            if generator_frame:
                break
            time.sleep(0.5)

        tab_pool.append({
            "id": 0,
            "tab": tab,
            "lock": threading.Lock(),
            "current_gen_id": None,
            "is_extra": False
        })
        print(f"[STARTUP-THREAD] Primary tab ready (generator ready: {generator_frame is not None}). Signaling server ready.")
        pool_initialized.set()
    except Exception as e:
        pool_error = str(e)
        print("[STARTUP-THREAD] Error initializing browser client pool:", e)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global client_instance
    global remote_desktop_error
    try:
        start_remote_desktop()
    except Exception as e:
        remote_desktop_error = str(e)
        print("[REMOTE-DESKTOP] Manual browser verification is unavailable:", e)
    print("[STARTUP] Spawning browser pool initialization thread...")
    thread = threading.Thread(target=initialize_browser_client, daemon=True)
    thread.start()
    
    yield  # Let the FastAPI app run
    
    cleanup_all_browsers()

# 2. FastAPI Setup
app = FastAPI(
    title="Perchance Image Proxy", 
    description="API Proxy and Premium Web Interface for Perchance AI Image Generator",
    lifespan=lifespan
)


# 3. Active Content Warning & NSFW Bypass JavaScript
BYPASS_NSFW_JS = """
try {
    // A. Set localStorage preferences upfront
    try {
        if (typeof localStorage !== 'undefined') {
            localStorage.sensitiveContentVisibility = 'warn';
            if (typeof window !== 'undefined' && window.location) {
                if (window.location.pathname) {
                    localStorage['acceptedContentWarningForPage:' + window.location.pathname] = '1';
                }
                localStorage['acceptedContentWarningForPage:/ufsykzlant'] = '1';
            }
        }
    } catch(e) {}

    // B. Handle Perchance Content Warning / Preference Wall
    let facade = document.getElementById('contentWarningFacadeEl');
    let prefPanel = document.getElementById('contentWarningPreferencesPanelEl');
    let warnPanel = document.getElementById('contentWarningPanelEl');
    let prefLink = document.getElementById('changePreferencesLinkEl');
    let showBtn = document.getElementById('showContentBtn');
    let sel = document.getElementById('sensitiveContentVisibilityEl');
    let cb = document.getElementById('ageVerificationCheckboxEl');
    let ctn = document.getElementById('contentWarningAgeVerificationCtn');

    if (facade || prefPanel || warnPanel || prefLink || showBtn || sel) {
        // Step 1: Show preferences panel
        if (typeof showPreferences === 'function') {
            try { showPreferences(); } catch(e) {}
        } else if (prefLink) {
            prefLink.click();
        }

        // Step 2: Set dropdown to 'warn'
        if (sel) {
            sel.value = 'warn';
            sel.dispatchEvent(new Event('change', { bubbles: true }));
            sel.dispatchEvent(new Event('input', { bubbles: true }));
        }

        // Step 3: Check 'I am over 18 years old' checkbox
        if (ctn) ctn.hidden = false;
        if (cb) {
            cb.checked = true;
            cb.dispatchEvent(new Event('change', { bubbles: true }));
            cb.dispatchEvent(new Event('click', { bubbles: true }));
        }

        // Step 4: Click Save button
        if (typeof savePreferences === 'function') {
            try { savePreferences(); } catch(e) {}
        } else {
            let saveBtn = document.querySelector('#contentWarningPreferencesPanelEl button, button[onclick*="savePreferences"]');
            if (saveBtn) saveBtn.click();
        }

        // Step 5: Click 'I am over 18 - Show Content' button
        if (showBtn) {
            showBtn.hidden = false;
            showBtn.click();
        }

        // Step 6: Trigger showPageTitle and clean up facade if present
        if (typeof showPageTitle === 'function') {
            try { showPageTitle(); } catch(e) {}
        }
        if (facade && facade.parentNode) {
            facade.remove();
        }
    }

    // Helper functions for React synthetic inputs
    function setReactVal(el, val) {
        if (!el) return;
        let prototype = Object.getPrototypeOf(el);
        let nativeSetter = Object.getOwnPropertyDescriptor(prototype, "value");
        if (!nativeSetter && el.tagName === 'SELECT') {
            prototype = window.HTMLSelectElement.prototype;
            nativeSetter = Object.getOwnPropertyDescriptor(prototype, "value");
        }
        if (nativeSetter && nativeSetter.set) {
            nativeSetter.set.call(el, val);
        } else {
            el.value = val;
        }
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
    }

    function setReactChecked(el, checked) {
        if (!el) return;
        let prototype = Object.getPrototypeOf(el);
        let nativeSetter = Object.getOwnPropertyDescriptor(prototype, "checked");
        if (!nativeSetter) {
            prototype = window.HTMLInputElement.prototype;
            nativeSetter = Object.getOwnPropertyDescriptor(prototype, "checked");
        }
        if (nativeSetter && nativeSetter.set) {
            nativeSetter.set.call(el, checked);
        } else {
            el.checked = checked;
        }
        el.dispatchEvent(new Event('click', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
    }

    // C. Detect standard safety blocked text and click change settings / warning button
    let contentGuard = document.querySelector('#contentGuardEl, [class*="contentGuard"], .nsfw-warning');
    if (contentGuard && (contentGuard.offsetWidth > 0 || contentGuard.getBoundingClientRect().width > 0)) {
        let btn = contentGuard.querySelector('button, .button, [role="button"]');
        if (btn) {
            btn.click();
            console.log("BYPASS: Clicked change settings / warning button");
        }
    }
    
    // D. Locate Settings modal container and check 18+ boxes (in case it opened)
    let selects = document.querySelectorAll('select');
    for (let s of selects) {
        if (s.id === 'sensitiveContentVisibilityEl') continue;
        if (s.innerText.toLowerCase().includes('pg-13') || s.innerText.toLowerCase().includes('disable filter')) {
            if (s.value !== 'disable filter permanently' && s.value !== 'ref:optionKeyName:Disable filter permanently') {
                for (let i = 0; i < s.options.length; i++) {
                    let optText = s.options[i].text.toLowerCase();
                    if (optText.includes('permanently')) {
                        setReactVal(s, s.options[i].value);
                        console.log("BYPASS: Selected disable filter permanently");
                        break;
                    }
                }
            }
        }
    }
    
    // E. Find check box for over 18 years old in general modals
    let checkboxes = document.querySelectorAll('input[type="checkbox"]');
    for (let c of checkboxes) {
        if (c.id === 'ageVerificationCheckboxEl') continue;
        let labelText = '';
        if (c.parentNode) labelText = c.parentNode.innerText.toLowerCase();
        if (labelText.includes('18') || labelText.includes('over') || labelText.includes('adult') || labelText.includes('old') || labelText.includes('age')) {
            if (!c.checked) {
                setReactChecked(c, true);
                console.log("BYPASS: Checked over 18 checkbox");
            }
        }
    }
    
    // F. Click Save button on the warning
    let btns = document.querySelectorAll('button, .button, [role="button"], input[type="button"]');
    for (let b of btns) {
        let t = (b.innerText || b.value || '').toLowerCase();
        if (t === 'save' || t.includes('confirm') || t.includes('agree')) {
            b.click();
            console.log("BYPASS: Clicked Save/Confirm/Agree button");
        }
    }
    
} catch(e) {}
"""

def handle_tab_content_warning(tab):
    """
    Executes content warning and preference bypass on the tab and all reachable frames.
    """
    try:
        tab.run_js(BYPASS_NSFW_JS)
        if client_instance and hasattr(client_instance, 'core'):
            for f in client_instance.core._get_all_frames(tab):
                try:
                    f.run_js(BYPASS_NSFW_JS)
                except:
                    pass
    except Exception as e:
        print("[BYPASS] Error executing bypass:", e)




def save_image_locally(base64_data: str, prompt: str, index: int):
    try:
        import re
        from datetime import datetime
        
        # Ensure 'gens' directory exists
        gens_dir = os.path.join(os.path.dirname(__file__), "gens")
        if not os.path.exists(gens_dir):
            os.makedirs(gens_dir)
            
        # Sanitize prompt for filename (remove unsafe characters, limit length)
        sanitized_prompt = re.sub(r'[^a-zA-Z0-9_\-]', '_', prompt)[:50].strip('_')
        if not sanitized_prompt:
            sanitized_prompt = "generated"
            
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"{timestamp}_idx{index}_{sanitized_prompt}.png"
        filepath = os.path.join(gens_dir, filename)
        
        # Decode base64 data and write bytes to PNG
        image_bytes = base64.b64decode(base64_data)
        with open(filepath, "wb") as f:
            f.write(image_bytes)
            
        print(f"[LOCAL-SAVE] Saved image to {filepath}")
    except Exception as e:
        print("[LOCAL-SAVE] Error saving image:", e)


# 4. API Schemas & SSE Endpoints
class GenerateRequest(BaseModel):
    prompt: str
    negative_prompt: Optional[str] = ""
    aspect_ratio: Optional[str] = "512x768" # 512x512, 512x768, 768x512
    style: Optional[str] = "ref:optionKeyName:Painted Anime Plus"
    style_mix: Optional[str] = "ref:optionKeyName:Not Mix"
    guidance_scale: Optional[int] = 7
    seed: Optional[str] = ""
    num_images: Optional[int] = 1

def sse_pack(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"

@app.post("/api/generate/stream")
def generate_image_stream(payload: GenerateRequest):
    global client_instance, tab_pool
    
    # Wait for the browser pool thread to finish initialization (up to 45 seconds)
    if not pool_initialized.is_set():
        if pool_error:
            raise HTTPException(status_code=500, detail=f"Browser pool initialization failed: {pool_error}")
        print("[API] Browser pool is not ready yet. Waiting for warmup...")
        ready = pool_initialized.wait(timeout=45.0)
        if not ready:
            if pool_error:
                raise HTTPException(status_code=500, detail=f"Browser pool initialization failed: {pool_error}")
            raise HTTPException(status_code=503, detail="Browser pool is still warming up. Please wait a few seconds and try again.")
            
    if not client_instance or not tab_pool:
        raise HTTPException(status_code=500, detail="Browser pool is not warmed up.")

    # Target Selector Maps
    prompt_selector = "textarea.paragraph-input:not([placeholder*='store']):not([placeholder*='dont want']), textarea[placeholder*='You can use this text box'], textarea.paragraph-input"
    negative_selector = "textarea.paragraph-input[placeholder*='dont want'], textarea[placeholder*='dont want']"
    button_selector = "#generateButtonEl"
    output_selectors = ["img", "canvas"]

    def event_generator():
        import uuid
        this_gen_id = str(uuid.uuid4())
        allocated_tab_info = None
        try:
            yield sse_pack("stage", {"step": 0, "text": "Waiting for an available generation slot..."})
            wait_start = time.time()
            while time.time() - wait_start < 60.0:
                with tab_pool_lock:
                    for item in tab_pool:
                        if item.get("id") == 0 and item["lock"].acquire(blocking=False):
                            allocated_tab_info = item
                            break

                    if not allocated_tab_info and len(tab_pool) < 5:
                        try:
                            new_id = int(time.time() * 1000)
                            print(f"[DYNAMIC-SPAWN] Main tab busy. Spawning temporary extra tab (ID: {new_id})...")
                            new_tab = client_instance.core.page.new_tab("https://perchance.org/ufsykzlant")
                            time.sleep(1)
                            handle_tab_content_warning(new_tab)
                            allocated_tab_info = {
                                "id": new_id,
                                "tab": new_tab,
                                "lock": threading.Lock(),
                                "current_gen_id": None,
                                "is_extra": True
                            }
                            allocated_tab_info["lock"].acquire()
                            tab_pool.append(allocated_tab_info)
                        except Exception as e:
                            print(f"[DYNAMIC-SPAWN] Error spawning extra tab: {e}")

                if allocated_tab_info:
                    break
                time.sleep(0.5)

            if not allocated_tab_info:
                yield sse_pack("error", "All generation slots are currently busy. Please try again in a few moments.")
                return

            allocated_tab_info["current_gen_id"] = this_gen_id
            active_tab = allocated_tab_info["tab"]

            # Stage 1: Slot Acquired
            yield sse_pack("stage", {"step": 1, "text": f"Slot acquired on session tab {allocated_tab_info['id'] + 1}..."})
            
            # Stage 2: Preparing and navigating
            yield sse_pack("stage", {"step": 2, "text": "Securing sandbox connection node..."})
            
            # Internet connectivity auto-recovery check before proceeding
            if not is_internet_available():
                yield sse_pack("stage", {"step": 2, "text": "Internet connection lost. Waiting for recovery..."})
                print("[SSE] Internet is down. Entering recovery wait loop...")
                recovery_start = time.time()
                while not is_internet_available():
                    if time.time() - recovery_start > 60.0:
                        yield sse_pack("error", "Internet connection could not be restored within 60s.")
                        return
                    time.sleep(2)
                yield sse_pack("stage", {"step": 2, "text": "Internet restored! Re-initializing tab context..."})
                print("[SSE] Internet connection restored. Recovering tab...")
                try:
                    active_tab.get("https://perchance.org/ufsykzlant")
                    handle_tab_content_warning(active_tab)
                except:
                    pass
                time.sleep(4)
            
            # Check tab frame
            generator_frame = None
            js_check = """
            try {
                let hasIn = document.querySelector('textarea.paragraph-input') !== null || document.querySelector('textarea[data-name="description"]') !== null;
                let hasBtn = document.getElementById('generateButtonEl') !== null || document.querySelector('[data-name="generateButton"]') !== null || document.querySelector('button[id*="generate" i]') !== null;
                return hasIn && hasBtn;
            } catch(e) { return false; }
            """
            for _ in range(10):
                handle_tab_content_warning(active_tab)
                for f in client_instance.core._get_all_frames(active_tab):
                    try:
                        if f.run_js(js_check):
                            generator_frame = f
                            break
                    except:
                        pass
                if generator_frame:
                    break
                time.sleep(0.5)
                    
            if not generator_frame:
                # Reload or refresh tab as fail-safe
                tab_label = f"extra tab {allocated_tab_info['id']}" if allocated_tab_info.get("is_extra") else "main tab"
                print(f"[SSE] Generator frame lost or page disconnected on {tab_label}. Attempting recovery...")
                try:
                    if not allocated_tab_info.get("is_extra"):
                        active_tab = client_instance.core.page
                        active_tab.get("https://perchance.org/ufsykzlant")
                    else:
                        active_tab = client_instance.core.page.new_tab("https://perchance.org/ufsykzlant")
                    handle_tab_content_warning(active_tab)
                    allocated_tab_info["tab"] = active_tab
                except Exception as tab_ex:
                    print("[SSE] Browser session fully lost. Re-initializing core driver page...", tab_ex)
                    client_instance.core.init_driver()
                    if not allocated_tab_info.get("is_extra"):
                        active_tab = client_instance.core.page
                        active_tab.get("https://perchance.org/ufsykzlant")
                    else:
                        active_tab = client_instance.core.page.new_tab("https://perchance.org/ufsykzlant")
                    handle_tab_content_warning(active_tab)
                    allocated_tab_info["tab"] = active_tab
                
                time.sleep(4)
                for _ in range(10):
                    handle_tab_content_warning(active_tab)
                    for f in client_instance.core._get_all_frames(active_tab):
                        try:
                            if f.run_js(js_check):
                                generator_frame = f
                                break
                        except:
                            pass
                    if generator_frame:
                        break
                    time.sleep(0.5)
                        
            if not generator_frame:
                yield sse_pack("error", "Failed to locate core generator canvas iframe.")
                return

            verification_check_js = """
            try {
                return (document.body?.innerText || "").toLowerCase().includes("anti-bot verification failed");
            } catch(e) {
                return false;
            }
            """
            for frame in client_instance.core._get_all_frames(active_tab):
                try:
                    if frame.run_js(verification_check_js):
                        yield sse_pack(
                            "error",
                            "The image provider rejected browser verification. Try again later or use a provider-supported session."
                        )
                        return
                except:
                    pass

            # Apply Content Safety settings dynamically beforehand on all frames
            handle_tab_content_warning(active_tab)

            # Stage 3: Injecting Prompts and Selectors
            yield sse_pack("stage", {"step": 3, "text": "Injecting multi-prompt styles..."})

            js_stop_gen = """
            try {
                let btn = document.getElementById('generateButtonEl');
                if (btn && (btn.innerText.toLowerCase().includes('stop') || btn.innerText.toLowerCase().includes('cancel'))) {
                    btn.focus();
                    btn.click();
                    ['mousedown', 'mouseup', 'click'].forEach(evt => {
                        btn.dispatchEvent(new MouseEvent(evt, {bubbles: true, cancelable: true, view: window}));
                    });
                    return "stopped";
                }
                return "ready";
            } catch(e) { return "error"; }
            """
            btn_state = generator_frame.run_js(js_stop_gen)
            if btn_state == "stopped":
                print("[SSE] Stopping existing active generator run...")
                time.sleep(1.5)
            
            # Fill main prompt, negative prompt, style selectors, ratio, guidance and seed using native React setters
            js_fill_everything = f"""
            try {{
                function setReactValue(el, value) {{
                    if (!el) return;
                    el.focus();
                    let nativeSetter = null;
                    let tag = el.tagName.toLowerCase();
                    if (tag === 'textarea') {{
                        nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value");
                    }} else if (tag === 'input') {{
                        nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value");
                    }} else if (tag === 'select') {{
                        nativeSetter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, "value");
                    }}
                    
                    if (nativeSetter && nativeSetter.set) {{
                        nativeSetter.set.call(el, value);
                    }} else {{
                        el.value = value;
                    }}
                    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                    if (tag === 'textarea' || tag === 'input') {{
                        el.dispatchEvent(new KeyboardEvent('keyup', {{ bubbles: true, key: 'Enter' }}));
                    }}
                }}

                // 1. Fill Text Inputs (First try data-name query selectors, then fallback)
                let promptEl = document.querySelector('textarea[data-name="description"]');
                let negEl = document.querySelector('textarea[data-name="negative"]');

                if (!promptEl || !negEl) {{
                    let textAreas = document.querySelectorAll('textarea');
                    for (let ta of textAreas) {{
                        let placeholder = (ta.placeholder || "").toLowerCase();
                        if (placeholder.includes("dont want") || placeholder.includes("don't want") || placeholder.includes("things you")) {{
                            if (!negEl) negEl = ta;
                        }} else if (!placeholder.includes("store") && !placeholder.includes("use this text box")) {{
                            if (!promptEl) promptEl = ta;
                        }}
                    }}
                }}

                // Final fallback if selector attributes miss completely
                if (!promptEl) promptEl = document.querySelector("{prompt_selector}");
                if (!negEl) negEl = document.querySelector("{negative_selector}");

                if (promptEl) {{
                    setReactValue(promptEl, {json.dumps(payload.prompt)});
                }}
                if (negEl) {{
                    setReactValue(negEl, {json.dumps(payload.negative_prompt or '')});
                }}

                // 2. Fill Dropdowns (First try explicit data-name, then safe fallbacks)
                let numImagesSel = document.querySelector('select[data-name="numImages"]');
                let styleSel = document.querySelector('select[data-name="artStyle"]');
                let mixSel = document.querySelector('select[data-name="artStyleMix"]');
                let ratioSel = document.querySelector('select[data-name="shape"]');
                let guidanceSel = document.querySelector('select[data-name="Gscale"]');

                // Safe fallback targeting
                let selects = document.querySelectorAll('select');
                if (!styleSel) {{
                    for (let s of selects) {{
                        let html = s.innerHTML || "";
                        let dataName = s.getAttribute("data-name") || "";
                        if (dataName !== "artStyleMix" && (html.includes("ref:optionKeyName:Painted Anime") || html.includes("ref:optionKeyName:Casual Photo"))) {{
                            styleSel = s;
                            break;
                        }}
                    }}
                }}
                if (!mixSel) {{
                    for (let s of selects) {{
                        let html = s.innerHTML || "";
                        let dataName = s.getAttribute("data-name") || "";
                        if (dataName === "artStyleMix" || (html.includes("ref:optionKeyName:Not Mix") && dataName !== "artStyle")) {{
                            mixSel = s;
                            break;
                        }}
                    }}
                }}
                if (!ratioSel) {{
                    for (let s of selects) {{
                        let text = s.innerText.toLowerCase();
                        if (text.includes("512x768") || text.includes("portrait(")) {{
                            ratioSel = s;
                            break;
                        }}
                    }}
                }}
                if (!guidanceSel) {{
                    for (let s of selects) {{
                        let text = s.innerText.toLowerCase();
                        if (text.includes("guidance") || text.includes("default(")) {{
                            guidanceSel = s;
                            break;
                        }}
                    }}
                }}
                if (!numImagesSel) {{
                    for (let s of selects) {{
                        let text = s.innerText.toLowerCase();
                        if (text.includes("1") && text.includes("2") && text.includes("3") && s.options.length < 40) {{
                            numImagesSel = s;
                            break;
                        }}
                    }}
                }}

                // Set values if elements are present
                if (numImagesSel) {{
                    let num_val = "{payload.num_images or 1}";
                    setReactValue(numImagesSel, num_val);
                }}
                if (styleSel) {{
                    let style_val = {json.dumps(payload.style)} || "ref:optionKeyName:Painted Anime Plus";
                    if (!style_val || style_val.trim() === "") style_val = "ref:optionKeyName:Painted Anime Plus";
                    setReactValue(styleSel, style_val);
                }}
                if (ratioSel) {{
                    let ratio_val = {json.dumps(payload.aspect_ratio)} || "512x768";
                    if (!ratio_val || ratio_val.trim() === "") ratio_val = "512x768";
                    
                    let found = false;
                    for (let i = 0; i < ratioSel.options.length; i++) {{
                        let opt = ratioSel.options[i];
                        if (opt.value.includes(ratio_val) || opt.text.includes(ratio_val)) {{
                            setReactValue(ratioSel, opt.value);
                            found = true;
                            break;
                        }}
                    }}
                    if (!found) {{
                        setReactValue(ratioSel, ratio_val);
                    }}
                }}
                if (guidanceSel) {{
                    let guidance_val = "{payload.guidance_scale or 7}";
                    if (!guidance_val || guidance_val.trim() === "") guidance_val = "7";
                    setReactValue(guidanceSel, guidance_val);
                }}
                if (mixSel) {{
                    let mix_val = {json.dumps(payload.style_mix)} || "ref:optionKeyName:Not Mix";
                    if (!mix_val || mix_val.trim() === "") mix_val = "ref:optionKeyName:Not Mix";
                    setReactValue(mixSel, mix_val);
                }}

                // 3. Fill Seed
                let seedEl = document.querySelector('input[data-name="seed"]') || document.getElementById('imageSeed') || document.querySelector('input[id*="seed" i]');
                if (seedEl) {{
                    setReactValue(seedEl, {json.dumps(payload.seed or '')});
                }}

                return `numImages: ${{!!numImagesSel}}, styleSel: ${{styleSel ? (styleSel.getAttribute('data-name') || 'has-style') : 'null'}}, mixSel: ${{mixSel ? (mixSel.getAttribute('data-name') || 'has-mix') : 'null'}}, ratioSel: ${{!!ratioSel}}, guidanceSel: ${{!!guidanceSel}}`;
            }} catch(e) {{
                return "error: " + e.message;
            }}
            """
            fill_log = generator_frame.run_js(js_fill_everything)
            print(f"[BROWSER-FILL-LOG] {fill_log}")


            # baseline scrape of existing images in the tab so we don't return old ones
            baseline_srcs = set()
            try:
                js_get_srcs = """
                try {
                    let list = [];
                    let imgs = document.querySelectorAll('img, canvas');
                    for (let el of imgs) {
                        let tag = el.tagName.toLowerCase();
                        if (tag === 'img') {
                            let src = el.src || el.getAttribute('src') || '';
                            if (src.length > 1000) list.push(src);
                        } else if (tag === 'canvas') {
                            try {
                                let data = el.toDataURL('image/png');
                                if (data.length > 20000) list.push(data);
                            } catch(e) {}
                        }
                    }
                    return list;
                } catch(e) { return []; }
                """
                for f in client_instance.core._get_all_frames(active_tab):
                    try:
                        srcs = f.run_js(js_get_srcs)
                        if srcs:
                            baseline_srcs.update(srcs)
                    except:
                        pass
            except Exception as e:
                print("[SSE] Error getting baseline srcs:", e)

            # Define target image count beforehand
            target_num_images = payload.num_images or 1

            click_and_verify_js = """
            try {
                function isVis(el) {
                    if (!el || el.disabled) return false;
                    if (el.offsetWidth > 0 && el.offsetHeight > 0) return true;
                    let rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                }
                function trigger(el) {
                    el.focus();
                    el.click();
                    ['mousedown', 'mouseup', 'click'].forEach(evt => {
                        el.dispatchEvent(new MouseEvent(evt, {bubbles: true, cancelable: true, view: window}));
                    });
                }
                
                // 1. Direct target ID
                let btn = document.getElementById('generateButtonEl');
                if (btn && isVis(btn)) {
                    trigger(btn);
                    return "id_click";
                }
                
                // 2. Selectors sequence fallback
                let selectors = ['[data-name="generateButton"]', 'button[id*="generate" i]', '.generate-btn', 'button'];
                for (let sel of selectors) {
                    let els = document.querySelectorAll(sel);
                    for (let el of els) {
                        if (isVis(el)) {
                            let text = (el.innerText || el.value || '').toLowerCase();
                            if (text.includes('generate') || text.includes('create') || text.includes('submit') || text.includes('draw')) {
                                trigger(el);
                                return "selector_click";
                            }
                        }
                    }
                }
                
                // 3. Last resort fallback to any visible button containing generate/create
                let allBtns = document.querySelectorAll('button, .button, [role="button"]');
                for (let b of allBtns) {
                    if (isVis(b)) {
                        let t = (b.innerText || b.value || '').toLowerCase();
                        if (t.includes('generate') || t.includes('create') || t.includes('submit') || t.includes('draw')) {
                            trigger(b);
                            return "fallback_click";
                        }
                    }
                }
                return "not_found";
            } catch(e) { return "error: " + e.message; }
            """
            click_res = generator_frame.run_js(click_and_verify_js)
            print(f"[BROWSER-CLICK-LOG] Triggered click action: {click_res}")
            yield sse_pack("stage", {"step": 4, "text": f"Generating {target_num_images} image(s)..."})

            # Stage 4: Progressive Polling Loop
            yielded_srcs = set()
            max_timeout = 180 # Total timeout threshold (Increased for 6 image batches)
            start_poll = time.time()
            
            while len(yielded_srcs) < target_num_images:
                # Active thread-safe request cancellation check (per-tab)
                if allocated_tab_info["current_gen_id"] != this_gen_id:
                    print(f"[SSE] Newer generation request detected on tab {allocated_tab_info['id'] + 1}. Safely aborting this obsolete run.")
                    break

                for frame in client_instance.core._get_all_frames(active_tab):
                    try:
                        if frame.run_js(verification_check_js):
                            yield sse_pack(
                                "error",
                                "The image provider rejected browser verification. Try again later or use a provider-supported session."
                            )
                            return
                    except:
                        pass

                # Internet connectivity auto-recovery check mid-process
                if not is_internet_available():
                    yield sse_pack("stage", {"step": 4, "text": "Connection interrupted. Pausing synthesis..."})
                    print("[SSE] Internet disconnected during polling. Pausing...")
                    recovery_start = time.time()
                    while not is_internet_available():
                        if time.time() - recovery_start > 60.0:
                            yield sse_pack("error", "Connection lost mid-generation and could not be restored.")
                            return
                        time.sleep(2)
                    yield sse_pack("stage", {"step": 4, "text": "Connection restored. Resuming synthesis..."})
                    print("[SSE] Internet restored. Resuming generation poll...")
                    # Re-trigger the generation in case it aborted
                    generator_frame.run_js(click_and_verify_js)
                    start_poll = time.time() # Reset poll timer to prevent early timeouts

                # Active programmatically bypass NSFW modals while waiting on all frames
                for f in client_instance.core._get_all_frames(active_tab):
                    try:
                        f.run_js(BYPASS_NSFW_JS)
                    except:
                        pass
                
                # Scrape new images directly from all frames
                current_scrapes = []
                try:
                    js_extract = """
                    try {
                        let results = [];
                        let imgs = document.querySelectorAll('img, canvas');
                        for (let el of imgs) {
                            let tag = el.tagName.toLowerCase();
                            if (tag === 'img') {
                                    let src = el.src || el.getAttribute('src') || '';
                                    if (src.length > 1000) results.push(src);
                            } else if (tag === 'canvas') {
                                try {
                                    let data = el.toDataURL('image/png');
                                    if (data.length > 20000) results.push(data);
                                } catch(e) {}
                            }
                        }
                        return results;
                    } catch(e) { return []; }
                    """
                    for f in client_instance.core._get_all_frames(active_tab):
                        try:
                            srcs = f.run_js(js_extract)
                            if srcs:
                                current_scrapes.extend(srcs)
                        except:
                            pass
                except Exception as e:
                    print("[SSE] Error during frame polling:", e)
                
                # Determine new items
                for src in current_scrapes:
                    if src not in baseline_srcs and src not in yielded_srcs:
                        yielded_srcs.add(src)
                        
                        # Pack Base64 image payload
                        clean_b64 = ""
                        if src.startswith("data:image/"):
                            clean_b64 = src.split(",", 1)[1]
                        elif src.startswith("http"):
                            # Handle HTTP downloads
                            try:
                                req = urllib.request.Request(src, headers={'User-Agent': 'Mozilla/5.0'})
                                with urllib.request.urlopen(req, timeout=10) as response:
                                    clean_b64 = base64.b64encode(response.read()).decode('utf-8')
                            except Exception as e:
                                print("[SSE] Fail to download HTTP src:", e)
                                clean_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
                        else:
                            clean_b64 = src
                        
                        # Automatically save image to local folder "gens"
                        save_image_locally(clean_b64, payload.prompt, len(yielded_srcs) - 1)

                        # Instantly yield back to the client!
                        yield sse_pack("image", {
                            "index": len(yielded_srcs) - 1,
                            "total": target_num_images,
                            "b64": clean_b64
                        })
                
                if (time.time() - start_poll) > max_timeout:
                    print(f"[SSE] Generation timeout triggered after {max_timeout}s.")
                    break
                    
                time.sleep(0.4) # Poll every 400 milliseconds

            # Send complete event
            yield sse_pack("complete", {"count": len(yielded_srcs)})

        except Exception as ex:
            print("[SSE] Error occurred in generator loop:", ex)
            yield sse_pack("error", str(ex))
        finally:
            if allocated_tab_info:
                if allocated_tab_info.get("is_extra", False):
                    print(f"[SSE] Cleaning up temporary extra tab (ID: {allocated_tab_info['id']})...")
                    try:
                        with tab_pool_lock:
                            if allocated_tab_info in tab_pool:
                                tab_pool.remove(allocated_tab_info)
                    except Exception as e:
                        print("[SSE] Error removing tab from pool:", e)
                    try:
                        allocated_tab_info["tab"].close()
                    except Exception as e:
                        print("[SSE] Error closing tab:", e)
                    try:
                        allocated_tab_info["lock"].release()
                    except:
                        pass
                else:
                    print("[SSE] Releasing session lock on main tab...")
                    allocated_tab_info["lock"].release()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/status")
def get_browser_status():
    return {
        "ready": pool_initialized.is_set(),
        "error": pool_error,
        "remote_verification_available": remote_desktop_active,
        "remote_verification_error": remote_desktop_error,
    }


# 5. Host Frontend UI Static Files
static_dir = os.path.join(os.path.dirname(__file__), "static")
if not os.path.exists(static_dir):
    os.makedirs(static_dir)

app.mount("/static", StaticFiles(directory=static_dir), name="static")

@app.get("/")
def read_root():
    index_file = os.path.join(static_dir, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file)
    return HTMLResponse("<h2>Frontend static files not created yet. Phase 3 is pending.</h2>")

if __name__ == "__main__":
    import uvicorn
    # Now `python app.py` will start the server!
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)
