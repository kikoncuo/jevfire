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


def test_request_puts_the_phrase_after_the_image_and_reads_back_numbers():
    request = screen_request("data:image/png;base64,iVBORw0KGgo=", "close it", 9, 16)
    assert request.context.endswith("\nclose it")
    assert list(request.fields) == ["action", "row", "col"]
    assert len(request.fields["col"].values) == 16
    result = {"parsed_json": {"action": "click", "row": "row 3", "col": "column 12"}}
    assert screen_answer(result) == {"action": "click", "row": 3, "col": 12}
