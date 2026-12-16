# Exploration Memory Viewer

Automatic visual inspector for `exploration/memory.md` and its linked round artifacts (`index.md`, `plan.yaml`, `pointers/*.md`, `notes.md`, and rendered trajectory steps + `.full.jsonl` monitor reasoning).

## Live Localhost Mode

From the `control-tower-guidance` repo root:

```bash
python3 exploration/viewer/server.py --port 8765
```

Every reload (or clicking **Reload** in the header) re-parses `exploration/memory.md` and `exploration/rNN/` directly from disk with zero external dependencies.

When running on `spar` and viewing from a local browser, forward the port:

```bash
ssh -N -L 8765:127.0.0.1:8765 spar
```

Then open `http://localhost:8765`.

## Standalone Static HTML Export

To generate a single self-contained HTML snapshot (with all parsed data, pointers, notes, and cited/flagged trajectory steps embedded):

```bash
python3 exploration/viewer/server.py --build exploration/viewer/memory_snapshot.html
```
