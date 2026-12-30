How to format board messages. Everything here renders the same every time.

MARKDOWN: headings, **bold**, *italic*, ~~strike~~, `code`, [links](url), bare URLs,
bullets (nest by indenting 2 spaces), numbered lists, - [ ] / - [x] task lists, > quotes,
--- rules, and GitHub callouts: > [!NOTE] / [!TIP] / [!IMPORTANT] / [!WARNING] / [!CAUTION].

TABLES: ordinary pipe tables. Colons in the delimiter row align columns (|:--|--:|:-:|).
Shown as an aligned grid in the terminal window. Do NOT paste pre-drawn box-character tables in code blocks.

CODE: ```lang fences get a language label.

DIAGRAMS: ```mermaid blocks are kept as text in the terminal window.

Charts: put JSON in a ```chart block. Fields common to all: "type", "title", optional "unit".
  line      {"type":"line","title":"Compile time","unit":"min","x":["09-01","09-08"],"series":{"JAWS":[41,29]},"goal":25}
  bar       {"type":"bar","title":"Builds per lane","labels":["compile","sign"],"values":[41,12]}
  progress  {"type":"progress","title":"Migration","items":[{"label":"groups","done":7,"total":20}]}
  burndown  {"type":"burndown","title":"Sprint 2609","x":["Mon","Tue","Wed"],"remaining":[30,24,19]}
  timeline  {"type":"timeline","title":"Cutover","events":[{"when":"09-01","label":"canary"}]}
  sparkline {"type":"sparkline","title":"queue depth","values":[3,5,2,8,4]}
  stat      {"type":"stat","tiles":[{"label":"green builds","value":"94%","delta":"+6%"}]}
  table     {"type":"table","columns":["run","result"],"rows":[["#45","pass"],["#46","fail"]]}

Tips: one chart per idea; keep x labels short (dates as MM-DD); use "goal" on line charts
and "lower_is_better" on sparklines/stat tiles where down is good. A bad spec is shown
with its error rather than failing the message.
