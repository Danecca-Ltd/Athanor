# Changelog

## [v1.3.0] - 2026-12-23 - Petrify 2.4.0: Gutted, Heavy parts, results in a new design

- Petrify **Fill = Gutted (outside parts only)** (from ConFusion 4.13.0): keeps just the parts
  that can be seen from outside, copied as they are with their colours, and leaves everything inside
  out. No union and no fill, so it takes minutes on big assemblies. Made for a STEP for a customer
  with no internals. Visibility is worked out by drawing the part meshes from 26 directions in
  background processes.
- **Heavy parts** (Gutted): parts with modelled threads or dense vendor geometry, which make a STEP
  huge, can be kept, replaced with plain blocks, or left out. The summary lists them.
- Gutted always puts its result in a new, unsaved design; your design is not changed. One material,
  tuned to the original mass (or a mass you type), and the centre-of-mass point as in the other modes.
- New option **Put the result in a new design** for sealed and envelope fill, on by default and
  remembered; recommended for larger assemblies, where adding the result to the assembly makes
  Fusion recompute it. Off: the result goes into a new component as before.
- **Delete source bodies and clear timeline** is removed: the new-design option does its job.

## [v1.2.0] - 2026-12-22 - Raise As Fastener; Supplant swaps every instance; automatic updates

- New tool **Raise As Fastener** in Solid > Insert (from ConFusion 4.11.0): turns one of your own
  parts into a real Fusion fastener, listed under Fasteners in the browser. Bodies, materials and
  colours are copied into a new fastener file in a hub folder you choose (remembered). In an
  assembly every instance is swapped for it with its joints and constraints, flips corrected
  automatically, and the old part file renamed `_OLD`. A part on its own opens the fastener and
  retires the original as `_OLD`, or to the trash if nothing else uses it. A same-name fastener
  already in the folder can be reused instead.
- **Supplant:** *Also swap the other N instances* repeats your picks on every other instance and
  checks each lands where it should. Joints between other parts that only sit inside the replaced
  part (a nut on a screw) are no longer taken as its joints. Names of rebuilt joints, constraints
  and constraint sets are kept.
- **Automatic updates:** on each Fusion start Athanor checks github.com/Danecca-Ltd/Athanor in the
  background, installs a newer version if there is one, and asks you to restart Fusion.

## [v1.1.0] - 2026-12-22 - Groma: Creo-style construction planes, axes and points

- New tool **Groma** in Solid > Construct (from ConFusion 4.10.0). Pick up to three references and
  say how the plane, axis or point relates to each, the way Creo does: Through, Offset, Parallel,
  Normal, Angle, Tangent, Midplane, Center, On. Any combination that fully defines the datum works,
  with a live preview and a note saying what is missing or which reference disagrees.
- Everything stays parametric: where Fusion has no single feature for the combination, Groma builds
  hidden helpers and groups them with the result in the timeline. One undo step.
- Positions along an edge are real lengths in the model's units, from either end. Circle centres
  work as points (an axis through two hole centres). The palette stays live while picking.
- Supplant and Proliferate icons slightly brighter, to sit with Petrify and Say Mass.

## [v1.0.3] - 2026-12-15 - Petrify 2.3.0: much faster on big assemblies

- Petrify: new **Skin only (faster)** Envelope option (off by default). Only the parts the
  envelope rays see from outside are united; the fill stands in for everything inside. On big
  assemblies this cuts the union from hours to minutes. A small outside part that no ray hits
  can be left out; a finer Detail hits more of them.
- Petrify: without Skin only, envelope runs skip every part that lies wholly inside the fill,
  and unite the rest pair by pair instead of one at a time.
- Petrify: the dialog shows an **estimated time** for the chosen options, learned from each run.
- Petrify: a group of parts that won't join the rest is split and its parts tried one by one,
  instead of all being left out. Every union is checked to still be one solid.
- Petrify: colors are matched much faster.
- Petrify: Fusion no longer shows "Not responding" while Petrify opens or works through large
  assemblies.
- Petrify: if the model's materials are denser than anything real, Petrify says so before
  running and suggests Say Mass afterwards (information only).
- Petrify: fixed false "Could not place" warnings for parts rotated at odd angles.

## [v1.0.2] - 2026-12-10 - Supplant timeline order, Mac paths

- Supplant moves new joints and constraints between sub-components to their earliest
  timeline position (they were left at the end).
- Mac: Supplant and Proliferate panels load their pages through a properly formed file URL
  (the Mac plug-in folder, "Application Support", contains a space), and the Supplant page
  path matches the folder's case. Help text names Cmd alongside Ctrl.

## [v1.0.1] - 2026-12-08 - Petrify keeps colors, can clear the design

- Petrify 2.1.0: new **Keep colors** option (on by default). Each face of the petrified body
  takes the appearance of the part face it came from, including face colors from imported
  STEP models. Faces with no source part (filled cavities, envelope fill) show the color
  covering the most area. Assembly mode only.
- Petrify 2.2.0: new **Delete source bodies and clear timeline** option (off by default,
  remembered once ticked). After petrifying, the design becomes the petrified body alone in
  the root component, with source components, joints, sketches and construction geometry
  deleted and the timeline cleared to one Base Feature. Assembly mode only.
- Proliferate (Duplicate With Constraints): a varied reference can now be on the source
  component itself, so a copy can be placed against the original, e.g. back to back.
- Proliferate (Duplicate With Constraints): copies can attach to earlier copies (pick on an
  earlier copy's preview). Picking goes copy by copy, each finished copy is previewed straight
  away so the next one can attach to it, and Preview/Create only rebuild what changed.
- Proliferate (Duplicate With Constraints): a copy Fusion can't solve is reported as a problem
  and picking stops, instead of the copy being placed somewhere wrong. If another constraint set
  in the design is already in conflict (which blocks new ones too), the message names it.
- Supplant finds joints and constraints on sub-components inside the original, and accepts
  picks on the replacement's sub-components.
- Supplant: clear a single pick or all picks, and closing the panel without executing removes
  the preview and puts the replacement back where it was.

## [v1.0.0] - 2026-12-03 - First release

- Athanor bundles four tools taken from ConFusion v4.3.2: Petrify (2.0.1), Say Mass,
  Supplant and Proliferate, including Duplicate With Constraints, Select similar and
  single undo steps.
