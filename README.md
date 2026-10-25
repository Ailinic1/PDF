# Emberleaf

> **Emberleaf** — *ember* for the glowing amber shards in its icon, *leaf* for a page of
> paper: a fast, warm-toned PDF reader and annotation editor that stays out of your way.

A lightweight desktop PDF editor for Linux (built and tested on Linux Mint / Cinnamon),
inspired by PDF-XChange Editor. It prioritises speed and a small footprint over
feature-completeness: open a PDF, read it, mark it up, and have those marks be **real PDF
annotations** that any other viewer can read.

![Emberleaf, dark theme](resources/screenshots/dark.png)

<details>
<summary>Light theme</summary>

![Emberleaf, light theme](resources/screenshots/light.png)
</details>

## What it does

- **One window, many tabs.** Open as many documents as you like; each one is a tab in
  the same window, so the panel shows one Emberleaf, not one per file. Opening a PDF from
  the file manager while Emberleaf is running adds a tab to the window you already have
  and brings it forward, rather than starting a second copy. Each tab keeps its own
  page, zoom, undo history and chapter list, so an edit in one can never touch another.
  Middle-click or the cross on a tab closes it, `Ctrl+Tab` cycles, `Alt+1`...`Alt+9` jump
  straight to one, and the documents you had open come back the next time you start.
- **Tab groups, as in Chrome.** Right-click a tab and *Add tab to new group*: the tab
  gets a coloured chip and a line of its colour underneath, and a small editor opens to
  name the group and pick from nine colours. *Add tab to group* moves another tab in
  beside it; dragging a tab between two of a group's tabs adds it, dragging it clear takes
  it out. Click the chip to fold the group down to just the chip (showing how many tabs
  it holds) and again to open it; drag the chip to move the whole group; right-click it to
  rename, recolour, open a PDF straight into the group, ungroup or close every tab in it.
  `Ctrl+Tab` and `Alt+1`...`Alt+9` skip folded tabs, and groups, names, colours and folds
  come back with the session.
- **Find with `Ctrl+F`.** A slim bar opens over the pages; type and every match is
  washed in amber while the current one glows orange, with a running "3 of 17" count.
  `Enter`/`F3` steps forward, `Shift+Enter`/`Shift+F3` back, both wrapping around. The
  search starts from the page you are reading, ignores case unless you turn on *Match
  case*, finds phrases that wrap onto the next line, and runs in small slices so typing
  never stalls on a long document. Switch tabs and it searches the one in front.
- **Fast rendering.** Pages are rasterised on a worker thread with a bitmap cache and a
  one-page prefetch, so scrolling and zooming stay smooth. Zoom is a pure view transform,
  so it never rebuilds the page layout.
- **Text boxes are live objects.** Click to drop one, or drag out the size you want. Text
  wraps inside the box and the box auto-fits its content. Afterwards you can select it,
  drag it around, resize it from any of eight handles, double-click to re-edit the text,
  restyle it from the toolbar, nudge it with the arrow keys, or delete it — all undoable.
  Each one is a real `FreeText` annotation with a generated appearance stream, not a
  flattened image, and Emberleaf can edit FreeText written by other applications too.
- **Editing happens on the page itself.** There is no editor panel and no overlay window:
  the caret simply appears in the note, in the same font, size, colour and position the
  PDF will use, because the editor draws with MuPDF's own font programs on MuPDF's own
  baseline grid. A note looks identical whether or not you are typing in it — checked by
  a test that compares the two renderings pixel by pixel.
- **Edit the PDF's own text, in place.** Not just annotations on top of it: pick the Edit
  text tool, click a paragraph, and type. Nothing moves when you click — not a pixel —
  and as you type, only the lines you have changed re-flow, exactly as they will be
  saved. Bold, italic, coloured and raised words keep their own face, size and colour,
  and what you type takes the style of the text around it. Indents, centred titles,
  flush-right dates, the lines of an address and justified paragraphs all stay as they
  were set, and every line your edit does not reach is left untouched glyph for glyph.
  New words are set in the document's own font, or in the installed copy of it when the
  PDF only carries a subset. Undo restores the page exactly, byte for byte.
- **A real highlighter.** Drag across text and the highlight snaps to the words
  underneath, merged into one rectangle per line, so a multi-line sweep looks like a
  marker pen rather than a loose translucent box. It reads a page the way you do: on a
  two-column research article a drag stays in the column it started in, a figure
  caption or sidebar is not swept up with the paragraph beside it, a table is taken
  row by row, and the arXiv stamp down the margin is left alone. Pages with no
  extractable text fall back to the swept rectangle.
- **Strikethrough.** Drag across text to strike it out (`K`). Like the highlighter, it snaps
  to words underneath in layout-aware reading order, but renders as a clean strikeout line
  through the text and saves as a real PDF `StrikeOut` annotation.
