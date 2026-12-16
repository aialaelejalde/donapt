# donapt — UI Design Specification

**Version:** 1.4 — 16 December 2026  
**Status:** Approved visual design.  
**Scope:** Colors, typography, layout, components, responsive design, interaction states, motion, and visual accessibility.

## 1. Main design rules

- Clean, calm, technical, and warm style.
- Light mode only.
- Result cards stay white. Show status with text and an icon; use colored backgrounds only inside small badges. Page alerts are the one exception: they have a 5 px colored left bar.
- Use Lucide outline icons. No decorative drawings, mascots, stock photos, gradients, or unnecessary details.
- Use balanced spacing and clear text. Every interactive target is at least 44 × 44 px.
- Use short, gentle transitions. No bounce, scaling, or decorative movement.
- Open the interface directly. No splash screen, logo animation, or artificial wait.
- Target WCAG 2.2 AA for visual accessibility.

## 2. Color palette

### 2.1. Backgrounds and borders

| Token | Color | Use |
|---|---|---|
| `--canvas` | `#F8F6F2` | Main page background |
| `--surface-base` | `#F4F2EC` | Light neutral areas, technical data, disabled inputs |
| `--surface-card` | `#FFFFFF` | Cards, forms, modals, alerts |
| `--surface-sage` | `#ECEEEB` | Light hover backgrounds |
| `--surface-selected` | `#E2E5E1` | Light pressed states and selected options |
| `--border-soft` | `#E8E4DC` | Lines inside result groups |
| `--border-default` | `#D3D7D2` | Decorative card, modal and section borders |
| `--border-sage` | `#CAD0C9` | Disabled control borders and sage details |
| `--border-control` | `#7D8983` | Normal visible borders of inputs, secondary buttons and radio buttons |

**Border rule:** Use `#7D8983` for normal control borders. Use `#D3D7D2` for decorative borders.

### 2.2. Text and brand colors

| Token | Color | Use |
|---|---|---|
| `--text-primary` | `#1C2421` | Main text, headings, dark buttons |
| `--text-strong` | `#111815` | Extra-dark text and pressed main buttons |
| `--text-secondary` | `#485A56` | Secondary text, help text, links, neutral icons |
| `--text-inverse` | `#F8F6F2` | All functional text and icons on dark basalt |
| `--brand-amber` | `#E58C3A` | Logo accent and small brand details |
| `--amber-active` | `#B3641B` | Current progress |
| `--amber-border` | `#F5C896` | Amber detail and focus outline on dark header |
| `--amber-text` | `#9A591B` | Attention text on white |
| `--amber-text-on-tint` | `#854D0E` | Attention text on pale yellow |
| `--header-bg` | `#1C2421` | Fixed header |
| `--logo-on-light` | `#1C2421` | Logo text on light backgrounds |
| `--logo-on-dark` | `#F8F6F2` | Logo text on dark backgrounds |

### 2.3. Status colors

| Status | Text/icon on white | Badge background | Badge text | Border/accent |
|---|---|---|---|---|
| Positive | `#244234` | `#E2E6E2` | `#244234` | `#CAD0C8` |
| Attention / pending | `#9A591B` | `#FEF3C7` | `#854D0E` | `#E8C878` |
| Warning | `#C05621` | `#FFEDD5` | `#9A4519` | `#EA580C` |
| Error / critical | `#B91C1C` | `#FEE2E2` | `#B91C1C` | `#DC2626` |
| Neutral / information | `#485A56` | `#ECEEEB` | `#485A56` | `#D3D7D2` |

Use both text and an icon to show a status. Never use color alone. Only badges get a colored fill; result cards stay neutral.

## 3. Typography

| Element | Font | Size | Weight | Line height | Color |
|---|---|---|---|---|---|
| Page title | Plus Jakarta Sans | 24 px | 600 | 32 px | `#1C2421` |
| Section heading | Plus Jakarta Sans | 18 px | 600 | 24 px | `#1C2421` |
| Standard card heading | Plus Jakarta Sans | 16 px | 600 | 24 px | `#1C2421` |
| Body text and questions | Inter | 16 px | 400 / 500 | 24 px | `#1C2421` |
| Input label | Inter | 16 px | 500 | 24 px | `#1C2421` |
| Secondary text, help, placeholder | Inter | 14 px | 400 | 20 px | `#485A56` |
| Button text | Inter | 14 px | 600 | 20 px | By component |
| Technical data label | Inter | 14 px | 400 | 20 px | `#485A56` |
| Technical data value | Inter | 16 px | 600 | 24 px | `#1C2421` |
| Input error text | Inter | 14 px | 400 | 20 px | `#B91C1C` |

