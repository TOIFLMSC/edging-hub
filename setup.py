"""Include the pinned offline browser engine in release wheels."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BrowserBuild(build_py):
    def run(self):
        super().run()
        from runpy import run_path
        run_path('browser_assets.py')['prepare'](Path(self.build_lib) / 'edging_hub/web/engine')


setup(cmdclass={'build_py': BrowserBuild})
