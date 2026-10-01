# RemoteDesk

Control your Windows laptop from anywhere: from another Windows PC, an Android phone, or an Android tablet. Connect by a **9-digit laptop ID** (like AnyDesk) through **your own relay server**. No third-party service is needed.

| Part | Runs on | What it does |
|---|---|---|
| **RemoteDeskHost.exe** | The laptop you want to control | Tray app, starts with Windows. Shows your laptop ID, streams the screen, receives mouse and keyboard input |
| **RemoteDesk.exe** | Any Windows PC you connect from | Viewer: mouse, keyboard, multiple screens, full screen |
| **RemoteDesk.apk** | Android phone or tablet (Android 8+) | Viewer with touch/trackpad controls, on-screen keyboard, special keys |
| **relay_server.py** | A free cloud VM (Oracle Cloud) | Meeting point: devices find the laptop by its ID. It can't see your screen |

```
 Phone / tablet / PC                 Your relay (cloud VM)                Your laptop
 ┌──────────────────┐  "connect to   ┌──────────────────────┐  always-on  ┌───────────────────┐
 │ RemoteDesk app   │ ── 482913776" ►│ relay_server.py      │◄─ outgoing ─│ RemoteDeskHost    │
 │                  │◄══════════════ │ pipes bytes, can't   │ ═══════════►│ ID 482 913 776    │
 └──────────────────┘   end-to-end   │ decrypt them         │  connection └───────────────────┘
                        TLS 1.3      └──────────────────────┘
```

**Why a relay?** Home internet in India (Jio, Airtel and others) usually sits behind carrier NAT, so nobody can connect *into* your laptop directly. Both sides connect *out* to the relay instead, which always works, even on mobile data.

---

## 1. Create the relay server (one time, about 20 minutes, free)

### a) Get a free Oracle Cloud VM

1. Sign up at <https://www.oracle.com/cloud/free/>. A card is needed for verification only; Always Free resources are not charged. Pick your **home region** close to you (Mumbai or Hyderabad). You can't change it later.
2. Go to *Menu → Compute → Instances → **Create instance***.
   - **Image:** Canonical **Ubuntu 22.04 or 24.04**
   - **Shape:** *Change shape → Specialty and previous generation → **VM.Standard.E2.1.Micro*** (Always Free eligible). Ampere A1 is also free, but often shows "out of capacity".
   - **Networking:** keep "Assign a public IPv4 address" ticked.
   - **SSH keys:** choose *Generate a key pair for me* and **download the private key**.
   - Click **Create** and wait until it shows *Running*. Note the **Public IP address**.
3. **Open the port:** on the instance page, click the **Subnet** link, then the **Default Security List**, then *Add Ingress Rules*:
   - Source CIDR `0.0.0.0/0`, IP Protocol **TCP**, Destination Port Range **443**. Save.

### b) Install the relay

On Windows 10/11, open **PowerShell** in the folder where the downloaded key is (replace the key file name and IP):

```powershell
scp -i ssh-key.key relay\relay_server.py relay\install_relay.sh ubuntu@YOUR_VM_IP:~
ssh -i ssh-key.key ubuntu@YOUR_VM_IP "sudo bash install_relay.sh"
```

If SSH complains the key's permissions are "too open", run this once and try again:
`icacls ssh-key.key /inheritance:r /grant:r "$($env:USERNAME):R"`

At the end, the script prints two things. **Write both down:**

```
   Relay address : 140.238.10.20:443
   Relay key     : Xy7_k2...            (only the laptop needs this)
```

The relay restarts automatically if it crashes or the VM reboots. To see live logs: `ssh ... "sudo journalctl -u remotedesk-relay -f"`.

> **Keep it from being reclaimed:** Oracle may stop *idle* Always Free VMs, and a relay uses very little CPU. To avoid that, upgrade the account to **Pay As You Go** (*Billing → Upgrade*). You still pay ₹0 as long as you stay within Always Free limits, and PAYG instances aren't reclaimed for being idle. Alternatively, any ₹300–500/month VPS works with the same two commands.

---

## 2. Build the apps (one time)

### Option A: Download the ready-made apps (easiest)

Every push to `main` builds everything on GitHub and publishes it on the **Releases** page:

**https://github.com/rahul1001knp/RemoteDesk/releases/latest**

It has `RemoteDeskHost.exe`, `RemoteDesk.exe`, `RemoteDesk.apk`, `relay_server.py` and `install_relay.sh`. The repo is private, so sign in to GitHub in your browser first; on your phone, use Chrome while signed in. To rebuild after a code change, push to `main`. Progress shows in the **Actions** tab, and it takes about 5–8 minutes.

### Option B: Build on your own laptop

- **Windows apps:** install Python 3.10+ from python.org (tick "Add python.exe to PATH"). Double-click `desktop\build_windows.bat`; the `.exe` files appear in `desktop\dist`.
- **Android app:** install Android Studio, choose *Open* and select the `android` folder, then *Build → Build App Bundle(s)/APK(s) → Build APK(s)*.

---

## 3. Set up the laptop (host)

