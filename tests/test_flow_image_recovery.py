"""Image delivery through the project UI without depending on a particular submit RPC."""
import asyncio
import json
import unittest
import uuid
from contextlib import nullcontext
from email.utils import formatdate
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from test_flow_video_pipeline import flow_modules


def ident():
    return str(uuid.uuid4())


class ImageProjectRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(flow_modules())
        from studiowright.flow import page
        self.mod = page
        self.prompt = 'a cup on a table'
        self.project = ident()
        self.old, self.alternate, self.upload, self.fresh = [ident() for _ in range(4)]
        self.started = 1800000000
        self.elapsed = 0
        self.clock = SimpleNamespace(time=lambda: self.started + self.elapsed,
                                     monotonic=lambda: self.elapsed)
        self.enterContext(patch.object(page, 'time', self.clock))
        self.original = Mock(url=page.FLOW_ROOT + 'project/' + self.project)
        self.original.goto = AsyncMock()
        self.flow = page.FlowPage(self.original, self.project)
        self.flow.grid_media_ids = AsyncMock(return_value={self.upload})
        self.flow.foreground_interaction = lambda: nullcontext()
        self.tab = Mock(url=self.original.url)
        self.tab.close = AsyncMock()
        self.original.context.new_page = AsyncMock(return_value=self.tab)
        self.tab.locator.return_value.first.wait_for = AsyncMock()
        self.events = {}
        self.tab.on.side_effect = self.events.__setitem__
        self.offset = -31
        self.source_url = 'https://flow.google.com/x/batchexecute?rpcids=' + page.LIST_RPC

        async def navigate(url, **kw):
            self.tab.url = url
            if self.offset is not None:
                self.events['response'](self.list_response())
        self.tab.goto = AsyncMock(side_effect=navigate)
        self.fetch = self.enterContext(patch.object(page.FlowPage, '_grid_image_bytes',
                                                   AsyncMock(return_value=b'original')))
        self.old_rows = self.rows(self.old, -40)
        self.upload_rows = self.rows(self.upload, -100000, upload=True)
        self.sibling = [self.alternate, self.project, self.upload_rows[0][0], None, None, [], [[]]]
        self.before_rows = self.old_rows + self.upload_rows + [self.sibling]
        self.flow.before_media_ids = page.replies.project_snapshot_ids(self.before_rows, self.project)
        self.rows_after = self.before_rows + self.rows(self.fresh, -28)
        self.ready_at = 28
        self.submits = []
        self.ids = []
        self.observed = {self.fresh}

        async def observe(submitted, *, require_load=False):
            self.assertEqual(submitted, self.started)
            self.assertEqual(require_load, self.flow.before_media_ids is None)
            return self.observed if self.elapsed >= self.ready_at else set()

        self.flow.ready_image_ids = AsyncMock(side_effect=observe)

        async def submit(prompt, checkpoint):
            self.assertEqual(prompt, self.prompt)
            checkpoint()
            self.submits.append(self.elapsed)

        self.flow._type_and_submit = AsyncMock(side_effect=submit)
        self.direct = SimpleNamespace(bodies=[], unreadable=[], mark_submit=Mock(),
                                      wait=self.tick, verified_submit=Mock(return_value=False))

        self.Watch = page.ReplyWatch
        def replies(_tab, rpcs, *, after_navigation_to=None):
            if rpcs == [page.LIST_RPC]:
                self.assertEqual(after_navigation_to, self.original.url)
            manager = MagicMock()
            manager.__aenter__.return_value = (self.direct if rpcs == [page.IMAGE_RPC] else
                SimpleNamespace(bodies=[(page.LIST_RPC, 200, 'project')], unreadable=[]))
            return manager

        self.enterContext(patch.object(page, 'ReplyWatch', side_effect=replies))
        self.enterContext(patch.object(page.be, 'parse_reply', side_effect=lambda *_: self.rows_after))
        self.enterContext(patch.object(page, 'record_recovery'))

    async def tick(self, seconds):
        self.elapsed += seconds
        await asyncio.sleep(0)

    def rows(self, mid, delta, *, upload=False, prompt=None):
        workflow = ident()
        info = ['title', [self.started + delta, 0], None, None, mid, None if upload else ident()]
        image = [[1376, 768]] + [None] * 6 + [prompt or self.prompt]
        return [[workflow, None, None, info, self.project],
                [mid, self.project, workflow, None, None, None, [image]]]

    def list_response(self):
        return SimpleNamespace(status=200, url=self.source_url,
            request=SimpleNamespace(resource_type='xhr', timing={'startTime': self.clock.time()*1000}),
            headers={'date': formatdate(self.clock.time()+self.offset, usegmt=True)}, from_service_worker=False)

    async def run_image(self, count=1, timeout=240):
        return await self.flow.generate_images(self.prompt, count, timeout, on_ids=self.ids.append)

    def test_all_siblings_are_excluded_but_unrelated_missing_rows_fail_closed(self):
        self.assertEqual(self.flow.before_media_ids, {self.old, self.upload, self.alternate})
        for extra in [[ident(), self.project, ident(), None, None, None, []],
                      [self.old, self.project, self.upload_rows[0][0], None, None, None],
                      [ident(), None, None, ['missing', [1, 0], None, None, ident()], self.project]]:
            self.assertIsNone(self.mod.replies.project_snapshot_ids(self.before_rows + [extra], self.project))

    def test_mismatched_image_parent_is_not_a_generated_result(self):
        self.rows_after[-1][2] = self.upload_rows[0][0]
        self.assertFalse(self.mod.replies.matching_images(
            self.rows_after, self.project, self.prompt, self.flow.before_media_ids,
            self.started-120, self.started+240))

    async def test_rendered_after_28_seconds_without_legacy_model_reply(self):
        # A new network method succeeds but the legacy reply never arrives.
        self.direct.bodies = [('different-poll', 200, 'noise')]
        result = await self.run_image()
        self.assertEqual([r.media_id for r in result], [self.fresh])
        self.assertEqual(self.ids, [[self.fresh]])
        self.assertEqual(self.elapsed, 28)
        self.assertEqual(self.submits, [0])
        self.assertEqual(self.flow.recovered_images, {self.fresh: b'original'})
        self.original.goto.assert_not_awaited()
        self.tab.close.assert_awaited_once()

    async def test_old_document_cannot_supply_or_cancel_the_new_inventory(self):
        watch = self.Watch(self.original, [self.mod.LIST_RPC], after_navigation_to=self.original.url)
        watch._stream = AsyncMock()
        old = dict(loaderId='old', requestId='old-request', response=dict(url=self.source_url, status=200))
        watch._on_response(old)
        self.assertFalse(watch._replies)
        watch._on_request(dict(type='Document', loaderId='fresh', request=dict(url=self.original.url)))
        watch._on_response(old)
        watch._on_end(old, False)
        self.assertFalse(watch._replies)
        self.assertFalse(watch.unreadable)
        self.assertFalse(watch.bodies)
        watch._on_response(dict(old, loaderId='fresh', requestId='fresh-request'))
        self.assertEqual(list(watch._replies), ['fresh-request'])
        await watch._replies['fresh-request'].stream
        watch._stream.assert_awaited_once()

    async def test_lost_reply_body_does_not_end_the_wait_before_new_tile(self):
        self.direct.unreadable.append(self.mod.IMAGE_RPC)
        result = await self.run_image()
        self.assertEqual([item.media_id for item in result], [self.fresh])
        self.assertEqual(self.elapsed, 28)
        self.assertEqual(self.submits, [0])
        self.assertEqual(self.tab.close.await_count, 1)

    async def test_slow_list_does_not_disqualify_newly_added_image_in_full_inventory(self):
        self.offset = -25  # Response dated several seconds into a slow request.
        result = await self.run_image(timeout=30)
        self.assertEqual([item.media_id for item in result], [self.fresh])
        self.assertEqual(self.ids, [[self.fresh]])
        self.assertEqual(self.submits, [0])

    async def test_full_pre_submit_inventory_can_arrive_late_but_wait_is_bounded(self):
        response = SimpleNamespace(ok=True)
        self.tab.reload = AsyncMock(return_value=response)
        watch = SimpleNamespace(bodies=[], unreadable=[])
        async def delayed(seconds):
            await self.tick(seconds)
            if self.elapsed >= 7:
                watch.bodies.append((self.mod.LIST_RPC, 200, 'project'))
        watch.wait = delayed
        manager = MagicMock()
        manager.__aenter__.return_value = watch
        self.rows_after = self.before_rows
        with patch.object(self.mod, 'ReplyWatch', return_value=manager):
            _, snapshot = await self.flow._reload_baseline(self.tab, self.project)
            self.assertEqual(snapshot, {self.old, self.upload, self.alternate})
            self.assertEqual(self.elapsed, 7)
            watch.bodies.clear()
            watch.wait = self.tick
            self.elapsed = 0
            _, snapshot = await self.flow._reload_baseline(self.tab, self.project)
            self.assertIsNone(snapshot)
            self.assertEqual(self.elapsed, 15)
        self.assertEqual(self.submits, [])

    async def test_project_list_is_checked_when_grid_is_virtualized(self):
        self.observed = set()
        result = await self.run_image()
        self.assertEqual(result[0].media_id, self.fresh)
        self.assertEqual(self.elapsed, 40)
        self.assertEqual(self.submits, [0])

    async def test_without_snapshot_requires_tile_and_server_clock_even_on_first_image(self):
        self.flow.before_media_ids = None
        self.rows_after = self.rows(self.fresh, -28)
        result = await self.run_image()
        self.assertEqual(result[0].media_id, self.fresh)
        self.assertEqual(self.elapsed, 28)
        self.assertEqual(self.submits, [0])

    async def test_same_prompt_old_image_cannot_be_admitted_by_clock_slack(self):
        self.flow.before_media_ids = None
        self.rows_after = self.rows(self.fresh, -35)
        with self.assertRaisesRegex(self.mod.FlowError, 'cannot uniquely match'):
            await self.run_image(timeout=30)
        self.assertEqual(self.ids, [])
        self.fetch.assert_not_awaited()
        self.assertEqual(self.submits, [0])
        self.original.goto.assert_not_awaited()

    async def test_missing_time_or_mismatched_tile_cannot_be_delivered(self):
        self.flow.before_media_ids = None
        self.offset = None
        with self.assertRaisesRegex(self.mod.FlowError, 'server time unconfirmed'):
            await self.run_image(timeout=29)
        self.assertEqual(self.submits, [0])
        self.fetch.assert_not_awaited()
        self.assertEqual(self.ids, [])

    async def test_without_snapshot_two_generated_matches_are_ambiguous_even_with_one_tile(self):
        self.flow.before_media_ids = None
        self.rows_after += self.rows(ident(), -29)
        with self.assertRaisesRegex(self.mod.FlowError, 'cannot uniquely match'):
            await self.run_image(timeout=29)
        self.assertEqual(self.submits, [0])
        self.fetch.assert_not_awaited()
        self.assertEqual(self.ids, [])

    async def test_no_snapshot_can_never_promote_unrelated_tile(self):
        self.flow.before_media_ids = None
        self.observed = {ident()}
        with self.assertRaisesRegex(self.mod.FlowError, 'cannot uniquely match'):
            await self.run_image(timeout=29)
        self.assertEqual(self.submits, [0])
        self.fetch.assert_not_awaited()

    async def test_two_new_matches_or_partial_batch_never_delivered(self):
        self.rows_after += self.rows(ident(), -23)
        self.elapsed = 28
        with self.assertRaisesRegex(self.mod.FlowError, 'cannot uniquely match'):
            await self.flow._probe_image_project(self.prompt, self.started, 1, {self.fresh}, self.ids.append)
        self.rows_after = self.rows(self.fresh, -28)
        with self.assertRaisesRegex(self.mod.FlowError, 'cannot uniquely match'):
            await self.flow._probe_image_project(self.prompt, self.started, 2, {self.fresh}, self.ids.append)
        self.assertEqual(self.ids, [])
        self.fetch.assert_not_awaited()
        self.assertEqual(self.tab.close.await_count, 2)

    async def test_project_lag_preserves_original_tab_and_retries_only_read(self):
        initial = self.rows_after
        self.rows_after = self.before_rows
        async def update(seconds):
            await self.tick(seconds)
            if self.elapsed > 29:
                self.rows_after = initial
        self.direct.wait = update
        result = await self.run_image()
        self.assertEqual(result[0].media_id, self.fresh)
        self.assertEqual(self.ids, [[self.fresh]])
        self.assertEqual(self.submits, [0])
        self.assertEqual(self.tab.close.await_count, 2)
        self.original.goto.assert_not_awaited()

    def test_missing_snapshot_visible_ids_are_persisted_separately(self):
        from studiowright.studio import Studio
        self.flow.before_media_ids = None
        self.flow.visible_before_media_ids = {self.old}
        studio = Studio.__new__(Studio)
        studio.store = SimpleNamespace(job=lambda _: {'result': json.dumps({'stage':'preparing'})},
                                       update_job=Mock())
        raw = studio._progress('job', 'submitting', [], flow=self.flow)
        self.assertIsNone(raw['before_media_ids'])
        self.assertEqual(raw['visible_before_media_ids'], [self.old])
        self.assertFalse(raw.get('verified_media_ids'))

    def test_server_clock_requires_uncached_same_origin_list(self):
        reply = self.list_response()
        self.assertEqual(self.mod._server_offset_upper(reply), -30)
        for key, value in [('from_service_worker',True), ('url','https://example.org/x'),
                           ('headers',{'date':'invalid'}), ('headers',{'age':'20'})]:
            self.assertIsNone(self.mod._server_offset_upper(SimpleNamespace(**{**vars(reply),key:value})))


