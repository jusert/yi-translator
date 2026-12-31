import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch
import zipfile


def _server(payload):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            rng = self.headers.get('Range')
            if rng:
                start = int(rng.split('=')[1].split('-')[0])
                body = payload[start:]
                self.send_response(206)
                self.send_header('Content-Range', f'bytes {start}-{len(payload) - 1}/{len(payload)}')
            else:
                body = payload
                self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class AcquisitionTests(unittest.TestCase):
    def test_model_sources_prefer_modelscope_and_honor_override(self):
        from yi.domain import model_manager
        entry = model_manager.catalog()['fast']
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('YI_MODEL_MIRROR', None)
            candidates = model_manager.sources(entry)
        self.assertEqual([name for name, _ in candidates], ['modelscope', 'hf-mirror', 'huggingface'])
        self.assertTrue(candidates[0][1].startswith('https://modelscope.cn/'))
        with patch.dict(os.environ, {'YI_MODEL_MIRROR': 'huggingface'}):
            self.assertEqual([name for name, _ in model_manager.sources(entry)], ['huggingface'])
        with patch.dict(os.environ, {'YI_MODEL_MIRROR': 'modelscope'}):
            self.assertEqual([name for name, _ in model_manager.sources(entry)], ['modelscope'])
        with patch.dict(os.environ, {'YI_MODEL_MIRROR': 'unknown'}):
            with self.assertRaises(ValueError):
                model_manager.sources(entry)

    def test_download_falls_back_and_resumes_from_part(self):
        from yi.infra.downloads import download
        payload = b'0123456789' * 2000
        server = _server(payload)
        try:
            url = f'http://127.0.0.1:{server.server_port}/model.bin'
            with tempfile.TemporaryDirectory() as folder:
                final = Path(folder) / 'model.bin'
                part = final.with_suffix(final.suffix + '.part')
                part.write_bytes(payload[:1234])
                seen = []
                result = download([('bad', 'http://127.0.0.1:9/unreachable'), ('local', url)], final,
                                  len(payload), hashlib.sha256(payload).hexdigest(), label='测试模型',
                                  progress=lambda received, total: seen.append(received))
                self.assertEqual(result, final)
                self.assertEqual(final.read_bytes(), payload)
                self.assertFalse(part.exists())
                self.assertEqual(seen[-1], len(payload))
                bad_final = Path(folder) / 'bad.bin'
                with self.assertRaises(ValueError):
                    download([('local', url)], bad_final, len(payload), '0' * 64, label='测试模型')
                self.assertFalse(bad_final.exists())
                self.assertFalse(bad_final.with_suffix(bad_final.suffix + '.part').exists())
        finally:
            server.shutdown()
            server.server_close()

    def test_engine_zip_extraction_flattens_archives(self):
        from yi.domain import engine_manager
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            archive = folder / 'llama-win-cpu.zip'
            with zipfile.ZipFile(archive, 'w') as zf:
                zf.writestr('build/bin/x64/llama-server.exe', b'exe')
                zf.writestr('build/bin/x64/ggml-cpu.dll', b'dll')
                zf.writestr('build/LICENSE', b'license')
                zf.writestr('build/README.md', b'ignored')
            dest = folder / 'out'
            engine_manager._extract(archive, dest)
            self.assertEqual((dest / 'llama-server.exe').read_bytes(), b'exe')
            self.assertEqual((dest / 'ggml-cpu.dll').read_bytes(), b'dll')
            self.assertTrue((dest / 'LICENSE').is_file())
            self.assertFalse((dest / 'README.md').exists())

    def test_engine_tar_extraction_keeps_server_and_libraries(self):
        from yi.domain import engine_manager
        server_name = engine_manager.EXE
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            source = folder / 'src'
            source.mkdir()
            (source / server_name).write_bytes(b'exe')
            (source / 'libllama.so').write_bytes(b'so')
            (source / 'ignored.txt').write_bytes(b'ignored')
            archive = folder / 'llama-linux-cpu.tar.gz'
            with tarfile.open(archive, 'w:gz') as tar:
                for name in (server_name, 'libllama.so', 'ignored.txt'):
                    tar.add(source / name, arcname='build/bin/' + name)
            dest = folder / 'out'
            engine_manager._extract(archive, dest)
            self.assertEqual((dest / server_name).read_bytes(), b'exe')
            if os.name != 'nt':
                self.assertTrue(os.access(dest / server_name, os.X_OK))
            self.assertEqual((dest / 'libllama.so').read_bytes(), b'so')
            self.assertFalse((dest / 'ignored.txt').exists())

    def test_prepare_reuses_local_engine_without_download(self):
        """prepare.py must copy an installed engine (incl. extension-less server)
        into build-assets instead of re-downloading it from GitHub."""
        import importlib.util
        from yi.infra import paths
        spec = importlib.util.spec_from_file_location(
            'prepare_under_test', Path(__file__).resolve().parent.parent / 'packaging/prepare.py')
        prepare = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prepare)
        exe = 'llama-server.exe' if os.name == 'nt' else 'llama-server'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / 'data' / 'runtimes' / 'llama-cpu'
            source.mkdir(parents=True)
            (source / exe).write_bytes(b'fake-server')
            (source / 'libllama.so').write_bytes(b'so')
            dest = root / 'build-assets' / 'runtimes' / 'llama-cpu'
            original_data = paths.DATA
            paths.DATA = root / 'data'
            try:
                prepare.ASSETS = root / 'build-assets'
                # Empty items: if it tried to download, it would fail.
                prepare.prepare_engine('llama-cpu', [], dest)
            finally:
                paths.DATA = original_data
            self.assertEqual((dest / exe).read_bytes(), b'fake-server')
            self.assertEqual((dest / 'libllama.so').read_bytes(), b'so')

    def test_prepare_engine_urls_mirrors_then_github(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'prepare_under_test', Path(__file__).resolve().parent.parent / 'packaging/prepare.py')
        prepare = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(prepare)
        item = {'url': 'https://github.com/ggml-org/llama.cpp/releases/download/b13368/x.zip'}
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('YI_ENGINE_MIRRORS', None)
            urls = prepare.engine_urls(item)
        self.assertEqual(urls[-1], ('github', item['url']))
        self.assertGreater(len(urls), 1)
        self.assertTrue(urls[0][1].endswith(item['url']))
        with patch.dict(os.environ, {'YI_ENGINE_MIRRORS': 'direct'}):
            self.assertEqual(prepare.engine_urls(item), [('github', item['url'])])

