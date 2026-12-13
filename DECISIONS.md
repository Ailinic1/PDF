# Decisions

Running log of judgement calls made while building Emberleaf, since the build ran
non-interactively.

## Naming

- **`Emberleaf`** — from the icon's glowing orange/amber shards (*ember*) and a *leaf*
  of paper. Short, memorable, not a generic "PDF Editor" name. Used as the project
  name, window title, `.desktop` name, and binary name (`emberleaf`).

## Viewer architecture

- **Scene in PDF points, zoom as a view transform.** The `QGraphicsScene` is laid out
  in PDF user space and zoom is applied with `QGraphicsView.setTransform`. Zooming
  therefore never rebuilds the scene, and a click maps to page coordinates with a
  single `mapToScene`, which both annotation tools depend on.
- **Rendering happens on one worker thread** with a 160 MB bitmap cache and a
  one-page-either-side prefetch. A generation counter discards in-flight renders after
  an edit, and a bitmap from another zoom level is stretched as a stand-in so pages
  never flash blank while zooming.
- **The vertical scrollbar is always visible.** Otherwise fit-width oscillates as the
  scrollbar appears and disappears.
- **`needs_pass` documents prompt for a password** via a modal dialog that authenticates
  through PyMuPDF, retries inline on wrong input, and cancels cleanly. Saving keeps the
  existing encryption intact (`PDF_ENCRYPT_KEEP`) on both incremental saves and full
  rewrites, and passwords are never persisted to SQLite.

## Remembering where you left off

- Keyed by **content hash first, path second**. The hash is `SHA-256` of the file size
  plus at most the first 8 MiB, which keeps opening large files fast while surviving a
  rename; the path lookup covers the opposite case, where the bytes changed (for
  example another viewer saved annotations) but the file stayed put.
- **Zoom *mode* is stored, not just the zoom factor**, so a document read in fit-width
  reopens in fit-width at the new window size rather than at a stale pixel zoom.
- State is flushed every 4 s and on close, so a crash loses at most a few seconds.

## Text annotations

- **Real `FreeText` annotations**, created with `page.add_freetext_annot` and
  `annot.update()` so an appearance stream is generated. Verified by rendering the saved
  file with a *fresh* PyMuPDF reader and checking the ink colour actually appears, which
  is what other viewers (Xreader, evince) do.
- **Only the three PDF base fonts** (Helvetica, Times, Courier) are offered. They need no
  font embedding, so files stay small and render identically everywhere.
- **Tool options live in a second toolbar**, not inside the pop-up text box. The box stays
  a plain text area, and changing the size/colour/font while it is open restyles it live,
  so it remains WYSIWYG without duplicating controls.
- **The annotation rectangle is derived from where the text area actually ended up** on
  screen (not from the raw click), so a box that was nudged inwards to stay on screen
  still lands where the user saw it. The rectangle is padded by ~0.45 em because PyMuPDF
  insets FreeText content and an exact-fit rectangle clips the last line.

## Undo/redo and saving

- **Undo is xref-keyed**: each command remembers the object number it created and deletes
  it to undo. Xrefs survive *incremental* saves, which is what in-place `Save` uses.
- **A full rewrite clears the undo stack.** `Save as` (and any in-place save that cannot
  be incremental) runs with `garbage=3`, which may renumber objects, so replaying old
  xrefs would be unsafe. After such a save the document is re-opened from the file just
  written, keeping later in-place saves incremental.

## Highlighting

- **Snapping works on whole words in reading order.** The word nearest each end of the
  drag is located, every word between them is taken, and those words are merged into one
  rectangle *per line*. That is what makes a multi-line sweep look like a marker pen: the
  spaces between words get covered, and the top and bottom hug the text lines rather than
  the arbitrary y positions where the mouse happened to be.
- **Vertical distance is weighted 4x** when finding the nearest word, so a drag slightly
  above a line snaps to the line being pointed at rather than the one above it, and a
  word on the pointed-at line beats one on any other line however far short of the
  pointer it stops: dragging past the end of a paragraph's short last line means that
  line, not the next one down.
- **Reading order comes from the page's layout, not from sorting.** MuPDF's sorted words
  run top to bottom and left to right, which on a two-column article reads straight
  across the gutter, so a paragraph in the left column dragged in half the right one.
  `reading.py` cuts the page into horizontal bands - title and abstract across the page,
  then columns, then a full-width caption, then columns again - and reads each column of
  a band to its end before starting the next. Only lines of running text (four words or
  more) decide where bands and gutters are; author lists, figure labels and equations
  leave gaps that line up by chance, and are filed into the column they sit in
  afterwards.
- **A gutter has to earn its place.** Tables leave gutters too, and reading a table by
  column makes a row impossible to highlight. A gutter only splits a band when one side
  is set as running text (most lines filling it) and wide enough to be a column, and when
  the items either side do not start level row after row the way table cells do. Centred
  lines - titles, author rows, displayed equations - are left out of the running-text
  test rather than counting against it.
