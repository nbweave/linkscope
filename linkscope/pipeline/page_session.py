# -*- coding: utf-8 -*-
"""Owned background page-check lifecycle for the pipeline runner."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from linkscope.pipeline.deadline import RunDeadline
from linkscope.pipeline.settings import PipelineSettings

PageCheckRows = list[dict[str, Any]] | None
MaybeCheckPages = Callable[
    [Mapping[str, Any], PipelineSettings, Mapping[str, Any] | None],
    PageCheckRows,
]


@dataclass
class PageCheckSession:
    """Start, join and cancel one owned page-check wave.

    The runner injects executor/event/context factories so its historical
    monkeypatch seams remain intact while the lifecycle stops cluttering the
    stage graph.
    """

    deadline: RunDeadline
    executor_factory: Callable[..., Any]
    event_factory: Callable[[], Any]
    cancellation_context: Callable[[Any], Any]
    submit_with_context: Callable[..., Any]
    maybe_check_pages: MaybeCheckPages
    _executor: Any | None = field(default=None, init=False, repr=False)
    _future: Any | None = field(default=None, init=False, repr=False)
    _abort: Any | None = field(default=None, init=False, repr=False)
    _consumed: bool = field(default=False, init=False, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    def start(self, raw: Mapping[str, Any], cfg: PipelineSettings) -> None:
        """Launch bounded owned HTTP after raw.json is available."""
        if self._closed or self._executor is not None:
            return
        self.deadline.start_local("own_http")
        self._executor = self.executor_factory(
            max_workers=1,
            thread_name_prefix="pipeline-page-session",
        )
        self._abort = self.event_factory()
        with self.cancellation_context(self._abort):
            self._future = self.submit_with_context(
                self._executor,
                self.maybe_check_pages,
                raw,
                cfg,
                None,
            )

    def abort(self) -> None:
        """Signal cooperative cancellation to queued or retrying work."""
        if self._abort is not None:
            self._abort.set()

    def result_or_run(
        self,
        raw: Mapping[str, Any],
        cfg: PipelineSettings,
        tariffs: Mapping[str, Any],
    ) -> PageCheckRows:
        """Return the background result, or run synchronously if not started."""
        if self._future is None:
            return self.maybe_check_pages(raw, cfg, tariffs)
        result = self._future.result()
        self._consumed = True
        return result

    def close(self) -> None:
        """Stop and consume unclaimed background work before the run returns."""
        if self._closed:
            return
        self._closed = True
        if self._executor is None:
            return
        if not self._consumed:
            self.abort()
        if self._future is not None and not self._consumed:
            self._future.cancel()
        self._executor.shutdown(wait=True, cancel_futures=True)
        if (
            self._future is not None
            and self._future.done()
            and not self._future.cancelled()
            and not self._consumed
        ):
            try:
                self._future.result()
            except BaseException:
                # The main pipeline error already owns the result.
                pass
