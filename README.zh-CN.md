# remote-perfetto

在本地浏览器里打开**远程机器上**的 PyTorch profiler trace，不用把 trace 下载到本地，
只需要转发**一个**端口。

[English](README.md)

一个 rank 的 PyTorch profile 动辄 60 MB（gzip 后），整个 run 合起来上 GB。常见的两条路
都不好走：要么 `scp` 把每个 rank 拷到笔记本上才能看，要么丢给 `ui.perfetto.dev` ——
它在浏览器里解析，撞到 ~2 GB 的 WASM 上限就没法继续了。

这个工具让 trace 待在原地。持有 trace 的机器用原生程序解析，浏览器只和它交换查询 RPC：

```
浏览器  ──HTTP + WebSocket──>  perfetto_server.py  ──localhost──>  trace_processor  ──>  磁盘
            （只有查询）           （单端口）           （每实例一个）        （trace 本体）
```

所以 1.5 GB 的 trace 一个字节都不过网线，解析不受浏览器限制，而且全部走你本来就转发的那一个
端口。这本质上就是 Perfetto 官方的
[大 trace](https://perfetto.dev/docs/visualization/large-traces) 方案，外面包了一层
帮你挑 trace、管进程的服务。

## 有什么

| URL | 是什么 |
| --- | --- |
| `http://localhost:9001/` | trace 浏览器：把磁盘上的 trace 按目录树列出来 |
| `http://localhost:9001/<instance>` | 一个 Perfetto UI，trace 已经通过 RPC 加载好了 |

**trace 浏览器**：目录是独立的一行，勾一下就选中这个 run 下面所有 rank；文件名里的数字按
数值排序（`rank-2` 在 `rank-10` 前面，而不是后面）。搜索时会自动展开命中的目录。每行末尾的
箭头可以下载这个 trace —— 这是唯一会把 trace 字节传给浏览器的路径，而且只在你主动点的时候。

**单个还是多个**：勾选多个 trace 后有两个选择：

- **Launch separate instances** —— 每个 trace 一个独立实例，各开一个页面，各有自己的
  `trace_processor`。
- **Merge into one timeline** —— 所有 trace 合到同一个实例里，各个 rank 在同一条时间轴上
  对齐，方便横向对比。

**实例自己会照顾自己**：按需拉起，服务重启后不丢；空闲超时（默认 2 小时）会被回收，下次访问
自动重新拉起。`trace_processor` 就绪之前页面显示 `parsing trace...`，新建的实例也要等到这时
才会自动打开标签页——trace 还在解析时 Perfetto 是打不开的。trace 读不了的时候不会开标签页，
而是直接把原因显示出来，比如写到一半被杀掉的 profile 会报
`GZIP stream incomplete, trace is likely corrupt`。

**页面打开得快**，这一点在通过隧道访问时特别重要：

| 原来的开销 | 现在 |
| --- | --- |
| 每次打开都传 13 MB 的 `frontend_bundle.js` | gzip 到 ~2.6 MB，并且带 ETag，重复访问直接 304 |
| 还要下载并编译 13 MB 的 `trace_processor.wasm` | 完全不下载：查询都由本机的 `trace_processor` 回答 |
| ~85 个默认插件，每个都在 trace 加载时跑自己的查询 | 精简到 torch profile 真正用得上的 ~23 个 |

## 环境要求

- Linux x86-64，需要 `git`、`python3` >= 3.8，以及大约 12 GB 磁盘（放上游代码和构建产物）。
- 服务端本身只有一个文件，只用 Python 标准库。

## 安装

```bash
git clone https://github.com/YangWang92/remote-perfetto.git
cd remote-perfetto
scripts/setup.sh
```

`scripts/setup.sh` 会把固定版本的上游 Perfetto 拉到 `third_party/perfetto`，打上
same-origin RPC 补丁，装好上游的构建依赖，然后构建服务需要的两个产物。已经存在的步骤会自动
跳过，所以重复执行代价很低：

```bash
scripts/setup.sh --force        # 强制重新构建 UI 和 trace_processor
scripts/setup.sh --skip-tp      # 只构建 UI
scripts/setup.sh --jobs 32      # 限制 ninja 的并行度
NPM_REGISTRY=https://registry.npmmirror.com scripts/setup.sh   # npmjs.org 不通时
```

想手动一步步来，见 [third_party/README.md](third_party/README.md)。

## 运行

```bash
TRACES=/path/to/profiles ./run.sh        # 监听 :9001
PORT=9002 HOST=127.0.0.1 TRACES=/data ./run.sh
```

不想每次都写一遍，可以把本机的配置放进 `local.env`，`run.sh` 会自动加载，且不会进版本库：

```bash
echo 'TRACES=/data/profiles' > local.env
./run.sh
```

`run.sh` 只是薄薄一层包装，`perfetto_server.py` 支持这些参数：

| 参数 | 默认值 | 含义 |
| --- | --- | --- |
| `--traces-root` | `./traces` | 扫描 trace 的目录 |
| `--port` / `--host` | `9001` / `0.0.0.0` | 监听地址 |
| `--dist` | `third_party/perfetto/out/ui/ui/dist` | 构建好的 UI |
| `--trace-processor` | 与 UI 一起构建出来的那个二进制 | 覆盖解析器路径 |
| `--state` | `instances.json` | 实例状态持久化到哪 |
| `--run-dir` | `run/` | 每个实例的日志和合并用的归档 |
| `--idle-timeout` | `2h` | 空闲多久回收 `trace_processor`（`never` 表示不回收） |

会被列出来的是 `.json`、`.json.gz`、`.pftrace`、`.pftrace.gz`、`.perfetto-trace`、
`.pb`、`.pb.gz`、`.trace`、`.trace.gz`、`.gz` 结尾的文件；压缩包
（`.tar`、`.tar.gz`、`.tgz`、`.zip`）不会。

然后转发那一个端口：

```bash
ssh -L 9001:localhost:9001 <host>      # 打开 http://localhost:9001/
```

VS Code dev tunnel 也可以，但要把端口的可见性设成 Public，否则请求会被重定向到登录页。

## 多个 trace 对比

合并是原生做的，和
[命令行合并 trace](https://perfetto.dev/docs/analysis/merging-traces) 一样：把选中的
trace 打成一个 TAR 归档，`trace_processor` 把它当成一个 trace 导入。每个 rank 保留自己的
进程和线程，只要时钟能对应上就会落在同一条时间轴上 —— 同一个 run 的各个 rank 是自动对齐的。

同一个 PyTorch run 的三个 rank 合并后是这样，起点相差约 63 us：

```
"pid","name","slices","first_ts","last_ts"
2329863,"python",2152996,3740735820973610,3740755291765824
2329864,"python",2153004,3740735821005605,3740755305895576
2329865,"python",2153002,3740735821036799,3740755297423854
```

两个注意点。归档是 trace 字节的一份拷贝，所以合并 64 个 60 MB 的 rank 会在 `run/` 下占用
约 4 GB（删掉实例即释放）。另外 Perfetto 是按时钟对齐的，合并**不同时间**录的 run 会让它们
在时间轴上离得很远；那属于回归对比，上游在
[issue 2780](https://github.com/google/perfetto/issues/2780) 里跟踪，本工具不做。

## HTTP 接口

trace 浏览器只是这几个接口之上的薄客户端：

| 路由 | 用途 |
| --- | --- |
| `GET /api/traces` | 磁盘上的 trace，已按自然顺序排好 |
| `GET /api/instances` | 实例及其状态，失败时附带日志尾部 |
| `POST /api/instances` | `{"traces": [...], "merge": bool, "name": "可选"}` |
| `POST /api/instances/delete` | `{"names": [...]}` |
| `GET /api/download?rel=<path>` | 下载一个 trace |
| `* /<instance>/rpc/*` | 转发到该实例的 `trace_processor` |

## 目录结构

```
perfetto_server.py           服务全部逻辑：托管 UI、管理实例、代理 RPC
run.sh                       启动脚本
scripts/setup.sh             一键安装
ui-same-origin-rpc.patch     对上游 UI 的改动
third_party/perfetto.pin     所有产物基于的上游 commit
third_party/README.md        上游用来做什么，以及手动安装步骤
local.env                    本机配置（不进版本库，可选）
```

## 说明

- UI 和 `trace_processor` 共用带版本的 SQL schema，必须来自同一个 commit。两者版本不一致时
  服务启动会告警；拿 main 构建的 UI 配发布版二进制，会在 schema 变过的查询上报错
  （比如 `no such column: module`）。
- 每个实例都在自己的子路径下，这也顺带让 Perfetto UI 跳过 service worker（它在
  `location.pathname != '/'` 时自己退出），所以实例之间互不干扰，也不会被缓存住。
- 每个解析好的 trace 会实打实占内存（三个 1.5 GB 的 trace 合并后约 3.5 GB），看完的实例
  记得删掉。
- 合并归档写成 ustar 格式：`trace_processor` 的 TAR 读取器不认 Python 默认 pax 格式产生的
  扩展头。
- `trace_processor` 只接受 `Origin` 在白名单里的 WebSocket 升级请求，所以代理会把 `Origin`
  改写成启动该实例时指定的固定值。
- 页面上显示的路径会把家目录折叠成 `~`，截图不会带出账号名。注意 Perfetto 自己的状态里仍会
  报告所加载 trace 的完整路径。
- 看 trace 永远不会把它传出去：唯一会读取 trace 字节的路由是 `/api/download`，也就是 trace
  浏览器里那个下载箭头。

## 致谢

这里所有画时间轴、解析 trace 的部分都是
[Perfetto](https://perfetto.dev)（Android Open Source Project，Apache 2.0 许可）。
本仓库提供的是托管它、挑 trace、管进程的那层服务，外加一个小补丁让 UI 能和同源的 RPC 通信。
