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
- 可把逐机设置写在同目录的 `fanqie_sync_config.local.json`，其中同名设置优先。
- 在小说仓库的忽略规则中加入 `/.fanqie-sync/` 和 `/fanqie_sync_config.local.json`。默认情况下，浏览器登录态、同步状态、计划和截图都在本书的 `.fanqie-sync/`。

从小说根目录执行以下命令。配置也可用 `--config` 指定。

```powershell
python -B -X utf8 fanqie-sync-tools/fanqie_sync.py plan --no-write
python -m pip install -r fanqie-sync-tools/requirements-fanqie-sync.txt
python -B -X utf8 fanqie-sync-tools/fanqie_sync.py login
python -B -X utf8 fanqie-sync-tools/fanqie_sync.py check
```

`plan` 只读取本地稿件。首次运行会汇总缺少同步记录的章号。为已同步旧项目迁移时，可以将 `baseline_ref` 设为已人工核对的 Git 提交。日常差异以逐章同步记录为准。`--no-write` 仅打印计划。

同步和稿件检测会在读目录时记下各卷和草稿箱的实际页码。随后优先跳到记录的页，也可用当前页的章号顺序估算落点。跳页通过后台的数字页码和五页跳转控件完成，并等实际章节列表返回。遇到改序、跳号或估算失准时，会核对其余页面再判断章节是否存在。

Windows 默认使用专用 Edge 目录，可把 `browser.channel` 改为已安装的 `chrome`。其他系统可安装 Playwright Chromium。登录在专用窗口扫码或完成平台提示。可在配置中显式选择 `browser.mode: "cdp"` 使用已有 Chromium 调试会话。 [Playwright 浏览器配置](https://playwright.dev/python/docs/api/class-browsertype#browser-type-launch-persistent-context)

## 同步章节

以下以 `python fanqie-sync-tools/fanqie_sync.py` 为命令前缀。

同步和稿件检测默认最多使用 3 个工作标签页，共用一次登录。每页处理各自的章节，回读确认后逐章保存进度。已有章节修订和已有草稿可并行。带章号的新建操作按章号依次处理。`sync`、`apply` 和稿件检测支持 `--jobs 1` 单页运行。也可在逐书配置中设置 `browser.parallel_pages`，支持 1 到 4 页。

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

提交章节时，工具在最终确认弹窗自动将 AI 创作声明设为「否」。

可选的 `install-hook --confirm-publish` 会配置 Git 提交后自动同步。适合已在本书验证过草稿和提交效果的项目。普通接入使用命令行预览或手动同步。

## 稿件风险检测

`fanqie_risk_check.py` 使用同一份逐书配置和浏览器登录态，进入编辑器的「风险提示」，通过「开启检测」取得番茄的结果。直接运行会先选择全部、范围或章号。默认按章名及可提交正文的指纹判断是否需要检测，新章、内容变更、失败和中断的章节会加入待检测。输入 `R` 或传 `--recheck` 可复检所选章节。

```powershell
python -B -X utf8 fanqie-sync-tools/fanqie_risk_check.py
python -B -X utf8 fanqie-sync-tools/fanqie_risk_check.py --all --plan
python -B -X utf8 fanqie-sync-tools/fanqie_risk_check.py --range 12-25 --jobs 3
python -B -X utf8 fanqie-sync-tools/fanqie_risk_check.py --chapters 3,8,19 --recheck
python -B -X utf8 fanqie-sync-tools/fanqie_risk_check.py --report-only
```

检测优先使用标题和正文都与本地一致的后台版本。如果后台暂无该版本，或本章检测次数已用完，程序会用仅供检测的临时草稿。每页在写入前分别登记临时稿，保存后从服务器回读，检测结束用书号、草稿 ID、标题及内容核对身份再回收。中断后会优先逐条回收登记的草稿。遇到平台批量错误时暂停派发，已经开始的章节完成后照常保存结果。[番茄风险提示说明](https://fanqienovel.com/writer/zone/article/7553258797649625113)

默认从 `.fanqie-sync/risk-check/书号/report.md` 查看当前稿件的风险类型、番茄提示片段、本地完整段落及行号。位置重复时保留候选，无法定位时保留番茄的原提示。逐章成功结果和失败原因写入同目录的 `state.json`。成功复检会替换该章的上一份结果，已消失的风险从当期报告移除。旧版本、未检测及未完成的章节在报告内列为待检测。报告随运行更新，`--report-only` 可在本地稿件有变化后重新生成。

## 本地测试

```powershell
python -B -m unittest discover -v
```