- **Strips beside a column are read on their own only when they look like a sidebar**:
  several lines, beside the column's, with their items not starting level with its
  paragraphs. A definition list or a table's first column fails that and stays
  interleaved with what it describes.
- **Snapping stays inside the column the pointer is in.** The column boxes found while
  ordering are kept with the words; a point inside one only snaps to its words, so
  overshooting the end of a paragraph cannot land in the column beside it. Sideways text,
  such as arXiv's identifier down the margin, is ordered last and is only taken when the
  drag is actually on it.
- **Checked against real articles.** Paragraph-by-paragraph drags over fourteen papers
  from arXiv, PLOS, Frontiers and Science highlight 332 of 349 paragraphs exactly, where
  the sorted order managed 6; what is left is inline maths broken into
  fragments and tables. Single-column documents keep exactly the order they had. The
  papers themselves are not in the repository; `tests/test_columns.py` builds an article
  with the same features instead.
- **Pages with no text fall back to the swept rectangle.** Scanned documents have nothing
  to snap to, and a translucent box is more useful than refusing to highlight.
- **A drag is confined to the page it started on.** Cross-page selection would need a
  global reading order across pages for little benefit in a lightweight reader; the end
  point is clamped to the starting page instead.
- **The live preview uses `CompositionMode_Multiply`**, matching how the saved PDF
  highlight composites, so the preview looks like the result.

## Strikethrough

- **Built on the highlight selection engine.** Strikethrough uses the same reading-order
  column-aware word snapping (`snap_selection` in `reading.py`) as the highlight tool,
  guaranteeing that dragging across columns or multi-line paragraphs hugs the text lines
  accurately rather than cutting across arbitrary boxes.
- **Differs visually from highlight.** Whereas highlight paints a translucent rectangular
  quad wash using `CompositionMode_Multiply`, strikethrough renders as a crisp horizontal
  strikeout line running through the vertical center of each text line rectangle. In the
  PDF itself, it generates standard `StrikeOut` annotations (`add_strikeout_annot`).
- **Toolbar menu button and shortcuts.** The strikethrough tool sits on the annotate
  toolbar next to highlight, with its own dedicated color swatch button (defaulting to
  proofreader red `#d32f2f`). It is armed via single-key accelerator `K` (as well as
  `Shift+S`, `X`, and `Alt+S`) and disarms with `Escape` or picking another tool.

## Printing

- **One dialog, not Qt's two.** `QPrintPreviewDialog` and `QPrintDialog` split preview
  and settings across two windows and know nothing of n-up, scaling or annotations.
  Emberleaf's own dialog puts every setting beside the preview, and *Page setup...* still
  reaches the platform dialog for anything printer-specific.
- **Pages are rasterised by MuPDF**, at the chosen quality (150/300/600 dpi, never finer
  than the device), the same way the canvas draws them. Qt cannot paint PDF vectors, so
  this is the only route that prints exactly what the reader sees, annotations and
  unsaved edits included. A raster is capped at 48 megapixels so a huge custom scale
  cannot exhaust memory.
- **The preview and the printer share one painting function** (`PrintJob.paint_sheet`)
  and the preview reads its paper and margins back from the configured `QPrinter`, so
  what is shown is what comes out, hardware margins included.
- **The preview renders only the sheet on screen**, unlike `QPrintPreviewWidget`, which
  paints every page up front; a 500-page document opens the dialog as fast as a short one.
- **Automatic orientation** follows the first page printed and the pages-per-sheet grid,
  choosing the paper orientation that prints that page largest *without* turning it.
  Auto-rotate then turns any individual page that fits better the other way.
- **Copies are written out by hand** when the device cannot make them (a PDF file), in
  collated or uncollated order; a CUPS printer is simply told the count.
- **Layout settings are remembered, job settings are not.** Printer, paper, scaling,
  pages per sheet, quality and so on persist in the state store; the page range, copies,
  odd/even and reverse order reset each time, because a remembered "odd pages only"
  would silently waste paper.
- **An open text box is put down before printing** (as Escape would), so it prints with
  what it holds. An unfinished edit to the page's own text is left alone - it has not
  been applied - so the page prints as it was.
- **Printing over the document itself is refused** when the PDF-file printer points at it.

## Theming

- **One QSS template, two palettes.** `resources/theme/emberleaf.qss` uses `@key`
  placeholders that are substituted at runtime from `theme.PALETTES`. Two separate
  stylesheet files would inevitably drift apart; this way a rule can only ever be
  written once. Unresolved tokens are logged rather than silently shipped.
- **The palette is taken from the icon**, not from a generic dark mode: deep warm browns
  (`#1d120a`-`#4a2c17`) for surfaces, ember orange (`#ff6f00`/`#ff8f00`) for the active
  tool, selection and default buttons, and amber (`#ffd54f`/`#ffca28`) for secondary
  accents and the default highlight swatch. The light theme keeps the same accents over
  warm cream, deliberately avoiding Fusion's cold blue-grey.
