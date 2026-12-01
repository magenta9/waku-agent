# Getting started

Five steps take you from nothing to a Waku that remembers you. Each step ends
with a check, so you know it worked before you move on. Everything runs on your
own machine.

## 1. Install

```bash
pip install waku-agent
```

To read or change the code, clone it instead:

```bash
git clone https://github.com/ShenSeanChen/waku-agent && cd waku-agent
uv venv && uv pip install -e .
```

### Other ways to run it

In a checkout, `uv run waku …` needs no venv activation. Three ways to run it:

| Command | When |
|---|---|
| `uv run waku dashboard` | quick start, zero activation (recommended) |
| `source .venv/bin/activate` → `waku dashboard` | activate once, bare `waku` all session |
| `uv tool install .` → `waku dashboard` | install `waku` **globally**, forever |

**Check:** `waku connections` prints a list of integrations.

## 2. Add one key

```bash
cp .env.example .env
```

Set `WAKU_PROVIDER=` and paste that provider's key. Anthropic is the default;
OpenAI, Gemini, DeepSeek, MiniMax, Kimi, GLM, xAI, OpenRouter, Groq, Amazon
Bedrock, OpenCode Zen and OpenCode Go work the same way. You can also paste a key in the dashboard
later. Either way the key stays in a `.env` on your machine and is never sent
to the browser.

Waku reads a model key from three places, and the first one that has it wins:
environment variables set before Waku starts, the `.env` in the folder you run
Waku from (or the nearest folder above it), and `~/.waku/.env`. A key you paste
in the dashboard goes to the folder's `.env` when there is one, and to
`~/.waku/.env` when there is not, so Waku finds it from any folder. When Waku
finds no key, the dashboard's "Set up Waku" page lists the paths it checked,
and `waku connections` prints the same list under "Model key". A git worktree
does not see the main checkout's `.env`: start Waku in the main checkout, or
copy the key's line into `~/.waku/.env`.

**Check:** run `waku` and say hi. It answers in the terminal.

### Run it on a model on your own computer

