# Summit 字体核查与资源边界

核查日期：2026-12-27 / 2026-12-28。本记录区分“使用字体设计”和“把字体文件嵌入网页并分发”。不将免费商用介绍自动视为网页再分发许可。

## JetBrains Mono Bold Italic

- 本项目根目录已有 `JetBrainsMono-BoldItalic.ttf`，name table 标明 JetBrains Mono / Bold Italic，许可字段为 SIL Open Font License 1.1。
- 官方字体介绍：https://www.jetbrains.com/lp/mono/
- 官方仓库：https://github.com/JetBrains/JetBrainsMono
- 官方许可原文：https://github.com/JetBrains/JetBrainsMono/blob/master/OFL.txt
- 本站附带原文：`JetBrainsMono-OFL.txt`。

OFL 允许嵌入及与软件捆绑分发，需保留版权与许可证，不能单独售卖字体，也不能以其他协议重新许可字体。当前按原始 TTF 打包，没有子集化或改名；CSS 字体别名不是修改字体内部名称。品牌 Logo 中英文已轮廓化为 SVG。字体与许可证在构建结果中保持相邻可访问。

## DingTalk JinBuTi / 钉钉进步体

- 本项目根目录已有 `DingTalk JinBuTi.ttf`，name table 字体家族为 DingTalk JinBuTi、样式 Regular；文件没有嵌入可读取的许可文本或许可网址字段。
- 官方来源页：https://page.dingtalk.com/wow/dingtalk/default/dingtalk/y-W5aF3_ZJwzulU0nceIl
- 官方 iconfont 入口：https://www.iconfont.cn/fonts/detail?cnid=clpB5hhpYWUN
- 辅助交叉核查：https://www.maoken.com/freefonts/17473.html
- 辅助交叉核查：https://www.100font.com/thread-337.htm

官方页面在本次文本访问中没有可读取的完整授权正文。第三方整理的声明同时提到免费商用、官方渠道获取，以及不得未经许可上传发布字体文件、不得转换修改等限制；嵌入式应用的许可范围也未明确。故当前不能确认网页自托管和公开再分发已获许可。

当前实施：

1. 不复制该字体到 public，不转换 WOFF2，不子集化，不加入 dist。
2. 仅本机 Vite 开发时以 `fonts.local.css` 请求原始 TTF，端点只接受回环连接，服务默认绑定 127.0.0.1。不得将该开发服务暴露到公网。
3. 生产构建仅声明 `local('DingTalk JinBuTi')` / `local('钉钉进步体')`；本机已安装时使用，否则回退到系统无衬线。构建不会请求开发字体端点。
4. 正式发布前向权利方确认网页嵌入、自托管、再分发、格式转换及应附声明；取得明确许可后再添加公开字体资源。若未获许可，继续 local-only 或另行协商替代字体。

## 其他字体

正文使用系统无衬线，代码与参数使用系统常规等宽字体。仅声明本机字体，不随项目分发系统字体。无第三方字体 CDN 或远程字体请求。

## 非字体资源

根目录森林壁纸仅为灵感来源，不导入应用、不复制 public、不打包。品牌几何标识、等高线与工程预览由本项目原创生成。
