"""Retriever interface + FTS5 implementation (docs/01 §6.4).

Permission info lives only in `documents`; it is JOINed at query time through
`visible_docs_clause`, the single place that encodes the access rule (§6.2).
"""

from dataclasses import dataclass
from typing import Protocol

import aiosqlite

from mock_internal import db
from mock_internal.auth.deps import Principal
from mock_internal.docs.tokenizer import tokenize

SNIPPET_CHARS = 300


@dataclass
class Hit:
    doc_id: str
    chunk_id: str
    title: str
    snippet: str
    score: float


class Retriever(Protocol):
    async def search(self, query: str, principal: Principal, top_k: int) -> list[Hit]: ...


def visible_docs_clause(p: Principal, alias: str = "d") -> tuple[str, list]:
    roles = sorted(p.roles)
    role_sql = f"{alias}.role IN ({','.join('?' * len(roles))})" if roles else "0"
    sql = (
        f"({alias}.status='active' AND ("
        f"{alias}.visibility='all' "
        f"OR ({alias}.visibility='department' AND {alias}.department_id=?) "
        f"OR ({alias}.visibility='role' AND {role_sql}) "
        f"OR {alias}.owner_uid=?))"
    )
    return sql, [p.department_id, *roles, p.uid]


class FtsRetriever:
    def __init__(self, conn: aiosqlite.Connection):
        self.conn = conn

    async def search(self, query: str, principal: Principal, top_k: int) -> list[Hit]:
        terms = tokenize(query)
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in dict.fromkeys(terms))
        clause, args = visible_docs_clause(principal)
        rows = await db.fetchall(
            self.conn,
            "SELECT c.chunk_id, c.doc_id, d.title, c.text, bm25(chunks_fts) AS score "
            "FROM chunks_fts "
            "JOIN chunks c ON c.chunk_id = chunks_fts.chunk_id "
            "JOIN documents d ON d.doc_id = c.doc_id "
            f"WHERE chunks_fts MATCH ? AND {clause} "
            "ORDER BY score LIMIT ?",
            [match, *args, top_k],
        )
        return [Hit(r["doc_id"], r["chunk_id"], r["title"], r["text"][:SNIPPET_CHARS], -r["score"]) for r in rows]