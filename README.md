<div align="center">

# ☁️ TeleDrive

**Turn your Telegram account into a personal cloud drive.**

![Version](https://img.shields.io/badge/version-1.5.1-blue)
![Python](https://img.shields.io/badge/Python-3.8%2B-3776AB?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-web_app-000000?logo=flask)
![Telethon](https://img.shields.io/badge/Telethon-MTProto-26A5E4?logo=telegram&logoColor=white)

</div>

---

## ✨ Features

- 🖥️ Clean web dashboard with drag-and-drop upload
- 📁 Folders, rename, move and copy
- ⭐ Favorites and 🗑️ Trash with restore
- 👀 Preview for images, video, audio and PDF
- 📤 Upload queue with retry and cancel
- 🔐 Encryption support (needs `cryptography`)
- 👥 Multiple accounts, each with its own Telegram session

## 🚀 Quick Start

```bash
git clone https://github.com/mkhossainx/teledrive.git
cd teledrive
pip install flask telethon cryptography
python teledrive.py
```

Open **http://127.0.0.1:5000** in your browser.

1. Create the first account (it becomes the owner).
2. Get your **API ID** and **API Hash** from [my.telegram.org](https://my.telegram.org).
3. Enter them on the setup page.
4. Connect your Telegram number.

## ⚙️ Configuration

| Variable | Default | Purpose |
|---|---|---|
| `TG_API_ID` / `TG_API_HASH` | none | Telegram API credentials |
| `TELEDRIVE_HOST` | `127.0.0.1` | Bind address |
| `TELEDRIVE_PORT` | `5000` | Port |
| `TELEDRIVE_DATA` | `data` | Data directory |
| `TELEDRIVE_COOKIE_SECURE` | `false` | Enable when serving over HTTPS |
| `TELEDRIVE_DEBUG` | `false` | Debug mode (keep off in production) |

## 🔒 Security

- **Never commit** `data/` or `api.txt`. They hold your sessions and credentials.
- Add them to `.gitignore`:

```gitignore
data/
api.txt
__pycache__/
```

- Use HTTPS if you expose the app to the internet.

## ⚠️ Disclaimer

This is an unofficial project, not affiliated with Telegram. Use it in line with Telegram's Terms of Service.

---

<div align="center">

### 👨‍💻 Developed by **Mk** · **BIZ FACTORY**

[![Telegram](https://img.shields.io/badge/Telegram-@bizft-26A5E4?logo=telegram&logoColor=white)](https://t.me/bizft)
[![GitHub](https://img.shields.io/badge/GitHub-@mkhossainx-181717?logo=github)](https://github.com/mkhossainx)

⭐ **Star this repo if you like it!**

</div>