Allow text to grow and wrap without clipping or overlap.

## 4. Spacing, corners, and shadows

### 4.1. Spacing

Use this scale: 4, 8, 12, 16, 20, 24, 32, 48, 64 px.

| Use | Space |
|---|---|
| Main content side margin: desktop / tablet / mobile | 32 / 24 / 16 px |
| Card padding: desktop and tablet / mobile | 24 / 16 px |
| Cards in one collection | 12 px gap |
| Normal separate sections | 24 px gap |
| Separate major page areas | 32 px gap |
| Form section cards | 24 px gap |
| Below section heading | 16 px |
| Page heading to first content | 24 px |
| Input label to field | 8 px |
| Question to radio choices | 12 px |
| Between questions | 24 px |
| Between radio choices: vertical / horizontal | 0 / 24 px |
| Progress segment gap | 4 px |
| Technical data block gap | 8 px |
| Document-link icon/text gap | 8 px |

### 4.2. Corner radius

| Element | Radius |
|---|---|
| Card, modal, alert, assessment failure card | 8 px |
| Primary and secondary button hit area | 8 px |
| Input, technical data block | 4 px |
| Status badge, progress segment | 4 px |
| Radio button and round indicator | Circle |

### 4.3. Shadows

| Level | Value | Use |
|---|---|---|
| Base | `0 1px 3px rgba(28,36,33,0.05)` | Cards |
| Level 3 | `0 12px 32px rgba(28,36,33,0.12)` | Modal |

Cards are not interactive and do not change their shadow on hover. Shadows must not be the only visible edge.

## 5. Page layout and responsive design

| Screen | Width | Page side margin |
|---|---|---|
| Desktop | 1024 px and up | 32 px |
| Tablet | 768–1023 px | 24 px |
| Mobile | 767 px and below | 16 px |

- Main content: maximum 1200 px, centered horizontally within the page.
- Form steps: maximum 880 px; center title, progress, section cards, and Back/Continue buttons in this same column.
- Result pages may use the full 1200 px content width.
- Use flexible widths inside these fixed limits. Do not cut off text or controls.
- Do not allow horizontal scrolling. Content must adapt to the available width.

**Welcome page:** Use the canvas background without the fixed header or navigation. Center the logo, page title, description, primary action and limitation notice horizontally and vertically within the available viewport. Keep the content in a single centered column. Allow vertical scrolling when the content does not fit, especially on small screens or at increased text zoom.

Use 16 px from the logo to the title, 12 px from the title to the description, and 32 px from the description to the primary button. Display the limitation notice as centered secondary text 16 px below the button when no warning or error is shown, without a separate card, alert background or decorative border. When a warning or error is shown, place it 8 px below the button, followed by the limitation notice.

Show the Home-only copyright footer centered below and separate from the main content. Use Inter 12 px / 400 with a 16 px line height, color `#485A56`, and a 24 px bottom margin. Keep the footer in the page flow so that it does not overlap content on small screens.

## 6. Header

The fixed header is displayed on all application screens except the welcome page. The logo is its only navigation element.

| Element | Value |
|---|---|
| Height | 64 px |
| Background | `#1C2421` |
| Functional text and icons | `#F8F6F2` |
| Position | Fixed on all screen sizes where the header is displayed |
| Content offset | Content starts below the 64 px header when present; no header offset on the welcome page |
| Horizontal padding: desktop and tablet / mobile | 24 / 16 px |
| Logo height | Maximum 32 px; width automatic; keep proportions |
| Vertical alignment | Center within 64 px |

Use the logo for dark backgrounds: `#F8F6F2` text and `#E58C3A` accent on transparent background.

The logo link has a minimum interactive target of 44 × 44 px. Use a visible keyboard focus outline of 2 px `#F5C896` with a 2 px offset. Do not animate or scale the logo on hover or navigation.

