"""What a picture (``image``) or video (``video``) step is set to, read the same way everywhere.

The save checks (``validate``) and the runner (``runners.media``) both read a
step's settings with ``media_config``: a setting that cannot be used is a
``GraphError("MEDIA_SETTINGS_INVALID")`` with a sentence that starts "This
step", never a silent default. ``profile`` and ``prompt`` are left as they
are; the checks of an agent and of a text say what is wrong with them.

``MediaReady`` is what the host knows of an agent's media settings, read from
its config without opening its saved secrets: whether it can make pictures
at all, and the models it uses when a step names none.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from flowly.media.settings import resolve_media_settings
from flowly.workflows.models import (
    DEFAULT_IMAGE_SIZE,
    IMAGE_SIZES,
    MAX_IMAGE_COUNT,
    MAX_MODEL_ID_CHARS,
    MODEL_ID_PATTERN,
    REF_PATTERN,
    GraphError,
    Node,
)

MEDIA_KINDS = ("image", "video")
#: The kinds whose files a ``from`` may take pictures from. ``file`` comes
#: with its own step kind; a flow that has none simply never names one.
GIVES_PICTURES = frozenset({"image", "file"})


@dataclass(frozen=True)
class MediaReady:
    """An agent's media settings as the save checks read them.

    ``known`` is False when the host could not tell (a test, an older host):
    then nothing is said about them. ``why`` is "" when the agent can make
    pictures, else a sentence saying why not. The models are the endpoint
    ids it uses when a step names none, "" where it has none: ``edit`` is the
    one that changes pictures it is given.
    """

    known: bool = False
    why: str = ""
    text_to_image: str = ""
    edit: str = ""
    text_to_video: str = ""
    image_to_video: str = ""


def _invalid(message: str) -> GraphError:
    return GraphError("MEDIA_SETTINGS_INVALID", message)


def clean_model(value: Any) -> str:
    """A step's ``model``: "" for the agent's own, else an endpoint id; ``GraphError`` when it is neither."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _invalid("This step's model must be a model id such as fal-ai/flux/dev, or left empty.")
    model = value.strip()
    if not model:
        return ""
    if len(model) > MAX_MODEL_ID_CHARS or not MODEL_ID_PATTERN.fullmatch(model):
        raise _invalid(
            "This step's model is not a model id. Write one such as fal-ai/flux/dev, or leave it empty "
            "for the agent's own."
        )
    return model


def media_config(node: Node) -> dict[str, Any]:
    """The step's ``size``, ``count``, ``from`` and ``model``, cleaned.

    ``from`` is the ref of an earlier step ("" for none); whether that step
    exists and comes before this one is for the reference checks. A video has
    no ``size`` or ``count``.
    """
    config = node.config
    raw_from = config.get("from")
    if raw_from is None or raw_from == "":
        source = ""
    elif isinstance(raw_from, str) and REF_PATTERN.fullmatch(raw_from.strip()):
        source = raw_from.strip()
    else:
        raise _invalid(
            'This step\'s "from" must name an earlier step by its short name, such as "pic", '
            "or be left empty."
        )
    model = clean_model(config.get("model"))
    if node.kind == "video":
        extra = [key for key in ("size", "count") if config.get(key) is not None]
        if extra:
            raise _invalid(f"A video step has no {' or '.join(extra)}; remove it.")
        return {"from": source, "model": model}
    size = config.get("size")
    if size is None:
        size = DEFAULT_IMAGE_SIZE
    elif not isinstance(size, str) or size not in IMAGE_SIZES:
        raise _invalid(f"This step's size must be one of: {', '.join(IMAGE_SIZES)}.")
    count = config.get("count")
    if count is None:
        count = 1
    elif isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_IMAGE_COUNT:
        raise _invalid(f"This step makes 1 to {MAX_IMAGE_COUNT} pictures; set count to a whole number in that range.")
    return {"from": source, "model": model, "size": size, "count": count}


def media_readiness(tools_config: Any, *, key_may_be_saved: bool) -> MediaReady:
    """What the save checks know of an agent's media, read from its ``tools`` config alone.

    The agent's saved secrets are never opened here (another process may not
    read them): ``key_may_be_saved`` says whether it has any, and then a key
    the settings lack is taken to be there. At run time the agent itself
    says plainly when it is not.
    """
    from flowly.agent.tools.image_generate import edit_endpoint

    settings = resolve_media_settings(tools_config, saved=lambda: "saved" if key_may_be_saved else "")
    if not settings.enabled:
        why = "its media generation is off. Turn it on in its media settings."
    elif not settings.api_key:
        why = "it has no fal key. Add one in its media settings."
    else:
        why = ""
    return MediaReady(
        known=True,
        why=why,
        text_to_image=settings.text_to_image,
        edit=edit_endpoint(settings.text_to_image, settings.image_to_image) or "",
        text_to_video=settings.text_to_video,
        image_to_video=settings.image_to_video,
    )
