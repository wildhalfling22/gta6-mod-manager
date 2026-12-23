# GTA 6 Mod Manager

A desktop app for Windows and Linux that finds, installs and updates GTA 6 mods hosted on GitHub.

Current version: 0.10.0

## Features

- Add a mod by pasting its GitHub link, then install, update, roll back, disable or uninstall it.
- Find mods you already have installed and check whether they need updates.
- Sort files into the launcher's root, `mods`, `plugins` and `scripts` folders, including launchers that use `bin/mods` and similar. You can choose where each file goes.
- Read each mod's release notes in the app.

The app only copies files. It never runs anything it downloads.

## Run from source

You need Python 3.9 or newer with Tk. There is nothing else to install.

    python gta6_mod_manager.pyw

On first start, pick your launcher's main folder.

## Portable use

Make a folder named `GTA6ModManager-data` next to the program before you first open it, and everything is saved there. Otherwise your data is kept in:

- Windows: `%LOCALAPPDATA%\GTA6ModUpdater`
- Linux: `~/.local/share/gta6-mod-updater`

## GitHub token (optional)

A token raises GitHub's limit from 60 to 5,000 checks an hour. Add one in **Settings**, or set `GITHUB_TOKEN`. It is stored only on your computer and sent only to GitHub.
