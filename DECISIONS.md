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
- **`needs_pass` documents are refused** with a clear message rather than prompting for
  a password; decryption is out of scope for a lightweight build.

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
  above a line snaps to the line being pointed at rather than the one above it.
- **Pages with no text fall back to the swept rectangle.** Scanned documents have nothing
  to snap to, and a translucent box is more useful than refusing to highlight.
- **A drag is confined to the page it started on.** Cross-page selection would need a
  global reading order across pages for little benefit in a lightweight reader; the end
  point is clamped to the starting page instead.
- **The live preview uses `CompositionMode_Multiply`**, matching how the saved PDF
  highlight composites, so the preview looks like the result.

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
- **`libxcb-cursor0` is a hard runtime dependency** of Qt 6.5+ on X11. It was missing on
  this machine, so `install.sh` now checks for it and the README calls it out; without it
  the app aborts with "Could not load the Qt platform plugin xcb".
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

- **Single window, single document.** Opening a second file replaces the current one
  (prompting first if there are unsaved annotations). Tabs and split views are the sort of
  feature that makes an editor heavy, which is the opposite of the brief.
- **No single-instance guard.** Launching Emberleaf twice gives two windows. The SQLite
  store uses WAL, so concurrent instances do not corrupt each other's state.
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
