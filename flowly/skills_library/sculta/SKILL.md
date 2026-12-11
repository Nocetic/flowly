---
name: sculta
description: "Model hard-surface 3D parts with Sculta — a small headless modeling engine reached over MCP — and export STL/3MF/STEP/GLB plus a 4-view preview PNG and a dimensioned SVG drawing, with no OpenSCAD, CAD kernel or GPU installed. Covers connecting it, millimetre units, the build-verify-export loop, the pitfalls that make an eval fail, and handing a part to a slicer. Use when the user wants a printable bracket, enclosure, mount, clip, hook, adapter, knob or other solid part from dimensions, and Sculta's tools are connected or can be."
metadata: {"flowly":{"emoji":"🧊","tags":["engineering","cad","3d-modeling","3d-printing","mcp","stl","3mf","step","parametric"],"requires":{"bins":["npx"]},"category":"engineering","related_skills":["openscad","cadquery","3d-printing","mechanical-engineering","engineering-units"]}}
---

# Sculta — Printable Parts From a Short Script

Sculta turns a few lines of its pipe language into a watertight solid in milliseconds, then writes the mesh, a preview and a drawing in the same call. The engine runs as its own MCP server, so the agent needs no OpenSCAD, no Python CAD kernel and no graphics card. It suits **hard-surface parts**: brackets, boxes, clips, hooks, mounts, flanges, spacers, knobs. It is **not** a sculpting, character, animation or photoreal-render tool; say so instead of forcing it.

## Reach the engine

1. **Connected already?** Its tools are `mcp_sculta_eval`, `mcp_sculta_inspect`, `mcp_sculta_tx` and `mcp_sculta_export` (they may be deferred: discover them first). The `eval` schema carries the full language reference; read it there rather than guessing syntax.
2. **Not connected:** request it with `mcp_connection(action="request", name="sculta", reason=..., intent="connect")`. The catalog entry runs the pinned package `sculta-3d@0.4.6` through `npx`; the owner approves it in the app.
3. **No live app to approve it** (CLI, a channel): the same engine runs once per call as `npx -y sculta-3d@0.4.6 eval --strict --out part.stl --render part.png part.sculta`, under the owner's normal command approvals. Never switch to a different version; the language changes between releases.

Pick another skill when the request needs it: true fillets everywhere, freeform B-rep surfaces or a STEP a machinist will edit → `cadquery`; the user already works in `.scad` → `openscad`; print settings and failed prints → `3d-printing`.

## The loop

1. **Pin the numbers.** Overall size, wall thickness, what it mates with, hole sizes, and the fit (a clamp over a 25 mm desk needs a 25.5–26 mm gap, not 25). Ask only for what changes the part; state the rest as your assumptions.
2. **Write the script.** First line `units("mm")` — the default unit is metres, so a forgotten line gives a part 1000× too big in the slicer. Name scratch shapes with a leading underscore (`_wall`); only the last part you changed is exported. `box` and `cyl` are centred on X/Y; `z0=0` puts the bottom on the bed.
3. **Build, check and export in one call:** `eval(code, strict=true, out=["<dir>/part.stl", "<dir>/part.step", "<dir>/part.png"])`. Save under your own workspace (the Flowly workspace path in your instructions), in `sculta/<project>/`, with absolute paths; never in a folder the conversation happened to mention. Never start a path with `~`: the engine does not expand it and writes into a folder literally named `~`. The PNG comes back inline: look at it before you claim the shape is right.
4. **Read the report line,** not just "OK": `WT=ok NM=0 B=0` means watertight with no open or non-manifold edges; check `size=` and `bbox=` against the request. `features(part)` in the script lists bores (axis, diameter, position), planes and minimum wall thickness. `inspect(lint=true)` adds a craftsmanship lint and, for several parts, which ones touch or intersect.
5. **Iterate cheaply.** `strict=true` already rolls back a failed eval. Take `tx(action="checkpoint")` before a risky change and `tx(action="undo")` to step back.
6. **Deliver** with `send_file`: the STL, the preview PNG and any other file the person asked for, in one call. It says which files went; tell the person about any that did not, and never say a file is attached unless it said so. Then the numbers (below).

## Pitfalls that make an eval fail or a part wrong

- **Bevel order.** Bevelling after ribs or holes are added often fails with "folds faces through each other". Bevel the plain base shape first, then `add` ribs and `cut` holes; or use a smaller width.
- **Cutters that stop short.** A hole cylinder must be taller than the wall it passes through (a 12 mm cutter through a 4 mm plate), or it leaves a skin.
- **Wrong axis.** `cyl(..., axis=x)` for holes through a vertical wall; the default axis is Z.
- **Print clearances.** Model M3 clearance holes at 3.2–3.4 mm, sliding fits +0.2–0.3 mm, and keep walls ≥ 1.2 mm (three 0.4 mm lines). Printers print holes and gaps slightly small.
- **Several parts.** Without `scene=true` only the last part exports. Export parts that print separately as separate files.

## Handing it to a slicer

- **STL is the default print file.** Every slicer opens it at the right millimetre size.
- Sculta's plain **3MF** carries millimetre units but no printer settings and sits at the origin; command-line slicers can reject it as outside the bed. Offer it only when the user asks for 3MF.
- **STEP** is for CAD tools and machinists, not for slicing.
- Suggest an orientation: flat on its largest face, with load running along the layers, not pulling them apart, and no overhangs past ~45°. Hand print settings to `3d-printing`.

## Chat output

```
Headphone hanger — 105 × 30 × 65 mm, 33.4 cm³ (~41 g PLA at 100% infill), watertight.
Files (sent above): hanger.stl (print this), hanger.step, hanger.png (preview).
Assumed: 5 mm walls, 25.5 mm clamp gap for a 25 mm desk, 5 mm chamfer at the inner corner.
Print on its side, no supports. Want a different gap or arm length?
```

Report what you measured from the engine's own output (size, volume, watertight), name every assumption you added, and say plainly what was not checked, such as the fit on the real desk.
