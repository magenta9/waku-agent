# Keep personal assistant memory across Waku installations

The first personal T3 Code deployment will use a Supabase Free project for the facts and preferences Waku extracts from conversations. After reinstalling Waku, the user can reconnect to the same project and ask about a saved preference in a new thread. Waku already provides a [Supabase fact store](../../waku/memory/semantic/supabase_store.py) for this purpose.

The local deployment uses MiniMax’s China endpoint for chat and automatic memory extraction. Both use `MiniMax-M3`. On this Mac, Ollama runs `qwen3-embedding:4b` locally. Waku requests 1,536 dimensions for each fact and each search. The [personal memory schema](../../sql/init_personal_memory.sql) grants access to Waku’s server key. Apply it once to a new project. Apply the [project scope migration](../../sql/scope_personal_facts.sql) to both new and existing personal projects before enabling `WAKU_PERSONAL_MEMORY=1`. Older facts retain their original content and an unknown project scope. Apply the [transcript migration](../../sql/project_transcripts.sql) and set `WAKU_TRANSCRIPT_ARCHIVE=1` with local Ollama embeddings for 30-day conversation recall and scheduled cleanup.

Waku will keep a remote copy of each user message and assistant reply for 30 days by default to limit external storage use. The [retention migration](../../sql/transcript_retention.sql) stores the active period in Supabase. The user can change it in chat or with `waku config retention`. T3 Code manages its own thread history. Extracted facts survive the expiry of their source messages.

Waku will recall project decisions across threads in the same project and personal preferences across projects. To verify recovery, connect a fresh Waku installation to the same Supabase project, start a new T3 thread and ask about a decision and a preference saved before the reinstall. This check can run with an empty T3 sidebar.

Waku identifies a project by its Git repository. Branches, worktrees and clones of the same repository share project memory across machines. A fork has its own project memory. Personal preferences remain available outside a Git repository.

When project memory cannot answer a question, Waku will search the same project's retained messages and replies. Once those messages expire, Waku can answer only the parts supported by surviving memory. An explicit correction takes effect immediately. Reprocessing an older message must preserve the correction. Waku can describe a former preference when the user asks about its history and evidence survives.

When the user asks Waku to forget a preference, Waku will remove it from long-term memory and exclude the relevant parts of earlier exchanges from retrieval and future extraction. The remote transcript will retain its normal expiry date.

Shortening the retention period also affects existing remote messages. Waku will show how many messages it expects to remove and ask for confirmation before applying the shorter period. Extending the period takes effect immediately. Both changes preserve extracted long-term memories.

When Supabase is unavailable and the chat model is reachable, Waku should continue the conversation and show which writes are pending. When the connection returns, Waku should sync pending changes once and skip expired transcript entries. The first release covers chat, memory and recall after reinstall. Proactive reminders belong to a later release.

In the first release, Waku answers from conversation and memory by default. It reads repository files when the user requests a repository lookup. The user chooses a coding agent in T3 Code for file edits and project commands.
