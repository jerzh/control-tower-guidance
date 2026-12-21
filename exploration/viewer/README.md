# Exploration Memory Viewer

Automatic visual inspector for `exploration/memory.md` and its linked round artifacts (`index.md`, `plan.yaml`, `pointers/*.md`, `notes.md`, and locally rendered trajectory steps + `.full.jsonl` monitor reasoning).

## GitHub HTML Preview (Zero Build Step)

Open directly via `html-preview.github.io`:

```
https://html-preview.github.io/?url=https://github.com/jerzh/control-tower-guidance/blob/exploration/exploration/viewer/index.html
```

In this mode `index.html` automatically detects the GitHub repo/branch from the URL and fetches + parses `exploration/memory.md` and all `exploration/rNN/` folders (`index.md`, `plan.yaml`, `notes.md`, `pointers/*.md`) live in the browser. (Because `exploration/*/traj/` is gitignored, full step diffs and `.full.jsonl` monitor reasoning require localhost mode or a static snapshot built locally.)

### Deep Links (works on GitHub preview, localhost, and static HTML)

Append a URL `#hash` (or click any **🔗 Link** button inside a drawer, round, or run log):

- Specific run/pointer: `#run=r01/P01` (or shorthand `#r01/P01`)
- Specific step: `#run=r01/P01&step=123`
- Specific idea: `#idea=I14` (or shorthand `#I14`)
- Round notes: `#notes=r01`
- Specific tab / filter / round: `#perf`, `#tab=ideas&status=pre-ctg`, `#tab=runlog&round=r01`, `#tab=rounds&round=r02`
- Raw `memory.md` line: `#raw=36`

## Live Localhost Mode (Full Step Forensics)

From the `control-tower-guidance` repo root:

```bash
python3 exploration/viewer/server.py --port 8765
```

Every reload (or clicking **Reload** in the header) re-parses `exploration/memory.md` and `exploration/rNN/` directly from disk with zero external dependencies, and serves full trajectory steps + `.full.jsonl` monitor reasoning.

When running on `spar` and viewing from a local browser, forward the port:

```bash
ssh -L 8765:127.0.0.1:8765 spar "python3 ~/control-tower-guidance/exploration/viewer/server.py --port 8765"
```

Then open `http://localhost:8765`.

## Standalone Static HTML Export

To generate a single self-contained HTML snapshot (with all parsed data, pointers, notes, and cited/flagged trajectory steps + monitor reasoning embedded):

```bash
python3 exploration/viewer/server.py --build exploration/viewer/memory_snapshot.html
```