- **A chapters panel.** The left dock lists the document's outline; when a PDF has no
  outline, Emberleaf infers one from heading font size and weight instead. Click to jump,
  filter by name, and the chapter you are reading stays highlighted as you scroll.
- **It remembers where you were.** Page, zoom level and zoom *mode* are stored per
  document in SQLite, keyed by content hash so the memory survives a rename.
- **Proper saving.** Annotation-only saves are incremental, appended to the existing file
  so they stay readable everywhere. Editing the page's own text rules that out, so the
  file is rewritten — via a temporary file that is moved into place, never over the
  original in flight.
- **Undo/redo** for every annotation action, and for text edits — which restore the
  page's content stream verbatim rather than typesetting the old words again.
- **Warm themes.** Dark and light palettes both taken from the application icon, applied
  through a Qt stylesheet so the whole app feels like one piece.

## Requirements

- Python 3.11+
- Linux with X11 or Wayland
- **`libxcb-cursor0`** — Qt 6.5+ refuses to start on X11 without it. You only need to
  install it to run **from source**; the binary from `build.sh` bundles its own copy.

  ```bash
  sudo apt install libxcb-cursor0
  ```

Python dependencies: PySide6 (GUI), PyMuPDF (rendering *and* annotation editing), Pillow
and optionally cairosvg (icon generation). SQLite comes with Python.

## Quick start (from source)

```bash
git clone https://github.com/Ailinic1/PDF.git emberleaf
cd emberleaf
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m emberleaf                     # or: .venv/bin/python -m emberleaf file.pdf
.venv/bin/python -m emberleaf --no-restore        # ...without reopening last time's tabs
```

Note: running `python -m emberleaf` from the project root works because the package lives
in `src/`; if you run it from elsewhere, set `PYTHONPATH=/path/to/emberleaf/src`.

## Install on Linux Mint (.deb)

```bash
./scripts/build_deb.sh      # builds dist/emberleaf_<version>_amd64.deb
sudo apt install ./dist/emberleaf_1.2.0_amd64.deb
```

Or double-click the `.deb` in the file manager to install it with the package
installer. The package installs to `/opt/emberleaf` with an `emberleaf` command in
`/usr/bin`, adds Emberleaf to the menu with its icon, and offers it for PDFs under
*Open With*. Remove it with `sudo apt remove emberleaf`.

`apt` also brings in the fonts the package recommends - Liberation, Carlito and
Caladea, drawn to the same widths as Arial, Times New Roman, Calibri and Cambria - so
words typed into a document made in Word or LibreOffice are set in a face that matches.

It ships the one-directory build rather than the single file below: nothing is
unpacked on each launch, so it starts faster. If you installed an earlier version
with `install.sh`, run `./scripts/uninstall.sh` first: a copy in `~/.local` comes
first on the `PATH` and in the menu, and would keep running instead of the package.

## Build a single-file executable

```bash
./scripts/build.sh          # generates icons, then runs PyInstaller
```

This produces `dist/emberleaf` (~111 MB — PySide6 and MuPDF are large; running from
source is much lighter). The build script regenerates `resources/icons/*.png` and
`packaging/emberleaf.ico` from `resources/icon.svg` and prints which rasteriser it used.
It also fetches `libxcb-cursor0` (no root required) and bundles it — always, not just
when this machine lacks it — so the binary starts on X11 wherever it is copied.

## Install and set as the default PDF viewer

```bash
./scripts/install.sh              # installs into ~/.local, no root needed
./scripts/install.sh --default    # ...and registers Emberleaf for application/pdf
```

`install.sh` installs:

| What | Where |
| --- | --- |
| binary (or a source launcher, if you have not built one) | `~/.local/bin/emberleaf` |
| desktop entry | `~/.local/share/applications/emberleaf.desktop` |
| icons (16–512 px + SVG) | `~/.local/share/icons/hicolor/<size>x<size>/apps/` |
| saved state | `~/.config/emberleaf/state.db` |

To change the default handler yourself, at any time:

```bash
xdg-mime default emberleaf.desktop application/pdf
xdg-mime query default application/pdf        # confirm
```

To remove everything:

