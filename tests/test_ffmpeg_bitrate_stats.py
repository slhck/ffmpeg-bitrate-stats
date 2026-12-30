#!/usr/bin/env pytest

import contextlib
import io
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Literal
from unittest import mock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ffmpeg_bitrate_stats import BitrateStats, run_command  # noqa: E402
from ffmpeg_bitrate_stats import bitrate_stats as bitrate_stats_module  # noqa: E402

test_files = {
    "test.mp4": {
        "params": [],
        "results": {
            "stream_type": "video",
            "avg_fps": 25.0,
            "num_frames": 25,
            "avg_bitrate": 58.944,
            "avg_bitrate_over_chunks": 61.4,
            "max_bitrate": 61.4,
            "min_bitrate": 61.4,
            "max_bitrate_factor": 1.042,
            "bitrate_per_chunk": [61.4],
            "aggregation": "time",
            "chunk_size": 1.0,
            "duration": 1.0,
        },
    },
    "without_timestamps.mp4": {
        "params": [],
        "results": {
            "stream_type": "video",
            "avg_fps": 25.0,
            "num_frames": 25,
            "avg_bitrate": 111.128,
            "avg_bitrate_over_chunks": 115.758,
            "max_bitrate": 115.758,
            "min_bitrate": 115.758,
            "max_bitrate_factor": 1.042,
            "bitrate_per_chunk": [115.758],
            "aggregation": "time",
            "chunk_size": 1.0,
            "duration": 1.0,
        },
    },
    "test_keyframes.mp4": {
        "params": ["-a", "gop"],
        "results": {
            "stream_type": "video",
            "avg_fps": 50.0,
            "num_frames": 5,
            "avg_bitrate": 14813.6,
            "avg_bitrate_over_chunks": 9258.5,
            "max_bitrate": 9258.5,
            "min_bitrate": 9258.5,
            "max_bitrate_factor": 0.625,
            "bitrate_per_chunk": [9258.5],
            "aggregation": "gop",
            "chunk_size": None,
            "duration": 0.1,
        },
    },
}


class TestBitrates:
    def test_output(self) -> None:
        """
        Simple test for CLI functionality
        """

        for test_filename, expected_output in test_files.items():
            test_file = os.path.abspath(
                os.path.join(os.path.dirname(__file__), test_filename)
            )

            stdout, _ = run_command(
                [
                    "python3",
                    "-m",
                    "ffmpeg_bitrate_stats",
                    test_file,
                    *expected_output["params"],
                ]
            )

            assert stdout is not None

            output = json.loads(stdout)

            assert test_filename in output["input_file"]

            del output["input_file"]

            assert output == expected_output["results"]

    def test_plot_fits_terminal(self) -> None:
        """
        The auto-detected plot must fit within the terminal without any line
        wrapping onto the next one (regression test for #17).
        """
        test_file = os.path.abspath(os.path.join(os.path.dirname(__file__), "test.mp4"))
        br = BitrateStats(test_file, show_progress=False)
        br.calculate_statistics()

        for term_width, term_height in [(80, 24), (120, 40), (200, 50)]:
            with mock.patch.object(
                bitrate_stats_module,
                "get_terminal_size",
                return_value=(term_width, term_height),
            ):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    br.plot()  # auto-detect from the (mocked) terminal size

            lines = buf.getvalue().rstrip("\n").split("\n")
            assert max(len(line) for line in lines) <= term_width
            assert len(lines) <= term_height


@pytest.mark.parametrize(("aggregation", "packet_count"), [("time", 1), ("gop", 3)])
def test_single_packet_chunks_use_packet_duration(
    tmp_path: Path, aggregation: Literal["time", "gop"], packet_count: int
) -> None:
    video = tmp_path / "all-intra.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=32x32:rate=25",
            "-frames:v",
            str(packet_count),
            "-c:v",
            "mpeg4",
            "-g",
            "1",
            str(video),
        ],
        check=True,
    )

    stats = BitrateStats(str(video), aggregation=aggregation, show_progress=False)
    result = stats.calculate_statistics()

    assert result["num_frames"] == packet_count
    assert all(frame["frame_type"] == "I" for frame in stats.frames)
    expected = [
        round(frame["size"] * 8 / (1000 * float(frame["duration"])), 3)
        for frame in stats.frames
    ]
    assert result["bitrate_per_chunk"] == pytest.approx(expected)
    assert result["avg_bitrate_over_chunks"] == pytest.approx(result["avg_bitrate"])


@pytest.mark.parametrize("has_duration", [True, False])
def test_single_packet_without_timestamps(has_duration: bool) -> None:
    packet = {"size": "100", "flags": "K__"}
    if has_duration:
        packet["duration_time"] = "0.04"
    output = json.dumps({"packets": [packet]})
    stats = BitrateStats("stream.h264", show_progress=False)
    with mock.patch.object(
        bitrate_stats_module, "run_command", return_value=(output, "")
    ):
        if has_duration:
            result = stats.calculate_statistics()
            assert result["bitrate_per_chunk"] == [20.0]
            assert result["avg_bitrate"] == 20.0
        else:
            with pytest.raises(RuntimeError, match="packet duration"):
                stats.calculate_statistics()


@pytest.mark.parametrize("duration", ["NaN", 0.0, -0.04, float("inf")])
def test_single_packet_without_positive_finite_duration(
    duration: float | Literal["NaN"],
) -> None:
    frame: bitrate_stats_module.FrameEntry = {
        "n": 1,
        "frame_type": "I",
        "pts": 0.0,
        "size": 100,
        "duration": duration,
    }
    assert math.isnan(BitrateStats._bitrate_for_frame_list([frame]))


@pytest.mark.parametrize("aggregation", ["time", "gop"])
def test_multi_packet_raw_video_uses_duration_without_pts(
    tmp_path: Path, aggregation: Literal["time", "gop"]
) -> None:
    video = tmp_path / "raw.h264"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=64x64:rate=25",
            "-frames:v",
            "4",
            "-c:v",
            "libx264",
            "-g",
            "25",
            "-f",
            "h264",
            str(video),
        ],
        check=True,
    )
    stats = BitrateStats(str(video), aggregation=aggregation, show_progress=False)
    result = stats.calculate_statistics()
    assert result["num_frames"] == 4
    assert all(frame["pts"] == "NaN" for frame in stats.frames)
    assert result["bitrate_per_chunk"] == [result["avg_bitrate"]]
    assert math.isfinite(result["avg_bitrate"])


@pytest.mark.parametrize("pts", [("NaN", 0.04), (0.0, 0.0)])
def test_chunk_without_usable_pts_span(pts: tuple[float | Literal["NaN"], ...]) -> None:
    frames: list[bitrate_stats_module.FrameEntry] = [
        {"n": i + 1, "frame_type": "I", "pts": timestamp, "size": 100, "duration": 0.04}
        for i, timestamp in enumerate(pts)
    ]
    assert BitrateStats._bitrate_for_frame_list(frames) == pytest.approx(20.0)
    frames[1]["duration"] = "NaN"
    assert math.isnan(BitrateStats._bitrate_for_frame_list(frames))
