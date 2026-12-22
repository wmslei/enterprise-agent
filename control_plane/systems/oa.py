"""OA business endpoints (docs, approvals) for one user.

Extends the generic SystemHandler transport with OA-specific API paths.
"""

from control_plane.systems.client import SystemHandler


class OaSystemHandler(SystemHandler):

    async def search_docs(self, query: str, top_k: int = 5) -> dict:
        return await self.request("POST", "/api/docs/search", json={"query": query, "top_k": top_k})

    async def get_doc(self, doc_id: str) -> dict:
        return await self.request("GET", f"/api/docs/{doc_id}")

    async def list_approvals(self, role: str = "approver", status: str | None = "pending") -> dict:
        params = {"role": role, "limit": 50}
        if status:
            params["status"] = status
        return await self.request("GET", "/api/approvals", params=params)

    async def get_approval(self, approval_id: str) -> dict:
        return await self.request("GET", f"/api/approvals/{approval_id}")

    async def create_approval(self, type_: str, title: str, reason: str = "",
                              amount: float | None = None) -> dict:
        return await self.request(
            "POST", "/api/approvals",
            json={"type": type_, "title": title, "reason": reason, "amount": amount},
        )

    async def update_approval(self, approval_id: str, *, title: str | None = None,
                              reason: str | None = None, amount: float | None = None) -> dict:
        return await self.request("PATCH", f"/api/approvals/{approval_id}",
                                  json={"title": title, "reason": reason, "amount": amount})

    async def withdraw_approval(self, approval_id: str) -> dict:
        return await self.request("POST", f"/api/approvals/{approval_id}/withdraw")

    async def decide(self, approval_id: str, decision: str, version: int, comment: str | None,
                     idempotency_key: str) -> dict:
        return await self.request(
            "POST", f"/api/approvals/{approval_id}/decision",
            json={"decision": decision, "version": version, "comment": comment},
            headers={"Idempotency-Key": idempotency_key},
        )