1. Copy `RemoteDeskHost.exe` to a permanent folder, for example `Documents\RemoteDesk\`, and run it.
2. Choose a strong password (12 or more characters is recommended) and answer **Yes** to "Start automatically".
3. In the window, under **Internet access**, enter the **relay address** and **relay key** and click **Save**.
   The status turns green: **"Internet: Online - reachable by ID"**.
4. Note the big **Laptop ID** (for example `482 913 776`). That's what you type on your phone.
5. If Windows Firewall asks, allow **Private networks**. This is only needed for the optional same‑Wi‑Fi direct mode.
6. Close the window. The app keeps running in the tray.

**Power settings** (so the laptop stays reachable). Open *Settings → System → Power & battery*:
- **When plugged in, put my device to sleep after:** *Never* (turning the screen off is fine)
- *Control Panel → Power Options → Choose what closing the lid does* → **Do nothing** (when plugged in)
- *Settings → Accounts → Sign-in options → "If you've been away, when should Windows require you to sign in again?"* → **Never**

> RemoteDesk runs inside your Windows session, so it **can't see or control the lock screen, the Ctrl+Alt+Del screen, or UAC "Yes/No" prompts** (Windows shows those on a protected desktop). If the laptop gets locked, you'll see "Screen unavailable".
> *Tip:* in *Change User Account Control settings*, choose "Notify me only when apps try to make changes (do not dim my desktop)".

---

## 4. Connect

**Android:** install the APK (allow "install unknown apps" when asked) and open **RemoteDesk**.
- **Laptop ID:** `482 913 776`
- **Password:** your laptop password
- **Relay server:** `140.238.10.20:443` (asked once, then remembered)
- Tap **Connect**. Next time, just tap the laptop under *Recent laptops*.

**Windows PC:** run `RemoteDesk.exe` and enter the same three things.

**On the same Wi‑Fi** you can type the laptop's local IP (shown in the host window) instead of the ID. This skips the relay and is a bit faster. Tailscale IPs work the same way, if you ever use it.

### Touch controls (Android)

| Trackpad mode (default, best on phones) | Touch mode (good on tablets) |
|---|---|
| Slide 1 finger: move pointer | Tap: click at that spot |
| Tap: left click | Drag: drag (select, move windows) |
| Long-press, then slide: drag | Long-press: right click |
| 2-finger tap: right click | 2-finger tap: right click |
| 2-finger slide: scroll | 2-finger slide: scroll |
| Pinch: zoom in (pointer is followed) | Pinch: zoom, 2 fingers pan |

Toolbar (☰ shows or hides it): ⌨ keyboard · Esc · Tab · sticky **Ctrl / Alt / Shift / Win** (tap Ctrl, then type `c` for Ctrl+C) · arrows · Alt+Tab · Start menu · Task Manager · Copy/Paste/Undo · Lock PC · Screen · Quality · Fit · Disconnect.

---

## Security

- **End-to-end encrypted.** Every session is TLS 1.3 between your device and the laptop, both through the relay and on direct Wi‑Fi. The relay only passes encrypted bytes along.
- **Your password never travels over the network.** The laptop stores only a PBKDF2 hash (200,000 rounds). At login, the device and the laptop each prove to the other that they know it (HMAC challenge–response). The proof is tied to the laptop's TLS certificate, so a fake relay or Wi‑Fi "man in the middle" fails the check. (This is tested: an intercepting proxy is rejected even with the correct password.)
- **IDs can't be hijacked.** The first time a laptop registers, it claims its ID with a secret only it knows. Another computer trying to use the same ID is refused.
- **Your relay is yours.** Laptops need the **relay key** to register. Phones only need the ID and password.
- After 5 wrong passwords, the laptop blocks logins for 60 seconds. The relay also limits each internet address to 30 connection attempts per minute.
- **Use a strong password.** Someone who ran a malicious relay could record a login attempt and try to guess the password offline. A long password makes that impractical.
- Settings and logs are stored in `%APPDATA%\RemoteDesk\` (`host.json`, `host.log`, and the TLS certificate). On the relay, they're in `/opt/remotedesk-relay/`.

## Troubleshooting

| Problem | Fix |
|---|---|
| Host says "Offline - can't reach relay" | Check the relay address. Check the Oracle **Ingress Rule** for TCP 443. Run `sudo systemctl status remotedesk-relay` on the VM. |
| Host says "Relay refused: Wrong relay key" | Copy the key again from `/opt/remotedesk-relay/relay.json` on the VM. |
| Phone says "Laptop … is offline" | The laptop is asleep or off, or RemoteDeskHost isn't running, or the ID is mistyped. |
| "Screen unavailable" | The laptop is locked or showing a UAC prompt. See step 3. |
| "Laptop identity check failed" | Something between you and the laptop is tampering with the connection. Don't continue on that network. |
| Laggy or blurry | Choose *Quality → Low* on mobile data or *High* on Wi‑Fi. Pick the Oracle region nearest you. |
| Wrong password after changing it | Long-press the laptop under *Recent laptops* to forget it, then reconnect. |
| Android update won't install | Uninstall the old app first (GitHub builds use a new signing key each time). |

## Project layout

```
relay/     relay_server.py (pure Python, no packages) + install_relay.sh (systemd service)
desktop/   Python: host (host_app.py, host_server.py, host_capture.py, host_inputs.py),
           Windows client (client_app.py, client_core.py), shared protocol (rdproto.py)
android/   Kotlin Android app (no third-party libraries)
.github/   GitHub Actions workflow that builds the .exe files and the .apk
PROTOCOL.md  Wire protocol, if you want to extend it
```

Ideas for later: file transfer, clipboard sync, audio, wake-on-LAN, a sign-in-screen service.
