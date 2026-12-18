# OneBrain

让 KiraAI 在不同会话间延续最近的对话。例如在 QQ 私聊里给猫起了名字，切换到 Telegram 后，AI 仍能看到之前的提问和自己的回答。

**隐私提示**　同组共享是双向的。AI 可能在回复中提及其他会话的内容。请只绑定可以互相分享信息的会话，尤其注意私聊和群聊混用的情况。

## 安装与使用

在 KiraAI 根目录执行以下命令。已安装 OneBrain 的用户请直接更新原插件，避免重复加载。

```sh
git clone https://github.com/xxynet/kira-ai-plugin-onebrain.git data/plugins/kira-ai-plugin-onebrain
```

1. 重启 KiraAI，打开 WebUI 的「会话绑定」。
2. 新建绑定组，选择至少两个已有会话并保存。每个会话只能加入一个组。
3. 在一个会话中发消息，等 AI 回复后，换到同组另一个会话继续聊。

## 同步规则

- 仅同步绑定后收到的新消息和常规 IM 流程中已成功发送、已归档的 AI 回复。副本带有来源标记，不会转发到其他平台，也不会触发额外推理。
- 跨会话记录写入近期上下文的 `user` 块，保留本地 AI 的原始 XML 回复格式。非文本元素使用文本表示。
- 默认每块最多 3 条记录、10,000 个字符。用户消息和每段 AI 回复分别计数。任一上限放不下新记录时另开一块，旧块由 KiraAI 按会话历史设置裁剪。单条超长记录会截短。
- 在「同步上限」中可调整所有绑定组的限制。修改上限或解绑不会清除已写入的副本。
- 绑定及上限配置存放在 `data/plugin_data/kira-ai-plugin-onebrain/groups.json`。

## 测试

在已安装测试依赖的 KiraAI 环境中，从 KiraAI 根目录运行以下命令。

```sh
python -m pytest data/plugins/kira-ai-plugin-onebrain/tests -q
```
