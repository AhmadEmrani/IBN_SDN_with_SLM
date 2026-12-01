"""Dependency-free fullscreen adapter for the existing LLNet CLI workflows.

Only the main thread touches curses. The existing synchronous workflow runs in
one worker, so scrolling remains possible during HTTP requests. All confirmations
and API requests remain in ConsoleApp/TwinConsole; this module is presentation.
"""
import contextlib
import curses
import queue
import sys
import textwrap
import threading
from collections import deque
from rich.console import Console
from clients.cli.console import Terminal


class StopUI(BaseException):
    pass


class Output:
    def __init__(self, events):
        self.events = events

    def write(self, text):
        if text:
            self.events.put(('output', text))
        return len(text)

    def flush(self):
        pass


class ConsoleProxy:
    def __init__(self, events):
        self.events = events
        self.rich = Console(file=Output(events), width=110, color_system=None,
                            force_terminal=False, highlight=False)

    def __getattr__(self, name):
        return getattr(self.rich, name)

    @contextlib.contextmanager
    def status(self, message, **kwargs):
        self.events.put(('status', str(message)))
        try:
            yield
        finally:
            self.events.put(('status', 'Working — server requests are not cancelled by scrolling'))


class FullscreenTerminal(Terminal):
    def __init__(self, events, replies, debug=False):
        self.events, self.replies, self.debug = events, replies, debug
        self.console = ConsoleProxy(events)

    def menu(self, title, lines):
        self.events.put(('menu', (title, lines)))

    def input(self, prompt, default=None):
        self.events.put(('prompt', (prompt, default)))
        answer = self.replies.get()
        if answer is None:
            raise EOFError
        if answer is StopUI:
            raise StopUI
        answer = answer.strip()
        return str(default) if not answer and default is not None else answer

    def confirm(self, prompt):
        while True:
            answer = self.input(prompt + ' [y/n]', default='n').lower()
            if answer in ('y', 'yes'):
                return True
            if answer in ('n', 'no'):
                return False
            self.log('WARN', 'Enter y or n; no request has been submitted.')


class ScreenState:
    """All UI state owned by the curses thread; no API-side decisions."""
    def __init__(self):
        self.title, self.menu = 'LLNet', ''
        self.status = 'Starting...'
        self.prompt = None
        self.text, self.cursor = '', 0
        self.lines = deque(maxlen=20000)
        self.partial = ''
        self.dropped = False
        self.follow, self.top = True, 0
        self.done = False
        self.revision = 0

    def event(self, kind, value):
        if kind == 'output':
            parts = (self.partial + value).split('\n')
            self.partial = parts.pop()
            for line in parts:
                if len(self.lines) == self.lines.maxlen:
                    self.dropped = True
                self.lines.append(line)
            self.revision += 1
        elif kind == 'menu':
            self.title, self.menu = value
        elif kind == 'status':
            self.status = value
        elif kind == 'prompt':
            self.prompt = value
            self.text, self.cursor = '', 0
            self.status = 'Ready for input'
            # Keep long confirmation text available even on narrow terminals.
            label, default = value
            self.event('output', '[INPUT] ' + label + (f' [{default}]' if default is not None else '') + '\n')
        elif kind == 'done':
            self.done = True

    def wrapped(self, width):
        lines = list(self.lines) + ([self.partial] if self.partial else [])
        if self.dropped:
            lines.insert(0, '[Earlier output omitted from this local scrollback; API records remain available.]')
        result = []
        for line in lines:
            result.extend(textwrap.wrap(line, width=max(1, width), replace_whitespace=False,
                                        drop_whitespace=False) or [''])
        return result

    def scroll(self, delta, total, height):
        bottom = max(0, total - height)
        self.top = max(0, min(bottom, (bottom if self.follow else self.top) + delta))
        self.follow = self.top == bottom

    def send(self, replies, answer):
        if self.prompt is None:
            return False
        self.prompt = None
        self.status = 'Working — wait for actual API response'
        self.text, self.cursor = '', 0
        replies.put(answer)
        return True

    def edit(self, key):
        if key == curses.KEY_LEFT:
            self.cursor = max(0, self.cursor - 1)
        elif key == curses.KEY_RIGHT:
            self.cursor = min(len(self.text), self.cursor + 1)
        elif key == curses.KEY_HOME:
            self.cursor = 0
        elif key == curses.KEY_END:
            self.cursor = len(self.text)
        elif key in (curses.KEY_BACKSPACE, '\b', '\x7f'):
            if self.cursor:
                self.text = self.text[:self.cursor-1] + self.text[self.cursor:]
                self.cursor -= 1
        elif key == curses.KEY_DC:
            self.text = self.text[:self.cursor] + self.text[self.cursor+1:]
        elif key == '\x15':
            self.text, self.cursor = '', 0
        elif isinstance(key, str) and key.isprintable():
            self.text = self.text[:self.cursor] + key + self.text[self.cursor:]
            self.cursor += len(key)


