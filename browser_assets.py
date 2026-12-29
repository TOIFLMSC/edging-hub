"""Pin all executable inputs. No runtime CDN requests or third-party scripts on the game origin."""
import base64
import hashlib
import io
import json
import tarfile
from pathlib import Path
from urllib.request import urlopen

VERSION = '0.27.7'
RUNTIME = 'RUSVJlhQdfWfgO9hVHCiXoG+nVZQRS5D9FzgpLJ/VcgGBLSAKoPL8kTiOikxbHQm1kRISeWUBdulEgO26qpSRA=='
PACKAGES = {
    'pydantic': 'dd344e353e3c3a2d972c1198744a4f4ba1e2ce586e903187cca9fdaafb46c63d',
    'pydantic-core': 'eefd735db79e36e3425e4a821fc9df6cb172d2845f0d4a2a1038eb5f4d5c1d0c',
    'typing-extensions': 'c3f00b6653202513b1f7813ad3c466510ceecc599a37d665a31dcfb5ac7049b9',
    'annotated-types': '9733de5d59580defb40ad7bd8a5d53a0fac03de7a13028d95cacc4e81945c97c',
    'sqlite3': '43061928762b03482676a1e11dcef99a003148e59fe914b6a3e41180c382cfc3',
}


def read(url):
    with urlopen(url, timeout=60) as response:
        return response.read(32 << 20)


def prepare(target):
    target.mkdir(parents=True, exist_ok=True)
    data = read(f'https://registry.npmjs.org/pyodide/-/pyodide-{VERSION}.tgz')
    if hashlib.sha512(data).digest() != base64.b64decode(RUNTIME):
        raise ValueError('Unexpected Pyodide runtime')
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for name in ['pyodide.js', 'pyodide.asm.js', 'pyodide.asm.wasm', 'python_stdlib.zip', 'pyodide-lock.json']:
            (target / name).write_bytes(tar.extractfile('package/' + name).read())
    lock = json.loads((target / 'pyodide-lock.json').read_bytes())
    for package, digest in PACKAGES.items():
        name = lock['packages'][package]['file_name']
        data = read(f'https://cdn.jsdelivr.net/pyodide/v{VERSION}/full/{name}')
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f'Unexpected {package} wheel')
        (target / name).write_bytes(data)


if __name__ == '__main__':
    prepare(Path('edging_hub/web/engine'))
