"""Job kind registry (docs/12 §7.1 layer two; docs/14 T2).

A *kind descriptor* declares everything the forwarding layer needs: which
internal system owns the work, the task-API paths to call, and the argument
schema shown to the model. Internal systems only expose a generic task API
(submit/status); they never learn about internal job ids (docs/12 §7.4).

Since docs/14 T2 the runtime kind surface is tenant config (control_plane/
tenants.py, DB-backed); JOB_KINDS here is the seed source for the 'default'
tenant and the JobKind dataclass below is the runtime type both paths share.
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
    args_extra: str = "ignore"  # pydantic extra policy for the args model

    def args_schema(self) -> dict:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return schema


# Args for the `media` kind. `extra="allow"` keeps the payload forward-
# compatible and lets test/simulation hooks (e.g. simulate_seconds) through
# without changing the public contract.
# NOTE: keep this as a comment, not a docstring — pydantic would inject a
# class docstring into the model-facing args_schema description.
class MediaArgs(BaseModel):
    model_config = ConfigDict(extra="allow")

    prompt: str = Field(min_length=1, max_length=2000,
                        description="要生成的媒体内容描述（纯文本画面/内容描述；不要填文件链接或 URL）")
    duration: float | None = Field(None, gt=0, description="时长（秒），视频类可选")


# v1 seed registry: one external kind backed by the mock's task API under OA.
# The 'default' tenant's job_kinds are derived from this list at seed time.
JOB_KINDS: list[JobKind] = [
    JobKind(
        kind="media",
        system=SYSTEM_OA,
        description="根据文字描述生成媒体资源（图片/视频）。仅支持按文本描述生成、可选时长；"
                    "不支持转码、剪辑或处理已有视频文件，不接受视频 URL 作为输入。"
                    "长耗时任务，立即返回 job_id，完成后自动通知。",
        args_model=MediaArgs,
        submit_path="/api/tasks",
        status_path="/api/tasks/{out_job_id}",
        args_extra="allow",
    ),
]