# wayback2wacz

把 Wayback Machine 的存档保存为一个 `.wacz` 文件，可以在 [ReplayWeb.page](https://replayweb.page) 里离线浏览。

灵感来自 [wayback2warc](https://pypi.org/project/wayback2warc/)，另外支持直接输出 WACZ、断点续传、失败清单和素材补全。

## 安装

需要 Python 3.11 或更新版本。

```
pip install wayback2wacz
```

## 用法

```
# 整个目录，2015 到 2020 年，每个网址每年留一份
wayback2wacz "example.org/*" -o example.wacz --from 2015 --to 2020 --collapse yearly

# 最新的整站快照：每个网址只取最新的正常存档，来自不同年份的页面拼成一个文件
wayback2wacz "example.org/*" -o latest.wacz --collapse latest --with-assets

# 单个页面，连同它用到的图片、样式和脚本（包括外站的）
wayback2wacz "example.org/post/1" -o post.wacz --with-assets

# 含所有子域名；先看看会下载什么、大概多大
wayback2wacz "*.example.org" -o all.wacz --dry-run
```

常用选项（全部选项见 `wayback2wacz --help`）：

| 选项 | 作用 |
|---|---|
| `--from` / `--to` | 日期范围，如 `2015`、`2015-06`、`2015-06-30` |
| `--mime "image/*"` | 只要某种类型，可重复 |
| `--status 200` | 只要某种状态码，可重复，支持 `"30?"` |
| `--collapse` | 去重：`digest`（内容相同）、`daily`、`monthly`、`yearly` 保留最早一份；`latest` 每个网址只留最新一份 |
| `--with-assets` | 补全页面素材 |
| `--dry-run` | 只列出会下载的存档和预计大小，不下载 |
| `--pack-only` | 不下载，直接打包未完成任务里已有的部分 |
| `--delay` / `--workers` | 请求间隔（默认 1 秒）和并发数（默认 2） |
| `--max-size` | 跳过更大的文件，单位 MB（默认 1024） |

### 关于 `--collapse latest`

- 优先取最新的 200 存档。网站关停后最新的存档往往是 404 或跳到域名停放页，所以只有从没返回过 200 的网址，
  才会取最新的其他存档。
- 域名后来换了主人时，最新的 200 可能是别人的内容；用 `--to` 限定到网站还正常的时候，如 `--to 2018`。
- 各页面来自不同时间，旧页面可能需要旧版的样式和图片；加上 `--with-assets` 会按每个页面的时间补齐。

## 中断和失败

- 进度保存在 `<输出文件>.state/`。中断后**再次运行同一命令**就会继续，全部完成后该目录自动删除。
- 不想等全部下完，可以在原命令后加 `--pack-only`：不下载，直接把已有的部分打包成 `.wacz`，之后仍可继续。
  任务正在运行时，也可以在另一个窗口这样做。如果已经够用，删掉状态目录即可。
- 没取到的存档列在 `<输出文件>.failures.csv`：`failed`（临时错误）和 `skipped`（超过大小上限）
  再次运行会重试；`missing` 表示 Wayback 没有或不提供。
- 请求太快会被 Wayback 暂时拒绝连接。程序会自动等待 60 秒以上再试，并把请求间隔翻倍
  （最多 8 秒）。经常出现就调大 `--delay`，也不要同时运行多个任务。

退出码：0 成功；1 出错；2 参数有误；3 已生成文件但有存档没取到；130 被中断。

## 已知限制

- 预计大小由 Wayback 索引里的压缩后大小相加得出，不含 `--with-assets` 补全的素材。
- 由 JavaScript 动态拼出网址的素材找不到，页面可能缺内容。
- 素材取的是离页面时间最近的存档，可能与页面不是同一天。
- 如果 Wayback 存下的素材本身就是 404，会原样保存，回放时仍然缺图，也不会列入失败清单。
- 老网页自带的弹窗（`window.open`）在 ReplayWeb.page 里可能会取代当前页面，显示“Archived Page Not Found”。
  这是回放器的行为，存档内容没有丢。
- 响应头按 Wayback 提供的信息还原，不保证与当年逐字节一致；不含请求记录。
- 有些旧的跳转记录，Wayback 会直接转到另一份存档，此时保存的是实际拿到的那一份。
- 打包时 WARC 会同时存在于状态目录和输出文件中，需要约两倍的磁盘空间。

## 开发

```
pip install -e ".[dev]"
pytest
```

测试不联网，用内存里的假 Wayback 跑完整流程，并用官方 `wacz` 校验结果、用 `cdxj-indexer` 核对索引。
设计说明见 [DESIGN.md](https://github.com/xmlans/wayback2wacz/blob/main/DESIGN.md)。

## 许可证

[GPL-2.0](https://github.com/xmlans/wayback2wacz/blob/main/LICENSE) 或（由你选择）任何更新版本（`GPL-2.0-or-later`）。
0.1.0 版仅以 GPL-2.0 授权。
