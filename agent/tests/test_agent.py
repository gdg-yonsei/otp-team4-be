import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.backend import Conflict
from app.config import Settings
from app.generator import WikiGeneration, WikiPage, chunk_messages, validate_pages
from app.main import JobRequest, collect_messages, create_app, run_job

PERSON = "## 기본정보\n|항목|내용|\n## 개요\n## 인간관계\n## 사건\n## 어록\n## 여담\n"


def job(**kw) -> JobRequest:
    data = {
        "jobId": "job_1", "wikiId": "w1", "wikiName": "테스트", "mode": "MERGE",
        "chats": [{
            "id": "chat_1", "fileName": "a.csv", "messageCount": 2,
            "messages": [
                {"sentAt": "2026-11-25 20:00:24", "sender": "김민정", "text": "저도..."},
                {"sentAt": "2026-11-25 19:59:58", "sender": "박건휘", "text": "집가는중"},
            ],
        }],
    }
    data.update(kw)
    return JobRequest.model_validate(data)


class FakeBackend:
    def __init__(self, pages=()):
        self.pages = {p["id"]: dict(p) for p in pages}
        self.reports = []
        self.created = []
        self.updated = []

    async def report(self, wiki_id, job_id, status, created_page_ids=None, error=None, updated_page_ids=None):
        self.reports.append((status, created_page_ids, updated_page_ids, error))

    async def list_pages(self, wiki_id):
        return [{"id": p["id"], "title": p["title"], "category": p["category"]} for p in self.pages.values()]

    async def get_page(self, wiki_id, page_id):
        return dict(self.pages[page_id])

    async def create_page(self, wiki_id, page):
        if any(p["title"] == page["title"] for p in self.pages.values()):
            raise Conflict("dup")
        pid = f"page_{len(self.pages) + 1}"
        self.pages[pid] = {"id": pid, "version": 1, **page}
        self.created.append(page)
        return pid

    async def update_page(self, wiki_id, page_id, content, version):
        p = self.pages[page_id]
        if p["version"] != version:
            raise Conflict("version")
        p.update(content=content, version=version + 1)
        self.updated.append(page_id)
        return page_id

    async def aclose(self):
        pass


class FakeGenerator:
    def __init__(self, results=None, error=None):
        self.results, self.error, self.calls = results or [], error, []

    async def generate(self, messages, existing, load_page):
        self.calls.append((messages, existing))
        if self.error:
            raise self.error
        return self.results


# ---------- generator ----------

def test_validate_pages_ok():
    out = validate_pages(WikiGeneration(created_pages=[WikiPage(title=" 박건휘 ", category="PERSON", content=PERSON)]))
    assert out == [{"title": "박건휘", "category": "PERSON", "content": PERSON.strip()}]


def test_validate_pages_rejects_wrong_sections_and_duplicates():
    with pytest.raises(ValueError, match="섹션"):
        validate_pages(WikiGeneration(created_pages=[WikiPage(title="a", category="EVENT", content=PERSON)]))
    dup = [WikiPage(title="박건휘", category="PERSON", content=PERSON),
           WikiPage(title="박건휘 ", category="PERSON", content=PERSON)]
    with pytest.raises(ValueError, match="중복"):
        validate_pages(WikiGeneration(created_pages=dup))


def test_chunk_messages_keeps_messages_whole():
    msgs = [{"text": "x" * 50} for _ in range(10)]
    chunks = chunk_messages(msgs, 200)
    assert sum(len(c) for c in chunks) == 10
    assert all(len(c) >= 1 for c in chunks) and len(chunks) > 1


# ---------- job flow ----------

def test_collect_messages_sorts_and_dedupes():
    j = job()
    j.chats.append(j.chats[0].model_copy())  # 같은 파일을 두 번 올린 경우
    msgs = collect_messages(j.chats)
    assert [m["author"] for m in msgs] == ["박건휘", "김민정"]


