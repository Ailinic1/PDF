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
