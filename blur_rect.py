"""Blur or pixelate a rectangular region of a video using ffmpeg."""

import argparse
import os
import shlex
import subprocess
import sys

import install_deps


def parse_rect(value: str) -> tuple[int, int, int, int]:
    """Parse 'X:Y:W:H' into a tuple of non-negative ints."""
    try:
        x, y, w, h = (int(part) for part in value.split(":"))
    except ValueError:
        raise argparse.ArgumentTypeError("rect must be X:Y:W:H, e.g. 100:50:320:240")
    if min(x, y) < 0 or min(w, h) <= 0:
        raise argparse.ArgumentTypeError("X, Y must be >= 0 and W, H must be > 0")
    return x, y, w, h


def build_filter(src: str, dst: str, idx: int, rect: tuple[int, int, int, int], mode: str,
                 strength: int, start: float | None, end: float | None) -> str:
    x, y, w, h = rect
    if mode == "pixelate":
        # Downscale to `strength` pixels wide, then upscale back with nearest neighbour -> mosaic.
        effect = f"scale={strength}:-2:flags=neighbor,scale={w}:{h}:flags=neighbor"
    else:
        # boxblur radius must not exceed half of the smaller side (chroma planes are halved too).
        radius = max(1, min(strength, min(w, h) // 4))
        effect = f"boxblur={radius}:2"

    enable = ""
    if start is not None and end is not None:
        enable = f":enable='between(t,{start:g},{end:g})'"
    elif start is not None:
        enable = f":enable='gte(t,{start:g})'"
    elif end is not None:
        enable = f":enable='lte(t,{end:g})'"

    # Link labels may be consumed only once, so split the source into base and region copies.
    return (f"[{src}]split[base{idx}][reg{idx}];"
            f"[reg{idx}]crop={w}:{h}:{x}:{y},{effect}[fg{idx}];"
            f"[base{idx}][fg{idx}]overlay={x}:{y}{enable}[{dst}]")


def build_graph(rects: list[tuple[int, int, int, int]], mode: str, strength: int,
                start: float | None, end: float | None) -> tuple[str, str]:
    """Return (filter graph, label of its video output)."""
    # One filter chain per rectangle: output of one overlay feeds the next.
    graph_parts = []
    src = "0:v"
    for i, rect in enumerate(rects):
        dst = f"v{i}"
        graph_parts.append(build_filter(src, dst, i, rect, mode, strength, start, end))
        src = dst
    return ";".join(graph_parts), src


def build_command(input_path: str, output_path: str, rects: list[tuple[int, int, int, int]],
                  mode: str = "pixelate", strength: int = 20, start: float | None = None,
                  end: float | None = None, overwrite: bool = False) -> list[str]:
    graph, out = build_graph(rects, mode, strength, start, end)
    return [
        "ffmpeg", "-hide_banner", "-y" if overwrite else "-n",
        "-i", input_path,
        "-filter_complex", graph,
        "-map", f"[{out}]", "-map", "0:a?",
        "-c:a", "copy",
        output_path,
    ]


def format_command(cmd: list[str]) -> str:
    """Join a command into a string that can be pasted into this platform's shell."""
    if os.name != "nt":
        return shlex.join(cmd)
    # cmd.exe/PowerShell: double quotes protect ; [ ] ( ) ' , and spaces; our args never contain ".
    special = set(' \t;&|<>^()[]\',=?*')
    return " ".join(f'"{a}"' if not a or special & set(a) else a for a in cmd)


def main() -> int:
    parser = argparse.ArgumentParser(description="Blur or pixelate a rectangle on a video.")
    parser.add_argument("input", help="input video file")
    parser.add_argument("output", help="output video file")
    parser.add_argument("-r", "--rect", type=parse_rect, required=True, action="append",
                        help="region X:Y:W:H (top-left corner and size, px); can be repeated")
    parser.add_argument("-m", "--mode", choices=("pixelate", "blur"), default="pixelate",
                        help="pixelate (mosaic) or blur (default: pixelate)")
    parser.add_argument("-s", "--strength", type=int, default=20,
                        help="pixelate: mosaic width in blocks (less = coarser); "
                             "blur: blur radius (default: 20)")
    parser.add_argument("--start", type=float, help="apply from this second")
    parser.add_argument("--end", type=float, help="apply until this second")
    parser.add_argument("-y", "--overwrite", action="store_true", help="overwrite output file")
    args = parser.parse_args()

    install_deps.use_local_bin()
    if tools := install_deps.missing_tools():
        print("ffmpeg not found, installing…")
        try:
            install_deps.install_ffmpeg(tools, print)
        except RuntimeError as e:
            print(e, file=sys.stderr)
            return 1
    if args.strength <= 0:
        parser.error("--strength must be > 0")

    cmd = build_command(args.input, args.output, args.rect, args.mode, args.strength,
                        args.start, args.end, args.overwrite)
    print(format_command(cmd))
    return subprocess.run(cmd).returncode


if __name__ == "__main__":
    sys.exit(main())
