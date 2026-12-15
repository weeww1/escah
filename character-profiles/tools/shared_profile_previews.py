"""Manual small-preview updates and incremental owner/cloud generation."""
import hashlib
import io
import json
import re
import tempfile
import urllib.parse
import urllib.request
import urllib.error
import time
import concurrent.futures
import shutil
from pathlib import Path

import image_updater as images
import shared_profile_data as shared
import profile_preview_pack as pack
import update_manifest as um

INDEX = 'preview-index.dat'
RECEIPT = 'data/profile-previews.json'


def read_index(data):
    doc = json.loads(pack.decode(data))
    if doc.get('schemaVersion') != 1 or not isinstance(doc.get('characters'), dict) or len(doc['characters']) > 10000:
        raise ValueError('角色预览清单格式错误')
    known = doc.get('knownCharacters', [])
    if not isinstance(known, list) or len(known) > 10000 or any(type(v) is not int or not 0 < v < 1000000 for v in known):
        raise ValueError('角色预览基线无效')
    portraits = doc.get('portraits', {})
    if not isinstance(portraits, dict) or len(portraits) > 10000:
        raise ValueError('立绘预览清单格式错误')
    entries = ((key, cid, row) for key in ('characters', 'portraits') for cid, row in doc.get(key, {}).items())
    for section, cid, row in entries:
        if not cid.isdecimal() or not 0 < int(cid) < 1000000 or not isinstance(row, dict):
            raise ValueError('角色预览编号无效')
        digest = row.get('sha256', '')
        if not re.fullmatch(r'[a-f0-9]{64}', digest) or row.get('asset') != digest + '.dat' or type(row.get('bytes')) is not int or not 0 < row['bytes'] < pack.MAX_BYTES:
            raise ValueError('角色预览文件记录无效')
        if row.get('metadata', {}).get('id') != int(cid):
            raise ValueError('角色预览元数据编号不匹配')
        if (row['metadata'].get('kind') == 'portrait') != (section == 'portraits'):
            raise ValueError('角色预览类型不匹配')
        if row.get('url'):
            url = urllib.parse.urlsplit(row['url'])
            if url.scheme != 'https' or url.hostname != 'gitee.com' or not url.path.startswith('/weeww123321/escah/') or not url.path.endswith('/' + row['asset']) or url.query or url.fragment or url.username or url.password:
                raise ValueError('角色预览下载地址无效')
    return doc


def valid(root, row):
    try:
        if not row.get('files'):
            return False
        if 'portrait' in row:
            if set(row['files']) != {row['portrait'], row['mini']}:
                return False
        elif len(row.get('chapterPreviews', {})) != 2:
            return False
        for name, value in row['files'].items():
            path = images.local_path(root, name)
            if path.stat().st_size != value['bytes'] or hashlib.sha256(path.read_bytes()).hexdigest() != value['sha256']:
                return False
        return True
    except (ValueError, TypeError, KeyError, OSError):
        return False


def metadata(root, ids=None):
    state = images.read_json(root / RECEIPT)
    result = {}
    for section in ('characters', 'portraits'):
        for cid, row in state.get(section, {}).items():
            if (ids is None or cid in ids) and valid(root, row):
                if section == 'portraits':
                    result.setdefault(cid, {}).update(portrait=row['portrait'], mini=row['mini'])
                else:
                    result[cid] = dict(row)
    return result