## 7. Icons, focus, and interaction

- Use Lucide outline icons, 1.75–2 px stroke. General sizes: 16, 20, or 24 px, as set for each component.
- Informational icons have no background or hover state.
- All interactive targets must be at least 44 × 44 px.
- Keyboard focus on light surfaces: 2 px `#485A56` outline with 2 px offset.
- Keyboard focus on the dark header: 2 px `#F5C896` outline with 2 px offset.
- Show focus at once. A red error border must stay visible when a field also has keyboard focus.
- Never use hover or color alone to show a selected or important state. Pair status icons with text.

## 8. Buttons and choice controls

### 8.1. Buttons

All standard buttons: minimum height 44 px, radius 8 px, horizontal padding 16 px, Inter 14 px / 600, transition 180 ms ease-out.

| Type | State | Background | Text | Border |
|---|---|---|---|---|
| Primary | Normal | `#1C2421` | `#F8F6F2` | None |
| Primary | Hover | `#485A56` | `#F8F6F2` | None |
| Primary | Pressed | `#111815` | `#F8F6F2` | None |
| Primary | Disabled | `#E2E5E1` | `#485A56` | None |
| Secondary | Normal | `#FFFFFF` | `#1C2421` | 1 px `#7D8983` |
| Secondary | Hover | `#ECEEEB` | `#1C2421` | 1 px `#7D8983` |
| Secondary | Pressed | `#E2E5E1` | `#1C2421` | 1 px `#7D8983` |
| Secondary | Disabled | `#F4F2EC` | `#485A56` | 1 px `#CAD0C9` |

- Disabled states have 100% opacity, no hover or pressed effect, and no click action.
- Apply keyboard focus from §7; do not replace it with hover style.

Use only primary and secondary button styles.

### 8.2. Radio buttons

| State | Background | Border / dot |
|---|---|---|
| Unselected | `#FFFFFF` | 2 px `#7D8983` |
| Unselected hover | `#ECEEEB` | 2 px `#485A56` |
| Unselected pressed | `#E2E5E1` | 2 px `#485A56` |
| Selected radio | `#FFFFFF` | 2 px `#1C2421`; 10 px center dot `#1C2421` |
| Disabled, unselected | `#F4F2EC` | 2 px `#CAD0C9` |

- Radio button graphic: 20 × 20 px, circular shape.
- Keep selected graphics basalt on hover and pressed; do not hide the selected state.
- Hit area for each choice: at least 44 × 44 px. State transition: 180 ms. Keyboard focus as in §7.
- For Yes / No / I don't know questions: place the question above one horizontal radio row. Wrap options on small screens.
- Question: Inter 16 px / 500. Gap to choices: 12 px. Between choices: 0 px in vertical groups and 24 px in horizontal groups. Between questions: 24 px.
- Display longer radio groups, including equipment condition, electricity supply, main electricity source and model clarification options, vertically on all screen sizes.

## 9. Forms and inputs

### 9.1. Form layout

- Use separate white section cards. The Medical equipment step contains one card. The Receiving facility step contains six cards.
- Each card: 1 px `#D3D7D2` border, 8 px radius, base shadow, padding 24 px desktop/tablet or 16 px mobile.
- Gap between form cards: 24 px. Maximum centered form width: 880 px.
- Display independent questions in a single vertical column.
- Short, directly related fields may share one row in two equal columns when the available inner width is at least 640 px. This applies to Manufacturer and Model, Country and City or region, and Supply voltage and Supply frequency.
- Use a 16 px column gap. Stack these fields vertically when the available inner width is below 640 px.
- Display radio questions, long text fields and text areas across the full available width.
- Keep all form section cards and their content visible.
- Section heading: Plus Jakarta Sans 18 px / 600, with 16 px below. No decorative line.

### 9.2. Text fields and other inputs

- Standard field: 44 px high, `#FFFFFF` background, 4 px radius, 12 px horizontal padding, Inter 16 px text.
- Label: Inter 16 px / 500 with a 24 px line height above the field; gap 8 px.
- Help text and placeholder: `#485A56`, Inter 14 px. Normal entered text: `#1C2421`.