def test_run_job_creates_and_updates():
    backend = FakeBackend(pages=[{"id": "p0", "title": "김민정", "category": "PERSON", "content": PERSON, "version": 3}])
    gen = FakeGenerator(results=[
        {"action": "create", "title": "박건휘", "category": "PERSON", "content": PERSON},
        {"action": "create", "title": "김민정", "category": "PERSON", "content": PERSON},  # 이미 있음 → 409 → 건너뜀
        {"action": "update", "id": "p0", "version": 3, "title": "김민정", "category": "PERSON",
         "content": PERSON + "추가", "unchanged": False},
    ])
    asyncio.run(run_job(job(), backend, gen))
    assert gen.calls[0][1] == [{"id": "p0", "title": "김민정", "category": "PERSON"}]
    assert backend.pages["p0"]["content"].endswith("추가") and backend.pages["p0"]["version"] == 4
    assert backend.reports == [("PROCESSING", None, None, None), ("COMPLETED", ["page_2"], ["p0"], None)]


def test_run_job_skips_unchanged_and_stale_updates():
    backend = FakeBackend(pages=[
        {"id": "p0", "title": "A", "category": "PERSON", "content": PERSON, "version": 1},
        {"id": "p1", "title": "B", "category": "PERSON", "content": PERSON, "version": 5},
    ])
    gen = FakeGenerator(results=[
        {"action": "update", "id": "p0", "version": 1, "title": "A", "category": "PERSON", "content": PERSON, "unchanged": True},
        {"action": "update", "id": "p1", "version": 4, "title": "B", "category": "PERSON", "content": "x", "unchanged": False},
    ])
    asyncio.run(run_job(job(), backend, gen))
    assert backend.updated == [] and backend.reports[-1] == ("COMPLETED", [], [], None)


def test_run_job_reports_failure():
    backend = FakeBackend()
    asyncio.run(run_job(job(), backend, FakeGenerator(error=RuntimeError("boom"))))
    assert backend.reports[-1] == ("FAILED", [], [], "boom")


# ---------- HTTP ----------

def test_jobs_endpoint_auth_and_dedupe():
    backend, gen = FakeBackend(), FakeGenerator()
    app = create_app(Settings(agent_token="secret", openai_api_key="x"), generator=gen, backend=backend)
    body = job().model_dump()
    with TestClient(app) as c:
        assert c.post("/jobs", json=body).status_code == 401
        assert c.post("/jobs", json=body, headers={"Authorization": "Bearer wrong"}).status_code == 401
        r = c.post("/jobs", json=body, headers={"Authorization": "Bearer secret"})
        assert r.status_code == 202 and r.json() == {"accepted": True}
        r = c.post("/jobs", json=body, headers={"Authorization": "Bearer secret"})
        assert r.json()["duplicate"] is True
    assert len(gen.calls) == 1


# ---------- 참여자 전원 PERSON ----------

from app.generator import OpenAIGenerator, participants_of  # noqa: E402


def msgs(*authors):
    return [{"time": f"2026-11-25 20:{i:02d}:00", "author": a, "text": "hi"} for i, a in enumerate(authors)]


def test_participants_of_sorted_by_count_and_excludes_bots():
    m = msgs("A", "B", "B", "채팅봇", "C", "B", "A")
    assert participants_of(m, frozenset({"채팅봇"})) == ["B", "A", "C"]


EVENT = "## 개요\n## 참여자\n## 일정\n## 사건 내용\n## 진행 상태\n"


