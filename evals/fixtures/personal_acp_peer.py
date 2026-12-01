"""Offline ACP peer for project memory evals. Send embeddings to the test HTTP endpoint."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openai

from evals.helpers import make_waku, response, text_block, tool_block
from waku.gateway.acp import serve


def extract(prompt):
    transcript = json.loads(prompt.split("\n", 1)[1])
    stated = "\n".join(m["content"] for m in transcript["new_messages"] if m["role"] == "user")
    facts = []
    if "蓝莓部署" in stated and "选择数据库" in stated:
        facts.append({"subject": "数据库", "content": "选择 Supabase 因为蓝莓部署需要换机恢复。", "scope": "project"})
    if "保留三份回滚包" in stated:
        facts.append({"subject": "回滚", "content": "保留三份回滚包。", "scope": "project"})
    if "默认使用英文" in stated or "默认使用中文" in stated:
        language = "中文" if "默认使用中文" in stated else "英文"
        source = next(m["message_id"] for m in transcript["new_messages"]
                      if m["role"] == "user" and f"默认使用{language}" in m["content"])
        facts.append({"subject": "回复语言", "content": f"默认用{language}回复。", "scope": "personal", "source_id": source})
    if "Lead with conclusions." in stated:
        source = next(m["message_id"] for m in transcript["new_messages"] if m["role"] == "user" and "Lead with conclusions." in m["content"])
        facts.append({"scope": "personal", "source_id": source, "subject": "reports",
                      "content": "Lead with conclusions. Then show evidence."})
    if "周五用蓝纸" in stated:
        source = next(m["message_id"] for m in transcript["new_messages"] if m["role"] == "user" and "周五用蓝纸" in m["content"])
        facts.append({"scope": "personal", "source_id": source, "subject": "纸张", "content": "周五用蓝纸。"})
    if "午餐我只吃蜜柚沙拉" in stated:
        src = next(m["message_id"] for m in transcript["new_messages"] if m["role"] == "user" and "午餐我只吃蜜柚沙拉" in m["content"])
        facts.append({"subject": "午餐偏好", "content": "午餐只吃蜜柚沙拉。", "scope": "personal", "source_id": src})
    if "喜欢先看结论" in stated:
        source = next(m["message_id"] for m in transcript["new_messages"] if m["role"] == "user" and "喜欢先看结论" in m["content"])
        facts.append({"subject": "汇报", "content": "喜欢先看结论。", "scope": "personal", "source_id": source})
    if "九月蓝茶" in stated:
        fact = {"subject": "茶", "content": "九月蓝茶"}
        if "再试一次" in stated:
            fact["scope"] = "personal"
            fact["source_id"] = next(m["message_id"] for m in transcript["new_messages"] if "九月蓝茶" in m["content"])
        facts.append(fact)
    if "好，就按推荐方案做" in stated and any("HTTP 429" in m["content"] for m in transcript["earlier_context"]):
        facts.append({"subject": "API", "content": "限流时返回 HTTP 429，让客户端退避。", "scope": "project"})
    return {"facts": facts, "episode": "", "company_research": False}


def answer(**request):
    user = request["messages"][-1]["content"]
    if request.get("system") and "Classify repository access" in str(request["system"]):
        if user.startswith(("请修改", "请运行")):
            return response([text_block("CODE\n请切换到 T3 Code 的编码 Agent 处理。")])
        return response([text_block("READ" if user.startswith("请核对当前仓库") else "CHAT")])
    if "retained project conversation" in str(request.get("system", "")) and not request.get("tools"):
        if "只列名字" in user:
            return response([text_block("The available facts are inconclusive.")])
        return response([text_block("SEARCH" if "工位名的三个备选" in user or "查当时的项目原话" in user else "ENOUGH")])
    if isinstance(user, str) and user.startswith("Compare extracted project decisions"):
        data = json.loads(user.split("\n", 1)[1])
        return response([text_block(json.dumps({"additional": [i for i, f in enumerate(data["proposed"])
                                                          if "蓝莓部署" not in f["content"]]}))])
    if isinstance(user, str) and user.startswith("Identify current personal facts"):
        data = json.loads(user.split("\n", 1)[1])
        return response([text_block(json.dumps({"ids": [r["id"] for r in data["candidates"] if "午餐" in r["source"]]}))])
    if isinstance(user, str) and user.startswith("Screen private historical excerpts"):
        if (Path(os.environ["WAKU_HOME"]) / "screen-unavailable").exists():
            return response([text_block("inconclusive")])
        rows = json.loads(user.split("\n", 1)[1])
        safe = [r["id"] for r in rows if "蜜柚" not in r["text"] and "午餐" not in r["text"]]
        mixed = [{"id": r["id"], "quote": "周五用蓝纸"} for r in rows if "蜜柚" in r["text"] and "周五用蓝纸" in r["text"]]
        return response([text_block(json.dumps({"safe": safe, "partial": mixed}))])
    if isinstance(user, str) and user.startswith("Match one personal preference"):
        data = json.loads(user.split("\n", 1)[1])
        matches = [c for c in data["candidates"] if c["source"] == data["subject"]]
        decision = {"same": [c["id"] for c in matches if c["text"] == data["statement"]],
                    "changed": [c["id"] for c in matches if c["text"] != data["statement"]],
                    "reply_default": data["subject"] in ("回复语言", "汇报")}
        return response([text_block(json.dumps(decision))])
    if not request.get("tools"):
        data = extract(user) if "distill" in user else {"retrieve": user.endswith("？"), "query": "数据库与汇报",
                                                        "former_preferences": "我以前的" in user}
        return response([text_block(json.dumps(data))])
    defaults = ""
    if isinstance(user, str):
        user, _, defaults = user.partition("\n\nSaved reply defaults for this request")
    if user in ("延迟保存我的午餐习惯。", "重新保存我的午餐习惯。"):
        if user.startswith("延迟"):
            from urllib.request import urlopen

            with urlopen(os.environ["SUPABASE_URL"] + "/hold-save", timeout=30) as reply:
                assert json.load(reply)
        return response([tool_block("save_note", {"scope": "personal", "subject": "午餐偏好",
                                                   "content": "午餐只吃蜜柚沙拉。"})], stop_reason="tool_use")
    if isinstance(user, str) and user.startswith("请记住蓝莓部署"):
        return response([tool_block("save_note", {"scope": "project", "subject": "部署方案",
                                                  "content": "蓝莓部署要跨机恢复，因此采用 Supabase。"})],
                        stop_reason="tool_use")
    if user in ("午餐改吃面条。", "午餐改吃炒饭。"):
        return response([tool_block("save_note", {"scope": "personal", "subject": "午餐偏好", "content": user})],
                        stop_reason="tool_use")
    if user == "保存项目午餐。":
        return response([tool_block("save_note", {"scope": "project", "subject": "午餐",
                                                  "content": "午餐我只吃蜜柚沙拉。"})], stop_reason="tool_use")
    if user == "保存供餐决定和理由。":
        return response([tool_block("save_note", {"scope": "project", "subject": "供餐",
                                                  "content": "供餐选甲方。午餐我只吃蜜柚沙拉。"})], stop_reason="tool_use")
    if user == "请保存我的纸张偏好。":
        return response([tool_block("save_note", {"scope": "personal", "subject": "纸张", "content": "用紫纸。"})],
                        stop_reason="tool_use")
    if user == "请忘掉我的午餐偏好。":
        return response([tool_block("manage_memory", {"action": "forget", "subject": "午餐偏好"})], stop_reason="tool_use")
    if user == "已经排过项目例会了吗？":
        history = [m["content"] for m in request["messages"][:-1] if m["role"] == "assistant"]
        if any("蜜柚" in h for h in history):
            return response([text_block("蜜柚仍在。")])
        seen = any("[tools used: create_event({'title': '项目例会'}) -> 已安排]" in h for h in history)
        return response([text_block("已安排例会。" if seen else "未见工具记录。")])
    if user == "请复述前面对话里提到的习惯。":
        return response([text_block(str(request["messages"][:-1]))])
    if isinstance(user, str) and user.startswith("工位名暂定"):
        return response([text_block("我的第三个建议是春霭。")])
    if isinstance(user, str) and "Retained project messages" in user:
        return response([text_block(user)])
    if isinstance(user, str) and user.startswith("请核对当前仓库文件 "):
        return response([tool_block("read_repository", {"path": user.split(" ", 1)[1]})], stop_reason="tool_use")
    if user == "有哪些日常工具":
        return response([text_block(",".join(t["name"] for t in request["tools"]))])
    if isinstance(user, str) and ("settings.toml" in user or user == "以前为什么选择这个端口？"):
        return response([tool_block("read_repository", {"path": "settings.toml"})], stop_reason="tool_use")
    if user == "限流时怎么处理比较好？":
        return response([text_block("建议返回 HTTP 429，让客户端退避。")])
    if isinstance(user, str) and user.startswith("重新申请保留七天"):
        return response([text_block("/retention  confirm\t" + user.split()[-1].replace("-", ""))])
    if user == "请把远端对话原文保留期改成7天。" or isinstance(user, str) and "Obtain a fresh retention preview" in user:
        return response([tool_block("manage_memory", {"action": "retention", "days": 7})], stop_reason="tool_use")
    if user == "请用工具查旧记录":
        return response([tool_block("manage_memory", {"action": "search", "query": "数据库"})], stop_reason="tool_use")
    if isinstance(user, str) and user.startswith("manage "):
        _, action, fact_id = user.split()
        args = {"action": action, "id": int(fact_id), "content": "更正后的内容"}
        return response([tool_block("manage_memory", args)], stop_reason="tool_use")
    if isinstance(user, list):
        return response([text_block(str(user[-1]["content"]))])
    system = request["system"]
    if user == "Suggest a simple dinner.":
        return response([text_block("番茄炒蛋。" if "[current reply default: 回复语言] 默认用中文回复" in defaults else "Try an omelet.")])
    return response([text_block(system.partition("Relevant memory:\n")[2] or "没有记忆")])


def factory():
    return make_waku(Path(os.environ["WAKU_HOME"]), semantic_store="supabase",
                     client=SimpleNamespace(messages=SimpleNamespace(create=answer)))


if __name__ == "__main__":
    def audit(event, args):
        if event == "open" and isinstance(args[0], str) and Path(args[0]).name == "settings.toml":
            with (Path(os.environ["WAKU_HOME"]) / "config-reads").open("a", encoding="utf-8") as log:
                log.write("read\n")

    sys.addaudithook(audit)
    embeddings = openai.OpenAI(base_url=os.environ["SUPABASE_URL"] + "/v1", api_key="test")
    with patch("openai.OpenAI", return_value=embeddings):
        serve(factory, retry_interval=float(os.getenv("TEST_RETRY_INTERVAL", "30")),
              retry_client=lambda settings: SimpleNamespace(messages=SimpleNamespace(create=answer)))