Waku needs no key for a model server on your machine. Install
[Ollama](https://ollama.com/download), download a model that can call tools,
and point Waku at it:

```bash
ollama pull qwen3:8b
WAKU_PROVIDER=local waku
```

Your words stay on your machine. With Ollama running at its usual address,
the Models page shows Local as set up without anything typed: Waku asks
`http://localhost:11434/v1/models` whether a server answers, on this computer
only and at most every 30 seconds. `WAKU_LOCAL_PROBE=0` turns that off. LM Studio, llama.cpp's server and vLLM work
the same way: set `WAKU_LOCAL_BASE_URL` to the server's address, for example
`http://localhost:1234/v1` for LM Studio. The model must support tool calls,
because every Waku turn offers tools; `llama3` does not, and the server
refuses the turn.

### Run it on open models in the cloud

Groq and Amazon Bedrock run open-weight models such as gpt-oss-120b and
Qwen3 on their own hardware, and the Models page lists both under "Inference
platforms". Groq reads `GROQ_API_KEY`. Bedrock reads a Bedrock API key from
`AWS_BEARER_TOKEN_BEDROCK`, the variable AWS's own tools read, so a key you
already exported for the AWS CLI works unchanged:

```bash
WAKU_PROVIDER=bedrock waku
```

Bedrock answers from `https://bedrock-mantle.us-east-1.api.aws/v1` by
default. That address lists its models and takes ids without a `-1:0` suffix.
Waku starts on `openai.gpt-oss-120b`; `deepseek.v3.2`, `qwen.qwen3-32b`,
`nvidia.nemotron-super-3-120b` and `mistral.devstral-2-123b` each called a
tool and are one pick away in the Models page. To use a `bedrock-runtime`
address instead, for example
`https://bedrock-runtime.us-west-2.amazonaws.com/openai/v1`, set
`WAKU_BEDROCK_BASE_URL` to it and pick ids with the suffix, such as
`openai.gpt-oss-120b-1:0`. A model has to be
enabled in your AWS account before Bedrock answers for it.

## 3. Open the dashboard

```bash
waku dashboard          # → http://localhost:7777
```

`waku` and `waku dashboard` are two doors into the **same** Waku. The dashboard
is a small web server on your machine (`127.0.0.1`): the browser is the UI, and
the same process runs every turn. Set `TELEGRAM_BOT_TOKEN` and it starts your
Telegram bot too.

**Check:** send a message from the chat dock and watch the Overview diagram
light up as it flows through the harness.

### Chat in T3 Code on macOS

Install the ACP extra alongside the extras you use for memory. For example,
`uv sync --extra acp --extra supabase` installs the local T3 gateway and the
Supabase client in this checkout. Set your model and API key in
`~/.waku/.env`, or in `$WAKU_HOME/.env` if you set `WAKU_HOME`. The
`waku-acp` command starts in Waku's home. If you configured MiniMax in
the checkout's `.env`, copy its model settings and key into the home file
so T3 can use them from any project.

In T3 Code's provider settings, add an ACP provider named Waku. Choose
**Local command** and enter the absolute path to `.venv/bin/waku-acp` in
this checkout. Leave the arguments empty. Select Waku in the main chat and
send your message. Returning to a thread restores its own recent conversation.

### Recall a decision on another Mac

Use a dedicated Supabase project for personal memory. In its SQL editor, apply
the following migrations in order. On an existing private Waku project, start
at the first migration you have not applied. Each script runs once.

1. [Create the private fact store](../sql/init_personal_memory.sql) on a new project.
2. [Add project scopes](../sql/scope_personal_facts.sql). Existing facts keep their content and have an unknown project.
3. [Create the transcript archive and expiry job](../sql/project_transcripts.sql).
4. [Add the transcript retention policy](../sql/transcript_retention.sql).
5. [Track preference corrections](../sql/preference_corrections.sql).
6. [Enable selective forgetting](../sql/forget_personal_preference.sql).
7. [Enable offline recovery](../sql/restore_personal_transcripts.sql).
8. [Apply forgetting to preference history and saved project decisions](../sql/atomic_preference_forgetting.sql).

On each Mac, set `WAKU_SEMANTIC_STORE=supabase`, `WAKU_PERSONAL_MEMORY=1`,
`SUPABASE_URL` and `SUPABASE_SERVICE_KEY` in Waku's home configuration.
For local embeddings, run `ollama pull qwen3-embedding:4b` and set
`WAKU_OLLAMA_EMBED_MODEL=qwen3-embedding:4b`.

Tell Waku what you decided in a repository and why. In a new T3 thread on
the other Mac, open a clone with the same Git origin and ask for the reason.
Branches and linked worktrees share decisions. A fork with a different origin
has its own decisions. Waku follows local clone paths to the source repository.
Without an origin, reinstalling Waku on the same machine preserves access
through the original Git directory. Set a shared Git origin to recall decisions
on a different machine or on a filesystem that lacks directory creation times.
Personal preferences can be recalled in any folder. Tell Waku when a preference changes.
For example, if you switch your default reply language from English to Chinese, new
threads and installations use Chinese. Ask what you preferred before to recall the
previous value. Waku can explain a change only when it has evidence for it.

Ask Waku to forget a preference, such as your usual lunch. It removes matching
personal facts and former values up to the time covered by the request. A later
preference survives. Waku also removes the forgotten details from saved project
decisions and keeps the remaining decision searchable. It keeps the topic and time of your
request so older conversations cannot teach it the preference again. Waku
can still use unrelated parts of those messages. Archived originals expire on
their normal schedule. T3 retains its own thread history.

An upgrade keeps the cutoff of each earlier forget request. Waku screens older
project decisions and former preferences during recall. Copies left in long-term
storage by a request completed before migration 8 stay there until a new request
covers them. Earlier databases recorded only when a former value ended. Waku
treats matching former values with an unknown start as eligible for deletion.

To retain source messages, configure the local Ollama embedding model and set
`WAKU_TRANSCRIPT_ARCHIVE=1` after running the transcript migration. With both
settings enabled, Waku embeds both sides of each ACP exchange on your Mac
and saves the passages to your private Supabase project. When the saved facts leave a question open,
Waku searches retained messages from the same repository. The default is 30 days. For
example, ask which names you considered before choosing one. Expired passages
drop out of searches immediately. A database job deletes them every 15 minutes,
even while your Mac is off. Long-term facts and local chat history keep their
own lifetimes.

If Supabase is unreachable and your chat model is online, Waku can answer your
current message. It withholds older context when it cannot check the latest
forget requests. The reply shows how many exchanges and explicit memory changes
are waiting in your local Waku home. Keep that home until sync finishes.
Send `/sync` to retry and see the status. A background worker retries queued
work while you chat. Another thread on the same installation can finish the
work after a restart. If an older installation queued work before Waku tracked
its destination, verify the original Supabase URL and enter
`/sync bind <original Supabase URL>` to release those entries to that project.

Each pending exchange and its model-visible history belong to the original Supabase project.
After upgrading, older messages whose destination is unknown remain available in the T3 thread display. Waku keeps
long-term decisions even if their source messages expire before reconnection.
Waku dates a recovered transcript from its server observation or the last
known contact with Supabase before that exchange. Without either timestamp,
it skips the transcript and can still extract a long-term decision. Turning
off transcript archiving pauses queued uploads. Preference corrections
and forget requests on another installation still apply when old messages return.
An offline forget covers information up to this installation's last contact with
Supabase. A value saved later on another machine takes precedence. On a new
installation, reconnect before requesting a forget that should cover existing remote memories.

Ask Waku to keep remote conversations for seven days, or send `/retention 7`
in the T3 chat. From a terminal, use `waku config retention 7`. Both change
one policy for all projects in your private archive. The config command and T3
use the same personal home. To use a custom or older installation, export
`WAKU_HOME` with its absolute path before starting both. Put the Supabase
settings in that home's `.env`. Shortening the period
first shows the current policy and the number of user messages and replies
that would be removed. Copy the confirmation or cancellation command from
that preview. If the count changes before confirmation, Waku shows the new
count for approval. Extending the period takes effect immediately. Use
`/retention` or `waku config retention` to see the active period.

In a Waku thread, ask “Why did we choose this database?” to recall a decision.
Ask “Check settings.toml in this repository. Which port does the server use?”
to read the current working tree, including local edits to tracked files.
Waku can identify tracked source and prose files by path. Their bodies stay on disk.
For configuration files it shows selected
settings, including ports, token limits and database engines. For YAML it reads
simple top-level settings at the start of the file. Switch to a coding agent
in T3 to edit a file or run a project command.

## 4. Watch it remember

Say *"Remember that Alex prefers morning meetings."* Quit, and restart. Then
say *"Book a catch-up with Alex on Friday."*

**Check:** it books 9am, and **Memory ▸ Semantic** lists the fact. Your memory
is one file: `~/.waku/state.db`, the same from every folder. Set `WAKU_HOME`
to keep it somewhere else. If you ran Waku before v0.2, your memory is in the
`.waku/` folder you ran it from, and Waku keeps using it there until you copy
it: `mkdir -p ~/.waku && cp -R ./.waku/. ~/.waku/`.

## 5. Share memory with your other agents (optional)

[Waku Memory](https://www.waku.one) is a hosted memory that several agents
share, so a fact saved in Claude Code can be recalled here, and the other way
round.

```bash
waku plugin install waku@waku-memory    # or /plugin install waku@waku-memory in the dashboard chat
waku mcp login waku_memory              # sign in, once, in your browser
waku skill export --to claude,codex     # optional: carry Waku's skills too
```

Restart Waku to load the `waku_memory_*` tools.

**Check:** `waku mcp` names the account you signed in as, and
`waku connections` lists Waku Memory as connected.

To connect Claude Code, Codex, Hermes or Grok Bot to the same memory, see
[integrations](integrations.md#share-one-memory-with-your-other-agents-waku-memory).

Beside it, [treg](https://treg.to) gives Waku live data when it researches,
on your own treg account:

```bash
waku connect treg                       # or /connect treg in the dashboard chat
```

**Check:** `waku connections` lists treg as connected, and so does the
**Connections** page. More in
[integrations](integrations.md#live-data-for-research-treg).

## Next

- [The tour](tour.md): the dashboard's tabs, things to try, and the loop up close.
- [Integrations](integrations.md): voice, Telegram, calendars and MCP servers.
- [Commands](commands.md): every `waku` and `make` command.
