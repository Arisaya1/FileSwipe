# FileSwipe

Swipe through the biggest files on your PC like a dating app. Swipe right to keep a file, left to queue it for deletion. Nothing is deleted until you check the queue and confirm.

![Setup screen](docs/welcome.png)

## Setup (Windows, about 5 minutes)

### 1. Get FileSwipe
Download **[FileSwipe.exe](https://github.com/Arisaya1/FileSwipe/releases/latest/download/FileSwipe.exe)** from the [latest release](https://github.com/Arisaya1/FileSwipe/releases/latest). There's nothing to install.

### 2. Get your file list from WizTree
FileSwipe doesn't scan your drive itself. It reads a list made by **WizTree**, a free disk scanner.

1. Download WizTree from [diskanalyzer.com](https://diskanalyzer.com/) and open it.
2. Pick your drive (usually `C:`) and click **Scan**.
3. Go to **File → Export to CSV** and save the file somewhere easy to find, like Downloads.

### 3. Open FileSwipe
Double-click `FileSwipe.exe`.

> **Windows might say "Windows protected your PC".** That message shows up for any app without a paid code-signing certificate. Click **More info**, then **Run anyway**.

A black window opens. Leave it open while you use FileSwipe, because closing it stops the app. Your browser then opens FileSwipe. If it doesn't, go to http://127.0.0.1:8790.

### 4. Follow the setup
The first launch walks you through 5 short steps. The AI step is **optional**. Click **Skip AI** if you don't have an OpenRouter key, and everything else still works.

Then drop in your WizTree CSV and start swiping.

### To close it
Close the black window.

## How to use it

| Action | What it does |
|---|---|
| Swipe right, ♥, or **→** | Keep the file |
| Swipe left or **←** | Add it to the delete queue |
| **Z** | Undo your last swipe |
| **O** | Show the file in File Explorer |
| Finish → review queue | See everything you queued, take out anything you changed your mind on, then delete |

On the review screen, tick **Move to the Recycle Bin instead** if you want to be able to get files back. Without it, files are deleted permanently.

## Safety
- Windows, Program Files, system folders, registry files and FileSwipe's own files are hidden and can never be deleted.
- A built-in **never-delete list** hides files you can't get back or that Windows needs. FileSwipe refuses to delete them even if they somehow end up in the queue. It covers:
  - the page file, hibernation file and boot files
  - your Windows account registry files
  - WSL and Docker disks
  - password databases (`.kdbx`), Outlook archives (`.pst`) and BitLocker recovery keys
  - SSH and encryption keys, certificates and app signing keys
  - crypto wallets and saved browser passwords
  - anything inside `.git`, `.ssh`, `System32`, `WinSxS` or `WindowsApps`

  The list is in `server.py` (`NEVER_DELETE_*`) and can't be turned off in the app.
- Nothing is deleted while you swipe. Only the final review screen deletes anything, and it asks "Are you sure?" first.
- The app only runs on your own PC (`127.0.0.1`) and blocks requests from websites.

## AI summaries (optional)
With an [OpenRouter key](https://openrouter.ai/keys), each card tells you what the file is and whether it's safe to delete. You can add or remove the key any time in **Settings (⚙)**.

When AI is on, file **names, paths, sizes and dates** are sent to OpenRouter. File **contents never are**. The key is saved in plain text on your PC.

## Where your data is saved
`%LOCALAPPDATA%\FileSwipe` (paste that into the File Explorer address bar). Delete that folder to fully reset the app.

## Problems?
| Problem | Fix |
|---|---|
| Browser didn't open | Go to http://127.0.0.1:8790. If that port was busy, the black window shows the address it used (8791 to 8799). |
| "That doesn't look like a WizTree CSV" | Export from WizTree with **File → Export to CSV**, not any other format |
| No cards show up | Lower the minimum file size on the import screen |
| A file won't delete | It's in use. Close the app that owns it and try again |

---

## Running from source (optional)
Needs Python 3.9+ and nothing else. It only uses the standard library.

```
python server.py                        # opens the browser
python server.py --port 9000 --no-browser
```

Or double-click `FileSwipe.bat`. Running from source keeps data in `./data`.

Environment overrides: `OPENROUTER_API_KEY`, `FILESWIPE_MODEL`, `FILESWIPE_SECOND_MODEL`, `FILESWIPE_PORT`, `FILESWIPE_DATA`.

### Run the tests
```
python -m unittest discover tests
```

### Build the .exe
```
pip install pyinstaller
pyinstaller --onefile --name FileSwipe --add-data "index.html;." server.py
```

## License
MIT