| State | Background | Border | Text |
|---|---|---|---|
| Normal | `#FFFFFF` | 1 px `#7D8983` | `#1C2421` |
| Hover | `#FFFFFF` | 1 px `#485A56` | `#1C2421` |
| Focus | `#FFFFFF` | 2 px `#485A56` | `#1C2421` |
| Error | `#FFFFFF` | 2 px `#B91C1C` | `#1C2421` |
| Disabled | `#F4F2EC` | 1 px `#CAD0C9` | `#485A56` |

- Keyboard focus also uses the 2 px outside outline in §7, so focus stays clear without changing an error border.
- Disabled fields are not editable and have no hover effect.
- Keep help text and error messages at 14 px or more.
- Multiline text areas initially display four lines of text. Allow vertical resizing without reducing the height below four lines.
- Display persistent contextual help below the relevant field. Placeholders must not be the only source of essential instructions.
- Show voltage and frequency units inside their corresponding input controls, aligned to the right.
- Reserve space inside the location search input for its search or loading icon.

### 9.3. Input errors

- Field border: 2 px `#B91C1C`, 4 px radius, white background.
- Error message below the field: 8 px gap, Inter 14 px, `#B91C1C`, with a 16 px Lucide `circle-alert` icon.
- Explain the error with text. Do not use only a red border or a red bottom line. Do not fill the field red.

### 9.4. Form step navigation

- Put **Back** on the left as a secondary button and **Continue** on the right as a primary button.
- Both: minimum 44 px height, 8 px radius; 24 px gap above the button row.
- No fixed bottom action bar. On mobile, let widths adapt without overflow; keep the button order.

### 9.5. Review layout

- Use two white section cards: Medical equipment and Receiving facility.
- Divide the Receiving facility card into its six existing sections, with 32 px between them and 16 px below each section title.
- Place the Edit action next to each main card heading, using the secondary button style.
- Display field labels and values as summary rows.
- Keep labels and values on the same row when space permits. Stack them vertically on narrow screens.
- Use horizontal separators between summary rows.
- Allow long values to wrap without clipping.
- Keep all information visible.

## 10. Page headings and form progress

### 10.1. Page headings

- Standard page title at the left, outside a card: Plus Jakarta Sans 24 px / 600 / 32 px, `#1C2421`.
- The welcome page is an exception and uses centered content.
- Assessment processing, model clarification and independent error screens use centered layouts instead of the standard left-aligned page heading.
- Optional subtitle: Inter 14 px, `#485A56`.
- Put optional actions on the right if they fit; stack on mobile.
- Header area is transparent. Gap below it: 24 px.

### 10.2. Segmented progress

- Place progress directly under the step title, outside the form cards.
- Gap title-to-progress: 16 px; progress-to-form cards: 24 px.
- Segment height: 6 px; segment gap: 4 px; radius: 4 px.
- Completed: `#1C2421`; current: `#B3641B`; future: `#E2E5E1`.
- Progress labels: Inter 14 px, `#485A56`, above the bar.
- Use a flexible width. No connected numbered circles.
- Use three segments corresponding to Medical equipment, Receiving facility and Review information.
- The progress indicator is informational and is not interactive.
- Display the form progress indicator only on these three screens.

## 11. Assessment results

### 11.1. Result cards and rows

Page order: left-aligned report heading with the receiving-facility location below it → Equipment overview → Assessment summary → Compatibility assessment → Recommended actions → Sources → final action area.

Display Download report in the page heading area and New assessment in the final action area. Do not duplicate these actions or use fixed action bars.

Use a separate white card for Equipment overview, Assessment summary, Recommended actions and Sources.

Display the Compatibility assessment heading outside the category cards. Each applicable technical category has its own white card.

- Use 18 px for technical category headings and 16 px for their finding headings.
- All result cards: `#FFFFFF`, 1 px `#D3D7D2` border, 8 px radius, base shadow, 24 px desktop/tablet or 16 px mobile padding.
- Gap between major report sections: 24 px.
- Each group stays in one card. Do not create a separate card for each check.
- Inner row separator: 1 px `#E8E4DC`. Outer card border: 1 px `#D3D7D2`.
- Inner requirement row vertical padding: 12 px.
- Place the requirement name and status badge on the same row when space permits, with a 16 px horizontal gap. Allow them to stack on narrow screens.
- Below the requirement name and status, display Equipment requirements followed by Assessment in a vertical arrangement on all screen sizes.
- Keep every applicable category and requirement visible.
- Keep all result cards neutral. No full-card status fill or colored side bar.

