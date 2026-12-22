"""Default offline & telemetry-disabled environment for SpritePipeline tests."""
from __future__ import annotations

import os

os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("SPRITE_PIPELINE_IMPORT_USER_CREDENTIALS", "0")
os.environ.setdefault("SPRITE_PIPELINE_IMPORT_USER_ASSETS", "0")