class BrowserProjectRecovery(unittest.IsolatedAsyncioTestCase):
    async def test_only_matched_tiles_original_is_clicked_and_full_file_is_required(self):
        import shutil
        from pathlib import Path
        from PIL import Image
        from playwright.async_api import async_playwright
        self.enterContext(flow_modules())
        from studiowright.flow import page as mod
        chrome = shutil.which('google-chrome') or shutil.which('chromium') or r'C:\Program Files\Google\Chrome\Application\chrome.exe'
        if not Path(chrome).is_file():
            self.skipTest('requires Chrome')
        project, mid, other = ident(), ident(), ident()
        url = mod.FLOW_ROOT + 'project/' + project
        html = f"""<meta charset="utf-8">
          <flow-image-tile><img data-media-id="{other}"><button onclick="wrong()"><mat-icon>more_vert</mat-icon></button></flow-image-tile>
          <flow-image-tile><img data-media-id="{mid}"><button aria-controls="root" onclick="this.setAttribute('aria-expanded','true')"><mat-icon>more_vert</mat-icon></button></flow-image-tile>
          <div class="cdk-overlay-pane">
           <div role="menu" id="root"><button role="menuitem" aria-controls="sizes" onmouseenter="this.setAttribute('aria-expanded','true')"><mat-icon>download</mat-icon>下载</button></div>
           <div role="menu" id="unrelated"><button role="menuitem" onclick="wrong()">2K 原始大小 (2K)</button></div>
           <div role="menu" id="sizes"><button role="menuitem" onclick="wrong()">4K 已高清重塑</button>
            <button id="original" role="menuitem" onclick="actions.push('original')">2K 原始大小 (2K)</button></div>
          </div><script>window.actions=[];function wrong(){{actions.push('wrong')}}</script>"""
        item = SimpleNamespace(media_id=mid,width=2496,height=1664)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=chrome)
            try:
                tab = await browser.new_page()
                await tab.route('**/*',lambda r:r.fulfill(content_type='text/html',body=html))
                await tab.goto(url)
                flow = mod.FlowPage(tab,project,SimpleNamespace(browser=browser))
                sizes = iter([(512,341),(2496,1664)])
                def capture(_session,folder,*,frame_id):
                    self.assertTrue(frame_id)
                    target = folder/'original.png'
                    Image.new('RGB',next(sizes)).save(target)
                    manager = MagicMock()
                    manager.__aenter__.return_value = SimpleNamespace(names={'only':'original.png'},
                        started=AsyncMock(return_value=True),saved=AsyncMock(return_value=target))
                    return manager
                with patch.object(mod,'DownloadCatcher',side_effect=capture) as catcher:
                    self.assertIsNone(await flow._grid_original_image_bytes(item))
                    data = await flow._grid_original_image_bytes(item)
                    self.assertTrue(data.startswith(b'\x89PNG'))
                    await tab.locator('#original').evaluate("b=>b.parentNode.append(b.cloneNode(true))")
                    self.assertIsNone(await flow._grid_original_image_bytes(item))
                    self.assertEqual(catcher.call_count,2)
                self.assertEqual(await tab.evaluate('window.actions'),['original','original'])
            finally:
                await browser.close()

    async def test_chrome_delivers_without_legacy_reply_and_preserves_original_tab(self):
        import io
        import shutil
        import time
        from pathlib import Path
        from PIL import Image
        from playwright.async_api import async_playwright
        self.enterContext(flow_modules())
        from studiowright.flow import page as mod
        chrome = shutil.which('google-chrome') or shutil.which('chromium') or r'C:\Program Files\Google\Chrome\Application\chrome.exe'
        if not Path(chrome).is_file():
            self.skipTest('requires Chrome')
        buf = io.BytesIO()
        Image.new('RGB', (384, 216)).save(buf, 'WEBP')
        image = buf.getvalue()
        project, old, alternate, workflow = [ident() for _ in range(4)]
        url = mod.FLOW_ROOT + 'project/' + project
        prompt = 'test scene'
        submissions = []
        rows = [[workflow, None, None, ['upload', [1000, 0], None, None, old, None], project],
                [old, project, workflow, None, None, [], [[]]],
                [alternate, project, workflow, None, None, [], [[]]]]
        original_rows = list(rows)
        current = None

        async def respond(route):
            # All resources including the list replies are in-memory fixtures.
            address = route.request.url
            if address == url:
                html = """<button class="settings-trigger-button">Ready</button>
                    <script>fetch('/batchexecute?rpcids=Zzl0ze').then(r=>r.text())</script>"""
                if current:
                    html += f'<flow-image-tile><img data-media-id="{current}" src="/asb/{current}"></flow-image-tile>'
                return await route.fulfill(content_type='text/html', body=html)
            if address.endswith('/batchexecute?rpcids=' + mod.LIST_RPC):
                body = json.dumps([['wrb.fr', mod.LIST_RPC, json.dumps(rows)]])
                return await route.fulfill(content_type='application/json', body=body,
                                           headers={'Date': formatdate(time.time()-31, usegmt=True)})
            if address.endswith('/asb/' + str(current)):
                return await route.fulfill(content_type='image/webp', body=image)
            return await route.abort()

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=chrome)
            try:
                for missing in (False, True):
                    with self.subTest(missing=missing):
                        # These subtests are separate submitting sessions. Do not
                        # leak the previous synthetic, future-dated result into this one.
                        rows[:] = original_rows
                        current = None
                        ctx = await browser.new_context(service_workers='block')
                        await ctx.route('**/*', respond)
                        original = await ctx.new_page()
                        await original.goto(url)
                        flow = mod.FlowPage(original, project)
                        _, snapshot = await flow._reload_baseline(original, project)
                        self.assertTrue({old, alternate} <= snapshot)
                        flow.before_media_ids = None if missing else snapshot
                        await original.evaluate('window.originalTab = true')
                        marks = []
                        async def submit(text, before_submit):
                            nonlocal current
                            self.assertEqual(text, prompt)
                            before_submit()
                            submissions.append(text)
                            current, parent = ident(), ident()
                            # Time is sent by the service clock, three seconds after
                            # the action. The browser does not emit the old RPC.
                            now = int(time.time()) - 28
                            rows.extend([[parent, None, None, ['new', [now, 0], None, None, current, ident()], project],
                                         [current, project, parent, None, None, [], [[[384, 216]] + [None]*6 + [prompt]]]])
                            await original.evaluate("""id => setTimeout(() => {
                                const tile = document.createElement('flow-image-tile');
                                const img = new Image(); img.dataset.mediaId = id;
                                img.src = '/asb/' + id; tile.append(img); document.body.append(tile);
                            }, 75)""", current)

                        flow._type_and_submit = submit
                        # If the normal early path fails, do not pass via the 240s fallback.
                        with patch.object(mod, 'record_recovery') as record:
                            result, = await asyncio.wait_for(
                                flow.generate_images(prompt, on_ids=marks.append), timeout=16)
                            record.assert_any_call('original_image_early_delivery', count=1)
                        self.assertEqual(result.media_id, current)
                        self.assertEqual(marks, [[current]])
                        self.assertEqual(flow.recovered_images[current], image)
                        self.assertEqual(ctx.pages, [original])
                        self.assertTrue(await original.evaluate('window.originalTab'))
                        await ctx.close()
                self.assertEqual(submissions, [prompt, prompt])
            finally:
                await browser.close()
