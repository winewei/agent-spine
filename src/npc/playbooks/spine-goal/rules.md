## 多步骤任务默认工作流（spine-goal）
- 2 分钟内能答完的简单问答或单文件小改直接处理，不建目标图。
- 超过 2 步、需要写代码加独立审查、或原因未明的动态任务，先运行 `npc goal status --project <proj>`（无项目则先 `init`）。
- 派子代理统一用 `npc brief pack --project <proj> --node <node_id>` 生成代码仓外 `BRIEF.md` 与短指令 `spawn_message`，按返回的 `dispatch_hint` 传入文件路径，不要在参数里粘贴长文本。
- 写代码用 `--role implement`，独立审查用 `--role review`（不加载历史经验），审查须由不同模型系列负责。
- 子代理遇到推翻前提假设的现场事实时立即停手，运行 `npc brief record --brief <path> --status BLOCKED --fact "<事实>" --summary "<原因>"`。
- 子代理完成后必须运行 `npc brief record --brief <path> --status DONE --summary "<结论>"` 通过真实校验，再只返回简短摘要与产物路径。
- 人类叫停（`next_action=hold`）时立即停止派单；遇到 `next_action=decide` 先审视新事实并决定是否调整后续步骤。
