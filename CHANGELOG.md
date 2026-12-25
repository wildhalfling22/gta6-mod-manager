# Changelog

Each release on GitHub gets its notes from the section with its version number.

## 0.40.1

- **Turn off single files in a mod.** Mods with more than one .dll, .asi or script file have a new button, such as **3 files**. Press it to turn files on or off without turning off the whole mod. Files you turn off stay off when the mod updates. If a new version renames a file, that file starts out on.
- **You can see what your mouse is on.** Mods, tabs, buttons and launchers light up when you point at them.
- The example for launch arguments is now `--skip-launcher --play`.

## 0.40.0

- **Several launchers.** Pick a launcher in the new bar on the left. Each one keeps its own mods, its own on and off switches and its own profiles, so you can have three mods on in VODKA and only two in Larp More Better. Press **+** to add a launcher. Your current launcher, mods and profiles carry over by themselves.
- **A new look**, with a sunset banner, tabs, a searchable mod list, and filters for mods that are on or have updates.
- Mods with an update have a **What's new** button that shows the release notes. Everything else for a mod is in its three-dot menu.
- **Use the same mod on several launchers.** Press **Add mod** and pick from the mods another launcher has, or choose **Use on other launchers** in a mod's menu. The files and your settings for the mod are copied, so nothing is downloaded again.
- **Launcher settings** has each launcher's name, icon, folders and what **Play** opens. You can also set **launch arguments** there. For games that open through Steam, set those in Steam.
- New in **Settings**: what the app does after you press **Play**, which launcher it opens on, how often it checks for updates, installing mod updates automatically (off unless you turn it on), and the accent color.
- **Find installed mods**, **Find the broken mod** and sharing your mod list are now in the **Tools** tab.

## 0.30.0

- **Turn all off** turns off every mod with one press, for example when a game update breaks something. **Turn back on** brings back the ones that were on, and leaves the rest off.
- **Profiles** save which mods are on, so you can switch between sets of mods.
- **Find broken mod** helps when your game crashes and you don't know which mod does it. It turns some mods off, you try the game and say whether it's fixed, and after a few rounds it knows which one it is. You can stop halfway, and your mods go back to how they were.
- **Share** saves your mod list as a small file. A friend can open it to install the same mods, and sees the list before anything is downloaded. Private mods and mods added from your PC are left out.
- **Play** opens your launcher, and tells you first if mods have updates. It asks which launcher you use the first time.
- Drop packed mods, files, folders or a shared list on the window to add them.
- The Settings window is smaller, so it fits on laptop screens.

## 0.20.3

- Fixed: **Add from PC** did nothing when pressed while the app was checking for updates. All the other buttons for your mods now work during a check too.
- **Add from PC** opens a small window with the choices instead of a menu. If the app is in the middle of something else, it says so.
- Checking for updates is quicker when some mods have missing files.

## 0.20.2

- Fixed: mods that come with their own installer, such as VISE, were marked **Files deleted** or **Some files deleted** after the installer moved or cleared up its files. Mods that were marked by mistake go back to normal at the next check.
- Mods you switched off in the Larp More Better launcher no longer count as deleted.

## 0.20.1

- On Larp launchers that keep their mods in `bin`, the `mods` folder in the main folder is now ignored. **Find installed mods** no longer looks there. If a mod on your list has files there, the app offers once to move them to `bin/mods`.

## 0.20.0

- New: the app checks for mod and app updates by itself every half hour, and when you come back to its window. This happens in the background without pop-ups. You can turn it off in **Settings**.
- New: **Add from PC** installs a mod you already downloaded, from a packed file, loose mod files or a folder. You can disable, update, roll back and uninstall it like any other mod.
- New: opens `.7z`, `.rar`, `.tar.zst` and other packed files as well as `.zip`, for mods from GitHub too.
- Fixed: mods went into `mods`, `plugins` and `scripts` in the main folder for Larp launchers (LarpCity and Larp More Better) instead of the ones inside `bin`, even when the mod came with its own copies of those folders. Loader files now go in `bin` too.
- If the app already put mods in the wrong folders, it offers to move them the next time you open it. Your settings files and disabled mods are kept as they are.
- Fixed: **Check for updates** now notices when a mod's files were deleted. You can reinstall the mod or take it off your list. If you only moved the files, the app follows them.

## 0.10.1

- Tests the app's own updater. Nothing else has changed since 0.10.0.

## 0.10.0

The first public version, for Windows and Linux.

### Mods
- Add a mod by pasting its GitHub link, then install, update, roll back, disable or uninstall it.
- Find mods you already have and see which ones need updates. Files that belong together are grouped.
- Choose where each file goes. Launchers that use `mods` and ones that use `bin/mods` both work.
- Skip an update, and bring it back later if you change your mind.
- Mods you update by hand are noticed, and their version is corrected for you.
- Read each mod's release notes in the app.

### App
- The app checks for its own updates and installs them with one click.
- **Settings > Help** fills in a bug report or feature request on GitHub. Tokens, user names, folder locations and the names of private mods are taken out of the log first.
- An optional GitHub token raises the limit from 60 to 5,000 checks an hour.
- On Linux, the app uses your desktop's own folder picker and can add itself to your app menu.