**Overall result card:** icon 24 px; title Plus Jakarta Sans 18 px / 600; main result Inter 16 px / 600; result explanation Inter 14 px / 400. Icon-to-text gap: 12 px; title-to-description gap: 8 px. Use semantic colors for the icon and status text.

Display the required report notice inside Assessment summary, below the overall result and its explanation.

### 11.2. Status badges

- Inter 14 px / 600, line height 20 px; Lucide icon 16 px.
- Icon-to-text gap: 4 px. Padding 4 px vertical / 8 px horizontal.
- Minimum height 28 px. Radius 4 px.
- Use each status background and text color from §2.3. A whole card never gets badge color.

### 11.3. Document references

- Show document references only in the Sources section.
- Display each document on a separate line inside the Sources card.
- Show only the document title as a link. Do not display reference numbers, page numbers, or citations within assessment findings.
- Lucide `file-text` 16 px; underlined link in Inter 14 px, `#485A56`.
- Use an `external-link` icon 14 px. Gap between icon, link, and indicator: 8 px.
- Link hover: text color `#1C2421` in 180 ms; keep the underline and show keyboard focus.
- Open document links in a new browser tab.

### 11.4. Technical data

- Show each label and value in a small block inside a white card.
- Block: background `#F4F2EC`, no border, 4 px radius, 12 px padding.
- Label above value: Inter 14 px / 400, `#485A56`; value: Inter 16 px / 600, `#1C2421`.
- Use a two-column grid when its available inner width is at least 640 px; otherwise one column. Gap: 8 px.

Use this grid for the identifying information in Equipment overview: Manufacturer, Model, Equipment type and Reported condition.

Display the equipment description below the grid as normal body text, outside the individual technical data blocks.

### 11.5. PDF report

#### Page format

| Property | Specification |
|---|---|
| Page size | A4 |
| Background | White |
| Margins | 20 mm |
| Body text alignment | Justified |
| Body text line spacing | 1.3 |

#### Typography

| Element | Font | Size | Weight |
|---|---|---|---|
| Main title | Plus Jakarta Sans | 20 pt | Semibold |
| Section headings | Plus Jakarta Sans | 16 pt | Semibold |
| Category headings | Plus Jakarta Sans | 14 pt | Semibold |
| Finding names | Plus Jakarta Sans | 12 pt | Semibold |
| Finding subtitles | Inter | 11 pt | Bold |
| Equipment overview labels | Inter | 11 pt | Bold |
| Equipment overview values | Inter | 11 pt | Regular |
| Body text | Inter | 11 pt | Regular |
| Mandatory notice | Inter | 10 pt | Regular |
| Assessment date | Inter | 9 pt | Regular |
| Footer | Inter | 9 pt | Regular |
| Recommended actions | Inter | 11 pt | Regular |
| Source entries | Inter | 11 pt | Regular |

#### Vertical spacing

| Element | Spacing |
|---|---:|
| Between sections | 24 pt |
| Between categories | 18 pt |
| Before the first finding of each category | 16 pt |
| Before subsequent findings | 24 pt |
| Before each finding subtitle | 8 pt |
| Between a finding subtitle and its text | 4 pt |
| After the Recommended actions heading | 12 pt |
| Between recommended actions | 6 pt |
| Between source entries | 6 pt |

#### Header and footer

- Repeat the same header on every page, with the dark donapt logo on the left, the assessment date on the right and a thin divider below.
- Display the date as day, abbreviated English month, and four-digit year (e.g. `16 Dec 2026`), regardless of the server locale. Keep the date in the PDF filename in ISO format (`YYYY-MM-DD`).
- Keep the header separate from the body content.
- Use a thin line above the footer, with gray text: `Generated by donapt` on the left and `Page X of Y` on the right.

#### Compatibility findings and assessment result

- Align individual statuses to the right, on the same row as the finding name.
- Vertically center the finding name, status text and small icon.
- Vertically align the overall assessment result icon and text.
- Use colored status text and small icons, without highlighted backgrounds or boxes.
- Use `Equipment requirements` and `Assessment` as finding subtitles.
- Draw a thin gray divider centered in the gap between consecutive findings only when the previous finding ends and the next begins on the same page.

