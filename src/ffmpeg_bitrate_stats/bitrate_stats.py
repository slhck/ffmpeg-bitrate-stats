from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import sys
from typing import Any, List, Literal, Optional, TypedDict, cast

import numpy as np
import pandas as pd
import plotille
from tqdm import tqdm

logger = logging.getLogger("ffmpeg-bitrate-stats")

# plotille renders more around the actual canvas
_PLOT_WIDTH_OVERHEAD = 19
_PLOT_HEIGHT_OVERHEAD = 4
_PLOT_MIN_WIDTH = 30
_PLOT_MIN_HEIGHT = 10


def get_terminal_size() -> tuple[int, int]:
    """
    Get the terminal size as (columns, lines).

    Returns:
        tuple: (columns, lines)
    """
    try:
        size = os.get_terminal_size()
        return size.columns, size.lines
    except OSError:
        return 80, 24


def run_command(
    cmd: List[str],
    dry_run: bool = False,
    show_progress: bool = False,
    total_frames: Optional[int] = None,
) -> tuple[str, str] | tuple[None, None]:
    """
    Run a command directly

    Args:
        cmd: The command to run
        dry_run: If True, just print the command without running
        show_progress: If True, show a progress bar
        total_frames: Total number of frames for progress estimation
    """

    # for verbose mode
    logger.debug("[cmd] " + " ".join(cmd))

    if dry_run:
        logger.info("[cmd] " + " ".join(cmd))
        return None, None

    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    if show_progress:
        # Read stdout line by line and show progress
        stdout_lines: List[str] = []
        packet_count = 0

        # Create progress bar - if we have frame count use it, otherwise use indeterminate
        pbar = tqdm(
            total=total_frames,
            desc="Analyzing",
            unit=" packets",
            file=sys.stderr,
            leave=False,
        )

        assert process.stdout is not None
        for line in process.stdout:
            decoded_line = line.decode("utf-8")
            stdout_lines.append(decoded_line)
            # Count packet entries in JSON output
            if '"pts_time"' in decoded_line or '"size"' in decoded_line:
                packet_count += 1
                if total_frames:
                    pbar.update(1)
                else:
                    pbar.update(1)
                    pbar.total = packet_count

        pbar.close()
        stdout = "".join(stdout_lines)
        stderr = process.stderr.read().decode("utf-8") if process.stderr else ""
        process.wait()
    else:
        stdout_bytes, stderr_bytes = process.communicate()
        stdout = stdout_bytes.decode("utf-8")
        stderr = stderr_bytes.decode("utf-8")

    if process.returncode == 0:
        return stdout, stderr
    else:
        logger.error("error running command: {}".format(" ".join(cmd)))
        logger.error(stderr)
        sys.exit(1)


StreamType = Literal["audio", "video"]
Aggregation = Literal["time", "gop"]


class FrameEntry(TypedDict):
    n: int
    frame_type: Literal["I", "Non-I"]
    pts: float | Literal["NaN"]
    size: int
    duration: float | Literal["NaN"]


class BitrateStatsSummary(TypedDict):
    input_file: str
    """
    The input file.
    """
    stream_type: StreamType
    """
    The stream type (audio/video).
    """
    avg_fps: float
    """
    The average FPS.
    """
    num_frames: int
    """
    The number of frames.
    """
    avg_bitrate: float
    """
    The average bitrate in kbit/s.
    """
    avg_bitrate_over_chunks: float
    """
    The average bitrate in kbit/s over chunks.
    """
    max_bitrate: float
    """
    The maximum bitrate in kbit/s.
    """
    min_bitrate: float
    """
    The minimum bitrate in kbit/s.
    """
    max_bitrate_factor: float
    """
    Relation between peak and average.
    """
    bitrate_per_chunk: list[float]
    """
    The bitrate per chunk in kbit/s.
    """
    aggregation: Aggregation
    """
    The aggregation type (time/chunks).
    """
    chunk_size: Optional[int]
    """
    The chunk size in seconds.
    """
    duration: float
    """
    The duration in seconds.
    """