def make_gen(plans, contents=None, fail=(), update=lambda old: old + "\n새 일화", max_input_chars=100_000):
    """_parse를 가짜로 바꾼 생성기.
    plans: 조각마다 돌려줄 계획 [(title, category) 또는 (title, category, action), ...]
    contents: 제목별 본문 (없으면 카테고리 기본 본문)
    fail: 작성에 실패할 제목
    update: 편집 결과 = update(기존 본문)
    """
    from app.generator import PagePlan, WikiPage, WikiPlan
    gen = OpenAIGenerator(api_key="x", model="m", max_input_chars=max_input_chars, max_output_tokens=1000,
                          max_chunks=8, excluded_senders=frozenset({"채팅봇"}))
    calls = {"plan": [], "write": [], "update": []}
    plans = list(plans)

    async def fake_parse(chat, task, schema, max_output_tokens=None, timeout=None, reasoning_effort=None):
        if schema is WikiPlan:
            calls["plan"].append(task)
            return WikiPlan(pages=[
                PagePlan(title=p[0], category=p[1], action=p[2] if len(p) > 2 else "create", summary="s")
                for p in plans.pop(0)])
        t = task["target"]
        calls[task["task"]].append(task)
        if t["title"] in fail:
            raise RuntimeError("boom")
        if task["task"] == "update":
            return WikiPage(title=t["title"], category="PERSON", content=update(task["current_content"]))
        body = (contents or {}).get(t["title"]) or (PERSON if t["category"] == "PERSON" else EVENT)
        return WikiPage(title="모델이 바꾼 제목", category=t["category"], content=body)

    gen._parse = fake_parse
    return gen, calls


def existing_pages(*pages):
    """(id, title, category, content) → (existing 목록, load_page)."""
    store = {pid: {"id": pid, "title": t, "category": c, "content": body, "version": 2} for pid, t, c, body in pages}

    async def load(pid):
        return dict(store[pid])

    return [{"id": p["id"], "title": p["title"], "category": p["category"]} for p in store.values()], load


async def _no_load(pid):
    raise AssertionError("load_page should not be called")


def gen_run(gen, messages, existing=(), load=_no_load):
    return asyncio.run(gen.generate(messages, list(existing), load))


def test_generate_plans_then_writes_each_page():
    gen, calls = make_gen([[("A", "PERSON"), ("모임", "EVENT")]])
    ex, load = existing_pages(("p9", "D", "OTHER", "## 메모"))
    pages = gen_run(gen, msgs("A", "B", "C", "채팅봇", "A"), ex, load)
    # 참여자 전원 PERSON(발언 많은 순) → 그 밖의 문서. 제목은 계획대로 고정.
    assert [(p["action"], p["title"]) for p in pages] == [("create", "A"), ("create", "B"), ("create", "C"), ("create", "모임")]
    assert calls["plan"][0]["existing_pages"] == [{"title": "D", "category": "OTHER"}]
    assert len(calls["write"]) == 4 and calls["update"] == []
    assert "A" not in calls["write"][0]["link_titles"] and "모임" in calls["write"][0]["link_titles"]


def test_generate_updates_existing_pages_including_human_ones():
    # A는 기존 PERSON 문서(사람이 썼을 수 있음), 모임은 모델이 create라고 했지만 이미 있음 → update
    gen, calls = make_gen([[("모임", "EVENT", "create"), ("유령", "EVENT", "update")]])
    ex, load = existing_pages(("p1", "a", "PERSON", PERSON + "[[옛링크]]"), ("p2", "모임", "SCHEDULE", "## 메모\n사람이 씀"))
    pages = gen_run(gen, msgs("A", "B"), ex, load)
    got = {(p["action"], p["title"]): p for p in pages}
    assert set(got) == {("update", "a"), ("create", "B"), ("update", "모임")}  # 없는 '유령' update는 무시
    upd = got[("update", "모임")]
    assert upd["id"] == "p2" and upd["version"] == 2 and upd["category"] == "SCHEDULE"
    assert upd["content"] == "## 메모\n사람이 씀\n새 일화" and upd["unchanged"] is False
    assert "[[옛링크]]" in got[("update", "a")]["content"]  # 원래 있던 링크는 지우지 않는다
    assert "old_content" not in upd
    assert calls["update"][0]["current_content"]


def test_update_that_shrinks_content_is_retried_then_dropped():
    gen, calls = make_gen([[]], update=lambda old: "## 요약")
    ex, load = existing_pages(("p1", "A", "PERSON", PERSON * 5))
    pages = gen_run(gen, msgs("A", "B"), ex, load)
    assert [p["title"] for p in pages] == ["B"] and len(calls["update"]) == 2