```bash
./scripts/uninstall.sh            # add --purge to also delete ~/.config/emberleaf
```

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| `Ctrl+O` | Open |
| `Ctrl+F` | Find in the document |
| `Enter` / `F3` / `Ctrl+G` | Next match |
| `Shift+Enter` / `Shift+F3` / `Ctrl+Shift+G` | Previous match |
| `Esc` (in the find bar) | Close the find bar |
| `Ctrl+S` / `Ctrl+Shift+S` | Save / Save as |
| `Ctrl+Z` / `Ctrl+Shift+Z` | Undo / Redo |
| `S` / `T` / `E` / `H` | Select / Text / Edit text / Highlight tool |
| Double-click | Edit the text box under the pointer, caret where you clicked |
| `Enter` / `F2` | Edit the selected text box |
| `Del` | Delete the selected text box |
| Arrow keys | Nudge the selected box (`Shift` for 10× steps) |
| `Esc` | Put down the text box, keeping it; or let go of the selection, or disarm the active tool |
| `Ctrl+Enter` | Keep the text you are typing (clicking away does the same) |
| `Ctrl` + mouse wheel | Zoom at the pointer |
| `Ctrl++` / `Ctrl+-` | Zoom in / out |
| `Ctrl+1` / `Ctrl+2` | Fit width / Fit page |
| `Ctrl+←` / `Ctrl+→` | Previous / next page |
| `PgUp` / `PgDn` / `Home` / `End` | Page navigation |
| `Ctrl+W` | Close the current tab |
| `Ctrl+Tab` / `Ctrl+Shift+Tab` | Next / previous tab |
| `Alt+1`...`Alt+8`, `Alt+9` | Jump to tab, or to the last one (folded groups are skipped) |
| Right-click a tab | Add it to a new or existing group, or take it out of one |
| Click / drag / right-click a group's chip | Fold or unfold it / move the whole group / name, colour, ungroup, close |
| `F9` | Show/hide the chapters panel |
| `Ctrl+Shift+L` | Toggle light/dark theme |

## Tests

```bash
./scripts/run_tests.sh
```

GUI tests run on Qt's offscreen platform, so no display is needed. They cover rendering
and navigation, page/zoom memory across a rename, the text and highlight tools end to
end, the full text-box lifecycle (drag out, move, resize, re-wrap, re-edit, restyle,
delete, undo/redo), a **pixel-comparison test** that opens the in-place editor over a
note and insists the canvas does not change, the chapters panel against both a real
outline and a document with none, tabs (three documents open at once, with independent
histories, per-tab page memory and session restore), tab groups (made from the tab menu,
named and recoloured in the chip's editor, folded by clicking the chip, tabs dragged in
and out, the whole group dragged by its chip, and brought back by the session), editing the page's own text
(through the tool, including a justified paragraph in an embedded font, with the
neighbouring paragraph checked pixel-for-pixel and undo checked byte-for-byte), keeping
its formatting (bold, italic, colour and a superscript through an edit, a centred title,
a flush-right date and an address, opening every paragraph without a pixel changing, and
a subset font topped up from the installed copy and cut back down on save), find
(counts checked against MuPDF's own search, a phrase wrapping across lines, match case,
stepping and wrapping, following tabs), highlighting a generated two-column article
(every paragraph in either column exactly, a drag across the gutter, a margin stamp, a
sidebar and a table), single-instance hand-off (real launches as
separate processes, several at once, and recovery after the running copy is killed), and —
importantly — an
**interoperability test** that renders the saved annotations
with poppler's `pdftoppm`, the same engine Xreader and evince use, and asserts the ink
actually appears.

## Project layout

```
src/emberleaf/      application package
  app.py            entry point
  instance.py       one Emberleaf per session: lock, socket, hand-off of files
  listener.py       the running window's end of that socket
  x11.py            bringing the window forward, ending the launch's busy cursor
  mainwindow.py     toolbars, actions, document lifecycle
  tabs.py           one open document per tab, and the empty state
  groups.py         tab groups: the chip and its editor
  search.py         Ctrl+F: per-page text index and the incremental search
  findbar.py        the find bar
  viewer.py         the page canvas and the pointer tools
  render.py         threaded rasteriser + bitmap cache
  document.py       PyMuPDF wrapper: rendering, text geometry, annotations, saving
  reading.py        reading order: columns, bands, sidebars and tables
  textedit.py       taking a paragraph apart and setting it again
  sysfonts.py       finding the installed copy of a font a PDF only has a subset of
  commands.py       undo/redo
  db.py             SQLite state store
  outline.py        chapter extraction and heading detection
  chapters.py       the chapters dock
  theme.py          palettes and QSS substitution
  inline_edit.py    the in-place, chrome-free text editor
  pdffont.py        the fonts the page is drawn in, handed to Qt
  widgets.py        colour swatch button
resources/          icon.svg, generated icons, QSS theme, screenshots
packaging/          .desktop entry, PyInstaller spec, .ico
scripts/            build, .deb, install, uninstall, icon generation, tests
tests/              offscreen GUI tests and the poppler interop test
```

## Design decisions

Every judgement call made while building this — and why — is recorded in
[`DECISIONS.md`](DECISIONS.md).

## Licence

MIT.
