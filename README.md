# ATVLoader
Sideload to your AppleTV Device Locally with a Windows PC! NO MAC NO XCODE

## Requirements
- Windows 10/11
- Python 3.10+ (https://python.org — **check "Add to PATH"** during install)
- **Microsoft C++ Build Tools** — required for compiling some Python dependencies
  - Download from https://visualstudio.microsoft.com/visual-cpp-build-tools/
  - During install, select **"Desktop development with C++"**
- Apple TV on the same WiFi network as your PC
- **Your own signing certificate (.p12) and provisioning profile (.mobileprovision)** — see below

## ⚠️ You Need Your Own Certificate

ATVLoader does **not** include a signing certificate. You must provide:

| Item | What it is | Where to get it |
|------|-----------|----------------|
| tvOS .ipa | The app you want to install | Build one or obtain a decrypted IPA |
| .p12 certificate | Your Apple signing identity | [Apple Developer Portal](https://developer.apple.com) ($99/yr) or a signing service |
| .mobileprovision | Provisioning profile linked to your cert + Apple TV UDID | Apple Developer Portal — register your Apple TV's UDID first |

Without a paid Apple Developer account (or equivalent signing service), you cannot sign apps.

## First Time Setup

1. Install Python 3.10+ and Microsoft C++ Build Tools (see Requirements above)
2. Download the release zip and extract to a folder
3. Run `SETUP_DEPS.bat` (installs pymobiledevice3 and other dependencies)

## Usage

1. **Run ATVLoader.exe as Administrator** (right-click → Run as administrator)
   - ⚠️ Admin is **required** for the tunnel step — it will fail otherwise
2. **Select IPA** — pick your tvOS app file
3. **Sign** — load your .p12 certificate + provisioning profile, enter password if any, click Sign
4. **Connect Apple TV:**
   - Click **Scan** to find your Apple TV on the network
   - Select it from the dropdown
   - Click **Pair** — **you need to pair every session** (enter the 6-digit PIN from your TV). Re-pairing overwrites the old one, no duplicates.
   - Click **Start Tunnel** (requires admin privileges) — automatically retries up to 3 times if it fails
5. **Install** — pushes the signed app to your Apple TV

## Troubleshooting

### QUIC Protocol Error during tunnel
The tunnel auto-retries up to 3 times, but if it still fails:
1. Make sure you are running ATVLoader **as Administrator**
2. Re-scan for your Apple TV (it changes ports frequently)
3. Re-pair the device (click Pair again — you should do this every session anyway)
4. Then try Start Tunnel again
5. If it persists, restart both your PC and Apple TV, and make sure they're on the same network

### Tunnel times out / fails
- You **must** run as Administrator
- Ensure your firewall isn't blocking Python or pymobiledevice3
- Try disabling VPN if you have one active

### Apple TV not found during Scan
- Verify Apple TV and PC are on the same WiFi/subnet
- On Apple TV: Settings → Remotes and Devices → Remote App and Devices (must be enabled)
- Try increasing scan timeout or scanning again

### Pairing fails
- Make sure you enter the PIN promptly when it appears on the TV
- If pairing keeps failing, unpair from Apple TV settings and try again

## Notes

- **Pair every session** — the Apple TV connection is not persistent. Each time you open ATVLoader: Scan → Pair → Tunnel → Install. Re-pairing just overwrites the old one, it won't cause issues.
- The tunnel has auto-retry (up to 3 attempts) — if it fails, it will kill stale processes and try again automatically
- Everything runs locally — no data is sent to external servers
- Signed IPAs are saved to `~/ATVLoader/` by default

## Credits

- Signing: [zsign](https://github.com/zhlynn/zsign) (MIT License)
- Device communication: [pymobiledevice3](https://github.com/doronz88/pymobiledevice3) (GPL 3.0)

## License

GPL 3.0
