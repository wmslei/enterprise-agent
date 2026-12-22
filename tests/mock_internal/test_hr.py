import pytest

pytestmark = pytest.mark.anyio


async def test_hr_me_returns_emp_no_and_system(client, auth):
    body = (await client.get("/hr/api/me", headers=await auth("hr_zhangsan", system="hr"))).json()
    assert body["uid"] == "hr_zhangsan" and body["emp_no"] == "E003" and body["system"] == "hr"


async def test_hr_search_matches_name_emp_no_and_department(client, auth):
    h = await auth("hr_zhangsan", system="hr")
    by_name = (await client.get("/hr/employees", params={"query": "张三"}, headers=h)).json()["items"]
    assert [i["uid"] for i in by_name] == ["hr_zhangsan"]
    by_emp = (await client.get("/hr/employees", params={"query": "E002"}, headers=h)).json()["items"]
    assert [i["uid"] for i in by_emp] == ["hr_lisi"]
    by_dept = (await client.get("/hr/employees", params={"query": "采购部"}, headers=h)).json()["items"]
    assert {i["uid"] for i in by_dept} == {"hr_lisi", "hr_zhangsan", "hr_wangwu"}


async def test_hr_detail_includes_profile(client, auth):
    h = await auth("hr_zhangsan", system="hr")
    body = (await client.get("/hr/employees/hr_lisi", headers=h)).json()
    assert body["position"] == "采购部经理" and body["hire_date"] == "2020-03-01" and body["emp_no"] == "E002"
    assert (await client.get("/hr/employees/nope", headers=h)).status_code == 404


async def test_hr_endpoints_need_employees_scope(client, auth):
    h = await auth("hr_zhangsan", scope="profile", system="hr")
    assert (await client.get("/hr/api/me", headers=h)).status_code == 200
    assert (await client.get("/hr/employees", headers=h)).status_code == 403


async def test_tokens_do_not_cross_systems(client, auth):
    hr_h = await auth("hr_zhangsan", system="hr")
    oa_h = await auth("zhangsan")
    assert (await client.get("/hr/employees", headers=oa_h)).status_code == 403
    assert (await client.get("/oa/api/me", headers=hr_h)).status_code == 403
    assert (await client.get("/oa/api/me", headers=oa_h)).status_code == 200
    assert (await client.get("/hr/api/me", headers=hr_h)).status_code == 200