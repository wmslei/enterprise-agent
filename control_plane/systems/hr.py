"""HR business endpoints (employees) for one user.

Extends the generic SystemHandler transport with HR-specific API paths.
"""

from control_plane.systems.client import SystemHandler


class HrSystemHandler(SystemHandler):

    async def search_employees(self, query: str, top_k: int = 5) -> dict:
        return await self.request("GET", "/employees", params={"query": query, "top_k": top_k})

    async def get_employee(self, uid: str) -> dict:
        return await self.request("GET", f"/employees/{uid}")