def _prepare_install(root, data, expected=None):
    from PIL import Image
    if expected and hashlib.sha256(data).hexdigest() != expected['sha256']:
        raise ValueError('角色预览与清单不匹配')
    meta, files = pack.unpack(data)
    portrait = meta.get('kind') == 'portrait'
    if expected and meta != expected['metadata']:
        raise ValueError('角色预览与清单不匹配')
    staged, previews, saved = [], {}, {}
    try:
        for chapter, row in meta['previews'].items():
            content = files[row.get('file', row['source'])]
            with Image.open(io.BytesIO(content)) as image:
                png = io.BytesIO(); image.save(png, format='PNG'); value = png.getvalue()
            # Keep the official path and a distinct suffix so filename-based
            # installation scans never mistake a preview for the full asset.
            relative = ('images/previews/official/' + row['source'] +
                        ('.preview.png' if portrait else ''))
            dest = images.local_path(root, relative)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=dest.name + '.', suffix='.preview-part', delete=False) as out:
                out.write(value)
                temporary = Path(out.name)
            staged.append((temporary, dest))
            previews[chapter] = relative
            saved[relative] = {'bytes': len(value), 'sha256': hashlib.sha256(value).hexdigest()}
        for temporary, dest in staged:
            temporary.replace(dest)
        receipt = dict(previews) if portrait else {'chapters': meta['chapters'], 'chapterPreviews': previews}
        receipt.update(files=saved, sha256=hashlib.sha256(data).hexdigest())
        return meta['id'], receipt
    finally:
        for temporary, dest in staged:
            temporary.unlink(missing_ok=True)


def _save_receipts(root, state):
    um.atomic_write_text(root / RECEIPT, json.dumps(state, ensure_ascii=False, separators=(',', ':')))


def install(root, data, expected=None):
    cid, receipt = _prepare_install(root, data, expected)
    state = images.read_json(root / RECEIPT)
    state.setdefault('portraits' if 'portrait' in receipt else 'characters', {})[str(cid)] = receipt
    _save_receipts(root, state)
    return cid