- **A `QPalette` is applied alongside the stylesheet** so widgets Qt draws natively - the
  file chooser, the colour dialog - follow the theme instead of reverting to grey.
- The chosen theme is remembered in the same SQLite store as everything else.

## Packaging

- **cairosvg is the icon rasteriser here**, chosen automatically by
  `scripts/gen_icons.py` (order: cairosvg, `rsvg-convert`, `inkscape`, built-in). The
  build log prints which one ran. The built-in fallback is a small Pillow renderer that
  understands exactly the primitives this icon uses - rounded rect, circles, polygons, a
  simple `M/L/Z` path, linear/radial gradients, group-inherited fill/stroke, per-element
  opacity and a Gaussian blur filter - supersampled 4x. It is not a general SVG engine,
  but it means a machine with no SVG toolchain still gets usable icons.
- **`libxcb-cursor0` is a hard runtime dependency** of Qt 6.5+ on X11; without it the app
  aborts with "Could not load the Qt platform plugin xcb". The built binary always
  carries its own copy, so this only constrains running from source, which is what
  `install.sh` checks for and the README calls out.
- **PyInstaller output is ~97 MB** because PySide6 and MuPDF are large. Unused Qt modules
  (QtWebEngine, QtQuick, Qt3D, multimedia, ...) are excluded in the spec. Running from
  source is much lighter, so `install.sh` falls back to a launcher script that runs the
  source tree when `dist/emberleaf` has not been built.
- **`install.sh` does not change the default PDF handler unless `--default` is passed.**
  Silently taking over the system's PDF association is not something an install script
  should do on its own.
- **Everything installs under `~/.local`**, so no root is needed and `uninstall.sh`
  reverses it exactly.

## Scope and polish

- **Single window.** Documents open as tabs (see *Tabs*), and a second launch hands its
  files to the running window instead of opening another (see *One window per session*).
- **Existing annotations are rendered but not editable.** Emberleaf creates and undoes its
  own annotations; it does not offer selection, moving or deletion of annotations that
  were already in the file. That is the natural next feature, not a lightweight one.
- **Window geometry and the chosen theme** are remembered in the same store as the
  per-document state, so there is exactly one place state lives.
- **Escape disarms the active tool**, matching how pointer tools behave elsewhere.

## Testing

- **GUI tests run on Qt's `offscreen` platform**, so the suite needs no display and can
  run over SSH or in CI.
- **The interoperability test uses poppler, not PyMuPDF**, to check the saved file.
  Verifying PyMuPDF's output with PyMuPDF would prove very little; `pdftoppm` is the same
  renderer Xreader and evince use, so if the ink shows up there, it shows up for users.
- **Colour-counting assertions** are used instead of image diffs: they check the thing
  that matters (the annotation is visible in the right colour) without being brittle
  about antialiasing or font metrics.

## Text boxes as live objects

- **The select tool is the default**, and dragging empty space still pans. Rather than
  adding a separate hand tool, a press is only intercepted when it actually lands on a
  text box or one of its handles; everything else falls through to panning.
- **Dragging during a move/resize shows a ghost, and commits on release.** Rewriting the
  annotation on every mouse-move would mean re-rasterising the page ~15 times a second
  while holding the document lock the render thread needs, which stalls the UI and makes
  the page flicker. A translucent preview of the box at its new position is smooth,
  lock-free, and is what comparable editors do.
- **Height rule: the box hugs its text, unless you said otherwise.** MuPDF does not clip
  overflowing FreeText - it spills past the rectangle - so a box must always be big enough
  for its content. Emberleaf therefore re-fits the height when the *content* changes
  (typing, restyling) or when only the width was dragged, but treats a height you dragged
  yourself as a minimum to respect.
- **Wrapping is measured with `pymupdf.get_text_length`** against the same base-14 fonts
  MuPDF uses to lay the annotation out, so the height Emberleaf computes matches what is
  rendered.
- **Styling is read back out of the `/DA` string**, which means Emberleaf can select and
  edit FreeText annotations created by other applications, not only its own.
- **Commands share an `AnnotRef`, not a raw xref.** Undoing a delete re-creates the
  annotation with a *new* object number; without a shared mutable handle, every earlier
  command in the stack would still point at the old number and silently do nothing. The
  registry hands out one ref per live annotation.
- **Existing highlights are still not selectable.** Making text boxes editable was the
  request; giving highlights the same treatment is the obvious follow-on but was left
  out rather than half-done.

## Chapters panel

- **The document's own outline always wins.** Heading detection only runs when
  `get_toc()` comes back empty, because a real outline carries the author's structure and
  exact destinations.
- **Detection uses size and weight against the body text**, not a fixed point size: the
  most common size *weighted by character count* is taken as body text, and a line counts
  as a heading if it is 15% larger (or 2% larger and bold). That adapts to a document's
  own typography instead of assuming one.
- **Lines repeated across more than 30% of pages are dropped** - those are running heads
  and footers, not chapters.
- **Levels come from ranking the distinct heading sizes**, capped at three so the tree
  stays shallow and readable.
