# Athanor

**Version:** 1.3.0
**Last Updated:** December 22, 2026

Athanor is a set of six assembly and construction tools for Autodesk Fusion. It is named after the
alchemist's furnace, where one substance was turned into another.

Step-by-step instructions for every tool are in the **[user guide](GUIDE.md)**.

| Tool | Where | What it does |
|---|---|---|
| **Petrify** | Solid > Modify | Turns the visible assembly into one solid body, in a new design (recommended for larger assemblies; your design is left unchanged) or a new component. Internal cavities are filled and the material density is tuned so the body weighs what the assembly weighs (or a mass you type). With Keep colors on, each face keeps the color of the part it came from. Fill = Gutted instead keeps only the parts seen from outside, as they are, in a new design: a STEP for a customer with no internals, in minutes; Heavy parts keeps, blocks out or leaves out modelled threads and dense vendor parts. On a single-body design it fills that body's cavities in place. One undo step. |
| **Say Mass** | Solid > Modify | Gives the selected bodies a target mass by tuning a copy of their material's density. |
| **Supplant** | Solid > Assemble | Replaces one component with another. Lists every joint and constraint on the original; you pick the matching face or edge on the replacement in the viewport, and Supplant rebuilds them all on the replacement and removes the original. Can repeat the same picks on every other instance. One undo step. |
| **Proliferate** | Solid > Assemble | Duplicates a jointed component onto matching joint origins (with *Select similar* to find matching holes by diameter), or duplicates a constrained component with its constraints, where each constraint keeps a constant reference or takes a new one per copy. One undo step. |
| **Groma** | Solid > Construct | Construction planes, axes and points the Creo way, named after the Roman surveyor's staff. Pick up to three references (faces, edges, vertices, sketch geometry, construction geometry, cylinders, circle centres) and say how the datum relates to each: Through, Offset, Parallel, Normal, Angle, Tangent, Midplane, Center, On. Any combination that fully defines it works, with a live preview; where Fusion has no single feature for it, Groma builds it from hidden helpers grouped in the timeline, so it stays parametric. One undo step. |
| **Raise As Fastener** | Solid > Insert | Turns one of your own parts into a real Fusion fastener (listed under Fasteners in the browser). Bodies, materials and colours go into a new fastener file in a hub folder you choose. In an assembly every instance is swapped for it, with joints and constraints kept, and the old part file is renamed _OLD; a part on its own opens the fastener and retires the original as _OLD (optionally to the trash). |

## Install

