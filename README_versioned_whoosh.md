# versioned_whoosh — 可换版的 Whoosh 维修资料库

把一个已有的 Whoosh 磁盘索引接入一个**可换规则版本**的资料库。资料库对正文
字段的搜索规则（分析器）可以在线切换：切换后，存量手册与新增手册按**同一种
含义**被搜到——不会再出现"同一索引里一半文档按旧规则切词、一半按新规则切词"
的混合状态（即题目中 `MS-19` 被拆开、短语 `"MS-19 meter"` 只能命中新文档的
问题）。

## 目录

- `versioned_whoosh/` — 库本体（`Library` 是唯一逻辑入口）
- `versioned_whoosh_tests/` — 测试套件（unittest，含子进程崩溃恢复测试）
- `examples/ms19_demo.py` — 重现题目 MS-19 场景的演示

## 运行前提

使用工作区自带的 Whoosh 源码树（`/workspace/src`）。该树在 Python 3.11 下有
三处损坏，已做了最小修复（均为一行导入修正）：

| 文件 | 修复 |
| --- | --- |
| `src/whoosh/reading.py` | `from cached_property import cached_property` → `from functools import cached_property` |
| `src/whoosh/filedb/filewriting.py` | `from build.lib.whoosh.support import unicode` → `from whoosh.compat import text_type as unicode` |
| `src/whoosh/filedb/filepostings.py` | `from whoosh.support import unicode` → `from whoosh.compat import text_type as unicode` |

运行测试与演示：

```bash
PYTHONPATH=/workspace/src:/workspace python3 -m unittest discover -s /workspace/versioned_whoosh_tests -t /workspace
PYTHONPATH=/workspace/src:/workspace python3 /workspace/examples/ms19_demo.py
```

## API 一览

```python
from versioned_whoosh import Library

# 建库 / 接管已有 Whoosh 索引 / 重开（自动崩溃恢复）
lib = Library.create(root, analyzer, version="v1")
lib = Library.adopt(root, existing_whoosh_dir, version="v1")
lib = Library.open(root)

# 录入：增、改、删，每批一次提交
seq = lib.commit([("add", "manuals/001", "MS-19 meter"),
                  ("update", "manuals/002", "MS 20 gauge"),
                  ("delete", "manuals/003")])
lib.add(doc_id, body); lib.update(doc_id, body); lib.delete(doc_id)
with lib.batch() as b:            # 上下文管理器收集一批
    b.add("a", "body a"); b.delete("b")

# 换版：提交新版本号 + 可持久化（可 pickle）的 Whoosh 分析器
ok = lib.switch_version("v2-hyphen", analyzer)   # True=成功；False=已有另一场换版在进行

# 搜索：打开读视图（固定一份完整已提交内容及其规则版本）
with lib.open_view() as view:
    view.version                   # 该视图使用的规则版本
    view.seq                       # 该视图钉住的提交序号
    r = view.search("MS-19")       # 单词
    r = view.search('"MS-19 meter"')  # 带引号短语
    r.version                      # 结果给出规则版本
    for hit in r.hits:             # 命中的文档编号和正文
        hit.doc_id, hit.body

# 维护
lib.merge()        # 合并当前代索引段（optimize）
lib.checkpoint()   # 截断 WAL（元状态已覆盖日志内容时）
lib.close()        # 关库；已打开的视图不受影响
```

文档模型固定为：稳定且唯一的字符串 `doc_id`（唯一、存储），以及一个保存原文
的可搜索正文 `body`（存储、带分析器）。字段名可在 `create`/`adopt` 时指定。

## 设计

### 磁盘布局

```
root/
  meta.json        已提交元状态：seq、当前代 gen、规则版本、字段名（临时文件+rename 原子写）
  wal.log          预写日志：每行一条 JSON 记录（batch / switch_begin / switch_commit）
  gen_<N>/         每个规则一代一个独立的 Whoosh 索引目录（含 analyzer.pkl 存档）
  snapshots/       读视图的私有快照目录（硬链接复制）
  library.lock     进程级 flock，防止同一资料库被打开两次（进程死亡自动释放）
```

### 提交（录入）

`commit` 在写锁内依次：① 向 WAL 追加 batch 记录并 fsync；② 应用到当前代的
Whoosh 索引并提交；③ 若换版进行中，把该批追加到换版追赶队列；④ 推进
`meta.seq` 并原子写 meta。WAL ⊇ 索引 ⊇ meta 的持久化顺序使恢复时只需从
`meta.seq` 之后重放；重放用"先按 doc_id 删、再增"的幂等方式，重复应用无害。
同一批内同一文档的多个操作按"最后操作生效"折叠，批作为整体对新视图原子可见。

