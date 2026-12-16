"""Screen decisions: a numbered grid over a screenshot, scored as three fields.

The model sees the screenshot with a grid drawn on it (row numbers down the
left edge, column numbers along the top) and answers three independent
fields: the action, the row and the column of the target cell (and, with
``drag``, the row and column where a drag ends). The phrase the user said is
the request's ``query``, which goes after each field's definition: screenshot,
grid text and field definitions form a prefix the server can compute while
the user is still talking (``/v1/prefill``), and only the phrase is left.

Pillow is needed here only: ``pip install jevfire[screen]``.
"""

import base64
import io

from .models import DecisionRequest

ACTIONS = ("click", "drag", "type", "plan", "done")
ACTION_HELP = (
    "click: press the target once. drag: move something to the target. "
    "type: enter text into the target field. plan: the request needs several "
    "steps or is unclear. done: nothing on screen is left to do."
)


def draw_grid(image, rows: int, cols: int, width: int = 1280):
    """Return an RGB copy scaled to ``width`` with a labelled rows x cols grid."""
    from PIL import Image, ImageDraw, ImageFont

    image = image.convert("RGB")
    scale = width / image.width
    image = image.resize((width, round(image.height * scale)), Image.LANCZOS)
    draw = ImageDraw.Draw(image)
    w, h = image.size
    size = max(12, min(w // cols, h // rows) // 3)
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    line = (255, 0, 255)
    for r in range(1, rows):
        y = round(r * h / rows)
        draw.line([(0, y), (w, y)], fill=line, width=1)
    for c in range(1, cols):
        x = round(c * w / cols)
        draw.line([(x, 0), (x, h)], fill=line, width=1)

    def tag(x, y, text):
        box = draw.textbbox((x, y), text, font=font)
        draw.rectangle(box, fill=(0, 0, 0))
        draw.text((x, y), text, fill=(255, 255, 0), font=font)

    for r in range(rows):
        tag(2, round(r * h / rows) + 2, str(r + 1))
    for c in range(cols):
        tag(round(c * w / cols) + 2, 2, str(c + 1))
    return image


def cell_of(x: float, y: float, rows: int, cols: int) -> tuple[int, int]:
    """1-based (row, col) of a point given as fractions of width and height."""
    return min(rows, int(y * rows) + 1), min(cols, int(x * cols) + 1)


def png_data_url(image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def screen_request(
    image_url: str,
    phrase: str | None,
    rows: int,
    cols: int,
    *,
    drag: bool = False,
    late: bool = True,
) -> DecisionRequest:
    """Action, row and column for what the user said about the gridded screen.

    ``phrase=None`` gives the request to prefill before the phrase is known.
    ``late=False`` is the earlier order, with the phrase at the end of the
    context, before every field definition.
    """
    grid = (
        f"The screenshot has a magenta grid of {rows} rows and {cols} columns. "
        "Row numbers are on the left edge, column numbers along the top edge. "
    )
    if late:
        body = {
            "context": grid + "The user is looking at this screen; the query "
            "is what they said.",
            "query": phrase,
        }
    else:
        if phrase is None:
            raise ValueError("Without a late query the phrase is part of the context")
        body = {
            "context": f"{grid}The user is looking at this screen and said:\n{phrase}"
        }
    drop = {
        "drop_row": {
            "type": "enum",
            "description": "For drag only: grid row number of the cell where "
            "the dragged item is dropped.",
            "choices": [f"row {i}" for i in range(1, rows + 1)],
        },
        "drop_col": {
            "type": "enum",
            "description": "For drag only: grid column number of the cell "
            "where the dragged item is dropped.",
            "choices": [f"column {i}" for i in range(1, cols + 1)],
        },
    }
    return DecisionRequest.model_validate(
        {
            **{k: v for k, v in body.items() if v is not None},
            "images": [{"url": image_url}],
            "schema": {
                "action": {
                    "type": "enum",
                    "description": "What to do for the user. " + ACTION_HELP,
                    "choices": list(ACTIONS),
                },
                "row": {
                    "type": "enum",
                    "description": "Grid row number of the cell the action applies to.",
                    "choices": [f"row {i}" for i in range(1, rows + 1)],
                },
                "col": {
                    "type": "enum",
                    "description": "Grid column number of the cell the action applies to.",
                    "choices": [f"column {i}" for i in range(1, cols + 1)],
                },
                **(drop if drag else {}),
            },
        }
    )


def screen_answer(result: dict) -> dict:
    """Pull action, row and column (as numbers) out of an engine result."""
    parsed = result["parsed_json"]
    return {
        "action": parsed["action"],
        "row": int(parsed["row"].split()[-1]),
        "col": int(parsed["col"].split()[-1]),
    }
