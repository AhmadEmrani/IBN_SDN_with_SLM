"""Native Textual layout/input tests; no Docker lab or API writes required.
Set LLNET_REQUIRE_TEXTUAL_TESTS=1 for acceptance, making missing dependency fail.
"""
import importlib.util
import os
import unittest
import time
from threading import Event

HAS_TEXTUAL = importlib.util.find_spec('textual') is not None
if not HAS_TEXTUAL and os.environ.get('LLNET_REQUIRE_TEXTUAL_TESTS') == '1':
    raise RuntimeError('Textual is required for native UI acceptance tests')

if HAS_TEXTUAL:
    from clients.cli.textual_app import LLNetApp
    from textual.widgets import Input, Button, Select
    from textual.containers import VerticalScroll


@unittest.skipUnless(HAS_TEXTUAL, 'Textual not installed in this test environment')
class NativeUITests(unittest.IsolatedAsyncioTestCase):
    async def until(self, pilot, pred):
        for _ in range(100):
            if pred():return
            await pilot.pause(0.05)
        self.fail('UI condition did not become true')

    async def test_scroll_resize_preserves_fixed_input(self):
        def workflow(term):
            term.menu('LLNet | Digital Twin','1 Networks   2 Synchronize   0 Back')
            for i in range(55):term.log('INFO',f'Line {i}: ' + 'long content ' * 14)
            term.input('Twin option','1')
        app=LLNetApp(workflow)
        async with app.run_test(size=(110,35)) as pilot:
            await self.until(pilot,lambda:app.prompts.prompt is not None)
            await pilot.pause(0.2)
            viewport=app.query_one('#output',VerticalScroll)
            inp=app.query_one('#command',Input);inp.value='2'
            before=inp.region.y
            app.action_latest();await pilot.pause(0.2)
            end=viewport.scroll_y
            self.assertGreater(end,0)
            app.action_page_up();await pilot.pause(0.2)
            self.assertLess(viewport.scroll_y,end)
            self.assertEqual(inp.region.y,before);self.assertEqual(inp.value,'2')
            await pilot.resize_terminal(92,29);await pilot.pause(0.2)
            self.assertEqual(inp.value,'2');self.assertEqual(app.prompts.prompt.label,'Twin option')
            self.assertGreater(inp.region.y,viewport.region.y)
            await pilot.resize_terminal(64,24);await pilot.pause(0.2)
            self.assertFalse(app.query_one('#navigation').display);self.assertEqual(inp.value,'2')

    async def test_click_menu_and_confirmation_guard(self):
        received=[]
        def workflow(term):
            term.menu('LLNet','1 Submit intent   0 Exit')
            received.append(term.input('Select option','1'))
            received.append(term.confirm('Apply policy?'))
            term.input('Next')
        app=LLNetApp(workflow)
        async with app.run_test(size=(100,30)) as pilot:
            await self.until(pilot,lambda:app.prompts.prompt is not None)
            await pilot.click('#nav-1')
            await self.until(pilot,lambda:bool(app.prompts.prompt and app.prompts.prompt.is_confirmation))
            self.assertTrue(app.query_one('#nav-1',Button).disabled)
            app._submit('1',menu=True)
            self.assertEqual(received,['1'])
            await pilot.click('#submit')  # Blank must use the existing default-no.
            await self.until(pilot,lambda:len(received)==2)
            self.assertEqual(received,['1',False])

    async def test_busy_scroll_does_not_send_commands(self):
        release=Event();received=[]
        def workflow(term):
            term.menu('LLNet','1 Networks   0 Exit')
            received.append(term.input('Select option','1'))
            with term.console.status('API in progress'):
                release.wait(5)
            term.input('Next')
        app=LLNetApp(workflow)
        try:
            async with app.run_test(size=(100,28)) as pilot:
                await self.until(pilot,lambda:app.prompts.prompt is not None)
                await pilot.click('#nav-1')
                await self.until(pilot,lambda:app.prompts.prompt is None)
                self.assertTrue(app.query_one('#command',Input).disabled)
                app.action_page_up();app.action_safe_quit();app._submit('y')
                self.assertEqual(received,['1'])
                release.set()
                await self.until(pilot,lambda:app.prompts.prompt is not None)
        finally:release.set()

    async def test_native_selector_requires_explicit_submit(self):
        received=[]
        def workflow(term):
            received.append(term.select('Select host',[('1','h1'),('2','h4')]))
            term.input('Next')
        app=LLNetApp(workflow)
        async with app.run_test(size=(100,30)) as pilot:
            await self.until(pilot,lambda:app.prompts.prompt is not None)
            select=app.query_one('#selector',Select)
            self.assertTrue(select.display)
            await pilot.click('#submit');await pilot.pause(0.1);self.assertEqual(received,[])
            select.value='2';await pilot.pause(0.1);self.assertEqual(received,[])
            await pilot.click('#submit');await self.until(pilot,lambda:len(received)==1)
            self.assertEqual(received,['2'])
