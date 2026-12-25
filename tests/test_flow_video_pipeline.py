import asyncio
import gc
import importlib.util
import json
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack, contextmanager, suppress
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch


SNAPSHOT = Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot'
CONSOLE = SNAPSHOT / 'flow/console'


def load_file(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def console_directory():
    with tempfile.TemporaryDirectory() as directory:
        try:
            yield directory
        finally:
            # Windows cannot remove SQLite files until cyclic mock references are released.
            gc.collect()


@contextmanager
def flow_modules():
    dispatch = load_file('flow_pipeline_dispatch', CONSOLE / 'dispatch_limit.py')
    paths = [CONSOLE, SNAPSHOT / 'flow/source/src', SNAPSHOT / 'workbench']
    with patch.object(sys, 'path', [*map(str, paths), *sys.path]), \
            patch.dict(sys.modules, dispatch_limit=dispatch):
        yield load_file('flow_pipeline_console', CONSOLE / 'server.py')


class FlowVideoPipeline(unittest.IsolatedAsyncioTestCase):
    def test_recovery_requires_same_project_time_prompt_and_new_image(self):
        with flow_modules():
            from studiowright.flow.replies import matching_images
            project, mid, wf, gen = [str(uuid.uuid4()) for _ in range(4)]
            media = [mid, project, wf, None, None, None, [[[1376, 768]] + [None]*6 + ['rain']]]
            payload = [[wf, None, None, ['title', [1797335518, 0], None, None, mid, gen], project], media]
            def match(prompt='rain', before=None, since=1797335500):
                return matching_images(payload, project, prompt, before or set(), since, 1797335800)
            self.assertEqual(match()[mid].width, 1376)
            self.assertFalse(match(before={mid}))
            self.assertFalse(match(since=1797335555))
            self.assertFalse(match(prompt='rai'))
            media[1] = str(uuid.uuid4())
            self.assertFalse(match())
            media[1] = project
            payload[0][3][5] = None
            self.assertFalse(match())

    async def test_timeout_recovers_original_once_or_stops_on_ambiguity(self):
        with flow_modules():
            from studiowright.flow import page as mod
            from studiowright.studio import Studio
            from PIL import Image
            import io
            from contextlib import nullcontext
            buf = io.BytesIO()
            Image.new('RGB', (256, 256)).save(buf, 'WEBP')
            raw = buf.getvalue()
            for count in (0, 1, 2):
                project = str(uuid.uuid4())
                page = Mock(goto=AsyncMock(), close=AsyncMock())
                original = Mock(goto=AsyncMock())
                original.context.new_page = AsyncMock(return_value=page)
                flow = mod.FlowPage(original, project)
                original.url = page.url = flow.url
                flow.grid_media_ids = AsyncMock(return_value=set())
                flow.before_media_ids = set()
                flow.foreground_interaction = lambda: nullcontext()
                flow._type_and_submit = AsyncMock()
                flow.edit_view_urls = AsyncMock(return_value={})
                tile = page.locator.return_value
                tile.first.wait_for = AsyncMock()
                tile.count = AsyncMock(return_value=1)
                tile.evaluate = AsyncMock(return_value=('https://flow.google.com/asb/abc', 256, 256))
                response = SimpleNamespace(status=200, body=AsyncMock(return_value=raw), dispose=AsyncMock())
                page.context.request.get = AsyncMock(return_value=response)
                watcher = MagicMock()
                watcher.__aenter__.return_value = SimpleNamespace(bodies=[], unreadable=[])
                listing = MagicMock()
                listing.__aenter__.return_value = SimpleNamespace(bodies=[('list', 200, 'data')], unreadable=[])
                matches = {}
                for _ in range(count):
                    mid = str(uuid.uuid4())
                    matches[mid] = mod.replies.ImageResult(mid, '', 256, 256, recovered=True)
                with patch.object(mod, 'ReplyWatch', side_effect=[watcher, listing]), \
                        patch.object(mod.be, 'parse_reply', return_value=[]), \
                        patch.object(mod.replies, 'matching_images', return_value=matches):
                    if count != 1:
                        with self.assertRaisesRegex(mod.FlowError, 'do not resubmit'):
                            await flow.generate_images('rain', timeout_s=0)
                    else:
                        result = await flow.generate_images('rain', timeout_s=0)
                        self.assertEqual(result[0].media_id, mid)
                        with tempfile.TemporaryDirectory() as directory:
                            files = await Studio._download_all(Mock(), flow, [(mid, '', None)],
                                                               Path(directory), 'shot', '.jpg')
                            self.assertEqual(Path(files[0]).read_bytes(), raw)
                            self.assertEqual(Path(files[0]).suffix, '.webp')
                        tile.evaluate.return_value = ('https://flow.google.com/asb/abc', 128, 128)
                        self.assertIsNone(await mod.FlowPage(page, project)._grid_image_bytes(result[0], {}))
                flow._type_and_submit.assert_awaited_once()
                flow.edit_view_urls.assert_not_awaited()
                page.remove_listener.assert_called_once()
                original.goto.assert_not_awaited()
                page.close.assert_awaited_once()

    def test_timeout_receipt_is_reconciled_once_without_new_attempt(self):
        import hashlib
        with flow_modules() as runtime, console_directory() as directory:
            store = runtime.Store(Path(directory) / 'console-data')
            params = dict(prompt='rain', count=1)
            task = store.create_task('profile', 'project', 'image', params, 'key', auto_retry=False)
            tid = task['id']
            with store.connect() as db:
                db.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
            db.close()
            job = dict(job_id='job', project_id='project', stage='submitting', status='failed',
                       media_ids=[], files=[])
            store.finish(tid, dict(source_jobs=[job]), 'no image reply within 240 s', 'not_safe_to_repeat')
            mid = str(uuid.uuid4())
            path = Path(directory) / 'output' / tid / (mid + '.webp')
            path.parent.mkdir(parents=True)
            path.write_bytes(b'verified')
            def attach(prompt):
                store.reconcile_image_timeout(tid, 'job', 'profile', 'project', prompt, mid, path,
                                              hashlib.sha256(path.read_bytes()).hexdigest())
            with self.assertRaises(ValueError):
                attach('wrong')
            attach('rain')
            with self.assertRaises(ValueError):
                attach('rain')
            self.assertEqual(store.task(tid)['status'], 'succeeded')
            self.assertEqual(len(store.retry_detail(tid)['attempts']), 1)
            self.assertEqual(store.create_task('profile', 'project', 'image', params, 'key')['id'], tid)

    async def test_media_identity_rejects_old_unverified_and_short_image_batches(self):
        with flow_modules():
            from studiowright.flow import page as mod
            project, old, new = [str(uuid.uuid4()) for _ in range(3)]
            for count in (1, 2):
                flow = mod.FlowPage(Mock(), project)
                flow.grid_media_ids = AsyncMock(return_value=set())
                flow.before_media_ids = {old}
                flow._type_and_submit = AsyncMock()
                flow._probe_image_project = AsyncMock(side_effect=mod.FlowError('review'))
                watcher = MagicMock()
                watch = watcher.__aenter__.return_value
                watch.unreadable = []
                watch.bodies = [(mod.IMAGE_RPC, 200, [mod.replies.IMAGE_URL_PREFIX + old]),
                                (mod.IMAGE_RPC, 200, [mod.replies.IMAGE_URL_PREFIX + x for x in (old, new)])]
                watch.verified_submit = Mock(side_effect=lambda i, rpc: i == 1)
                with patch.object(mod, 'ReplyWatch', return_value=watcher), \
                        patch.object(mod.be, 'parse_reply', side_effect=lambda text, _: text):
                    if count == 1:
                        items = await flow.generate_images('same', count, timeout_s=0)
                        self.assertEqual([item.media_id for item in items], [new])
                    else:
                        with self.assertRaisesRegex(mod.FlowError, 'review'):
                            await flow.generate_images('same', count, timeout_s=0)
                        self.assertEqual(flow._probe_image_project.await_args.kwargs['media_ids'], {new})
                    flow._type_and_submit.assert_awaited_once()

    async def test_media_identity_persists_baseline_and_verified_ids(self):
        with flow_modules():
            from studiowright.flow import page as mod
            from studiowright.studio import Studio
            old, new, project, wf, gen = [str(uuid.uuid4()) for _ in range(5)]
            payload = [[wf, None, None, ['older', [1000, 0], None, None, old, gen], project],
                       [old, project, wf, None, None, None, [[[1376, 768]] + [None]*6 + ['rain']]]]
            watch = MagicMock()
            watch.__aenter__.return_value.bodies = [(mod.LIST_RPC, 200, 'data')]
            watch.__aenter__.return_value.unreadable = []
            page = Mock(reload=AsyncMock(return_value=SimpleNamespace(ok=True)))
            flow = mod.FlowPage(page, project)
            with patch.object(mod, 'ReplyWatch', return_value=watch), \
                    patch.object(mod.be, 'parse_reply', return_value=payload):
                _, flow.before_media_ids = await flow._reload_baseline(page, project)
            self.assertEqual(flow.before_media_ids, {old})
            self.assertFalse(mod.replies.matching_images(payload, project, 'rain', flow.before_media_ids,
                                                         1090 - mod.CLOCK_SLACK_S, 1300))
            with self.assertRaisesRegex(mod.FlowError, 'missing project baseline'):
                await flow.recover_project_images('rain', None, 1090, 1300, 1, 'timeout')
            studio = Studio.__new__(Studio)
            job = {'result': '{}'}
            studio.store = SimpleNamespace(job=lambda _: job,
                update_job=lambda _, result: job.update(result=json.dumps(result)))
            studio._progress('job', 'submitting', [], flow=flow)
            studio._progress('job', 'submitted', [new])
            result = json.loads(job['result'])
            self.assertEqual(result['before_media_ids'], [old])
            self.assertEqual(result['verified_media_ids'], [new])
            self.assertTrue(result['submit_checkpoint_at'])

    async def test_media_identity_rejects_incomplete_baselines_even_with_a_valid_pair(self):
        with flow_modules():
            from studiowright.flow import page as mod
            project, wf, mid, gen, wf2, mid2 = [str(uuid.uuid4()) for _ in range(6)]
            valid = [[wf, None, None, ['title', [1000, 0], None, None, mid, gen], project],
                     [mid, project, wf, None, None, None, [['rain']]]]
            upload = [wf2, None, None, ['upload', [999, 0], None, None, mid2], project]
            media = [mid2, project, wf2, None, None, None, [[]]]
            page = Mock(reload=AsyncMock(return_value=SimpleNamespace(ok=True)))
            for extra, unreadable, expected in [
                    ([upload], [], None), ([media], [], None),
                    ([upload, [mid2, project, wf, None, None, None]], [], None),
                    ([upload, media], [], {mid, mid2}), ([], [mod.LIST_RPC], None)]:
                watch = MagicMock()
                watch.__aenter__.return_value = SimpleNamespace(
                    bodies=[(mod.LIST_RPC, 200, 'data')], unreadable=unreadable)
                with patch.object(mod, 'ReplyWatch', return_value=watch), \
                        patch.object(mod.be, 'parse_reply', return_value=valid + extra):
                    _, baseline = await mod.FlowPage._reload_baseline(page, project)
                self.assertEqual(baseline, expected)

    async def test_media_identity_lookup_keeps_generated_ids_when_download_fails_or_succeeds(self):
        with flow_modules():
            from studiowright.flow import replies
            from studiowright.studio import ImageRequest, Studio
            project, old, new = [str(uuid.uuid4()) for _ in range(3)]

            async def generated(prompt, count, *, on_submit, on_ids):
                on_submit()
                # No initial response. The project lookup identified the result.
                return [replies.ImageResult(new, '', recovered=True)]

            for fail in (True, False):
                job = {'project_id': project, 'params': '{}', 'result': None}
                def update_job(_, **fields):
                    if 'result' in fields:
                        fields['result'] = json.dumps(fields['result'])
                    job.update(fields)
                studio = Studio.__new__(Studio)
                studio.profile, studio.console_task_id, studio.console_attempt_ordinal = 'fixture', 'task', 0
                studio.store = SimpleNamespace(job=lambda _: job, update_job=update_job,
                                               create_job=lambda *_: 'source')
                studio._locked, studio._lock = AsyncMock(), Mock()
                studio._project, studio._media_ids = AsyncMock(return_value=project), AsyncMock(return_value=[])
                studio.governor = Mock(wait_turn=AsyncMock())
                studio._capture_failure_page, studio._out_dir = AsyncMock(return_value=None), Mock()
                flow = SimpleNamespace(page=Mock(), before_media_ids={old}, generate_images=generated,
                                       reset=AsyncMock(), apply_image_options=AsyncMock())
                studio._generation_page = AsyncMock(return_value=(None, flow))
                studio._download_all = AsyncMock(side_effect=OSError('download') if fail else None,
                                                 return_value=['result.jpg'])
                if fail:
                    with self.assertRaisesRegex(OSError, 'download'):
                        await studio.image(ImageRequest('rain'))
                else:
                    public = await studio.image(ImageRequest('rain'))
                    self.assertNotIn('before_media_ids', public)
                receipt = json.loads(job['result'])
                self.assertEqual(receipt['stage'], 'generated' if fail else 'delivered')
                self.assertEqual(receipt['verified_media_ids'], [new])
                self.assertEqual(receipt['before_media_ids'], [old])
                self.assertTrue(receipt['submit_checkpoint_at'])

    async def test_media_identity_video_poll_cannot_introduce_unrelated_or_partial_results(self):
        with flow_modules():
            from studiowright.flow import page as mod
            project, wf, old, new = [str(uuid.uuid4()) for _ in range(4)]
            def record(mid):
                return [mid, project, wf, None, None, [None]*8 + [[2]], None,
                        [mod.replies.VIDEO_URL_PREFIX + mid]]
            for count in (1, 2):
                flow = mod.FlowPage(Mock(), project)
                flow.grid_media_ids = AsyncMock(return_value=set())
                flow._type_and_submit = AsyncMock()
                flow.recover_project_videos = AsyncMock(side_effect=mod.FlowError('review'))
                watch = MagicMock()
                current = watch.__aenter__.return_value
                current.bodies = [('poll', 200, record(old)), ('YhhmEf', 200, record(new))]
                current.verified_submit = Mock(side_effect=lambda i, rpc: i == 1)
                current.wait = AsyncMock()
                with patch.object(mod, 'ReplyWatch', return_value=watch), \
                        patch.object(mod.be, 'parse_reply', side_effect=lambda text, _: text):
                    confirmed = Mock()
                    if count == 1:
                        clips = await flow.generate_video('rain', .1, expected_count=count, on_ids=confirmed)
                        self.assertEqual([item.media_id for item in clips], [new])
                    else:
                        with self.assertRaisesRegex(mod.FlowError, 'review'):
                            await flow.generate_video('rain', .05, expected_count=count, on_ids=confirmed)
                    confirmed.assert_called_once_with([new])
                    flow._type_and_submit.assert_awaited_once()

    async def test_media_identity_timeout_only_fetches_finished_video(self):
        with flow_modules():
            from studiowright.flow import page as mod
            project, wf, mid, gen = [str(uuid.uuid4()) for _ in range(4)]
            flow = mod.FlowPage(Mock(goto=AsyncMock()), project)
            flow.page.locator.return_value.first.wait_for = AsyncMock()
            flow._type_and_submit = AsyncMock()
            for state, prompt, ids, expect in [(3,'rain',[],True), (2,'rain',[],False), (3,'snow',[],False),
                                               (3,'rain',[gen],False), (3,'rain',[mid],True)]:
                payload = [[wf, None, None, ['title', [1000,0], None, None, mid, gen], project],
                           [mid, project, wf, None, None, [None]*6 + [['rain'],None,[state]], None, []]]
                watch = MagicMock()
                watch.__aenter__.return_value.bodies = [(mod.LIST_RPC, 200, 'data')]
                with patch.object(mod, 'ReplyWatch', return_value=watch), \
                        patch.object(mod.be, 'parse_reply', return_value=payload):
                    lookup = flow.recover_project_videos(prompt, set(), 1027, 1100, 1, 'timeout', media_ids=ids)
                    if expect:
                        clips = await lookup
                        self.assertEqual([clip.media_id for clip in clips], [mid])
                    else:
                        with self.assertRaises(mod.FlowError):
                            await lookup
            flow._type_and_submit.assert_not_awaited()

    async def test_media_identity_unknown_price_blocks_explicit_cap(self):
        with flow_modules():
            from studiowright.studio import Studio, VideoRequest
            from studiowright.flow.page import FlowError
            for cap, quote, blocked in [(10, None, True), (10, 20, True), (10, 10, False),
                                        (10000, None, True), (None, None, False)]:
                studio = Studio.__new__(Studio)
                studio._locked = AsyncMock()
                studio._lock = Mock()
                studio._project = AsyncMock(return_value='project')
                studio._media_ids = AsyncMock(return_value=[])
                studio.profile, studio.console_task_id, studio.console_attempt_ordinal = 'fixture', None, 0
                studio.store, studio._progress = Mock(), Mock()
                flow = SimpleNamespace(page=Mock(), reset=AsyncMock(), apply_video_options=AsyncMock(return_value=quote))
                studio._generation_page = AsyncMock(return_value=(None, flow))
                studio._fail = AsyncMock()
                studio._submit_guarded = AsyncMock(side_effect=FlowError('submission reached'))
                with self.assertRaisesRegex(FlowError, 'nothing was submitted' if blocked else 'submission reached'):
                    await studio.video(VideoRequest('rain', max_credits=cap))
                self.assertEqual(studio._submit_guarded.await_count, int(not blocked))

    async def test_media_identity_insufficient_credits_only_before_submit(self):
        with flow_modules():
            from studiowright.flow import page as mod
            from studiowright.studio import Studio
            from foreground_input import InputNotSubmitted
            flow = mod.FlowPage(Mock(), 'test')
            flow.page.locator.return_value.first.is_visible = AsyncMock(return_value=True)
            checkpoint = Mock()
            with self.assertRaises(mod.InsufficientCredits):
                await flow._type_and_submit('test', checkpoint)
            checkpoint.assert_not_called()
            for stage in ('preparing', 'submitting'):
                for exc in [InputNotSubmitted('pre_submit_failed:flow_insufficient_credits'),
                            mod.InsufficientCredits('flow_insufficient_credits')]:
                    job = {'result': json.dumps({'stage':stage}), 'params':'{}', 'project_id':'test'}
                    studio = Studio.__new__(Studio)
                    studio.store = SimpleNamespace(job=Mock(return_value=job), update_job=Mock())
                    studio._capture_failure_page = AsyncMock(return_value=None)
                    await studio._fail('id', exc, mod.FLOW_ROOT)
                    result = studio.store.update_job.call_args.kwargs['result']
                    self.assertEqual(result['retry_evidence'], 'insufficient_credits_before_submit'
                                     if stage == 'preparing' else 'not_safe_to_repeat')

    def test_live_omni_menu(self):
        with flow_modules():
            from studiowright.flow.options import DURATIONS, VideoModel, VideoOptions, OptionError

            self.assertEqual([m for m in VideoModel if m.offered], [VideoModel.OMNI_FLASH_2])
            self.assertEqual(VideoOptions().model, VideoModel.OMNI_FLASH_2)
            self.assertEqual(DURATIONS, tuple(range(3, 16)))
            for seconds in DURATIONS:
                self.assertEqual(VideoOptions.build(duration=seconds).model, VideoModel.OMNI_FLASH_2)
            for args in (dict(duration=2), dict(duration=16), dict(model='omni-flash')):
                with self.assertRaises(OptionError):
                    VideoOptions.build(**args)

    async def test_reference_confirmation_is_optional(self):
        with flow_modules():
            from studiowright.flow.page import FlowPage, PlaywrightTimeout

            for mode in ('direct', 'confirm', 'detached'):
                control = Mock(count=AsyncMock(return_value=1), is_enabled=AsyncMock(return_value=True),
                               click=AsyncMock(), wait_for=AsyncMock(), fill=AsyncMock())
                control.first = control
                control.filter.return_value = control
                if mode == 'detached':
                    control.click.side_effect = [None, None, PlaywrightTimeout('closed')]
                target = SimpleNamespace(page=Mock(), names={'asset': 'unique.png'},
                    attachments=AsyncMock(side_effect=[1, 2] if mode == 'direct' else [1, 1, 2]))
                target.page.locator.return_value = control
                self.assertTrue(await FlowPage._pick_by_name(target, 'asset'))
                self.assertEqual(control.click.await_count, 2 if mode == 'direct' else 3)

    async def test_tail_picker_handles_direct_bind_confirmation_and_disappearing_button(self):
        with flow_modules():
            from playwright.async_api import TimeoutError as PlaywrightTimeout
            from studiowright.flow import page as flow_page, selectors

            for scenario in ('direct', 'confirm', 'detached', 'wrong_frame', 'unusable'):
                with self.subTest(scenario=scenario):
                    attached = scenario in ('direct', 'wrong_frame')

                    async def attach(**_):
                        nonlocal attached
                        attached = True
                        if scenario == 'detached':
                            raise PlaywrightTimeout('confirmation disappeared')

                    preview = SimpleNamespace(count=AsyncMock(side_effect=lambda: int(attached)),
                        evaluate=AsyncMock(return_value=(None, '/asb/' + ('other' if scenario == 'wrong_frame' else 'wanted'))))
                    invalid = SimpleNamespace(count=AsyncMock(return_value=int(scenario == 'unusable')))
                    empty = SimpleNamespace(count=AsyncMock(side_effect=lambda: int(not attached)))
                    confirm = Mock(count=AsyncMock(return_value=1), is_enabled=AsyncMock(return_value=True),
                                   click=AsyncMock(side_effect=attach))
                    confirm.filter.return_value = confirm
                    page = SimpleNamespace(locator=Mock(return_value=confirm))
                    slot = SimpleNamespace(locator=Mock(side_effect=lambda selector: {
                        selectors.FRAME_IMAGE: preview, 'button.empty-chip': empty,
                        "button.chip-container-disabled mat-icon:text-is('error')": invalid,
                    }[selector]))
                    flow = flow_page.FlowPage(page, 'fixture-project')
                    with patch.object(flow_page, 'time', SimpleNamespace(monotonic=count().__next__)), \
                            patch.object(flow_page, 'asyncio', SimpleNamespace(sleep=AsyncMock())):
                        if scenario in ('wrong_frame', 'unusable'):
                            error = flow_page.FrameSelectionError if scenario == 'wrong_frame' else flow_page.FlowError
                            with self.assertRaises(error) as caught:
                                await flow._confirm_end_frame(slot, 'media-a', 'wanted')
                            self.assertIs(type(caught.exception), error)
                        else:
                            await flow._confirm_end_frame(slot, 'media-a', 'wanted')
                    self.assertEqual(confirm.click.await_count, int(scenario in ('confirm', 'detached')))

    def test_console_preserves_nano_banana_3_reference_settings(self):
        with flow_modules() as module:
            from adapter import RealAdapter
            from studiowright.flow.options import ImageOptions, image_models

            console = module.Console.__new__(module.Console)
            console.store = Mock()
            console.store.account.return_value = {'state': 'verified', 'email': 'a@example.test'}
            console.references = Mock()
            console.adapter = RealAdapter.__new__(RealAdapter)
            params = {'model': 'nano-banana-3', 'prompt': 'fixture', 'aspect': '8:1',
                      'resolution': '2K', 'effort': 'high', 'mode': 'image-to-image',
                      'reference_ids': [str(uuid.uuid4())]}
            body = {'profile': 'account-a', 'project': str(uuid.uuid4()), 'kind': 'image',
                    'params': params, 'confirm_generation': True, 'request_key': str(uuid.uuid4())}
            _, _, _, stored, _ = console.validate(body, with_references=True)
            for field in params:
                self.assertEqual(stored[field], params[field])
            options = console.adapter.validate('image', stored)
            self.assertEqual((options.resolution, options.effort, options.aspect.value), ('2K', 'high', '8:1'))
            self.assertEqual((ImageOptions.build('nano-banana-3').resolution,
                              ImageOptions.build('nano-banana-3').effort), ('1K', 'medium'))
            self.assertNotIn('nano-banana-pro', {row['id'] for row in image_models()})

    async def test_flow_submit_uses_guarded_input_before_the_submit_checkpoint(self):
        with flow_modules(), tempfile.TemporaryDirectory() as home:
            from foreground_input import InputNotSubmitted, Target
            from provider_paste_hooks import flow_submit

            for scenario, prompt in (('text', 'A small blue mug on a wooden desk.'),
                                     ('focus_lost', 'A small blue mug on a wooden desk.'),
                                     ('multiline', 'A\nBlue mug on a wooden desk')):
                with self.subTest(scenario=scenario):
                    editor = ''
                    actions = []

                    async def insert(character):
                        nonlocal editor
                        editor += character
                        actions.append(('insert', character))

                    async def delete(key):
                        nonlocal editor
                        self.assertEqual(key, 'Backspace')
                        actions.append(('delete', editor))
                        editor = ''

                    async def paste(*args):
                        nonlocal editor
                        editor += args[-1]
                        actions.append(('paste', args[-1]))

                    async def guard(script, parts):
                        async def evaluate(_, mode=None):
                            if mode in ('ready', 'dispose'):
                                return True
                            if editor != ''.join(parts):
                                return False
                            await delete('Backspace')
                            return True
                        return SimpleNamespace(evaluate=evaluate, dispose=AsyncMock())

                    composer = SimpleNamespace(evaluate=AsyncMock(side_effect=lambda script: editor),
                                               evaluate_handle=guard)
                    page = SimpleNamespace(
                        evaluate=AsyncMock(return_value=list(prompt[:5])),
                        keyboard=SimpleNamespace(insert_text=insert, press=delete),
                    )
                    driver = SimpleNamespace(
                        activate_and_confirm=AsyncMock(return_value=True),
                        composer_ready_cdp=AsyncMock(return_value=True),
                        composer_text=AsyncMock(side_effect=lambda *_: editor),
                        confirm_focus=AsyncMock(side_effect=lambda *_: scenario != 'focus_lost' or not actions),
                        copy_prompt_and_paste=AsyncMock(side_effect=paste),
                    )
                    button = SimpleNamespace(
                        is_visible=AsyncMock(return_value=True),
                        is_disabled=AsyncMock(return_value=False),
                        click=AsyncMock(side_effect=lambda: actions.append('submit')),
                    )
                    kwargs = dict(page=page, composer=composer, submit_button=button,
                                  credits_warning=SimpleNamespace(is_visible=AsyncMock(return_value=False)), target=Target('fixture', 42, 8, 0),
                                  prompt=prompt, queue=None, driver=driver, reserved=True,
                                  on_submit=lambda: actions.append('checkpoint'),
                                  on_click=lambda: actions.append('click_started'))
                    with patch('foreground_input.random.randint', return_value=2), \
                            patch('foreground_input.Path.home', return_value=Path(home)), \
                            patch('foreground_input._pacing_wait', AsyncMock()), \
                            patch('pointer_sequence.record_input_action'):
                        if scenario == 'focus_lost':
                            with self.assertRaisesRegex(InputNotSubmitted, '^window_focus_lost$'):
                                await flow_submit(**kwargs)
                            self.assertEqual(actions, [('insert', 'A'), ('insert', ' '), ('insert', 's')])
                            driver.confirm_focus.assert_awaited()
                            self.assertEqual(driver.confirm_focus.await_count, 2)
                        else:
                            await flow_submit(**kwargs)
                            self.assertEqual(editor, prompt)
                            prefix_input = [] if scenario == 'multiline' else [
                                ('insert', 'A'), ('insert', ' '), ('insert', 's'), ('delete', 'A s')]
                            self.assertEqual(actions, [
                                *prefix_input, ('paste', prompt), 'checkpoint', 'click_started', 'submit',
                            ])

    async def test_submit_timing_is_recorded_once_only_after_desktop_lease_release(self):
        with flow_modules(), tempfile.TemporaryDirectory() as home:
            from foreground_lease import ForegroundLease
            from task_coordinator import Coordinator

            coordinator = Coordinator(Path(home) / 'coordination')
            coordinator.begin('fixture', 'submit-task')

            async def release(*_):
                self.assertEqual([event['action'] for event in coordinator.events('submit-task')],
                                 ['task_preparation_started'])

            manager = SimpleNamespace(__aenter__=AsyncMock(), __aexit__=AsyncMock(side_effect=release))
            with patch('foreground_lease.ForegroundQueue', return_value=SimpleNamespace(
                    acquire_async=Mock(return_value=manager))), \
                    patch('foreground_lease.time', SimpleNamespace(monotonic=Mock(side_effect=[3.0, 3.042]))):
                lease = ForegroundLease()
                await lease.acquire()
                lease.mark_submit_click()
                await lease.release()
                await lease.release()

            manager.__aexit__.assert_awaited_once()
            event = coordinator.events('submit-task')[-1]
            self.assertEqual(event['action'], 'submit_to_focus_release')
            self.assertEqual(json.loads(event['detail']), {'elapsed_ms': 42})

    async def test_foreground_preparation_refreshes_before_activation_and_preserves_drafts(self):
        with flow_modules():
            from studiowright.flow import page as flow_page

            project = str(uuid.uuid4())
            url = flow_page.FLOW_ROOT + 'project/' + project
            registry = Mock()
            registry.bind.return_value = 'reused'
            registration = {'pid': 42, 'port': 9333, 'targets': {'task-target'}}
            channel = SimpleNamespace(
                send=AsyncMock(side_effect=lambda name, *_: (
                    {'targetInfo': {'targetId': 'task-target'}} if name == 'Target.getTargetInfo'
                    else {'windowId': 17}
                )),
                detach=AsyncMock(),
            )
            for outcome in ('ready', 'draft', 'timeout', 'redirect', 'http_error'):
                with self.subTest(outcome=outcome), ExitStack() as cleanup:
                    actions = []
                    title = 'Flow project'
                    page = SimpleNamespace(url=url)

                    async def check_editor(_):
                        actions.append('check editor')
                        if outcome == 'draft':
                            raise flow_page.FlowError('existing_flow_draft')

                    async def reload_page(**_):
                        actions.append('reload')
                        if outcome == 'timeout':
                            raise flow_page.PlaywrightTimeout('reload timeout')
                        if outcome == 'redirect':
                            page.url = 'https://flow.google.com/'
                        return SimpleNamespace(ok=outcome != 'http_error')

                    async def set_title(_, arg):
                        nonlocal title
                        previous = title
                        title = arg if isinstance(arg, str) else arg['previous']
                        return previous

                    page.reload = AsyncMock(side_effect=reload_page)
                    page.bring_to_front = AsyncMock(side_effect=lambda: actions.append('bring to front'))
                    page.evaluate = AsyncMock(side_effect=set_title)
                    context = SimpleNamespace(pages=[page], new_cdp_session=AsyncMock(return_value=channel))
                    session = SimpleNamespace(context=context, _safe_editor=check_editor)
                    driver = SimpleNamespace(
                        activate_and_confirm=AsyncMock(side_effect=lambda _: actions.append('activate') or True),
                        _os_focus_confirmed=AsyncMock(return_value=True),
                    )
                    layout = Mock(side_effect=lambda *_: [{'title': title, 'id': 8, 'workspace': 0}])
                    cleanup.enter_context(patch('flow_task_window.registration', return_value=registration))
                    cleanup.enter_context(patch('task_window_registry.TaskWindowRegistry', return_value=registry))
                    cleanup.enter_context(patch('task_window_registry.process_identity', return_value=('fixture', '99')))
                    cleanup.enter_context(patch('desktop_layout.call', layout))
                    cleanup.enter_context(patch('desktop_layout.gui_env', return_value={}))
                    cleanup.enter_context(patch('wayland_desktop_driver.WaylandDesktopDriver', return_value=driver))
                    async def reload_baseline(tab, _):
                        return await tab.reload(), None
                    cleanup.enter_context(patch.object(flow_page.FlowPage, '_reload_baseline', reload_baseline))
                    cleanup.enter_context(patch.object(flow_page.FlowPage, 'ready', AsyncMock(
                        side_effect=lambda: actions.append('ready'))))
                    if outcome == 'ready':
                        flow = await flow_page.FlowPage.open_foreground(session, project, 'fixture', object())
                        self.assertIs(flow.page, page)
                        self.assertEqual(actions, ['check editor', 'reload', 'bring to front', 'activate',
                                                   'bring to front', 'check editor', 'ready'])
                    else:
                        expected = {'draft': 'existing_flow_draft', 'timeout': 'project_page_not_ready',
                                    'redirect': 'task_window_project_unconfirmed',
                                    'http_error': 'project_page_not_ready'}
                        error = TimeoutError if outcome == 'timeout' else flow_page.FlowError
                        with self.assertRaisesRegex(error, expected[outcome]):
                            await flow_page.FlowPage.open_foreground(session, project, 'fixture', object())
                        page.bring_to_front.assert_not_awaited()
                        driver.activate_and_confirm.assert_not_awaited()
                        if outcome == 'draft':
                            page.reload.assert_not_awaited()

    async def test_upload_dialog_keeps_review_evidence_and_switches_only_before_submit(self):
        with flow_modules() as runtime, console_directory() as directory:
            from studiowright.flow.page import FLOW_ROOT, ReferenceUploadBlocked
            from studiowright.studio import Studio

            for stage in ('preparing', 'submitting'):
                with self.subTest(stage=stage), patch('task_coordinator.Coordinator', return_value=SimpleNamespace(events=lambda _: [])):
                    project, backup_project = str(uuid.uuid4()), str(uuid.uuid4())
                    source = {'id': 'source-job', 'profile': 'primary', 'project_id': project,
                              'kind': 'video', 'params': '{"count":1,"origin_console_task":"fixture"}',
                              'result': json.dumps({'stage': stage, 'media_ids': []})}
                    studio = Studio.__new__(Studio)

                    def update_job(_, *, result, **outcome):
                        source.update(outcome, result=json.dumps(result))

                    studio.store = SimpleNamespace(job=lambda _: source, update_job=update_job)
                    shot = Path(directory) / 'source-job.png'
                    studio._capture_failure_page = AsyncMock(return_value=shot)

                    async def fail_upload(*args, **kwargs):
                        error = ReferenceUploadBlocked('reference upload was stopped')
                        await studio._fail('source-job', error, FLOW_ROOT)
                        raise error

                    adapter = SimpleNamespace(discover=lambda: ['primary', 'backup'], source_jobs=lambda _: [],
                                              source_jobs_for_task=lambda *_: [source], run=fail_upload)
                    console = runtime.Console(Path(directory) / stage, adapter, test=True)
                    for profile, project_id in (('primary', project), ('backup', backup_project)):
                        console.store.update_account(profile, profile + '@example.test', 'verified')
                        console.store.project(profile, project_id, 'FLOW+' + profile)
                        console.insights.record(profile, 100)
                    initial = console.store.create_task('primary', project, 'video', {'count': 1}, str(uuid.uuid4()))
                    await console.execute(console.store.claim(set()))
                    retry = console.store.retry_detail(initial['id'])
                    self.assertIn(shot.name, retry['attempts'][0]['error'])
                    if stage == 'preparing':
                        self.assertEqual(retry['state'], 'pending_switch')
                        accounts = [{'profile': name, 'state': 'verified', 'generation_state': 'not_cooling_down',
                                     'risk_paused': False} for name in ('primary', 'backup')]
                        with patch.object(runtime, 'account_status', return_value=accounts):
                            console.schedule_pending_switches()
                        switched = console.store.retry_detail(initial['id'])
                        self.assertEqual([(a['profile'], a['status']) for a in switched['attempts']],
                                         [('primary', 'failed'), ('backup', 'queued')])
                    else:
                        self.assertEqual(retry['state'], 'needs_review')
                        self.assertIsNone(console.store.claim(set()))

    async def test_prompt_prefix_timeout_switches_only_before_submission(self):
        with flow_modules() as runtime, console_directory() as directory:
            from foreground_input import InputNotSubmitted

            for stage in ('preparing', 'submitting'):
                with self.subTest(stage=stage), patch('task_coordinator.Coordinator',
                                                       return_value=SimpleNamespace(events=lambda _: [])):
                    project, backup_project = str(uuid.uuid4()), str(uuid.uuid4())
                    source = {'id': 'source-job', 'profile': 'primary', 'project_id': project,
                              'kind': 'image', 'status': 'failed',
                              'error': 'InputNotSubmitted: prompt_prefix_timeout',
                              'result': json.dumps({'stage': stage, 'media_ids': [],
                                                    'retry_evidence': 'not_safe_to_repeat'})}
                    adapter = SimpleNamespace(discover=lambda: ['primary', 'backup'], source_jobs=lambda _: [],
                                              source_jobs_for_task=lambda *_: [source],
                                              run=AsyncMock(side_effect=InputNotSubmitted('prompt_prefix_timeout')))
                    console = runtime.Console(Path(directory) / stage, adapter, test=True)
                    for profile, project_id in (('primary', project), ('backup', backup_project)):
                        console.store.update_account(profile, profile + '@example.test', 'verified')
                        console.store.project(profile, project_id, 'FLOW+' + profile)
                        console.insights.record(profile, 100)
                    task = console.store.create_task('primary', project, 'image', {'count': 1}, str(uuid.uuid4()))
                    await console.execute(console.store.claim(set()))
                    accounts = [{'profile': profile, 'state': 'verified', 'generation_state': 'not_cooling_down',
                                 'risk_paused': False} for profile in ('primary', 'backup')]
                    with patch.object(runtime, 'account_status', return_value=accounts):
                        console.schedule_pending_switches()
                    retry = console.store.retry_detail(task['id'])
                    attempts = [(a['profile'], a['status']) for a in retry['attempts']]
                    if stage == 'preparing':
                        self.assertEqual(retry['root_id'], task['id'])
                        self.assertEqual(attempts, [('primary', 'failed'), ('backup', 'queued')])
                    else:
                        self.assertEqual(retry['state'], 'needs_review')
                        self.assertEqual(attempts, [('primary', 'failed')])

    async def test_missing_account_model_switches_three_times_under_the_original_task(self):
        with flow_modules() as runtime, console_directory() as directory:
            from studiowright.flow.page import FlowModelUnavailable

            model = 'nano-banana-2.1'
            message = "the model 'Nano Banana 2.1' is not offered on this account"
            profiles = ('primary', 'backup-a', 'backup-b', 'backup-c')
            projects = {profile: str(uuid.uuid4()) for profile in profiles}
            source = {}
            adapter = SimpleNamespace(discover=lambda: profiles, source_jobs=lambda _: [],
                                      source_jobs_for_task=lambda *_: [source],
                                      models={'image':[{'id': model, 'label':'Nano Banana 2.1'}]},
                                      run=AsyncMock(side_effect=FlowModelUnavailable(message)))
            console = runtime.Console(Path(directory), adapter, test=True)
            for profile, project in projects.items():
                console.store.update_account(profile, profile + '@example.test', 'verified')
                console.store.project(profile, project, 'FLOW+' + profile)
                console.insights.record(profile, 100)
            task = console.store.create_task('primary', projects['primary'], 'image',
                                             {'count': 1, 'model': model}, str(uuid.uuid4()))
            accounts = [{'profile': p, 'state': 'verified', 'generation_state': 'not_cooling_down',
                         'risk_paused': False} for p in profiles]
            with patch.object(runtime, 'account_status', return_value=accounts), \
                 patch('task_coordinator.Coordinator', return_value=SimpleNamespace(events=lambda _: [])):
                for expected in profiles:
                    attempt = console.store.claim(set())
                    self.assertEqual((attempt['id'],attempt['profile'],attempt['params']['model']),
                                     (task['id'],expected,model))
                    source.update(id='source-job',profile=expected,project_id=projects[expected],kind='image',
                                  status='failed',error=f'FlowModelUnavailable: {message}',
                                  result=json.dumps({'stage':'preparing','media_ids':[],'files':[]}))
                    await console.execute(attempt)
                    console.schedule_pending_switches()
            retry = console.store.retry_detail(task['id'])
            self.assertEqual(retry['state'], 'exhausted')
            self.assertEqual([a['profile'] for a in retry['attempts']], list(profiles))
            self.assertEqual(console.public_task(console.store.task(task['id']))['status'], 'failed')
            self.assertIsNone(console.store.claim(set()))

    async def test_old_missing_model_receipt_can_resume_once_and_requires_no_submit_checkpoint(self):
        with flow_modules() as runtime, console_directory() as directory:
            project = str(uuid.uuid4())
            source = {'profile':'primary','project_id':project,'kind':'image','status':'failed',
                      'error':"FlowError: the model 'Nano Banana 2.1' is not offered on this account (screenshot: incident.png)"}
            adapter = SimpleNamespace(discover=lambda: ['primary'],
                                      models={'image':[{'id':'nano-banana-2.1','label':'Nano Banana 2.1'}]},
                                      source_jobs_for_task=lambda *_: [source])
            console = runtime.Console(Path(directory), adapter, test=True)
            task = console.store.create_task('primary',project,'image',{'count':1,'model':'nano-banana-2.1'},str(uuid.uuid4()))
            console.store.claim(set())
            console.store.finish(task['id'],error='legacy model error')
            for proof in ({'stage':'submitting'},{'stage':'preparing','submit_checkpoint_at':1},
                          {'stage':'preparing','media_ids':['possible output']}):
                source['result'] = json.dumps(proof)
                self.assertFalse(console.resume_unsubmitted_model_selection(task['id']))
            source['result'] = json.dumps({'stage':'preparing','media_ids':[]})
            self.assertTrue(console.resume_unsubmitted_model_selection(task['id']))
            self.assertFalse(console.resume_unsubmitted_model_selection(task['id']))
            self.assertEqual(console.store.retry_detail(task['id'])['state'], 'pending_switch')

    async def test_submitted_videos_give_slot_to_other_accounts_only(self):
        class ControlledAdapter:
            def __init__(self):
                self.gates = {}

            def discover(self):
                return [f'account-{i}' for i in range(6)]

            def source_jobs(self, profile):
                return []

            async def run(self, task, account, *, on_video_submitted=None):
                started, accept, tracked, finish = self.gates[task['id']]
                started.set()
                await accept.wait()
                on_video_submitted()
                tracked.set()
                await finish.wait()
                return {'stage': 'delivered', 'files': ['fixture.mp4']}

        with flow_modules() as runtime, console_directory() as directory, ExitStack() as cleanup, \
                patch('task_coordinator.Coordinator', return_value=SimpleNamespace(events=lambda _: [])):
            open_database = runtime.Store.connect

            def connect(store):
                database = open_database(store)
                cleanup.callback(database.close)
                return database

            cleanup.enter_context(patch.object(runtime.Store, 'connect', connect))
            adapter = ControlledAdapter()
            console = runtime.Console(Path(directory), adapter, test=True)
            console.dispatch_limit.set_limit(1)
            status_reader = load_file('workbench_pipeline_dispatch', SNAPSHOT / 'workbench/dispatch_limit.py')
            reader = status_reader.DispatchLimit(console.dispatch_limit.root)

            def enqueue(profile):
                task = console.store.create_task(profile, str(uuid.uuid4()), 'video', {'count': 1}, str(uuid.uuid4()))
                ident = task['id']
                adapter.gates[ident] = [asyncio.Event() for _ in range(4)]
                return ident

            first = enqueue('account-0')
            same_account = enqueue('account-0')
            other_accounts = [enqueue(f'account-{i}') for i in range(1, 6)]
            scheduler = asyncio.create_task(console.scheduler())
            try:
                started, accept, tracked, finish = adapter.gates[first]
                await asyncio.wait_for(started.wait(), 4)
                self.assertEqual(reader.status()['occupied_slots'], 1)
                self.assertEqual(console.store.task(other_accounts[0])['status'], 'queued')
                accept.set()
                await asyncio.wait_for(tracked.wait(), 4)

                for ident in other_accounts:
                    next_started, next_accept, next_tracked, _ = adapter.gates[ident]
                    await asyncio.wait_for(next_started.wait(), 4)
                    next_accept.set()
                    await asyncio.wait_for(next_tracked.wait(), 4)

                state = reader.status()
                self.assertEqual((state['active'], state['occupied_slots'], state['background_videos']), (6, 0, 6))
                self.assertEqual(console.store.task(first)['status'], 'running')
                self.assertEqual(console.store.task(same_account)['status'], 'queued')
                finish.set()
                await asyncio.wait_for(adapter.gates[same_account][0].wait(), 4)
                self.assertEqual(console.store.task(first)['status'], 'succeeded')
            finally:
                scheduler.cancel()
                with suppress(asyncio.CancelledError):
                    await scheduler
                for task in console.running:
                    task.cancel()
                await asyncio.gather(*console.running, return_exceptions=True)
            self.assertEqual(reader.status()['active'], 0)

    async def test_handoff_requires_exact_accepted_reply_and_finishes_without_editor_address(self):
        with flow_modules():
            from studiowright.flow import page as flow_page

            project, media, workflow = (str(uuid.uuid4()) for _ in range(3))
            accepted = Mock()

            def record(status):
                return [media, project, workflow, None, None, [None] * 8 + [[status]], None, []]

            class Watch:
                def __init__(self):
                    self.bodies = []

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_):
                    pass

                def mark_submit(self):
                    pass

                def verified_submit(self, index, rpc):
                    return index == 2 and rpc == 'YhhmEf'

                async def wait(self, _):
                    if len(self.bodies) < 3:
                        accepted.assert_not_called()
                    else:
                        accepted.assert_called_once_with([media])
                    self.bodies.append([
                        ('jwpduf', 200, record(flow_page.replies.STATUS_RUNNING)),
                        ('YhhmEf', 200, record(flow_page.replies.STATUS_RUNNING)),
                        ('YhhmEf', 200, record(flow_page.replies.STATUS_QUEUED)),
                        ('jwpduf', 200, record(flow_page.replies.STATUS_DONE)),
                    ][len(self.bodies)])

            page = flow_page.FlowPage(SimpleNamespace(url='https://flow.google.com/project/' + project), project, None)

            page.grid_media_ids = AsyncMock(return_value=set())

            async def submit(_prompt, before_click):
                before_click()

            with patch.object(page, '_type_and_submit', AsyncMock(side_effect=submit)), \
                    patch.object(flow_page, 'ReplyWatch', return_value=Watch()), \
                    patch.object(flow_page.be, 'parse_reply', side_effect=lambda data, _: data):
                clips = await page.generate_video('fixture', on_accepted=accepted)

            self.assertEqual([(clip.media_id, clip.url) for clip in clips], [(media, None)])

    async def test_flow_rejection_records_http_and_service_codes_in_the_task(self):
        with flow_modules() as runtime, console_directory() as directory:
            from studiowright.flow import page as flow_page
            from studiowright.studio import Studio

            cases = (
                ('image', flow_page.IMAGE_RPC, 200, 7, 'PUBLIC_ERROR_UNUSUAL_ACTIVITY'),
                ('video', flow_page.VIDEO_SUBMIT_RPCS[0], 429, 8, 'PUBLIC_ERROR_UNUSUAL_ACTIVITY_TOO_MUCH_TRAFFIC'),
            )
            for kind, rpc, status, code, reason in cases:
                with self.subTest(kind=kind):
                    project = str(uuid.uuid4())
                    flow = flow_page.FlowPage(SimpleNamespace(url=flow_page.FLOW_ROOT + 'project/' + project),
                                              project, None)
                    flow.grid_media_ids = AsyncMock(return_value=set())

                    async def submit(_prompt, checkpoint):
                        checkpoint()

                    flow._type_and_submit = submit
                    watch = AsyncMock(verified_submit=Mock(return_value=True), mark_submit=Mock())
                    watch.__aenter__.return_value = watch
                    body = json.dumps([['wrb.fr', rpc, None, None, None, [code, [reason, 'OTHER_DETAIL']]]])
                    watch.bodies = [(rpc, status, body)]
                    source = {'id': 'source-job', 'profile': 'fixture', 'project_id': project, 'kind': kind,
                              'params': '{"count":1}', 'result': '{"stage":"preparing"}'}
                    studio = Studio.__new__(Studio)
                    studio.governor = Mock()
                    studio._capture_failure_page = AsyncMock(return_value=None)

                    def update_job(_, *, result, **outcome):
                        source.update(outcome, result=json.dumps(result))

                    studio.store = SimpleNamespace(job=lambda _: source, update_job=update_job)

                    async def run(*_):
                        generate = flow.generate_images if kind == 'image' else flow.generate_video
                        try:
                            await generate('fixture', on_submit=lambda: studio._progress('source-job', 'submitting', []))
                        except flow_page.UnusualActivity as exc:
                            await studio._fail('source-job', exc, flow_page.FLOW_ROOT)
                            raise

                    adapter = SimpleNamespace(discover=lambda: ['fixture'], source_jobs=lambda _: [],
                                              source_jobs_for_task=lambda *_: [source], run=run)
                    console = runtime.Console(Path(directory) / kind, adapter, test=True)
                    console.store.update_account('fixture', 'fixture@example.test', 'verified')
                    console.store.project('fixture', project, 'FLOW+fixture')
                    task = console.store.create_task('fixture', project, kind, {'count': 1},
                                                     str(uuid.uuid4()), auto_retry=kind == 'image')
                    with patch.object(flow_page, 'ReplyWatch', return_value=watch), \
                            patch('task_coordinator.Coordinator', return_value=SimpleNamespace(events=lambda _: [])):
                        await console.execute(console.store.claim(set()))
                    completed = console.store.task(task['id'])
                    self.assertEqual(completed['status'], 'failed')
                    self.assertEqual(console.store.retry_detail(task['id'])['state'], 'manual_failed')
                    self.assertIsNone(console.store.claim(set()))
                    receipt, = completed['result']['source_jobs']
                    rejection = receipt['provider_rejection']
                    self.assertEqual(rejection, {'http_status': status, 'flow_code': code, 'reason': reason,
                                                 'observed_at': rejection['observed_at']})
                    self.assertLessEqual(receipt['submit_checkpoint_at'], rejection['observed_at'])
                    studio.governor.report_unusual_activity.assert_called_once_with(
                        error_code=7 if kind == 'image' else None)

    async def test_project_grid_does_not_choose_a_different_videos_poster(self):
        with flow_modules():
            from studiowright.flow import page as flow_page

            project, other_project, media, other_media, workflow = (str(uuid.uuid4()) for _ in range(5))
            poster = 'https://lh3.googleusercontent.com/asb/example-ID'

            def record(ident, owner, address):
                return [ident, owner, workflow, None, None, [None] * 5 + [address], None, []]

            page = flow_page.FlowPage(SimpleNamespace(url=flow_page.FLOW_ROOT + 'project/' + project,
                                                      reload=AsyncMock()), project, None)
            watch = AsyncMock()
            watch.__aenter__.return_value = watch
            data = [record(media, project, poster), record(other_media, other_project, poster)]
            watch.bodies = [(flow_page.LIST_RPC, 200, data)]
            with patch.object(flow_page, 'ReplyWatch', return_value=watch), \
                    patch.object(flow_page.be, 'parse_reply', side_effect=lambda body, _: body):
                self.assertEqual(await page.project_video_posters({media}), {media: '/asb/example-ID'})
                data.append(record(other_media, project, poster))
                self.assertEqual(await page.project_video_posters({media}), {})

    async def test_original_video_address_fallback_does_not_take_foreground(self):
        with flow_modules(), tempfile.TemporaryDirectory() as directory:
            from studiowright.studio import Studio

            project, media, workflow = (str(uuid.uuid4()) for _ in range(3))
            video_url = 'https://flow-content.google/video/' + media
            video = b'\x00\x00\x00\x18ftypmp42'
            page = SimpleNamespace(goto=AsyncMock())

            async def save(_url, target):
                target.write_bytes(video)

            flow = SimpleNamespace(
                project_id=project, url='https://flow.google.com/project/' + project, page=page,
                project_video_posters=AsyncMock(return_value={}),
                edit_view_urls=AsyncMock(return_value={'video': video_url}),
                download=AsyncMock(side_effect=save),
                foreground_interaction=Mock(side_effect=AssertionError('original video download took foreground')),
            )
            studio = Studio.__new__(Studio)
            studio.store = SimpleNamespace(add_asset=Mock())
            paths = await studio._download_all(flow, [(media, None, workflow)], Path(directory), 'clip', '.mp4')
            self.assertEqual(Path(paths[0]).read_bytes(), video)
            flow.edit_view_urls.assert_awaited_once_with(media, workflow_id=workflow)
            page.goto.assert_awaited_once_with(flow.url, wait_until='domcontentloaded')
