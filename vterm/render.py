""" Rendering the emulator screen into the Sublime view

The view holds real text: scrollback above `terminal.offset`, the live screen
window from `offset` on. Dirty rows are whole-line replaced, and rows the view
does not hold yet are appended in one insert; colors are add_regions overlays
with scopes served by the dynamic scheme. The ST caret
doubles as the terminal cursor.
"""
import math
from bisect import bisect_left
from functools import lru_cache

import sublime
import sublime_plugin
from wcwidth import wcswidth

# per-cell call in segment_buffer_line
cell_width = lru_cache(maxsize=4096)(wcswidth)

from .terminal import Terminal
from .utils import rev_wcwidth

# zero-width sentinel appended to soft-wrapped lines so copy can re-join them
CONTINUATION = "\u200b\u200c\u200b"

# scrollback colour overlays are merged onto one key per (scope, chunk of rows):
# the key count stays bounded and each merge re-sends at most a chunk's regions
CHUNK = 256


def chunk_key(chunk, scope):
    """Region key of one scrollback chunk's overlays for one scope."""
    return "vterm@{}@{}".format(chunk, scope)


def reverse_fg_bg(fg, bg):
    """Swap the colours of a reverse-video run, keeping "default" resolvable."""
    fg, bg = bg, fg
    if fg == "default":
        fg = "reverse_default"
    if bg == "default":
        bg = "reverse_default"
    return fg, bg


# style flags in the order Char stores them, as the compact scope suffix
STYLE_FLAGS = (("bold", "b"), ("italics", "i"), ("underscore", "u"))

# the Char fields that decide whether a run continues
ATTRS = slice(1, 8)


def is_default_run(fg, bg, style):
    """True for a run that needs no colour overlay."""
    return fg == "default" and bg == "default" and not style


def segment_buffer_line(buffer_line, columns=None):
    """Yield (text, start, end, fg, bg, style) runs of a screen row.

    A run continues while the cell attributes are unchanged, so a row becomes a
    handful of spans rather than one entry per cell.
    """
    if not buffer_line:
        return
    last_index = max(buffer_line) + 1
    if columns:
        # a shrink keeps the cells past the width
        last_index = min(last_index, columns)

    run = []
    start = 0
    column = 0
    attrs = None
    skip_continuation = False

    for i in range(last_index):
        if skip_continuation:
            skip_continuation = False
            continue
        char = buffer_line[i]
        # a wide char owns the next column too, which holds only a filler cell
        skip_continuation = cell_width(char.data) >= 2

        if attrs is None:
            column = i
            attrs = char[ATTRS]
        elif char[ATTRS] != attrs:
            yield _run(run, start, column, attrs)
            run = []
            start = column
            attrs = char[ATTRS]

        # an orphaned wide-char filler (its first half was overwritten) still
        # occupies a column; render a space so later spans stay aligned
        data = char.data
        run.append(data or " ")
        # a cell can hold more than one code point: a mark NFC could not compose
        column += len(data) or 1

    if attrs is not None:
        yield _run(run, start, column, attrs)


def _run(run, start, end, attrs):
    """Pack one segment: its text, span, resolved colours and style suffix."""
    fg, bg = attrs[0], attrs[1]
    # attrs[6] is Char.reverse
    if attrs[6]:
        fg, bg = reverse_fg_bg(fg, bg)
    style = "".join(flag for i, (_, flag) in enumerate(STYLE_FLAGS, start=2) if attrs[i])
    return "".join(run), start, end, fg, bg, style


def ensure_position(view, edit, row, col=0):
    """Grow the view so (row, col) exists"""
    lastrow = view.rowcol(view.size())[0]
    if lastrow < row:
        view.insert(edit, view.size(), "\n" * (row - lastrow))
    line_region = view.line(view.text_point(row, 0))
    lastcol = view.rowcol(line_region.end())[1]
    if lastcol < col:
        view.insert(edit, line_region.end(), " " * (col - lastcol))