#### Mandatory notice, recommended actions and sources

- Display the mandatory notice as justified text with a gray vertical line and no background.
- Use a shallow bullet indent for recommended actions, with continuation lines aligned with the text.
- Display source entries as active links with small icons.

#### Content and pagination

- Preserve the web report's validated content and section order.
- Do not include navigation, interactive controls or action buttons.
- Allow content, including individual findings, to flow across pages.
- Keep each heading and subtitle with at least the first line of its content.
- Prevent clipping and overlap throughout the document.

## 12. Alerts and visual feedback

### 12.1. Alerts inside a page

- Display the location confirmation warning in the inline field-error layout, using `#9A591B` and a 16 px Lucide `triangle-alert` icon. Show it only after the user leaves the field and its suggestions with nonempty, unconfirmed text.
- Display PDF generation or download errors below Download report without moving the button. Size the inline message independently of the button, up to 480 px wide, and allow the 14 px text to wrap on narrow screens. Keep the icon at 16 × 16 px without shrinking.
- Keep the existing report visible if PDF generation or download fails.
- Display the open assessment and unsupported browser warnings as centered inline text below the Start assessment button and above the limitation notice. Use Inter 14 px / 400 and the attention color `#9A591B`, with a 16 px Lucide `triangle-alert` icon.
- Display the session opening error in the same position and style as the welcome page warnings, using the error color `#B91C1C`.

### 12.2. Modal windows

- Default position: centered both horizontally and vertically.
- White background; max width 480 px; border 1 px `#D3D7D2`; radius 8 px; level 3 shadow.
- Padding 24 px desktop/tablet, 16 px mobile. Backdrop: `rgba(17,24,21,0.48)`.
- Title: Plus Jakarta Sans 18 px / 600. Description: Inter 16 px / 400.
- Title-to-description gap 12 px; description-to-actions gap 24 px.
- Align action buttons to the right: secondary on the left, primary on the right, with 12 px gap.
- On mobile, leave 16 px outer margins, keep the button order, and adapt button widths without overflow.
- Limit modal height to the visible viewport and scroll its content if needed.
- Confirmation modals contain a title, an explanation and two text buttons: a secondary Cancel action and a primary confirmation action.

### 12.3. Assessment failure screens

- Use a centered white card up to 480 px wide, constrained to the available space, with a 1 px `#D3D7D2` border and 8 px radius.
- Padding: 48 px vertically and 24 px horizontally; suggested minimum height: 200 px.
- Use a 32 px Lucide status icon.
- Title: Plus Jakarta Sans 16 px / 600, `#1C2421`.
- Description: Inter 14 px, `#485A56`.
- Center the icon, title, explanation and action buttons.
- Stack the actions vertically, centered, with the primary action above the secondary action. Both buttons match the width of the wider action.
- Use this structure for the unable to assess, unexpected error and connection lost screens.

### 12.4. Loading states

**Spinner for single actions:** diameter 24 px, stroke 2 px, color `#485A56`, track `#E2E5E1`. Rotate continuously every 900 ms, `linear`. With reduced motion, show it without rotation and keep a visible loading label.

**Assessment processing:** Display a centered spinner, a page title, a waiting message, and a secondary cancellation action. Style the message as Inter 14 px / 400, `#485A56`. Leave 12 px between title and message and 20 px between message and button. Do not display a progress percentage, countdown or individual processing stages.

**Location search:** Temporarily replace the search icon inside the location field with a loading indicator. Keep the field layout stable. Provide an accessible loading announcement.

**Loading buttons:** Display a 16 px inline spinner with the same 2 px stroke, colors, and continuous 900 ms rotation as the standard spinner. Temporarily disable the action while its request is being processed.

## 13. Motion and transitions

| Interaction | Time | Easing | Rule |
|---|---|---|---|
| Button and link hover, border and color transitions | 180 ms | `ease-out` | No scaling |
| Modal open/close | 200 ms | `ease-out` | Simple movement |
| Keyboard focus | Immediate | — | Visible at once |
| Spinner | 900 ms per turn | `linear` | Only for active work |

