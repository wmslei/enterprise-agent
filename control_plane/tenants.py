"""Per-tenant tool / job-kind configuration (docs/14 T2, T4).

Tenant config lives in the `tenants` table (decision 5: DB-backed, with a
pre-seeded 'default' row). Each row declares, for one tenant:

  - tools: what the model may call. Declarative-first (decision 2): a thin
    forwarding tool carries an `endpoint` template executed generically
    against the owning system's API; an orchestrating tool references a
    built-in code handler by name (`handler`), keeping the Python Tool
    implementations as a plugin library.
  - job_kinds: external job kinds forwarded to the owning system's task API.
  - acl: who may see/use each tool/kind (`*`, `user:<id>`, `role:<name>`);
    enforced by `acl_allows` at list/call time (docs/14 T4).

Systems themselves stay global (OAUTH_SYSTEMS_JSON, docs/10 §3): one panel
deployment talks to one set of internal systems; tenants differ in which
tools/kinds they expose. Per-tenant system registries are a later step.
"""

import json
import logging
import re
from dataclasses import dataclass
from typing import Literal, Optional

import aiosqlite
from pydantic import BaseModel, ConfigDict, Field, create_model

from common import clock
from control_plane import db
from control_plane.jobs.registry import JOB_KINDS, JobKind
from control_plane.mcp_server.tools import PLUGINS, build_tools

log = logging.getLogger("control_plane")

DEFAULT_TENANT_ID = "default"

_NAME_RE = re.compile(r"^[a-z0-9_]+$")
_RISKS = ("read", "propose", "write")
_PLACEHOLDER_RE = re.compile(r"^\{(\w+)\}$")
_HTTP_METHODS = ("GET", "POST", "PATCH", "PUT", "DELETE")
_ACL_RULE_RE = re.compile(r"^(\*|user:[a-z0-9_.-]+|role:[a-z0-9_.-]+)$")


class TenantConfigError(ValueError):
    """Malformed tenant config. Fail fast at parse/seed time; the request
    path treats an invalid config as "this tenant has nothing" (never 500s,
    never leaks another tenant's surface)."""


# --- JSON schema -> pydantic model -----------------------------------------------

def build_args_model(name: str, schema: dict, *, extra: str = "ignore") -> type[BaseModel]:
    """Rebuild a validation model from a stored args JSON schema.

    The DB config is the contract after seeding: names/descriptions/schemas in
    the table drive both tools/list output and tools/call validation, so the
    pydantic classes in tools/oa.py, tools/hr.py and jobs/registry.py are only
    the seed-time source of those schemas. Covers the subset the built-in
    schemas use (string/int/float/bool, enum, optional-via-anyOf-with-null,
    min/max length and value constraints, defaults); anything else raises
    TenantConfigError instead of silently dropping validation.
    """
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise TenantConfigError(f"args_schema must be a JSON object schema, got: {schema!r}")
    props = schema.get("properties") or {}
    if not isinstance(props, dict):
        raise TenantConfigError("args_schema.properties must be an object")
    required = set(schema.get("required") or [])
    fields: dict = {}
    for pname, pspec in props.items():
        if not _NAME_RE.match(pname):
            raise TenantConfigError(f"invalid argument name in args_schema: {pname!r}")
        annotation, kwargs = _convert_property(pspec)
        if pname in required:
            fields[pname] = (annotation, Field(..., **kwargs))
        else:
            default = pspec.get("default", None) if isinstance(pspec, dict) else None
            fields[pname] = (annotation, Field(default, **kwargs))
    try:
        return create_model(name, __config__=ConfigDict(extra=extra), **fields)
    except Exception as e:  # create_model rejects bad constraints etc.
        raise TenantConfigError(f"cannot build args model {name!r}: {e}") from e