class RenderState:
    """A view's render bookkeeping, kept on its Terminal.

    Sublime rebuilds every TextCommand instance of every view whenever any
    plugin module loads. State held on the command is lost then: the overlays
    already in the view become untracked, so a row rewrite no longer erases
    them, and the key counter restarts and hands out keys still in use.
    """

    def __init__(self):
        """Empty bookkeeping, for a view that has nothing painted yet."""
        # view row -> region keys painted on it
        self.colored_lines = {}
        # view row -> (segments, lf) as last rendered; the dirty set is only a
        # repaint hint, so most dirty rows are identical frame to frame
        self.row_cache = {}
        self.key_counter = 0
        # chunk ordinal -> scopes it holds a key for; ordinals are view row +
        # rows trimmed so far, so they survive trim_history renumbering
        self.archived_chunks = {}
        # rows waiting for their chunk to close, and the chunk they belong to
        self.open_rows = []
        self.open_chunk = None
        self.trimmed = 0


class VtermRenderCommand(sublime_plugin.TextCommand):
    """Draws the screen into the view. Holds nothing a frame depends on: the
    view's bookkeeping is `terminal.render_state` (see RenderState)."""

    def __init__(self, *args, **kwargs):
        """Per-instance scratch only; the render state is bound in run()."""
        super().__init__(*args, **kwargs)
        # the terminal's current SchemeManager and RenderState; set at the top of each run()
        self._scheme = None
        self.state = None
        self._lastrow = 0
        self._applied_cursor_style = None

    def next_key(self):
        """A region key unique to this view; per-row keys would collide after trim_history renumbers rows"""
        self.state.key_counter += 1
        return "vterm#{}".format(self.state.key_counter)

    def ensure_row(self, edit, row):
        """Row-existence check for the hot path, tracking the last row in python"""
        if self._lastrow < row:
            self.view.insert(edit, self.view.size(), "\n" * (row - self._lastrow))
            self._lastrow = row

    def run(self, edit):
        """Draw one frame: dirty rows, fold, caret, trimming, title."""
        view = self.view
        terminal = Terminal.from_id(view.id())
        if not terminal:
            return
        self._scheme = terminal.scheme
        if terminal.render_state is None:
            terminal.render_state = RenderState()
        self.state = terminal.render_state

        screen = terminal.screen
        # the caret and the tab name are the user's; an unfocused terminal leaves
        # both alone so no view event of ours reaches the view they are typing in
        focused = terminal.focused
        # our own replace expands the caret over the text it inserts
        had_selection = any(not region.empty() for region in view.sel())

        if terminal.pending_clear:
            terminal.pending_clear = False
            self.clear_view(edit, terminal)

        if terminal.pending_clear_screen:
            terminal.pending_clear_screen = False
            self.clear_view(edit, terminal, wipe_screen=True)

        self.update_lines(edit, terminal)
        self.sync_alt_fold(terminal)

        if focused and not had_selection:
            # drop the artefact; focus_cursor re-places the caret
            view.sel().clear()

        # all skipped once the user scrolls up, so their place survives the frame
        if following(view, terminal):
            self.trim_trailing_spaces(edit, terminal)
            self.trim_history(edit, terminal)
            if focused:
                # direct call: a nested run_command opens a second edit/undo group
                focus_cursor(view, edit, terminal)
            request_scroll(view, terminal)

        self.sync_cursor_style(terminal)

        if focused:
            title = screen.title or terminal.default_title
            if view.name() != title:
                view.set_name(title)

        # this command is the only writer of screen.dirty, so it owns clearing it
        screen.dirty.clear()

    def sync_alt_fold(self, terminal):
        """Fold the scrollback away while the app owns the alt screen; the view text is its only copy.

        Re-checked every render: an edit at the fold boundary can silently
        disturb a fold, and the screen's first row is replaced on every scroll.
        """
        view = self.view
        alt = terminal.screen.alternate_buffer_mode
        if not alt and not terminal.applied_alt_screen:
            return
        entering = alt and not terminal.applied_alt_screen
        terminal.applied_alt_screen = alt
        end = view.text_point(terminal.offset, 0) - 1 if alt and terminal.offset else 0
        want = [(0, end)] if end > 0 else []
        if [(r.begin(), r.end()) for r in view.folded_regions()] == want:
            return
        view.unfold(sublime.Region(0, view.size()))
        if want and view.fold(sublime.Region(0, end)) and entering:
            # entering collapses the layout; a stale viewport anchor would
            # stop the follow-scroll gate from re-engaging. re-asserting a
            # disturbed fold keeps the anchor instead: apps repaint the
            # boundary row on every scroll, and resetting per repair would
            # drop the user's place each time
            terminal.viewport_y = 0

    def sync_cursor_style(self, terminal):
        """Map DECSCUSR onto the view's caret settings, on transitions only."""
        screen = terminal.screen
        # 0 is the terminal default, which DEC and xterm define as a blinking block
        style = screen.cursor_style or 1
        hidden = screen.cursor_hidden()
        if (style, hidden) == self._applied_cursor_style:
            return
        self._applied_cursor_style = (style, hidden)
        settings = self.view.settings()
        if hidden:
            # the app draws its own cursor, but the caret has to stay for
            # typing to work: a solid block sits on the same cell rather than
            # blinking next to it
            settings.set("block_caret", True)
            settings.set("caret_style", "solid")
        elif 1 <= style <= 6:
            # ST has no underline caret: 3/4 fall back to bar
            settings.set("block_caret", style <= 2)
            settings.set("caret_style", "blink" if style % 2 else "solid")
        else:
            # unknown values: back to the user's caret preferences
            settings.erase("block_caret")
            settings.erase("caret_style")

    def clear_view(self, edit, terminal, wipe_screen=False):
        """Empty the view and scrollback; `wipe_screen` also blanks the screen and asks the app to redraw"""
        view = self.view
        screen = terminal.screen

        view.replace(edit, sublime.Region(0, view.size()), "")
        for line in list(self.state.colored_lines):
            self.decolorize_line(line)
        for chunk, scopes in self.state.archived_chunks.items():
            for scope in scopes:
                view.erase_regions(chunk_key(chunk, scope))
        self.state.archived_chunks.clear()
        self.state.open_rows = []
        self.state.open_chunk = None
        self.state.trimmed = 0
        self.state.row_cache.clear()
        terminal.offset = 0
        screen.history.clear()
        if wipe_screen:
            screen.wipe()
            terminal.nudge_repaint()
        screen.dirty.update(range(screen.lines))
        terminal.viewport_y = 0

    def update_lines(self, edit, terminal):
        """Write the scrollback that just arrived, then every dirty screen row.

        Lines the emulator retired go in above `terminal.offset`, which advances
        by that many rows; from there down is the live screen.
        """
        screen = terminal.screen
        columns = screen.columns
        dirty_lines = sorted(screen.dirty)
        # valid for this method only; the trim paths erase rows
        self._lastrow = self.view.rowcol(self.view.size())[0]
        if dirty_lines:
            history = screen.history
            popped = len(history)
            terminal.offset += popped
            offset = terminal.offset
            first = offset - popped
            retired = list(history)
            history.clear()

            # rows the view already holds are rewritten one by one; the rest
            # are new and go in as one insert, after those edits moved the end
            split = min(popped, self._lastrow + 1 - first)
            for i in range(split):
                self.update_line(edit, first + i, retired[i], columns)
            if split < popped:
                self.append_rows(edit, retired[split:], columns, scrollback=True)

            # after the edits: spans measured mid-loop would be stale
            self.archive_rows(range(first, offset))

            # screen rows past the view's end go in as one insert too
            start = self._lastrow + 1 - offset
            cut = bisect_left(dirty_lines, start)
            for line in dirty_lines[:cut]:
                self.update_line(edit, line + offset, screen.buffer[line], columns)
            if cut < len(dirty_lines):
                rows = range(start, dirty_lines[-1] + 1)
                self.append_rows(edit, [screen.buffer[y] for y in rows], columns, scrollback=False)

    def update_line(self, edit, line, buffer_line, columns):
        """Rewrite one view row from a screen row, unless it is unchanged"""
        view = self.view
        lf = buffer_line[columns - 1].linefeed
        segments = list(segment_buffer_line(buffer_line, columns))
        # the dirty set is a repaint hint, not a diff: most dirty rows come
        # back identical, and rewriting one costs an edit plus its region churn
        rendered = (segments, lf)
        if self.state.row_cache.get(line) == rendered:
            return
        self.state.row_cache[line] = rendered
        text, by_scope = self.row_text(segments, lf)

        self.ensure_row(edit, line)
        line_region = view.line(view.text_point(line, 0))
        self.decolorize_line(line)
        view.replace(edit, line_region, text)
        # replacing a line cannot move its start
        self.colorize_line(line, line_region.begin(), by_scope)

    def row_text(self, segments, lf):
        """The view text of a row and its colour spans by scope, as char offsets."""
        by_scope = {}
        needed = 0
        scope_of = self._scheme.scope
        for _, start, end, fg, bg, style in segments:
            if is_default_run(fg, bg, style):
                continue
            needed = max(needed, end)
            by_scope.setdefault(scope_of(fg, bg, style), []).append((start, end))

        text = "".join(s[0] for s in segments)
        if lf:
            text += CONTINUATION
        text = text.rstrip()
        if len(text) < needed:
            # pad only to the last coloured run, in the same edit as the text
            text += " " * (needed - len(text))
        return text, by_scope

    def append_rows(self, edit, buffer_lines, columns, scrollback):
        """Add rows below the view's end in one insert.

        Scrollback rows are never rewritten, so their colours go straight onto
        the chunk keys with no per-row key for flush_chunk to merge. Screen
        rows are coloured per row as usual; a trailing blank run the trim
        already erased is still cached as rendered and is left out.
        """
        view = self.view
        rows = [(line, list(segment_buffer_line(buffer_line, columns)), buffer_line[columns - 1].linefeed)
                for line, buffer_line in enumerate(buffer_lines, self._lastrow + 1)]
        if not scrollback:
            while rows and self.state.row_cache.get(rows[-1][0]) == rows[-1][1:]:
                rows.pop()
            if not rows:
                return

        point = view.size() + 1
        texts = []
        # scrollback: (chunk, scope) -> regions; screen: (line, start, by_scope)
        painted = {}
        colored = []
        trimmed = self.state.trimmed
        for line, segments, lf in rows:
            self.state.row_cache[line] = (segments, lf)
            text, by_scope = self.row_text(segments, lf)
            texts.append(text)
            if scrollback:
                chunk = (line + trimmed) // CHUNK
                for scope, spans in by_scope.items():
                    painted.setdefault((chunk, scope), []).extend(sublime.Region(point + a, point + b) for a, b in spans)
            elif by_scope:
                colored.append((line, point, by_scope))
            point += len(text) + 1
        view.insert(edit, view.size(), "\n" + "\n".join(texts))
        self._lastrow = rows[-1][0]

        for (chunk, scope), regions in painted.items():
            key = chunk_key(chunk, scope)
            scopes = self.state.archived_chunks.setdefault(chunk, set())
            if scope in scopes:
                regions = view.get_regions(key) + regions
            view.add_regions(key, regions, scope)
            scopes.add(scope)
        for line, start, by_scope in colored:
            self.colorize_line(line, start, by_scope)

    def colorize_line(self, line, line_start, by_scope):
        """Lay the colour overlays for one row, one add_regions per scope."""
        view = self.view
        keys = self.state.colored_lines.setdefault(line, []) if by_scope else None
        for scope, spans in by_scope.items():
            key = self.next_key()
            view.add_regions(key, [sublime.Region(line_start + a, line_start + b) for a, b in spans], scope)
            keys.append(key)

    def decolorize_line(self, line):
        """Drop a row's colour overlays before it is rewritten or erased."""
        if line in self.state.colored_lines:
            for key in self.state.colored_lines[line]:
                self.view.erase_regions(key)
            del self.state.colored_lines[line]

    def archive_rows(self, rows):
        """Queue rows that left the screen for their chunk's merge."""
        for row in rows:
            if row not in self.state.colored_lines:
                continue
            chunk = (row + self.state.trimmed) // CHUNK
            if chunk != self.state.open_chunk:
                self.flush_chunk()
                self.state.open_chunk = chunk
            self.state.open_rows.append(row)

    def flush_chunk(self):
        """Merge the queued rows onto shared per-(scope, chunk) keys.

        Every region key is a separate pass in sublime's redraw, so merging
        bounds the count at scopes x (scrollback / CHUNK) plus one open chunk.
        The merge waits for the chunk to close: add_regions replaces a key's
        whole set, so merging every frame would be quadratic in CHUNK.
        """
        view = self.view
        rows, chunk = self.state.open_rows, self.state.open_chunk
        self.state.open_rows = []
        if not rows:
            return

        grouped = {}
        stale = []
        scope_of = self._scheme.scope
        for row in rows:
            keys = self.state.colored_lines.pop(row, None)
            if not keys:
                continue
            stale += keys
            # the segments that were painted, straight from the row cache
            segments = self.state.row_cache[row][0]
            start = view.line(view.text_point(row, 0)).begin()
            for _, a, b, fg, bg, style in segments:
                if is_default_run(fg, bg, style):
                    continue
                scope = scope_of(fg, bg, style)
                grouped.setdefault(scope, []).append(sublime.Region(start + a, start + b))

        scopes = self.state.archived_chunks.setdefault(chunk, set())
        for scope, regions in grouped.items():
            key = chunk_key(chunk, scope)
            if scope in scopes:
                # a trim flushed this chunk mid-way; keep what it already holds
                regions = view.get_regions(key) + regions
            view.add_regions(key, regions, scope)
            scopes.add(scope)
        for key in stale:
            view.erase_regions(key)

    def trim_trailing_spaces(self, edit, terminal):
        """Erase the blank tail below the cursor, and padding on the cursor row.

        Without this the view keeps a full screen of blank rows below a short
        prompt, and the scrollbar reflects them.

        Both are skipped on the alternate screen, where the app owns every row:
        one that blanks and refills - vim's showcmd corner, on every keypress -
        would resize the view under a viewport pinned to its bottom, and the
        whole screen shifts by the part of a row the viewport leaves over.
        """
        view = self.view
        screen = terminal.screen
        if screen.alternate_buffer_mode:
            return
        cursor = screen.cursor
        cursor_row = terminal.offset + cursor.y
        lastrow = view.rowcol(view.size())[0]
        row = lastrow
        while row > cursor_row:
            line_region = view.line(view.text_point(row, 0))
            text = view.substr(line_region)
            if len(text.strip()) == 0 and (row not in self.state.colored_lines or not self.state.colored_lines[row]):
                row = row - 1
            else:
                break
        if row < lastrow:
            # one erase for the whole blank tail; the row cache entries stay,
            # so a still-blank row is not recreated and re-erased every tick
            view.erase(edit, sublime.Region(view.text_point(row + 1, 0) - 1, view.size()))
        if row == cursor_row:
            line_region = view.line(view.text_point(row, 0))
            text = view.substr(line_region)
            trailing_region = sublime.Region(line_region.begin() + rev_wcwidth(text, cursor.x) + 1, line_region.end())
            if not trailing_region.empty() and len(view.substr(trailing_region).strip()) == 0:
                view.erase(edit, trailing_region)
                self.state.row_cache.pop(row, None)

    def trim_history(self, edit, terminal):
        """Hold the view to scrollback_size rows, and drop rows below the screen."""
        view = self.view
        screen = terminal.screen
        lastrow = view.rowcol(view.size())[0]
        # the setting counts rows above the screen; 0 keeps the screen alone
        n = terminal.scrollback_size + screen.lines
        if lastrow + 1 > n:
            # queued rows are about to be renumbered or erased: merge them first
            self.flush_chunk()
            m = max(lastrow + 1 - n, math.ceil(n / 10))
            for line in range(m):
                self.decolorize_line(line)
            self.state.colored_lines = {k - m: v for (k, v) in self.state.colored_lines.items()}
            self.state.row_cache = {k - m: v for (k, v) in self.state.row_cache.items() if k >= m}
            top_region = sublime.Region(0, view.full_line(view.text_point(m - 1, 0)).end())
            view.erase(edit, top_region)
            terminal.offset -= m
            lastrow -= m

            # chunks wholly above the cut go; the boundary chunk drops the
            # regions the erase collapsed to empty
            self.state.trimmed += m
            cut = self.state.trimmed // CHUNK
            for chunk in [c for c in self.state.archived_chunks if c < cut]:
                for scope in self.state.archived_chunks.pop(chunk):
                    view.erase_regions(chunk_key(chunk, scope))
            for scope in self.state.archived_chunks.get(cut, ()):
                key = chunk_key(cut, scope)
                view.add_regions(key, [r for r in view.get_regions(key) if not r.empty()], scope)

        if lastrow > terminal.offset + screen.lines:
            tail_region = sublime.Region(view.text_point(terminal.offset + screen.lines, 0), view.size())
            for line in view.lines(tail_region):
                row = view.rowcol(line.begin())[0]
                self.decolorize_line(row)
                self.state.row_cache.pop(row, None)
            view.erase(edit, tail_region)


