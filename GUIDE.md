# Athanor user guide

Athanor adds six tools to Autodesk Fusion's **Design** workspace, **Solid** tab. They are for heavy,
repetitive assembly work: simplifying a model, setting its mass, swapping parts, placing many copies,
building construction geometry and turning your own parts into fasteners.

| Tool | Where | In one line |
|---|---|---|
| [Petrify](#petrify) | Solid > Modify | Turn an assembly into one solid body with the same mass. |
| [Say Mass](#say-mass) | Solid > Modify | Give bodies a mass you type in. |
| [Supplant](#supplant) | Solid > Assemble | Replace a component and carry its joints and constraints across. |
| [Proliferate](#proliferate) | Solid > Assemble | Place many copies of a component on matching joints or constraints. |
| [Groma](#groma) | Solid > Construct | Construction planes, axes and points from up to three references, the Creo way. |
| [Raise As Fastener](#raise-as-fastener) | Solid > Insert | Turn one of your own parts into a Fusion fastener and swap it in. |

To install, see the [README](README.md#install). The same guide ships in the zip as `Athanor Help.html`.

---

## Petrify

*Solid > Modify > Petrify*

Turns the visible assembly into a single solid body that keeps its outside shape and weight. With **Put
the result in a new design** ticked (the default) your design is left unchanged; otherwise the result is a
new component in it and the whole run is one undo step.

1. Show the bodies you want included and hide anything you don't.
2. Run Petrify. Under **Mass**, choose **Inherit from model** (the assembly's own mass) or **Set manually**
   and type a mass.
3. Choose the fill mode:
   - **Sealed cavities only** fills only closed internal voids. Holes, pockets and gaps that reach the
     outside stay open.
   - **Envelope (fill all internals)** also fills spaces enclosed along X, Y and Z, even if they are open
     to the outside, for a simpler block-like shape. **Detail** and **Wall thickness** control how fine the
     envelope is. Parts that lie wholly inside the fill are skipped, which saves a lot of time on big
     assemblies.
   - **Gutted (outside parts only)** doesn't make one body at all: it keeps the parts that can be seen from
     outside, copied as they are with their colors, and leaves everything inside out. Made for a STEP for a
     customer with no internals; minutes even on assemblies with thousands of parts. **Detail** sets how
     small a part can be and still count as seen. **Heavy parts** decides what happens to parts with
     modelled threads or dense vendor geometry, which make a STEP huge: keep them, replace them with plain
     blocks, or leave them out. The result always goes into a new design, with one material tuned to the
     mass. Parts that show through vents or openings count as outside.
4. For a very large assembly, tick **Skin only (faster)** (Envelope only). Only the parts the envelope sees
   from outside are united and the fill stands in for the rest, which can cut hours to minutes. A small
   outside part that no ray happens to hit (a screw head, a small connector) can be left out; a finer
   **Detail** hits more of them.
5. The dialog shows an **estimated time** for the chosen options. It is a rough guide that improves with
   every run.
6. Leave **Keep colors** ticked to give each face of the result the color of the part it came from. Filled
   cavities and envelope faces take the most common color.
7. Optionally tick **Copy center of mass** to add a *Center of mass* construction point.
8. Leave **Put the result in a new design** ticked (recommended for larger assemblies: adding the result to
   a big assembly makes Fusion recompute it, which can take a long time). The result opens as a new,
   unsaved design, ready to save or export as STEP. Untick it to get a new component in your design
   instead. The choice is remembered.
9. Click **OK**. The result is one body, *&lt;name&gt; petrified*, with its own material whose density is
   set so the body weighs exactly the target mass.

**Single-body mode:** if exactly one solid body is visible (for example a petrified body with its source
parts hidden), Petrify fills that body's cavities in place and keeps its mass.

Logs are written to `Documents/Petrify logs`.

## Say Mass

*Solid > Modify > Say Mass*

1. Select one or more bodies.
2. Type the mass they should have.
3. Click **OK**. The bodies get a copy of their material with the density adjusted to hit that mass.

Useful for bought-in parts, simplified models and placeholders whose real weight you know.

## Supplant

*Solid > Assemble > Supplant*

Replaces one component with another and rebuilds all its joints and constraints on the replacement.

1. Insert the replacement component into the design.
2. Run Supplant. Select the **original** and the **replacement**, then click **OK**.
3. A panel lists every joint and constraint on the original. Click a row to highlight its geometry on the
   original.
4. Click **Pick** on a row, then click the matching face or edge on the replacement in the viewport. Press
   **Esc** to cancel a pick.
5. Use the preview toggle to check the result as you go. Angle constraints are carried across too. Click
   **✕** on a matched row to clear that pick, or **Clear all** to start over.
6. If the original has other instances, tick **Also swap the other N instances**. Your picks are repeated
   on every other instance at the top level of the assembly; each replacement is checked to land where it
   should and wrong flips are corrected. Instances whose joints differ from the first one are left alone
   and listed.
7. When every row is matched, click **Execute Supplant**. Joints and constraints are rebuilt on the
   replacement and the original is removed.

Joints and constraints on sub-components inside the original are found too, and faces on the replacement's
sub-components can be picked. Closing the panel without executing removes the preview and puts the
replacement back where it was. The whole replacement is one undo step.

## Proliferate

*Solid > Assemble > Proliferate*

Places copies of a component in many positions at once, in two modes.

### Joint mode

1. Select a component that already has a joint, for example a screw jointed into a hole.
2. Pick the target holes or edges in the viewport, or tick **Select similar** to find all matching holes
   automatically. Untick any matches you don't want.
3. Use **Flip direction** if the copies face the wrong way, and the preview to check placement.
4. Click **OK**. A jointed copy is placed at each target, as one undo step.

**Select similar** only accepts holes with the same diameter as the reference, within ±0.05 mm. It tells
real bores apart from countersink and chamfer edges, so fasteners only land in holes they fit.

### Duplicate With Constraints mode

For components held in place by assembly constraints rather than joints.

1. Select the constrained component and set **Duplicate using** to **Constraints**. A panel opens with one
   column per constraint.
2. Set each column to **Constant** (every copy uses the same reference) or **Varies** (each copy gets a new
   reference).
3. Click **Pick ▶** (or a Varies column's header to choose where to start), then click each copy's
   references in the viewport. Picking goes copy by copy: every varied reference of copy 1, then copy 2,
   and so on. Each finished copy is previewed straight away, and a later copy can be attached to it by
   picking on that preview (for example a row of parts, each back to back with the previous one). Press
   **Esc** to finish picking. **+ Copy** adds a row. A reference can be on the original component itself;
   if a copy lands on the wrong side, use its **Flip** toggle. Each pick must be the same kind of geometry
   as the original reference (a face, an edge or axis, or a point).
4. Or click **≈ Similar** in a column header to find matching references automatically:
   - Holes and cylinders match by diameter (±0.05 mm).
   - Other faces match by direction, area, and width and height, each within 20%.
   - The first column used creates the rows, nearest first. Later columns are paired with the existing
     rows automatically.

   Remove any copies you don't want with **✕**.
5. Click **Preview** whenever you want to see the copies, then **Create copies**. Everything is created as
   one undo step.

## Groma

*Solid > Construct > Groma*

Makes construction planes, axes and points the way Creo does. Instead of choosing one of Fusion's fixed
commands, you pick the geometry the datum relates to and say how it relates to each. Named after the Roman
surveyor's staff used to set out lines and right angles.

1. Choose **Plane**, **Axis** or **Point** at the top of the panel.
2. Click **Pick references** and click up to three things in the model: faces, edges, vertices, sketch
   geometry, construction planes, axes and points, cylinders, or circular edges. Anything already selected
   when you start Groma is used straight away. Picking stops by itself once the datum is fully defined;
   **Done** stops it sooner.
3. Each reference gets a constraint, with a sensible default:
   - Planes: **Through**, **Offset**, **Parallel**, **Normal**, **Angle**, **Tangent** (cylinders),
     **Midplane**, **Center** (circles).
   - Axes: **Through**, **Parallel**, **Normal**, **Center** (passes through a circle's centre), **Tangent**
     (to a curve at a point). A circle set to Normal gives the circle's own axis.
   - Points: **On** and **Center**.

   Any combination that fully defines the datum works, for example a plane through a point, parallel to an
   edge and square to a face, or an axis through the centres of two holes. If something is missing, or one
   reference disagrees with the others, the note says what to change.
4. Offsets, angles and positions along an edge are typed in the model's units and accept expressions and
   parameters. **Flip** turns an offset or angle the other way, or measures a position along an edge from
   its other end.
5. Check the orange preview, optionally type a name, and click **Create**. The palette stays open for the
   next one.

The result is an ordinary, parametric Fusion construction feature. Where Fusion has no single feature for
the combination, Groma builds hidden helper planes, axes, points or sketches and groups them with the
result in the timeline, so it still follows the model when it changes. You can remove a reference or change
a constraint at any time, even while picking.

## Raise As Fastener

*Solid > Insert > Raise As Fastener*

Turns one of your own parts into a real Fusion fastener: it is listed under **Fasteners** in the browser,
like the parts from Fusion's fastener library. Fusion records this inside the fastener's own file, so Raise
makes a new fastener file from a blank one that ships with Athanor and copies your part's bodies, materials
and colours into it. Feature history and sub-components are not copied.

1. Open the part, or an assembly that uses it. In an assembly, click **Pick component** and click the part.
2. Choose the hub folder the fastener goes into (**Choose folder…** or **Use current folder**). The folder
   is remembered.
3. Click **Raise**.

- **In an assembly**, every instance of the part is swapped for the fastener with its joints and
  constraints, wrong flips are corrected automatically, and the old part's file is renamed `…_OLD`. The
  assembly must be saved first.
- **A part on its own** must be saved first. The fastener opens, and the original is renamed `…_OLD` and
  closed. With **Move source model to trash** ticked, it is also deleted, unless another design uses it.
- If the folder already holds a fastener with the same name, Raise offers to use that one instead of making
  a new one.

## Updates

Each time Fusion starts, Athanor checks this GitHub repository for a newer version in the background. If
there is one, it is downloaded and installed, and a message asks you to restart Fusion to use it. Nothing
about you or your designs is sent. To switch this off, put an empty file named `NO_AUTOUPDATE` in the
`Athanor.bundle` folder.

## Tips and troubleshooting

- The tools appear only in the Design workspace's Solid tab.
- If a button is missing, open **Utilities > Add-Ins > Scripts and Add-Ins**, find Athanor and click
  **Run**. Turn on **Run on Startup** to load it automatically.
- Error details are written to Fusion's Text Commands window (**View > Show Text Commands**) with an
  `[Athanor]` prefix.
- Athanor needs no account or sign-in. Apart from the update check it works entirely on your computer and
  sends no data anywhere.

## Uninstall

Close Fusion and delete the `Athanor.bundle` folder from the add-ins folder (see the
[README](README.md#install)).