class BitrateStats:
    """
    Initialize the BitrateStats class.

    Args:
        input_file (str): Path to the input file
        stream_type (str, optional): Stream type (audio/video). Defaults to "video".
        aggregation (str, optional): Aggregation type (time/gop). Defaults to "time".
        chunk_size (int, optional): Chunk size. Defaults to 1.
        read_start (str, optional): Start time for reading in HH:MM:SS.msec or seconds. Defaults to None.
        read_duration (str, optional): Duration for reading in HH:MM:SS.msec or seconds. Defaults to None.
        dry_run (bool, optional): Dry run. Defaults to False.
        show_progress (bool, optional): Show progress bar. Defaults to True.
        ffprobe_path (str, optional): Path to ffprobe executable. Defaults to "ffprobe".
    """

    def __init__(
        self,
        input_file: str,
        stream_type: StreamType = "video",
        aggregation: Aggregation = "time",
        chunk_size: int = 1,
        read_start: Optional[str] = None,
        read_duration: Optional[str] = None,
        dry_run: bool = False,
        show_progress: bool = True,
        ffprobe_path: str = "ffprobe",
    ):
        self.input_file = input_file

        if stream_type not in ["audio", "video"]:
            raise ValueError("Stream type must be audio/video")
        self.stream_type: StreamType = stream_type

        if aggregation not in ["time", "gop"]:
            raise ValueError("Wrong aggregation type")
        if aggregation == "gop" and stream_type == "audio":
            raise ValueError("GOP aggregation for audio does not make sense")
        self.aggregation: Aggregation = aggregation

        if chunk_size and chunk_size < 0:
            raise ValueError("Chunk size must be greater than 0")
        self.chunk_size = chunk_size

        self.read_length: Optional[str] = None
        if read_start or read_duration:
            self.read_length = "{}%{}".format(
                f"+{read_start}" if read_start else "",
                f"+{read_duration}" if read_duration else "",
            )

        self.dry_run = dry_run
        # Disable progress bar in dry-run mode to avoid running ffprobe
        self.show_progress = show_progress if not dry_run else False
        self.ffprobe_path = ffprobe_path

        self.duration: float = 0
        self.fps: float = 0
        self.max_bitrate: float = 0
        self.min_bitrate: float = 0
        self.moving_avg_bitrate: list[float] = []
        self.frames: list[FrameEntry] = []
        self.bitrate_stats: BitrateStatsSummary | None = None

        self.rounding_factor: int = 3

        self._gop_start_times: Optional[list[float]] = None
        self._chunks: list[float] = []

    def calculate_statistics(self) -> BitrateStatsSummary:
        """
        Calculate the bitrate statistics.

        Raises:
            RuntimeError: If an error occurred.

        Returns:
            dict: The bitrate statistics summary.
        """
        self._calculate_frame_sizes()
        self._calculate_duration()
        self._calculate_fps()
        self._calculate_max_min_bitrate()
        self._assemble_bitrate_statistics()

        if self.bitrate_stats is None:
            raise RuntimeError("bitrate_stats is None, should not happen")

        return self.bitrate_stats

    def _get_frame_count(self) -> Optional[int]:
        """
        Get the total frame/packet count for progress estimation.

        Returns:
            int or None: The frame count, or None if unavailable.
        """
        cmd = [
            self.ffprobe_path,
            "-loglevel",
            "error",
            "-select_streams",
            self.stream_type[0] + ":0",
            "-show_entries",
            "stream=nb_frames",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            self.input_file,
        ]

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if result.returncode == 0 and result.stdout.strip():
                return int(result.stdout.strip())
        except (subprocess.TimeoutExpired, ValueError):
            pass
        return None

    def _calculate_frame_sizes(self) -> list[FrameEntry]:
        """
        Get the frame sizes via ffprobe using the -show_packets option.
        This includes the NAL headers, of course.

        Returns:
            list[dict]: The frame sizes plus some extra info.
        """
        logger.debug(f"Calculating frame size from {self.input_file}")

        base_cmd = [
            self.ffprobe_path,
            "-loglevel",
            "error",
            "-select_streams",
            self.stream_type[0] + ":0",
        ]

        if self.read_length:
            base_cmd.extend(["-read_intervals", self.read_length])

        base_cmd.extend(
            [
                "-show_packets",
                "-show_entries",
                "packet=pts_time,dts_time,duration_time,size,flags",
                "-of",
                "json",
                self.input_file,
            ]
        )

        # Get frame count for progress bar (only if showing progress)
        frame_count = None
        if self.show_progress:
            frame_count = self._get_frame_count()

        stdout, _ = run_command(
            base_cmd,
            self.dry_run,
            show_progress=self.show_progress,
            total_frames=frame_count,
        )
        if self.dry_run or stdout is None:
            logger.error("Aborting prematurely, dry-run specified or stdout was empty")
            sys.exit(0)

        info = json.loads(stdout)["packets"]
        # abort if nothing returned
        if not info:
            raise RuntimeError(
                "No frames returned, please check your input file and the ffprobe output. Run with -v to see the ffprobe command."
            )

        ret: list[FrameEntry] = []
        idx = 1

        default_duration = next(
            (x["duration_time"] for x in info if "duration_time" in x.keys()), "NaN"
        )

        for packet_info in info:
            frame_type: Literal["I", "Non-I"] = (
                # key frames are marked with a capital K (K_ or K__) in packet flags
                "I" if "K" in packet_info["flags"] else "Non-I"
            )

            pts: float | Literal["NaN"] = (
                float(packet_info["pts_time"])
                if "pts_time" in packet_info.keys()
                else "NaN"
            )

            duration: float | Literal["NaN"] = (
                float(packet_info["duration_time"])
                if "duration_time" in packet_info.keys()
                else float(default_duration)
                if default_duration != "NaN"
                else "NaN"
            )

            ret.append(
                {
                    "n": idx,
                    "frame_type": frame_type,
                    "pts": pts,
                    "size": int(packet_info["size"]),
                    "duration": duration,
                }
            )
            idx += 1

        # A single packet can have a duration but no PTS (e.g. raw H.264).
        # There is no second packet from which to infer either value.
        if len(ret) == 1:
            duration = float(ret[0]["duration"])
            if not math.isfinite(duration) or duration <= 0:
                raise RuntimeError("Cannot calculate bitrate without a packet duration")
            self.frames = ret
            return ret

        # fix for missing durations, estimate it via PTS
        if default_duration == "NaN":
            ret = self._fix_durations(ret)

        # fix missing data in first packet (occurs occassionally when reading streams)
        if ret[0]["duration"] == "NaN" and isinstance(ret[1]["duration"], float):
            ret[0]["duration"] = ret[1]["duration"]

        if (
            ret[0]["pts"] == "NaN"
            and isinstance(ret[1]["pts"], float)
            and isinstance(ret[0]["duration"], float)
        ):
            ret[0]["pts"] = ret[1]["pts"] - ret[0]["duration"]

        self.frames = ret
        return ret

    def _fix_durations(self, ret: List[FrameEntry]) -> List[FrameEntry]:
        """
        Calculate durations based on delta PTS.
        """
        last_duration = None
        for i in range(len(ret) - 1):
            curr_pts = ret[i]["pts"]
            next_pts = ret[i + 1]["pts"]
            if curr_pts == "NaN" or next_pts == "NaN":
                logger.warning("PTS is NaN, duration/bitrate may be invalid")
                continue
            if next_pts < curr_pts:
                logger.warning(
                    "Non-monotonically increasing PTS, duration/bitrate may be invalid"
                )
            last_duration = next_pts - curr_pts
            ret[i]["duration"] = last_duration
        if last_duration is not None:
            ret[-1]["duration"] = last_duration
        return ret

    def _calculate_duration(self) -> float:
        """
        Sum of all duration entries.

        Returns:
            float: The duration in seconds.
        """
        self.duration = sum(
            f["duration"] for f in self.frames if f["duration"] != "NaN"
        )
        return self.duration

    def _calculate_fps(self) -> float:
        """
        FPS = number of frames divided by duration. A rough estimate.

        Returns:
            float: The FPS.
        """
        self.fps = len(self.frames) / self.duration
        return self.fps

    def _collect_chunks(self) -> list[float]:
        """
        Collect chunks of a certain aggregation length (in seconds, or GOP).
        This is cached.

        Returns:
            list[float]: The bitrate values per chunk in kbit/s.
        """
        if len(self._chunks):
            return self._chunks

        logger.debug("Collecting chunks for bitrate calculation")

        # this is where we will store the stats in buckets
        aggregation_chunks: list[list[FrameEntry]] = []
        curr_list: list[FrameEntry] = []

        self._gop_start_times = []

        if self.aggregation == "gop":
            # collect group of pictures, each one containing all frames belonging to it
            for frame in self.frames:
                if frame["frame_type"] != "I":
                    curr_list.append(frame)
                if frame["frame_type"] == "I":
                    if curr_list:
                        aggregation_chunks.append(curr_list)
                    curr_list = [frame]
                    self._gop_start_times.append(float(frame["pts"]))
            # flush the last one
            aggregation_chunks.append(curr_list)

        else:
            # per-time aggregation
            agg_time: float = 0
            for frame in self.frames:
                if agg_time < self.chunk_size:
                    curr_list.append(frame)
                    agg_time += float(frame["duration"])
                else:
                    if curr_list:
                        aggregation_chunks.append(curr_list)
                    curr_list = [frame]
                    agg_time = float(frame["duration"])
            aggregation_chunks.append(curr_list)

        # calculate BR per group
        self._chunks = [
            BitrateStats._bitrate_for_frame_list(x) for x in aggregation_chunks
        ]

        return self._chunks

    @staticmethod
    def _bitrate_for_frame_list(frame_list: list[FrameEntry]) -> float:
        """
        Given a list of frames with size and PTS, get the bitrate.

        Args:
            frame_list (list): list of frames

        Returns:
            float: bitrate in kbit/s
        """
        if not frame_list:
            return math.nan
        if len(frame_list) == 1:
            # There is no PTS delta for a lone packet, but ffprobe can report
            # how long that packet lasts (e.g. for an all-intra video GOP).
            frame = frame_list[0]
            duration = float(frame["duration"])
            if not math.isfinite(duration) or duration <= 0:
                return math.nan
            return ((frame["size"] * 8) / 1000) / duration

        # sort frames by PTS in case they are unordered
        frame_list.sort(key=lambda x: x["pts"])

        duration = float(frame_list[-1]["pts"]) - float(frame_list[0]["pts"])
        size = sum(f["size"] for f in frame_list)
        bitrate = ((size * 8) / 1000) / duration

        return bitrate

    def _calculate_max_min_bitrate(self) -> tuple[float, float]:
        """
        Find the min/max from the chunks.

        Returns:
            tuple: max, min bitrate in kbit/s
        """
        self.max_bitrate = max(self._collect_chunks())
        self.min_bitrate = min(self._collect_chunks())
        return self.max_bitrate, self.min_bitrate

    def _assemble_bitrate_statistics(self) -> BitrateStatsSummary:
        """
        Assemble all pre-calculated statistics plus some simple statistical measures.

        Returns:
            dict: bitrate statistics
        """

        self.avg_bitrate = (
            sum(f["size"] for f in self.frames) * 8 / 1000
        ) / self.duration
        self.avg_bitrate_over_chunks: float = cast(
            float, np.mean(self._collect_chunks())
        )

        self.max_bitrate_factor = self.max_bitrate / self.avg_bitrate

        # output data
        ret: BitrateStatsSummary = {
            "input_file": self.input_file,
            "stream_type": self.stream_type,
            "avg_fps": round(self.fps, self.rounding_factor),
            "num_frames": len(self.frames),
            "avg_bitrate": round(self.avg_bitrate, self.rounding_factor),
            "avg_bitrate_over_chunks": round(
                self.avg_bitrate_over_chunks, self.rounding_factor
            ),
            "max_bitrate": round(self.max_bitrate, self.rounding_factor),
            "min_bitrate": round(self.min_bitrate, self.rounding_factor),
            "max_bitrate_factor": round(self.max_bitrate_factor, self.rounding_factor),
            "bitrate_per_chunk": [
                round(b, self.rounding_factor) for b in self._collect_chunks()
            ],
            "aggregation": self.aggregation,
            "chunk_size": self.chunk_size if self.aggregation == "time" else None,
            "duration": round(self.duration, self.rounding_factor),
        }

        self.bitrate_stats = ret
        return self.bitrate_stats

    def print_statistics(self, output_format: Literal["csv", "json"]) -> None:
        """
        Print the statistics in the specified format to stdout.

        Args:
            output_format: The format to print the statistics in (csv, json)

        Raises:
            ValueError: If the output format is invalid
        """
        if output_format == "csv":
            print(self.get_csv())
        elif output_format == "json":
            print(self.get_json())
        else:
            raise ValueError("Invalid output format")

    def get_csv(self) -> str:
        """
        Get the bitrate statistics as a CSV string.

        Raises:
            RuntimeError: If no bitrate statistics are available

        Returns:
            str: The bitrate statistics as a CSV string
        """
        if not self.bitrate_stats:
            raise RuntimeError("No bitrate stats available")

        df = pd.DataFrame(self.bitrate_stats)
        df.reset_index(level=0, inplace=True)
        df.rename(index=str, columns={"index": "chunk_index"}, inplace=True)
        cols = df.columns.tolist()
        cols.insert(0, cols.pop(cols.index("input_file")))
        df = df.reindex(columns=cols)
        return df.to_csv(index=False)

    def get_json(self) -> str:
        """
        Get the bitrate statistics as a JSON string.

        Raises:
            RuntimeError: If no bitrate statistics are available

        Returns:
            str: The bitrate statistics as a JSON string
        """
        if not self.bitrate_stats:
            raise RuntimeError("No bitrate stats available")

        return json.dumps(self.bitrate_stats, indent=4)

    def plot(self, width: int | None = None, height: int | None = None) -> None:
        """
        Plot the bitrate over time to STDERR.
        By default the plot is sized to fit the current terminal

        Args:
            width (int, optional): Width of the plot in characters. Defaults to
                None, which auto-detects from the terminal width.
            height (int, optional): Height of the plot in characters. Defaults
                to None, which auto-detects from the terminal height.
        """
        chunks = self._collect_chunks()

        x_label = "Time (s)"
        y_label = "Bitrate (kbit/s)"

        if width is None or height is None:
            term_width, term_height = get_terminal_size()
            if width is None:
                width = max(
                    term_width - (len(x_label) + _PLOT_WIDTH_OVERHEAD),
                    _PLOT_MIN_WIDTH,
                )
            if height is None:
                height = max(term_height - _PLOT_HEIGHT_OVERHEAD, _PLOT_MIN_HEIGHT)

        fig = plotille.Figure()
        fig.width = width
        fig.height = height

        def _round_decimals(
            val: Any, chars: int, delta: float, left: bool = False
        ) -> str:
            align = "<" if left else ""
            return f"{val:{align}{chars}.{self.rounding_factor}f}"

        x_values: list[float]
        if self.aggregation == "gop":
            if self._gop_start_times is None:
                raise RuntimeError("GOP start times have not been computed")
            x_values = self._gop_start_times
        else:
            x_values = [i * self.chunk_size for i in range(len(chunks))]

        fig.register_label_formatter(int, _round_decimals)
        fig.register_label_formatter(float, _round_decimals)
        fig.set_x_limits(min_=0, max_=self.duration)
        fig.set_y_limits(min_=0)
        fig.x_label = x_label
        fig.y_label = y_label

        fig.plot(
            x_values,
            chunks,
        )

        print(fig.show(), file=sys.stderr)