def _convert_property(pspec) -> tuple[object, dict]:
    if not isinstance(pspec, dict):
        raise TenantConfigError(f"property schema must be an object: {pspec!r}")
    description = pspec.get("description")
    kwargs: dict = {"description": description} if description else {}

    any_of = pspec.get("anyOf")
    if any_of is not None:
        # Optional[T] renders as anyOf [T-schema, {"type": "null"}]; a single
        # non-null branch is the only shape we support.
        branches = [b for b in any_of if not (isinstance(b, dict) and b.get("type") == "null")]
        if len(branches) != 1 or len(branches) == len(any_of):
            raise TenantConfigError(f"unsupported anyOf schema: {pspec!r}")
        inner, inner_kw = _convert_property(branches[0])
        kwargs.update(inner_kw)
        return Optional[inner], kwargs

    if "enum" in pspec:
        values = tuple(pspec["enum"])
        if not values or not all(isinstance(v, (str, int)) and not isinstance(v, bool) for v in values):
            raise TenantConfigError(f"enum values must be non-empty str/int: {pspec!r}")
        return Literal[tuple(values)], kwargs  # type: ignore[valid-type]

    ptype = pspec.get("type")
    if ptype == "string":
        annotation: object = str
    elif ptype == "integer":
        annotation = int
    elif ptype == "number":
        annotation = float
    elif ptype == "boolean":
        annotation = bool
    else:
        raise TenantConfigError(f"unsupported property type {ptype!r} in: {pspec!r}")

    for schema_key, kwarg in (("minLength", "min_length"), ("maxLength", "max_length"),
                              ("minimum", "ge"), ("maximum", "le"),
                              ("exclusiveMinimum", "gt"), ("exclusiveMaximum", "lt")):
        if schema_key in pspec:
            kwargs[kwarg] = pspec[schema_key]
    return annotation, kwargs


# --- tenant config model ------------------------------------------------------------

@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    args_schema: dict
    risk: str
    system: str
    handler: str | None    # code-plugin name (orchestrating tools)
    endpoint: dict | None  # declarative template (thin forwarding tools)
    args_model: type[BaseModel]


@dataclass(frozen=True)
class TenantConfig:
    tenant_id: str
    tools: tuple[ToolDef, ...]
    job_kinds: tuple[JobKind, ...]
    acl: dict  # {"tools": {name: [rules]}, "job_kinds": {name: [rules]}}

    def tool(self, name: str) -> ToolDef | None:
        for t in self.tools:
            if t.name == name:
                return t
        return None

    def kind(self, kind: str) -> JobKind | None:
        for k in self.job_kinds:
            if k.kind == kind:
                return k
        return None


def acl_allows(acl: dict, section: str, name: str, agent_user_id: str | None) -> bool:
    """Layer-one tenant ACL (docs/14 §4.2): may this user see/use `name`?

    Entry lookup: exact `name` entry first, then the `"*"` wildcard entry.
    No entry at all -> deny (fail-closed). Rules:
      - `*`          -> allow;
      - `user:<id>`  -> allow when it equals the calling agent_user_id;
      - `role:<x>`   -> never matches in v1 (no user-role source yet;
                        fail-closed, docs/14 §4.2).
    """
    entries = (acl or {}).get(section) or {}
    rules = entries.get(name)
    if rules is None:
        rules = entries.get("*")
    if not rules:
        return False
    for rule in rules:
        if rule == "*":
            return True
        if rule.startswith("user:") and agent_user_id and rule == "user:" + agent_user_id:
            return True
    return False


def parse_tenant_config(raw: dict, *, known_systems: set[str] | None = None) -> TenantConfig:
    """Validate a config dict and build its runtime defs. Raises TenantConfigError
    on anything malformed — including a system or handler the panel cannot serve."""
    if not isinstance(raw, dict):
        raise TenantConfigError(f"tenant config must be an object, got: {type(raw).__name__}")
    tenant_id = raw.get("tenant_id")
    if not isinstance(tenant_id, str) or not _NAME_RE.match(tenant_id):
        raise TenantConfigError(f"invalid tenant_id: {tenant_id!r}")

    tools_raw = raw.get("tools") or []
    if not isinstance(tools_raw, list):
        raise TenantConfigError("tools must be a list")
    tools = []
    seen = set()
    for item in tools_raw:
        t = _parse_tool(item, known_systems)
        if t.name in seen:
            raise TenantConfigError(f"duplicate tool name in tenant {tenant_id}: {t.name!r}")
        seen.add(t.name)
        tools.append(t)

    kinds_raw = raw.get("job_kinds") or []
    if not isinstance(kinds_raw, list):
        raise TenantConfigError("job_kinds must be a list")
    kinds = []
    seen_kinds = set()
    for item in kinds_raw:
        k = _parse_kind(item, tenant_id, known_systems)
        if k.kind in seen_kinds:
            raise TenantConfigError(f"duplicate job kind in tenant {tenant_id}: {k.kind!r}")
        seen_kinds.add(k.kind)
        kinds.append(k)

    acl = raw.get("acl") or {}
    if not isinstance(acl, dict):
        raise TenantConfigError("acl must be an object")
    acl_out = {}
    for section in ("tools", "job_kinds"):
        entries = acl.get(section) or {}
        if not isinstance(entries, dict):
            raise TenantConfigError(f"acl.{section} must be an object")
        clean = {}
        for name, rules in entries.items():
            if not isinstance(rules, list) or not rules or not all(isinstance(r, str) for r in rules):
                raise TenantConfigError(f"acl.{section}[{name!r}] must be a non-empty list of rules")
            for r in rules:
                if not _ACL_RULE_RE.match(r):
                    raise TenantConfigError(f"invalid acl rule {r!r} in {section}[{name!r}]")
            clean[name] = rules
        acl_out[section] = clean

    return TenantConfig(tenant_id=tenant_id, tools=tuple(tools), job_kinds=tuple(kinds), acl=acl_out)


