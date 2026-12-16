"""The screen grid: cells, the request shape and reading the answer back."""

import pytest

from jevfire.screen import cell_of, draw_grid, screen_answer, screen_request

PIL = pytest.importorskip("PIL.Image")


def test_cells_are_one_based_and_clamped_at_the_far_edge():
    assert cell_of(0.0, 0.0, 9, 16) == (1, 1)
    assert cell_of(0.999, 0.999, 9, 16) == (9, 16)
    assert cell_of(1.0, 1.0, 9, 16) == (9, 16)
    assert cell_of(0.5, 0.5, 9, 16) == (5, 9)


def test_grid_keeps_the_aspect_ratio_and_draws_lines():
    shot = PIL.new("RGB", (1920, 1080), (255, 255, 255))
    gridded = draw_grid(shot, 9, 16, width=1280)
    assert gridded.size == (1280, 720)
    assert gridded.getpixel((80, 400)) == (255, 0, 255)  # first column line


URL = "data:image/png;base64,iVBORw0KGgo="


def test_request_makes_the_phrase_its_query_and_reads_back_numbers():
    request = screen_request(URL, "close it", 9, 16)
    assert request.query == "close it"
    assert "close it" not in request.context
    assert screen_request(URL, None, 9, 16) == request.model_copy(
        update={"query": None}
    )
    assert list(request.fields) == ["action", "row", "col"]
    assert len(request.fields["col"].values) == 16
    result = {"parsed_json": {"action": "click", "row": "row 3", "col": "column 12"}}
    assert screen_answer(result) == {"action": "click", "row": 3, "col": 12}


def test_drag_adds_the_drop_cell_and_the_earlier_order_keeps_the_phrase_early():
    request = screen_request(URL, "move it", 20, 32, drag=True)
    assert list(request.fields) == ["action", "row", "col", "drop_row", "drop_col"]
    assert len(request.fields["drop_col"].values) == 32
    early = screen_request(URL, "move it", 20, 32, late=False)
    assert early.query is None and early.context.endswith("said:\nmove it")
