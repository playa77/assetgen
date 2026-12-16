# Exit Wound — Duplicate Declarations Fixture

The prompt register contains 2 unique IDs and 2 distinct complete Prompt blocks.
The prompt register contains 2 unique IDs again.

## 2. Complete asset register

| Asset ID | Kind / title | Exact destination |
|---|---|---|
| REF-PC | Reference: Protagonist identity reference sheet | `assets/references/REF-PC.png` |
| REF-PC | Reference: Protagonist identity reference sheet | `assets/references/REF-PC.png` |

## 3. Individual complete prompts

### 3.001 REF-PC — Protagonist identity reference sheet

**Destination:** `assets/references/REF-PC.png`
**Output:** 2048×2048 pixels (1:1); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: REF-PC. First duplicate.

Mood: quiet resolve.
```

**Acceptance checks:** First duplicate acceptance.

### 3.002 REF-PC — Protagonist identity reference sheet

**Destination:** `assets/references/REF-PC.png`
**Output:** 2048×2048 pixels (1:1); opaque.
**Scene/UI use:** Synthetic.
**Permitted approved references:** None.
**Traceability:** Synthetic fixture.

**Prompt:**

```text
ASSET ID: REF-PC. Second duplicate.

Mood: quiet resolve.
```

**Acceptance checks:** Second duplicate acceptance.
