"""Job kind registry (docs/12 §7.1 layer two).

A *kind descriptor* declares, in panel code, everything the forwarding layer
needs: which internal system owns the work, the task-API paths to call, and the
argument schema shown to the model. Internal systems only expose a generic
task API (submit/status); they never learn about internal job ids (docs/12
§7.4). This mirrors the tools/oa.py, tools/hr.py precedent — descriptors live
here, handlers stay generic.
"""

from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from control_plane.systems import SYSTEM_OA


@dataclass(frozen=True)
class JobKind:
    kind: str
    system: str
    description: str
    args_model: type[BaseModel]
    submit_path: str            # POST  <submit_path>            {kind, args}
    status_path: str            # GET   status_path.format(out_job_id=...)

    def args_schema(self) -> dict:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return schema


class MediaArgs(BaseModel):
    """Args for the `media` kind. `extra="allow"` keeps the payload forward-
    compatible and lets test/simulation hooks (e.g. simulate_seconds) through
    without changing the public contract."""
    model_config = ConfigDict(extra="allow")

    prompt: str = Field(min_length=1, max_length=2000, description="要生成的媒体内容描述")
    duration: float | None = Field(None, gt=0, description="时长（秒），视频类可选")


# v1 registry: one external kind backed by the mock's task API under OA.
JOB_KINDS: list[JobKind] = [
    JobKind(
        kind="media",
        system=SYSTEM_OA,
        description="生成媒体资源（图片/视频）。长耗时任务，立即返回 job_id，完成后自动通知。",
        args_model=MediaArgs,
        submit_path="/api/tasks",
        status_path="/api/tasks/{out_job_id}",
    ),
]

_BY_KIND = {k.kind: k for k in JOB_KINDS}


def get_kind(kind: str) -> JobKind | None:
    return _BY_KIND.get(kind)