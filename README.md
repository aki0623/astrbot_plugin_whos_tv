# astrbot_plugin_whos_tv

把截图上传到 whos.tv 搜索影片，并把匹配结果返回到聊天。

## 命令

- `whos_search`：和图片一起发送，上传图片并搜索。
- `whos_test_parse`：抓取一个公开结果页，测试解析逻辑是否正常。

如果你的 AstrBot 全局唤醒词是 `koha`，群里直接发：

```text
koha whos_search
```

并在同一条消息里带上截图。

## Cookie

whos.tv 的截图搜索可能需要登录或消耗积分。遇到 401/403、跳登录页、积分不足时，在插件配置里填 `whos_cookie`。

## 返回内容

插件默认返回前 5 条匹配结果，包括：

- whos.tv 结果页
- 影片标题
- 影片链接
- 匹配帧缩略图链接
