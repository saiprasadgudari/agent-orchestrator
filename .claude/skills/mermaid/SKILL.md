---
name: mermaid
description: Render mermaid diagrams as PNG images and upload to chat. Uses mermaid.ink API with dark theme — no Chromium required.
argument-hint: [description of what to diagram]
---

# /mermaid — Render Mermaid Diagrams

Render a mermaid diagram based on the user's request. Arguments: $ARGUMENTS

## Step 1: Design the Diagram

Analyze what the user wants diagrammed. If they reference a repo or codebase, explore it first to understand the architecture. Choose the appropriate mermaid diagram type:

- `flowchart TB` — architecture, data flow, system diagrams (most common)
- `sequenceDiagram` — API calls, request/response flows
- `stateDiagram-v2` — state machines, lifecycle
- `erDiagram` — data models, DB schemas
- `gantt` — timelines, project schedules
- `classDiagram` — class hierarchies

## Step 2: Write the Diagram

Write the diagram to a `.mmd` file in cwd. **Critical rules:**

**Theme preamble (REQUIRED at top of every diagram):**
```
%%{init: {'theme': 'base', 'themeVariables': {'primaryColor': '#1e293b', 'primaryTextColor': '#f1f5f9', 'primaryBorderColor': '#818cf8', 'lineColor': '#818cf8', 'secondaryColor': '#0f172a', 'tertiaryColor': '#334155', 'background': '#0f172a', 'mainBkg': '#1e293b', 'nodeBorder': '#818cf8', 'clusterBkg': '#0f172a', 'clusterBorder': '#6366f1', 'titleColor': '#f1f5f9', 'edgeLabelBackground': '#0f172a', 'nodeTextColor': '#f1f5f9', 'labelTextColor': '#f1f5f9', 'textColor': '#f1f5f9', 'fontSize': '16px'}}}%%
```

Use `base` theme with custom dark slate/indigo palette — NOT the built-in `dark` theme (too muddy, low contrast).

**mermaid.ink API limitations:**
- No `&` shorthand in edges (`A --> B & C` won't work) — use separate lines
- No ELK layout — dagre only. Keep diagrams under ~35 nodes for readable layout
- URL length cap ~8KB base64 — keep diagram source concise
- No config file support — all theming goes in the `%%{init}%%` preamble

**Diagram quality tips:**
- Use subgraphs to group related components — dagre lays these out as clusters
- Keep node labels short (2-4 words). Put details in subgraph titles
- Prefer `TB` (top-bottom) over `LR` for architecture diagrams — renders more compact
- Use `-.->` for config/read-only connections, `-->` for data flow, `<-->` for bidirectional
- Use `[("db name")]` for database nodes (cylinder shape)

## Step 3: Render via mermaid.ink API

```python
import base64, urllib.request

with open('diagram.mmd', 'r') as f:
    diagram = f.read()

encoded = base64.urlsafe_b64encode(diagram.encode('utf-8')).decode('utf-8')
url = f'https://mermaid.ink/img/{encoded}?bgColor=!0f172a'

req = urllib.request.Request(url)
req.add_header('User-Agent', 'Mozilla/5.0')
with urllib.request.urlopen(req, timeout=30) as resp:
    data = resp.read()
    with open('diagram.png', 'wb') as out:
        out.write(data)
```

If the API returns 400, the diagram has syntax errors — fix and retry.

## Step 4: Crop and Upscale

mermaid.ink renders with excessive whitespace. Crop to content bounds and upscale 2x:

```python
# uv run --with pillow --with numpy python3
from PIL import Image
import numpy as np

img = Image.open('diagram.png')
arr = np.array(img)
bg = np.array([15, 23, 42])  # matches #0f172a
mask = np.any(np.abs(arr[:,:,:3].astype(int) - bg.astype(int)) > 25, axis=2)
rows = np.any(mask, axis=1)
cols = np.any(mask, axis=0)
rmin, rmax = np.where(rows)[0][[0, -1]]
cmin, cmax = np.where(cols)[0][[0, -1]]

pad = 20
rmin, rmax = max(0, rmin - pad), min(arr.shape[0], rmax + pad)
cmin, cmax = max(0, cmin - pad), min(arr.shape[1], cmax + pad)

cropped = img.crop((cmin, rmin, cmax, rmax))
scaled = cropped.resize((cropped.width * 2, cropped.height * 2), Image.LANCZOS)
scaled.save('diagram_final.png')
```

Run with: `uv run --with pillow --with numpy python3 script.py`

## Step 5: Upload and Post

1. Upload PNG via `upload_file()`
2. Upload source `.mmd` via `upload_file()`
3. Reply with the image (NO `!` prefix) and source file link
4. Include a brief legend/description of what the diagram shows
