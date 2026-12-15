import io
import json
import tempfile
import unittest
import threading
import time
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import profile_preview_pack as pack
import shared_profile_previews as previews


class SharedPreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        out = io.BytesIO(); Image.new('RGB', (1280, 720), 'pink').save(out, format='PNG')
        content, meta = pack.pack(6, 6, {4: ('assets/first.png', 'first', out.getvalue()),
            5: ('assets/second.png', 'second', out.getvalue())}, width=640)
        import hashlib
        digest = hashlib.sha256(content).hexdigest()
        self.content = content
        self.row = {'asset': digest + '.dat', 'sha256': digest, 'bytes': len(content), 'metadata': meta,
            'bundles': {'bundle_scenarioscript_char_6': 'old'},
            'url': 'https://gitee.com/weeww123321/escah/releases/download/profile-previews-v1/' + digest + '.dat'}
        self.index = {'schemaVersion': 1, 'knownCharacters': [6, 7], 'characters': {'6': self.row}}
        self.index_bytes = pack.encode(json.dumps(self.index).encode())
        (self.root / 'shared-data.config.json').write_text(json.dumps({'profilePreviews': True,
            'repository': 'https://gitee.com/weeww123321/escah', 'branch': 'master', 'directory': 'character-profiles/public-data'}))

    def test_manual_refresh_downloads_only_dat_and_reuses_good_files(self):
        calls = []
        def opener(request, **kw):
            self.assertFalse(request.has_header('Authorization'))
            calls.append(request.full_url)
            return io.BytesIO(self.index_bytes if request.full_url.endswith('/preview-index.dat') else self.content)
        result = previews.refresh(self.root, opener=opener)
        self.assertEqual(result['completed'], 1)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(url.endswith('.dat') for url in calls))
        self.assertFalse((self.root / 'characters').exists())
        self.assertFalse((self.root / 'data/story_installed.json').exists())
        row = previews.metadata(self.root)['6']
        self.assertEqual(set(row['chapterPreviews']), {'4', '5'})
        with Image.open(self.root / row['chapterPreviews']['4']) as image:
            self.assertEqual(image.size, (640, 360))
            self.assertEqual(image.format, 'PNG')
        previews.refresh(self.root, opener=opener)
        self.assertEqual(len(calls), 3, 'Cached preview must not be fetched again')

    def test_corrupt_download_keeps_previous_cache(self):
        previews.install(self.root, self.content, self.row)
        before = (self.root / previews.RECEIPT).read_bytes()
        bad = dict(self.row); bad['sha256'] = 'a' * 64; bad['asset'] = bad['sha256'] + '.dat'; bad['url'] = self.row['url'].rsplit('/', 1)[0] + '/' + bad['asset']
        index = pack.encode(json.dumps({**self.index, 'characters': {'6': bad}}).encode())
        result = previews.refresh(self.root, opener=lambda req, **kw: io.BytesIO(index if req.full_url.endswith('/preview-index.dat') else self.content))
        self.assertEqual(result['failed'], 1)
        self.assertEqual((self.root / previews.RECEIPT).read_bytes(), before)

    def test_index_cannot_send_downloads_to_another_host(self):
        bad = json.loads(json.dumps(self.index)); bad['characters']['6']['url'] = 'https://example.com/' + self.row['asset']
        with self.assertRaises(ValueError):
            previews.read_index(pack.encode(json.dumps(bad).encode()))

    def test_legacy_displayed_previews_are_adopted_without_download(self):
        folder = self.root / 'images/previews'; folder.mkdir(parents=True)
        for chapter in (4, 5):
            Image.new('RGB', (400, 225), 'pink').save(folder / f'preview_6_{chapter}.png')
        calls = []
        def opener(request, **kwargs):
            calls.append(request.full_url)
            self.assertTrue(request.full_url.endswith('/preview-index.dat'), 'Existing displayed preview was downloaded again')
            return io.BytesIO(self.index_bytes)
        result = previews.refresh(self.root, opener=opener)
        self.assertEqual(result['completed'], 0)
        self.assertEqual(result['adopted'], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(previews.metadata(self.root)['6']['chapterPreviews']['4'], 'images/previews/preview_6_4.png')
        previews.refresh(self.root, opener=opener)
        self.assertEqual(len(calls), 2)

    def test_local_original_cg_can_create_preview_without_remote_image_download(self):
        folder = self.root / 'images/events'; folder.mkdir(parents=True)
        for name in ('first', 'second'):
            Image.new('RGB', (1280, 720), 'pink').save(folder / f'{name}.png')
        calls = []
        def opener(request, **kwargs):
            calls.append(request.full_url)
            self.assertTrue(request.full_url.endswith('/preview-index.dat'))
            return io.BytesIO(self.index_bytes)
        result = previews.refresh(self.root, opener=opener)
        self.assertEqual(result['adopted'], 1)
        self.assertEqual(len(calls), 1)
        with Image.open(self.root / previews.metadata(self.root)['6']['chapterPreviews']['4']) as image:
            self.assertEqual(image.size, (640, 360))

    def test_parallel_downloads_keep_all_receipts_and_retry_transient_failure(self):
        import hashlib
        rows, contents = {}, {}
        for cid in range(10, 16):
            b = io.BytesIO(); Image.new('RGB', (64, 36), (cid * 10, 100, 120)).save(b, format='PNG')
            content, meta = pack.pack(cid, 6, {4: (f'assets/{cid}/first.png', 'first', b.getvalue()),
                5: (f'assets/{cid}/second.png', 'second', b.getvalue())}, width=640)
            digest = hashlib.sha256(content).hexdigest()
            url = self.row['url'].rsplit('/', 1)[0] + '/' + digest + '.dat'
            rows[str(cid)] = {'asset': digest + '.dat', 'bytes': len(content), 'sha256': digest, 'metadata': meta, 'url': url}
            contents[url] = content
        index = pack.encode(json.dumps({'schemaVersion': 1, 'knownCharacters': list(range(10, 16)), 'characters': rows}).encode())
        lock = threading.Lock(); active = peak = 0; attempts = {}; phases = []
        def opener(request, **kwargs):
            nonlocal active, peak
            if request.full_url.endswith('/preview-index.dat'):
                return io.BytesIO(index)
            with lock:
                attempts[request.full_url] = attempts.get(request.full_url, 0) + 1
                if request.full_url == rows['10']['url'] and attempts[request.full_url] == 1:
                    raise OSError('transient network failure')
                active += 1; peak = max(peak, active)
            time.sleep(.03)
            with lock:active -= 1
            return io.BytesIO(contents[request.full_url])
        result = previews.refresh(self.root, opener=opener, workers=3, notify=phases.append)
        self.assertEqual(result['completed'], 6); self.assertEqual(result['failed'], 0)
        self.assertGreater(peak, 1)
        self.assertEqual(len(previews.metadata(self.root)), 6)
        self.assertEqual(attempts[rows['10']['url']], 2)
        download_phases = [p for p in phases if p['phase'] == 'preview-downloading']
        self.assertEqual([p['progressDone'] for p in download_phases], list(range(7)))
        self.assertEqual(download_phases[-1]['progressTotal'], 6)

    def test_cloud_incremental_skips_old_roles_without_preview(self):
        d = self.root / 'public-data'; d.mkdir(); (d / previews.INDEX).write_bytes(self.index_bytes)
        records = {'bundle_scenarioscript_char_6': {'hash': 'old'}, 'bundle_scenarioscript_char_7': {'hash': 'old'}}
        with patch('fill_stories.BundleStore') as store:
            result = previews.cloud(self.root, records, 'private')
        self.assertEqual(result['newCharacters'], 0)
        store.assert_not_called()

    def test_portraits_only_backfill_and_manual_refresh_are_independent(self):
        from types import SimpleNamespace
        d = self.root / 'public-data'; d.mkdir()
        index = d / previews.INDEX
        index.write_bytes(self.index_bytes)
        sources = pack.portrait_sources(6)
        records = {name: {'hash': 'v1'} for name, _ in sources.values()}
        records['bundle_scenarioscript_char_6'] = {'hash': 'old'}
        def load(name):
            key, path = next((key, p) for key, (bundle, p) in sources.items() if bundle == name)
            image = Image.new('RGBA', (1280, 720) if key == 'portrait' else (93, 54))
            image.paste('pink', (20, 5, 60, 44))
            ptr = SimpleNamespace(type=SimpleNamespace(name='Texture2D'), read=lambda: SimpleNamespace(image=image))
            return SimpleNamespace(container={path: ptr})
        assets = {}
        def upload(client, rid, path):
            url = self.row['url'].rsplit('/', 1)[0] + '/' + path.name
            assets[url] = path.read_bytes()
            return {'browser_download_url': url}
        with patch('image_updater.ImageUpdater.ensure_bundle', side_effect=lambda name, rec: name) as fetch, \
                patch('UnityPy.load', side_effect=load), patch('profile_preview_pack.build', side_effect=AssertionError('CG')), \
                patch('profile_preview_gitee.Releases.release', return_value={'id': 1}), \
                patch('profile_preview_gitee.Releases.assets', return_value=[]), patch('profile_preview_gitee.Releases.upload', upload):
            report = previews.cloud(self.root, records, 'test', backfill=True, portraits_only=True)
            self.assertEqual(report['pending'], [])
            self.assertEqual(report['portraitsCompleted'], 1)
            self.assertEqual({call.args[0] for call in fetch.call_args_list}, {n for n, _ in sources.values()})
            self.assertEqual(previews.read_index(index.read_bytes())['characters'], self.index['characters'])
            previews.cloud(self.root, records, 'test', backfill=True)
            self.assertEqual(fetch.call_count, 2)
            records[sources['mini'][0]]['hash'] = 'v2'
            previews.cloud(self.root, records, 'test')
            self.assertEqual(fetch.call_count, 4)
        previews.install(self.root, self.content, self.row)
        calls = []
        def opener(request, **kwargs):
            if request.full_url.endswith('/preview-index.dat'):
                return io.BytesIO(index.read_bytes())
            calls.append(request.full_url)
            return io.BytesIO(assets[request.full_url])
        self.assertEqual(previews.refresh(self.root, opener=opener)['completed'], 1)
        row = previews.metadata(self.root)['6']
        self.assertEqual(set(row['chapterPreviews']), {'4', '5'})
        for key, size in [('portrait', (1280, 720)), ('mini', (93, 54))]:
            with Image.open(self.root / row[key]) as image:
                self.assertEqual(image.size, size)
                self.assertEqual(image.getchannel('A').getextrema(), (0, 255))
        self.assertFalse((self.root / 'images/stands').exists())
        self.assertFalse((self.root / 'characters').exists())
        previews.refresh(self.root, opener=opener)
        self.assertEqual(len(calls), 1)
        (self.root / row['mini']).unlink()
        self.assertNotIn('portrait', previews.metadata(self.root)['6'])
        self.assertEqual(previews.refresh(self.root, opener=opener)['completed'], 1)
        self.assertEqual(len(calls), 2)

    def test_cloud_new_role_selection_and_missing_baseline_guard(self):
        records = {'bundle_scenarioscript_char_6': {'hash': 'old'}, 'bundle_scenarioscript_char_7': {'hash': 'old'},
            'bundle_scenarioscript_char_8': {'hash': 'new'}}
        with self.assertRaises(RuntimeError), patch('fill_stories.BundleStore') as store:
            previews.cloud(self.root, records, 'private')
        store.assert_not_called()
        d = self.root / 'public-data'; d.mkdir(); (d / previews.INDEX).write_bytes(self.index_bytes)
        def build(*args, **kw):
            self.assertEqual(kw['ids'], {8})
            with self.assertRaises(ValueError):kw['fetch_missing']('bundle_voice_adv_char_8_1', {})
            return {'pending': [], 'completed': [8]}
        with patch('fill_stories.BundleStore'), patch('profile_preview_pack.build', side_effect=build), patch('profile_preview_gitee.publish', return_value={'uploaded': 1}):
            result = previews.cloud(self.root, records, 'private')
        self.assertEqual(result['newCharacters'], 1)


if __name__ == '__main__':
    unittest.main()
