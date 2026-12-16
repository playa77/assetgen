# Exit Wound — Synthetic Document 4

**Version:** synthetic 1
**Scope:** Synthetic fixture covering every source kind. The prompt register contains 13 unique IDs and 13 distinct complete Prompt blocks.

## 2. Complete asset register

| Asset ID | Kind / title | Exact destination |
|---|---|---|
| IC01 | Icon: Door icon | `game/images/ui/IC01.png` |
| UI01 | Interface: Wide interface strip | `game/images/ui/UI01.webp` |
| UI02 | Interface: Raw wide interface strip | `game/images/ui/UI02.webp` |
| MAP01 | Map: District map | `game/images/map/MAP01.webp` |
| CG01 | Illustration: Clinic scene | `game/images/cg/CG01.webp` |
| CALL-NI-neutral | Handset call portrait: Nika Voss — neutral | `game/images/calls/CALL-NI-neutral.webp` |
| CH-NI-neutral | Sprite: Nika Voss — neutral | `game/images/characters/CH-NI-neutral.png` |
| BG02 | Background: Clinic corridor | `game/images/bg/BG02.webp` |
| BG01 | Background: Stairwell | `game/images/bg/BG01.webp` |
| REF-VO | Reference: Hendrik Vos identity reference sheet | `assets/references/REF-VO.png` |
| REF-MA | Reference: Dr. Mara El Idrissi identity reference sheet | `assets/references/REF-MA.png` |
| REF-NI | Reference: Nika Voss identity reference sheet | `assets/references/REF-NI.png` |
| REF-PC | Reference: Protagonist identity reference sheet | `assets/references/REF-PC.png` |

## 3. Individual complete prompts

### 3.001 IC01 — Door icon

**Destination:** `game/images/ui/IC01.png`
**Output:** 256×256 pixels (1:1); transparent alpha.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: IC01. Door icon.

Mood: crisp and simple.
```

**Acceptance checks:** The icon reads clearly at 32 pixels.

### 3.002 UI01 — Wide interface strip

**Destination:** `game/images/ui/UI01.webp`
**Output:** 3600×450 pixels (8:1); transparent alpha.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: UI01. Wide interface strip.

Mood: quiet utility.
```

**Acceptance checks:** The strip tiles cleanly across the width.

### 3.003 UI02 — Raw wide interface strip

**Destination:** `game/images/ui/UI02.webp`
**Output:** 3600×450 pixels; opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: UI02. Raw wide interface strip.

Mood: flat and orderly.
```

**Acceptance checks:** The strip has no readable text.

### 3.004 MAP01 — District map

**Destination:** `game/images/map/MAP01.webp`
**Output:** 1920×1080 pixels (16:9); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: MAP01. District map.

Mood: readable at a glance.
```

**Acceptance checks:** Every route and district is legible.

### 3.005 CG01 — Clinic scene

**Destination:** `game/images/cg/CG01.webp`
**Output:** 1920×1080 pixel runtime export; generate at 3840×2160 (16:9) where supported; opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** REF-NI, REF-PC, BG02.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: CG01. Clinic scene.

Mood: tense calm.
```

**Acceptance checks:** All listed references are respected.

### 3.006 CALL-NI-neutral — Nika Voss — handset call, neutral

**Destination:** `game/images/calls/CALL-NI-neutral.webp`
**Output:** 1200×1600 pixels (3:4); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** REF-NI.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: CALL-NI-neutral. Nika Voss — handset call, neutral.

Mood: warm but guarded.
```

**Acceptance checks:** The portrait matches Nika's established appearance.

### 3.007 CH-NI-neutral — Nika Voss — neutral

**Destination:** `game/images/characters/CH-NI-neutral.png`
**Output:** 1200×1600 pixels (3:4); transparent alpha.
**Scene/UI use:** Synthetic.
**Permitted approved references:** REF-NI.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: CH-NI-neutral. Nika Voss — neutral.

Mood: precise self-possession under pressure.
```

**Acceptance checks:** Genuine alpha and clean hair edges.

### 3.008 BG02 — Clinic corridor

**Destination:** `game/images/bg/BG02.webp`
**Output:** 1920×1080 pixels (16:9); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** REF-PC.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: BG02. Clinic corridor.

Mood: sterile calm.
```

**Acceptance checks:** The lower reading band is calm.

### 3.009 BG01 — Stairwell

**Destination:** `game/images/bg/BG01.webp`
**Output:** 1920×1080 pixels (16:9); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: BG01. Stairwell.

Mood: cold industrial quiet.
```

**Acceptance checks:** The exit remains visible.

### 3.010 REF-VO — Hendrik Vos identity reference sheet

**Destination:** `assets/references/REF-VO.png`
**Output:** 2048×2048 pixels (1:1); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: REF-VO. Hendrik Vos identity reference sheet.

Mood: sturdy reserve.
```

**Acceptance checks:** All views depict one adult identity.

### 3.011 REF-MA — Dr. Mara El Idrissi identity reference sheet

**Destination:** `assets/references/REF-MA.png`
**Output:** 2048×2048 pixels (1:1); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** REF-PC.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: REF-MA. Dr. Mara El Idrissi identity reference sheet.

Mood: competent warmth.
```

**Acceptance checks:** All views depict one adult identity.

### 3.012 REF-NI — Nika Voss identity reference sheet

**Destination:** `assets/references/REF-NI.png`
**Output:** 2048×2048 pixels (1:1); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** REF-PC.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: REF-NI. Nika Voss identity reference sheet.

Mood: precise self-possession under pressure.
```

**Acceptance checks:** All views depict one adult identity.

### 3.013 REF-PC — Protagonist identity reference sheet

**Destination:** `assets/references/REF-PC.png`
**Output:** 2048×2048 pixels (1:1); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

````text
ASSET ID: REF-PC. Preserve this prompt exactly, including the inline ``` backticks.

Mood: quiet resolve. Optional approved visual references: REF-PC. Trailing prose removed from mood.

  indented line — unicode “quotes”
````

**Acceptance checks:** All views agree; no labels — keep “quotes” and **markup**.
