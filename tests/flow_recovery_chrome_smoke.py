"""Optional offline browser smoke test. All page requests are intercepted locally."""
import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot/workbench'))
from playwright.async_api import async_playwright
from test_flow_regressions import fixture_directory
from task_coordinator import Coordinator
from live_pool import RealPool
import flow_readiness_recovery as recovery


async def smoke():
    url = 'https://flow.google.com/project/11111111-1111-4111-8111-111111111111'
    html = """<script>window.WIZ_global_data={oPEP7c:'a@example.invalid',SNlM0e:1,FdrFJe:1}</script>
    <flow-prompt-box><div contenteditable="true">keep</div>
    <button><mat-icon>arrow_forward</mat-icon></button></flow-prompt-box>"""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel='chrome', headless=True)
        try:
            page = await browser.new_page(service_workers='block')
            await page.route('**/*', lambda route: route.fulfill(body=html, content_type='text/html')
                             if route.request.url == url else route.abort())
            await page.goto(url)
            session = await page.context.new_cdp_session(page)
            expr = recovery.composer_expression('a@example.invalid')
            with fixture_directory() as root, patch.object(recovery, 'guard_live'), patch.object(
                    recovery, 'command', lambda ws, method, params=None: ws.send(method, params or {})):
                c = Coordinator(root)
                actions = []
                state = await recovery.reload_fixed_project(session, {}, expr, url, actions, 'load_failed')
                assert recovery.page_verdict(state) == 'draft' and not actions
                assert c.reconcile_draft('a', 'tab', 'draft')
                assert await page.locator('div').inner_text() == 'keep'
                await page.locator('div').fill('')
                await page.locator('div').blur()
                state = await recovery.evaluate(session, expr)
                assert recovery.page_verdict(state) == 'ok', state
                assert c.reconcile_draft('a', 'tab', 'ok')
                assert not RealPool._flow_window_blocked({'flow_coordination': {'windows':[c.window('a')]}})
                c.begin('a', 'next')
                c.finish('a', 'next', True)
                await page.evaluate("document.body.innerHTML='Failed to load project';delete window.WIZ_global_data")
                state = await recovery.reload_fixed_project(session, {}, expr, url, actions, 'load_failed')
                assert actions == ['reload'] and recovery.page_verdict(state) == 'draft', (actions, state)
                print('Chrome offline smoke passed: draft retained, hold released, one reload, restored draft detected')
        finally:
            await browser.close()


if __name__ == '__main__':
    asyncio.run(smoke())