def focus_cursor(view, edit, terminal):
    """Put the caret where the terminal cursor is, keeping any user selection.

    The caret is placed even when the app hides the cursor (CSI ?25l): sublime
    drops a plain space keypress in a view that has no caret, and IME text has
    no insertion point. sync_cursor_style turns it into a block there, so it
    lands on the cell the app draws its own cursor over, not beside it.
    """
    sel = view.sel()
    # keep a user selection; typing collapses it (VtermKeypressCommand)
    if any(not region.empty() for region in sel):
        return

    sel.clear()

    screen = terminal.screen
    cursor = screen.cursor
    offset = terminal.offset

    ensure_position(view, edit, cursor.y + offset)

    line_region = view.line(view.text_point(cursor.y + offset, 0))
    text = view.substr(line_region)
    col = rev_wcwidth(text, cursor.x) + 1

    ensure_position(view, edit, cursor.y + offset, col)
    pt = view.text_point(cursor.y + offset, col)

    sel.add(sublime.Region(pt, pt))


def following(view, terminal):
    """Whether the viewport still sits where the last auto-scroll left it; above
    that means the user scrolled up by hand."""
    return terminal.viewport_y < view.viewport_position()[1] + view.line_height()


def bottom_y(view, terminal):
    """Viewport y that pins the bottom of the view to the bottom of the viewport."""

    # layout_extent is maintained incrementally, unlike text_to_layout(size())
    return max(0, view.layout_extent()[1] - view.viewport_extent()[1])


