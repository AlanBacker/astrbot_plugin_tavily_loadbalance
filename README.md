# astrbot_plugin_tavily_loadbalance

一个用于替代 AstrBot 自带 Tavily Web Search 的函数工具插件。它不修改 AstrBot 本体代码，注册两个独立工具名：

- `web_search_tavily_lb`
- `tavily_extract_web_page_lb`

## 功能

- 多个 Tavily Key round-robin 轮询。
- 单次请求内每个 Key 最多尝试一次。
- 401、403、429、432、433、500、502、503、504 会自动 failover 到下一个健康 Key。
- 432 会按 `quota_cooldown_seconds` 标记为额度耗尽，默认冷却 86400 秒。
- 400 参数错误不会盲目切 Key，会直接返回简洁错误。
- 日志只显示 Key 后 4 位，不会把完整 Key 返回给 LLM。

## 安装

1. 在 AstrBot WebUI 的插件管理中上传本插件 ZIP。
2. 或者把本目录放到 AstrBot 的 `data/plugins/astrbot_plugin_tavily_loadbalance`。
3. 重载或重启 AstrBot。

## 配置

在插件配置页面填写：

```json
{
  "tavily_keys": [
    "tvly-xxxxxxxxxxxxxxxx-key1",
    "tvly-xxxxxxxxxxxxxxxx-key2"
  ],
  "max_results": 7,
  "search_depth": "basic",
  "cooldown_seconds": 300,
  "quota_cooldown_seconds": 86400,
  "request_timeout": 30,
  "include_favicon": true
}
```

`tavily_keys` 可以填写多个。插件会从下一个健康 Key 开始请求；如果第一个 Key 返回 432 额度耗尽或 429 限流，本次请求会继续尝试下一个 Key。

## 使用

1. 建议关闭 AstrBot 自带 Web Search，避免 LLM 同时看到原版 Tavily 工具和本插件工具。
2. 在人格或工具列表中启用 `web_search_tavily_lb`。
3. 需要网页正文提取时启用 `tavily_extract_web_page_lb`。

本插件不会抢占内置 `web_search_tavily` 或 `tavily_extract_web_page` 名字。

## 返回格式

搜索工具返回与 AstrBot 原版接近的 JSON 字符串：

```json
{
  "results": [
    {
      "title": "...",
      "url": "...",
      "snippet": "...",
      "index": "xxxx.1"
    }
  ]
}
```

网页提取工具返回：

```text
URL: ...
Content: ...
```

## 注意

- 插件使用 `aiohttp` 直接调用 Tavily API，不依赖 Tavily SDK。
- 如果所有 Key 都失败，会返回清晰错误给 LLM，并在日志中记录脱敏后的状态信息。
- Tavily 原始错误不会直接暴露给 LLM。

## 许可证

MIT License

