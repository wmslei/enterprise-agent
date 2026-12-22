import pytest

from mock_internal import db
from mock_internal.docs.api import save_document
from mock_internal.docs.tokenizer import tokenize

pytestmark = pytest.mark.anyio


async def search(client, headers, q, k=10):
    r = await client.post("/oa/api/docs/search", headers=headers, json={"query": q, "top_k": k})
    assert r.status_code == 200
    return r.json()["results"]


def titles(results):
    return {r["title"] for r in results}


async def test_tokenizer():
    assert tokenize("差旅报销") == ["差旅", "旅报", "报销"]
    assert tokenize("Hello World 差") == ["hello", "world", "差"]


async def test_department_and_role_visibility(client, auth):
    assert "采购管理制度" in titles(await search(client, await auth("zhangsan"), "采购审批"))
    assert "采购管理制度" not in titles(await search(client, await auth("zhaoliu"), "采购审批"))
    assert "财务预算明细" in titles(await search(client, await auth("zhaoliu"), "年度预算"))
    assert "财务预算明细" not in titles(await search(client, await auth("zhangsan"), "年度预算"))


async def test_private_and_archived(client, auth):
    assert "张三的个人备忘" in titles(await search(client, await auth("zhangsan"), "比价"))
    assert "张三的个人备忘" not in titles(await search(client, await auth("wangwu"), "比价"))
    for uid in ("zhangsan", "admin", "lisi"):
        assert "已下线的旧制度" not in titles(await search(client, await auth(uid), "报销旧规定"))


async def test_chinese_and_case_insensitive(client, auth):
    assert "员工手册" in titles(await search(client, await auth("wangwu"), "差旅报销"))
    assert await search(client, await auth("wangwu"), "dETAILS") == []


async def test_english_case_insensitive(client, auth, conn):
    await save_document(conn, doc_id="doc_en", title="Security Policy", content="Enable FileVault encryption.",
                        visibility="all")
    assert titles(await search(client, await auth("wangwu"), "filevault")) == {"Security Policy"}
    assert titles(await search(client, await auth("wangwu"), "FILEVAULT")) == {"Security Policy"}


async def test_acl_change_applies_without_reindex(client, auth, conn):
    before = (await db.fetchone(conn, "SELECT COUNT(*) c FROM chunks_fts"))["c"]
    assert "采购管理制度" not in titles(await search(client, await auth("zhaoliu"), "采购审批"))
    doc = await db.fetchone(conn, "SELECT * FROM documents WHERE doc_id='doc_procurement'")
    await save_document(conn, doc_id="doc_procurement", title=doc["title"], content=doc["content"], visibility="all")
    assert "采购管理制度" in titles(await search(client, await auth("zhaoliu"), "采购审批"))
    assert (await db.fetchone(conn, "SELECT COUNT(*) c FROM chunks_fts"))["c"] == before


async def test_content_edit_reindexes(client, auth, conn):
    await save_document(conn, doc_id="doc_handbook", title="员工手册", content="全新内容：团建预算", visibility="all")
    assert "员工手册" in titles(await search(client, await auth("wangwu"), "团建"))
    assert "员工手册" not in titles(await search(client, await auth("wangwu"), "差旅报销"))


async def test_get_doc_404_when_not_allowed(client, auth):
    assert (await client.get("/oa/api/docs/doc_budget", headers=await auth("zhangsan"))).status_code == 404
    assert (await client.get("/oa/api/docs/doc_budget", headers=await auth("zhaoliu"))).status_code == 200
    assert (await client.get("/oa/api/docs/doc_legacy", headers=await auth("zhangsan"))).status_code == 404
    assert (await client.get("/oa/api/docs/nope", headers=await auth("zhangsan"))).status_code == 404


async def test_snippets_never_contain_forbidden_content(client, auth):
    for r in await search(client, await auth("zhangsan"), "预算 超支 年度"):
        assert "财务总监" not in r["snippet"]


async def test_query_with_fts_syntax_chars_is_safe(client, auth):
    await search(client, await auth("zhangsan"), '" OR 1=1 -- * ( NEAR AND')  # must not raise an FTS syntax error