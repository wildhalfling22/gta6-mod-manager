# GTA 6 Mod Manager

A desktop app for Windows and Linux that finds, installs and updates GTA 6 mods hosted on GitHub.

![The main window, with launchers on the left and the mods of the selected one](docs/main.png)

## Features

- Switch between launchers in the sidebar. Each keeps its own mods, profiles and settings.
- Use a mod you already have on your other launchers, without downloading it again.
- Add a mod by pasting its GitHub link, then install, update, roll back, disable or uninstall it.
- Install mods you downloaded yourself from a `.zip`, `.7z`, `.rar` or other packed file, loose files or a folder.
- Find mods you already have installed and check whether they need updates.
- Check for updates every half hour, once a day or when the app opens, and install them automatically if you want.
- Update a mod by hand if you prefer. The app compares its files with the mod's releases and notices the new version by itself.
- Skip an update you don't want, and bring it back later if you change your mind.
- Sort files into the launcher's root, `mods`, `plugins` and `scripts` folders, including launchers that use `bin/mods` and similar. You can choose where each file goes.
- Turn all mods off with one button and back on again. Mods that were off before stay off.
- Turn off single `.dll`, `.asi` or script files in a mod and keep the rest of it on.
- Save sets of mods as profiles and switch between them.
- Find the mod that crashes your game. The app turns off part of your mods at a time and asks whether it's fixed.
- Share your mod list as a small file, so a friend can install the same GitHub mods.
- Start your launcher with **Play**, with launch arguments if you need them. It tells you first if mods have updates.
- Drop files on the window to add them.
- Read each mod's release notes in the app.
- Pick an accent color.
- Update the app itself with one click when there's a new release.

The app only copies files. It never runs anything it downloads, apart from its own updates. **Play** only opens the launcher you picked.

![The window that lists mods you already have and whether they need updates](docs/find-mods.png)

## Download

Get the latest version from the [Releases page](../../releases).

- **Windows:** `GTA6ModManager.exe`. Put it anywhere and double-click it.
- **Linux:** `GTA6ModManager-x86_64.AppImage`. Make it executable and open it. **Settings > App menu** adds it to your app launcher. If your system can't open AppImages, extract `GTA6ModManager-linux.tar.gz` and run `GTA6ModManager` inside it.

Both Linux downloads are for 64-bit Intel and AMD PCs.

### If Windows says it's a virus

Windows Security sometimes flags the `.exe` with a name that ends in `!ml`, such as `Trojan:Win32/Bearfoos.A!ml`. That ending means it was a guess by machine learning, not a match with a known virus. New apps without a paid signature, packed into one file the way this one is, get this more often.

Don't turn your antivirus off. Check these first:

1. Only download the app from the [Releases page](../../releases).
2. Open PowerShell in the folder with the file and run `Get-FileHash GTA6ModManager.exe`. The result should match the `sha256` shown next to the file on the Releases page. If it doesn't, delete the file.
3. If it matches, [send the file to Microsoft](https://www.microsoft.com/wdsi/filesubmission) as incorrectly detected, so they can check it and correct the detection.

You can also [run the app from source](#run-from-source), which doesn't use the `.exe`.

## Run from source

You need Python 3.9 or newer with Tk. There is nothing else to install. To also drop files on the window, install `tkinterdnd2` with pip.

    python gta6_mod_manager.pyw

On first start, pick your launcher's main folder. Press **+** in the sidebar to add more launchers.

## Build it yourself

### Windows

1. Install [Python](https://www.python.org/downloads/) 3.9 or newer. Keep **tcl/tk and IDLE** ticked if the installer asks.
2. On this page, press **Code > Download ZIP** and extract it.
3. Double-click `build_windows.bat`.

Your app is `dist\GTA6ModManager.exe`. The script downloads PyInstaller into the `build` folder, so it adds nothing to your own Python. You can delete `build` afterwards.

### Linux

Run `./build_linux.sh`. It needs PyInstaller and [appimagetool](https://github.com/AppImage/appimagetool). The downloads are put in `dist`.

### On GitHub

The **Build** workflow in the **Actions** tab makes the Windows and Linux downloads. Press **Run workflow** to start it. If you own the repository, tick the release box to also put the files on the release for the current version. The release notes come from that version's section in [CHANGELOG.md](CHANGELOG.md).

## Icons

The app's icon is in the [icons](icons) folder as `.svg`, `.png` and `.ico`. The app and its builds draw the same icon from code, so changing these files doesn't change the app.

## Portable use

Make a folder named `GTA6ModManager-data` next to the program before you first open it, and everything is saved there. Otherwise your data is kept in:

- Windows: `%LOCALAPPDATA%\GTA6ModUpdater`
- Linux: `~/.local/share/gta6-mod-updater`

## GitHub token (optional)

A token raises GitHub's limit from 60 to 5,000 checks an hour. Add one in **Settings**, or set `GITHUB_TOKEN`. It is stored only on your computer and sent only to GitHub.

## Problems

In the app, open **Settings > Help**. It fills in a bug report or feature request for you on GitHub, and takes your token, user name, folder locations and the names of private mods out of the log first. Nothing is sent until you submit it.

You can also [write one yourself](../../issues/new/choose). Never paste your GitHub token there.

## License

[MIT](LICENSE). This project isn't affiliated with Rockstar Games.

The downloads include [7-Zip](https://github.com/ip7z/7zip) by Igor Pavlov, which opens `.7z` and `.rar` files. It's under the GNU LGPL, with the unRAR restriction for some of its code. Its license is in the `7zip` folder of the Linux download and [on GitHub](https://github.com/ip7z/7zip/blob/main/DOC/License.txt). When running from source, install 7-Zip yourself to open those files.

They also include [tkdnd](https://github.com/petasis/tkdnd) by George Petasis, from the [tkinterdnd2](https://github.com/Eliav2/tkinterdnd2) package, which lets you drop files on the window.
