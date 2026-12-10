# soapbot-plugins

soapbot 的社区插件索引。

这个仓库同时放**索引文件**与 `packages/` 下的插件源码（源码用于构建 release 包）。
soapbot 拉索引是为了回答"某个已装插件有没有更新版本"；索引本身不下载、不安装、不批准
任何东西——安装时的 digest 校验、能力逐项批准与本地签名验证都在 soapbot 侧完成。

## 为什么索引不是信任源

一个索引就是别人服务器上的一个 JSON 文件。如果「从索引一键安装」成立，那么篡改这个文件就等于在所有部署上执行任意代码，而安装时那张让人确认能力的批准页会退化成装饰。

所以 soapbot 的分工是：

- **索引负责发现**：有哪些插件、有哪些版本、作者声称它做什么。
- **本地负责信任**：下载、上传、逐项勾选能力、记录 digest。少一步都装不上。
- **签名负责溯源**：`index.sig.json` 是对 `plugins.json` + `plugin_versions.json` 的
  分离签名（Ed25519）。digest 挡住"下载包被换"，签名挡住"索引本身被换"——否则改索引的
  人可以声明自己的 digest，下游检查全部同意。soapbot 侧公钥内嵌、一键安装要求签名有效；
  发现与手工上传不受影响。

`blocked_versions.json` 是唯一的例外方向——索引可以**加**封禁，不能**减**。soapbot 自己也带一份封禁表随版本发布，两份合并使用。

## 文件

| 文件 | 内容 |
| --- | --- |
| `plugins.json` | 插件列表与版本号，soapbot 每次打开插件页会拉这个 |
| `plugin_details.json` | 长描述、能力声明、README 路径。**能力声明由 `packages/*/plugin.yaml` 生成**，`validate_index.py` 会校验两者一致（S-SUP-13） |
| `plugin_versions.json` | 每个版本的发布日期、digest、最低宿主版本、下载地址 |
| `index.sig.json` | 上述两个文件的分离签名（Ed25519，公钥在 soapbot 侧） |
| `blocked_versions.json` | 禁止安装的版本与原因 |
| `archived_plugins.json` | 停止维护的插件 |
| `trusted_developers.json` | 作者显示提示；**soapbot 宿主目前不读取**，也不改变任何安装门槛。若将来消费，必须先给它签名机制 |

**改了 `plugins.json` / `plugin_versions.json` 就必须重新签名**，否则 CI 的
`signature` 任务会红（这是刻意的：签名只在"每次字节变化都重签"时才有意义）。维护者
操作见 [CONTRIBUTING.md](CONTRIBUTING.md) 的签名小节。

## 在 soapbot 里启用

```bash
SOAPBOT_PLUGIN_INDEX_URL=https://raw.githubusercontent.com/Soa4P/soapbot-plugins/main/plugins.json
```

**默认已启用官方索引**：不设 `SOAPBOT_PLUGIN_INDEX_URL` 时，soapbot 每 15 分钟访问
本仓的 `plugins.json`（可用上面的变量指向镜像）。要完全离线，把变量显式设为空串——
那才会退化成"只显示已安装插件"。

拉取有 5 秒超时、15 分钟缓存。索引不可达时插件页显示「无法发现」，已装插件照常工作。

## 提交插件

见 [CONTRIBUTING.md](CONTRIBUTING.md)，版本与发布规则见 [VERSIONING.md](VERSIONING.md)。

本地校验：

```bash
python scripts/validate_index.py
```

## 审核边界

合并一个 PR 意味着格式正确、描述与声明一致、没有明显恶意。它不意味着代码经过安全审计，也不意味着作者可信。装不装、给哪些能力，始终由部署 bot 的人决定。

## 插件源码（packages/）

本仓库的第二个角色：**soapbot 官方插件的源码与改编现场**。`packages/<name>/` 里是
可打包的插件（`plugin.yaml` + `main.py` + README），发布流程见 VERSIONING.md。
外部插件的改编逐仓记录在 [ADAPTATION.md](ADAPTATION.md)——运行时不照搬，功能对照
改编，能力边界逐项核对；soapbot 能力面给不了的，列为待宿主能力而不是绕过。

## 本地校验

```bash
python scripts/validate_index.py
```
