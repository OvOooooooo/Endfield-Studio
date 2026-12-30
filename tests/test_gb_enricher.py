"""Unit & integration tests for GameBanana metadata enricher, hotkey parser,
browser download matcher, and Web Bridge RPC server."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.request

from studio.core.mod_library.gb_enricher import (
    _match_downloaded_candidate,
    apply_gb_metadata_to_mod,
    detect_local_downloaders,
    extract_gb_hotkeys,
    parse_gb_mod_id,
    read_local_gb_meta,
)
from studio.core.mod_library.meta_store import get_mod_meta
from studio.server.web_bridge import build_bridge_server


class TestGbEnricher(unittest.TestCase):
    def test_parse_gb_mod_id(self) -> None:
        self.assertEqual(parse_gb_mod_id('649781'), 649781)
        self.assertEqual(parse_gb_mod_id('https://gamebanana.com/mods/649781'), 649781)
        self.assertEqual(parse_gb_mod_id('https://www.gamebanana.com/mods/649781#FileInfo_1'), 649781)

    def test_extract_gb_hotkeys_en_and_cn(self) -> None:
        html = """
        <h3>Hotkeys</h3>
        <p>Press Ctrl+9 to toggle dress style and F8 to reset colors.</p>
        <p>按 Alt+K 呼出换装菜单。</p>
        <ul>
          <li>Shoes - . (toggle shoes)</li>
          <li>Ctrl + M = Toggle Mask</li>
        </ul>
        <p>mask toggle with down arrow</p>
        <p>topless/bottomless with down arrow</p>
        """
        res = extract_gb_hotkeys(html)
        keys = {h['key'].lower() for h in res['hotkeys']}
        self.assertIn('ctrl+9', keys)
        self.assertIn('f8', keys)
        self.assertIn('alt+k', keys)
        self.assertIn('.', keys)
        self.assertIn('ctrl+m', keys)
        self.assertIn('down arrow', keys)
        down_actions = [h['action'] for h in res['hotkeys'] if h['key'].lower() == 'down arrow']
        self.assertEqual(len(down_actions), 2)

    def test_match_downloaded_candidate_handles_browser_duplicate_and_ignores_crdownload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            started = time.time() - 5.0
            baseline: dict[str, tuple[int, float]] = {}
            (tmp_path / 'my_skin_v1.zip.crdownload').write_bytes(b'partial')
            self.assertIsNone(_match_downloaded_candidate(tmp_path, 'my_skin_v1.zip', started, baseline))

            done_file = tmp_path / 'my_skin_v1 (1).zip'
            done_file.write_bytes(b'PK\x03\x04dummy-archive')
            hit = _match_downloaded_candidate(tmp_path, 'my_skin_v1.zip', started, baseline)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.name, 'my_skin_v1 (1).zip')

    def test_apply_gb_metadata_to_mod_persists_meta_and_local_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_root = tmp_path / 'data'
            mod_dir = tmp_path / 'mods' / 'SampleSkin-eff'
            mod_dir.mkdir(parents=True)
            (mod_dir / 'mod.ini').write_text('[General]\nname = SampleSkin\n', encoding='utf-8')

            gb_info = {
                'id': 649781,
                'name': 'Sample Outfit Pack',
                'url': 'https://gamebanana.com/mods/649781',
                'author': 'TestAuthor',
                'authorUrl': 'https://gamebanana.com/members/1',
                'version': '1.2',
                'gameId': 21842,
                'gameName': 'Arknights: Endfield',
                'category': 'Skins',
                'subCategory': 'Endmin',
                'screenshots': [],
                'hotkeys': [{'key': 'Ctrl+9', 'action': '切换服装', 'raw': 'Ctrl+9 切换服装'}],
                'descriptionText': 'Press Ctrl+9 to switch outfit.',
            }
            res = apply_gb_metadata_to_mod(
                data_root,
                'eff',
                mod_dir,
                gb_info,
                download_gallery=False,
                overwrite_cover=False,
            )
            self.assertEqual(res['hotkeyCount'], 1)
            self.assertTrue((mod_dir / '_gb_meta' / 'mod-meta.json').is_file())
            self.assertTrue((mod_dir / '快捷键与来源说明.txt').is_file())

            local_meta = read_local_gb_meta(mod_dir)
            self.assertEqual(local_meta['gb_id'], 649781)
            self.assertEqual(local_meta['hotkeys'][0]['key'], 'Ctrl+9')

            stored = get_mod_meta(data_root, 'eff', str(mod_dir))
            self.assertEqual(stored['gb_url'], 'https://gamebanana.com/mods/649781')
            self.assertEqual(stored['gb_author'], 'TestAuthor')
            self.assertEqual(len(stored['gb_hotkeys']), 1)

    def test_detect_local_downloaders_includes_browser_first(self) -> None:
        dls = detect_local_downloaders()
        self.assertEqual(dls[0]['id'], 'browser')
        self.assertTrue(any(d['id'] == 'builtin' for d in dls))

    def test_web_bridge_health_and_rpc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_root = Path(__file__).resolve().parents[1]
            dist_dir = tmp_path / 'dist'
            dist_dir.mkdir()
            (tmp_path / 'data').mkdir()
            (dist_dir / 'index.html').write_text('<!doctype html><html><head></head><body>ok</body></html>', encoding='utf-8')
            server, ctx = build_bridge_server(repo_root, tmp_path / 'data', dist_dir, port=0)
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                with urllib.request.urlopen(f'{base}/api/health', timeout=5) as r:
                    health = json.loads(r.read().decode('utf-8'))
                    self.assertTrue(health['ok'])

                with urllib.request.urlopen(f'{base}/', timeout=5) as r:
                    index_html = r.read().decode('utf-8')
                    self.assertIn('__STUDIO_WEB_BRIDGE__', index_html)

                req = urllib.request.Request(
                    f'{base}/api/rpc',
                    data=json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'gb.browserDownload.list', 'params': {}}).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    rpc_res = json.loads(r.read().decode('utf-8'))
                    self.assertEqual(rpc_res['result']['downloaders'][0]['id'], 'browser')

                # Verify HTTP 206 Range support required by EffLoader .effres mesh reads
                sample_bin = tmp_path / 'data' / 'sample.effres'
                sample_bin.parent.mkdir(parents=True, exist_ok=True)
                sample_bin.write_bytes(b'EFF_AUTHOR_FILE3EFFMESH_PAYLOAD_1234')
                range_req = urllib.request.Request(
                    f'{base}/studiofs/data/sample.effres',
                    headers={'Range': 'bytes=16-30'},
                )
                with urllib.request.urlopen(range_req, timeout=5) as rr:
                    self.assertEqual(rr.status, 206)
                    self.assertEqual(rr.read(), b'EFFMESH_PAYLOAD')
            finally:
                ctx.shutdown_event.set()
                server.shutdown()
                server.server_close()


if __name__ == '__main__':
    unittest.main()