def _parse_tool(item, known_systems) -> ToolDef:
    where = "tool"
    if not isinstance(item, dict):
        raise TenantConfigError(f"{where} config must be an object: {item!r}")
    name = item.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise TenantConfigError(f"{where} name must match [a-z0-9_]+: {name!r}")
    description = item.get("description")
    if not isinstance(description, str) or not description:
        raise TenantConfigError(f"tool {name!r}: description is required")
    risk = item.get("risk")
    if risk not in _RISKS:
        raise TenantConfigError(f"tool {name!r}: risk must be one of {_RISKS}, got {risk!r}")
    system = item.get("system")
    if known_systems is not None and system not in known_systems:
        raise TenantConfigError(f"tool {name!r} declares unknown system: {system!r}")
    handler, endpoint = item.get("handler"), item.get("endpoint")
    if (handler is None) == (endpoint is None):
        raise TenantConfigError(f"tool {name!r}: exactly one of handler/endpoint is required")
    if handler is not None:
        if not isinstance(handler, str) or handler not in PLUGINS:
            raise TenantConfigError(f"tool {name!r}: unknown handler {handler!r} "
                                    f"(available: {sorted(PLUGINS)})")
        endpoint = None
    else:
        _validate_endpoint(name, handler, endpoint, item.get("args_schema"))
    args_schema = item.get("args_schema") or {}
    args_extra = item.get("args_extra", "ignore")
    if args_extra not in ("ignore", "allow", "forbid"):
        raise TenantConfigError(f"tool {name!r}: args_extra must be ignore/allow/forbid")
    model = build_args_model(f"Tenant{tenant_cap(name)}Tool", args_schema, extra=args_extra)
    return ToolDef(name=name, description=description, args_schema=args_schema, risk=risk,
                   system=system, handler=handler, endpoint=endpoint, args_model=model)


def _parse_kind(item, tenant_id: str, known_systems) -> JobKind:
    if not isinstance(item, dict):
        raise TenantConfigError(f"job kind config must be an object: {item!r}")
    kind = item.get("kind")
    if not isinstance(kind, str) or not _NAME_RE.match(kind):
        raise TenantConfigError(f"job kind name must match [a-z0-9_]+: {kind!r}")
    system = item.get("system")
    if known_systems is not None and system not in known_systems:
        raise TenantConfigError(f"job kind {kind!r} declares unknown system: {system!r}")
    description = item.get("description")
    if not isinstance(description, str) or not description:
        raise TenantConfigError(f"job kind {kind!r}: description is required")
    submit_path = item.get("submit_path")
    status_path = item.get("status_path")
    if not isinstance(submit_path, str) or not submit_path.startswith("/"):
        raise TenantConfigError(f"job kind {kind!r}: submit_path must be an absolute path")
    if not isinstance(status_path, str) or "{out_job_id}" not in status_path:
        raise TenantConfigError(f"job kind {kind!r}: status_path must contain {{out_job_id}}")
    args_schema = item.get("args_schema") or {}
    args_extra = item.get("args_extra", "ignore")
    if args_extra not in ("ignore", "allow", "forbid"):
        raise TenantConfigError(f"job kind {kind!r}: args_extra must be ignore/allow/forbid")
    model = build_args_model(f"Tenant{tenant_cap(tenant_id)}{tenant_cap(kind)}Kind",
                             args_schema, extra=args_extra)
    return JobKind(kind=kind, system=system, description=description, args_model=model,
                   submit_path=submit_path, status_path=status_path, args_extra=args_extra)