def _existing_previews(root, cid, expected, image_receipts, story_receipts):
    """Adopt old displayed thumbnails, or generate from an already local CG."""
    from PIL import Image
    for name, version in expected.get('bundles', {}).items():
        if not name.startswith('bundle_eventimage_'):
            continue
        known = image_receipts.get(name, {}).get('hash') or story_receipts.get(cid, {}).get('bundles', {}).get(name)
        if known and known != version:
            return None
    previews, files = {}, {}
    manifest = images.read_json(root / 'characters' / cid / 'manifest.json').get('images', {})
    manifest = {str(k).lower(): v for k, v in manifest.items()}
    for chapter, picture in expected['metadata']['previews'].items():
        legacy = f'images/previews/preview_{cid}_{chapter}.png'
        original = manifest.get(picture['ref'].lower()) or 'images/events/' + Path(picture['source']).name
        chosen = None
        for relative in (legacy, original):
            try:
                path = images.local_path(root, relative)
                with Image.open(path) as image:
                    image.load()
                    if image.width < 16 or image.height < 16 or pack.is_black(image):
                        continue
                    if relative == legacy:
                        chosen = relative
                    else:
                        image.thumbnail((640, 640), Image.Resampling.LANCZOS)
                        dest_relative = 'images/previews/official/' + picture['source']
                        dest = images.local_path(root, dest_relative); dest.parent.mkdir(parents=True, exist_ok=True)
                        with tempfile.NamedTemporaryFile(dir=dest.parent, suffix='.preview-part', delete=False) as out:
                            temporary = Path(out.name)
                        try:
                            image.save(temporary, format='PNG'); temporary.replace(dest)
                        finally:
                            temporary.unlink(missing_ok=True)
                        chosen = dest_relative
                if chosen:
                    break
            except (OSError, ValueError, TypeError):
                continue
        if not chosen:
            return None
        path = images.local_path(root, chosen)
        previews[chapter] = chosen
        files[chosen] = {'bytes': path.stat().st_size, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    return {'chapters': expected['metadata']['chapters'], 'chapterPreviews': previews,
        'files': files, 'sha256': expected['sha256'], 'origin': 'existing-local-preview'}


def refresh(root=shared.ROOT, notify=lambda value: None, opener=None, workers=6):
    """Only called by the explicit character Update List button. No CG downloads."""
    config = images.read_json(root / 'shared-data.config.json')
    if not config.get('profilePreviews'):
        return {'configured': False, 'completed': 0}
    document = None
    for source in [config, *config.get('fallbacks', [])]:
        transports = [opener or urllib.request.urlopen]
        if source.get('proxy') and opener is None:
            transports.insert(0, urllib.request.build_opener(urllib.request.ProxyHandler({'https': source['proxy']})).open)
        for transport in transports:
            try:
                request = urllib.request.Request(shared.source_url(source, INDEX), headers={'User-Agent': 'escah-profile-previews/1.0', 'Cache-Control': 'no-cache'})
                with transport(request, timeout=20) as response:
                    value = response.read(2 * 1024 * 1024 + 1)
                if len(value) > 2 * 1024 * 1024:
                    raise ValueError('角色预览清单过大')
                document = read_index(value)
                break
            except (OSError, ValueError, TypeError, KeyError):
                pass
        if document is not None:
            break
    if document is None:
        raise RuntimeError('角色预览清单读取失败，保留现有预览')
    state = images.read_json(root / RECEIPT)
    image_receipts = images.read_json(root / 'data/image_installed.json')
    story_receipts = images.read_json(root / 'data/story_installed.json')
    pending, reused, adopted = [], 0, 0
    entries = [(section, cid, row) for section in ('characters', 'portraits')
               for cid, row in document.get(section, {}).items()]
    count = len(entries)
    notify({'phase': 'preview-checking', 'progressDone': 0, 'progressTotal': count})
    for i, (section, cid, row) in enumerate(entries, 1):
        existing = state.setdefault(section, {})
        previous = existing.get(cid, {})
        originals = (root / f'images/stands/stand_{int(cid):05d}.png', root / f'images/panels/character_mini_{int(cid):05d}.png')
        if section == 'portraits' and all(path.is_file() and path.stat().st_size for path in originals):
            reused += 1
        elif previous.get('sha256') == row['sha256'] and valid(root, previous):
            reused += 1
        else:
            local = _existing_previews(root, cid, row, image_receipts, story_receipts) if section == 'characters' and not previous else None
            if local:
                existing[cid] = local; adopted += 1
            elif row.get('url'):
                pending.append((cid, row))
        if i % 20 == 0 or i == count:
            notify({'phase': 'preview-checking', 'progressDone': i, 'progressTotal': count})
    if adopted:
        _save_receipts(root, state)
    failures, done = [], []
    # Downloads are public and never carry the owner's Gitee authorization.
    def fetch_preview(row):
        download = opener or urllib.request.build_opener(urllib.request.ProxyHandler({})).open
        request = urllib.request.Request(row['url'], headers={'User-Agent': 'escah-profile-previews/1.0'})
        for attempt in range(2):
            try:
                with download(request, timeout=20) as response:
                    data = response.read(row['bytes'] + 1)
                if len(data) != row['bytes']:
                    raise OSError('角色预览文件长度错误')
                break
            except OSError as exc:
                if attempt or isinstance(exc, urllib.error.HTTPError) and exc.code not in (408, 429, 500, 502, 503, 504):
                    raise
                time.sleep(.25)
        return _prepare_install(root, data, row)
    if pending:
        notify({'phase': 'preview-downloading', 'progressDone': 0, 'progressTotal': len(pending)})
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as pool:
            futures = {pool.submit(fetch_preview, row): cid for cid, row in pending}
            for i, future in enumerate(concurrent.futures.as_completed(futures), 1):
                cid = futures[future]
                try:
                    saved_cid, receipt = future.result()
                    state['portraits' if 'portrait' in receipt else 'characters'][str(saved_cid)] = receipt
                    _save_receipts(root, state)
                    done.append(saved_cid)
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    failures.append({'id': int(cid), 'error': type(exc).__name__})
                notify({'phase': 'preview-downloading', 'progressDone': i, 'progressTotal': len(pending)})
    return {'configured': True, 'completed': len(done), 'reused': reused + adopted,
        'adopted': adopted, 'changedIds': done, 'failed': len(failures), 'failures': failures}


def portrait_versions(cid, records):
    return {name: records[name]['hash'] for name, _ in pack.portrait_sources(cid).values()}


def build_portraits(scratch, records, ids, output, document):
    updater = images.ImageUpdater(scratch)
    def build_one(cid):
        versions = portrait_versions(cid, records)
        content, meta = pack.portrait_pack(cid, lambda name: updater.ensure_bundle(name, records[name]))
        digest = hashlib.sha256(content).hexdigest()
        asset = digest + '.dat'
        (output / asset).write_bytes(content)
        return {'asset': asset, 'sha256': digest, 'bytes': len(content),
                'bundles': versions, 'metadata': meta}

    rows = document.setdefault('portraits', {})
    failures = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(build_one, cid): cid for cid in sorted(ids)}
        for i, future in enumerate(concurrent.futures.as_completed(futures), 1):
            cid = futures[future]
            try:
                rows[str(cid)] = future.result()
            except Exception as exc:
                failures.append({'id': cid, 'reason': 'portrait: ' + type(exc).__name__})
            if i % 10 == 0 or i == len(ids):
                print(json.dumps({'phase': 'portraits', 'done': i, 'total': len(ids), 'failed': len(failures)}), flush=True)
    return failures