- **The scan is capped at 400 pages and takes the document lock one page at a time**, so a
  long document cannot freeze page rendering while it runs on its worker thread.
- **The highlighted chapter is the last one that has started**, i.e. the deepest section
  the reader is currently inside rather than its parent part.
- Detection is a heuristic and says so: when nothing stands out, the panel explains that
  the PDF has no outline and no headings that differ from its body text, rather than
  showing an empty box.

## Editing text in place

The editor used to be a panel: a bordered frame with its own background, a hint label and
Place/Cancel buttons, floating over the page. It worked, but a note looked like one thing
while you read it and something else while you typed in it. PDF-XChange does not do that,
and neither does Emberleaf any more.

- **The editor is a scene item, not an overlay widget.** `InlineTextItem` is a
  `QGraphicsTextItem` parented to the page it belongs to, so it lives in PDF user space:
  it scrolls with the page, zooms with the page, and needs no repositioning code at all.
  An overlay widget would have had to be re-placed on every scroll and zoom, and would
  still have been a rectangle of *widget* sitting on top of a rectangle of *paper*.
- **It borrows MuPDF's own font programs.** `pdffont.qt_family` pulls the Base-14 face out
  of MuPDF (`pymupdf.Font("helv").buffer`) and registers it with Qt, so the editor and the
  saved PDF draw from one set of outlines. A look-alike system font would have re-spaced
  the text the moment the caret appeared.
- **...and registers them before anything else has drawn text.** Nimbus Sans is usually
  installed system-wide too, and the two copies do not rasterise identically - the system
  one comes out about a quarter lighter through a scaled transform. Qt keeps whichever it
  resolved first, so registration happens as the window is constructed, ahead of any
  layout. This was found by measuring, not by reasoning: see `tests/test_inline_editing.py`.
- **Text is laid out at 256 px and the item is scaled down to points.** Qt rounds font
  sizes to whole pixels, so laying out an 11 pt note directly would round every glyph
  advance and the line would visibly re-space against the PDF's. At 256 px the same
  rounding is a 0.2% effect, and the item's scale factor carries it back to exact points.
- **The geometry comes from MuPDF's appearance stream, not from guesswork.** Reading what
  `add_freetext_annot` actually emits shows text starting flush with the rectangle's left
  edge - there is no inset - with the first baseline `1.2 - 0.4 = 0.8` ems below the top
  and a 1.2 em line advance. `FIRST_BASELINE_FACTOR` and `LINE_FACTOR` are those numbers,
  and the editor measures where Qt put its own first baseline and shifts itself to match.
  `TEXT_INSET` is consequently 0, and `required_height` no longer pads by six points it
  never needed.
- **The annotation underneath is hidden while it is edited.** Otherwise the baked-in
  appearance would show through the live text and every glyph would be drawn twice. The
  hide is the PDF `Hidden` flag, it is always put back, and it deliberately does not mark
  the document dirty - opening an editor is not an edit. The page is re-rasterised
  synchronously (`PageRenderer.render_now`) so the swap happens within one frame instead
  of flashing doubled text for a worker round-trip.
- **The selection frame stays away while editing**, for the same reason the panel went:
  a note being edited has to look like a note that is not.
- **The caret is drawn by hand with a cosmetic pen.** Qt's own caret is one *document*
  unit wide, which after the 256 px scale-down is a fraction of a screen pixel - invisible.
  A cosmetic pen keeps it 1.6 px at every zoom.
- **Clicking away keeps what you typed**, as PDF-XChange does, and so do Escape and
  Ctrl+Enter. Committing on focus loss was rejected because reaching for the font size in
  the toolbar would have counted as leaving.
- **Nothing but Delete or undo removes a text box.** Escape used to discard the box being
  typed, which lost work to a key pressed only to get out of the editor. Now Escape puts a
  box down as it is, a box being re-edited keeps the edit, and picking up another tool
  halfway through typing keeps the box too (the new tool stays picked up). A box is taken
  away only by selecting it and pressing Delete, or by Ctrl+Z. An edit to the page's own
  text is different: nothing is written until it is kept, and Escape still drops it.
- **The proof is a pixel comparison, not an eyeball.** `tests/test_inline_editing.py` grabs
  the canvas with a note rendered into the page, opens the editor over it, grabs again, and
  requires the ink to sit in the same place to within half a point with the coverage within
  a few percent. It currently measures a mean difference of about 3/255 and no shift at
  all. That test is what makes "you cannot tell" a claim rather than an opinion.

## Tabs

One window, many documents - the layout PDF-XChange uses, and the reason the window had
to stop owning "the" document.

- **A tab owns everything about its document.** `DocumentTab` holds the `PdfDocument`, its
  canvas, its rasteriser, its undo stack and its chapter scan. Nothing about one document
  lives in the window any more, which is what makes the isolation real rather than
  hopeful: there is no shared undo stack to leak an edit from one file into another.