def _put(screen, y, x, text, width, attr=0):
    if width <= 0:
        return
    try:
        screen.addnstr(y, x, text, width, attr)
    except curses.error:
        pass  # resize or bottom-right corner


def _screen(screen, events, replies):
    state = ScreenState()
    screen.keypad(True)
    screen.timeout(100)
    with contextlib.suppress(curses.error):
        curses.curs_set(0)
    # Keep Ctrl+C local to the prompt, not a signal that silently detaches a POST.
    curses.raw()
    cache = None
    wrapped = []
    while True:
        while True:
            try:
                state.event(*events.get_nowait())
            except queue.Empty:
                break
        if state.done:
            return
        height, width = screen.getmaxyx()
        if height < 12 or width < 50:
            screen.erase()
            _put(screen, 0, 0, 'Resize terminal (min 50x12)', max(1,width-1))
            screen.refresh()
            try:
                key=screen.get_wch()
            except curses.error:
                continue
            if key == '\x11':state.send(replies,StopUI)
            continue
        usable = max(1, width - 1)
        screen.erase()
        menu_lines = [part for line in state.menu.splitlines()
                      for part in (textwrap.wrap(line, width=usable) or [''])]
        # Reserve at least one output row and three input/footer rows.
        menu_lines = menu_lines[:max(0, height - 7)]
        _put(screen, 0, 0, state.title, usable, curses.A_BOLD | curses.A_REVERSE)
        for i, line in enumerate(menu_lines, 1):
            _put(screen, i, 0, line, usable, curses.A_BOLD)
        start = 2 + len(menu_lines)
        body_height = max(0, height - start - 4)
        cache_key = (state.revision, usable)
        if cache != cache_key:
            wrapped = state.wrapped(usable)
            cache = cache_key
        bottom = max(0, len(wrapped) - body_height)
        state.top = bottom if state.follow else min(state.top, bottom)
        _put(screen, start - 1, 0, f' OUTPUT | {state.top+1 if wrapped else 0}-{min(len(wrapped),state.top+body_height)}/{len(wrapped)}', usable, curses.A_REVERSE)
        for i, line in enumerate(wrapped[state.top:state.top+body_height]):
            _put(screen, start+i, 0, line, usable)
        if height >= 4:
            _put(screen, height-4, 0, state.status, usable, curses.A_BOLD)
            if state.prompt is not None:
                label, default = state.prompt
                if default is not None:
                    label += f' [{default}]'
                _put(screen, height-3, 0, label, usable, curses.A_BOLD)
                # Display a window around the insertion point for long JSON input.
                offset = max(0, state.cursor - max(1, usable-4))
                visible = state.text[offset:offset+max(1,usable-2)]
                _put(screen, height-2, 0, '> '+visible, usable)
                pos = min(usable-1, 2+state.cursor-offset)
                with contextlib.suppress(curses.error):
                    screen.chgat(height-2, pos, 1, curses.A_REVERSE)
            else:
                _put(screen, height-3, 0, 'Input disabled while request is running', usable)
            _put(screen, height-1, 0, 'Up/Down PgUp/PgDn: scroll | F2: latest | Enter: submit | Esc: back | Ctrl+Q: quit', usable, curses.A_REVERSE)
        screen.refresh()
        try:
            key = screen.get_wch()
        except curses.error:
            continue
        if key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
            delta = {curses.KEY_UP:-1, curses.KEY_DOWN:1, curses.KEY_PPAGE:-max(1,body_height-1), curses.KEY_NPAGE:max(1,body_height-1)}[key]
            state.scroll(delta,len(wrapped),body_height)
        elif key == curses.KEY_F2:
            state.follow = True
        elif key in ('\x1b', '\x03', '\x11'):
            if not state.send(replies, StopUI if key=='\x11' else None):
                state.status = 'Request in progress; wait for its result (no cancellation sent)'
        elif key in ('\n','\r',curses.KEY_ENTER):
            state.send(replies,state.text)
        elif state.prompt is not None:
            state.edit(key)


def run_tui(run, debug=False):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit('TUI needs an interactive terminal; use the existing CLI for pipes/scripts.')
    events, replies = queue.Queue(), queue.Queue()
    terminal = FullscreenTerminal(events,replies,debug)
    errors = []
    def worker():
        try:
            run(terminal)
        except StopUI:
            pass
        except BaseException as exc:
            errors.append(exc)
        finally:
            events.put(('done',None))
    thread = threading.Thread(target=worker,daemon=True,name='llnet-ui-workflow')
    thread.start()
    try:
        curses.wrapper(_screen,events,replies)
    finally:
        if thread.is_alive():
            replies.put(StopUI)
    if errors:
        raise errors[0]
