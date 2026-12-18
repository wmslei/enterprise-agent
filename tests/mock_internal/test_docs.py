from mock_internal.docs.api import save_document
from mock_internal.docs.tokenizer import tokenize


def search(client, headers, q, k=10):
    r = client.post("/api/docs/search", headers=headers, json={"query": q, "top_k": k})
    assert r.status_code == 200
    return r.json()["results"]


def titles(results):
    return {r["title"] for r in results}


def test_tokenizer():
    assert tokenize("差旅报销") == ["差旅", "旅报", "报销"]
    assert tokenize("Hello World 差") == ["hello", "world", "差"]


def test_department_and_role_visibility(client, auth):
    assert "采购管理制度" in titles(search(client, auth("zhangsan"), "采购审批"))
    assert "采购管理制度" not in titles(search(client, auth("zhaoliu"), "采购审批"))
    assert "财务预算明细" in titles(search(client, auth("zhaoliu"), "年度预算"))
    assert "财务预算明细" not in titles(search(client, auth("zhangsan"), "年度预算"))


def test_private_and_archived(client, auth):
    assert "张三的个人备忘" in titles(search(client, auth("zhangsan"), "比价"))
    assert "张三的个人备忘" not in titles(search(client, auth("wangwu"), "比价"))
    for uid in ("zhangsan", "admin", "lisi"):
        assert "已下线的旧制度" not in titles(search(client, auth(uid), "报销旧规定"))


def test_chinese_and_case_insensitive(client, auth):
    assert "员工手册" in titles(search(client, auth("wangwu"), "差旅报销"))
    assert search(client, auth("wangwu"), "dETAILS") == []


def test_english_case_insensitive(client, auth, conn):
    save_document(conn, doc_id="doc_en", title="Security Policy", content="Enable FileVault encryption.",
                  visibility="all")
    assert titles(search(client, auth("wangwu"), "filevault")) == {"Security Policy"}
    assert titles(search(client, auth("wangwu"), "FILEVAULT")) == {"Security Policy"}


def test_acl_change_applies_without_reindex(client, auth, conn):
    before = conn.execute("SELECT COUNT(*) c FROM chunks_fts").fetchone()["c"]
    assert "采购管理制度" not in titles(search(client, auth("zhaoliu"), "采购审批"))
    doc = conn.execute("SELECT * FROM documents WHERE doc_id='doc_procurement'").fetchone()
    save_document(conn, doc_id="doc_procurement", title=doc["title"], content=doc["content"], visibility="all")
    assert "采购管理制度" in titles(search(client, auth("zhaoliu"), "采购审批"))
    assert conn.execute("SELECT COUNT(*) c FROM chunks_fts").fetchone()["c"] == before


def test_content_edit_reindexes(client, auth, conn):
    save_document(conn, doc_id="doc_handbook", title="员工手册", content="全新内容：团建预算", visibility="all")
    assert "员工手册" in titles(search(client, auth("wangwu"), "团建"))
    assert "员工手册" not in titles(search(client, auth("wangwu"), "差旅报销"))


def test_get_doc_404_when_not_allowed(client, auth):
    assert client.get("/api/docs/doc_budget", headers=auth("zhangsan")).status_code == 404
    assert client.get("/api/docs/doc_budget", headers=auth("zhaoliu")).status_code == 200
    assert client.get("/api/docs/doc_legacy", headers=auth("zhangsan")).status_code == 404
    assert client.get("/api/docs/nope", headers=auth("zhangsan")).status_code == 404


def test_snippets_never_contain_forbidden_content(client, auth):
    for r in search(client, auth("zhangsan"), "预算 超支 年度"):
        assert "财务总监" not in r["snippet"]


def test_query_with_fts_syntax_chars_is_safe(client, auth):
    search(client, auth("zhangsan"), '" OR 1=1 -- * ( NEAR AND')  # must not raise an FTS syntax error
