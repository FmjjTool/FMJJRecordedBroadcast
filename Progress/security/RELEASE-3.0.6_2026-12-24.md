# RELEASE-3.0.6：3.0.6 发布安全审查记录（2026-12-24）

本记录对应 3.0.6 标准版发布。所有验证仅在 `_smoking/` 下的隔离源码/产物副本与虚构配置中执行，未读取或写入真实 Cookie、账户、配置或运行中实例。

## 1. 隐私扫描 reviewed public 白名单（build.py）

- 目标产物路径：`_internal/toolbox/cctv_cast/transport.py`
- 发布源码：`src/toolbox/cctv_cast/transport.py`（基线 `78978f3d9a118e11d2a7e075d1f4429e9b7c7593`）
- 归档字节：`11,720` 字节；SHA-256 `9d74619a5945787d66b0f41db6329f916ac5efdb896d1ebc123d66257a896c4d`
- HEAD 规范化换行源码 SHA-256：`41e7c81cb6349b7b5c4920b3f89f6d07b899f3d268a6a4463a380e0bf43afedc`
- 命中项：2 条 ENV 赋值规则，行 34 / 签名 `f35eaec45eaa433970b4a4b29312f7c07f5c67257f2ea08c2acc5ec1e1defee9`，行 142 / 签名 `d2642d7ebdca8a50689fed50270eabde6046a039d188ee951499da00107d3ff5`。AST 核对均为运行时调用 `module.proxy_ts_token(...)`，不是静态 ENV 凭据。
- 来源链：PyInstaller `source_static` DATA（`Analysis-00.toc` / `COLLECT-00.toc`）与仓库 HEAD 文件仅换行差异；无其它来源证明。
- 实现：`build.py` 的 `_PRIVACY_REVIEWED_PUBLIC` 仅新增该 public 文件条目，同时匹配原始 SHA-256、确切字节数 `11,720` 和完整命中集合（2 条）；不按路径放行，其它条目未改，未扩大白名单。
- 验证：`privacy_regression` 39 用例 / 双套件 182/182 通过、0 失败、`audit_denials=[]`；基线 91/91（accepted 8 / rejected 83），当前 91/91（accepted 13 / rejected 78）。覆盖内容篡改、命中移植、危险路径与受控归档拒绝路径。最终构建前清理了发布源码副本的 `__pycache__`（避免被 `--add-data` 收集），重新构建后隐私扫描通过且产物无缓存目录。

## 2. 腾讯文档受控工作进程 cwd 修复（安全接口逐项）

### 2.1 接口与调用链

- `src/toolbox/tcdoc/job_runtime.py` `_run_request` → `Popen(--tcdoc-job-worker)`（本地/在线采集任务统一受控 worker；腾讯文档页面显示设置经 `local_access.run_local` 调用）
- `src/toolbox/tcdoc/image_probe.py` `_run_probe` / `_run_batch_probe_process` → `Popen(--tcdoc-image-probe-worker / --worker-batch)`

### 2.2 根因与修复前证据

- 旧实现以 `cwd=str(Path(__file__).resolve().parent)` 启动子进程。frozen PYZ 模块的 `__file__` 为虚拟路径 `_internal/toolbox/tcdoc/...`，该目录不存在于 onedir 产物；`Popen` 报 `NotADirectoryError [WinError 267]`，转为 `JobRuntimeError("start")` → `LocalAccessError("unavailable")` / `ImageProbeError("start")`。
- 修复前打包态脚本冒烟日志：`[ERROR] gui_qt.common: 后台任务执行失败` / `LocalAccessError: 本地读取的受控工作进程尚不可用`（`gui_qt/pages/tcdoc.py:1905 → toolbox/tcdoc/display_config.py:169 → local_access.py:917 → job_runtime.py:1044`）；隔离脚本对虚拟路径执行 `Popen` 复现 `NotADirectoryError 267`。

### 2.3 实现边界

- `job_runtime.py` 与 `image_probe.py` 各新增 `_worker_cwd()`：`sys.frozen` 为真时返回 `Path(sys.executable).resolve().parent`（实际安装根目录，必定存在）；源码运行仍返回 `Path(__file__).resolve().parent`。三处 `Popen` 的 `cwd` 改为该函数结果。
- 安全边界未放宽：参数列表固定、`shell=False`、源码模式 `-I -B`、frozen 入口固定；环境变量仍经 `_environment()` 白名单（固定环境键 + `PYTHONDONTWRITEBYTECODE=1`）；`CREATE_NO_WINDOW | CREATE_SUSPENDED`、Job 归属、私有管道、IPC 大小/超时/取消/清理及请求校验均未改。`cwd` 为可信固定路径，不受用户输入控制；未新增文件、网络或凭据权限。
- 修改文件 SHA-256：`job_runtime.py` `dde54b0f69918b747cd855fbff28b4409dc0b84e74e32fbe604beaf2cabdcd14`；`image_probe.py` `a971706af8f4071e5f0f170afe4719f8ee75a7e763d6ead101825cdd583df9ed`。

### 2.4 验证与未覆盖项

- 修复前回归脚本失败（`missing _worker_cwd`）；修复后 `_smoking/fix-tcdoc-worker-cwd-20261224/test_worker_cwd.py` 对根源码与发布副本均通过：non-frozen 返回存在的源码目录，frozen 返回存在的 exe 所在目录，两个 worker 入口 `Popen` 成功。
- 发布源码验证：compile 904 文件通过（`denied_events=[]`），pip 检查与运行时/构建锁通过，83 个页面模块导入全部通过（首次 compile worker 触发 harness 100 秒超时但日志已输出 `ok: true` 与 904 文件，独立重跑通过）。
- 标准版重新构建：新 exe SHA-256 `fc9308b9ebef8667b022744b981e26ca8255b329ed3eb46ce240f4fdceb5109e`；隐私扫描通过；安装器 `FengMingToolbox_Setup_3.0.6.exe` 173,667,315 字节，SHA-256 `7ae42cba0773354c79189fd411dac07ca1a57522e8e7122af9fbfb7574a949b5`；`SHA256SUMS.txt` 同值。
- 打包态纯脚本冒烟（未使用桌面控制工具）：40/40 导航页与 5/5 采集工具子页签加载成功、进程全程存活；专项停留腾讯文档页 8 秒，界面无“读取页面设置失败 / 正在读取页面设置”，日志无 `WARNING`/`ERROR`/`Traceback`/`LocalAccessError`。全导航脚本在 1.5 秒即切离腾讯文档时出现一条已处理的 `RuntimeError: 页面设置读取已取消`，属切页取消而非工作进程启动失败。
- 未覆盖：打包态未实际触发图像探测解码链路（未改解码逻辑，仅修正 cwd 并验证入口 `Popen` 成功）；未在真实安装器上执行安装/卸载/UAC/数据保留测试，未做人工 GUI 点击验收。

## 3. 发布结论

本次发布仅提供标准版安装器与 `SHA256SUMS.txt`。未修改 Cookie/认证管理、未改变录播核心八模块行为、未改 WebUI L3–L5、未写入腾讯文档。发布提交与产物哈希以上述记录及最终发布结果为准。