- For `prefers-reduced-motion: reduce`, remove non-essential animation and movement.
- Never use bounce, shaking, zoom, animated branding, or long decorative effects.
- **Website start:** show the welcome page directly, without a splash screen, logo animation, introductory fade or artificial delay. Use loading states only while content is really loading.

## 14. Visual accessibility checks

- Target WCAG 2.2 AA.
- Every interactive target is at least 44 × 44 px by design.
- Support 200% text zoom and layouts up to 400% zoom without losing content or causing overlap.

## 15. CSS design tokens

```css
:root {
  /* Surfaces */
  --canvas: #F8F6F2;
  --surface-base: #F4F2EC;
  --surface-card: #FFFFFF;
  --surface-sage: #ECEEEB;
  --surface-selected: #E2E5E1;

  /* Borders */
  --border-soft: #E8E4DC;
  --border-default: #D3D7D2;
  --border-sage: #CAD0C9;
  --border-control: #7D8983;

  /* Text and brand */
  --text-primary: #1C2421;
  --text-strong: #111815;
  --text-secondary: #485A56;
  --text-inverse: #F8F6F2;
  --brand-amber: #E58C3A;
  --amber-active: #B3641B;
  --amber-border: #F5C896;
  --amber-text: #9A591B;
  --amber-text-on-tint: #854D0E;
  --header-bg: #1C2421;
  --logo-on-light: #1C2421;
  --logo-on-dark: #F8F6F2;

  /* Status: text on white */
  --status-positive: #244234;
  --status-attention: #9A591B;
  --status-warning: #C05621;
  --status-error: #B91C1C;
  --status-neutral: #485A56;

  /* Status: badge background and text */
  --badge-positive-bg: #E2E6E2;
  --badge-positive-text: #244234;
  --badge-attention-bg: #FEF3C7;
  --badge-attention-text: #854D0E;
  --badge-warning-bg: #FFEDD5;
  --badge-warning-text: #9A4519;
  --badge-error-bg: #FEE2E2;
  --badge-error-text: #B91C1C;
  --badge-neutral-bg: #ECEEEB;
  --badge-neutral-text: #485A56;
  --status-positive-border: #CAD0C8;
  --status-attention-border: #E8C878;
  --status-warning-border: #EA580C;
  --status-error-border: #DC2626;

  /* Corners */
  --radius-field: 4px;
  --radius-card: 8px;
  --radius-button: 8px;
  --radius-badge: 4px;

  /* Spacing */
  --space-1: 4px;
  --space-2: 8px;
  --space-3: 12px;
  --space-4: 16px;
  --space-5: 20px;
  --space-6: 24px;
  --space-8: 32px;
  --space-12: 48px;
  --space-16: 64px;

  /* Shadows */
  --shadow-base: 0 1px 3px rgba(28,36,33,0.05);
  --shadow-modal: 0 12px 32px rgba(28,36,33,0.12);

  /* Layout */
  --header-height: 64px;
  --content-max: 1200px;
  --form-max: 880px;

  /* Motion */
  --motion-fast: 180ms;
  --motion-modal: 200ms;
  --motion-easing: ease-out;
  --motion-spinner: 900ms;

  /* Fonts */
  --font-heading: 'Plus Jakarta Sans', sans-serif;
  --font-body: 'Inter', sans-serif;
}

@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
  }
}
```

The tokens are shared values. The component rules above define where to use each value. Use the same token names in the app.

## 16. Logo: two color versions

Keep two color versions of the same donapt logo.

| Version | Main logo text | Accent | Use | Suggested file |
|---|---|---|---|---|
| Dark logo for light backgrounds | `#1C2421` | `#E58C3A` | Light surfaces | `donapt-logo-dark.png` |
| Light logo for dark backgrounds | `#F8F6F2` | `#E58C3A` | Dark basalt surfaces | `donapt-logo-light.png` |

- The header uses only the light logo for dark backgrounds, at most 32 px high, with automatic proportional width.
- The welcome page uses the dark logo for light backgrounds, centered horizontally and displayed larger than the header logo.
- Adapt the welcome-page logo size to the available viewport while preserving its proportions. Limit its width to 256 px.
- The PDF report uses the dark logo for light backgrounds.
- Select the logo version according to its background. Do not animate the logo on opening or navigation.
- Use `donapt-favicon.png` as the browser favicon.