- **The window's `doc`, `view` and `undo_stack` became properties** that read through to
  the tab in front. Every existing call site kept working, and the ones that could now be
  reached with nothing open are guarded - which is a genuine new state, because closing
  the last tab used to be impossible.
- **Background tabs cannot drive the toolbars.** A hidden canvas still receives resize
  events, and a fit-width triggered by one would otherwise rewrite the zoom box for the
  document actually on screen. Every per-tab signal is wrapped so it only runs for the tab
  in front. The chapter scan is the deliberate exception: its result is stored on its own
  tab whatever is in front, so switching to a tab that finished scanning in the background
  shows its chapters immediately.
- **Page and zoom are restored the first time a tab is shown, not when it is opened.** A
  tab that has never been displayed has a viewport a few pixels across; fitting to that
  picks an absurd zoom, and the re-fit when it is finally shown anchors on the middle of
  that nonsense and lands several pages away. `fit_width`/`fit_page` now refuse to measure
  a viewport that small, and remember the mode so the resize that comes with being shown
  does the fitting properly.
- **The page cache follows the tab in front:** 160 MB for the document you are looking at,
  24 MB for each of the others. Eight tabs should not mean eight full bitmap caches, and a
  background tab that keeps a few pages comes back instantly.
- **Opening a file that is already open selects its tab** instead of opening a second copy
  of it, which would give the same file two independent sets of unsaved changes.
- **Closing asks per document, and so does quitting**, switching to whichever tab it is
  asking about so the question is never ambiguous.
- **The session comes back.** The open paths and which one was in front are stored in the
  same SQLite file as everything else, and reopened on the next launch; `--no-restore`
  starts empty. Restoration reads both settings before opening anything, because opening
  each tab writes the session back out.
- **Close buttons are drawn, not styled.** Qt's own close button comes from the widget
  style and vanishes under a stylesheet, so each tab carries a small `QToolButton` with a
  cross Emberleaf paints in the theme's own colour. Its handler looks the tab up by widget
  rather than by index, because closing and dragging renumber them.

## Tab groups

Chrome's tab groups, as closely as a `QTabBar` allows.

- **A group is always one unbroken run of tabs.** Membership is recorded on each tab, and
  every operation keeps a group's tabs side by side: adding a tab moves it to the end of
  the group, taking one out sets it down just to the group's right, and a new group
  gathers its tabs where the leftmost of them was. Everything else - the chip on the first
  tab, the underline, folding, moving the group - can then assume a run.
- **The chip is a widget riding on the first tab, not a tab of its own.** As a left-side
  tab button it takes its own space, travels with its tab when Qt animates a drag, and
  takes its own clicks, so clicking it folds the group instead of selecting the tab under
  it. A pseudo-tab for each chip would have put a non-document into every index the
  window counts, from `Alt+n` to the session's remembered tab. When the first tab
  closes, or is dragged elsewhere, the chip moves to the new first tab; Qt deletes a
  removed tab's buttons, so the chip is unhooked before a tab is removed.
- **A folded group keeps its first tab, emptied down to the chip.** Its other tabs are
  hidden. The document in front cannot be folded away, so folding its group first moves
  to the nearest tab outside it, to the right if there is one; a group holding every open
  document stays open. Anything that brings a folded tab forward - opening that file
  again, the save prompt on quit - unfolds its group. `Ctrl+Tab` and `Alt+n` skip folded
  tabs, as Chrome's do.
- **Where a dragged tab lands decides its group.** Qt drags single tabs; once the drop
  settles, a tab between two tabs of one group joins it, a tab beside its own group stays
  in it, and anything else leaves. A folded group cannot be dropped into, where the tab
  would vanish. Dragging the chip moves the whole group: a marker shows the gap it will
  land in, and a gap inside another group is nudged to that group's nearer end.
- **The editor is a popup like Chrome's bubble.** It opens with the name field focused,
  so a new group can be named by just typing; the name and colour apply as they change,
  and Enter or a click outside puts it away.
- **Colours are stored by name.** Nine mid-tones, readable under the chip's dark lettering
  and visible as a line on both themes, handed out in order to groups that do not have
  one yet. The session stores each group's name, colour, fold and member paths, so a file
  missing at the next start just drops out of its group.

## Editing the PDF's own text

A PDF has no paragraphs. It has instructions to draw glyphs at coordinates, so changing a
word means taking a paragraph apart, setting it again and putting it back where it was.
This is the part of PDF-XChange that is genuinely hard, and the decisions here are about
how much fidelity is worth insisting on. The answer, after a first version that set a
whole paragraph in one style and let Qt re-wrap it, is: all of it. Text that changed
style or jumped sideways the moment it was clicked was the most visible flaw the editor
had.

- **The unit of editing is a paragraph, and a paragraph is a sequence of runs.** Each run
  keeps its own font, size, colour and baseline shift, so a bold phrase, an italic title,
  a word in red and a footnote mark all come through an edit as they were. An edit is
  mapped back onto the runs character by character: what survived keeps its style, what
  was typed takes the style of the text it was typed after, what replaced something takes
  the style of what it replaced. In the editor itself each character carries its style
  index as a format property, which Qt hands on to typed text, so the two agree. Paste is
  plain text, in the style of where it lands.
