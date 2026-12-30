# wayback2wacz 设计说明

## 模块
- client.py：CDX 查询、原始存档下载、错误分类与退避
- store.py：SQLite 任务状态，去重与筛选
- warcout.py：写 WARC，续传时对齐 WARC 与数据库
- assets.py：提取标题和素材链接
- job.py：列出存档、并发下载
- package.py：索引、页面列表、WACZ 打包
- cli.py：命令行

## 已实测的 Wayback 行为（2026-12-27）
- 真实存档的响应带 `memento-datetime`；没有它的响应来自 Wayback 自身。
- “Temporarily Offline” 页面会偶发，几分钟后同样的查询恢复正常，必须重试且不能入档。
- 请求过快后会直接拒绝连接；间隔 1 秒时，素材密集的页面仍会触发。
  被拒绝后至少等 60 秒，并把间隔翻倍（最多 8 秒）。
- 没有存档：404，且无 `memento-datetime`。
- 跳转到别的时间点：302 + `x-archive-redirect-reason`，无 `memento-datetime`。
  目标的网址也可能变（http://iana.org/ -> http://www.iana.org/），应按实际网址和时间入档。

## 设计决定
- 状态目录 `<输出>.state/`：state.db + archive/data-NNNNN.warc.gz。先写 WARC，再提交
  offset/length；续传时截掉 WARC 多出的部分，数据库多出的记录重新下载。全部成功后才删除状态目录。
- SQLite 用 WAL + synchronous=NORMAL：机械硬盘上逐条落盘每次约 0.2 秒。
- 去重用唯一键：none / digest / daily / monthly / yearly，保留最早一份。
- latest 取每个 urlkey 最新的 200，没有才取其他；CDX 按 urlkey、时间排序，逐批归并，跨批的那一行存在 meta.carry。
- 预计大小 = 选中行的 CDX length 之和，存在 meta.estimate；revisit 的 length 只是引用记录的大小，改用首次存档的。
- CDX 的 warc/revisit 行状态码为 "-"，按同 urlkey 同 digest 的前一行补全 MIME 和状态，再筛选。
- 索引直接由 SQLite 按 urlkey、时间排序生成（surt.surt 计算 urlkey），不用 cdxj-indexer：
  它在 Windows 上用系统编码和 CRLF 写临时文件。测试里拿它做对照（它会多出一条 warcinfo）。
- 索引格式同 py-wacz：indexes/index.cdx.gz（每 300 行一个 gzip 块，STORE）+ indexes/index.idx。
- --pack-only 用一个 SQLite 读事务固定住当时的状态，每个 WARC 只复制到最后一条已提交记录为止，
  所以任务运行中也能打包。
- archive/ 必须 STORE；先写 .part 再改名。
- 素材：按“网址 + 年月”去重，请求离页面时间最近的存档；CSS 和 iframe 递归，最多 3 层。
- 失败清单写到 `<输出>.failures.csv`；有失败时退出码为 3（只缺素材不算）。
- 官方 `wacz validate` 按 "/" 拆路径，在 Windows 上需要兼容处理，见 tests/test_export.py。
