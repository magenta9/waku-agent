"""Talk to two fresh ACP installations backed by one in-process Supabase stand-in."""

import asyncio
import re

import pytest

from evals.fixtures.acp_project import (  # noqa: F401
    acp_project_chat,
    acp_project_gateway,
    git,
    prompt,
)


def test_project_scope_across_installations_branches_worktrees_and_forks(tmp_path, chat):
    repo = tmp_path / "machine-one"
    clone = tmp_path / "machine-two"
    git("init", repo)
    git("-C", repo, "-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
        "commit", "--allow-empty", "-m", "Fixture")
    git("-C", repo, "remote", "add", "origin", "git@github.com:demo/blueberry.git")
    git("clone", repo, clone)
    git("-C", clone, "remote", "set-url", "origin", "https://github.com/demo/blueberry.git")

    tree = tmp_path / "worktree"
    git("-C", repo, "worktree", "add", "-b", "new-work", tree)
    fork = tmp_path / "fork"
    git("clone", repo, fork)
    git("-C", fork, "remote", "set-url", "origin", "git@github.com:someone-else/blueberry.git")
    plain = tmp_path / "notes"
    plain.mkdir()

    async def exercise():
        await chat(tmp_path / "first", repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。我喜欢先看结论。")
        answer = await chat(tmp_path / "fresh", clone, "为什么选择这个数据库，汇报要怎么写？")
        assert "蓝莓部署" in answer and "先看结论" in answer
        assert "legacy fact; project unknown: 旧事实" in answer
        git("-C", repo, "switch", "-c", "another-branch")
        for same in (tree, repo):
            answer = await chat(tmp_path / "another", same, "我们决定用什么，为什么？")
            assert "蓝莓部署" in answer
        for other in (fork, plain):
            answer = await chat(tmp_path / "fresh", other, "这里的项目决定和个人习惯是什么？")
            assert "蓝莓部署" not in answer
            assert "先看结论" in answer
            assert "legacy fact; project unknown: 旧事实" in answer
        from_tool = await chat(tmp_path / "fresh", fork, "请用工具查旧记录")
        assert "先看结论" in from_tool and "蓝莓部署" not in from_tool

    asyncio.run(asyncio.wait_for(exercise(), 90))


def test_incomplete_extraction_retries_from_the_original_messages(tmp_path, chat):
    async def exercise():
        await chat(tmp_path / "delayed", tmp_path, "我偏好九月蓝茶。", "再试一次")
        assert "九月蓝茶" in await chat(tmp_path / "new", tmp_path, "我喜欢什么茶？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_existing_supabase_setup_keeps_its_original_lookup(tmp_path, chat):
    old_mode = asyncio.run(chat(tmp_path / "ordinary", tmp_path, "以前的记录是什么？", personal=False))
    assert "[旧事实]" in old_mode

def test_changing_origin_prevents_reuse_or_replay_into_a_fork(tmp_path, gateway):
    from acp import RequestError

    repo = tmp_path / "repo"
    home = tmp_path / "machine"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "git@example.org:owner/repository.git")

    async def exercise():
        async with gateway(home, repo) as (agent, _):
            session = await agent.new_session(cwd=str(repo), mcp_servers=[])
            await prompt(agent, session.session_id, "项目内对话。")
            git("-C", repo, "remote", "set-url", "origin", "git@example.org:another/repository.git")
            with pytest.raises(RequestError):
                await prompt(agent, session.session_id, "继续。")
        async with gateway(home, repo) as (agent, client):
            with pytest.raises(RequestError):
                await agent.load_session(session_id=session.session_id, cwd=str(repo), mcp_servers=[])
            assert not client.updates

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_a_confirmed_proposal_keeps_its_technical_reason(tmp_path, chat):
    repo = tmp_path / "api"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "https://github.com/demo/api.git")

    async def exercise():
        await chat(tmp_path / "first", repo, "限流时怎么处理比较好？", "好，就按推荐方案做。")
        answer = await chat(tmp_path / "fresh", repo, "我们选了什么限流策略？")
        assert "HTTP 429" in answer and "客户端退避" in answer

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_replacement_local_repository_does_not_inherit_its_predecessor(tmp_path, chat):
    repo = tmp_path / "local"
    git("init", repo)

    async def exercise():
        await chat(tmp_path / "machine", repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        assert "蓝莓部署" in await chat(tmp_path / "reinstall", repo, "为什么选它？")
        repo.rename(tmp_path / "previous")
        git("init", repo)
        assert "蓝莓部署" not in await chat(tmp_path / "machine", repo, "为什么选它？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_ssh_home_relative_remote_is_separate_from_server_absolute_remote(tmp_path, chat):
    repo = tmp_path / "repo"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "git@code.example:team/repo.git#one?rev")

    async def exercise():
        await chat(tmp_path / "one", repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        for other in ("git@code.example:/team/repo.git#one?rev", "code.example:team/repo.git#one?rev",
                      "ssh://git@code.example/~/team/repo.git", "git@code.example:team/repo.git#two?rev",
                      "git@code.example:team/repo.git#one?different"):

            git("-C", repo, "remote", "set-url", "origin", other)
            assert "蓝莓部署" not in await chat(tmp_path / "two", repo, "为什么选它？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_clone_with_local_path_origin_follows_source_repository(tmp_path, chat):
    source, mirror, clone = (tmp_path / name for name in ("source", "mirror", "clone"))
    git("init", source)
    git("-C", source, "remote", "add", "origin", "git@github.com:demo/source.git")
    git("clone", "--bare", source, mirror)
    git("clone", mirror.as_uri(), clone)

    async def exercise():
        await chat(tmp_path / "one", source, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        assert "蓝莓部署" in await chat(tmp_path / "two", clone, "为什么选它？")

    asyncio.run(asyncio.wait_for(exercise(), 45))


def test_visible_legacy_fact_can_be_managed_but_other_project_remains_private(tmp_path, chat):
    repo = tmp_path / "repo"
    git("init", repo)
    git("-C", repo, "remote", "add", "origin", "git@github.com:demo/blueberry.git")
    home = tmp_path / "fresh"

    async def exercise():
        await chat(home, repo, "选择数据库是 Supabase，因为蓝莓部署需要换机恢复。")
        results = await chat(home, tmp_path, "请用工具查旧记录")
        legacy_id = int(re.search(r"#(\d+) \[legacy fact; project unknown", results)[1])
        for verb in ("update", "delete"):
            assert "No fact with id 2" in await chat(home, tmp_path, f"manage {verb} 2")
        assert f"Updated fact #{legacy_id}" in await chat(home, tmp_path, f"manage update {legacy_id}")
        results = await chat(home, tmp_path, "请用工具查旧记录")
        assert "legacy fact; project unknown" in results and "更正后的内容" in results
        assert f"Deleted fact #{legacy_id}" in await chat(home, tmp_path, f"manage delete {legacy_id}")
        assert "更正后的内容" not in await chat(home, repo, "请用工具查旧记录")
        assert "蓝莓部署" in await chat(home, repo, "请用工具查旧记录")

    asyncio.run(asyncio.wait_for(exercise(), 90))
