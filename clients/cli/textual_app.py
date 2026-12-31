"""Native Textual workspace; existing ConsoleApp/TwinConsole drive its actions."""
from collections import deque
from queue import Empty, Queue
from threading import Thread

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Select, Static

from clients.cli.tui_bridge import PromptState, StopUI, TextualTerminal


class OutputBlock(Static):
    """Retain the Rich renderable so resizing can reflow it, unlike ANSI lines."""


class ResultsViewport(VerticalScroll):
    can_focus = True


class LLNetApp(App):
    TITLE = 'LLNet'
    CSS_PATH = 'theme.tcss'
    BINDINGS = [
        Binding('f2', 'latest', 'Latest', priority=True),
        Binding('f3', 'focus_output', 'Output', priority=True),
        Binding('f4', 'focus_input', 'Input', priority=True),
        Binding('pageup', 'page_up', 'Page up'),
        Binding('pagedown', 'page_down', 'Page down'),
        Binding('escape', 'back', 'Back'),
        Binding('ctrl+q', 'safe_quit', 'Quit', priority=True),
        Binding('ctrl+c', 'safe_quit', 'Quit', priority=True),
    ]
    NAV_COUNT = 15
    MAX_BLOCKS = 300

    def __init__(self, run, debug=False):
        super().__init__()
        self.workflow = run
        self.events, self.replies = Queue(), Queue()
        self.terminal = TextualTerminal(self.events, self.replies, debug)
        self.prompts = PromptState()
        self.items = {}
        self.blocks = deque()
        self.thread = None
        self.failed = None
        self.finished = False
        self.selected = None
        self._nav_visible = True
        self._workspace_ready = False

    def compose(self) -> ComposeResult:
        with Vertical(id='shell'):
            with Horizontal(id='header'):
                yield Static('LLNet', id='brand')
                yield Static('Intent-based networking', id='workspace-title')
                yield Static('TWIN  ·  MANDATORY', id='environment')
            yield Static('Review may defer measurements · Execution requires mandatory checks to pass', id='safety')
            with Horizontal(id='workspace'):
                with VerticalScroll(id='navigation'):
                    yield Static('WORKSPACE', classes='section-label')
                    for i in (*range(1, self.NAV_COUNT), 0):
                        yield Button(str(i), id=f'nav-{i}', classes='nav-button', disabled=True)
                with Vertical(id='main'):
                    with Horizontal(id='output-header'):
                        yield Static('ACTIVITY / RESULTS', id='activity-title')
                        yield Button('Latest  F2', id='latest')
                    yield ResultsViewport(id='output')
            yield Static('Starting workflow…', id='status')
            yield Static('Waiting for input', id='prompt')
            with Horizontal(id='command-row'):
                yield Input(placeholder='Waiting for workflow', id='command', disabled=True)
                yield Select([], prompt='Choose an entity', id='selector', disabled=True)
                yield Button('Submit', id='submit', variant='primary', disabled=True)
            yield Static('PgUp/PgDn scroll · F2 latest · F3 output · F4 input · Esc back · Ctrl+Q quit', id='help')

    def on_mount(self):
        for i in range(self.NAV_COUNT):
            self.query_one(f'#nav-{i}', Button).display = False
        self.query_one('#selector', Select).display = False
        self.set_interval(0.04, self.drain)
        self.thread = Thread(target=self._worker, name='llnet-workflow', daemon=True)
        self.thread.start()
        self._workspace_ready = True
        self._resize_navigation(self.size.width)

    def _worker(self):
        try:
            self.workflow(self.terminal)
        except StopUI:
            pass
        except BaseException as exc:
            self.failed = exc
            self.events.put(('output', Text(f'Workflow stopped: {exc}', style='bold #f87171')))
        finally:
            self.events.put(('done', None))

    def _status(self, message, state='idle'):
        widget = self.query_one('#status', Static)
        widget.update(Text(message))
        widget.set_class(state == 'busy', 'busy')
        widget.set_class(state == 'ready', 'ready')

    def _menu(self, value):
        title, items = value
        self.items = dict(items)
        self.query_one('#workspace-title', Static).update(Text(title))
        for i in range(self.NAV_COUNT):
            b = self.query_one(f'#nav-{i}', Button)
            b.display = str(i) in self.items
            if b.display:
                b.label = Text(f'{i:>2}  {self.items[str(i)]}')
            b.set_class(str(i) == self.selected, 'selected')
        self._sync_controls()

    def _resize_navigation(self, width):
        # Keep a usable output viewport on narrow terminal sizes. Numbered
        # navigation remains available through the prompt in compact mode.
        self._nav_visible = width >= 76
        self.query_one('#navigation').display = self._nav_visible
        self.query_one('#help', Static).update(Text(
            'PgUp/PgDn scroll · F2 latest · F3 output · F4 input · Esc back · Ctrl+Q quit'
            if self._nav_visible else 'F2 latest · F3 output · F4 input · Esc · Ctrl+Q'))
        if self.prompts.prompt:
            self._show_prompt(self.prompts.prompt)

    def on_resize(self, event):
        if self._workspace_ready:
            self._resize_navigation(event.size.width)

    def _show_prompt(self, request):
        default = '' if request.default is None else f' (default: {request.default or "blank"})'
        self.query_one('#prompt', Static).update(Text(request.label + default, style='bold #a5f3fc'))
        inp = self.query_one('#command', Input)
        inp.placeholder = ('Choose menu number' if request.is_menu else
                           'y / n — default is no' if request.is_confirmation else 'Type your answer')

    def _sync_controls(self):
        request = self.prompts.prompt
        has_options = bool(request and request.options)
        inp = self.query_one('#command', Input)
        selector = self.query_one('#selector', Select)
        inp.display = not has_options
        inp.disabled = request is None or has_options
        selector.display = has_options
        selector.disabled = not has_options
        self.query_one('#submit', Button).disabled = request is None
        for i in range(self.NAV_COUNT):
            self.query_one(f'#nav-{i}', Button).disabled = not (
                request and request.is_menu and str(i) in self.items)

    async def _append(self, renderables):
        if not renderables:
            return
        viewport = self.query_one('#output', VerticalScroll)
        follow = viewport.max_scroll_y - viewport.scroll_y <= 1
        widgets = [OutputBlock(value, markup=False, classes='output-block') for value in renderables]
        await viewport.mount(*widgets)
        self.blocks.extend(widgets)
        while len(self.blocks) > self.MAX_BLOCKS:
            await self.blocks.popleft().remove()
        if follow:
            self.call_after_refresh(viewport.scroll_end, animate=False)

    async def drain(self):
        outputs = []
        # Bounded batches allow keyboard/mouse handling between bursts of output.
        for _ in range(64):
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                break
            if kind == 'output':
                outputs.append(value)
                continue
            if outputs:
                await self._append(outputs)
                outputs = []
            if kind == 'menu':
                self._menu(value)
            elif kind == 'status':
                self._status(value, 'busy')
            elif kind == 'prompt':
                self.prompts.open(value)
                # Compact terminals show the authoritative menu in the output as well.
                if value.is_menu and not self._nav_visible:
                    await self._append([Text('  ·  '.join(f'{i} {v}' for i, v in self.items.items()),
                                                  style='#7dd3fc')])
                self._show_prompt(value)
                inp = self.query_one('#command', Input)
                inp.value = ''
                selector = self.query_one('#selector', Select)
                if value.options:
                    selector.set_options([(Text(label), number) for number, label in value.options])
                    selector.value = Select.BLANK
                self._sync_controls()
                self._status('Ready · select an action or enter a value', 'ready')
                (selector if value.options else inp).focus()
            elif kind == 'done':
                self.finished = True
                self._sync_controls()
                if self.failed is None:
                    self.exit()
                else:
                    self._status('Workflow stopped · Ctrl+Q to exit')
        await self._append(outputs)

    def _submit(self, value, *, menu=False):
        request = self.prompts.prompt
        if request is None:
            return
        if request.options and isinstance(value, str) and value not in dict(request.options):
            self._status('Select an entity before submitting', 'ready')
            return
        if menu and value not in self.items:
            return
        accepted, answer = self.prompts.take(value, menu=menu)
        if not accepted:
            return
        if request.is_menu and isinstance(value, str):
            self.selected = value.strip() or request.default
            for i in range(self.NAV_COUNT):
                self.query_one(f'#nav-{i}', Button).set_class(str(i) == self.selected, 'selected')
        self.query_one('#command', Input).value = ''
        self.query_one('#prompt', Static).update('Waiting for workflow…')
        self._sync_controls()
        self._status('Working · server operations are not cancelled by scrolling', 'busy')
        self.replies.put(answer)

    def on_input_submitted(self, event: Input.Submitted):
        self._submit(event.value)

    def on_button_pressed(self, event: Button.Pressed):
        button_id = event.button.id or ''
        if button_id == 'submit':
            request = self.prompts.prompt
            if request and request.options:
                value = self.query_one('#selector', Select).value
                if value is Select.BLANK:
                    self._status('Select an entity before submitting', 'ready')
                    return
                self._submit(str(value))
            else:
                self._submit(self.query_one('#command', Input).value)
        elif button_id == 'latest':
            self.action_latest()
        elif button_id.startswith('nav-'):
            self._submit(button_id[4:], menu=True)

    def action_latest(self):
        self.query_one('#output', VerticalScroll).scroll_end(animate=False)

    def action_focus_output(self):
        self.query_one('#output', VerticalScroll).focus()

    def action_focus_input(self):
        if self.prompts.prompt:
            self.query_one('#selector' if self.prompts.prompt.options else '#command').focus()

    def action_page_up(self):
        self.query_one('#output', VerticalScroll).scroll_page_up(animate=False)

    def action_page_down(self):
        self.query_one('#output', VerticalScroll).scroll_page_down(animate=False)

    def action_back(self):
        request = self.prompts.prompt
        if request and request.is_menu and '0' in self.items:
            self._submit('0', menu=True)
        elif request:
            # EOF cancels the existing CLI context; never approve or reject by accident.
            self._submit(None)
        else:
            self._status('Request in progress · no cancellation sent', 'busy')

    def action_safe_quit(self):
        if self.finished:
            self.exit()
        elif self.prompts.prompt:
            self._submit(StopUI)
        else:
            self._status('Request in progress · wait for the real server result', 'busy')

    def on_unmount(self):
        # Covers terminal close and headless tests; this cannot cancel an HTTP POST.
        if self.thread and self.thread.is_alive():
            self.replies.put(StopUI)
