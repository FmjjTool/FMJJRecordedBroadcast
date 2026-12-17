# 2026-12-17 构建工具链锁升级

## 范围

`requirements-build.lock.cp312-win_amd64.txt` 与 `build_toolchain.py` 的 8 个固定构建包同步更新：

| 包 | 旧版本 | 新版本 | wheel 文件 | 字节数 | SHA-256 |
|---|---|---|---|---|---|
| pip | 26.2.1 | 26.3.1 | pip-26.3.1-py3-none-any.whl | 1951159 | 5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb |
| setuptools | 84.1.0 | 84.2.1 | setuptools-84.2.1-py3-none-any.whl | 876263 | ca140b45d5325a9478f880e351484f62fef15f336462e449ca0c03c873d589c2 |
| pyinstaller-hooks-contrib | 2026.7 | 2026.11 | pyinstaller_hooks_contrib-2026.11-py3-none-any.whl | 469359 | 20709535dc4e30d19b1767097ce622f40e12c3112b88d084a1289d01f1183f1b |
| packaging | 26.3 | 26.4 | packaging-26.4-py3-none-any.whl | 140049 | 81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2 |

未变更：pyinstaller 6.22.3、altgraph 0.17.5、pefile 2024.8.26、pywin32-ctypes 0.2.3。

## 来源与完整性

- 全部来自官方 PyPI JSON 指向的 files.pythonhosted.org wheel；8/8 wheel 实际下载后字节数与 SHA-256 与 PyPI 记录一致，证据见 `_smoking/dependency_upgrade_20261217/buildtool/manifest.json`。
- `build_toolchain.py` 的 `PINS` 与 `requirements-build.lock.cp312-win_amd64.txt` 已同步；`_lock()` 逐行核对通过。
- OSV API 2026-12-17 对 4 个新版本查询：0 条命中（`_smoking/dependency_upgrade_20261217/buildtool/osv.json`）。

## 验证

- `python -m py_compile build_toolchain.py` 通过。
- 独立 venv 按锁安装全部 8 个 wheel 后执行 `build_toolchain.py --wheelhouse _smoking/dependency_upgrade_20261217/buildtool/wheels`，返回：
  `{"target": "CPython 3.12 Windows AMD64 (build packages only)", "packages": 8, "verified_files": 2245}`。
- 未执行完整 PyInstaller 构建、安装器生成或发布；宿主环境未安装或升级构建包。