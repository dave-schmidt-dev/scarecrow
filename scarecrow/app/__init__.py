"""Textual TUI application for Scarecrow."""

from __future__ import annotations

import contextlib  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from collections import OrderedDict  # noqa: F401
from collections.abc import Callable  # noqa: F401
from dataclasses import replace  # noqa: F401
from datetime import datetime  # noqa: F401
from enum import Enum, auto  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING, ClassVar  # noqa: F401

from rich.console import Group  # noqa: F401
from rich.markup import escape  # noqa: F401
from rich.text import Text  # noqa: F401
from textual import work  # noqa: F401
from textual.app import App, ComposeResult  # noqa: F401
from textual.binding import Binding  # noqa: F401
from textual.containers import VerticalScroll  # noqa: F401
from textual.css.query import NoMatches  # noqa: F401
from textual.events import Click, Resize  # noqa: F401
from textual.reactive import reactive  # noqa: F401
from textual.screen import ModalScreen  # noqa: F401
from textual.widgets import Footer, Input, OptionList, Static  # noqa: F401
from textual.widgets.option_list import Option  # noqa: F401
from textual.worker import get_current_worker  # noqa: F401

from scarecrow import (
    audio_plane,  # noqa: F401
    capture,  # noqa: F401
    capture_aec,  # noqa: F401
    capture_factories,  # noqa: F401
    capture_rotation,  # noqa: F401
    config,  # noqa: F401
    devices,  # noqa: F401
    pipeline,  # noqa: F401
    shutdown,  # noqa: F401
)
from scarecrow.aec_capture import FarFrameSinkHolder  # noqa: F401
from scarecrow.aec_recovery import AECRecoveryPolicy  # noqa: F401
from scarecrow.batching import BatchCoordinatorBindings  # noqa: F401
from scarecrow.capture_executor import CaptureExecutor  # noqa: F401
from scarecrow.capture_factories import CaptureFactories  # noqa: F401
from scarecrow.capture_lifecycle import OperationKind  # noqa: F401
from scarecrow.config import Config  # noqa: F401
from scarecrow.native_runtime import (
    CommandName,  # noqa: F401
    RuntimeCommand,  # noqa: F401
    RuntimeCoordinator,  # noqa: F401
    RuntimeEvent,  # noqa: F401
    RuntimeState,  # noqa: F401
    TUIDecisionAdapter,  # noqa: F401
)
from scarecrow.session import (
    PHASE_COMPRESS,  # noqa: F401
    PHASE_DIARIZE,  # noqa: F401
    PHASE_REVIEW,  # noqa: F401
    PHASE_SUMMARIZE,  # noqa: F401
)
from scarecrow.transcriber import TranscriberBindings  # noqa: F401
from scarecrow.two_column_view import TwoColumnView  # noqa: F401

from .core import ContextMenuScreen as ContextMenuScreen
from .core import InfoBar as InfoBar
from .core import ScarecrowApp as ScarecrowApp
from .runtime_glue import (
    _repin_grid_after_overlay_reflow as _repin_grid_after_overlay_reflow,
)
from .runtime_glue import _runtime_event_sink as _runtime_event_sink
from .runtime_glue import _runtime_ui_dispatch as _runtime_ui_dispatch
from .runtime_glue import _schedule_grid_repin as _schedule_grid_repin
from .state import _STATE_STYLE as _STATE_STYLE
from .state import BATCH_INTERVAL_SECONDS as BATCH_INTERVAL_SECONDS
from .state import RICHLOG_MAX_LINES as RICHLOG_MAX_LINES
from .state import AppState as AppState
from .state import _format_elapsed as _format_elapsed
from .state import log as log

__all__ = [
    "BATCH_INTERVAL_SECONDS",
    "RICHLOG_MAX_LINES",
    "_STATE_STYLE",
    "AppState",
    "ContextMenuScreen",
    "InfoBar",
    "ScarecrowApp",
    "_format_elapsed",
    "_repin_grid_after_overlay_reflow",
    "_runtime_event_sink",
    "_runtime_ui_dispatch",
    "_schedule_grid_repin",
    "log",
]