- **Extraction is taken apart and put back together.** MuPDF groups lines into blocks in
  the order the page draws them, so a paragraph whose middle has been rewritten (the new
  lines are drawn last) comes back in pieces; pieces that continue each other's line grid
  in the same column at the same size are joined again. Lines are read character by
  character (`rawdict`), because some writers count a trailing space as part of a line
  and others do not, and comparing line ends needs to know where the ink stops.
- **How a paragraph is set is read off the page.** Ragged, centred, flush right or
  justified; which lines open a paragraph and so carry its indent; where the hard line
  breaks are - a line that stops with room to spare for the next word was broken on
  purpose, as in an address, a title or the end of a paragraph that shares a block with
  the next; and how wide its column is, from the paragraphs that share its left edge and
  anything set beside it. A centred title stays centred when it gets longer, a date stays
  flush right, an address keeps its lines.
- **Line breaks are kept, not recomputed.** Re-wrapping a paragraph with Emberleaf's
  measurements does not reproduce its writer's breaks: TeX and MuPDF squeeze spaces to fit
  a word onto a justified line, Word and LibreOffice kern, and every one of those
  differences moves a word. So the layout keeps every original line that comes through an
  edit word for word in the same place in the text, wraps afresh only from the first
  changed line, and falls back in with the original breaks as soon as the wrap meets them
  again. A justified paragraph's spaces may be squeezed when re-wrapping, but never
  further than its own lines already squeeze them.
- **Only lines that change are touched.** Before the edit and after the point where the
  wrap rejoins the original, lines keep their original glyphs exactly; correcting a word
  in the middle of a long paragraph rewrites a line or two.
- **The editor shows the layout that will be written, and nothing else.** Qt does not
  wrap the text: the typesetter decides every line break - a line separator in the
  editor - and, in justified text, every gap, set as word spacing on the spaces. Breaks
  are changed by swapping a space for a separator, so no position in the text moves and
  the caret stays put; the swaps join the keystroke that caused them in the undo history.
  Lines that still match the page are not drawn by the editor at all: the page's own
  rendering shows through, in the document's own font with its own kerning, and only the
  lines being replaced are covered in the paper's colour and drawn. Opening a paragraph
  therefore changes nothing on screen but the caret, and what is on screen while typing is
  what is saved - both checked pixel by pixel.
- **Fonts: the document's own, then the installed copy, then Base-14.** The embedded
  program is used when it has every glyph needed. PDF writers subset fonts, and
  LibreOffice, Word and MuPDF itself strip the Unicode table from the subset, so for most
  documents it cannot write a single new word; the same face is then usually installed
  (the document was made on a machine like this one), and fontconfig finds it by its
  PostScript name, by family and style, or as a metric-compatible twin (Liberation for
  Arial and Times New Roman, Carlito for Calibri, Caladea for Cambria) - never a mere
  lookalike, whose different widths would re-wrap the paragraph. Only then does a Base-14
  face stand in. A font the PDF does not embed at all is drawn by every viewer with a
  Base-14 substitute, so that is what new words in it are set in too. Font names are
  matched with punctuation and subset prefix stripped, and a near match may not add a
  weight or slant the span does not have - `Charis SIL Bold` is not the program for a span
  in plain `CharisSIL`.
- **A whole installed font is cut back down on save.** Writing with an installed face
  embeds all of it, a few hundred kilobytes; on the next save MuPDF's subsetter reduces
  it to the glyphs used. That only happens on a full rewrite, which discards the undo
  history anyway, so no later redo can need a glyph that is gone.
- **Old glyphs are removed, not painted over.** The redaction carries no fill, so nothing
  is covered with a white box, and images and vector art under the text are explicitly
  preserved. MuPDF removes every character whose box so much as touches the redaction
  rectangle, and in faces with tall ascenders line boxes overlap, so each line is
  cleared only in the band no other line occupies.
- **Undo restores the page's content stream and resources verbatim.** Reversing a text
  edit by typesetting the old words again would only be approximately right; keeping the
  bytes from before the edit is exactly right. The snapshot includes the page's
  `/Resources`, because content and resources only make sense together: rewriting text
  can embed a font, and both redaction and content cleaning drop fonts a page no longer
  uses, so an older stream put back on its own could name fonts that are not there. Redo
  replays the page state the first attempt produced rather than re-typesetting against a
  description of a page that no longer exists.
- **Editing text means the file is rewritten on save, not appended to.** Redaction rules
  out an incremental save. The rewrite goes to a temporary file beside the original which
  is then moved into place, so an interrupted save leaves the original intact - and
  because MuPDF will not rewrite the file it has open, this is also the only way to save
  over it at all.
- **A paragraph that grows says so.** Extra lines continue below on the same pitch, and
  nothing underneath moves out of the way - a PDF has no document flow to reflow - so the
  status bar reports the growth rather than letting the reader discover the overlap.