def scroll_to_cursor(view, terminal):
    """Follow the output: pin the viewport to the bottom of the live screen."""
    terminal._scroll_pending = False
    y = bottom_y(view, terminal)
    terminal.viewport_y = y
    view.set_viewport_position((0, y), False)


def scroll_view(view, terminal, up, lines):
    """Move the viewport `lines` rows over the scrollback.

    Not sublime's scroll_lines: it animates, and while the viewport is still
    within a line of where it started the follow-scroll gate reads that as "at
    the bottom" and pulls it back down.
    """
    delta = lines * view.line_height()
    y = view.viewport_position()[1]
    y = max(y - delta, 0) if up else min(y + delta, bottom_y(view, terminal))
    view.set_viewport_position((0, y), False)


def request_scroll(view, terminal):
    """Coalesce follow-scrolls: at most one queued callback per terminal."""
    if not terminal._scroll_pending:
        terminal._scroll_pending = True
        sublime.set_timeout(lambda: scroll_to_cursor(view, terminal))


class VtermShowCursorCommand(sublime_plugin.TextCommand):
    """Places the caret at the terminal cursor. For callers outside a render,
    which has no edit token of its own."""

    def run(self, edit, scroll=True):
        """Place the caret at the terminal cursor, optionally following the output down"""
        view = self.view
        terminal = Terminal.from_id(view.id())
        if not terminal:
            return
        focus_cursor(view, edit, terminal)
        if scroll:
            request_scroll(view, terminal)