### 读视图（搜索）

`open_view` 在写锁内把当前代目录**硬链接复制**为私有快照，再在快照上打开
Whoosh searcher。Whoosh 的段文件不可变、TOC 经临时文件原子替换，因此快照是
稳定的时点拷贝：之后的提交、换版、段合并、甚至旧代目录被删除，都不影响已
打开的视图。视图的命中 = 用该代分析器对同一份可见文档**全新建一份普通
Whoosh 索引**的命中集合（分数与顺序不要求一致）。

### 换版

1. 校验版本号与分析器（必须可 pickle）；同一时刻只处理一场换版，并发请求
   返回 False。
2. 临界区内写 `switch_begin` 日志、创建新代目录（新分析器）、对当前代拍快照。
3. **临界区外**用快照做全量重建索引——此阶段写入者照常提交（追加到追赶队列）。
4. 追赶：把换版期间提交的批重放到新代（按批合并成最终状态后幂等应用）。
5. 切换：短暂持锁，排干队列尾部、提交新代索引、写 `switch_commit` 日志、
   原子更新 meta（gen、版本），此后新视图一律用新规则；旧代目录随后删除。

换版生效前，新视图仍用旧规则且能读到当时已确认的修改；生效后新视图一律用
新规则，包含此前已确认的全部增改删（不漏收、不找回已删手册、不留旧词命中）。
与换版交错的一批写入只按一个完整提交顺序出现：每批要么整体属于旧代（换版
生效前确认），要么整体进入新代（生效后确认），绝不部分按旧版、部分按新版。

### 崩溃恢复（`Library.open`）

1. 读 `meta.json`；读 WAL，截断撕裂的日志尾（未以换行结尾或 JSON 不完整的
   最后一条记录）。
2. 重放 `seq > meta.seq` 的批（幂等）；应用已写日志但 meta 未及的
   `switch_commit`（新代目录完整时）——已确认的换版不回退；随后立即写回
   meta 并 fsync 当前代目录。
3. 删除当前代以外的所有代目录（未确认的换版整体作废，可重新发起）、残留的
   视图快照、TOC 临时文件与写入器临时目录。
4. 截断 WAL、打开当前代索引并自检；此后可继续录入、搜索、合并段。

Whoosh 自身的段文件不可变、TOC 原子替换，崩溃留下的部分段文件不被任何 TOC
引用、自然被忽略并在下次提交时清理；fcntl 写锁随进程死亡自动释放，无残留锁。

## 语义保证（与需求逐条对应）

- 视图打开即固定一份完整已提交内容及其规则版本；已打开的视图保留原有命中
  与正文（`TestViewPinning`）。
- 换版生效前新视图用旧规则读新内容；生效后一律新规则且包含全部已确认修改
  （`TestSwitch`、`TestMS19Scenario`）。
- 视图命中集合 = 同版本规则全新普通 Whoosh 索引的命中集合
  （`TestFreshIndexEquivalence`，随机增删改 + 换版全程比对）。
- 换版耗时/停顿时写入者照常提交、新视图照常打开；旧视图不阻止换版生效；
  多写入者、多时点视图与段合并交错时合法读写不因换版失败
  （`TestSwitch`、`TestMerge`、`TestConcurrency`）。
- 崩溃后：已确认的文档变更与规则换版不回退；来不及应答的提交/换版恢复后
  可有完整效果也可无效果；残缺写入不可见；恢复出的版本、正文、单词与短语
  命中对应同一个完整状态；未确认的换版可重新发起（`TestRecovery`，子进程
  `os._exit` 模拟断电点，含 WAL 已写/索引未写、switch_commit 已写/meta 未写
  两个精确崩溃点）。

## 已知边界

- 单进程单开（进程内注册表 + flock 双重防止重复打开）；不支持多进程同时写。
- 视图快照为硬链接复制，打开视图 O(目录项数)；关闭视图即释放。
- 换版期间写入吞吐不受影响，切换临界区只排干尾部队列，通常很短。
- 每次提交都会 fsync WAL 与 meta，并 fsync 当前代目录（掉电级持久性；进程
  崩溃仅靠页缓存即可）。
