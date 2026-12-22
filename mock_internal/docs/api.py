from dataclasses import asdict

import aiosqlite
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from common import clock
from common.errors import ApiError
from common.ids import new_id
from mock_internal import db
from mock_internal.auth.deps import Principal, get_conn, principal_dep
from mock_internal.docs import chunker
from mock_internal.docs.retriever import FtsRetriever, visible_docs_clause
from mock_internal.docs.tokenizer import tokenize

router = APIRouter(prefix="/api/docs")
read = principal_dep("docs:read", system="oa")


async def _reindex(conn: aiosqlite.Connection, doc_id: str, title: str, content: str) -> None:
    """Only content is indexed; ACL columns are never copied into the index."""
    old = await db.fetchall(conn, "SELECT chunk_id FROM chunks WHERE doc_id=?", doc_id)
    for r in old:
        await db.run(conn, "DELETE FROM chunks_fts WHERE chunk_id=?", r["chunk_id"])
    await db.run(conn, "DELETE FROM chunks WHERE doc_id=?", doc_id)
    for seq, text in enumerate(chunker.chunk(f"{title}\n{content}")):
        cid = new_id("ch")
        await db.run(conn, "INSERT INTO chunks(chunk_id,doc_id,seq,text) VALUES(?,?,?,?)", cid, doc_id, seq, text)
        await db.run(conn, "INSERT INTO chunks_fts(tokens,chunk_id) VALUES(?,?)", " ".join(tokenize(text)), cid)


def _check_visibility(visibility: str, department_id: str | None, role: str | None, owner_uid: str | None) -> None:
    if visibility not in ("all", "department", "role", "private"):
        raise ApiError(422, "validation_error", "bad visibility")
    if (visibility == "department" and not department_id) or (visibility == "role" and not role) or (
        visibility == "private" and not owner_uid
    ):
        raise ApiError(422, "validation_error", f"visibility={visibility} requires its target field")


async def save_document(
    conn: aiosqlite.Connection,
    *,
    doc_id: str | None,
    title: str,
    content: str,
    visibility: str,
    department_id: str | None = None,
    role: str | None = None,
    owner_uid: str | None = None,
) -> str:
    _check_visibility(visibility, department_id, role, owner_uid)
    department_id, role, owner_uid = department_id or None, role or None, owner_uid or None
    async with db.tx(conn):
        if doc_id and await db.fetchone(conn, "SELECT 1 AS x FROM documents WHERE doc_id=?", doc_id):
            prev = await db.fetchone(conn, "SELECT content,title FROM documents WHERE doc_id=?", doc_id)
            await db.run(
                conn,
                "UPDATE documents SET title=?,content=?,visibility=?,department_id=?,role=?,owner_uid=?,updated_at=?"
                " WHERE doc_id=?",
                title, content, visibility, department_id, role, owner_uid, clock.now(), doc_id,
            )
            if (prev["title"], prev["content"]) != (title, content):  # ACL-only edits need no reindex
                await _reindex(conn, doc_id, title, content)
        else:
            doc_id = doc_id or new_id("doc")
            await db.run(
                conn,
                "INSERT INTO documents(doc_id,title,content,owner_uid,visibility,department_id,role,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)",
                doc_id, title, content, owner_uid, visibility, department_id, role, clock.now(),
            )
            await _reindex(conn, doc_id, title, content)
    return doc_id


async def set_archived(conn: aiosqlite.Connection, doc_id: str, archived: bool) -> None:
    async with db.tx(conn):
        n = await db.run(
            conn,
            "UPDATE documents SET status=?, updated_at=? WHERE doc_id=?",
            "archived" if archived else "active", clock.now(), doc_id,
        )
        if n == 0:
            raise ApiError(404, "not_found", "document not found")


class SearchBody(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(5, ge=1, le=20)


@router.post("/search")
async def search(body: SearchBody, p: Principal = Depends(read), conn: aiosqlite.Connection = Depends(get_conn)):
    hits = await FtsRetriever(conn).search(body.query, p, body.top_k)
    return {"results": [asdict(h) for h in hits]}


@router.get("/{doc_id}")
async def get_doc(doc_id: str, p: Principal = Depends(read), conn: aiosqlite.Connection = Depends(get_conn)):
    clause, args = visible_docs_clause(p)
    row = await db.fetchone(
        conn,
        f"SELECT d.doc_id,d.title,d.content,d.updated_at FROM documents d WHERE d.doc_id=? AND {clause}",
        [doc_id, *args],
    )
    if not row:
        raise ApiError(404, "not_found", "document not found")
    return dict(row)