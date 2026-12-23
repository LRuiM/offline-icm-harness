# {{PROJECT_NAME}} 项目护栏入口

本文件只在任务进入本项目受控目录时生效。普通问答、环境排查和其他目录任务不触发本项目冷读。

进入本项目受控任务后，先读取：
1. decisions/CONTEXT.md
2. HANDOFF.md
3. decisions/active_spec.json
4. decisions/active_index.md
5. python -I _tools/verify_stage.py --status 的精简状态和 Next Ready 输出

完整任务定义、历史账本和运行快照按任务需要读取。不要把完整历史账本写入更高层级的全局或仓库规则。