def _validate_endpoint(tool_name, handler, endpoint, args_schema) -> None:
    if not isinstance(endpoint, dict):
        raise TenantConfigError(f"tool {tool_name!r}: endpoint must be an object")
    method = endpoint.get("method")
    if method not in _HTTP_METHODS:
        raise TenantConfigError(f"tool {tool_name!r}: endpoint.method must be one of {_HTTP_METHODS}")
    path = endpoint.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        raise TenantConfigError(f"tool {tool_name!r}: endpoint.path must be an absolute path")
    props = set((args_schema or {}).get("properties") or {})
    for placeholder in re.findall(r"\{(\w+)\}", path):
        if placeholder not in props:
            raise TenantConfigError(f"tool {tool_name!r}: endpoint path placeholder "
                                    f"{{{placeholder}}} is not in args_schema")
    for part in ("query", "body"):
        values = endpoint.get(part) or {}
        if not isinstance(values, dict):
            raise TenantConfigError(f"tool {tool_name!r}: endpoint.{part} must be an object")
        for key, tpl in values.items():
            if isinstance(tpl, str):
                m = _PLACEHOLDER_RE.match(tpl)
                if m and m.group(1) not in props:
                    raise TenantConfigError(f"tool {tool_name!r}: endpoint.{part}[{key!r}] "
                                            f"placeholder {{{m.group(1)}}} is not in args_schema")


def tenant_cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


# --- endpoint template execution (thin forwarding tools) ------------------------------

async def call_endpoint(hub, user, tdef: ToolDef, args: BaseModel) -> dict:
    """Render a declarative endpoint template against the tool's args and call
    the owning system. Placeholders are exact-match "{field}" values; a None
    arg value drops the key (optional filters), matching the hand-written
    handlers' omit-None semantics."""
    ep = tdef.endpoint or {}
    dump = args.model_dump()
    path = ep["path"].format(**dump)

    def _render(tpl):
        if isinstance(tpl, str):
            m = _PLACEHOLDER_RE.match(tpl)
            if m:
                return dump.get(m.group(1))
        return tpl

    params = {k: _render(v) for k, v in (ep.get("query") or {}).items()}
    params = {k: v for k, v in params.items() if v is not None}
    body = {k: _render(v) for k, v in (ep.get("body") or {}).items()}
    body = {k: v for k, v in body.items() if v is not None}
    return await hub.systems.for_user(user.agent_user_id, tdef.system).request(
        ep["method"], path, params=params or None, json=body or None)


# --- store ----------------------------------------------------------------------------

class TenantStore:
    """DB-backed tenant config with a small updated_at-keyed cache."""

    def __init__(self, conn: aiosqlite.Connection, *, known_systems: set[str] | None = None):
        self.conn = conn
        self.known_systems = known_systems
        self._cache: dict[str, tuple[float, TenantConfig]] = {}

    async def get(self, tenant_id: str) -> TenantConfig | None:
        row = await db.fetchone(self.conn,
                                "SELECT config_json, updated_at FROM tenants WHERE tenant_id=?",
                                tenant_id)
        if row is None:
            return None
        hit = self._cache.get(tenant_id)
        if hit is not None and hit[0] == row["updated_at"]:
            return hit[1]
        try:
            raw_cfg = json.loads(row["config_json"])
        except ValueError as e:  # json.JSONDecodeError ⊂ ValueError: a corrupted
            # row must surface as TenantConfigError so every caller (seed,
            # resolve_tenant, all) degrades instead of crashing
            raise TenantConfigError(
                f"tenant {tenant_id!r} config_json is not valid JSON: {e}") from e
        try:
            cfg = parse_tenant_config(raw_cfg, known_systems=self.known_systems)
        except TenantConfigError:
            self._cache.pop(tenant_id, None)
            raise
        if cfg.tenant_id != tenant_id:
            raise TenantConfigError(f"tenants row key {tenant_id!r} != config tenant_id {cfg.tenant_id!r}")
        self._cache[tenant_id] = (row["updated_at"], cfg)
        return cfg

    async def all(self) -> list[TenantConfig]:
        rows = await db.fetchall(self.conn, "SELECT tenant_id FROM tenants ORDER BY tenant_id")
        out = []
        for r in rows:
            cfg = await self.get(r["tenant_id"])
            if cfg is not None:
                out.append(cfg)
        return out

    async def upsert(self, tenant_id: str, config: dict) -> TenantConfig:
        """Validate-then-write (used by seeding and ops); bumps updated_at."""
        cfg = parse_tenant_config(config, known_systems=self.known_systems)
        now = clock.now()
        existing = await db.fetchone(self.conn, "SELECT created_at FROM tenants WHERE tenant_id=?", tenant_id)
        if existing:
            await db.run(self.conn,
                         "UPDATE tenants SET config_json=?, updated_at=? WHERE tenant_id=?",
                         json.dumps(config, ensure_ascii=False), now, tenant_id)
        else:
            await db.run(self.conn,
                         "INSERT INTO tenants(tenant_id, config_json, created_at, updated_at) "
                         "VALUES(?,?,?,?)",
                         tenant_id, json.dumps(config, ensure_ascii=False), now, now)
        self._cache.pop(tenant_id, None)
        return cfg