def test_update_with_nothing_new_is_marked_unchanged():
    gen, _ = make_gen([[]], update=lambda old: old)
    ex, load = existing_pages(("p1", "A", "PERSON", PERSON))
    pages = gen_run(gen, msgs("A"), ex, load)
    assert pages[0]["unchanged"] is True


def test_generate_survives_one_failure():
    gen, _ = make_gen([[("모임", "EVENT")]], fail={"모임"})
    pages = gen_run(gen, msgs("A"))
    assert [p["title"] for p in pages] == ["A"]


def test_generate_fails_when_every_page_fails():
    gen, _ = make_gen([[]], fail={"A"})
    with pytest.raises(RuntimeError, match="모든 문서"):
        gen_run(gen, msgs("A"))


def test_generate_cleans_links_against_created_titles():
    gen, _ = make_gen([[("모임", "EVENT")]],
                      contents={"A": PERSON + "[[B]], [[모임]], [[유령]]"}, fail={"모임"})
    pages = gen_run(gen, msgs("A", "B"))
    # 모임은 작성 실패 → 링크도 풀린다
    assert pages[0]["content"].endswith("[[B]], 모임, 유령")


def test_prompt_mentions_wiki_link_syntax():
    from app.generator import SYSTEM_PROMPT
    assert "[[제목]]" in SYSTEM_PROMPT and "별칭" in SYSTEM_PROMPT


def test_clean_links():
    from app.generator import clean_links
    src = "[[박건휘]]는 [[ 김민정 ]]과 [[없는사람]], [[김민정|민정]], [[나]] 와 [[모임]]에서"
    out = clean_links(src, ["박건휘", "김민정", "모임", "나"], self_title="나")
    assert out == "[[박건휘]]는 [[김민정]]과 없는사람, [[김민정]], 나 와 [[모임]]에서"


def test_write_retries_after_timeout():
    gen, calls = make_gen([[]])
    real = gen._parse
    state = {"n": 0}

    async def flaky(chat, task, schema, max_output_tokens=None, timeout=None, reasoning_effort=None):
        if task.get("task") == "write":
            state["n"] += 1
            if state["n"] == 1:
                raise TimeoutError()
        return await real(chat, task, schema)

    gen._parse = flaky
    pages = gen_run(gen, msgs("A"))
    assert [p["title"] for p in pages] == ["A"] and state["n"] == 2


def test_reasoning_effort_per_stage():
    gen, _ = make_gen([[]])
    real = gen._parse
    seen = []

    async def spy(chat, task, schema, max_output_tokens=None, timeout=None, reasoning_effort=None):
        seen.append((task["task"], reasoning_effort))
        return await real(chat, task, schema)

    gen._parse = spy
    ex, load = existing_pages(("p1", "B", "PERSON", PERSON))
    gen_run(gen, msgs("A", "B"), ex, load)
    assert sorted(seen) == [("plan", "medium"), ("update", "low"), ("write", "low")]


def test_update_that_adds_appendix_section_is_retried_then_dropped():
    gen, calls = make_gen([[]], update=lambda old: old + "\n### 11월 24일 보충 기록\n새 일화")
    ex, load = existing_pages(("p1", "A", "PERSON", PERSON))
    pages = gen_run(gen, msgs("A", "B"), ex, load)
    assert [p["title"] for p in pages] == ["B"] and len(calls["update"]) == 2


def test_plans_all_chunks_in_parallel_and_merges_same_target():
    # 조각 3개, 모두 '인물퀴즈'를 계획 → 문서 하나, 다룰 내용은 합쳐서 전달
    gen, calls = make_gen([[("인물퀴즈", "EVENT")]] * 3, max_input_chars=130)
    m = msgs("A", "A", "A", "A", "A", "A")
    pages = gen_run(gen, m)
    assert len(calls["plan"]) == 3
    assert [p["title"] for p in pages].count("인물퀴즈") == 1
    quiz = next(t for t in calls["write"] if t["target"]["title"] == "인물퀴즈")
    assert quiz["target"]["summary"] == "s s s"
