# SUMPLEX Design System

---

## Color Palette

| Token | Hex | Usage |
|---|---|---|
| `--navy` | `#1A2B4A` | Topbar, card titles, primary text, buttons |
| `--teal` | `#00BDB0` | Active tab underline, accent, chips, run button |
| `--slate` | `#4A7FB5` | Secondary actions, section labels |
| `--panel` | `#F5F7FA` | Left panel background |
| `--separator` | `#D1D9E6` | Left/right panel border line |
| `--chip-bg` | `#E6F7F5` | Pump chip background |
| `--chip-border` | `#9FE1CB` | Pump chip border |
| `--chip-text` | `#0F6E56` | Pump chip pump ID text |
| `--danger` | `#C00000` | New Session button, delete actions |

### Report Chart Colors (matplotlib)
| Token | Hex | Usage |
|---|---|---|
| `--bcg-navy` | `#1F3864` | Plan EWH line |
| `--bcg-blue` | `#2E74B5` | Plan rain bars |
| `--bcg-amber` | `#ED7D31` | Actual rain bars, actual EWH line |
| `--bcg-red` | `#C00000` | Plan elevation line |
| `--bcg-yellow` | `#FFC000` | Actual elevation line |
| `--bcg-teal` | `#1D9E75` | What-if elevation line |
| `--bcg-purple` | `#7030A0` | Pump chart border frame |
| `--bcg-gray` | `#A5A5A5` | Plan debit bars |

---

## Typography

| Element | Font | Size | Weight | Notes |
|---|---|---|---|---|
| App name "SUMPLEX" | Segoe UI | 22pt | Bold | Fallback topbar logo |
| Topbar subtitle | Segoe UI | 9pt | Regular | "MULTI-SUMP HYDRAULIC SIMULATION" |
| Tab labels | Segoe UI | 26pt | Regular (inactive) / Bold (active) | IEA-style underline bar |
| Card section titles | CTkFont | 10pt | Bold | Uppercase, navy color |
| Body text / entries | Segoe UI | 11–12pt | Regular | — |
| Pump chip text | CTkFont | 11pt | Regular | Green tint |
| Table header | CTkFont | 10–11pt | Bold | — |
| Placeholder text | — | 11pt | Regular | Gray55 |

---

## Layout

### Application Window
- Min size: 1100 × 660 px
- Default size: 1340 × 780 px
- Grid: row 0 = topbar (fixed 96px), row 1 = tab content (weight=1)

### Topbar
- Height: 96px fixed (`grid_propagate(False)`)
- Background: `#1A2B4A` (navy)
- Logo: left — PNG image or fallback text
- Tabs: center — `tk.Label` per tab + `tk.Frame` 2px underline
- New Session: right — CTkButton `#C00000`
- Tab active: white text, bold, `#00BDB0` underline
- Tab inactive: `#8FA8C8` text, no underline

### Tab 2 — Pump Simulation Split Layout
```
┌─────────────────────────────────────────────────────────────────┐
│  Left Panel (520px fixed)  │  Right Panel (weight=1)            │
│  bg: #F5F7FA               │  bg: white                        │
│  scrollable                │  Control bar (top)                 │
│  ┌─────────────────────┐  │  Summary Canvas (middle)           │
│  │ Card: Sump Data     │  │  Detail Controls + Table (bottom)  │
│  ├─────────────────────┤  │                                    │
│  │ Card: Pumps by Sump │  │                                    │
│  ├─────────────────────┤  │                                    │
│  │ Card: Weather       │  │                                    │
│  └─────────────────────┘  │                                    │
│  [1px #D1D9E6 separator →]│                                    │
└─────────────────────────────────────────────────────────────────┘
```

---

## Component Specifications

### Card Component (`_make_card`)
```
CTkFrame
  fg_color:     white (light) / #242424 (dark)
  corner_radius: 8
  border_width:  1
  border_color:  gray85 (light) / gray30 (dark)
  padding:       pack(fill="x", padx=8, pady=(0,8))

CTkLabel (title)
  text:        UPPERCASE section name
  font:        CTkFont(size=10, weight="bold")
  text_color:  #1A2B4A
  anchor:      "w", padx=10, pady=(8,2)
```

### Pump Chip (`_make_pump_chip`)
```
CTkFrame
  fg_color:      #E6F7F5
  corner_radius: 4
  border_width:  1
  border_color:  #9FE1CB
  pack:          side="left", padx=(0,4), pady=2

CTkLabel (pump ID)
  font:        CTkFont(size=11)
  text_color:  #0F6E56
  cursor:      "hand2"
  → click: open edit dialog

CTkLabel (×)
  font:        CTkFont(size=13)
  text_color:  gray55
  cursor:      "hand2"
  → click: confirm delete dialog
```

### IEA Tab Bar
```
tk.Frame (topbar)
  bg:     #1A2B4A
  height: 96px

Per tab:
  tk.Frame (wrap)  bg: #1A2B4A
    tk.Label (tab name)
      font:   ("Segoe UI", 26)
      padx:   16, pady: 20
      cursor: "hand2"
      active fg:   white, bold
      inactive fg: #8FA8C8
    tk.Frame (underline bar)
      height: 2
      active bg:   #00BDB0
      inactive bg: #1A2B4A
```

### Primary Button
```
CTkButton
  fg_color:    #1A2B4A  (or #00BDB0 for teal variant)
  text_color:  white
  hover_color: #0F1E35  (or #009E92 for teal)
  height:      30–34px
```

### Outline Button (`_outline_btn`)
```
CTkButton
  fg_color:     transparent
  border_width: 1
  border_color: gray65 (light)
  text_color:   #1A2B4A (light)
  hover_color:  gray90 (light)
  height:       24–26px
```

### Danger Outline Button
```
Same as outline but:
  border_color: #C0392B
  text_color:   #C0392B
```

### Autocomplete Dropdown
```
tk.Toplevel
  overrideredirect: True
  attributes:       -topmost True

tk.Listbox
  selectbackground: #00BDB0
  selectforeground: white
  font:             ("Segoe UI", 11)
  relief:           solid
  borderwidth:      1
  activestyle:      none
  height:           min(matches × 22, 160)px
  width:            same as entry widget
  position:         entry.rootx, entry.rooty + entry.height + 2
```

---

## Appearance Mode

```python
ctk.set_appearance_mode("Light")   # forced, never system/dark
ctk.set_default_color_theme("blue")
```

All custom colors defined as hex strings (not tuples) where Light mode is always active.

---

## Separator

```python
# Left panel right-edge separator
tk.Frame(outer, bg="#D1D9E6", width=1).place(
    relx=1.0, rely=0, anchor="ne", relheight=1.0
)
```
