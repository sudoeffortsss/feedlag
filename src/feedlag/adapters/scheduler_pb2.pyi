from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import Any as _Any, ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Update(_message.Message):
    __slots__ = ("package", "rev", "seq", "deleted", "seen_at")
    PACKAGE_FIELD_NUMBER: _ClassVar[int]
    REV_FIELD_NUMBER: _ClassVar[int]
    SEQ_FIELD_NUMBER: _ClassVar[int]
    DELETED_FIELD_NUMBER: _ClassVar[int]
    SEEN_AT_FIELD_NUMBER: _ClassVar[int]
    package: str
    rev: int
    seq: int
    deleted: bool
    seen_at: float
    def __init__(self, package: _Optional[str] = ..., rev: _Optional[int] = ..., seq: _Optional[int] = ..., deleted: _Optional[bool] = ..., seen_at: _Optional[float] = ...) -> None: ...

class SubmitRequest(_message.Message):
    __slots__ = ("updates", "wait_ms")
    UPDATES_FIELD_NUMBER: _ClassVar[int]
    WAIT_MS_FIELD_NUMBER: _ClassVar[int]
    updates: _containers.RepeatedCompositeFieldContainer[Update]
    wait_ms: int
    def __init__(self, updates: _Optional[_Iterable[_Union[Update, _Mapping[_Any, _Any]]]] = ..., wait_ms: _Optional[int] = ...) -> None: ...

class SubmitReply(_message.Message):
    __slots__ = ("added",)
    ADDED_FIELD_NUMBER: _ClassVar[int]
    added: int
    def __init__(self, added: _Optional[int] = ...) -> None: ...

class FromWorker(_message.Message):
    __slots__ = ("hello", "beat", "want", "done", "later", "slow_down")
    HELLO_FIELD_NUMBER: _ClassVar[int]
    BEAT_FIELD_NUMBER: _ClassVar[int]
    WANT_FIELD_NUMBER: _ClassVar[int]
    DONE_FIELD_NUMBER: _ClassVar[int]
    LATER_FIELD_NUMBER: _ClassVar[int]
    SLOW_DOWN_FIELD_NUMBER: _ClassVar[int]
    hello: Hello
    beat: Beat
    want: Want
    done: Done
    later: Later
    slow_down: SlowDown
    def __init__(self, hello: _Optional[_Union[Hello, _Mapping[_Any, _Any]]] = ..., beat: _Optional[_Union[Beat, _Mapping[_Any, _Any]]] = ..., want: _Optional[_Union[Want, _Mapping[_Any, _Any]]] = ..., done: _Optional[_Union[Done, _Mapping[_Any, _Any]]] = ..., later: _Optional[_Union[Later, _Mapping[_Any, _Any]]] = ..., slow_down: _Optional[_Union[SlowDown, _Mapping[_Any, _Any]]] = ...) -> None: ...

class Hello(_message.Message):
    __slots__ = ("name", "holding")
    NAME_FIELD_NUMBER: _ClassVar[int]
    HOLDING_FIELD_NUMBER: _ClassVar[int]
    name: str
    holding: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, name: _Optional[str] = ..., holding: _Optional[_Iterable[int]] = ...) -> None: ...

