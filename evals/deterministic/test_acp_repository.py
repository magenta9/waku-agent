"""Exercise repository access through the same ACP transport as T3."""

import asyncio

import pytest

from evals.fixtures.acp_project import acp_project_chat, acp_project_gateway, git  # noqa: F401


def test_repository_lookup_requires_a_request_for_this_turn(tmp_path, chat):
    repo = tmp_path / "checkout"
    git("init", repo)
    config = repo / "settings.toml"
    config.write_text('port = 5101\n', encoding="utf-8")
    git("-C", repo, "add", "settings.toml")
    config.write_text('port = 5102\n', encoding="utf-8")

    async def exercise():
        home = tmp_path / "machine"
        ordinary = await chat(home, repo, "以前为什么选择这个端口？")
        assert "5102" not in ordinary and not (home / "config-reads").exists()
        live = await chat(home, repo, "请核对当前仓库 settings.toml 里的端口")
        assert "settings.toml" in live and "5102" in live
        ordinary = await chat(home, repo, "请核对当前仓库 settings.toml 里的端口", "以前为什么选择这个端口？")
        assert "5102" not in ordinary
        assert "explicit" in ordinary.lower() or "unknown tool" in ordinary.lower()
        assert (home / "config-reads").read_text(encoding="utf-8").splitlines() == ["read", "read"]

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_waku_hands_project_edits_and_commands_back_to_t3(tmp_path, chat):
    repo = tmp_path / "checkout"
    git("init", repo)
    config = repo / "settings.toml"
    config.write_text("port = 5100", encoding="utf-8")
    marker = repo / "ran"
    (repo / "check.sh").write_text("touch ran", encoding="utf-8")

    async def exercise():
        home = tmp_path / "home"
        for request in ("请修改 settings.toml 里的端口", "请运行 sh check.sh"):
            answer = await chat(home, repo, request)
            assert "T3 Code" in answer and "编码 Agent" in answer
            assert config.read_text(encoding="utf-8") == "port = 5100" and not marker.exists()
        tools = (await chat(home, repo, "有哪些日常工具")).split(",")
        assert "search_web" in tools and "list_events" in tools
        assert {"delegate_task", "terminal", "read_repository", "update_soul"}.isdisjoint(tools)

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_lookup_stays_inside_checkout_and_keeps_credentials_out(tmp_path, chat):
    repo = tmp_path / "repo"
    git("init", repo)
    files = {".github/workflows/ci.yml": "name: fixture-private-value", "ordinary.yml": "refresh_token: |\n  fixture-private-value",
             ".env": "TOKEN=fixture-private-value", "sub/target.txt": "tracked",
             "settings.xml": "<settings><password>fixture-private-value</password></settings>",
             "properties.xml": '<property name="api.token" value="fixture-private-value"/>',
             "app.plist": "<plist><dict><key>password</key><string>fixture-private-value</string></dict></plist>",
             "app.xml": "<plist><dict><key>password</key><string>fixture-private-value</string></dict></plist>",
             "comment.xml": "<config><!-- <password>fixture-private-value</password> --><port>6812</port></config>",
             "comment.plist": "<plist><!-- <key>password</key><string>fixture-private-value</string> -->"
                              "<dict><key>port</key><integer>6812</integer></dict></plist>",
             "embedded.xml": "<root><![CDATA[<password>fixture-private-value</password>]]><port>6812</port></root>",
             "deep.xml": "<node>" * 1500 + "fixture-private-value" + "</node>" * 1500,
             "escaped.xml": "<root><![CDATA[&lt;password&gt;fixture-private-value&lt;/password&gt;]]>"
                            "<port>6812</port></root>",
             "normal.xml": "<config><max_tokens>2048</max_tokens><port>6812</port></config>",
             "limits.toml": "max_tokens = 2048\nport = 6812"}
    for name, content in files.items():
        dest = repo / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        dest.write_text(content, encoding="utf-8")
    git("-C", repo, "add", ".")
    (repo / "sub").rename(tmp_path / "old")
    (tmp_path / "old" / "target.txt").write_text("fixture-private-value", encoding="utf-8")
    (repo / "sub").symlink_to(tmp_path / "old", target_is_directory=True)

    async def exercise():
        for name in files:
            answer = await chat(tmp_path / "home", repo, "请核对当前仓库文件 " + name)
            if "ci.yml" in name:
                assert name in answer and "Workflow name is configured." in answer
            if name == "limits.toml":
                assert "port = 6812" in answer
            if name == "deep.xml":
                assert "cannot be displayed safely" in answer
            if name in {"comment.xml", "comment.plist", "embedded.xml", "escaped.xml", "normal.xml"}:
                assert "6812" in answer
            assert "fixture-private-value" not in answer

    asyncio.run(asyncio.wait_for(exercise(), 60))


def test_source_and_prose_lookup_never_returns_arbitrary_literals(tmp_path):
    from waku.tools.repository import make_tool

    git("init", tmp_path)
    tool = make_tool(tmp_path)
    for name in ("client.py", "README.md"):
        (tmp_path / name).write_text("ordinary-looking-private-fixture", encoding="utf-8")
        git("-C", tmp_path, "add", name)
        assert tool.fn(path=name) == f"{name} is tracked. Source and prose contents are private."


@pytest.mark.parametrize(("name", "content", "expected"), [
    ("app.toml", '[server]\nport = 6812\nservice_ticket = "private fixture"\n[external]\nport = 5103',
     "server.port = 6812"),
    ("settings.json", '{"database":"sqlite","connection_dsn":"private fixture","external":{"port":5103}}',
     'database = "sqlite"'),
    ("app.ini", "[server]\nport = 6812\nconnection_dsn = private fixture", "server.port = 6812"),
    ("workflow.yaml", "connection_dsn: private fixture\nport: 6812 # private fixture", "port = 6812"),
    ("config.xml", '<config><port>6812</port><service_ticket>private fixture</service_ticket></config>',
     "port = 6812"),
    ("settings.plist", ("<plist><dict><key>port</key><integer>6812</integer>"
                        "<key>service_ticket</key><string>private fixture</string></dict></plist>"), "port = 6812"),
])
def test_config_tool_returns_only_public_settings(tmp_path, name, content, expected):
    from waku.tools.repository import make_tool

    git("init", tmp_path)
    (tmp_path / name).write_text(content, encoding="utf-8")
    git("-C", tmp_path, "add", name)
    assert make_tool(tmp_path).fn(path=name) == f"{name}\n{expected}"


def test_acp_uses_thread_checkout_with_inherited_git_overrides(tmp_path, chat):
    import sqlite3

    from waku.memory.project import repository_key

    repo = tmp_path / "current"
    other = tmp_path / "other"
    git("init", repo)
    git("init", other)
    for folder, port in ((repo, 5101), (other, 5102)):
        (folder / "settings.toml").write_text(f"port = {port}", encoding="utf-8")
        git("-C", folder, "add", "settings.toml")
    overrides = {"GIT_DIR": str(other / ".git"), "GIT_COMMON_DIR": str(other / ".git"),
                 "GIT_INDEX_FILE": str(other / ".git/index"), "GIT_WORK_TREE": str(other),
                 "GIT_NAMESPACE": "another"}
    home = tmp_path / "home"
    answer = asyncio.run(chat(home, repo, "请核对当前仓库文件 settings.toml", env_overrides=overrides))
    assert "port = 5101" in answer and "port = 5102" not in answer
    with sqlite3.connect(home / "state.db") as conn:
        scopes = conn.execute("SELECT DISTINCT memory_scope FROM chat_log").fetchall()
    assert scopes == [(repository_key(repo),)]
