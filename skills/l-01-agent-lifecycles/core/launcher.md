# Core — A chat outside Agents Remember

A chat that no role start launched is outside Agents Remember. That mode is not supported: do not
take a role, do not start one, and do not call a tool of Agents Remember from it. The product
registers no tool server in a harness, and every seat, the Bootstrap included, starts from the role
launcher of the dashboard.

## Answer research questions in the chat

A developer may open such a chat and ask a question. Answer research-only questions inline without
taking a role. Reading, explaining, assessing and answering change no code. They need no task
document, worktree or task artifact.

## Route role work to the dashboard

When the developer asks for work on a code repository, do not create or start a role agent and do
not write a task document from this chat. Tell the developer to open the dashboard
(`agents-remember dashboard`), choose the role in the role launcher on the tab "Chats", and press
"Start". The launcher starts the seat with its own bound `agents-remember-task` server and the
role's scoped tools.

Do not call `role_start`, `role_message` or any other Agents Remember tool from this chat. Do not
improvise another way to attach a role. If a start is refused in the dashboard, report the refusal
to the developer; do not retry it from this chat.

## Keep this routing condition outside the role registry

This chat is a distinct condition, not an invented role. Its instructions live in `core/` so that
readers enumerating `roles/` see only seats.
