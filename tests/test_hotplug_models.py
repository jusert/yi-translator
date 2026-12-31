"""Tests for hot-plug GGUF model discovery, custom registration, API reload, and <think> filtering."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class HotplugModelTests(unittest.TestCase):
    def test_auto_discovery_and_config_custom_models(self):
        code = '''
import json, os
from pathlib import Path
from yi.infra import paths
from yi.domain import llm
from yi.domain.model_manager import import_model

mroot = paths.model_root()
mroot.mkdir(parents=True, exist_ok=True)

# Drop a fake GGUF model into the isolated model root.
auto_file = mroot / "Qwen2.5-3B-Instruct-Q4_K_M.gguf"
auto_file.write_bytes(b"GGUF-auto-fixture")

# Import another custom model with an explicit ID.
custom_file = paths.DATA / "custom-llama.gguf"
custom_file.write_bytes(b"GGUF-custom-fixture")
res = import_model(custom_file, mode="my-llama")
assert res["status"] == "installed" and res["mode"] == "my-llama"

# Also add a dict-form custom model in DATA/config.json.
cfg_path = paths.DATA / "config.json"
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
dict_file = mroot / "My-Dict-Model.gguf"
dict_file.write_bytes(b"GGUF-dict-fixture")
cfg["models"]["dict-model"] = {"path": dict_file.name, "label": "自定义 · Dict 模型", "max_ctx": 4096}
cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

info = llm.refresh_models()
by_id = {m["id"]: m for m in info["modes"]}
assert "fast" in by_id and "quality" in by_id
assert "my-llama" in by_id and by_id["my-llama"]["available"] and by_id["my-llama"]["source"] == "config"
assert "dict-model" in by_id and by_id["dict-model"]["label"] == "自定义 · Dict 模型"
assert "qwen2.5-3b-instruct-q4_k_m" in by_id
auto_entry = by_id["qwen2.5-3b-instruct-q4_k_m"]
assert auto_entry["available"] and auto_entry["source"] == "auto" and auto_entry["custom"] is True
assert llm.mode_exists("my-llama") and llm.model_available("my-llama")
assert llm._ctx_for_mode("dict-model") <= 4096

# Ensure duplicate paths are not added twice.
resolved_paths = [Path(m["path"]).resolve() for m in info["modes"] if m["available"]]
assert len(resolved_paths) == len(set(resolved_paths)), resolved_paths
print("HOTPLUG_DISCOVERY_OK")
'''
        with tempfile.TemporaryDirectory(prefix='yi-hotplug-') as d:
            mdir = Path(d) / 'models'
            env = dict(os.environ, DOC_TRANSLATOR_DATA_DIR=d, YI_MODEL_DIR=str(mdir))
            res = subprocess.run([sys.executable, '-B', '-c', code], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn('HOTPLUG_DISCOVERY_OK', res.stdout)

    def test_reload_endpoint_discovers_new_model(self):
        code = '''
import asyncio, os
from pathlib import Path
from unittest.mock import patch
import httpx
from yi.infra import paths
from yi.application import app

async def run():
    mdir = paths.model_root()
    mdir.mkdir(parents=True, exist_ok=True)
    async def healthy(*args): return False
    with patch("yi.domain.llm.server_healthy", healthy), patch("yi.domain.llm.stop_server"):
        async with app.lifespan(app.app):
            transport = httpx.ASGITransport(app=app.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                new_model = mdir / "Drop-In-Translator.gguf"
                new_model.write_bytes(b"GGUF-drop-in")
                resp = await client.post("/api/models/reload")
                assert resp.status_code == 200, resp.text
                data = resp.json()
                assert data["applied"] is True
                ids = [m["id"] for m in data["models"]["modes"]]
                assert "drop-in-translator" in ids, ids
                meta = (await client.get("/api/meta")).json()
                assert "drop-in-translator" in [m["id"] for m in meta["model_modes"]["modes"]]
    print("HOTPLUG_API_OK")

asyncio.run(run())
'''
        with tempfile.TemporaryDirectory(prefix='yi-hotplug-api-') as d:
            mdir = Path(d) / 'models'
            env = dict(os.environ, DOC_TRANSLATOR_DATA_DIR=d, YI_MODEL_DIR=str(mdir), YI_WARM='0')
            res = subprocess.run([sys.executable, '-B', '-c', code], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn('HOTPLUG_API_OK', res.stdout)

    def test_think_filter_streaming_chunks(self):
        from yi.domain.llm import _ThinkFilter

        # 1. Non-thinking normal output passes through intact (including short strings).
        f = _ThinkFilter(enabled=True)
        out = "".join(f.feed(ch) for ch in ["这", "是", "译文"]) + f.flush()
        self.assertEqual(out, "这是译文")

        f_short = _ThinkFilter(enabled=True)
        self.assertEqual(f_short.feed("OK") + f_short.flush(), "OK")

        # 2. <think>...</think> split across tiny chunks is completely stripped.
        f2 = _ThinkFilter(enabled=True)
        raw = "  <thi" + "nk>step 1: analyze" + "</th" + "ink>\n\n真实译文。"
        chunks = [raw[i:i+2] for i in range(0, len(raw), 2)]
        out2 = "".join(f2.feed(c) for c in chunks) + f2.flush()
        self.assertEqual(out2, "真实译文。")

        # 3. <thought>...</thought> is also stripped cleanly.
        f3 = _ThinkFilter(enabled=True)
        raw3 = "<thought>draft</thought>\n最终译文"
        out3 = "".join(f3.feed(c) for c in [raw3[:4], raw3[4:12], raw3[12:]]) + f3.flush()
        self.assertEqual(out3, "最终译文")

        # 4. Disabled filter preserves tags verbatim.
        f4 = _ThinkFilter(enabled=False)
        self.assertEqual(f4.feed("<think>x</think>y") + f4.flush(), "<think>x</think>y")


if __name__ == '__main__':
    unittest.main()
