# 2026-12-18 Playwright 1.66 采集兼容修复

## 现象与根因

抖音采集的浏览器兜底报 `ModuleNotFoundError`。实际运行环境已升级到 Playwright 1.66.0；Playwright 1.65+ 将内部模块从 `playwright._impl._connection` / `_transport` / `_object_factory` 迁移到 `playwright._impl.connection` / `transport`，并改变了 `Connection` 构造方式。`toolbox/browser_process.py` 的受控驱动上下文仍按 1.62 的内部接口导入，导致浏览器兜底启动失败。

## 修复

- `src/toolbox/browser_process.py` 增加新旧内部布局检测：1.65+ 使用上游 `PlaywrightContextManager` 和现有 `OwnedTransport` 兼容层；1.62 的原自定义路径保持不变。
- 受控驱动生命周期、`browser.py` 的 `_fmjj_driver_transport` / `_DriverOwner` 校验不变。
- 全局 Python 已通过项目固定依赖安装入口安装 Playwright 1.66.0；设置页此前显示的 1.62.0 是旧运行环境，重启后应显示 1.66.0。

## 验证

- `python -m py_compile src/toolbox/browser_process.py` 通过。
- 全局 Playwright 1.66.0 下 `sync_playwright()` + `browser.launch()` + 页面读写通过（约 2.2 秒）。
- 未再触发 `ModuleNotFoundError`；未使用真实账号/Cookie 执行平台采集。