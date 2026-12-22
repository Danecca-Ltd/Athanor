# Athanor

**Version:** 1.1.0
**Last Updated:** December 22, 2026

Athanor is a set of five assembly and construction tools for Autodesk Fusion. It is named after the
alchemist's furnace, where one substance was turned into another.

| Tool | Where | What it does |
|---|---|---|
| **Petrify** | Solid > Modify | Turns the visible assembly into one solid body in a new component. Internal cavities are filled and the material density is tuned so the body weighs what the assembly weighs (or a mass you type). With Keep colors on, each face keeps the color of the part it came from. With Delete source bodies and clear timeline on, the design becomes just the petrified body, with a clear timeline. On a single-body design it fills that body's cavities in place. One undo step. |
| **Say Mass** | Solid > Modify | Gives the selected bodies a target mass by tuning a copy of their material's density. |
| **Supplant** | Solid > Assemble | Replaces one component with another. Lists every joint and constraint on the original; you pick the matching face or edge on the replacement in the viewport, and Supplant rebuilds them all on the replacement and removes the original. One undo step. |
| **Proliferate** | Solid > Assemble | Duplicates a jointed component onto matching joint origins (with *Select similar* to find matching holes by diameter), or duplicates a constrained component with its constraints, where each constraint keeps a constant reference or takes a new one per copy. One undo step. |
| **Groma** | Solid > Construct | Construction planes, axes and points the Creo way, named after the Roman surveyor's staff. Pick up to three references (faces, edges, vertices, sketch geometry, construction geometry, cylinders, circle centres) and say how the datum relates to each: Through, Offset, Parallel, Normal, Angle, Tangent, Midplane, Center, On. Any combination that fully defines it works, with a live preview; where Fusion has no single feature for it, Groma builds it from hidden helpers grouped in the timeline, so it stays parametric. One undo step. |

## Install

1. Close Fusion.
2. Copy `Athanor.bundle` into the Fusion add-ins folder:
   - Windows: `%APPDATA%\Autodesk\ApplicationPlugins\`
   - macOS: `~/Library/Application Support/Autodesk/ApplicationPlugins/`
3. Start Fusion. The tools appear in the Solid workspace's Modify, Assemble and Construct panels.

## Layout

```
Athanor.bundle/
  PackageContents.xml
  Contents/
    Athanor.py          entry point: loads and registers the five tools
    Athanor.manifest
    petrify/            Petrify and Say Mass
    supplant/           Supplant
    proliferate/        Proliferate
    groma/              Groma
```

The tool code is taken from Danecca's internal ConFusion suite (v4.10.0). The command IDs are
unchanged, so Athanor and ConFusion must not be installed together.
