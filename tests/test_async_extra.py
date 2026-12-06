import importlib
import subprocess
import sys

import pytest

from s3_client import aio as s3_aio

# Runs in a clean interpreter where aiohttp cannot be imported, as in an install without the `async` extra.
WITHOUT_AIOHTTP = '''
import sys
sys.modules['aiohttp'] = None
import s3_client
from s3_client import upload_file, put_bytes, get_file, config_from_env
assert 'aiohttp' not in {name for name, mod in sys.modules.items() if mod is not None}
try:
    import s3_client.aio
except ImportError as e:
    print(e)
'''


def test_sync_calls_import_without_aiohttp_and_the_aio_module_explains_itself():
    result = subprocess.run([sys.executable, '-c', WITHOUT_AIOHTTP], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert 'install s3-client[async]' in result.stdout


def test_aio_module_names_the_extra_when_aiohttp_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, 'aiohttp', None)
    with pytest.raises(ImportError, match=r's3-client\[async\]'):
        importlib.reload(s3_aio)
    monkeypatch.undo()
    importlib.reload(s3_aio)
