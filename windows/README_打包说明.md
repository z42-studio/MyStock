# MyStock Windows 绿色版打包说明

把项目打包成一个**免安装绿色文件夹**，分发给 Windows 用户，双击即可使用。
用户在 Web 看板的「⚙️ 数据管理」里完成行情同步和本项目数据刷新，无需命令行。

## 目录结构

仓库本身就是包根目录（`cli/core/ui/sql/config` 直接位于根下），
绿色文件夹直接把仓库内容平铺，不要再套一层 `rps\`。

```
MyStock\
├── python\              嵌入式 Python 运行时（含依赖）
│   └── python.exe
├── cli\                 本项目代码（命令入口）
├── core\
├── ui\
├── sql\
├── config\
├── .streamlit\          可选：浅色投研主题配置（config.toml）
├── tdx2db.exe           行情数据同步程序（你提供）
├── data\                数据库目录（初始化后生成 tdx.db）
├── 启动.bat             一键启动脚本（放在根目录）
└── README_打包说明.md
```

## 一键自动打包（推荐）

在仓库根目录直接双击 `windows\一键打包.bat`（或在 PowerShell 执行）：

```powershell
powershell -ExecutionPolicy Bypass -File windows\build_bundle.ps1
```

脚本会自动完成：
1. 下载并缓存嵌入式 Python 3.12（存放于 `dist\.cache\`，后续复用免重下）
2. 解压、修改 `python*._pth` 启用 `site-packages` 与根目录导入、安装 `pip`
3. 使用清华源安装精简后的 6 个核心依赖（不含 `matplotlib` / `akshare`）
4. 自动运行 `windows\slim_bundle.py --strip-pip` 瘦身
5. 拷贝 `cli/ core/ ui/ sql/ config/ .streamlit/ 启动.bat` 及仓库根目录下的 `tdx2db.exe`（若有）到 `dist\MyStock\`
6. 运行导入冒烟自检，并优先调用 7-Zip Ultra 压缩为 `dist\MyStock-<日期>.7z`（未装 7-Zip 时回退 `.zip`）

**常用参数：**
- **日常更新代码**：直接双击 `windows\一键打包.bat` 即可（会自动检测 `dist\MyStock\python\` 是否已就绪并复用，几秒出包）
- **强制重建 Python 运行时（升级依赖/切换版本时）**：`windows\一键打包.bat -RebuildPython`
- **指定 `tdx2db.exe` 路径**：`powershell -ExecutionPolicy Bypass -File windows\build_bundle.ps1 -Tdx2dbPath D:\tools\tdx2db.exe`
- **保留 pip（后续还想在绿色包里装包）**：`windows\一键打包.bat -RebuildPython -KeepPip`
- **只生成文件夹不压缩**：`windows\一键打包.bat -NoArchive`

---

## 手动打包步骤（参考）

### 1. 准备嵌入式 Python

1. 下载 [Windows embeddable package](https://www.python.org/downloads/windows/)
   （选 3.11/3.12 的 `embeddable package (64-bit)`），解压到 `python\`。
2. 启用 site-packages：编辑 `python\pythonXX._pth`，取消 `#import site` 的注释。
3. 装 pip：下载 `get-pip.py` 放到 `python\`，运行
   ```
   python\python.exe python\get-pip.py
   ```
4. 安装依赖（在仓库根目录有 pyproject.toml）：
   ```
   python\python.exe -m pip install --no-cache-dir duckdb pandas pyyaml click streamlit plotly
   ```
   > 已移除 `matplotlib`（~110MB）与 `akshare`（~200MB 传递依赖），东财股池/行业同步改为标准库直连。
5. 体积瘦身（推荐最终打包前执行，可再省 ~80~120MB）：
   ```
   python\python.exe windows\slim_bundle.py --python-dir python --strip-pip
   ```
   分发压缩建议使用 7-Zip Ultra（LZMA2）。

### 2. 拷贝项目代码

把仓库的 `cli/ core/ ui/ sql/ config/ .streamlit/` 直接拷进绿色文件夹**根目录**。
> 运行入口从仓库根目录执行：`python -m cli.run_daily`、
> `python -m streamlit run ui\streamlit_app.py`，
> 依赖 cwd 在仓库根（启动.bat 已 `cd /d %~dp0` 处理）。
> 启动.bat 放在根目录，与 cli/ui 同级。

### 3. 放入 tdx2db.exe

把 `tdx2db.exe` 放到绿色文件夹**根目录**（与 `启动.bat` 同级）。
数据管理模块默认从这里找它，也可在 UI 里改路径。

### 4. 分发

整个 `MyStock\` 文件夹压缩发给用户，解压双击 `启动.bat` 即可。

## 用户使用流程

1. 双击 `启动.bat`，浏览器打开看板。
2. 进入「⚙️ 数据管理」：
   - **路径配置**：确认 tdx2db.exe 路径、数据库路径，填写通达信 `vipdoc` 目录。
   - **首次**：点「tdx2db 初始化」→ 等待完成 → 点「本项目初始化历史」。
   - **日常**：点「tdx2db 日常更新」→ 点「本项目日常刷新」。
   - 这两步分别对应 `tdx2db init` 和 `python -m cli.run_daily --init-history`。
3. 切到「三线红榜单 / 自选筛选 / 市场宽度」查看结果。

## 注意

- DuckDB 不支持多进程并发写。数据管理在运行 tdx2db / 刷新前会自动释放看板的只读连接；
  运行期间请勿在其他模块频繁查询。
- tdx2db 命令：
  - 初始化：`tdx2db init --dburi duckdb://<db> --dayfiledir <vipdoc>`
  - 日常更新：`tdx2db cron --dburi duckdb://<db>`
