"""Read only explicit, typed declarations from a relay's model catalog."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .i18n import t


def _flag(value: object) -> bool | None:
    if isinstance(value, dict):
        value = value.get("supported")
    return value if isinstance(value, bool) else None


def _labels(value: object) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {entry.strip().lower() for entry in value if isinstance(entry, str) and entry.strip()}


@dataclass(frozen=True, slots=True)
class ModelCapabilities:
    context_window: int | None = None
    max_context_window: int | None = None
    max_input_tokens: int | None = None
    image_input: bool | None = None
    image_generation: bool | None = None
    tools: bool | None = None

    @classmethod
    def from_catalog(cls, item: Mapping[str, Any]) -> ModelCapabilities:
        capabilities = item.get("capabilities")
        sources = (item, capabilities) if isinstance(capabilities, dict) else (item,)
        architecture = item.get("architecture")

        def limit(*names: str) -> int | None:
            for source in sources:
                for name in names:
                    value = source.get(name)
                    if type(value) is int and 0 < value <= 2**53 - 1:
                        return value
            return None

        def capability(*names: str) -> bool | None:
            for source in sources:
                for name in names:
                    value = _flag(source.get(name))
                    if value is not None:
                        return value
            return True if _labels(capabilities).intersection(names) else None

        def image_modality(direction: str) -> bool | None:
            for source in (item, architecture):
                if isinstance(source, dict):
                    entries = source.get(direction + "_modalities")
                    if "image" in _labels(entries):
                        return True
                    # Only a complete modality list can establish a negative.
                    if isinstance(entries, list) and entries and all(
                        isinstance(modality, str) and modality.strip().lower() in {"text", "audio", "file", "video"}
                        for modality in entries
                    ):
                        return False
            return None

        image_input = capability("supports_image_input", "image_input", "vision", "supports_vision")
        image_generation = capability("supports_image_generation", "image_generation")
        tools = capability("supports_tools", "tools", "tool_calling", "supports_tool_calls", "function_calling")
        supported_tools = _labels(item.get("supported_tools"))
        if tools is None and (
            "tools" in _labels(item.get("supported_parameters"))
            or supported_tools.intersection({"function", "function_calling", "tools"})
        ):
            tools = True
        # A text-output model may still expose the image-generation tool.
        if image_generation is None and ("image_generation" in supported_tools or image_modality("output")):
            image_generation = True
        return cls(
            context_window=limit("context_window", "context_length", "model_context_window"),
            max_context_window=limit("max_context_window"),
            max_input_tokens=limit("max_input_tokens"),
            image_input=image_input if image_input is not None else image_modality("input"),
            image_generation=image_generation,
            tools=tools,
        )

    def summary(self) -> str:
        def feature(flag: bool | None) -> str:
            if flag is None:
                return t("common.unknown")
            return t("models.supported") if flag else t("models.unsupported")

        context = f"{self.context_window:,}" if self.context_window else t("common.unknown")
        if self.max_context_window and self.max_context_window != self.context_window:
            maximum = t("models.limit", limit=self.max_context_window)
            context = t("models.context_limit", context=context, maximum=maximum) if self.context_window else maximum
        if self.max_input_tokens:
            context = t("models.max_input", context=context, limit=self.max_input_tokens)
        return t(
            "models.capabilities", context=context, vision=feature(self.image_input),
            generation=feature(self.image_generation), tools=feature(self.tools),
        )