def cloud(project, records, token, backfill=False, limit=0, portraits_only=False):
    """Only new/changed characters; baseline characters without CGs stay pending."""
    index = project / 'public-data' / INDEX
    if not index.is_file():
        raise RuntimeError('缺少预览基线，停止云端补图，避免误下载全部旧角色CG')
    previous = read_index(index.read_bytes())
    roster = {int(m[1]) for n in records if (m := re.fullmatch(r'bundle_scenarioscript_char_(\d+)', n))}
    wanted = roster - set(previous['knownCharacters'])
    if backfill:
        wanted |= roster - {int(cid) for cid in previous['characters']}
    for cid, row in previous['characters'].items():
        if any(records.get(n, {}).get('hash') != h for n, h in row.get('bundles', {}).items()):
            wanted.add(int(cid))
    if portraits_only:
        wanted.clear()
    portraits = previous.get('portraits', {})
    portrait_ids = set()
    for cid in roster:
        old = portraits.get(str(cid))
        if not old and not backfill and cid in previous['knownCharacters']:
            continue
        if all(name in records for name, _ in pack.portrait_sources(cid).values()):
            if not old or old.get('bundles') != portrait_versions(cid, records):
                portrait_ids.add(cid)
    targets = sorted(wanted | portrait_ids)
    if not targets:
        shared.write(project / 'data/profile-preview-cloud-report.json', {'failed': 0})
        return {'completed': 0, 'reused': len(previous['characters']), 'newCharacters': 0}
    if limit:
        wanted.intersection_update(targets[:limit])
        portrait_ids.intersection_update(targets[:limit])
    from profile_preview_gitee import publish
    import fill_stories as filler
    with tempfile.TemporaryDirectory(prefix='profile-preview-ci-') as temporary:
        scratch = Path(temporary)
        shared.write(scratch / 'manifest_data/resource_manifest.json', {'records': records})
        output = scratch / 'public-previews'; output.mkdir()
        shared.write(output / 'build-state.json', previous)
        old_root, old_receipts = filler.ROOT, filler.BUNDLE_RECEIPTS
        try:
            filler.ROOT, filler.BUNDLE_RECEIPTS = scratch, scratch / 'data/story_bundle_cache.json'
            store = filler.BundleStore(records)
            def fetch(name, record):
                if not re.fullmatch(r'bundle_(?:scenarioscript_char_\d+|eventimage_[a-z0-9_]+)', name):
                    raise ValueError('预览生成禁止下载其他类型资源')
                store.ensure([name])
                return store.have[name]
            if not wanted:
                report = {'completed': [], 'pending': []}
            elif backfill and len(wanted) > 3:
                report = parallel_build(scratch, records, wanted, output, previous)
            else:
                report = pack.build(scratch, ids=wanted, output=output, fetch_missing=fetch, width=640)
            document = images.read_json(output / 'build-state.json')
            portrait_failures = build_portraits(scratch, records, portrait_ids, output, document)
            report['pending'].extend(portrait_failures)
            if report['pending'] and not backfill:
                raise RuntimeError('新增角色预览生成未完成，本次保留旧清单供补跑重试')
            document['schemaVersion'] = 1
            (output / INDEX).write_bytes(pack.encode(json.dumps(document, sort_keys=True, separators=(',', ':')).encode()))
            published = publish(output, token, index)
            result = {'completed': len(report['completed']), 'newCharacters': len(wanted),
                'portraitsCompleted': len(portrait_ids) - len(portrait_failures),
                'failed': len(report['pending']), 'pending': report['pending'], **published}
            shared.write(project / 'data/profile-preview-cloud-report.json', result)
            return result
        finally:
            filler.ROOT, filler.BUNDLE_RECEIPTS = old_root, old_receipts


