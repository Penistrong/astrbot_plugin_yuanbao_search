# astrbot_plugin_yuanbao_search

基于[腾讯云元宝搜索（Tencent Yuanbao Search / SearchPro）](https://cloud.tencent.com/document/product/1806/121811)的 AstrBot 独立联网搜索插件。

无需修改 AstrBot 核心源码即可为大模型提供联网搜索能力，随 AstrBot 升级零冲突。

## 功能特性

- **零额外依赖、纯异步实现**：使用 Python 标准库实现腾讯云 API 3.0 `TC3-HMAC-SHA256` 签名，直接通过 AstrBot 内置 `aiohttp` 异步请求 `wsa.tencentcloudapi.com`（`Action=SearchPro`，`Version=2025-05-08`），不阻塞事件循环。
- **多密钥轮询与自动故障转移**：除主密钥外，可在 WebUI 添加多组备用 `SecretId / SecretKey`（支持 STS 临时 `Token`），遇到鉴权失败、限流（429 / `RequestLimitExceeded`）或资源不可用时自动切换下一组密钥重试，日志与错误信息全程自动脱敏。
- **版本自适应（极速 / 标准 / 旗舰）**：
  - 支持手动指定 `lite` / `standard` / `flagship`，或使用默认的 `auto` 模式；
  - `auto` 模式下首次收到响应后自动记住账号版本；若遇到版本不支持的高级参数返回 `InvalidParameter`，会自动降级重试，避免误配导致搜索失败。
- **完整映射 `SearchPro` 高级参数**：
  - `mode`：公开网页（`0`）、优质权威垂直信源（`1`）、混合结果（`2`）
  - `industry`：垂直领域过滤（`gov` / `news` / `acad` / `finance`）
  - `site`：单域名限定（如 `zhihu.com`）或排除域名（如 `exclude:qq.com|sohu.com`，最多 5 个）
  - `freshness`：时效范围（`d[1-30]` / `m[1-12]` / `y[1-5]` / `YYYY-MM-DD` / `YYYY-MM-DD,YYYY-MM-DD`）
  - `open_summary` & `deeplinks`：旗舰版模型友好摘要与附件子链
- **按会话 UMO 精细路由**：通过 `@filter.on_llm_request` Hook 支持全部生效 / 白名单 / 黑名单（支持通配符如 `SnowLuma:*:*`），并可选择在生效会话中自动屏蔽 AstrBot 内置的 `web_search_*` 工具，避免大模型混淆多个搜索工具。
- **内置管理员测试命令**：通过 `/yuanbao status` 和 `/yuanbao test <关键词>` 快速验收配置与连通性。

## 安装方式

### 方式一：AstrBot WebUI 插件市场 / Git 安装

1. 打开 AstrBot WebUI → **插件** → **安装插件**，输入本仓库地址：
   `https://github.com/Penistrong/astrbot_plugin_yuanbao_search`
2. 安装完成后进入插件配置页填写腾讯云 `SecretId` 与 `SecretKey`。
3. 如不想与内置搜索工具重复，可在 AstrBot「配置文件 → 网页搜索」关闭内置网页搜索，或开启本插件的「自动屏蔽 AstrBot 内置网页搜索工具」。

### 方式二：手动放置

```bash
cd /path/to/AstrBot/data/plugins
git clone https://github.com/Penistrong/astrbot_plugin_yuanbao_search.git
```

重启或重载插件即可生效。

## 前置准备

1. 在腾讯云控制台开通 **元宝搜索（wsa）** 服务。
2. 前往[腾讯云访问管理（CAM）API 密钥管理](https://console.cloud.tencent.com/cam/capi)获取 `SecretId` 和 `SecretKey`（建议使用最小权限子账号）。

## 指令说明（仅管理员）

| 指令 | 说明 |
| --- | --- |
| `/yuanbao status` | 查看插件启用状态、脱敏密钥列表、服务版本探测结果及当前会话是否生效 |
| `/yuanbao test <关键词>` | 发起一次实时元宝搜索测试，返回服务版本、`RequestId` 与前 3 条结果 |

## 配置项一览

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `enable` | `true` | 是否启用元宝搜索工具 |
| `secret_id` / `secret_key` | `""` | 主腾讯云 API 密钥（WebUI 默认脱敏遮罩） |
| `extra_credentials` | `[]` | 备用密钥组列表（轮询 + 故障转移，可选填 STS Token） |
| `edition` | `auto` | 服务版本：`auto` / `lite` / `standard` / `flagship` |
| `default_mode` | `2` | 默认信源模式：`0` 公开网页 / `1` 权威垂直 / `2` 混合 |
| `default_cnt` | `10` | 默认 API 返回条数档位：`10/20/30/40/50` |
| `default_max_results` | `8` | 默认回传给大模型的最大条数 |
| `max_snippet_chars` | `600` | 单条结果摘要截断上限（字符数） |
| `enable_open_summary` | `false` | 默认启用 `Switch=open_summary`（仅旗舰版） |
| `enable_deeplinks` | `false` | 默认返回附件子链 `Deeplinks`（仅旗舰版） |
| `include_pics` | `false` | 是否在工具返回中附带文章配图信息 |
| `tool_name` | `web_search_yuanbao` | 注册给大模型的工具名称（修改后需重载插件） |
| `override_builtin_web_search` | `false` | 在生效会话中自动移除内置 `web_search_*` 工具 |
| `session_filter_mode` | `all` | 会话过滤模式：`all` / `whitelist` / `blacklist` |
| `session_umos` | `[]` | 会话 UMO 名单（支持 WebUI 选择器及通配符如 `SnowLuma:*:*`） |
| `endpoint` | `wsa.tencentcloudapi.com` | 腾讯云元宝搜索 API 域名 |
| `timeout_seconds` | `20` | 单次请求超时时间（秒） |
| `proxy` | `""` | 可选代理地址（留空使用系统环境变量） |

## 本地测试

```bash
uv run --with pytest --with pytest-asyncio --with aiohttp --with pydantic --with jsonschema pytest
```

## License

MIT