class Beat(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class Want(_message.Message):
    __slots__ = ("more",)
    MORE_FIELD_NUMBER: _ClassVar[int]
    more: int
    def __init__(self, more: _Optional[int] = ...) -> None: ...

class Done(_message.Message):
    __slots__ = ("ticket",)
    TICKET_FIELD_NUMBER: _ClassVar[int]
    ticket: int
    def __init__(self, ticket: _Optional[int] = ...) -> None: ...

class Later(_message.Message):
    __slots__ = ("ticket", "wait_ms")
    TICKET_FIELD_NUMBER: _ClassVar[int]
    WAIT_MS_FIELD_NUMBER: _ClassVar[int]
    ticket: int
    wait_ms: int
    def __init__(self, ticket: _Optional[int] = ..., wait_ms: _Optional[int] = ...) -> None: ...

class SlowDown(_message.Message):
    __slots__ = ("wait_ms",)
    WAIT_MS_FIELD_NUMBER: _ClassVar[int]
    wait_ms: int
    def __init__(self, wait_ms: _Optional[int] = ...) -> None: ...

class ToWorker(_message.Message):
    __slots__ = ("welcome", "jobs", "answer", "slow_down", "beat")
    WELCOME_FIELD_NUMBER: _ClassVar[int]
    JOBS_FIELD_NUMBER: _ClassVar[int]
    ANSWER_FIELD_NUMBER: _ClassVar[int]
    SLOW_DOWN_FIELD_NUMBER: _ClassVar[int]
    BEAT_FIELD_NUMBER: _ClassVar[int]
    welcome: Welcome
    jobs: Jobs
    answer: Answer
    slow_down: SlowDown
    beat: Beat
    def __init__(self, welcome: _Optional[_Union[Welcome, _Mapping[_Any, _Any]]] = ..., jobs: _Optional[_Union[Jobs, _Mapping[_Any, _Any]]] = ..., answer: _Optional[_Union[Answer, _Mapping[_Any, _Any]]] = ..., slow_down: _Optional[_Union[SlowDown, _Mapping[_Any, _Any]]] = ..., beat: _Optional[_Union[Beat, _Mapping[_Any, _Any]]] = ...) -> None: ...

class Welcome(_message.Message):
    __slots__ = ("silence_ms", "lost")
    SILENCE_MS_FIELD_NUMBER: _ClassVar[int]
    LOST_FIELD_NUMBER: _ClassVar[int]
    silence_ms: int
    lost: _containers.RepeatedScalarFieldContainer[int]
    def __init__(self, silence_ms: _Optional[int] = ..., lost: _Optional[_Iterable[int]] = ...) -> None: ...

class Jobs(_message.Message):
    __slots__ = ("jobs",)
    JOBS_FIELD_NUMBER: _ClassVar[int]
    jobs: _containers.RepeatedCompositeFieldContainer[Job]
    def __init__(self, jobs: _Optional[_Iterable[_Union[Job, _Mapping[_Any, _Any]]]] = ...) -> None: ...

class Job(_message.Message):
    __slots__ = ("ticket", "update")
    TICKET_FIELD_NUMBER: _ClassVar[int]
    UPDATE_FIELD_NUMBER: _ClassVar[int]
    ticket: int
    update: Update
    def __init__(self, ticket: _Optional[int] = ..., update: _Optional[_Union[Update, _Mapping[_Any, _Any]]] = ...) -> None: ...

class Answer(_message.Message):
    __slots__ = ("ticket", "accepted")
    TICKET_FIELD_NUMBER: _ClassVar[int]
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    ticket: int
    accepted: bool
    def __init__(self, ticket: _Optional[int] = ..., accepted: _Optional[bool] = ...) -> None: ...

class LookRequest(_message.Message):
    __slots__ = ()
    def __init__(self) -> None: ...

class LookReply(_message.Message):
    __slots__ = ("ready", "waiting", "workers", "paused_ms")
    READY_FIELD_NUMBER: _ClassVar[int]
    WAITING_FIELD_NUMBER: _ClassVar[int]
    WORKERS_FIELD_NUMBER: _ClassVar[int]
    PAUSED_MS_FIELD_NUMBER: _ClassVar[int]
    ready: int
    waiting: int
    workers: _containers.RepeatedCompositeFieldContainer[Worker]
    paused_ms: int
    def __init__(self, ready: _Optional[int] = ..., waiting: _Optional[int] = ..., workers: _Optional[_Iterable[_Union[Worker, _Mapping[_Any, _Any]]]] = ..., paused_ms: _Optional[int] = ...) -> None: ...

class Worker(_message.Message):
    __slots__ = ("name", "quiet_ms", "holding")
    NAME_FIELD_NUMBER: _ClassVar[int]
    QUIET_MS_FIELD_NUMBER: _ClassVar[int]
    HOLDING_FIELD_NUMBER: _ClassVar[int]
    name: str
    quiet_ms: int
    holding: _containers.RepeatedCompositeFieldContainer[Held]
    def __init__(self, name: _Optional[str] = ..., quiet_ms: _Optional[int] = ..., holding: _Optional[_Iterable[_Union[Held, _Mapping[_Any, _Any]]]] = ...) -> None: ...

class Held(_message.Message):
    __slots__ = ("ticket", "package", "rev", "held_ms")
    TICKET_FIELD_NUMBER: _ClassVar[int]
    PACKAGE_FIELD_NUMBER: _ClassVar[int]
    REV_FIELD_NUMBER: _ClassVar[int]
    HELD_MS_FIELD_NUMBER: _ClassVar[int]
    ticket: int
    package: str
    rev: int
    held_ms: int
    def __init__(self, ticket: _Optional[int] = ..., package: _Optional[str] = ..., rev: _Optional[int] = ..., held_ms: _Optional[int] = ...) -> None: ...
