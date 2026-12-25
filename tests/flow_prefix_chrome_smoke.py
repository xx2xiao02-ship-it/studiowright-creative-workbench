"""Real Chrome, isolated contenteditable. No account, provider request or submission."""
import asyncio
import sys
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from playwright.async_api import async_playwright

sys.path.insert(0, os.environ.get('FLOW_SMOKE_ROOT') or str(
    Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot/workbench'))
import foreground_input as fg


async def smoke():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel='chrome', headless=True)
        try:
            page = await browser.new_page()
            await page.context.set_offline(True)
            editor = page.locator('div')
            for case in ('newline', 'space', 'unicode', 'partial', 'full', 'changed', 'same', 'blur',
                         'replaced', 'attachment', 'existing'):
                await page.set_content('<div contenteditable="true" class="ProseMirror" style="white-space:pre-wrap"><p><br class="ProseMirror-trailingBreak"></p></div><button>other</button>')
                await editor.focus()
                prompt = {'space':'A small test', 'unicode':'中文示例'}.get(case, '---\nline')
                if case == 'existing':
                    await page.keyboard.insert_text('user')
                events, pasted, typed = [], [], []

                async def insert(char):
                    typed.append(char)
                    await page.keyboard.insert_text(char)
                    if len(typed) == (1 if case == 'partial' else 3) and case not in ('newline','space','unicode'):
                        if case == 'changed':
                            await page.keyboard.insert_text('user')
                        if case == 'same':
                            await page.keyboard.press('Backspace')
                            await page.keyboard.insert_text('-')
                        if case == 'blur':
                            await page.locator('button').focus()
                        if case == 'replaced':
                            await editor.evaluate('el=>{el.replaceWith(el.cloneNode(true));document.querySelector("div").focus()}')
                        if case == 'attachment':
                            await editor.evaluate('el=>el.append(document.createElement("img"))')
                        await asyncio.Event().wait()

                async def paste(_, composer, target, content):
                    assert (await composer.inner_text()) in ('','\n')
                    pasted.append(content)
                    await page.keyboard.insert_text(content)

                async def focus(*_):
                    return await editor.evaluate('e=>document.hasFocus() && document.activeElement===e')

                facade = SimpleNamespace(evaluate=page.evaluate, keyboard=SimpleNamespace(insert_text=insert))
                driver = SimpleNamespace(confirm_focus=focus, composer_text=lambda *_:editor.inner_text(),
                                         copy_prompt_and_paste=paste)
                try:
                    with patch.object(fg.random, 'randint', return_value=3):
                        await fg.enter_hybrid_prompt(driver, facade, editor, None, prompt,
                            lambda name, **data:events.append((name,data)),
                            deadline=asyncio.get_running_loop().time()+(.65 if case not in ('newline','space','unicode') else 4))
                    assert case in ('newline','space','unicode') and pasted == [prompt] and len(typed)==3, case
                except fg.InputNotSubmitted as exc:
                    expected = 'composer_not_empty' if case == 'existing' else 'prompt_prefix_timeout'
                    assert str(exc)==expected and not pasted, (case, str(exc), events)
                    value = await editor.text_content()
                    assert value == {'partial':'','full':'','existing':'user','changed':'---user'}.get(case,'---'), (case,value,events)
                    if case=='attachment':
                        assert await editor.locator('img').count()==1
                print(case,'OK')
        finally:
            await browser.close()


if __name__ == '__main__':
    asyncio.run(smoke())