# --- default tenant seed (decision 5: pre-built 'default' row) --------------------------

# Thin forwarding tools migrate to declarative endpoint templates (docs/14 §4.1);
# the Python handlers stay in the plugin library for tenants that prefer them.
THIN_ENDPOINTS: dict[str, dict] = {
    "search_docs": {"method": "POST", "path": "/api/docs/search",
                    "body": {"query": "{query}", "top_k": "{top_k}"}},
    "get_doc": {"method": "GET", "path": "/api/docs/{doc_id}"},
    "list_pending_approvals": {"method": "GET", "path": "/api/approvals",
                               "query": {"role": "approver", "limit": 50, "status": "pending"}},
    "get_approval": {"method": "GET", "path": "/api/approvals/{approval_id}"},
    "list_my_approvals": {"method": "GET", "path": "/api/approvals",
                          "query": {"role": "applicant", "limit": 50, "status": "{status}"}},
    "search_employees": {"method": "GET", "path": "/employees",
                         "query": {"query": "{query}", "top_k": "{top_k}"}},
}


def default_tenant_config() -> dict:
    """The seed config for the 'default' tenant, derived from the built-in
    definitions (tools/hr.py, tools/oa.py, jobs/registry.py) so there is no
    hand-written duplication of names, descriptions or schemas."""
    tools = []
    for t in build_tools():
        schema = t.args.model_json_schema()
        schema.pop("title", None)
        entry = {"name": t.name, "description": t.description, "args_schema": schema,
                 "risk": t.risk, "system": t.system}
        if t.name in THIN_ENDPOINTS:
            entry["endpoint"] = THIN_ENDPOINTS[t.name]
        else:
            entry["handler"] = t.name
        tools.append(entry)
    kinds = []
    for k in JOB_KINDS:
        kinds.append({"kind": k.kind, "system": k.system, "description": k.description,
                      "args_schema": k.args_schema(), "submit_path": k.submit_path,
                      "status_path": k.status_path, "args_extra": k.args_extra})
    return {"tenant_id": DEFAULT_TENANT_ID, "tools": tools, "job_kinds": kinds,
            "acl": {"tools": {"*": ["*"]}, "job_kinds": {"*": ["*"]}}}


async def seed_default_tenant(store: TenantStore) -> bool:
    """Ensure the 'default' tenant row exists and parses (docs/14 decision 5).
    Returns True when the row was inserted."""
    existing = await db.fetchone(store.conn, "SELECT 1 FROM tenants WHERE tenant_id=?", DEFAULT_TENANT_ID)
    if existing:
        try:
            await store.get(DEFAULT_TENANT_ID)  # validate the existing row too
        except TenantConfigError as e:
            # A broken default row must not brick startup (docs/14 §5): the panel
            # comes up and requests to this tenant degrade to an empty surface
            # (resolve_tenant) until the row — or the env that broke it — is fixed.
            log.error("default tenant config is invalid; the default tenant has no "
                      "surface until it is fixed: %s", e)
        return False
    config = default_tenant_config()
    await store.upsert(DEFAULT_TENANT_ID, config)
    log.info("seeded default tenant config (%d tools, %d job kinds)",
             len(config["tools"]), len(config["job_kinds"]))
    return True


async def resolve_tenant(hub, tenant_id: str):
    """Config for `tenant_id`, or None when the tenant is unknown or its config
    is invalid. An invalid config is audited and logged; callers must treat None
    as "this tenant has nothing" so a broken config neither 500s the request
    nor leaks another tenant's surface (docs/14 §5)."""
    try:
        return await hub.tenants.get(tenant_id)
    except TenantConfigError as e:
        await hub.audit.write(None, "mcp", "tenant.config_invalid", tenant_id, {"error": str(e)})
        log.warning("tenant %s has invalid config: %s", tenant_id, e)
        return None