1. Download `Athanor-X.Y.Z.zip` from the [latest release](https://github.com/Danecca-Ltd/Athanor/releases/latest).
2. Unzip it. It holds the `Athanor.bundle` folder and `Athanor Help.html` (the user guide).
3. Close Fusion.
4. Copy the `Athanor.bundle` folder into the Fusion add-ins folder:
   - Windows: `%APPDATA%\Autodesk\ApplicationPlugins\`
     (paste that into File Explorer's address bar; create `ApplicationPlugins` if it isn't there)
   - macOS: `~/Library/Application Support/Autodesk/ApplicationPlugins/`
     (in Finder: Go > Go to Folder…)
5. Start Fusion. The tools appear in the Design workspace's Solid tab: Petrify and Say Mass in Modify,
   Supplant and Proliferate in Assemble, Groma in Construct, Raise As Fastener in Insert.
6. If a button is missing, open **Utilities > Add-Ins > Scripts and Add-Ins**, find Athanor, click
   **Run** and tick **Run on Startup**.

Later versions install themselves (see Updates below). To uninstall, close Fusion and delete
`Athanor.bundle` from the add-ins folder.

**How to use the tools:** see the [user guide](GUIDE.md).

## Install with a script or an AI agent

Everything an automated installer needs:

- **Result:** the folder `Athanor.bundle` (from the release zip) sits directly inside Fusion's add-ins folder,
  so `<add-ins folder>/Athanor.bundle/Contents/Athanor.py` exists.
- **Add-ins folder:** Windows `%APPDATA%\Autodesk\ApplicationPlugins` ·
  macOS `~/Library/Application Support/Autodesk/ApplicationPlugins`. Create it if missing.
- **Source:** the `Athanor-X.Y.Z.zip` asset of the latest GitHub release
  (`https://api.github.com/repos/Danecca-Ltd/Athanor/releases/latest`). No sign-in or token is needed.
- **Replace, don't merge:** delete an existing `Athanor.bundle` before copying the new one.
- **Fusion:** close it first if you can. If it is running, the install still works; restart Fusion to load it.
- **Check:** the version in `Athanor.bundle/Contents/Athanor.manifest` matches the release. After Fusion
  starts, Athanor is listed under Utilities > Add-Ins > Scripts and Add-Ins.
- Don't edit files inside the bundle and don't install from a clone of this repository: a bundle inside a
  git working copy never updates itself. Later versions install themselves on Fusion start.

**Windows (PowerShell):**

```powershell
$ErrorActionPreference = 'Stop'
$dest  = Join-Path $env:APPDATA 'Autodesk\ApplicationPlugins'
$rel   = Invoke-RestMethod -Uri 'https://api.github.com/repos/Danecca-Ltd/Athanor/releases/latest' -Headers @{ 'User-Agent' = 'athanor-install' }
$asset = $rel.assets | Where-Object { $_.name -like 'Athanor-*.zip' } | Select-Object -First 1
$zip   = Join-Path $env:TEMP $asset.name
$work  = Join-Path $env:TEMP 'athanor-install'
Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zip -UseBasicParsing
if (Test-Path $work) { Remove-Item -Recurse -Force $work }
Expand-Archive -Path $zip -DestinationPath $work
New-Item -ItemType Directory -Force -Path $dest | Out-Null
if (Test-Path (Join-Path $dest 'Athanor.bundle')) { Remove-Item -Recurse -Force (Join-Path $dest 'Athanor.bundle') }
Copy-Item -Recurse -Path (Join-Path $work 'Athanor.bundle') -Destination $dest
Remove-Item -Recurse -Force $work, $zip
Select-String -Path (Join-Path $dest 'Athanor.bundle\Contents\Athanor.manifest') -Pattern '"version"'
```

**macOS (Terminal):**

```bash
set -e
DEST="$HOME/Library/Application Support/Autodesk/ApplicationPlugins"
URL=$(curl -fsSL -H "User-Agent: athanor-install" https://api.github.com/repos/Danecca-Ltd/Athanor/releases/latest \
  | grep -o '"browser_download_url": *"[^"]*Athanor-[^"]*\.zip"' | head -1 | sed 's/.*"\(https[^"]*\)"/\1/')
WORK="$(mktemp -d)"
curl -fsSL -o "$WORK/athanor.zip" "$URL"
unzip -q "$WORK/athanor.zip" -d "$WORK"
mkdir -p "$DEST"
rm -rf "$DEST/Athanor.bundle"
cp -R "$WORK/Athanor.bundle" "$DEST/"
rm -rf "$WORK"
grep '"version"' "$DEST/Athanor.bundle/Contents/Athanor.manifest"
```

**Uninstall:** close Fusion and delete `Athanor.bundle` from the add-ins folder.

## Updates

Athanor checks this repository's tags each time Fusion starts (in the background). If a newer `vX.Y.Z`
tag exists, it downloads that tag, swaps the new `Athanor.bundle` in, and asks the user to restart Fusion.
A bundle inside a git working copy, or with a file named `NO_AUTOUPDATE` in it, is never updated.

**To release:** bump the version in `Contents/Athanor.py` (`ATHANOR_VERSION`), `Contents/Athanor.manifest`
and `PackageContents.xml` (twice), add a CHANGELOG entry, commit, then tag and push:

```
git tag v1.3.0
git push origin master v1.3.0
```

## Layout

```
Athanor.bundle/
  PackageContents.xml
  Contents/
    Athanor.py          entry point: loads and registers the six tools, starts the updater
    updater.py          update check and install on Fusion start
    Athanor.manifest
    petrify/            Petrify and Say Mass
    supplant/           Supplant
    proliferate/        Proliferate
    groma/              Groma
    raise_fastener/     Raise As Fastener (donor/donor.f3d is the blank fastener file it starts from)
```

## License

Public domain ([The Unlicense](LICENSE)). Use, change, share or sell Athanor however you like, with or without
credit. It comes with no warranty.
