#!/usr/bin/env bash
# Run Emberleaf's test suite. GUI tests run against Qt's offscreen platform, so no
# display is required.
#
#   ./scripts/run_tests.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ -x ".venv/bin/python" ]]; then
    PY=".venv/bin/python"
else
    PY="$(command -v python3)"
fi

export QT_QPA_PLATFORM=offscreen

echo "==> generating the sample document"
"$PY" scripts/make_sample_pdf.py tests/out/sample.pdf >/dev/null

FAILED=0
for test in tests/test_theme.py tests/smoke_viewer.py tests/test_state_memory.py tests/test_text_tool.py \
            tests/test_textbox_editing.py tests/test_inline_editing.py \
            tests/test_commit_on_save_close.py \
            tests/test_tabs.py tests/test_tab_groups.py tests/test_page_text.py \
            tests/test_page_text_styles.py \
            tests/test_highlight_tool.py tests/test_strikethrough_tool.py \
            tests/test_markup_editing.py tests/test_text_selection.py \
            tests/test_rotation.py tests/test_theme_ui.py tests/test_ribbon_and_tools.py \
            tests/test_chapters.py tests/test_annotations_panel.py tests/test_thumbnails.py \
            tests/test_navigation_history.py tests/test_canvas_context_menu.py \
            tests/test_form_fields.py tests/test_find.py \
            tests/test_single_instance.py tests/test_interop.py tests/test_columns.py \
            tests/test_multicolumn_annotations.py \
            tests/test_ops.py tests/test_cli.py tests/test_editing_suite.py \
            tests/test_forms_and_dialogs.py tests/test_printing.py \
            tests/test_page_layouts.py tests/test_redaction_tool.py \
            tests/test_autosave_and_persistence.py tests/test_self_update.py; do
    echo
    echo "==> $test"
    if "$PY" "$test"; then
        echo "    PASS"
    else
        echo "    FAIL"
        FAILED=1
    fi
done

echo
if [[ "$FAILED" -eq 0 ]]; then
    echo "==> all tests passed"
else
    echo "==> some tests FAILED" >&2
fi
exit "$FAILED"
