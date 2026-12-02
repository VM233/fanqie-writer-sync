# 番茄作家后台章节同步

从 Git 小说项目读取整本 UTF-8 TXT 或每章一个 TXT 的目录，按章号计算与同步记录的差异。用 Playwright 操作作者本人可访问的章节管理页，支持草稿同步、远端回读、认领已上传版本及提交已发布章节的修订。

## 接入一本书

在小说 Git 仓库根目录添加子模块和配置。

```powershell
git submodule add https://github.com/VM233/fanqie-writer-sync.git fanqie-sync-tools
Copy-Item -LiteralPath 'fanqie-sync-tools/fanqie_sync_config.example.json' -Destination 'fanqie_sync_config.json'
```

- `manuscript` 指向整本 TXT 或专用章节目录。路径相对配置文件。整本稿用「第N章 标题」切章。分章稿取每个 TXT 的首个非空行作为章首，其后的内容全部归入该章。前导零可用于文件名排序，章号冲突或空正文会停止计划。上传使用章名和正文文本，段落之间的空白行会省略。
- `book_name` 填后台书名，`book_id` 填数字书号。可在作家工作台的作品设置查看书号。登录与本地预览可先进行。 [番茄作者帮助中心](https://fanqienovel.com/writer/zone/help/article?rank1=10019&rank2=10097&rank3=0)
- 提交发布前按实际情况设置 `ai_declaration` 为 `yes` 或 `no`。可把逐机设置写在同目录的 `fanqie_sync_config.local.json`，其中同名设置优先。
- 在小说仓库的忽略规则中加入 `/.fanqie-sync/` 和 `/fanqie_sync_config.local.json`。默认情况下，浏览器登录态、同步状态、计划和截图都在本书的 `.fanqie-sync/`。

从小说根目录执行以下命令。配置也可用 `--config` 指定。

```powershell
python -B -X utf8 fanqie-sync-tools/fanqie_sync.py plan --no-write
python -m pip install -r fanqie-sync-tools/requirements-fanqie-sync.txt
python -B -X utf8 fanqie-sync-tools/fanqie_sync.py login
python -B -X utf8 fanqie-sync-tools/fanqie_sync.py check
```

`plan` 只读取本地稿件。首次运行会汇总缺少同步记录的章号。为已同步旧项目迁移时，可以将 `baseline_ref` 设为已人工核对的 Git 提交。日常差异以逐章同步记录为准。`--no-write` 仅打印计划。

Windows 默认使用专用 Edge 目录，可把 `browser.channel` 改为已安装的 `chrome`。其他系统可安装 Playwright Chromium。登录在专用窗口扫码或完成平台提示。可在配置中显式选择 `browser.mode: "cdp"` 使用已有 Chromium 调试会话。 [Playwright 浏览器配置](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context)

## 同步章节

以下以 `python fanqie-sync-tools/fanqie_sync.py` 为命令前缀。

| 命令 | 操作 |
| --- | --- |
| `sync` | 登录后查阅后台目录，缺失章存草稿，有差异的已发布章提交修订 |
| `plan --chapters 1,3-5 --no-write` | 预览指定章节 |
| `draft --chapters 1` | 保存一章到草稿箱并回读标题和正文 |
| `verify-draft --chapters 1` | 核对草稿内容 |
| `adopt --chapters 1,3-5` | 远端逐字一致后登记本地同步记录 |
| `apply --chapters 1,3-5 --confirm-publish` | 提交已发布章节的修订，缺失章节默认保存为草稿 |
| `skip --chapters 1 --accept-current` | 由作者确认，以当前本地版本作为该章基线 |
| `accept-deleted --chapters 1 --keep-remote` | 登记本地删章，解除该章同步阻塞 |

`apply` 默认最多处理 10 章，审完计划后可显式使用 `--allow-many`。发布新章还须显式允许创建。每章提交后均核对管理页的章名和状态，草稿按服务器内容回读。提交后若状态未能确认，先核对后台实际结果，再认领或重试。

可选的 `install-hook --confirm-publish` 会配置 Git 提交后自动同步。适合已在本书验证过草稿、提交和 AI 声明的项目。普通接入使用命令行预览或手动同步。

## 本地测试

```powershell
python -B -m unittest discover -v
```
