"""Retain explicit SSE error labels without replacing the SDK's chunk types."""
from typing import Generic, TypeVar, get_args, get_origin

from openai import BaseModel, OpenAI, Stream

from backend.providers.stream_http import StreamLabelError

_Chunk = TypeVar("_Chunk")


class _Frame(BaseModel, Generic[_Chunk]):
    event: str | None = None
    data: _Chunk


class _LabeledStream(Stream[_Chunk]):
    secret_values: tuple[str, ...]

    def __iter__(self):
        return self

    def __next__(self):
        frame = super().__next__()
        if frame.event != "error":
            return frame.data
        self.close()
        fields = frame.data
        if isinstance(fields, BaseModel):
            fields = fields.model_dump(exclude_none=True)
        if not isinstance(fields, dict):
            fields = {"message": fields} if isinstance(fields, str) else {}
        response = fields.get("response")
        if isinstance(response, dict) and isinstance(response.get("error"), dict):
            fields = {**fields, **response["error"]}
        raise StreamLabelError(fields, self.secret_values)


class LabeledOpenAI(OpenAI):
    secret_values: tuple[str, ...]

    def post(self, path, *, options=None, stream=False, stream_cls=None, **kwargs):
        # The SDK constructs the same typed chunk inside data, using its own
        # SSE parser, byte stream and cancellation/close implementation.
        if stream and get_origin(stream_cls) is Stream:
            options = {**(options or {}), "synthesize_event_and_data": True}
            stream_cls = _LabeledStream[_Frame[get_args(stream_cls)[0]]]
        result = super().post(path, options=options or {}, stream=stream, stream_cls=stream_cls, **kwargs)
        if isinstance(result, _LabeledStream):
            result.secret_values = self.secret_values
        return result