def _preview_worker_init(records, directory):
    global _worker_records, _worker_directory
    _worker_records, _worker_directory = records, Path(directory)


def _preview_worker(cid):
    import fill_stories as filler
    root = _worker_directory / str(cid)
    shared.write(root / 'manifest_data/resource_manifest.json', {'records': _worker_records})
    filler.ROOT, filler.BUNDLE_RECEIPTS = root, root / 'data/story_bundle_cache.json'
    store = filler.BundleStore(_worker_records)
    def fetch(name, record):
        if not re.fullmatch(r'bundle_(?:scenarioscript_char_\d+|eventimage_[a-z0-9_]+)', name):
            raise ValueError('Preview worker cannot download unrelated resource types')
        store.ensure([name]); return store.have[name]
    output = root / 'public-previews'
    report = pack.build(root, ids={cid}, output=output, fetch_missing=fetch, width=640)
    row = images.read_json(output / 'build-state.json').get('characters', {}).get(str(cid))
    return cid, row, report['pending'], str(output)


def parallel_build(scratch, records, wanted, output, previous):
    """Independent processes avoid sharing downloader globals or receipt files."""
    document = json.loads(json.dumps(previous))
    completed, pending = [], []
    with concurrent.futures.ProcessPoolExecutor(max_workers=4, initializer=_preview_worker_init,
            initargs=(records, str(scratch / 'workers'))) as pool:
        futures = [pool.submit(_preview_worker, cid) for cid in sorted(wanted)]
        for future in concurrent.futures.as_completed(futures):
            cid, row, failures, folder = future.result()
            pending.extend(failures)
            if row:
                shutil.copyfile(Path(folder) / row['asset'], output / row['asset'])
                document['characters'][str(cid)] = row
                completed.append(cid)
            print(json.dumps({'phase': 'preview-generation', 'done': len(completed) + len(pending),
                'total': len(wanted), 'failed': len(pending)}), flush=True)
    document['knownCharacters'] = sorted(set(document.get('knownCharacters', [])) | set(completed))
    shared.write(output / 'build-state.json', document)
    (output / INDEX).write_bytes(pack.encode(json.dumps(document, sort_keys=True, separators=(',', ':')).encode()))
    return {'completed': completed, 'pending': pending}


if __name__ == '__main__':
    import argparse
    import os
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cloud-backfill', action='store_true')
    parser.add_argument('--portraits-only', action='store_true')
    parser.add_argument('--verify-complete', action='store_true')
    parser.add_argument('--limit', type=int, default=0)
    args = parser.parse_args()
    if args.verify_complete:
        result = shared.read(shared.ROOT / 'data/profile-preview-cloud-report.json')
        if result.get('failed'):
            print(json.dumps({'incomplete': result['failed'], 'pending': result['pending']}, ensure_ascii=False))
            raise SystemExit(1)
        raise SystemExit(0)
    if not args.cloud_backfill or not 0 <= args.limit <= 1000:
        parser.error('必须显式选择云端补齐，并使用有效批量数')
    from cloud_collect_profiles import fetch_roster
    token = os.environ.get('PREVIEW_GITEE_TOKEN')
    if not token:
        raise SystemExit('未配置预览附件发布凭据')
    result = cloud(shared.ROOT, fetch_roster(), token, backfill=True, limit=args.limit, portraits_only=args.portraits_only)
    print(json.dumps(result, ensure_ascii=False))
