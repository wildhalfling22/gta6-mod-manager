# GTA 6 Mod Manager

A desktop app for Windows and Linux that finds, installs and updates GTA 6 mods hosted on GitHub.

![The main window, with launchers on the left and the mods of the selected one](docs/main.png)

## Features

**Launchers**

- Switch between launchers in the sidebar. Each one keeps its own mods, its own on and off switches and its own profiles.
- Use a mod you already have on your other launchers. Its files and your settings are copied, so nothing is downloaded again.
- Give each launcher a name, an icon and launch arguments, and choose where its mods go. Launchers that use `bin/mods` and similar folders are recognized.
- Press **Play** to start the launcher. It tells you first if mods have updates.

**Mods**

- Add a mod by pasting its GitHub link, or from a `.zip`, `.7z`, `.rar` or other packed file, loose files or a folder on your PC. You can also drop files on the window.
- Turn mods on and off with a switch, or all of them with one button.
- Save sets of mods as profiles and switch between them.
- Roll back, reinstall, skip an update or uninstall from a mod's three-dot menu.

**Updates**

- Check for updates every half hour, once a day or when the app opens. The app can also install them by itself, which is off unless you turn it on.
- Read what's new before you update a mod.
- Update a mod by hand if you prefer. The app compares its files with the mod's releases and notices the new version by itself.
- Update the app itself with one click when there's a new release.

**Tools**

- Find mods you already have installed and check whether they need updates.
- Find the mod that crashes your game. The app turns off part of your mods at a time and asks whether it's fixed.
- Share your mod list as a small file, so a friend can install the same GitHub mods.

The app only copies files. It never runs anything it downloads, apart from its own updates. **Play** only opens the launcher you picked.

## Screenshots

The mods in these pictures are made up.

| What's new in an update | Adding mods from another launcher |
| --- | --- |
| ![The release notes of a mod with an update](docs/whats-new.png) | ![Picking mods that another launcher already has](docs/add-from-launcher.png) |
| **Launcher settings** | **Finding mods you already have** |
| ![A launcher's name, icon, folders and launch arguments](docs/launcher-settings.png) | ![The window that lists mods you already have and whether they need updates](docs/find-mods.png) |

## Download

Get the latest version from the [Releases page](../../releases).

- **Windows:** `GTA6ModManager.exe`. Put it anywhere and double-click it.
- **Linux:** `GTA6ModManager-x86_64.AppImage`. Make it executable and open it. **Settings > App menu** adds it to your app launcher. If your system can't open AppImages, extract `GTA6ModManager-linux.tar.gz` and run `GTA6ModManager` inside it.

Both Linux downloads are for 64-bit Intel and AMD PCs.

## Run from source

You need Python 3.9 or newer with Tk. There is nothing else to install. To also drop files on the window, install `tkinterdnd2` with pip.

    python gta6_mod_manager.pyw

On first start, pick your launcher's main folder. Press **+** in the sidebar to add more launchers.

## Several launchers

Press **+** in the sidebar and pick the launcher's main folder. Then press **Add mod** to pick from the mods your other launchers have, or open **Tools** and use **Find installed mods**.

Launch arguments are in the **Launcher settings** tab. If **Play** opens a `steam://` address, set them in Steam instead: right-click the game, choose **Properties** and fill in **Launch options**.

Removing a launcher only takes it off the app. Its files stay, and its mods and profiles come back if you add the folder again.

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
