# VRCForge 1.12.0-next

`1.12-next` 是供改模 benchmark 使用的 Windows x64 本地测试构建。`1.12.0-next` 是构建和 App、Unity Core 配对所用的版本号。正式发布状态以 [GitHub Releases](https://github.com/ayyitong888/VRCForge/releases) 为准。

## Unity 改模与回执

- 场景保存按获批范围落盘，区分目标场景、获批资产和仍未保存的资产。写入用对象身份和要改字段的当前值核对目标。
- 写入回执区分完成、待验证、部分写入和部分恢复。读取结果明确标出分页、截断、缩图及缺页。
- 散装服装文件夹按获批清单导入全部文件，保留目录结构。回执逐个报告未导入的文件，并点名 Unity 会编译的 C# 脚本和会加载的兼容 DLL。
- Core 启动时从实际注册的工具生成目录。损坏的本地写入回执会被隔离，后续写入仍可继续并收到恢复警告。

## Agent、审批与桌面操作

- 同一工程的写入串行执行，排队时可停止或拒绝。无关工程及用于解除弹窗的桌面操作可以继续。
- Windows 电脑操作按应用授权，支持单次和持续授权。按键与输入前核对前台窗口，VRCForge 自身界面由用户操作。
- 签名 Skill 通过现有审批和 checkpoint 执行。`auto` 以独立审查结果为准，缺审查模型时交给用户批准。`roslyn_full_auto` 直接执行符合模式要求的写入。已执行但缺读回的操作会提示先读回。
- 上下文压缩保留用户原话。壳层命令被拦截时，回执说明触发条款及可用的下一步。

## 随包 Skill 和兼容性

- VRChat 衣柜制作 `1.1.37`、Avatar Slime `1.0.4` 改用实时执行目标查询，按当前 Avatar 的 GlobalObjectId 选目标；两个包沿用官方签名身份。
- 外部集成使用 MCP 2.0 (`2026-07-28`)。测试时为同一套 App 和 Unity Core 使用配套文件。
- Windows executables in this benchmark build are not code-signed. Skill archive signatures are verified separately.