- **What is left out, deliberately:** rotated and vertical text is not offered for
  editing; there is no way to change a run's style from the editor (it is for correcting
  text, not restyling it); and text inside form fields is not touched. Lines above the
  first change are never pulled up to fill space an edit freed, which a word processor
  would do, because keeping them glyph for glyph is worth more here.

## Packaging the Qt dependency it cannot assume

Qt 6.5 and later will not load their X11 platform plugin without `libxcb-cursor.so.0`,
and that library is not installed by default on Linux Mint. Until now the build simply
warned about it and told the reader to `sudo apt install libxcb-cursor0` - which turns
"download and run" into "download, find the terminal, and have an administrator". A
single-file binary that cannot start is not much of a binary.

`build.sh` fetches the package with `apt-get download` (which needs no root, because it
downloads rather than installs) and drops the one shared object into `build/vendor/`. The
spec bundles anything found there at the root of the bundle, which is on the library
search path at startup. Everything that library itself needs is part of a standard
desktop already, so one file is enough. If the download is not possible the build carries
on and says what it could not do, and `install.sh` only warns when it is actually
installing the source launcher, which runs against the Qt in your virtualenv rather than
the bundle's.

It vendors the library *unconditionally*, rather than only when the build host lacks it.
The host is the one machine whose answer does not matter: what decides whether the binary
starts is the machine it is carried to. Conditioning the bundle on this machine's
packages would mean the same commit produces a portable binary or a fragile one depending
on who ran the build, which is not a property a release artifact should have. The cost is
23 KB in a 97 MB file.

That conditional was also, for a while, wrong in the more embarrassing direction. The
check was `ldconfig -p | grep -q ...` under `set -o pipefail`: `grep -q` exits at the
first match, `ldconfig` is killed by `SIGPIPE` still writing its ~1400 lines, and
`pipefail` adopts that 141 as the pipeline's status - so a *successful* match read as a
failure, and the script reported the library missing precisely when it was installed. The
surviving check in `install.sh` reads `ldconfig` into a variable and greps that; no pipe,
nothing to mis-score. It is worth remembering that `pipefail` and early-exiting readers
like `grep -q`, `head` and `read` disagree by design.

## One window per session

Launching Emberleaf twice used to give two independent processes, and that showed up in
two ways. Each was its own entry on the Cinnamon panel, so "open this PDF" from the file
manager produced a second window rather than a tab. Worse, every new process restored the
last session before opening its own file, so the second window held the first one's
documents *plus* the new one - the "old window stays, and another appears with both"
effect. Both are the same bug: there should only ever be one process.

- **The first launch becomes the primary; later ones hand over and exit.** The primary
  holds an exclusive `flock` on a file in `$XDG_RUNTIME_DIR/emberleaf/` and listens on a
  Unix socket beside it. A later launch connects, sends one JSON line of absolute paths
  (resolved in *its* working directory, which may differ) and leaves once the primary has
  closed the connection - its receipt that the message was read.
- **The check happens before Qt is imported.** A launch that only forwards a file never
  starts a GUI; with the `.deb` build it is in and out in about a sixth of a second.
- **The socket is bound before Qt exists, too, and Qt adopts the descriptor**
  (`QLocalServer.listen(fd)`). The window between taking the lock and listening is a few
  system calls, and anything that connects before the event loop runs simply waits in the
  backlog. Opening five files at once from Nemo - five launches racing - lands them all in
  one window; a launch that finds the lock held but nobody answering retries for up to
  ten seconds while the primary starts up.
- **`flock`, not a PID file.** The kernel drops the lock when the process dies, however it
  dies, so a crashed primary can never strand the next launch. The socket file it leaves
  behind is stale by definition once the lock is free, and the new primary removes it.
- **If the primary is wedged** - holding the lock but never answering - a launch gives up
  waiting and runs on its own. Two windows are better than none.
- **The desktop entry passes `%F`**, all selected files in one launch, rather than `%f`,
  which has the file manager start one process per file. It also declares
  `SingleMainWindow=true`, which tells the desktop not to offer "open a new window".
- **Coming forward needs the launcher's timestamp.** Window managers refuse focus requests
  that do not follow a user action - that is focus-stealing prevention - so a plain
  `activateWindow` from the primary usually just flashes the panel entry. The launcher
  puts the time of the click in `DESKTOP_STARTUP_ID` (`..._TIME<n>`); the forwarding
  launch passes that along, and the primary quotes it in `_NET_ACTIVE_WINDOW`, which is
  exactly what that field is for. Without a timestamp (a launch from a terminal) it falls
  back to Qt's request.
- **The forwarding launch's busy cursor is ended explicitly.** Startup notification
  normally ends when the new process maps a window, and this one never does, so the
  primary sends the `remove` message on its behalf rather than leave the cursor spinning
  until the desktop gives up. Both X11 messages go through Xlib via `ctypes` - Qt exposes
  neither - and quietly do nothing without an X display.

## Find

