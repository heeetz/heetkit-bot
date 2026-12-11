"""V8 for custom command scripts: py_mini_racer loads both files from _internal/py_mini_racer."""

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

binaries = collect_dynamic_libs("py_mini_racer")
datas = collect_data_files("py_mini_racer", includes=["icudtl.dat"])