- **Emberleaf builds its own search text instead of using MuPDF's `search_for`.** MuPDF
  returns one rectangle per line of a hit with nothing to say which belong together, so a
  phrase that wraps would count as two matches and could not be highlighted or stepped
  through as one. Each page becomes one string with every character's box kept alongside;
  a hit maps straight back to its characters, which are merged into one rectangle per
  line. Line breaks and runs of whitespace collapse to one space on both sides, so
  "fox jumps" finds "fox" at the end of one line and "jumps" at the start of the next.
- **Only the strings are cached**, keyed by page and dropped when that page is edited.
  Character boxes are rebuilt for the pages that actually hit. Re-searching as you type
  is then a string scan per page; the boxes for a thousand-page document never sit in
  memory at once.
- **The scan runs in 25 ms slices on the GUI thread**, not on a worker. The document is
  already shared with the render thread under a lock, and a third party contending for it
  would make page rendering stutter during exactly the moment you are looking for
  something. Slicing keeps typing responsive without that.
- **It starts on the page being read and wraps**, so the first hit selected is the next
  one *after* where you are, not the first in the document. The match list itself is
  kept in document order, so "3 of 17" means what it says; while the scan is still
  running the total is shown as "17+".
- **Case-insensitive by default, with a *Match case* toggle.** Case folding is done one
  character at a time and only where it keeps the length, so offsets in the folded text
  still point at the right characters.
- **Hits are drawn as a canvas overlay, never written to the PDF**, with the same
  multiply blending as the highlighter so the text stays legible: amber for every hit,
  ember orange for the current one. Closing the bar or switching tabs clears them.
- **Editing a page re-searches only that page**, and the current hit is kept by value, so
  adding a highlight to the word you just found does not throw you back to the first
  match.

## The .deb

- **A Debian package, because that is what Mint installs.** Double-clicking it opens the
  package installer; `apt` resolves its few dependencies; `apt remove` takes it away.
  Desktop database, icon cache and MIME registration are refreshed by the triggers those
  packages already install, so no maintainer scripts are needed.
- **It ships the one-directory PyInstaller build in `/opt/emberleaf`**, not the single
  file. A one-file binary unpacks ~250 MB to a temporary directory on every launch; with
  one window per session, most launches only hand a file over, and paying that unpacking
  cost just to send one line down a socket made no sense.
- **Its dependencies are the system pieces the bundle does not carry**: a glibc at least
  as new as the build machine's, and the X11/GL/font stack any desktop already has. Qt,
  Python and MuPDF are inside the bundle, and so is `libxcb-cursor`.
- **The package and `install.sh` use the same desktop-file ID**, so a default-handler
  choice made for one carries over to the other. The flip side is that a `~/.local` copy
  shadows the package, which `build_deb.sh` warns about.

## The editing suite (1.3)

- **One Qt-free module, `ops.py`, does every page and document operation**, and both the
  window and the command line call it. That keeps the operations testable on their own
  and means the CLI and the menus can never disagree about what "split by bookmarks" or
  "page numbers" produce.
- **Page edits are undone by whole-document snapshots.** Rotating, deleting, inserting
  or reordering pages changes page numbers under every annotation command on the stack,
  so these edits save the document's bytes (`tobytes(garbage=0)`, which keeps object
  numbers) and undo puts them back. Snapshots are capped at 400 MB in total; the oldest
  page edits fall off the undo stack first. Undo stays strictly last-in-first-out, so an
  annotation command never runs against a page list it did not see.
- **Pages are drawn unrotated and turned by the canvas.** The renderer applies the page's
  derotation matrix and the page item carries the rotation, so a scene point maps to the
  same unrotated PDF point whatever the page's `/Rotate`. Every tool works on a turned
  page without its own maths, and a drawing lands where the pointer was.
- **Rectangles and ellipses are deflated by half their border** when created and when
  moved, because MuPDF grows the box by that much on every appearance update; without it
  a shape crept outward each time it was nudged.
- **Redaction is two steps**: marks first, then *Apply*, with a confirmation, because
  applying removes the text for good. The Find-and-redact command marks every match so
  the result can be checked before it is applied.
- **Password-protected files keep their protection.** The password asked for on opening
  is kept with the tab and used again on save; a copy without the password is a separate,
  explicit command.
- **A drawn signature is never stored on disk.** It lives in memory for the session, so a
  shared machine never offers someone else's signature.
- **Form filling follows other readers**: a click with the plain select tool fills a
  field, as well as with the Fill form tool. PyMuPDF ignores an empty value, so clearing a
  field writes an empty `/V` on the field that owns it.
- **The command line is the same program.** `emberleaf merge ...` runs the CLI when the
  first argument is a known command and not an existing file, so `emberleaf report.pdf`
  still opens the window, and a file actually called `merge` still opens too.
- **Known limits.** Text stamps and typed text boxes on a turned page are placed
  correctly but drawn upright to the page, not to the screen. After a page edit the next
  save rewrites the whole file instead of appending, and clears the undo history, because
  an incremental save cannot follow a reordered page tree.
